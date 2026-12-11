"""Meta WhatsApp Business Cloud API: webhook parsing, signature check, sending."""

import hashlib
import hmac
import logging
from dataclasses import dataclass

import httpx

from app.config import get_settings
from app.models import Tenant

log = logging.getLogger(__name__)


@dataclass
class InboundMessage:
    phone_number_id: str  # the clinic's WhatsApp number (identifies the tenant)
    from_phone: str  # sender, E.164 without +
    message_id: str
    text: str | None  # None for media we don't handle yet
    kind: str  # text | interactive | image | audio | ...
    profile_name: str | None = None


def verify_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Check X-Hub-Signature-256 ('sha256=<hex>') against the app secret."""
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.removeprefix("sha256="))


def parse_webhook(payload: dict) -> list[InboundMessage]:
    """Pull patient messages out of a webhook payload. Status updates (sent/delivered/read) are skipped."""
    out: list[InboundMessage] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            phone_number_id = (value.get("metadata") or {}).get("phone_number_id")
            if not phone_number_id:
                continue
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", []) or []}
            for msg in value.get("messages", []) or []:
                kind = msg.get("type", "unknown")
                text: str | None = None
                if kind == "text":
                    text = (msg.get("text") or {}).get("body")
                elif kind == "button":
                    text = (msg.get("button") or {}).get("text")
                elif kind == "interactive":
                    inter = msg.get("interactive") or {}
                    reply = inter.get("button_reply") or inter.get("list_reply") or {}
                    text = reply.get("title")
                out.append(InboundMessage(
                    phone_number_id=phone_number_id,
                    from_phone=msg.get("from", ""),
                    message_id=msg.get("id", ""),
                    text=text,
                    kind=kind,
                    profile_name=names.get(msg.get("from")),
                ))
    return out


class WhatsAppOutbox:
    """Sends free-form text from one clinic's number (valid inside the 24-hour customer window)."""

    def __init__(self, tenant: Tenant, http: httpx.Client | None = None):
        self.tenant = tenant
        self.http = http or httpx.Client(timeout=15)

    def send_text(self, to: str, text: str) -> None:
        self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text[:4096]},
        })

    def send_template(self, to: str, template: str, language: str, body_params: list[str]) -> None:
        """Send an approved template (works outside the 24-hour customer window)."""
        self._post({
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": template,
                "language": {"code": language},
                "components": [{
                    "type": "body",
                    # Template parameters may not contain newlines or tabs.
                    "parameters": [{"type": "text", "text": " ".join(p.split())[:1000]} for p in body_params],
                }],
            },
        })

    def _post(self, body: dict) -> None:
        s = get_settings()
        if not self.tenant.whatsapp_phone_number_id or not self.tenant.whatsapp_access_token:
            raise RuntimeError(f"Tenant {self.tenant.id} has no WhatsApp credentials")
        url = f"{s.whatsapp_api_base}/{s.whatsapp_api_version}/{self.tenant.whatsapp_phone_number_id}/messages"
        resp = self.http.post(
            url,
            headers={"Authorization": f"Bearer {self.tenant.whatsapp_access_token}"},
            json=body,
        )
        if resp.status_code >= 400:
            # 131047 = outside the 24h window; needs an approved template (milestone 1 follow-up).
            log.error("WhatsApp send failed (%s): %s", resp.status_code, resp.text[:500])
            resp.raise_for_status()
