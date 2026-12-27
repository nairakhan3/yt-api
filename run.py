"""Pterodactyl/VisiHost launcher for the FastAPI application."""

import os

import uvicorn


def main() -> None:
    host = "0.0.0.0"
    port = int(os.getenv("SERVER_PORT") or os.getenv("PORT") or "8000")
    uvicorn.run("app:app", host=host, port=port, proxy_headers=True)


if __name__ == "__main__":
    main()
