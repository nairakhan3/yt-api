"""Customer sign-in using Firebase Authentication (Google, phone and GitHub)."""
import json
import os

import firebase_admin
from fastapi import APIRouter, Depends, Header, HTTPException
from firebase_admin import auth as firebase_auth, credentials
from sqlmodel import Session

from app.db import CustomerAccount, engine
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
            account = CustomerAccount(uid=uid, email=user.get("email"), display_name=user.get("name") or user.get("email") or "SMART BOY API User", provider=provider, credits_remaining=3000)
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
