"""Passwordless customer sign-in and customer history portal."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

from app.countries import COUNTRIES
from app.marketing import NOTICE, change_preference, preference
from app.web.recommendation_email import email_recommendation

from flask import Blueprint, abort, redirect, render_template, request, session, url_for

from app.config import settings
from app.database import connect
from app.notifications import send_brevo_email

customer_bp = Blueprint("customer", __name__, template_folder="templates")


def _normalise_email(value: str) -> str:
    return (value or "").strip().lower()


def _valid_email(value: str) -> bool:
    email = _normalise_email(value)
    if len(email) > 254 or email.count("@") != 1 or any(ch.isspace() for ch in email):
        return False
    local, domain = email.rsplit("@", 1)
    return bool(local and domain and "." in domain and not domain.startswith(".") and not domain.endswith("."))


def _csrf_token() -> str:
    token = session.get("customer_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["customer_csrf_token"] = token
    return token


def _csrf_valid(value: str) -> bool:
    expected = session.get("customer_csrf_token", "")
    return bool(expected and value and secrets.compare_digest(expected, value))


def _safe_next(value: str | None) -> str:
    """Accept only known same-site destinations; never redirect to an external host."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return "/customer"
    if any(char in value for char in "\r\n\\"):
        return "/customer"
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return "/customer"
    if parsed.path not in {"/customer", "/client/request"}:
        return "/customer"
    return value


def _customer_required():
    customer_id = session.get("customer_id")
    if not isinstance(customer_id, int) or customer_id < 1:
        return None
    with connect() as conn:
        row = conn.execute("SELECT id,email FROM customers WHERE id=?", (customer_id,)).fetchone()
    if row is None:
        session.pop("customer_id", None)
        session.pop("customer_email", None)
        return None
    return row


@customer_bp.route("/customer/login", methods=["GET", "POST"])
def customer_login():
    error = None
    sent = False
    next_path = _safe_next(request.args.get("next") or request.form.get("next"))
    csrf = _csrf_token()

    if request.method == "POST":
        if not _csrf_valid(request.form.get("csrf_token", "")):
            error = "This form expired. Refresh the page and try again."
        else:
            email = _normalise_email(request.form.get("email", ""))
            attempts = [
                float(value) for value in session.get("customer_login_attempts", [])
                if isinstance(value, (int, float)) and datetime.now(timezone.utc).timestamp() - float(value) < 3600
            ]
            if len(attempts) >= 5:
                error = "Too many sign-in link requests from this browser. Please try again later."
            elif not _valid_email(email):
                error = "Enter a valid email address."
            else:
                attempts.append(datetime.now(timezone.utc).timestamp())
                session["customer_login_attempts"] = attempts[-5:]
                raw_token = secrets.token_urlsafe(32)
                token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
                now = datetime.now(timezone.utc)
                expires_at = (now + timedelta(minutes=20)).isoformat()
                with connect() as conn:
                    recent = conn.execute(
                        "SELECT COUNT(*) FROM customer_login_tokens WHERE email=? AND created_at>=?",
                        (email, (now - timedelta(hours=1)).isoformat()),
                    ).fetchone()[0]
                    if int(recent) >= 5:
                        error = "Too many sign-in link requests for this address. Please try again later."
                    else:
                        conn.execute(
                            "UPDATE customer_login_tokens SET used_at=? WHERE email=? AND used_at IS NULL",
                            (now.isoformat(), email),
                        )
                        conn.execute(
                            """INSERT INTO customer_login_tokens
                               (email,token_hash,next_path,expires_at,created_at)
                               VALUES(?,?,?,?,?)""",
                            (email, token_hash, next_path, expires_at, now.isoformat()),
                        )
                        conn.commit()

                if not error:
                    base = (getattr(settings, "public_app_url", None) or "").strip().rstrip("/")
                    parsed = urlsplit(base)
                    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
                        result = {"success": False, "reason": "public_app_url_not_https", "uncertain": False}
                    else:
                        verify_url = base + url_for("customer.customer_verify", token=raw_token)
                        body = (
                            "Hello,\n\n"
                            "Use the secure link below to sign in to your Revenue Engine customer account. "
                            "This link expires in 20 minutes and can be used once.\n\n"
                            f"{verify_url}\n\n"
                            "If you did not request this link, you can ignore this email.\n\n"
                            "Revenue Engine"
                        )
                        try:
                            result = send_brevo_email(
                                to_email=email,
                                subject="Your Revenue Engine sign-in link",
                                body=body,
                            )
                        except Exception:
                            result = {"success": False, "uncertain": True, "reason": "provider_outcome_uncertain"}
                    if not result.get("success") and not result.get("uncertain"):
                        with connect() as conn:
                            conn.execute(
                                "DELETE FROM customer_login_tokens WHERE token_hash=? AND used_at IS NULL",
                                (token_hash,),
                            )
                            conn.commit()
                    # Deliberately generic: do not reveal whether an email/account exists.
                    sent = True


    if _customer_required():
        return redirect(next_path)
    return render_template(
        "customer_login.html", csrf_token=csrf, error=error, sent=sent, next_path=next_path
    )


@customer_bp.route("/customer/verify", methods=["GET", "POST"])
def customer_verify():
    raw_token = (request.values.get("token") or "").strip()
    if len(raw_token) < 32 or len(raw_token) > 200:
        return render_template("customer_login_result.html", success=False), 400

    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    with connect() as conn:
        token_row = conn.execute(
            "SELECT id,email,next_path,expires_at,used_at FROM customer_login_tokens WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
    if token_row is None or token_row["used_at"] is not None:
        return render_template("customer_login_result.html", success=False), 400
    try:
        expiry = datetime.fromisoformat(str(token_row["expires_at"]))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return render_template("customer_login_result.html", success=False), 400
    if expiry <= now:
        return render_template("customer_login_result.html", success=False), 400

    if request.method == "GET":
        return render_template(
            "customer_verify.html", token=raw_token, csrf_token=_csrf_token()
        )

    if not _csrf_valid(request.form.get("csrf_token", "")):
        abort(400, description="Invalid CSRF token")

    now_iso = now.isoformat()
    with connect() as conn:
        claimed = conn.execute(
            "UPDATE customer_login_tokens SET used_at=? WHERE id=? AND used_at IS NULL AND expires_at>?",
            (now_iso, token_row["id"], now_iso),
        )
        if claimed.rowcount != 1:
            return render_template("customer_login_result.html", success=False), 400

        email = _normalise_email(token_row["email"])
        conn.execute(
            """INSERT INTO customers(email,last_login_at) VALUES(?,?)
               ON CONFLICT(email) DO UPDATE SET
                   updated_at=CURRENT_TIMESTAMP,last_login_at=excluded.last_login_at""",
            (email, now_iso),
        )
        customer = conn.execute("SELECT id FROM customers WHERE email=?", (email,)).fetchone()
        customer_id = int(customer["id"])
        # A verified mailbox is the proof required to attach its historic records.
        conn.execute(
            """UPDATE consultation_submissions SET customer_id=?
               WHERE LOWER(TRIM(email))=? AND (customer_id IS NULL OR customer_id=?)""",
            (customer_id, email, customer_id),
        )
        conn.execute(
            """UPDATE client_requests SET customer_id=?
               WHERE LOWER(TRIM(email))=? AND (customer_id IS NULL OR customer_id=?)""",
            (customer_id, email, customer_id),
        )
        conn.execute(
            """UPDATE payments SET customer_id=?
               WHERE client_request_public_id IN
                 (SELECT public_id FROM client_requests WHERE customer_id=?)
                 AND (customer_id IS NULL OR customer_id=?)""",
            (customer_id, customer_id, customer_id),
        )
        latest = conn.execute(
            """SELECT public_id FROM consultation_submissions
               WHERE customer_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (customer_id,),
        ).fetchone()
        conn.commit()

    # Rotate the session after verification to prevent session fixation.
    session.clear()
    session["customer_id"] = customer_id
    session["customer_email"] = email
    session["customer_csrf_token"] = secrets.token_urlsafe(32)
    if latest:
        session["consultation_public_id"] = latest["public_id"]
    destination = _safe_next(token_row["next_path"])
    parsed = urlsplit(destination)
    if parsed.path == "/client/request":
        public_id = parse_qs(parsed.query).get("consultation", [None])[0]
        email_recommendation(public_id, customer_id)
    return redirect(destination)


@customer_bp.get("/customer")
def customer_portal():
    customer = _customer_required()
    if customer is None:
        return redirect(url_for("customer.customer_login", next="/customer"))
    customer_id = int(customer["id"])
    with connect() as conn:
        marketing = preference(conn, customer["email"])
        consultations = conn.execute(
            """SELECT public_id,business_name,stage,created_at,updated_at
               FROM consultation_submissions WHERE customer_id=?
               ORDER BY updated_at DESC,id DESC LIMIT 50""",
            (customer_id,),
        ).fetchall()
        requests = conn.execute(
            """SELECT public_id,business_name,request_type,status,created_at,updated_at
               FROM client_requests WHERE customer_id=?
               ORDER BY updated_at DESC,id DESC LIMIT 50""",
            (customer_id,),
        ).fetchall()
        payments = conn.execute(
            """SELECT p.amount,p.currency,p.status,p.created_at,p.client_request_public_id
               FROM payments p WHERE p.customer_id=? ORDER BY p.id DESC LIMIT 50""",
            (customer_id,),
        ).fetchall()
        messages = conn.execute(
            """SELECT m.created_at,m.role,m.content,c.business_name
               FROM consultation_messages m
               JOIN consultation_submissions c ON c.public_id=m.consultation_public_id
               WHERE c.customer_id=? ORDER BY m.id DESC LIMIT 100""",
            (customer_id,),
        ).fetchall()
    return render_template(
        "customer_portal.html", email=customer["email"], marketing=marketing, notice=NOTICE, countries=COUNTRIES,
        consultations=consultations, requests=requests, payments=payments,
        messages=messages, csrf_token=_csrf_token(),
    )


@customer_bp.post("/customer/outreach")
def customer_outreach():
    customer = _customer_required()
    if customer is None:
        abort(401)
    if not _csrf_valid(request.form.get("csrf_token", "")):
        abort(400)
    action = request.form.get("action")
    if action == "subscribe" and request.form.get("permission") != "yes":
        abort(400, description="Please select the optional email permission first.")
    try:
        with connect() as conn:
            change_preference(conn, customer["email"], action, request.form.get("business", "").strip(),
                              request.form.get("country", ""))
            conn.commit()
    except ValueError as exc:
        abort(400, description=str(exc))
    return redirect("/customer#outreach", code=303)


@customer_bp.post("/customer/logout")
def customer_logout():
    if not _csrf_valid(request.form.get("csrf_token", "")):
        abort(400, description="Invalid CSRF token")
    session.pop("customer_id", None)
    session.pop("customer_email", None)
    session.pop("customer_csrf_token", None)
    return redirect(url_for("customer.customer_login"))
