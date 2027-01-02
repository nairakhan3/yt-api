import asyncio
import hashlib
import json
import subprocess
import typing as t
import uuid
from urllib.parse import parse_qs, urlparse
from functools import lru_cache
from os import path
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    status,
)
from httpx import Proxy
from innertube import InnerTube
from pydantic import ValidationError
from starlette.websockets import WebSocketState
from yt_dlp_bonus import Downloader, YoutubeDLBonus
from yt_dlp_bonus.constants import audioQualities, videoQualities
from yt_dlp_bonus.utils import get_size_string

import app.v1.models as models
from app.config import DOWNLOAD_DIR, TEMP_DIR, loaded_config
from app.models import CustomWebsocketResponse
from app.exceptions import InvalidVideoUrl
from app.utils import (
    get_absolute_link_to_static_file,
    get_video_id,
    logger,
    router_exception_handler,
    sanitize_filename,
    silence_websocket_exceptions,
)
from app.v1.utils import get_extracted_info, refresh_extracted_info
from sqlmodel import Session, select
from sqlalchemy import update
from app.db import CustomerAccount, CustomerAPIKey, CustomerUsage, engine
from app.utils import utc_now

router = APIRouter(prefix="/v1")

yt_params = loaded_config.ytdlp_params.copy()

# Metadata extraction must not inherit a single fixed format selector (for
# example 720p). Playlist entries often have different available formats.
yt_params.pop("format", None)

# Let yt-dlp choose its current default clients instead of forcing legacy
# mweb/tv/web_safari clients. Those clients can return SABR-only responses or
# DRM-limited formats for logged-in sessions. Keep web_embedded as a fallback
# for videos that support embedded playback.
extractor_args = yt_params.setdefault("extractor_args", {})
youtube_args = extractor_args.setdefault("youtube", {})
youtube_args["player_client"] = ["default", "web_embedded"]

# Railway runs the bgutil provider as a local HTTP server (port 4416).
# Configure the matching HTTP plugin explicitly; do not configure the
# separate per-download script provider at the same time.
extractor_args.pop("youtubepot-bgutilscript", None)
pot_http_args = extractor_args.setdefault("youtubepot-bgutilhttp", {})
pot_http_args["base_url"] = ["http://127.0.0.1:4416"]

yt_params.update({
    "paths": {"home": DOWNLOAD_DIR.as_posix(), "temp": TEMP_DIR.as_posix()}
})

# YouTube Mix/RD playlists can trigger a false authentication check in yt-dlp.
# Skip only that check; genuinely private playlists still require valid access.
extractor_args = yt_params.setdefault("extractor_args", {})
youtubetab_args = extractor_args.setdefault("youtubetab", {})
skip_args = youtubetab_args.setdefault("skip", [])
if isinstance(skip_args, str):
    skip_args = [skip_args]
if "authcheck" not in skip_args:
    skip_args.append("authcheck")
youtubetab_args["skip"] = skip_args

yt = YoutubeDLBonus(params=yt_params)

downloader = Downloader(
    yt=yt,
    working_directory=DOWNLOAD_DIR,
    clear_temps=loaded_config.clear_temps,
    filename_prefix=loaded_config.filename_prefix,
)


PARAMS_TYPE_VIDEO = "EgIQAQ%3D%3D"

innertube_client = InnerTube(
    "WEB",
    "2.20230920.00.00",
    # proxies=None if not loaded_config.proxy else Proxy(loaded_config.proxy),
)


@lru_cache(maxsize=100)
def search_videos_by_key(query: str, limit: int = -1) -> list[dict[str, str]]:
    """Perform a video search.

    Args:
        query (str): Search keyword
        limit (int): Total results not to exceed. Defaults to -1 (No limit).

    Returns:
        list[dict[str, str]]: Sorted shallow results.
    """
    video_search_results = innertube_client.search(
        query, params=PARAMS_TYPE_VIDEO
    )
    video_metadata_container: list[dict] = []
    contents = video_search_results["contents"]["twoColumnSearchResultsRenderer"][
        "primaryContents"
    ]["sectionListRenderer"]["contents"][0]["itemSectionRenderer"]["contents"]
    count = 0
    for content in contents:
        try:
            video = content["videoRenderer"]
            video_id = video["videoId"]
            video_title = video["title"]["runs"][0]["text"]
            video_duration = video["lengthText"]["simpleText"]
            video_metadata_container.append(
                dict(id=video_id, title=video_title, duration=video_duration)
            )
            count += 1
            if count == limit:
                break

        except Exception:  # KeyError etc
            pass
    return video_metadata_container


@router.get("/search", name="Search videos")
@router_exception_handler
def search_videos(
    q: str = Query(description="Video title or keyword"),
    limit: int = Query(
        10,
        gt=0,
        le=loaded_config.search_limit,
        description="Videos amount not to exceed.",
    ),
) -> models.SearchVideosResponse:
    """Search videos
    - Search videos matching the query and return whole results at once.
    - Serves from cache similar `99` subsequent queries.
    """
    query = " ".join(q.split())
    try:
        video_id = get_video_id(query)
    except InvalidVideoUrl:
        videos_found = search_videos_by_key(query=query, limit=limit)
    else:
        extracted_info = get_extracted_info(yt=yt, url=video_id)
        videos_found = [
            {
                "id": extracted_info.id,
                "title": extracted_info.title,
                "duration": extracted_info.duration_string,
            }
        ]

    if not videos_found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No video matched that query - {q}!",
        )
    return models.SearchVideosResponse(query=q, results=videos_found)


@router.get("/metadata", name="Video metadata")
@router_exception_handler
def get_video_metadata(
    url: str = Query(description="Video URL or ID"),
) -> models.VideoMetadataResponse:
    """Get metadata of a specific video.
    - Similar subsequent requests will be faster as they will be served
    from the cache for a few hours.
    """
    extracted_info = get_extracted_info(yt=yt, url=url)
    video_formats = yt.get_video_qualities_with_extension(
        extracted_info,
        ext=loaded_config.default_extension,
        audio_ext=loaded_config.default_audio_format,
    )
    updated_video_formats = yt.update_audio_video_size(video_formats)
    audio_formats = []
    video_formats = []
    for quality, format in updated_video_formats.items():
        if quality in audioQualities:
            audio_formats.append(
                dict(
                    quality=quality,
                    size=get_size_string(format.audio_video_size),
                )
            )
        else:
            video_formats.append(
                dict(
                    quality=quality,
                    size=get_size_string(format.audio_video_size),
                )
            )

    return models.VideoMetadataResponse(
        id=extracted_info.id,
        title=extracted_info.title,
        channel=extracted_info.channel,
        uploader_url=extracted_info.uploader_url,
        duration_string=extracted_info.duration_string,
        thumbnail=extracted_info.thumbnail,
        audio=audio_formats or [{"quality": "bestaudio"}],
        video=video_formats or [{"quality": "best"}],
        format=dict(
            audio=loaded_config.default_audio_format,
            video="mp4",
        ),
        others=dict(
            like_count=extracted_info.like_count,
            views_count=extracted_info.view_count,
            categories=extracted_info.categories or [],
            tags=extracted_info.tags or [],
        ),
    )


# Lightweight asynchronous job tracking. This is intentionally process-local:
# jobs are suitable for a single Railway replica and are cleared on restart.
_download_jobs: dict[str, dict] = {}


def _run_download_job(task_id: str, request: Request, payload: models.MediaDownloadProcessPayload, x_lang: str | None):
    _download_jobs[task_id]["status"] = "processing"
    try:
        try:
            result = process_video_for_download(request, payload, x_lang)
        except Exception as first_exc:
            error_text = str(getattr(first_exc, "detail", first_exc))
            # YouTube media URLs are signed and can expire while cached metadata
            # is still valid. On a transfer 403, refresh extraction once and retry.
            if "403" not in error_text or "download video data" not in error_text.lower():
                raise
            logger.warning(
                "Async job %s received YouTube 403; refreshing metadata and retrying once",
                task_id,
            )
            refresh_extracted_info(yt=yt, url=payload.url)
            result = process_video_for_download(request, payload, x_lang)

        _download_jobs[task_id].update({
            "status": "completed",
            "result": result.model_dump(),
        })
    except Exception as exc:
        logger.exception("Background download job %s failed", task_id)
        _download_jobs[task_id].update({
            "status": "failed",
            "error": str(getattr(exc, "detail", exc)),
        })


@router.post("/download/async", name="Queue download")
def queue_video_download(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: models.MediaDownloadProcessPayload,
    x_lang: t.Annotated[str, Header(description="Two-letter ISO language code.")] = None,
):
    """Queue a download and return immediately; poll the status URL for its result."""
    payload.x_lang = x_lang or payload.x_lang
    task_id = uuid.uuid4().hex
    _download_jobs[task_id] = {"task_id": task_id, "status": "queued", "result": None}
    background_tasks.add_task(_run_download_job, task_id, request, payload, x_lang)
    return {
        "task_id": task_id,
        "status": "queued",
        "status_url": f"/api/v1/download/status/{task_id}",
    }


@router.get("/download/status/{task_id}", name="Download job status")
def get_download_job_status(task_id: str):
    """Return queued/processing/completed/failed state for an async download."""
    job = _download_jobs.get(task_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Download job not found or expired")
    return job


@router.post("/download", name="Process download")
def process_video_for_download(
    request: Request,
    payload: models.MediaDownloadProcessPayload,
    x_lang: t.Annotated[
        str,
        Header(
            description="Two-letter ISO set language code for subtitle purposes."
        ),
    ] = None,
) -> models.MediaDownloadResponse:
    """Initiate download processing
    - To download the media file: Add parameter `download` with value
    `true` to the returned link i.e `?download=true`.
    - Accomplish the same using websocket endpoint at `/api/v1/download/ws`
    """
    payload.x_lang = x_lang or payload.x_lang

    # YouTube playlist and Mix URLs contain a list= parameter. Process each
    # available video separately so one failed item does not stop the batch.
    parsed_url = urlparse(payload.url)
    query_params = parse_qs(parsed_url.query)
    playlist_id = query_params.get("list", [None])[0]

    # A YouTube Mix (RD...) is anchored to a seed video. The bare
    # /playlist?list=RD... form can return an empty tab; reconstruct the
    # canonical watch URL from the seed encoded after the RD prefix.
    if playlist_id and playlist_id.startswith("RD") and not query_params.get("v"):
        seed_video_id = playlist_id[2:]
        # A YouTube video ID is exactly 11 characters. Do not turn a
        # malformed/incomplete Mix list ID into a fake watch URL.
        if len(seed_video_id) != 11:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "This Mix URL does not contain a valid seed video ID. "
                    "Open a song from the Mix and send its full YouTube "
                    "watch URL (watch?v=VIDEO_ID&list=RD...)."
                ),
            )
        payload.url = (
            f"https://www.youtube.com/watch?v={seed_video_id}"
            f"&list={playlist_id}"
        )
        parsed_url = urlparse(payload.url)
        query_params = parse_qs(parsed_url.query)

    if playlist_id:
        # Use a dedicated flat extractor for the playlist. The regular downloader
        # format selector must not be applied while enumerating playlist entries:
        # a single unavailable 720p format otherwise aborts the whole playlist.
        playlist_params = dict(yt_params)
        playlist_params.pop("format", None)
        playlist_params.update({
            "extract_flat": "in_playlist",
            "ignoreerrors": True,
            "skip_download": True,
            "noplaylist": False,
            "quiet": True,
            "socket_timeout": 20,
            "retries": 1,
        })
        playlist_yt = YoutubeDLBonus(params=playlist_params)
        entries = []
        extraction_error = None

        # YouTube Mixes are dynamic recommendation queues, not ordinary
        # playlist tabs. Ask InnerTube's /next endpoint for the queue using
        # both the seed video and RD playlist ID.
        if playlist_id.startswith("RD") and query_params.get("v"):
            seed_video_id = query_params["v"][0]
            try:
                mix_data = innertube_client.next(
                    video_id=seed_video_id,
                    playlist_id=playlist_id,
                )

                def collect_mix_items(node):
                    found = []
                    if isinstance(node, dict):
                        for renderer_key in (
                            "playlistPanelVideoRenderer",
                            "playlistVideoRenderer",
                        ):
                            renderer = node.get(renderer_key)
                            if isinstance(renderer, dict) and renderer.get("videoId"):
                                found.append({
                                    "id": renderer["videoId"],
                                    "title": (
                                        renderer.get("title", {})
                                        .get("runs", [{}])[0].get("text")
                                        or renderer.get("title", {}).get("simpleText")
                                    ),
                                    "url": (
                                        "https://www.youtube.com/watch?v="
                                        + renderer["videoId"]
                                    ),
                                })
                        for value in node.values():
                            found.extend(collect_mix_items(value))
                    elif isinstance(node, list):
                        for value in node:
                            found.extend(collect_mix_items(value))
                    return found

                seen_ids = set()
                for entry in collect_mix_items(mix_data):
                    if entry["id"] not in seen_ids:
                        seen_ids.add(entry["id"])
                        entries.append(entry)
            except Exception as exc:
                extraction_error = exc
                logger.warning("InnerTube Mix extraction failed: %s", exc)

        # Normal playlists, and Mix fallback when InnerTube returns no queue.
        if not entries:
            try:
                playlist_info = playlist_yt.extract_info(payload.url, download=False)
                entries = [
                    entry for entry in (playlist_info or {}).get("entries", [])
                    if entry and entry.get("id")
                ]
            except Exception as exc:
                logger.exception("Playlist extraction failed")
                if extraction_error is None:
                    extraction_error = exc

        if not entries and extraction_error is not None:
            logger.warning("No playlist entries extracted: %s", extraction_error)
        if not entries:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No playable videos found in this playlist",
            )

        # Bound work per request to protect the API from extremely large playlists.
        max_items = min(max(1, loaded_config.search_limit), 3)
        entries = entries[:max_items]
        files = []
        for entry in entries:
            video_id = entry["id"]
            video_url = entry.get("url") or entry.get("webpage_url")
            if not video_url or not str(video_url).startswith(("http://", "https://")):
                video_url = f"https://www.youtube.com/watch?v={video_id}"
            item_payload = payload.model_copy(update={"url": video_url})

            try:
                # Fall back per item when the requested quality is unavailable.
                # This keeps one low-resolution video from failing the whole batch.
                item_info = get_extracted_info(yt=yt, url=video_url)
                available = yt.get_video_qualities_with_extension(
                    item_info,
                    ext=loaded_config.default_extension,
                    audio_ext=(
                        loaded_config.default_audio_format
                        if payload.quality in audioQualities
                        else "webm"
                    ),
                )
                if payload.quality not in available:
                    fallback_quality = (
                        "bestaudio" if payload.quality in audioQualities else "best"
                    )
                    item_payload = item_payload.model_copy(
                        update={"quality": fallback_quality}
                    )

                try:
                    result = real_download_process(request, item_payload)
                except Exception as first_exc:
                    # A format can appear in metadata but still fail during
                    # transfer/merge (YouTube throttling or unavailable stream).
                    # Retry this item once with yt-dlp's best compatible format
                    # so a single brittle 720p selection does not lose the item.
                    if item_payload.quality in ("best", "bestaudio", "bestvideo"):
                        raise
                    logger.warning(
                        "Requested quality %s failed for %s; retrying with best: %s",
                        item_payload.quality,
                        video_id,
                        first_exc,
                    )
                    fallback_payload = item_payload.model_copy(
                        update={"quality": "best", "bitrate": None}
                    )
                    result = real_download_process(request, fallback_payload)
                files.append({
                    "id": video_id,
                    "title": entry.get("title") or result.filename,
                    "is_success": True,
                    "filename": result.filename,
                    "filesize": result.filesize,
                    "link": result.link,
                })
            except Exception as exc:
                files.append({
                    "id": video_id,
                    "title": entry.get("title") or video_id,
                    "is_success": False,
                    "error": str(getattr(exc, "detail", exc)),
                })

        successful = [item for item in files if item["is_success"]]
        return models.MediaDownloadResponse(
            is_success=bool(successful),
            filename=f"YouTube playlist ({len(successful)} of {len(files)} downloaded)",
            filesize=f"{len(successful)}/{len(files)} files",
            link=successful[0]["link"] if successful else None,
            files=files,
        )

    return real_download_process(request, payload)


@router_exception_handler
def _customer_uid_for_download(request: Request | WebSocket) -> str | None:
    """Resolve an optional customer API key; unkeyed legacy calls remain unmetered."""
    raw_key = request.headers.get("x-api-key", "")
    if not raw_key:
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            raw_key = authorization[7:].strip()
    if not raw_key:
        return None
    digest = hashlib.sha256(raw_key.encode()).hexdigest()
    with Session(engine) as session:
        key = session.exec(
            select(CustomerAPIKey).where(
                CustomerAPIKey.key_hash == digest,
                CustomerAPIKey.revoked_at.is_(None),
            )
        ).first()
        if key is None:
            raise HTTPException(status_code=401, detail="Invalid or revoked customer API key.")
        return key.uid


def _record_customer_download(uid: str | None, payload: models.MediaDownloadProcessPayload):
    if not uid:
        return
    with Session(engine) as session:
        usage = session.get(CustomerUsage, uid)
        if usage is None:
            usage = CustomerUsage(uid=uid)
        if payload.quality in audioQualities:
            usage.audio_downloads += 1
        else:
            usage.video_downloads += 1
        usage.updated_at = utc_now()
        session.add(usage)
        session.commit()


def _change_customer_credit(uid: str, delta: int):
    """Atomically reserve or refund one customer download credit."""
    with Session(engine) as session:
        result = session.exec(
            update(CustomerAccount)
            .where(
                CustomerAccount.uid == uid,
                CustomerAccount.credits_remaining >= (1 if delta < 0 else 0),
            )
            .values(
                credits_remaining=CustomerAccount.credits_remaining + delta,
                updated_at=utc_now(),
            )
        )
        session.commit()
        if delta < 0 and result.rowcount != 1:
            raise HTTPException(
                status_code=402,
                detail="No download credits remaining. Please add credits from Plans & Billing.",
            )


def real_download_process(
    request: Request | WebSocket,
    payload: models.MediaDownloadProcessPayload,
    progress_hooks: list[t.Callable] = [],
    **kwargs,
) -> models.MediaDownloadResponse:
    uid = _customer_uid_for_download(request)
    if uid:
        _change_customer_credit(uid, -1)
    try:
        return _real_download_process_inner(
            request, payload, progress_hooks=progress_hooks, **kwargs
        )
    except Exception:
        if uid:
            _change_customer_credit(uid, 1)
        raise


def _real_download_process_inner(
    request: Request | WebSocket,
    payload: models.MediaDownloadProcessPayload,
    progress_hooks: list[t.Callable] = [],
    **kwargs,
) -> models.MediaDownloadResponse:
    customer_uid = _customer_uid_for_download(request)
    extracted_info = get_extracted_info(yt=yt, url=payload.url)
    video_formats = yt.get_video_qualities_with_extension(
        extracted_info,
        ext=loaded_config.default_extension,
        audio_ext=(
            loaded_config.default_audio_format
            if payload.quality in audioQualities
            else "webm"
        ),
    )
    target_format = video_formats.get(payload.quality)
    # Requested resolutions are not available on every YouTube video. Fall
    # back to the best compatible video format instead of raising a 500.
    if payload.quality in videoQualities and target_format is None:
        target_format = video_formats.get("best")
        if target_format is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No compatible video format is available for this video.",
            )
    id_placeholder = ", %(id)s" if loaded_config.append_id_in_filename else ""

    ytdl_opts = {
        "outtmpl": (
            f"{loaded_config.filename_prefix or ''}"
            f"{sanitize_filename(extracted_info.title)} "
            f"(%(format_note)s{id_placeholder}).%(ext)s"
        )
    }

    if loaded_config.embed_subtitles and payload.x_lang is not None:
        ytdl_opts.update({
            "postprocessors": [
                {"already_have_subtitle": False, "key": "FFmpegEmbedSubtitle"}
            ],
            "writeautomaticsub": True,
            "writesubtitles": True,
            "subtitleslangs": [payload.x_lang],
        })

    kwargs["ytdl_params"] = ytdl_opts

    if payload.quality in audioQualities:
        assert target_format, (
            f"The video does not support the audio quality '{payload.quality}'. "
            "Try other audio qualities like "
            f"{
                ', '.join([
                    quality
                    for quality in audioQualities
                    if quality != payload.quality
                ])
            }."
        )
        processed_info_dict = downloader.ydl_run_audio(
            extracted_info,
            audio_format=target_format.format_id,
            bitrate=payload.bitrate,
            progress_hooks=progress_hooks,
            **kwargs,
        )
    elif payload.quality in videoQualities:
        assert target_format, (
            f"The video does not support the video quality '{payload.quality}'. "
            f"Try other video qualities like {
                ', '.join([
                    quality
                    for quality in videoQualities
                    if quality != payload.quality
                ])
            }."
        )
        processed_info_dict = downloader.ydl_run_video(
            extracted_info,
            video_format=target_format.format_id,
            output_ext="mp4",
            progress_hooks=progress_hooks,
            **kwargs,
        )
        # TODO: Consider audio_format as well
    else:
        # bestaudio | bestvideo | best
        if payload.bitrate:
            # audio
            processed_info_dict = downloader.ydl_run_audio(
                extracted_info,
                payload.bitrate,
                audio_format=payload.quality,
            )
        else:
            processed_info_dict = downloader.ydl_run(
                extracted_info,
                video_format=None,
                audio_format=None,
                default_format=payload.quality,
            )

    filepath = Path(processed_info_dict["requested_downloads"][0]["filepath"])

    # Keep media delivered to lightweight Telegram clients below 50 MiB.
    # Re-encode only oversized files; smaller downloads remain untouched.
    max_media_bytes = 50_000_000
    if filepath.is_file() and filepath.stat().st_size > max_media_bytes:
        is_audio = payload.quality in audioQualities or payload.quality == "bestaudio"
        duration = max(float(getattr(extracted_info, "duration", 0) or 0), 1.0)
        if is_audio:
            compressed_path = filepath.with_name(f"{filepath.stem}.compressed.mp3")
            audio_bps = min(128_000, max(32_000, int((49_000_000 * 8) / duration)))
            command = [
                "ffmpeg", "-y", "-i", str(filepath),
                "-vn", "-c:a", "libmp3lame", "-b:a", str(audio_bps),
                str(compressed_path),
            ]
            subprocess.run(command, check=True, capture_output=True, timeout=600)
        else:
            compressed_path = filepath.with_name(f"{filepath.stem}.compressed.mp4")
            target_total_bps = int((49_000_000 * 8) / duration)
            audio_bps = 96_000
            video_bps = max(100_000, target_total_bps - audio_bps)
            for attempt in range(5):
                if compressed_path.exists():
                    compressed_path.unlink()
                command = [
                    "ffmpeg", "-y", "-i", str(filepath),
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", str(video_bps), "-maxrate", str(video_bps),
                    "-bufsize", str(video_bps * 2),
                    "-c:a", "aac", "-b:a", str(audio_bps),
                    "-movflags", "+faststart", str(compressed_path),
                ]
                subprocess.run(command, check=True, capture_output=True, timeout=900)
                if compressed_path.stat().st_size <= max_media_bytes:
                    break
                video_bps = max(80_000, int(video_bps * 0.78))
            if not compressed_path.is_file() or compressed_path.stat().st_size > max_media_bytes:
                compressed_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=413,
                    detail="Media could not be compressed below the 50 MiB limit.",
                )
        if not compressed_path.is_file() or compressed_path.stat().st_size > max_media_bytes:
            compressed_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=413,
                detail="Media could not be compressed below the 50 MiB limit.",
            )
        filepath.unlink(missing_ok=True)
        if is_audio:
            filepath = filepath.with_suffix(".mp3")
        compressed_path.replace(filepath)
        logger.info(
            "Compressed oversized %s to %.2f MB (limit 50 MB)",
            "audio" if is_audio else "video",
            filepath.stat().st_size / (1024 * 1024),
        )

    response = models.MediaDownloadResponse(
        is_success=True,
        filename=filepath.name,
        filesize=get_size_string(path.getsize(filepath)),
        link=get_absolute_link_to_static_file(filepath.name, request),
    )
    _record_customer_download(customer_uid, payload)
    return response


@router.websocket("/download/ws", name="Process download (websocket)")
async def download_websocket_handler(websocket: WebSocket):
    await websocket.accept()

    try:

        async def send_progress(response: CustomWebsocketResponse):
            await websocket.send_json(response.model_dump())

        @silence_websocket_exceptions
        async def close_websocket():
            if websocket.state == WebSocketState.CONNECTED:
                await websocket.close()

        payload_dict: dict = await websocket.receive_json()
        request_payload = models.MediaDownloadProcessPayload(**payload_dict)

        def progress_hook(d: dict):
            if d["status"] == "downloading":
                try:
                    progress = (
                        d.get("downloaded_bytes", 0)
                        / d.get("total_bytes", 1)
                        * 100
                    )
                except Exception:
                    return

                speed = d.get("speed") or 0
                eta = d.get("eta") or 0

                if not speed:
                    return

                progress_data = {
                    "progress": f"{progress:.1f}%",
                    "speed": f"{speed / 1024 / 1024:.1f} MB/s",
                    "eta": f"{eta // 60}:{eta % 60:02d}",
                    "ext": d.get("filename", "").split(".")[-1],
                }
                asyncio.run(
                    send_progress(
                        CustomWebsocketResponse(
                            status="downloading", detail=progress_data
                        )
                    )
                )

            elif d["status"] == "finished":
                filename = d.get("filename", "").split("/")[-1]
                asyncio.run(
                    send_progress(
                        CustomWebsocketResponse(
                            status="finished", detail=dict(filename=filename)
                        )
                    )
                )

        @silence_websocket_exceptions
        def initiate_download() -> models.MediaDownloadResponse:
            try:
                return real_download_process(
                    request=websocket,
                    payload=request_payload,
                    progress_hooks=[progress_hook],
                )
            except HTTPException as e:
                asyncio.run(
                    send_progress(
                        CustomWebsocketResponse(
                            status="error",
                            detail=dict(status_code=e.status_code, text=e.detail),
                        )
                    )
                )

        download_report = await asyncio.get_running_loop().run_in_executor(
            None, initiate_download
        )
        if isinstance(download_report, models.MediaDownloadResponse):
            await send_progress(
                CustomWebsocketResponse(
                    status="completed", detail=download_report.model_dump()
                )
            )
        else:
            await close_websocket()

    except ValidationError as e:
        error = CustomWebsocketResponse(
            status="error", detail=dict(errors=json.loads(e.json()))
        )
        await send_progress(error)
        await close_websocket()

    except Exception as e:
        logger.error(f"Websocket error {e}")
        await close_websocket()
