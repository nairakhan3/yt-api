# Cloudflare gateway for SMART MUSIC API

This repository contains a Python/FastAPI origin API. Cloudflare Workers cannot run this repository's FastAPI server as a normal Wrangler Worker entrypoint. The Worker in `cloudflare/worker.js` is a small HTTPS gateway in front of the Python API; keep the Python app deployed on a Python-capable host.

## Cloudflare Worker setup

1. In Cloudflare Workers & Pages, create or connect the Worker named `smart-music-api` to this repository.
2. Set the build/deploy command to `npx wrangler deploy` and make sure the repository root is the build directory.
3. In Worker > Settings > Variables and Secrets, add:
   - `ORIGIN_API_URL` as a normal variable: the HTTPS base URL of the deployed FastAPI origin, with no trailing slash (for example, `https://your-python-api.example.com`).
   - `API_ACCESS_KEY` as a **Secret**: a long, random key that clients will send in the `X-API-Key` header.
4. Deploy the Worker.

Do not commit API keys, cookies, or other secrets to GitHub. Cloudflare documents that sensitive values should be stored as Worker secrets: https://developers.cloudflare.com/workers/configuration/secrets/

## Routes

- `GET /healthz` checks the gateway configuration (does not check whether the origin is healthy).
- `/api/*` forwards the request to the same path on `ORIGIN_API_URL`, after checking `X-API-Key`.

Example: `https://<worker-domain>/api/v1/search?query=...`

The Python origin must expose the matching route. The gateway does not add API-key billing, usage statistics, or a key-management dashboard; those require a separate backend/database implementation.

## Important

This Worker is only the gateway. It does not execute Python, yt-dlp, FFmpeg, downloads, or WebSockets by itself. Keep those features on the Python origin. Test the origin's API docs and health endpoint directly before routing production bot traffic through this Worker.
