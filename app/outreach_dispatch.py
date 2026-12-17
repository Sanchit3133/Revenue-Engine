"""One bounded send per authenticated GitHub job step. No caller-supplied recipients."""
from datetime import datetime, timezone
import os
import re

from app.config import settings
from app.database import connect
from app.marketing import NOTICE, SOURCE, validated

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://app.sanchit-agarwal.me/internal/outreach"
REPO = "Sanchit3133/Revenue-Engine"
BRANCH = "refs/heads/main"
WORKFLOW_PATH = "/.github/workflows/automated-acquisition-cycle.yml@"
WORKFLOW = REPO + WORKFLOW_PATH + BRANCH
IMMUTABLE_REPO = "Sanchit3133@104046011/Revenue-Engine@1361249936"


def authenticate(token, *, verify_only=False):
    # Reject unrelated callers before fetching a signing key. Only signed
    # claims from the fixed GitHub issuer can authorize a dispatch.
    if not token or len(token) > 16384 or token.count(".") != 2:
        return None
    import jwt
    audience = AUDIENCE + "/verification" if verify_only else AUDIENCE
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            return None
        keys = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=4)
        key = keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=ISSUER,
                            audience=audience, options={"require": ["iat", "exp", "jti"]})
    except (jwt.PyJWTError, ValueError, TypeError):
        return None
    return authorized_claims(claims, verify_only=verify_only)


def authorized_claims(claims, *, verify_only=False):
    # Only the isolated verification audience can exercise a non-main ref.
    ref = os.getenv("GITHUB_REF", BRANCH) if verify_only else BRANCH
    expected = {"repository": REPO, "repository_id": "1361249936", "ref": ref,
                "repository_owner_id": "104046011",
                "workflow_ref": REPO + WORKFLOW_PATH + ref,
                "sub": "repo:" + IMMUTABLE_REPO + ":ref:" + ref,
                "run_attempt": "1"}
    if any(claims.get(k) != v for k, v in expected.items()):
        return None
    events = ("push",) if verify_only else ("schedule", "workflow_dispatch")
    if claims.get("event_name") not in events:
        return None
    if not re.fullmatch(r"[0-9]{1,24}", str(claims.get("run_id", ""))):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", str(claims.get("jti", ""))):
        return None
    return str(claims["run_id"]), str(claims["jti"])


def next_country(conn, now):
    # Reminders due first, then oldest opted-in request across reviewed markets.
    rows = conn.execute(
        """SELECT l.country, MIN(CASE WHEN f.id IS NULL THEN 1 ELSE 0 END) AS priority,
                  MIN(COALESCE(f.due_at,l.email_marketing_consent_at)) AS since
           FROM leads l JOIN market_validations m ON m.country=l.country
           LEFT JOIN follow_up_schedule f ON f.lead_id=l.id AND f.status='SCHEDULED' AND f.due_at<=?
           WHERE m.status='VALIDATED' AND l.email_marketing_consent=1
             AND l.email_marketing_consent_at IS NOT NULL AND l.email_marketing_consent_source=?
             AND l.email_marketing_consent_evidence=(? || l.country || ' ' || lower(trim(l.email)))
             AND NOT EXISTS (SELECT 1 FROM suppressions s WHERE lower(trim(s.email))=lower(trim(l.email)))
             AND ((l.state='QUALIFIED' AND NOT EXISTS (SELECT 1 FROM outreach o WHERE o.lead_id=l.id))
                  OR (l.state IN ('CONTACTED','DELIVERED') AND f.id IS NOT NULL))
           GROUP BY l.country ORDER BY priority,since,l.country""",
        (now.isoformat(), SOURCE, NOTICE + " ")).fetchall()
    return next((r["country"] for r in rows if validated(conn, r["country"])), None)


def run_limit(conn, now):
    """Increase only on recent, matched, distinct recipients with genuine interest."""
    from datetime import timedelta
    cutoff = (now - timedelta(days=30)).date().isoformat()
    risk = conn.execute(
        """SELECT 1 FROM email_events e JOIN outreach o
           ON e.provider_message_id=o.provider_message_id AND e.provider=o.provider
           WHERE e.created_at>=? AND e.event_type IN
           ('spam','complaint','hard_bounce','hard_bounced','hardbounce','invalid','blocked',
            'invalid_email','unsubscribed','unsubscribe') LIMIT 1""", (cutoff,)).fetchone()
    if risk:
        return min(5, settings.campaign_limit)
    row = conn.execute(
        """SELECT count(DISTINCT o.lead_id),
                  count(DISTINCT CASE WHEN r.id IS NOT NULL THEN o.lead_id END)
           FROM outreach o JOIN leads l ON l.id=o.lead_id
           JOIN email_events e ON e.provider_message_id=o.provider_message_id AND e.provider=o.provider
           LEFT JOIN reply_events r ON r.lead_id=l.id AND lower(trim(r.from_email))=lower(trim(o.email))
                AND r.source='brevo_inbound_parse' AND r.intent='INTERESTED' AND r.received_at>=o.created_at
           WHERE o.status='SENT' AND o.provider='brevo' AND o.created_at>=?
             AND e.event_type='delivered' AND lower(trim(e.email))=lower(trim(o.email))
             AND l.email_marketing_consent=1 AND l.email_marketing_consent_source=?
             AND NOT EXISTS (SELECT 1 FROM suppressions s WHERE lower(trim(s.email))=lower(trim(o.email)))""",
        (cutoff, SOURCE)).fetchone()
    delivered, interested = row[0], row[1]
    limit = 10 if delivered >= 30 and interested >= 6 else 7 if delivered >= 10 and interested >= 2 else 5
    return min(limit, settings.campaign_limit, settings.daily_limit)


def reserve(conn, run, token_id, now):
    # All requests serialize briefly. A timeout after reservation requires
    # reconciliation, never a blind retry of a possibly accepted message.
    conn.execute("SELECT pg_advisory_xact_lock(1361249936)")
    last = conn.execute(
        "SELECT started_at,outcome FROM outreach_dispatch ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    if last and (last["outcome"] not in ("accepted", "idle") or
                 (now - datetime.fromisoformat(last["started_at"])).total_seconds() < 8):
        return False
    count = conn.execute("SELECT count(*) FROM outreach_dispatch WHERE run_id=?", (run,)).fetchone()[0]
    if count >= run_limit(conn, now):
        return None
    claim = conn.execute(
        """INSERT INTO outreach_dispatch(token_id,run_id,slot,started_at)
           VALUES (?,?,?,?) ON CONFLICT DO NOTHING""",
        (token_id, run, count + 1, now.isoformat()))
    conn.commit()
    return claim.rowcount == 1


def dispatch(token):
    if (os.getenv("REVENUE_ENGINE_AUTOMATION_ENABLED") != "true"
            or os.getenv("OUTREACH_REPLY_VERIFIED") != "true"
            or settings.database_backend != "postgresql" or settings.email_provider != "brevo"
            or not settings.brevo_reply_to or not settings.brevo_webhook_token
            or not settings.market_validation_required
            or (settings.public_app_url or "").rstrip("/") + "/internal/outreach" != AUDIENCE):
        return {"status": "disabled"}, 503
    identity = authenticate(token)
    if not identity:
        return {"status": "unauthorized"}, 401
    from scripts.run_automated_cycle import run_cycle
    run, token_id = identity
    with connect() as conn:
        now = datetime.now(timezone.utc)
        if os.getenv("REPLY_SYNC_TOKEN"):
            from app.reply_sync import fresh, campaign_address
            if not campaign_address(settings.brevo_reply_to) or not fresh(conn, now):
                return {"status": "reply_sync_required"}, 503
        country = next_country(conn, now)
        if not country:
            return {"status": "idle"}, 200
        reserved = reserve(conn, run, token_id, now)
        if reserved is None:
            return {"status": "idle"}, 200
        if not reserved:
            return {"status": "blocked"}, 409
    result = run_cycle(country=country, live=True, max_new=1)
    failed = bool(result["failed_or_blocked"] or result["live_send_block"])
    outcome = "failed" if failed else ("accepted" if result["accepted_by_provider"] else "idle")
    with connect() as conn:
        conn.execute("UPDATE outreach_dispatch SET outcome=? WHERE token_id=?", (outcome, token_id))
        conn.commit()
    return {"status": outcome}, 409 if failed else 200
