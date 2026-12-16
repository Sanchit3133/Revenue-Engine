"""Send a single transactional summary after intake and mailbox verification."""
import json
import logging
from urllib.parse import urlsplit

from flask import url_for

from app.config import settings
from app.database import connect
from app.notifications import send_brevo_email
from app.services import get_service


def email_recommendation(public_id, customer_id):
    if not public_id or not customer_id:
        return
    try:
        _send(public_id, customer_id)
    except Exception:
        # Login and request submission must remain available during an outage.
        logging.exception("Recommendation email unavailable")


def _send(public_id, customer_id):
    base = (settings.public_app_url or "").strip().rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        return
    with connect() as conn:
        # Claim once under the consultation lock, including ambiguous provider outcomes.
        conn.execute("UPDATE consultation_submissions SET stage=stage WHERE public_id=? AND customer_id=?",
                     (public_id, customer_id))
        row = conn.execute(
            """SELECT c.data_json, u.email FROM consultation_submissions c
               JOIN customers u ON u.id=c.customer_id
               WHERE c.public_id=? AND u.id=? AND LOWER(TRIM(c.email))=u.email""",
            (public_id, customer_id),
        ).fetchone()
        if not row:
            return
        data = json.loads(row["data_json"])
        service = get_service(data.get("service_key"))
        if not service or not all(data.get(k) for k in (
            "contact_consent", "requirements_collected", "budget_disclosed", "request_description"
        )):
            return
        if conn.execute(
            "SELECT 1 FROM admin_audit WHERE action='recommendation_claimed' AND object_public_id=?",
            (public_id,),
        ).fetchone():
            return
        conn.execute(
            "INSERT INTO admin_audit(action,object_type,object_public_id) VALUES(?,?,?)",
            ("recommendation_claimed", "consultation", public_id),
        )
        conn.commit()
    link = base + url_for("client_requests.client_request", consultation=public_id)
    result = send_brevo_email(
        to_email=row["email"], subject="Your Revenue Engine service recommendation",
        body=(f"Recommended service for {data['business_name']}: {service.name}\n"
              f"{service.deliverables[0]}\n\nReview and edit your request:\n{link}\n\n"
              "Sign in with this email address. Scope and payment require separate confirmation."),
        timeout=6,
    )
    with connect() as conn:
        conn.execute(
            "UPDATE admin_audit SET details=? WHERE action='recommendation_claimed' AND object_public_id=?",
            ("accepted" if result.get("success") else "check_provider", public_id),
        )
        conn.commit()
