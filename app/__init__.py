"""Youtube downloader API"""

import time
from contextlib import asynccontextmanager
from pathlib import Path

from a2wsgi import WSGIMiddleware
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import loaded_config, pyproject_dot_toml_details
from app.events import (
    create_temp_dirs,
    event_clear_previous_downloads,
    event_create_tables,
    event_delete_expired_extracted_info,
)
from app.models import ConfigModel
from app.static import static_app
from app.utils import logger

create_temp_dirs()

project_details = pyproject_dot_toml_details["project"]

from app.v1 import v1_router  # noqa: E402
from app.owner import router as owner_router  # noqa: E402
from app.customer_auth import router as customer_auth_router  # noqa: E402
from app.payments import router as payments_router  # noqa: E402
from app.legacy_compat import router as legacy_compat_router  # noqa: E402


@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup
    event_create_tables()
    event_delete_expired_extracted_info()

    yield

    # shutdown
    event_clear_previous_downloads()
    event_delete_expired_extracted_info()


app = FastAPI(
    title=loaded_config.api_title,
    version=project_details["version"],
    summary=project_details["description"],
    description=loaded_config.api_description,
    terms_of_service=str(loaded_config.api_terms_of_service),
    contact=loaded_config.contacts,
    license_info={
        "name": "GPLv3",
        "url": "https://raw.githubusercontent.com/Simatwa/"
        "youtube-downloader-api/refs/heads/main/LICENSE",
    },
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

app.include_router(v1_router, prefix="/api", tags=["v1"])
app.include_router(legacy_compat_router)
app.include_router(owner_router)
app.include_router(customer_auth_router)
app.include_router(payments_router)

if not loaded_config.static_server_url:
    app.mount("/static", WSGIMiddleware(static_app, workers=50))


@app.get("/api/config", include_in_schema=False)
def get_app_config() -> ConfigModel:
    """Get current running app configuration"""
    return loaded_config


@app.get("/api/health", include_in_schema=False)
def test_live():
    """Return a readable health status for uptime checks."""
    return {
        "status": "ok",
        "service": "yt-api",
        "message": "YouTube Downloader API is running",
    }


frontend_directory = (
    Path(loaded_config.frontend_dir)
    if loaded_config.frontend_dir
    else Path(__file__).resolve().parent.parent / "portal"
)

if frontend_directory.is_dir() and (frontend_directory / "index.html").is_file():
    logger.info(f"Serving frontend from {frontend_directory}")
    app.mount(
        "/",
        StaticFiles(directory=str(frontend_directory), html=True),
        name="portal",
    )
else:
    logger.info("Customer portal not found. Redirecting / to API docs")

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/api/docs")


@app.middleware("http")
async def add_process_time_header(request: Request, call_next):
    start = time.time()
    response: Response = await call_next(request)
    response.headers["X-Process-Time"] = str(time.time() - start)
    return response


@app.middleware("http")
async def add_cache_header(request: Request, call_next):
    """Set cache headers for successful responses."""
    response: Response = await call_next(request)
    if response.status_code == 200:
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        else:
            response.headers["Cache-Control"] = "public, max-age=300"
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)
