"""Try a clinic's assistant without WhatsApp: POST a message, get the replies back.
Uses the real agent and booking, so it books real (test) appointments. Admin key required."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.admin import _get_tenant, require_admin
from app.conversations import handle_patient_message
from app.db import get_db

router = APIRouter(prefix="/dev", tags=["dev"], dependencies=[Depends(require_admin)])


class CaptureOutbox:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_text(self, to: str, text: str) -> None:
        self.sent.append({"to": to, "text": text})


class ChatIn(BaseModel):
    phone: str = Field(default="919999999999", pattern=r"^\d{8,15}$")
    text: str


@router.post("/tenants/{tenant_id}/chat")
def chat(tenant_id: int, body: ChatIn, db: Session = Depends(get_db)) -> dict:
    tenant = _get_tenant(db, tenant_id)
    outbox = CaptureOutbox()
    result = handle_patient_message(db, tenant, "dev", body.phone, body.text, outbox)
    return {
        "conversation_id": result.conversation_id,
        "replies": result.replies,
        "handed_off": result.handed_off,
        "sent": outbox.sent,  # everything that would have gone out, staff alerts included
    }
