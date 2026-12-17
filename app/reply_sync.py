"""Private Gmail adapter. Never expose recipients or message IDs to the caller."""
from datetime import datetime, timezone
import hashlib
import os
import re

from app.brevo_inbound import process_brevo_inbound


def campaign_address(address):
    if not os.getenv("REPLY_SYNC_TOKEN"):
        return address
    if not re.fullmatch(r"[a-zA-Z0-9.]+@gmail\.com", address or "", re.I):
        return None
    return address.replace("@", "+replies@")


def fresh(conn, now):
    row = conn.execute(
        "SELECT created_at FROM module_runs WHERE module='gmail_reply_sync' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    try:
        age = (now - datetime.fromisoformat(row[0])).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= age <= 1200


def receive(conn, data):
    if data == {"heartbeat": True} and data["heartbeat"] is True:
        now = datetime.now(timezone.utc).isoformat()
        if not conn.execute(
            "UPDATE module_runs SET created_at=? WHERE module='gmail_reply_sync'", (now,)
        ).rowcount:
            conn.execute(
                """INSERT INTO module_runs(module,status,summary,log_text,created_at)
                   VALUES ('gmail_reply_sync','success','Completed mailbox scan','',?)""", (now,)
            )
        conn.commit()
        return {"accepted": True}, 200

    digest = data.get("digest")
    if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
            or data.keys() - {"digest", "body"}):
        return {"matched": False}, 400
    body = data.get("body")
    if "body" in data and (not isinstance(body, str) or not body.strip() or len(body) > 12000):
        return {"matched": False}, 400
    # Optional owner-only smoke test pinned to one recipient and one sent message.
    # No lead, campaign, suppression or conversion records are created.
    if digest == os.getenv("REPLY_PROBE_DIGEST"):
        if body is not None:
            from app.replies import classify_reply
            from app.brevo_inbound import _plain_body
            intent = classify_reply("", _plain_body({"TextBody": body}))
            conn.execute(
                """INSERT INTO module_runs(module,status,summary,log_text)
                   VALUES ('gmail_reply_probe','success',?,'')""", (intent.value,)
            )
            conn.commit()
        return {"matched": True}, 200
    match = None
    rows = conn.execute(
        """SELECT lower(trim(o.email)), lower(trim(o.provider_message_id))
           FROM outreach o JOIN leads l ON l.id=o.lead_id
           WHERE lower(o.provider)='brevo' AND o.status='SENT'
             AND lower(trim(o.email))=lower(trim(l.email))
             AND o.provider_message_id IS NOT NULL"""
    ).fetchall()
    for email, reference in rows:
        ref = reference.strip(" <>")
        if not email or not ref or hashlib.sha256(f"{email}\n{ref}".encode()).hexdigest() != digest:
            continue
        if match is not None:
            return {"matched": False}, 200
        match = {"From": email, "InReplyTo": ref}
    if match is None or body is None:
        return {"matched": match is not None}, 200
    stats = process_brevo_inbound(conn, {"items": [{**match, "TextBody": body}]})
    return {"matched": stats["matched"] == 1}, 200
