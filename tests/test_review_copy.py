import unittest

from app.outreach import _build_first_contact_message, _build_follow_up_message, validate_message


class ReviewCopyTests(unittest.TestCase):
    def test_business_examples_and_general_fallback(self):
        url = "https://example.org/consultation?token=private"
        for name, phrase in [
            ("Lotus Salon", "weekday"), ("Lake Tours", "dates fixed"),
            ("New Academy", "sample lesson"), ("Oak Furniture", "dimensions"),
            ("Peak Builders", "labour"), ("Blue Software", "first week"),
            ("みらい", "what’s included"), ("", "your business"),
        ]:
            with self.subTest(name=name):
                lead = {"business_name": name, "email": "sasha@example.org"}
                first = _build_first_contact_message(lead, url)
                self.assertIn(phrase, first.body)
                self.assertEqual(first.body.count(url), 1)
                reminders = [_build_follow_up_message(lead, n) for n in (2, 3)]
                self.assertTrue(all(url not in m.body for m in reminders))
                self.assertIsNone(_build_follow_up_message(lead, 4))
                for msg in [first, *reminders]:
                    self.assertEqual(validate_message(msg), (True, ""))
                    self.assertIn("STOP", msg.body)
                    self.assertIn("Revenue Engine", msg.body)
                    self.assertIn("customer details", msg.body)
                    self.assertLessEqual(len(msg.subject), 65)

    def test_unsafe_or_missing_names(self):
        for name in ["Bad\nBcc: injected", "click.example", "<html>", "Buy Now", None]:
            lead = {"business_name": name, "email": "sasha@example.org"}
            self.assertIn("your business", _build_first_contact_message(lead).body)
