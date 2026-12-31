"""Common functions and variable to the APP"""

import logging
import re
import typing as t
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException, Request, WebSocket, status
from yt_dlp.utils import DownloadError
from yt_dlp_bonus.exceptions import (
    FileSizeOutOfRange,
    UknownDownloadFailure,
    UserInputError,
)

from app.config import DOWNLOAD_DIR, TEMP_DIR, loaded_config
from app.exceptions import InvalidVideoUrl

logger = logging.getLogger(__file__)

# Accept common YouTube URL forms and ignore harmless tracking/query parameters.
compiled_video_id_patterns = (
    re.compile(r"^https?://(?:www\.)?youtu\.be/([\w-]{11})(?:[/?#].*)?$", re.I),
    re.compile(r"^https?://(?:(?:www|m)\.)?youtube\.com/watch\?(?:[^#]*&)?v=([\w-]{11})(?:[&#].*)?$", re.I),
    re.compile(r"^https?://(?:(?:www|m)\.)?youtube\.com/embed/([\w-]{11})(?:[/?#].*)?$", re.I),
    re.compile(r"^https?://(?:(?:www|m)\.)?youtube\.com/shorts/([\w-]{11})(?:[/?#].*)?$", re.I),
    re.compile(r"^([\w-]{11})$"),
)

compiled_ytdlp_download_error_msg_pattern = re.compile(
    r".*\s[\w-]{11}:\s+(Video\s+.+)"
)


def create_temp_dirs() -> None:
    """Create the download and temporary directories."""
    for directory in (DOWNLOAD_DIR, TEMP_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def sanitize_filename(filename: Path | str) -> str:
    """Remove characters that are unsafe in a filename."""
    cleaned = re.sub(r'[\\\\/:*?"<>|#]', "", Path(filename).name)
    return cleaned.strip()


def router_exception_handler(func: t.Callable):
    """Translate known downloader errors into safe HTTP responses."""

    @wraps(func)
    def decorator(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except HTTPException:
            raise
        except (
            AssertionError,
            UserInputError,
            InvalidVideoUrl,
            FileSizeOutOfRange,
            UknownDownloadFailure,
        ) as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
            ) from e
        except DownloadError as e:
            logger.exception("yt-dlp download failed")
            msg = re.findall(compiled_ytdlp_download_error_msg_pattern, e.msg)
            if msg:
                detail = msg[0]
                status_code = status.HTTP_403_FORBIDDEN
            else:
                detail = (
                    "Server encountered an issue while trying to handle that"
                    " request!"
                )
                status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
            raise HTTPException(status_code, detail) from e
        except Exception as e:
            logger.exception("Unhandled API error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    "Server encountered an issue while trying to handle that request!"
                ),
            ) from e

    return decorator


def utc_now() -> datetime:
    """Current time in UTC without timezone info for SQLite compatibility."""
    return datetime.now(UTC).replace(tzinfo=None)


def get_video_id(url: str) -> str:
    """Extract the 11-character YouTube video ID from an ID or URL."""
    value = url.strip()
    for pattern in compiled_video_id_patterns:
        match = pattern.match(value)
        if match:
            return match.group(1)
    raise InvalidVideoUrl("Invalid YouTube video URL or ID")


def get_absolute_link_to_static_file(filename: str, request: Request | WebSocket):
    """Get an absolute URL to a static file."""
    if loaded_config.static_server_url:
        return f"{str(loaded_config.static_server_url).rstrip('/')}/{quote(filename)}"
    # Railway terminates TLS at its edge and forwards the original scheme.
    # Use that trusted proxy header so generated public links stay HTTPS.
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = "https" if forwarded_proto == "https" else request.url.scheme
    return f"{scheme}://{request.url.netloc}/static/file/{quote(filename)}"


def silence_websocket_exceptions(func):
    """Log websocket helper failures without crashing the request."""

    if t.iscoroutinefunction(func):

        @wraps(func)
        async def async_decorator(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                logger.error("Websocket helper %s failed: %s", func.__name__, e)

        return async_decorator

    @wraps(func)
    def decorator(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            logger.error("Websocket helper %s failed: %s", func.__name__, e)

    return decorator
