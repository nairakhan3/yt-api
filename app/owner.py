"""Owner-only login endpoints for the SMART BOY API portal."""

import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/owner", tags=["owner"])


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


def _secret() -> bytes:
    value = os.getenv("ADMIN_SESSION_SECRET", "")
    if len(value) < 32:
        raise HTTPException(
            status_code=503,
            detail="Owner login is not configured. Set ADMIN_SESSION_SECRET.",
        )
    return value.encode()


def _sign(payload: str) -> str:
    signature = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(signature).decode().rstrip("=")


def _is_authenticated(request: Request) -> bool:
    token = request.cookies.get("smart_owner_session", "")
    try:
        payload, signature = token.rsplit(".", 1)
        if not hmac.compare_digest(signature, _sign(payload)):
            return False
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data.get("u") == os.getenv("ADMIN_USERNAME", "SMART BOY") and int(data.get("exp", 0)) > int(time.time())
    except Exception:
        return False


@router.post("/login")
def owner_login(payload: LoginPayload, response: Response):
    username = os.getenv("ADMIN_USERNAME", "SMART BOY")
    password = os.getenv("ADMIN_PASSWORD", "")
    if not password:
        raise HTTPException(status_code=503, detail="Owner password is not configured.")
    if not hmac.compare_digest(payload.username, username) or not hmac.compare_digest(payload.password, password):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    data = json.dumps({"u": username, "exp": int(time.time()) + 60 * 60 * 12}, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")
    response.set_cookie(
        "smart_owner_session",
        encoded + "." + _sign(encoded),
        max_age=60 * 60 * 12,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    return {"status": "ok", "username": username}


@router.get("/me")
def owner_me(request: Request):
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Login required.")
    return {"authenticated": True, "username": os.getenv("ADMIN_USERNAME", "SMART BOY")}


@router.post("/logout")
def owner_logout(response: Response):
    response.delete_cookie("smart_owner_session", path="/", secure=True, httponly=True, samesite="strict")
    return {"status": "ok"}
