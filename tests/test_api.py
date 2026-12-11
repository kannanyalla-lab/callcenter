import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.whatsapp import parse_webhook, verify_signature
from app.main import app
from tests.conftest import FakeClaude, text_block

ADMIN = {"X-Admin-Key": "test-admin"}


@pytest.fixture
def client():
    return TestClient(app)


def _wa_payload(text="hi", phone_number_id="PNID1", sender="919111111111", mid="wamid.A"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": phone_number_id},
            "contacts": [{"wa_id": sender, "profile": {"name": "Anil"}}],
            "messages": [{"from": sender, "id": mid, "type": "text", "text": {"body": text}}],
        }}]}],
    }


def _signed(body: bytes, secret="test-secret"):
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
            "Content-Type": "application/json"}


def test_signature_check():
    body = b'{"a":1}'
    assert verify_signature(body, _signed(body)["X-Hub-Signature-256"], "test-secret")
    assert not verify_signature(body, _signed(body, "wrong")["X-Hub-Signature-256"], "test-secret")
    assert not verify_signature(body, None, "test-secret")
    assert not verify_signature(body, _signed(body)["X-Hub-Signature-256"], "")


def test_parse_skips_status_updates():
    status_only = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "P"}, "statuses": [{"id": "x"}]}}]}]}
    assert parse_webhook(status_only) == []
    msgs = parse_webhook(_wa_payload("namaskaram"))
    assert len(msgs) == 1 and msgs[0].text == "namaskaram" and msgs[0].profile_name == "Anil"


def test_webhook_verification(client):
    r = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "test-verify", "hub.challenge": "42"})
    assert r.status_code == 200 and r.text == "42"
    r = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"})
    assert r.status_code == 403


def test_webhook_rejects_bad_signature(client):
    body = json.dumps(_wa_payload()).encode()
    r = client.post("/webhooks/whatsapp", content=body, headers=_signed(body, "wrong"))
    assert r.status_code == 401


def test_webhook_end_to_end(client, tenant, monkeypatch):
    sent = []
    monkeypatch.setattr("app.channels.whatsapp.WhatsAppOutbox.send_text", lambda self, to, text: sent.append((to, text)))
    fake = FakeClaude([([text_block("Namaskaram! How can I help?")], "end_turn")])
    monkeypatch.setattr("app.agent.runner.default_messages_client", lambda: fake)

    body = json.dumps(_wa_payload("namaskaram")).encode()
    r = client.post("/webhooks/whatsapp", content=body, headers=_signed(body))
    assert r.status_code == 200
    assert sent == [("919111111111", "Namaskaram! How can I help?")]

    # Meta retries the same delivery: no second reply.
    client.post("/webhooks/whatsapp", content=body, headers=_signed(body))
    assert len(sent) == 1


def test_admin_requires_key(client):
    assert client.get("/admin/tenants").status_code == 401
    assert client.get("/admin/tenants", headers={"X-Admin-Key": "bad"}).status_code == 401


def test_admin_setup_and_dev_chat(client, monkeypatch):
    r = client.post("/admin/tenants", headers=ADMIN, json={
        "name": "Lakeside Hospital", "slug": "lakeside", "languages": ["ml", "en", "ta"],
        "knowledge": "Parking available.", "whatsapp_access_token": "secret-token",
    })
    assert r.status_code == 201
    t = r.json()
    assert "whatsapp_access_token" not in t and t["languages"] == ["ml", "en", "ta"]
    r = client.patch(f"/admin/tenants/{t['id']}", headers=ADMIN, json={"voice_numbers": ["914712345678"], "staff_phone": "+914712000000"})
    assert r.json()["voice_numbers"] == ["914712345678"] and r.json()["staff_phone"] == "+914712000000"
    assert client.get(f"/admin/tenants/{t['id']}/calls", headers=ADMIN).json() == []

    r = client.post(f"/admin/tenants/{t['id']}/doctors", headers=ADMIN, json={
        "name": "Dr Ravi", "department": "Orthopaedics", "slot_minutes": 20,
        "sessions": [{"weekday": 0, "start": "10:00", "end": "12:00"}],
    })
    assert r.status_code == 201 and r.json()["sessions"] == [{"weekday": 0, "start": "10:00", "end": "12:00"}]

    bad = client.post(f"/admin/tenants/{t['id']}/doctors", headers=ADMIN, json={
        "name": "X", "department": "Y", "sessions": [{"weekday": 0, "start": "12:00", "end": "10:00"}]})
    assert bad.status_code == 422

    fake = FakeClaude([([text_block("Hello from Lakeside!")], "end_turn")])
    monkeypatch.setattr("app.agent.runner.default_messages_client", lambda: fake)
    r = client.post(f"/dev/tenants/{t['id']}/chat", headers=ADMIN, json={"text": "hi"})
    assert r.status_code == 200 and r.json()["replies"] == ["Hello from Lakeside!"]

    convs = client.get(f"/admin/tenants/{t['id']}/conversations", headers=ADMIN).json()
    msgs = client.get(f"/admin/conversations/{convs[0]['id']}/messages", headers=ADMIN).json()
    assert [m["sender"] for m in msgs] == ["patient", "agent"]
