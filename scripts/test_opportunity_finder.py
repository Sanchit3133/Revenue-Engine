import unittest
from datetime import datetime, timezone
from scripts.opportunity_finder import build, parse, scope_question

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
URL = "https://community.make.com/t/project/123"


def feed(title="Python booking form India", link=URL, day=17):
    return f"""<rss><channel><item><title>{title}</title><link>{link}</link>
    <pubDate>Thu, {day} Dec 2026 06:00:00 +0000</pubDate>
    <description>private@example.org</description></item></channel></rss>""".encode()


class FinderTests(unittest.TestCase):
    def test_output(self):
        data = parse("Make", feed(), NOW)
        report, ok = build(lambda _: data)
        self.assertEqual(ok, 3)
        self.assertEqual(report.count(URL), 1)
        self.assertIn("India mentioned", report)
        self.assertNotIn("@", report)
        self.assertNotIn("Python booking form", report)

    def test_exclusions(self):
        for title in ("Closed Python", "For hire automation", "Unpaid web developer", "Lawyer"):
            self.assertFalse(parse("Make", feed(title), NOW))
        for day in (1, 19):
            self.assertFalse(parse("Make", feed(day=day), NOW))

    def test_invalid(self):
        for raw in (feed(link=URL + ")"), feed(link="https://example.org/t/1"),
                    b"<!DOCTYPE rss><rss/>", b"<rss/>", b"x" * 2000001):
            with self.assertRaises(ValueError):
                parse("Make", raw, NOW)

    def test_partial_outage(self):
        report, ok = build(lambda name: {} if name == "Make" else None)
        self.assertEqual(ok, 1)
        self.assertEqual(report.count("unavailable"), 2)
        self.assertEqual(build(lambda _: None)[1], 0)

    def test_scope_precedence(self):
        self.assertIn("partial payments", scope_question("QuickBooks", "email"))
        self.assertIn("reservation", scope_question("Booking form", "payment"))
        self.assertIn("CRM tagging", scope_question("Help needed", "Gravity Forms"))

    def test_untrusted_scope_never_echoed(self):
        data = parse("Make", feed("Python ]] unsolicited@example.org | [click]"), NOW)
        report, _ = build(lambda _: data)
        self.assertIn("manual step", report)
        self.assertNotIn("unsolicited", report)
        self.assertNotIn("[click]", report)
