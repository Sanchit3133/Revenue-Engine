import sqlite3
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, Mock

from flask import Flask

from app import outreach_dispatch as dispatch
from app.campaign_sender import send_prepared
from app.database import SCHEMA
from app.marketing import change_preference, permitted, preference
from app.outreach import prepare_first_contact
from app.web.customer import customer_bp
from app.webhook_processing import process_brevo_event


class PermissionTests(unittest.TestCase):
    email = "owner@smallfirm.in"

    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        db.execute("INSERT INTO customers(email) VALUES (?)", (self.email,))
        db.commit()
        self.db = db
        app = Flask(__name__)
        app.secret_key = "test-only"
        app.register_blueprint(customer_bp)
        self.client = app.test_client()
        p = patch("app.web.customer.connect", return_value=db)
        p.start()
        self.addCleanup(p.stop)

    def login(self):
        with self.client.session_transaction() as session:
            session["customer_id"] = 1
            session["customer_csrf_token"] = "good"

    def post(self, **overrides):
        data = dict(action="subscribe", permission="yes", business="Small firm",
                    csrf_token="good", email="someone@else.in")
        return self.client.post("/customer/outreach", data={**data, **overrides})

    def test_explicit_verified_choice(self):
        self.assertEqual(self.post().status_code, 401)
        self.login()
        self.assertEqual(self.post(csrf_token="bad").status_code, 400)
        self.assertEqual(self.post(permission="").status_code, 400)
        self.assertEqual(self.db.execute("SELECT count(*) FROM leads").fetchone()[0], 0)
        self.assertEqual(self.post().status_code, 303)
        self.assertEqual(self.post().status_code, 303)
        rows = self.db.execute("SELECT * FROM leads").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertTrue(permitted(rows[0], self.email))
        self.assertFalse(permitted(rows[0], "someone@else.in"))
        self.assertIn(b"Stop outreach emails", self.client.get("/customer").data)

    def test_withdraw_after_preparation(self):
        self.login()
        self.post()
        result = prepare_first_contact(self.db, 1, daily_limit=10, domain_cooldown=0)
        self.assertTrue(result.allowed, result.reason)
        self.db.execute("""INSERT INTO follow_up_schedule(lead_id,source_outreach_id,
            attempt_number,due_at,status) VALUES (1,?,2,'2026-01-01','SCHEDULED')""",
                        (result.outreach_id,))
        self.assertEqual(self.post(action="withdraw").status_code, 303)
        self.post()
        self.assertEqual(preference(self.db, self.email), "stopped")
        self.assertEqual(self.db.execute("SELECT status FROM follow_up_schedule").fetchone()[0], "CANCELLED")
        sender = Mock()
        self.assertFalse(send_prepared(self.db, result.outreach_id, dry_run=False, sender_function=sender).success)
        sender.assert_not_called()

    def test_public_email_or_changed_recipient_cannot_send(self):
        change_preference(self.db, self.email, "subscribe", "Small firm")
        result = prepare_first_contact(self.db, 1, daily_limit=10, domain_cooldown=0)
        self.assertTrue(result.allowed)
        self.db.execute("UPDATE leads SET email_marketing_consent=0")
        sender = Mock()
        for email in (self.email, "someone@else.in"):
            self.db.execute("UPDATE outreach SET email=?", (email,))
            blocked = send_prepared(self.db, result.outreach_id, dry_run=False, sender_function=sender)
            self.assertFalse(blocked.success)
            self.db.execute("UPDATE leads SET email_marketing_consent=1")
        sender.assert_not_called()

    def test_bounce_alias(self):
        process_brevo_event(self.db, {"event": "hardBounce", "email": self.email})
        self.assertEqual(preference(self.db, self.email), "stopped")

    def test_github_identity(self):
        claims = dict(repository=dispatch.REPO, repository_id="1361249936", ref=dispatch.BRANCH,
                      sub="repo:" + dispatch.REPO + ":ref:" + dispatch.BRANCH,
                      event_name="schedule", workflow_ref=dispatch.WORKFLOW,
                      run_attempt="1", run_id="123", jti="abcdefgh")
        self.assertEqual(dispatch.authorized_claims(claims), ("123", "abcdefgh"))
        for k in claims:
            self.assertIsNone(dispatch.authorized_claims({**claims, k: "unexpected!"}))
        self.assertIsNone(dispatch.authenticate("not-a-token"))
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(dispatch.dispatch("")[1], 503)

    def test_dispatch_replay_and_limit(self):
        self.db.create_function("pg_advisory_xact_lock", 1, lambda _: 1)
        now = datetime.now(timezone.utc)
        self.assertTrue(dispatch.reserve(self.db, "42", "first", now))
        self.assertFalse(dispatch.reserve(self.db, "42", "second", now + timedelta(seconds=10)))
        self.db.execute("UPDATE outreach_dispatch SET outcome='accepted'")
        self.assertFalse(dispatch.reserve(self.db, "42", "first", now + timedelta(seconds=10)))
        for i in range(1, 6):
            self.assertEqual(dispatch.reserve(self.db, "42", str(i), now + timedelta(seconds=i*10)), i < 5)
            self.db.execute("UPDATE outreach_dispatch SET outcome='accepted'")
