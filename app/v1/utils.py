"""Utility functions for v1"""

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from yt_dlp_bonus import YoutubeDLBonus
from yt_dlp_bonus.models import ExtractedInfo

from app.db import VideoInfo, engine
from app.utils import get_video_id, utc_now


def _extract_and_model(yt: YoutubeDLBonus, url: str) -> ExtractedInfo:
    """Normalize incomplete YouTube format metadata before Pydantic validation.

    yt-dlp occasionally emits manifest/unknown format entries without vcodec.
    yt-dlp-bonus currently requires that key, so normalize the raw yt-dlp
    dictionary before asking its model layer to validate and process formats.
    """
    data = yt.extract_info(url, download=False)
    for key in ("formats", "requested_formats"):
        formats = data.get(key) or []
        for media_format in formats:
            if isinstance(media_format, dict):
                # yt-dlp may explicitly return null (not only omit the key).
                # yt-dlp-bonus models vcodec as a required string.
                if not isinstance(media_format.get("vcodec"), str):
                    media_format["vcodec"] = "unknown"
    return yt.model_extracted_info(data)


def get_extracted_info(yt: YoutubeDLBonus, url: str) -> ExtractedInfo:
    """Get url's extracted_info from cache or youtube accordingly"""
    video_id = get_video_id(url)
    query = select(VideoInfo).where(VideoInfo.id == video_id)

    with Session(bind=engine) as session:
        cached_extracted_info: VideoInfo = session.exec(query).first()

        if cached_extracted_info:
            if cached_extracted_info.is_valid:
                return cached_extracted_info.extracted_info

            else:
                extracted_info = _extract_and_model(yt, url)
                cached_extracted_info.info = extracted_info.model_dump_json()
                cached_extracted_info.updated_on = utc_now()

                try:
                    session.add(cached_extracted_info)
                    session.commit()

                except IntegrityError:
                    pass

                return extracted_info
        else:
            extracted_info = _extract_and_model(yt, url)

            new_video_info = VideoInfo(
                id=video_id,
                info=extracted_info.model_dump_json(),
                updated_on=utc_now(),
            )

            try:
                session.add(new_video_info)
                session.commit()

            except IntegrityError:
                pass

            return extracted_info
