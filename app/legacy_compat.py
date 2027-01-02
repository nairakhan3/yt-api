"""Compatibility routes for the NAIRA-X-MUSIC bot.

The bot's legacy client calls /search, /stream and /download. The upstream
YouTube Downloader API exposes equivalent functionality under /api/v1.
These routes preserve the bot contract without changing the public API.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from starlette.datastructures import Headers

from app.v1.models import MediaDownloadProcessPayload
from app.v1.routes import real_download_process, search_videos_by_key, yt

router = APIRouter()


@router.get("/search", include_in_schema=False)
def legacy_search(q: str = Query(..., min_length=1, max_length=200),
                  limit: int = Query(1, ge=1, le=5)):
    videos = search_videos_by_key(query=" ".join(q.split()), limit=limit)
    # Keep both response keys: the public v1 API uses "results", while
    # older NAIRA-X-MUSIC clients read "result".
    items = [
        {
            "id": item["id"],
            "title": item.get("title") or "YouTube",
            "duration": item.get("duration"),
            "link": f"https://www.youtube.com/watch?v={item['id']}",
            "thumbnails": [
                {"url": f"https://i.ytimg.com/vi/{item['id']}/hqdefault.jpg"}
            ],
            "channel": {"name": "YouTube"},
        }
        for item in videos if item.get("id")
    ]
    return {"result": items, "results": items}


@router.get("/stream", include_in_schema=False)
def legacy_stream(url: str = Query(..., min_length=1),
                  type: str = Query("audio", pattern="^(audio|video)$")):
    """Return a temporary direct URL, matching the legacy bot's stream contract."""
    try:
        info = yt.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail="YouTube stream extraction failed") from exc

    formats = [f for f in (info or {}).get("formats", []) if f.get("url")]
    has_audio = lambda f: f.get("acodec") not in (None, "none")
    has_video = lambda f: f.get("vcodec") not in (None, "none")

    if type == "audio":
        choices = [f for f in formats if has_audio(f) and not has_video(f)]
        if not choices:
            choices = [f for f in formats if has_audio(f) and has_video(f)]
        choices.sort(key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
    else:
        # Prefer a muxed stream so Telegram receives audio and video together.
        choices = [f for f in formats if has_video(f) and has_audio(f)]
        choices.sort(key=lambda f: f.get("height") or 0, reverse=True)

    direct_url = choices[0].get("url") if choices else None
    if not direct_url and info:
        candidate = info.get("url")
        if candidate and (type == "audio" or info.get("acodec") not in (None, "none")):
            direct_url = candidate

    if not direct_url:
        raise HTTPException(
            status_code=502,
            detail=f"No directly playable {type} format is available; use /download",
        )
    return {"url": direct_url}


@router.get("/download", include_in_schema=False)
def legacy_download(
    request: Request,
    url: str = Query(..., min_length=1),
    type: str = Query("audio", pattern="^(audio|video)$"),
):
    """Download through the existing downloader and redirect to the media file."""
    # The old bot's ARTISTBOTS_KEY belongs to a different API provider. This
    # compatibility endpoint is intentionally public like the existing v1 API.
    # Update both the ASGI scope and Starlette's cached Headers object. Merely
    # changing scope["headers"] is insufficient if middleware/FastAPI already
    # materialized request.headers before this endpoint is entered.
    filtered_headers = [
        (key, value) for key, value in request.scope.get("headers", [])
        if key.lower() not in (b"x-api-key", b"authorization")
    ]
    request.scope["headers"] = filtered_headers
    request._headers = Headers(raw=filtered_headers)

    payload = MediaDownloadProcessPayload(
        url=url,
        quality="bestaudio" if type == "audio" else "best",
    )
    try:
        result = real_download_process(request, payload)
    except Exception as exc:
        detail = getattr(exc, "detail", "YouTube download failed")
        raise HTTPException(status_code=502, detail=str(detail)[:300]) from exc

    if not result.is_success or not result.link:
        raise HTTPException(status_code=502, detail="YouTube download produced no file")
    target = result.link + ("&" if "?" in result.link else "?") + "download=true"
    return RedirectResponse(target, status_code=307)
