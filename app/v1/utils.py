"""Utility functions for v1"""

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from yt_dlp_bonus import YoutubeDLBonus
from yt_dlp_bonus.models import ExtractedInfo

from app.db import VideoInfo, engine
from app.utils import get_video_id, utc_now


def _extract_and_model(yt: YoutubeDLBonus, url: str) -> ExtractedInfo:
    """Normalize incomplete YouTube format metadata before Pydantic validation."""
    data = yt.extract_info(url, download=False)
    for key in ("formats", "requested_formats"):
        for media_format in data.get(key) or []:
            if isinstance(media_format, dict) and not isinstance(media_format.get("vcodec"), str):
                media_format["vcodec"] = "unknown"
    return yt.model_extracted_info(data)


def refresh_extracted_info(yt: YoutubeDLBonus, url: str) -> ExtractedInfo:
    """Force a fresh YouTube extraction and replace any cached signed media URLs."""
    video_id = get_video_id(url)
    extracted_info = _extract_and_model(yt, url)
    with Session(bind=engine) as session:
        cached = session.get(VideoInfo, video_id)
        if cached:
            cached.info = extracted_info.model_dump_json()
            cached.updated_on = utc_now()
            session.add(cached)
        else:
            session.add(VideoInfo(
                id=video_id,
                info=extracted_info.model_dump_json(),
                updated_on=utc_now(),
            ))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
    return extracted_info


def get_extracted_info(yt: YoutubeDLBonus, url: str) -> ExtractedInfo:
    """Get url's extracted_info from cache or youtube accordingly."""
    video_id = get_video_id(url)
    query = select(VideoInfo).where(VideoInfo.id == video_id)

    with Session(bind=engine) as session:
        cached_extracted_info: VideoInfo = session.exec(query).first()
        if cached_extracted_info:
            if cached_extracted_info.is_valid:
                return cached_extracted_info.extracted_info
            extracted_info = _extract_and_model(yt, url)
            cached_extracted_info.info = extracted_info.model_dump_json()
            cached_extracted_info.updated_on = utc_now()
            try:
                session.add(cached_extracted_info)
                session.commit()
            except IntegrityError:
                pass
            return extracted_info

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
