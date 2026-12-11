"""Create a demo clinic with three doctors, for local testing.

    python -m scripts.seed_demo
Then chat with it:
    curl -X POST localhost:8000/dev/tenants/1/chat -H "X-Admin-Key: $ADMIN_API_KEY" \
         -H 'Content-Type: application/json' -d '{"text": "Dr Meera-ude appointment venam naale"}'
"""

from datetime import time

from sqlalchemy import select

from app.db import create_all, new_session
from app.models import Availability, Doctor, Tenant

KNOWLEDGE = """\
Address: Demo Clinic, MG Road, Thiruvananthapuram 695001 (opposite the museum). Free parking.
OP hours: Monday to Saturday, 9 AM to 1 PM and 4 PM to 7 PM. Sunday closed except emergency.
Emergency department: open 24x7, call 108 or 0471-0000000.
Registration fee for new patients: Rs 100 (valid one year).
Payment: cash, UPI and cards. Insurance: cashless for Star Health, HDFC Ergo and Medi Assist (bring your card and ID).
Bring: previous prescriptions and reports, a photo ID.
Lab: open 7 AM to 7 PM. Fasting blood tests before 10 AM.
"""


def main() -> None:
    create_all()
    db = new_session()
    if db.scalar(select(Tenant).where(Tenant.slug == "demo")):
        print("Demo clinic already exists")
        return
    t = Tenant(name="Demo Clinic", slug="demo", languages=["ml", "en", "hi", "ta"], knowledge=KNOWLEDGE)
    db.add(t)
    db.flush()
    doctors = [
        ("Dr Meera Nair", "Cardiology", "MD, DM (Cardiology)", 600, 15, ["ml", "en"]),
        ("Dr Arjun Menon", "Orthopaedics", "MS (Ortho)", 500, 20, ["ml", "en", "hi"]),
        ("Dr Lakshmi Iyer", "Paediatrics", "MD (Paediatrics)", 400, 15, ["ml", "en", "ta"]),
    ]
    for name, dept, qual, fee, slot, langs in doctors:
        d = Doctor(tenant_id=t.id, name=name, department=dept, qualifications=qual,
                   consultation_fee=fee, slot_minutes=slot, languages=langs)
        d.availability = [
            Availability(weekday=w, start_time=start, end_time=end)
            for w in range(6)
            for start, end in ((time(9), time(13)), (time(16), time(19)))
        ]
        db.add(d)
    db.commit()
    print(f"Created demo clinic with id {t.id}")


if __name__ == "__main__":
    main()
