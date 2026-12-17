"""Permission for one enquiry review and up to two reminders."""
from datetime import datetime, timezone

from app.market_strategy import get_market, market_validation_complete, VALIDATION_CHECK_KEYS
from app.followup_scheduler import cancel_follow_ups
from app.lead_engine import is_valid_public_email

SOURCE = "verified_customer_portal_v1"
NOTICE = ("I represent a business in the selected country or territory and want Revenue Engine to email me "
          "about improving enquiry follow-up, including up to two reminders. "
          "I can withdraw in my account or reply STOP at any time.")


def permitted(lead, recipient):
    return bool(
        lead and lead["email_marketing_consent"] == 1
        and lead["email_marketing_consent_source"] == SOURCE
        and lead["email_marketing_consent_at"]
        and lead["email_marketing_consent_evidence"] == NOTICE + " " + lead["country"] + " " + recipient.strip().lower()
        and (lead["email"] or "").strip().lower() == recipient.strip().lower()
    )


def validated(conn, country):
    row = conn.execute("SELECT * FROM market_validations WHERE country=?", (country,)).fetchone()
    return bool(row and row["status"] == "VALIDATED" and row["validated_at"]
                and market_validation_complete({k: row[k] == 1 for k in VALIDATION_CHECK_KEYS},
                                               row["evidence_notes"]))


def preference(conn, email):
    lead = conn.execute("SELECT * FROM leads WHERE lower(trim(email))=?", (email,)).fetchone()
    blocked = conn.execute("SELECT 1 FROM suppressions WHERE lower(trim(email))=?", (email,)).fetchone()
    if blocked:
        return "stopped"
    if permitted(lead, email):
        return "active"
    return "available"


def change_preference(conn, email, action, business="", country=""):
    """Caller supplies the verified account address and commits the transaction."""
    now = datetime.now(timezone.utc).isoformat()
    if action == "withdraw":
        conn.execute(
            """INSERT INTO suppressions(email,reason,source) VALUES (?,'unsubscribed',?)
               ON CONFLICT(email) DO NOTHING""", (email, SOURCE))
        conn.execute(
            """UPDATE leads SET email_marketing_consent=0,updated_at=?
               WHERE lower(trim(email))=?""", (now, email))
        for row in conn.execute("SELECT id FROM leads WHERE lower(trim(email))=?", (email,)).fetchall():
            cancel_follow_ups(conn, row["id"], reason="portal_unsubscribe", commit=False)
        return
    if action != "subscribe" or not is_valid_public_email(email):
        raise ValueError("A valid business email is required.")
    if not country:
        raise ValueError("Select your business location.")
    country = get_market(country).country
    evidence = NOTICE + " " + country + " " + email
    if not 2 <= len(business) <= 100 or not business.isprintable() or any(c in business for c in "<>@/"):
        raise ValueError("Enter a business name of 2–100 characters without links or markup.")
    if preference(conn, email) != "available":
        return
    # Never reset terminal states or replace a previously recorded business.
    conn.execute(
        """INSERT INTO leads(business_name,email,country,state,qualification,
           email_marketing_consent,email_marketing_consent_at,
           email_marketing_consent_source,email_marketing_consent_evidence)
           VALUES (?,?,?,'QUALIFIED','requested_enquiry_review',1,?,?,?)
           ON CONFLICT DO NOTHING""", (business, email, country, now, SOURCE, evidence))
    conn.execute(
        """UPDATE leads SET email_marketing_consent=1,email_marketing_consent_at=?,
           email_marketing_consent_source=?,email_marketing_consent_evidence=?,updated_at=?
           WHERE lower(trim(email))=? AND country=? AND state IN ('DISCOVERED','QUALIFIED')
           AND email_marketing_consent=0
           AND NOT EXISTS (SELECT 1 FROM suppressions WHERE lower(trim(email))=?)""",
        (now, SOURCE, evidence, now, email, country, email))
    if preference(conn, email) != "active":
        raise ValueError("We could not subscribe this address. Please contact support.")
