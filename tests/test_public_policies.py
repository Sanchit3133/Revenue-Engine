import unittest
from unittest.mock import patch

try:
    from app.web import create_app
except ModuleNotFoundError as exc:
    if exc.name != "flask":
        raise
    create_app = None


@unittest.skipUnless(create_app, "Flask required")
class PublicPolicyTests(unittest.TestCase):
    pages = {
        "privacy": "Privacy Policy",
        "terms": "Terms and Conditions",
        "refund": "Refund Policy",
        "cancellation": "Cancellation Policy",
        "delivery": "Shipping Policy and Digital Delivery",
        "contact": "Contact Us",
    }

    def setUp(self):
        app = create_app({"TESTING": True, "SECRET_KEY": "policy-test"})
        self.client = app.test_client()

    def test_public_pages_are_read_only_and_cross_linked(self):
        with patch("app.web.routes.connect", side_effect=AssertionError("Unexpected database call")), \
             patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network call")):
            for slug, title in self.pages.items():
                with self.subTest(page=slug):
                    response = self.client.get("/" + slug)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("Set-Cookie", response.headers)
                    html = response.get_data(as_text=True)
                    self.assertIn(f"<h1>{title}</h1>", html)
                    self.assertIn('href="mailto:sanchit.techradiance@gmail.com"', html)
                    for other in self.pages:
                        self.assertIn(f'href="/{other}"', html)
                    self.assertEqual(self.client.post("/" + slug).status_code, 405)
        self.assertEqual(self.client.get("/unknown-policy").status_code, 404)

    def test_links_visible_before_consent_or_login(self):
        for path in ("/", "/consultation", "/customer/login"):
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                for slug in self.pages:
                    self.assertIn(f'href="/{slug}"', html)
        for path in ("/customer", "/client/request", "/owner"):
            self.assertEqual(self.client.get(path).status_code, 302)

    def test_agreement_and_support_instructions(self):
        for slug in ("refund", "cancellation"):
            html = self.client.get("/" + slug).get_data(as_text=True)
            self.assertIn("written agreement", html)
            self.assertIn("applicable rights", html.lower())
        delivery = self.client.get("/delivery").get_data(as_text=True)
        self.assertIn("We do not ship physical goods", delivery)
        terms = self.client.get("/terms").get_data(as_text=True)
        self.assertIn("verified payment and owner approval", terms)
        self.assertIn("INR", terms)
