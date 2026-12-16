import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app.database as database

try:
    import flask  # noqa: F401
    from app.web import create_app
    FLASK_AVAILABLE = True
except ModuleNotFoundError:
    create_app = None
    FLASK_AVAILABLE = False


@unittest.skipUnless(FLASK_AVAILABLE, "Install application requirements to run Flask route tests")
class TestConsultationAssistantRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "assistant-routes.db"
        self.db_patch = patch.object(
            database, "settings", SimpleNamespace(db_path=self.db_path)
        )
        self.db_patch.start()
        database.init_db()
        self.app = create_app({"TESTING": True, "SECRET_KEY": "assistant-test-secret"})
        self.client = self.app.test_client()

    def tearDown(self):
        self.db_patch.stop()
        self.tmp.cleanup()

    def _start_consented_consultation(self):
        page = self.client.get("/consultation")
        self.assertEqual(page.status_code, 200)

        with self.client.session_transaction() as sess:
            form_csrf = sess["consultation_csrf_token"]
            assistant_csrf = sess["assistant_csrf_token"]

        response = self.client.post("/consultation", data={
            "consultation_csrf_token": form_csrf,
            "action": "business_details",
            "business_name": "Example Coaching",
            "contact_email": "owner@example.com",
            "contact_consent": "yes",
            "business_type": "IELTS coaching",
            "website": "https://example.com",
            "customer_process": "Website forms and calls",
            "biggest_problem": "We want to understand how to grow",
            "current_tools": "Spreadsheets",
        })
        self.assertEqual(response.status_code, 200)

        with self.client.session_transaction() as sess:
            public_id = sess.get("consultation_public_id")
            self.assertTrue(public_id)

        return assistant_csrf, public_id

    @patch("app.web.assistant.build_consultation_reply", return_value=("Tell me more", False))
    def test_review_limit_reload_and_intake(self, provider):
        csrf, public_id = self._start_consented_consultation()
        for i in range(1, 12):
            message = {1: "I need a landing page for IELTS", 2: "My budget is ₹25,000",
                       8: "Updated budget is USD 600"}.get(i, "Include the class timetable")
            response = self.client.post("/api/assistant", json={
                "message": message, "csrf_token": csrf, "include_draft": True,
            })
            if i == 11:
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.json["error"], "consultation_limit")
                break
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["draft"]["exchanges"], i)
            if i == 7:
                self.assertIn("three more", response.json["reply"])
                self.assertEqual(response.json["draft"]["budget"], "₹25,000")
            if i == 10:
                self.assertIn("Chat is complete", response.json["reply"])
        self.assertEqual(provider.call_count, 8)
        history = self.client.get("/api/assistant/history").json
        self.assertEqual(len(history["messages"]), 20)
        self.assertEqual(history["draft"]["budget"], "USD 600")
        self.assertEqual(history["draft"]["service_key"], "LANDING_PAGE")
        self.assertIn("IELTS", history["draft"]["requirements"])
        self.assertNotIn("Tell me more", history["draft"]["requirements"])
        with database.connect() as conn:
            data = json.loads(conn.execute(
                "SELECT data_json FROM consultation_submissions WHERE public_id=?", (public_id,)
            ).fetchone()[0])
        self.assertFalse(data["budget_disclosed"])

    def test_verified_email_and_editable_request(self):
        _, public_id = self._start_consented_consultation()
        with self.client.session_transaction() as sess:
            token = sess["consultation_csrf_token"]
        form = dict(action="complete_intake", consultation_csrf_token=token,
                    service_key="PAYMENT_PAGE", budget="INR 5000",
                    requirements="Collect fees for our evening courses")
        config = SimpleNamespace(public_app_url="https://app.example.com")
        with patch("app.web.recommendation_email.settings", config), patch(
            "app.web.recommendation_email.send_brevo_email", return_value={"success": True}
        ) as mail:
            response = self.client.post("/consultation", data=form)
            path = "/client/request?consultation=" + public_id
            self.assertEqual(response.location, path)
            mail.assert_not_called()
            login = self.client.get(path, follow_redirects=True)
            self.assertEqual(login.status_code, 200)
            with self.client.session_transaction() as sess:
                csrf = sess["customer_csrf_token"]
            with patch("app.web.customer.settings", config), patch(
                "app.web.customer.send_brevo_email", return_value={"success": True}
            ) as signin:
                self.client.post("/customer/login", data={
                    "csrf_token": csrf, "email": "owner@example.com", "next": path,
                })
            verification = re.search(r"verify\?token=([\w-]+)", signin.call_args.kwargs["body"])[1]
            self.client.get("/customer/verify", query_string={"token": verification})
            mail.assert_not_called()
            verified = self.client.post("/customer/verify", data={"token": verification, "csrf_token": csrf})
            self.assertEqual(verified.location, path)
            mail.assert_called_once()
            self.client.get("/consultation")
            with self.client.session_transaction() as sess:
                form["consultation_csrf_token"] = sess["consultation_csrf_token"]
            self.client.post("/consultation", data=form)
            mail.assert_called_once()
            self.assertEqual(mail.call_args.kwargs["to_email"], "owner@example.com")
            self.assertIn(config.public_app_url + path, mail.call_args.kwargs["body"])
            page = self.client.get(path)
            self.assertIn(b"Payment Page for Example Coaching", page.data)
            self.assertIn(b"Collect fees for our evening courses", page.data)
            with self.client.session_transaction() as sess:
                csrf = sess["public_csrf_token"]
            edit = "Collect fees for weekend courses only."
            with patch("app.web.client_requests.generate_landing_page_draft",
                       return_value=("draft.html", "<p>Draft</p>", "template_fallback", None)) as generate, patch(
                "app.web.client_requests.notify_owner", return_value={"success": True}
            ) as notify:
                submitted = self.client.post("/client/request", data={
                    "csrf_token": csrf, "business_name": "Example Coaching",
                    "email": "owner@example.com", "message": edit,
                    "request_type": "delivery", "contact_consent": "yes",
                })
            self.assertIn(b"Request received", submitted.data)
            self.assertEqual(generate.call_args.args[0]["requirements"], edit)
            self.assertNotIn("INR 5000", str(generate.call_args.args[0]))
            self.assertIn("INR 5000", notify.call_args.args[1])
            mail.assert_called_once()

    def test_suggestions_keep_customer_currency_and_exclude_assistant_amounts(self):
        from app.web.intake import suggest
        for message, amount in [
            ("Budget is INR 1,25,000", "INR 1,25,000"),
            ("I can spend £400 per month", "£400 per month"),
            ("Our budget is between $500 and $800", "between $500 and $800"),
            ("We have 250 students", ""),
            ("Is the budget $500?", ""),
        ]:
            with self.subTest(message=message):
                draft = suggest({"answers": ["We need automated follow-up reminders"]}, [
                    {"role": "assistant", "content": "Budget is €900"},
                    {"role": "user", "content": message},
                ])
                self.assertEqual(draft["budget"], amount)
                self.assertEqual(draft["service_key"], "FOLLOW_UP_SYSTEM")
                self.assertEqual(draft["exchanges"], 1)

    def test_chat_rejects_request_without_consent(self):
        response = self.client.post("/api/assistant", json={
            "csrf_token": "irrelevant",
            "message": "How can I grow my business?",
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "start_consultation_first")

    def test_chat_rejects_invalid_csrf_for_consented_consultation(self):
        self._start_consented_consultation()
        response = self.client.post("/api/assistant", json={
            "csrf_token": "incorrect-token",
            "message": "How can I grow my business?",
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid_csrf_token")

    def test_chat_returns_and_persists_assistant_reply(self):
        csrf_token, public_id = self._start_consented_consultation()
        expected_reply = (
            "What is your main growth goal: more enquiries, better conversion, "
            "or repeat customers?"
        )

        with patch(
            "app.web.assistant.build_consultation_reply",
            return_value=(expected_reply, True),
        ) as build_reply:
            response = self.client.post("/api/assistant", json={
                "csrf_token": csrf_token,
                "message": "How can I increase business?",
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "reply": expected_reply,
            "using_ai": True,
        })
        build_reply.assert_called_once()

        with database.connect() as conn:
            rows = conn.execute(
                """SELECT role, content FROM consultation_messages
                   WHERE consultation_public_id = ? ORDER BY id""",
                (public_id,),
            ).fetchall()

        self.assertEqual(
            [(row["role"], row["content"]) for row in rows],
            [
                ("user", "How can I increase business?"),
                ("assistant", expected_reply),
            ],
        )

    def test_chat_enforces_hourly_rate_limit(self):
        csrf_token, _public_id = self._start_consented_consultation()

        with self.client.session_transaction() as sess:
            sess["assistant_request_timestamps"] = [time.time() - 5] * 20

        with patch("app.web.assistant.build_consultation_reply") as build_reply:
            response = self.client.post("/api/assistant", json={
                "csrf_token": csrf_token,
                "message": "How can I grow?",
            })

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json()["error"], "chat_rate_limit")
        build_reply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
