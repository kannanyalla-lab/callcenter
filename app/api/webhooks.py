"""Public webhooks. Meta calls these; they are authenticated by signature, not by admin key."""

import json
import logging
import threading
from collections import defaultdict

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from sqlalchemy import select

from app.channels.whatsapp import InboundMessage, WhatsAppOutbox, parse_webhook, verify_signature
from app.config import get_settings
from app.conversations import handle_patient_message, handle_staff_message
from app.db import new_session
from app.models import Tenant

log = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# One patient's messages are handled one at a time, so replies stay in order and the stored
# history is never written by two turns at once. In-process only; use a Redis lock once the
# app runs on more than one worker.
_sender_locks: defaultdict[tuple[str, str], threading.Lock] = defaultdict(threading.Lock)

UNSUPPORTED_REPLY = (
    "Sorry, I can only read text messages for now. Please type your message, or call the clinic."
)


@router.get("/whatsapp")
def verify_whatsapp(
    mode: str = Query(alias="hub.mode", default=""),
    token: str = Query(alias="hub.verify_token", default=""),
    challenge: str = Query(alias="hub.challenge", default=""),
) -> Response:
    if mode == "subscribe" and token and token == get_settings().whatsapp_verify_token:
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verification failed")


def process_whatsapp_message(msg: InboundMessage) -> None:
    """Runs after the webhook has returned 200, so Meta doesn't time out and retry."""
    with _sender_locks[(msg.phone_number_id, msg.from_phone)]:
        _process(msg)


def _process(msg: InboundMessage) -> None:
    db = new_session()
    try:
        tenant = db.scalar(
            select(Tenant).where(Tenant.whatsapp_phone_number_id == msg.phone_number_id, Tenant.active.is_(True))
        )
        if tenant is None:
            log.warning("WhatsApp message for unknown phone_number_id %s", msg.phone_number_id)
            return
        outbox = WhatsAppOutbox(tenant)
        if tenant.staff_whatsapp and msg.from_phone == tenant.staff_whatsapp:
            handle_staff_message(db, tenant, msg.text or "", outbox, external_id=msg.message_id)
            return
        if msg.text is None or not msg.text.strip():
            outbox.send_text(msg.from_phone, UNSUPPORTED_REPLY)
            return
        handle_patient_message(
            db, tenant, "whatsapp", msg.from_phone, msg.text, outbox, external_id=msg.message_id
        )
    except Exception:
        log.exception("Failed to process WhatsApp message %s", msg.message_id)
    finally:
        db.close()


@router.post("/whatsapp")
async def receive_whatsapp(request: Request, background: BackgroundTasks) -> dict:
    raw = await request.body()
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256"), get_settings().whatsapp_app_secret):
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON") from None
    for msg in parse_webhook(payload):
        background.add_task(process_whatsapp_message, msg)
    return {"ok": True}
