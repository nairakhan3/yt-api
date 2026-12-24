import base64
import os
import tomllib
from pathlib import Path

import yaml

from app.models import ConfigModel

PROJECT_DIR = Path(__file__).parent.parent
ENV_CONFIG_FILE_PATH = os.getenv("YDA_CONFIG_FILE_PATH")

if ENV_CONFIG_FILE_PATH:
    CONFIG_FILE_PATH = Path(ENV_CONFIG_FILE_PATH)
else:
    CONFIG_FILE_PATH = PROJECT_DIR / "config.yml"


assert CONFIG_FILE_PATH.exists(), (
    f"Invalid config file path {CONFIG_FILE_PATH.absolute()!r}. Does not exist"
)

with open(CONFIG_FILE_PATH, encoding="utf-8") as config_file:
    config_values = yaml.safe_load(config_file) or {}

# Railway secret support: keep the cookie contents out of the repository and logs.
# Set YOUTUBE_COOKIES_B64 to the Base64-encoded contents of cookies.txt.
cookies_b64 = os.getenv("YOUTUBE_COOKIES_B64")
if cookies_b64:
    try:
        cookies_bytes = base64.b64decode(cookies_b64, validate=True)
        if not cookies_bytes:
            raise ValueError("decoded cookie file is empty")
        cookies_path = Path("/tmp/youtube-cookies.txt")
        cookies_path.write_bytes(cookies_bytes)
        cookies_path.chmod(0o600)
        config_values["cookiefile"] = str(cookies_path)
    except (ValueError, OSError) as exc:
        raise RuntimeError("YOUTUBE_COOKIES_B64 is invalid or could not be written") from exc

loaded_config = ConfigModel(**config_values)
"""Loaded from config file and environment secrets"""

WORKING_DIR = Path(loaded_config.working_directory)

DOWNLOAD_DIR = WORKING_DIR / "downloads"

TEMP_DIR = WORKING_DIR / "temps"


PYPROJECT_DOT_TOML_PATH = PROJECT_DIR / "pyproject.toml"

pyproject_dot_toml_details = tomllib.load(open(PYPROJECT_DOT_TOML_PATH, "rb"))
