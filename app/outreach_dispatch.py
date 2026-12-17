"""One bounded send per authenticated GitHub job step. No caller-supplied recipients."""
from datetime import datetime, timezone
import os
import re

from app.config import settings
from app.database import connect

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://app.sanchit-agarwal.me/internal/outreach"
REPO = "Sanchit3133/Revenue-Engine"
BRANCH = "refs/heads/main"
WORKFLOW = REPO + "/.github/workflows/automated-acquisition-cycle.yml@" + BRANCH


def authenticate(token):
    # Reject unrelated callers before fetching a signing key. Only signed
    # claims from the fixed GitHub issuer can authorize a dispatch.
    if not token or len(token) > 16384 or token.count(".") != 2:
        return None
    import jwt
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            return None
        keys = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=4)
        key = keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=ISSUER,
                            audience=AUDIENCE, options={"require": ["iat", "exp", "jti"]})
    except (jwt.PyJWTError, ValueError, TypeError):
        return None
    return authorized_claims(claims)


def authorized_claims(claims):
    expected = {"repository": REPO, "repository_id": "1361249936", "ref": BRANCH,
                "workflow_ref": WORKFLOW, "sub": "repo:" + REPO + ":ref:" + BRANCH,
                "run_attempt": "1"}
    if any(claims.get(k) != v for k, v in expected.items()):
        return None
    if claims.get("event_name") not in ("schedule", "workflow_dispatch"):
        return None
    if not re.fullmatch(r"[0-9]{1,24}", str(claims.get("run_id", ""))):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", str(claims.get("jti", ""))):
        return None
    return str(claims["run_id"]), str(claims["jti"])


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
    if count >= min(5, settings.campaign_limit):
        return False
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
        if not reserve(conn, run, token_id, datetime.now(timezone.utc)):
            return {"status": "blocked"}, 409
    result = run_cycle(country="India", live=True, max_new=1)
    failed = bool(result["failed_or_blocked"] or result["live_send_block"])
    outcome = "failed" if failed else ("accepted" if result["accepted_by_provider"] else "idle")
    with connect() as conn:
        conn.execute("UPDATE outreach_dispatch SET outcome=? WHERE token_id=?", (outcome, token_id))
        conn.commit()
    return {"status": outcome}, 409 if failed else 200
