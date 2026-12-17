import hashlib
import os
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask

from app.reply_sync import campaign_address, fresh, receive
from app.web.webhooks import webhooks_bp


class ReplySyncTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE module_runs(id INTEGER PRIMARY KEY,module,status,summary,log_text,created_at);
            CREATE TABLE leads(id,email);
            CREATE TABLE outreach(lead_id,email,provider_message_id,provider,status);
            INSERT INTO leads VALUES (1,'A@example.org');
            INSERT INTO outreach VALUES (1,'a@example.org','<M@id>','brevo','SENT');
        """)
        self.digest = hashlib.sha256(b"a@example.org\nm@id").hexdigest()

    def test_auth(self):
        app = Flask(__name__)
        app.register_blueprint(webhooks_bp)
        client = app.test_client()
        with patch.dict(os.environ, REPLY_SYNC_TOKEN=""):
            self.assertEqual(client.post("/internal/replies").status_code, 503)
            self.assertEqual(campaign_address("a@gmail.com"), "a@gmail.com")
        with patch.dict(os.environ, REPLY_SYNC_TOKEN="t"*64), patch(
                "app.web.webhooks.connect", return_value=self.conn):
            self.assertEqual(campaign_address("a@gmail.com"), "a+replies@gmail.com")
            self.assertEqual(client.post("/internal/replies").status_code, 401)
            result = client.post("/internal/replies", json={"digest": self.digest},
                                 headers={"Authorization": "Bearer " + "t"*64})
            self.assertEqual(result.json, {"matched": True})

    def test_scan_expires(self):
        self.assertFalse(fresh(self.conn, datetime.now(timezone.utc)))
        for _ in range(2):
            receive(self.conn, {"heartbeat": True})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM module_runs").fetchone()[0], 1)
        now = datetime.now(timezone.utc)
        self.assertTrue(fresh(self.conn, now))
        self.assertFalse(fresh(self.conn, now + timedelta(minutes=21)))

    def test_match(self):
        with patch("app.reply_sync.process_brevo_inbound", return_value={"matched": 1}) as inbound:
            self.assertEqual(receive(self.conn, {"digest": "0"*64, "body": "STOP"})[0], {"matched": False})
            receive(self.conn, {"digest": self.digest})
            inbound.assert_not_called()
            receive(self.conn, {"digest": self.digest, "body": "STOP"})
            inbound.assert_called_once_with(self.conn, {"items": [
                {"From": "a@example.org", "InReplyTo": "m@id", "TextBody": "STOP"}]})
            self.conn.execute("UPDATE outreach SET status='PREPARED'")
            self.assertFalse(receive(self.conn, {"digest": self.digest})[0]["matched"])

    def test_probe_isolated(self):
        with patch.dict(os.environ, REPLY_PROBE_DIGEST=self.digest):
            receive(self.conn, {"digest": self.digest, "body": "STOP"})
            self.assertEqual(self.conn.execute("SELECT summary FROM module_runs").fetchone()[0],
                             "UNSUBSCRIBE")
