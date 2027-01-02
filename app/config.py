import base64
import os
import logging
import tomllib
from pathlib import Path

import yaml

from app.models import ConfigModel

PROJECT_DIR = Path(__file__).resolve().parent.parent
ENV_CONFIG_FILE_PATH = os.getenv("YDA_CONFIG_FILE_PATH")

if ENV_CONFIG_FILE_PATH:
    CONFIG_FILE_PATH = Path(ENV_CONFIG_FILE_PATH).expanduser()
    if not CONFIG_FILE_PATH.is_absolute():
        CONFIG_FILE_PATH = PROJECT_DIR / CONFIG_FILE_PATH
else:
    CONFIG_FILE_PATH = PROJECT_DIR / "config.yml"

if not CONFIG_FILE_PATH.is_file():
    raise FileNotFoundError(
        f"Configuration file not found: {CONFIG_FILE_PATH}"
    )

with CONFIG_FILE_PATH.open(encoding="utf-8") as config_file:
    config_values = yaml.safe_load(config_file) or {}

# Allow production secrets and storage settings to be supplied by the host panel.
# Never print these values: cookies and PO tokens are account credentials.
cookies_b64 = os.getenv("YOUTUBE_COOKIES_B64")
cookie_file = os.getenv("YOUTUBE_COOKIE_FILE")
if cookies_b64:
    try:
        cookies_bytes = base64.b64decode(cookies_b64, validate=True)
        if not cookies_bytes:
            raise ValueError("decoded cookie file is empty")
        cookies_path = Path("/tmp/youtube-cookies.txt")
        # Normalize exported Netscape cookies without ever logging values.
        cookie_text = cookies_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        cookie_lines = [line for line in cookie_text.splitlines() if line.strip()]
        cookie_rows = []
        for line in cookie_lines:
            if line.startswith("#") and not line.startswith("#HttpOnly_"):
                continue
            fields = line.split("\t")
            if len(fields) >= 7:
                cookie_rows.append(fields)
        if not cookie_rows:
            raise ValueError("decoded file contains no Netscape-format cookie records")
        if not any(line.startswith("# Netscape HTTP Cookie File") for line in cookie_lines):
            cookie_text = "# Netscape HTTP Cookie File\n" + cookie_text.lstrip()
        cookies_path = Path("/tmp/youtube-cookies.txt")
        cookies_path.write_text(cookie_text, encoding="utf-8", newline="\n")
        cookies_path.chmod(0o600)
        domains = {row[0].lower().lstrip(".") for row in cookie_rows}
        names = {row[5] for row in cookie_rows}
        auth_names = {
            "SAPISID", "__Secure-1PSID", "__Secure-3PSID",
            "SID", "HSID", "SSID", "APISID", "LOGIN_INFO",
        }
        logging.getLogger("uvicorn").info(
            "YouTube cookie file loaded: %d Netscape records; youtube_domain=%s; google_domain=%s; auth_cookie_name_present=%s",
            len(cookie_rows),
            any(domain == "youtube.com" or domain.endswith(".youtube.com") for domain in domains),
            any(domain == "google.com" or domain.endswith(".google.com") for domain in domains),
            bool(names & auth_names),
        )
        config_values["cookiefile"] = str(cookies_path)
    except (ValueError, OSError) as exc:
        raise RuntimeError(
            "YOUTUBE_COOKIES_B64 is invalid or could not be written"
        ) from exc
elif cookie_file:
    cookie_path = Path(cookie_file).expanduser()
    if not cookie_path.is_absolute():
        cookie_path = PROJECT_DIR / cookie_path
    if not cookie_path.is_file():
        raise FileNotFoundError("YOUTUBE_COOKIE_FILE does not point to a file")
    config_values["cookiefile"] = str(cookie_path)

if os.getenv("YOUTUBE_PO_TOKEN"):
    config_values["po_token"] = os.environ["YOUTUBE_PO_TOKEN"]
if os.getenv("YOUTUBE_VISITOR_DATA"):
    config_values["visitorData"] = os.environ["YOUTUBE_VISITOR_DATA"]
if os.getenv("DATABASE_URL"):
    config_values["database_engine"] = os.environ["DATABASE_URL"]
if os.getenv("YDA_WORKING_DIRECTORY"):
    config_values["working_directory"] = os.environ["YDA_WORKING_DIRECTORY"]
if os.getenv("FFMPEG_LOCATION"):
    config_values["ffmpeg_location"] = os.environ["FFMPEG_LOCATION"]

loaded_config = ConfigModel(**config_values)
"""Loaded from configuration file and environment secrets."""

WORKING_DIR = Path(loaded_config.working_directory)
DOWNLOAD_DIR = WORKING_DIR / "downloads"
TEMP_DIR = WORKING_DIR / "temps"

PYPROJECT_DOT_TOML_PATH = PROJECT_DIR / "pyproject.toml"
with PYPROJECT_DOT_TOML_PATH.open("rb") as pyproject_file:
    pyproject_dot_toml_details = tomllib.load(pyproject_file)
