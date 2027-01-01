""""Owner-only login and API-key management endpoints."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlmodel import Field as SQLField, Session, SQLModel, select

from app.db import engine

router = APIRouter(prefix="/api/owner", tags=["owner"])


class OwnerAPIKey(SQLModel, table=True):
    id: int | None = SQLField(default=None, primary_key=True)
    name: str = SQLField(max_length=80)
    prefix: str = SQLField(index=True, max_length=20)
    key_hash: str = SQLField(index=True, max_length=64)
    created_at: datetime = SQLField(default_factory=lambda: datetime.now(timezone.utc))
    revoked_at: datetime | None = None


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


class CreateKeyPayload(BaseModel):
    name: str = Field(default="SMART MUSIC BOT", min_length=1, max_length=80)


def _secret() -> bytes:
    value = os.getenv("ADMIN_SESSION_SECRET", "")
    if len(value) < 32:
        raise HTTPException(status_code=503, detail="Owner login is not configured. Set ADMIN_SESSION_SECRET.")
    return value.encode()


def _sign(payload: str) -> str:
    return base64.urlsafe_b64encode(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()).decode().rstrip("=")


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


def _require_owner(request: Request):
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Owner login required.")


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
    response.set_cookie("smart_owner_session", encoded + "." + _sign(encoded), max_age=60 * 60 * 12, httponly=True, secure=True, samesite="strict", path="/")
    return {"status": "ok", "username": username}


@router.get("/me")
def owner_me(request: Request):
    _require_owner(request)
    return {"authenticated": True, "username": os.getenv("ADMIN_USERNAME", "SMART BOY")}


@router.post("/logout")
def owner_logout(response: Response):
    response.delete_cookie("smart_owner_session", path="/", secure=True, httponly=True, samesite="strict")
    return {"status": "ok"}


@router.get("/keys")
def list_owner_keys(request: Request):
    _require_owner(request)
    with Session(engine) as session:
        rows = session.exec(select(OwnerAPIKey).order_by(OwnerAPIKey.id.desc())).all()
        return {"keys": [{"id": row.id, "name": row.name, "prefix": row.prefix, "created_at": row.created_at.isoformat(), "revoked": row.revoked_at is not None} for row in rows]}


@router.post("/keys")
def create_owner_key(payload: CreateKeyPayload, request: Request):
    _require_owner(request)
    raw_key = "sb_live_" + secrets.token_urlsafe(32)
    prefix = raw_key[:16]
    row = OwnerAPIKey(name=payload.name.strip(), prefix=prefix, key_hash=hashlib.sha256(raw_key.encode()).hexdigest())
    with Session(engine) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
        return {"id": row.id, "name": row.name, "api_key": raw_key, "prefix": prefix, "warning": "Copy this key now. It cannot be displayed again."}


@router.delete("/keys/{key_id}")
def revoke_owner_key(key_id: int, request: Request):
    _require_owner(request)
    with Session(engine) as session:
        row = session.get(OwnerAPIKey, key_id)
        if row is None:
            raise HTTPException(status_code=404, detail="API key not found.")
        if row.revoked_at is None:
            row.revoked_at = datetime.now(timezone.utc)
            session.add(row)
            session.commit()
        return {"status": "revoked", "id": key_id}
