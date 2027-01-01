"""Razorpay one-time credit top-ups with server-side verification."""
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone

import requests
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlmodel import Session

from app.customer_auth import _verified_user
from app.db import CustomerAccount, PaymentOrder, engine

router = APIRouter(prefix="/api/payments", tags=["payments"])
PLANS = {
    "starter_5000": {"amount_paise": 5000, "credits": 5000, "label": "5,000 credits"},
    "pro_10000": {"amount_paise": 10000, "credits": 10000, "label": "10,000 credits"},
}


def _credentials():
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not key_id or not key_secret:
        raise HTTPException(status_code=503, detail="Razorpay Live keys are not configured.")
    return key_id, key_secret


class CreateOrderPayload(BaseModel):
    plan_id: str = Field(min_length=1, max_length=32)


class VerifyPaymentPayload(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@router.get("/config")
def payment_config(user=Depends(_verified_user)):
    key_id, _ = _credentials()
    return {"key_id": key_id, "currency": "INR", "plans": PLANS}


@router.post("/order")
def create_order(payload: CreateOrderPayload, user=Depends(_verified_user)):
    plan = PLANS.get(payload.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Unknown credit pack.")
    key_id, key_secret = _credentials()
    uid = user.get("uid")
    with Session(engine) as session:
        if session.get(CustomerAccount, uid) is None:
            raise HTTPException(status_code=404, detail="Customer account not found.")
    try:
        response = requests.post(
            "https://api.razorpay.com/v1/orders",
            auth=(key_id, key_secret),
            json={
                "amount": plan["amount_paise"],
                "currency": "INR",
                "receipt": ("smapi_" + hashlib.sha256((uid + payload.plan_id + str(datetime.now(timezone.utc).timestamp())).encode()).hexdigest()[:24]),
                "notes": {"uid": uid, "plan_id": payload.plan_id, "product": "SMART MUSIC API"},
            },
            timeout=20,
        )
        response.raise_for_status()
        order = response.json()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="Could not create Razorpay order. Please try again.") from exc
    with Session(engine) as session:
        session.add(PaymentOrder(order_id=order["id"], uid=uid, plan_id=payload.plan_id, amount_paise=plan["amount_paise"]))
        session.commit()
    return {"order_id": order["id"], "amount": plan["amount_paise"], "currency": "INR", "key_id": key_id, "name": "SMART MUSIC API", "description": plan["label"]}


def _confirm_and_credit(order_id: str, payment_id: str, amount: int, currency: str):
    key_id, key_secret = _credentials()
    try:
        response = requests.get(
            f"https://api.razorpay.com/v1/payments/{payment_id}",
            auth=(key_id, key_secret),
            timeout=20,
        )
        response.raise_for_status()
        payment = response.json()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="Could not verify payment with Razorpay.") from exc
    if payment.get("status") != "captured" or payment.get("order_id") != order_id:
        raise HTTPException(status_code=400, detail="Payment is not captured for this order.")
    if payment.get("amount") != amount or payment.get("currency") != currency:
        raise HTTPException(status_code=400, detail="Payment amount or currency does not match the order.")
    with Session(engine) as session:
        order = session.get(PaymentOrder, order_id)
        if order is None or order.amount_paise != amount:
            raise HTTPException(status_code=404, detail="Payment order not found.")
        plan = PLANS.get(order.plan_id)
        if not plan:
            raise HTTPException(status_code=400, detail="Order plan is invalid.")
        claim = session.exec(
            update(PaymentOrder)
            .where(PaymentOrder.order_id == order_id, PaymentOrder.payment_id.is_(None))
            .values(payment_id=payment_id, paid_at=datetime.now(timezone.utc))
        )
        if claim.rowcount == 0:
            existing = session.get(PaymentOrder, order_id)
            if existing and existing.payment_id == payment_id:
                return {"status": "already_processed", "credits_added": 0}
            raise HTTPException(status_code=409, detail="This order has already been processed.")
        account_update = session.exec(
            update(CustomerAccount)
            .where(CustomerAccount.uid == order.uid)
            .values(credits_remaining=CustomerAccount.credits_remaining + plan["credits"])
        )
        if account_update.rowcount != 1:
            session.rollback()
            raise HTTPException(status_code=404, detail="Customer account not found.")
        session.commit()
        return {"status": "success", "credits_added": plan["credits"]}


@router.post("/verify")
def verify_payment(payload: VerifyPaymentPayload, user=Depends(_verified_user)):
    key_id, key_secret = _credentials()
    with Session(engine) as session:
        order = session.get(PaymentOrder, payload.razorpay_order_id)
        if order is None or order.uid != user.get("uid"):
            raise HTTPException(status_code=404, detail="Payment order not found for this account.")
    expected = hmac.new(
        key_secret.encode(),
        f"{payload.razorpay_order_id}|{payload.razorpay_payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, payload.razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature.")
    return _confirm_and_credit(payload.razorpay_order_id, payload.razorpay_payment_id, order.amount_paise, "INR")


@router.post("/webhook")
async def razorpay_webhook(request: Request, x_razorpay_signature: str | None = Header(default=None)):
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Razorpay webhook secret is not configured.")
    raw = await request.body()
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not x_razorpay_signature or not hmac.compare_digest(expected, x_razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    try:
        event = json.loads(raw)
        if event.get("event") != "payment.captured":
            return {"status": "ignored"}
        payment = event["payload"]["payment"]["entity"]
        order_id = payment["order_id"]
        payment_id = payment["id"]
        amount = payment["amount"]
        currency = payment["currency"]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Malformed Razorpay webhook payload.") from exc
    result = _confirm_and_credit(order_id, payment_id, amount, currency)
    return {"status": result["status"]}
