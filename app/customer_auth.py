"""Customer sign-in using Firebase Authentication (Google, phone and GitHub)."""
import hashlib
import json
import os
import secrets
from datetime import datetime, timezone

import firebase_admin
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from firebase_admin import auth as firebase_auth, credentials
from sqlmodel import Session, select

from app.db import CustomerAccount, CustomerAPIKey, CustomerUsage, engine
from app.utils import utc_now

router = APIRouter(prefix="/api/auth", tags=["customer-auth"])


def _firebase_app():
    try:
        return firebase_admin.get_app()
    except ValueError:
        raw = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")
        if not raw:
            raise HTTPException(status_code=503, detail="Customer login is not configured: Firebase service account is missing.")
        try:
            return firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Firebase service account configuration is invalid.") from exc


def _verified_user(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sign in required.")
    try:
        return firebase_auth.verify_id_token(authorization.removeprefix("Bearer ").strip(), app=_firebase_app(), check_revoked=True)
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Your sign-in session is invalid or expired.") from exc


@router.get("/config")
def auth_config():
    keys = ("FIREBASE_WEB_API_KEY", "FIREBASE_AUTH_DOMAIN", "FIREBASE_PROJECT_ID", "FIREBASE_APP_ID")
    values = {key: os.getenv(key, "") for key in keys}
    if not all(values.values()):
        raise HTTPException(status_code=503, detail="Customer login setup is incomplete.")
    return {"apiKey": values["FIREBASE_WEB_API_KEY"], "authDomain": values["FIREBASE_AUTH_DOMAIN"], "projectId": values["FIREBASE_PROJECT_ID"], "appId": values["FIREBASE_APP_ID"]}


@router.post("/session")
def create_customer_session(user=Depends(_verified_user)):
    uid = user.get("uid")
    if not uid:
        raise HTTPException(status_code=401, detail="Provider did not return a user ID.")
    provider = user.get("firebase", {}).get("sign_in_provider", "unknown")
    with Session(engine) as session:
        account = session.get(CustomerAccount, uid)
        if account is None:
            account = CustomerAccount(uid=uid, email=user.get("email"), display_name=user.get("name") or user.get("email") or "SMART BOY API User", provider=provider, credits_remaining=2000)
            session.add(account)
        else:
            account.email = user.get("email") or account.email
            account.display_name = user.get("name") or account.display_name
            account.provider = provider
            account.updated_at = utc_now()
        session.commit()
        session.refresh(account)
        return {"status": "ok", "user": {"display_name": account.display_name, "email": account.email, "provider": account.provider, "credits_remaining": account.credits_remaining}}


@router.get("/me")
def customer_me(user=Depends(_verified_user)):
    with Session(engine) as session:
        account = session.get(CustomerAccount, user["uid"])
        if account is None:
            raise HTTPException(status_code=404, detail="Customer account not found. Sign in again.")
        return {"display_name": account.display_name, "email": account.email, "provider": account.provider, "credits_remaining": account.credits_remaining}


class CreateCustomerKeyPayload(BaseModel):
    name: str = Field(default="SMART MUSIC BOT", min_length=1, max_length=80)


@router.get("/usage")
def customer_usage(user=Depends(_verified_user)):
    """Return persisted successful download counts for the signed-in customer."""
    with Session(engine) as session:
        account = session.get(CustomerAccount, user["uid"])
        if account is None:
            raise HTTPException(status_code=404, detail="Customer account not found. Sign in again.")
        usage = session.get(CustomerUsage, user["uid"])
        audio = usage.audio_downloads if usage else 0
        video = usage.video_downloads if usage else 0
        total = audio + video
        allowance = account.credits_remaining + total
        return {
            "metering_enabled": True,
            "total_credits": allowance,
            "audio_downloads": audio,
            "video_downloads": video,
            "used": total,
            "remaining": account.credits_remaining,
            "progress_percent": min(round(total * 100 / allowance, 1), 100),
        }


@router.get("/keys")
def list_customer_keys(user=Depends(_verified_user)):
    """List keys belonging only to the signed-in customer."""
    with Session(engine) as session:
        rows = session.exec(
            select(CustomerAPIKey)
            .where(CustomerAPIKey.uid == user["uid"])
            .order_by(CustomerAPIKey.id.desc())
        ).all()
        return {"keys": [
            {
                "id": row.id,
                "name": row.name,
                "prefix": row.prefix,
                "created_at": row.created_at.isoformat(),
                "revoked": row.revoked_at is not None,
            }
            for row in rows
        ]}


@router.post("/keys")
def create_customer_key(payload: CreateCustomerKeyPayload, user=Depends(_verified_user)):
    """Create a customer-owned key. The plaintext is returned only once."""
    with Session(engine) as session:
        account = session.get(CustomerAccount, user["uid"])
        if account is None:
            raise HTTPException(status_code=404, detail="Customer account not found. Sign in again.")
        active = session.exec(
            select(CustomerAPIKey).where(
                CustomerAPIKey.uid == user["uid"],
                CustomerAPIKey.revoked_at.is_(None),
            )
        ).all()
        if len(active) >= 5:
            raise HTTPException(status_code=409, detail="You can have up to 5 active API keys. Revoke one before creating another.")
        raw_key = "sm_live_" + secrets.token_urlsafe(32)
        prefix = raw_key[:16]
        row = CustomerAPIKey(
            uid=user["uid"],
            name=payload.name.strip(),
            prefix=prefix,
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return {
            "id": row.id,
            "name": row.name,
            "api_key": raw_key,
            "prefix": prefix,
            "warning": "Copy this key now. It cannot be displayed again.",
        }


@router.delete("/keys/{key_id}")
def revoke_customer_key(key_id: int, user=Depends(_verified_user)):
    """Revoke a key only when it belongs to the signed-in customer."""
    with Session(engine) as session:
        row = session.get(CustomerAPIKey, key_id)
        if row is None or row.uid != user["uid"]:
            raise HTTPException(status_code=404, detail="API key not found.")
        if row.revoked_at is None:
            row.revoked_at = datetime.now(timezone.utc)
            session.add(row)
            session.commit()
        return {"status": "revoked", "id": key_id}
