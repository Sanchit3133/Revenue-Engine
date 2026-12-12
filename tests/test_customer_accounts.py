import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.web import create_app
import app.database as database


def _csrf(response, field="csrf_token"):
    pattern = rb'name="' + field.encode() + rb'" value="([^"]+)"'
    match = re.search(pattern, response.data)
    if not match:
        raise AssertionError(f"Expected {field} token in response")
    return match.group(1).decode()


class TestCustomerPasswordlessAccounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "customers.db"
        self.db_patch = patch.object(
            database, "settings", SimpleNamespace(db_path=self.db_path)
        )
        self.db_patch.start()
        self.app_settings = SimpleNamespace(
            public_app_url="https://app.example.com",
            brevo_api_key="fake-brevo-key",
            brevo_sender="sender@example.com",
            brevo_reply_to=None,
        )
        self.settings_patch = patch("app.web.customer.settings", self.app_settings)
        self.settings_patch.start()
        database.init_db()
        self.app = create_app({"TESTING": True, "SECRET_KEY": "test-secret"})
        self.client = self.app.test_client()

    def tearDown(self):
        self.settings_patch.stop()
        self.db_patch.stop()
        self.tmp.cleanup()

    def _request_sign_in(self, email="owner@example.com"):
        page = self.client.get("/customer/login?next=/customer")
        token = _csrf(page)
        with patch(
            "app.web.customer.send_brevo_email",
            return_value={"success": True, "reason": "accepted", "uncertain": False},
        ) as sender:
            response = self.client.post(
                "/customer/login",
                data={"csrf_token": token, "email": email, "next": "/customer"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"sign-in link has been sent", response.data)
        self.assertEqual(sender.call_count, 1)
        body = sender.call_args.kwargs["body"]
        match = re.search(r"https://app\\.example\\.com/customer/verify\\?token=([A-Za-z0-9_-]+)", body)
        self.assertIsNotNone(match)
        return match.group(1)

    def test_verified_email_links_existing_consultations_requests_payments_and_chat(self):
        with database.connect() as conn:
            conn.execute(
                """INSERT INTO consultation_submissions
                   (public_id,business_name,email,stage,consent_at,data_json)
                   VALUES('consult-1','Example Coaching','owner@example.com','BUDGET_DISCLOSED','2026-12-01T00:00:00+00:00','{}')"""
            )
            conn.execute(
                """INSERT INTO client_requests
                   (public_id,consultation_public_id,business_name,email,request_type,message,status)
                   VALUES('request-1','consult-1','Example Coaching','owner@example.com','delivery','Build a course page','PENDING_REVIEW')"""
            )
            conn.execute(
                """INSERT INTO payments
                   (provider,provider_payment_id,amount,currency,status,client_request_public_id)
                   VALUES('razorpay','pay-1',10000,'INR','captured','request-1')"""
            )
            conn.execute(
                "INSERT INTO consultation_messages(consultation_public_id,role,content) VALUES('consult-1','user','We need more admission enquiries.')"
            )
            conn.commit()

        raw_token = self._request_sign_in()
        link_page = self.client.get(f"/customer/verify?token={raw_token}")
        self.assertEqual(link_page.status_code, 200)
        # Email scanners may open a link. GET only displays confirmation; it does not consume it.
        with database.connect() as conn:
            token_row = conn.execute(
                "SELECT used_at FROM customer_login_tokens"
            ).fetchone()
        self.assertIsNone(token_row["used_at"])

        csrf = _csrf(link_page)
        verified = self.client.post(
            "/customer/verify",
            data={"token": raw_token, "csrf_token": csrf},
        )
        self.assertEqual(verified.status_code, 302)
        self.assertEqual(verified.headers["Location"], "/customer")

        with database.connect() as conn:
            customer = conn.execute(
                "SELECT id,email FROM customers WHERE email='owner@example.com'"
            ).fetchone()
            consultation = conn.execute(
                "SELECT customer_id FROM consultation_submissions WHERE public_id='consult-1'"
            ).fetchone()
            request_row = conn.execute(
                "SELECT customer_id FROM client_requests WHERE public_id='request-1'"
            ).fetchone()
            payment = conn.execute(
                "SELECT customer_id FROM payments WHERE provider_payment_id='pay-1'"
            ).fetchone()
        self.assertIsNotNone(customer)
        self.assertEqual(consultation["customer_id"], customer["id"])
        self.assertEqual(request_row["customer_id"], customer["id"])
        self.assertEqual(payment["customer_id"], customer["id"])

        portal = self.client.get("/customer")
        self.assertEqual(portal.status_code, 200)
        self.assertIn(b"Example Coaching", portal.data)
        self.assertIn(b"We need more admission enquiries.", portal.data)
        self.assertIn(b"request-1", portal.data)

        # The same magic link cannot be used twice.
        reused = self.client.get(f"/customer/verify?token={raw_token}")
        self.assertEqual(reused.status_code, 400)

    def test_unknown_or_external_next_path_is_not_used_as_redirect(self):
        page = self.client.get("/customer/login?next=https://evil.example")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'value="/customer"', page.data)

    def test_request_form_redirects_unverified_visitor_to_login(self):
        response = self.client.get("/client/request")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/customer/login?next=/client/request", response.headers["Location"])


if __name__ == "__main__":
    unittest.main()
