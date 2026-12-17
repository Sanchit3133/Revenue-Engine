"""Run in an isolated CI process. Real Chrome and Flask, loopback provider doubles."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path

from flask import request
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

BUYER = "buyer@example.test"
OWNER = "owner@example.test"


def run(root):
    # Configure before importing the application. Never load a local .env or provider key.
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", ENVIRONMENT="development", DATABASE_BACKEND="sqlite",
        DATABASE_URL="", OUTREACH_DB=str(root / "browser.db"), REPL_DEPLOYMENT="0",
        BREVO_API_KEY="loopback", BREVO_SENDER="sender@example.test", OWNER_NOTIFICATION_EMAIL=OWNER,
        OWNER_DASHBOARD_PASSWORD=secrets.token_hex(16), FLASK_SECRET_KEY=secrets.token_hex(32),
        RAZORPAY_KEY_ID="rzp_test_loopback", RAZORPAY_KEY_SECRET="loopback",
        RAZORPAY_WEBHOOK_SECRET="test-hook", HF_TOKEN="", HF_API_KEY="", GROQ_API_KEY="",
        NO_PROXY="127.0.0.1,localhost",
    )
    from app import database, notifications, payment_checkout
    from app.config import settings
    from app.web import create_app

    assert database.get_database_backend() == "sqlite" and settings.db_path == root / "browser.db"
    database.init_db()
    app = create_app({"TESTING": True})
    inbox = []
    orders = []

    @app.post("/_test/mail")
    def receive():
        data = request.get_json()
        assert request.headers["api-key"] == "loopback"
        assert data["to"] in ([{"email": BUYER}], [{"email": OWNER}])
        inbox.append(data)
        return {"messageId": str(len(inbox))}, 201

    @app.post("/_test/orders")
    def order():
        assert request.authorization.username == "rzp_test_loopback"
        data = request.get_json()
        assert data["amount"] == 49000 and data["currency"] == "INR"
        orders.append(data)
        return dict(data, id="order_browser")

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    host = f"127.0.0.1:{server.server_port}"
    origin = "https://" + host
    object.__setattr__(settings, "public_app_url", origin)
    notifications.BREVO_SEND_URL = "http://" + host + "/_test/mail"
    payment_checkout.RAZORPAY_ORDER_URL = "http://" + host + "/_test/orders"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            check(browser, origin, inbox, orders)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()


def check(browser, origin, inbox, orders):
    local = origin.replace("https:", "http:")
    errors = []

    def page(width):
        tab = browser.new_page(viewport={"width": width, "height": 844})
        tab.on("pageerror", lambda error: errors.append(str(error)))
        tab.set_default_timeout(8000)
        return tab

    def link(index, path):
        item = inbox[index]
        assert item["to"] == [{"email": BUYER}]
        url = re.search(r"https://\S+", item["textContent"])[0]
        assert url.startswith(origin + path)
        return local + url[len(origin):]

    policies = ("privacy", "terms", "refund", "cancellation", "delivery", "contact")
    for width in (360, 1280):
        public = page(width)
        public.goto(local + "/")
        public.click('a[href="/enquiry-check"]')
        public.select_option("#channel", index=4)
        public.select_option("#owner", index=1)
        public.select_option("#next", index=1)
        public.click("#review button")
        expect(public.locator("#answer")).to_contain_text("Assign each new enquiry")
        assert public.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not inbox
        public.goto(local + "/")
        for slug in policies:
            policy_link = public.locator(f'nav[aria-label="Policies and support"] a[href="/{slug}"]')
            expect(policy_link).to_be_visible()
            policy_link.click()
            expect(public.locator("main h1")).to_be_visible()
            expect(public.locator("a[aria-current=page]")).to_have_attribute("href", "/" + slug)
            assert public.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(public.locator('a[href="mailto:sanchit.techradiance@gmail.com"]')).to_be_visible()
        public.close()
    assert not inbox and not orders
    print("Public policies and support passed on mobile and desktop")

    tab = page(390)
    tab.goto(local + "/consultation")
    for name, value in dict(business_name="Example Academy", contact_email=BUYER,
                            business_type="Coaching", biggest_problem="Missing enrolments").items():
        tab.fill(f'[name="{name}"]', value)
    tab.check('[name="contact_consent"]')
    tab.get_by_role("button", name="Continue consultation").click()
    expect(tab.locator("#assistantStatus")).to_contain_text("0 of 10")
    assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for n in range(1, 11):
        message = {1: "Build a landing page for coaching", 2: "Budget is INR 25,000",
                   5: "Updated budget is INR 30,000"}.get(n, "Include the course schedule")
        tab.fill("#assistantInput", message)
        tab.click("#assistantSend")
        expect(tab.locator("#assistantStatus")).to_contain_text(f"{n} of 10")
        if n == 2:
            expect(tab.locator("#service_key")).to_have_value("LANDING_PAGE")
            expect(tab.locator("#quick_budget")).to_have_value("INR 25,000")
            tab.fill("#quick_budget", "INR 27,000")
        if n == 7:
            expect(tab.locator("#assistantLog")).to_contain_text("three more")
            expect(tab.locator("#quick_budget")).to_have_value("INR 27,000")
    expect(tab.locator("#assistantSend")).to_be_disabled()
    tab.reload()
    expect(tab.locator("#assistantInput")).to_be_disabled()
    expect(tab.locator("#assistantLog .assistant-message")).to_have_count(20)
    expect(tab.locator("#quick_budget")).to_have_value("INR 30,000")
    tab.fill("#quick_requirements", "A weekend course landing page")
    tab.click("#complete-intake button")
    tab.fill("#email", BUYER)
    tab.click("form button")
    expect(tab.locator(".notice")).to_contain_text("sign-in link has been sent")
    assert len(inbox) == 1
    tab.goto(link(0, "/customer/verify?token="))
    tab.click("form button")
    expect(tab.locator("#message")).to_have_value(re.compile(".*weekend course", re.S))
    assert len(inbox) == 2 and "Landing Page" in inbox[1]["textContent"]
    direct = link(1, "/client/request?consultation=")
    assert tab.url == direct
    visitor = page(1280)
    visitor.goto(direct)
    expect(visitor.locator("h1")).to_contain_text("Sign in")
    tab.goto(direct)
    tab.fill("#message", "Weekend classes only")
    tab.check("#contact_consent")
    tab.click("form button")
    expect(tab.locator(".success")).to_contain_text("Request received")
    assert len(inbox) == 3 and inbox[2]["to"] == [{"email": OWNER}]
    assert "Weekend classes only" in inbox[2]["textContent"]
    print("Mobile consultation, verified sign-in, private email link and final edit passed")

    owner = page(1366)
    owner.goto(local + "/owner/login")
    owner.fill("#password", os.environ["OWNER_DASHBOARD_PASSWORD"])
    owner.click("form button")
    approve = owner.locator('[value="approve_and_send"]')
    expect(approve).to_be_disabled()
    owner.fill('[name="amount_rupees"]', "490.00")
    owner.fill('[name="scope_note"]', "Written agreement test reference")
    owner.check('[name="csrf_scope_confirmation"]')
    owner.click('form[action$="/payment-link"] button')
    expect(owner.locator(".reqcard")).to_contain_text("AWAITING_PAYMENT")
    assert len(orders) == 1 and len(inbox) == 4
    payment = link(3, "/pay/")
    signature = hmac.new(b"loopback", b"order_browser|pay_browser", hashlib.sha256).hexdigest()
    tab.route("https://checkout.razorpay.com/v1/checkout.js", lambda route: route.fulfill(
        content_type="application/javascript",
        body="""window.Razorpay = class {
          constructor(options) { this.o = options; }
          open() {
            if(this.o.amount !== 49000 || this.o.currency !== 'INR') throw Error('quote');
            if(this.o.prefill.email !== 'buyer@example.test' || !this.o.readonly.email) throw Error('payer');
            this.o.handler({razorpay_order_id:this.o.order_id, razorpay_payment_id:'pay_browser',
                            razorpay_signature:'""" + signature + """'});
          }
        };"""))
    tab.goto(payment)
    expect(tab.locator('nav[aria-label="Policies and support"] a[href="/refund"]')).to_be_visible()
    tab.click("#pay-button")
    expect(tab.locator("#status")).to_contain_text("Final confirmation is pending")
    owner.reload()
    expect(approve).to_be_disabled()
    body = json.dumps({"id": "evt_browser", "event": "payment.captured", "payload": {"payment": {
        "entity": {"id": "pay_browser", "order_id": "order_browser", "status": "captured",
                   "captured": True, "amount": 49000, "currency": "INR", "email": BUYER, "notes": {}}}}})
    signed = hmac.new(b"test-hook", body.encode(), hashlib.sha256).hexdigest()
    for sig, status in [("invalid", 401), (signed, 200), (signed, 200)]:
        result = tab.request.post(local + "/webhooks/razorpay", data=body,
                                  headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"})
        assert result.status == status
    owner.reload()
    expect(approve).to_be_enabled()
    expect(owner.locator('[name="payment_reference"]')).to_have_value("pay_browser")
    owner.check('[name="confirm_approval"]')
    approve.click()
    expect(owner.locator(".reqcard")).to_contain_text("DELIVERED")
    expect(approve).to_be_disabled()
    assert len(inbox) == 5 and inbox[4]["to"] == [{"email": BUYER}]
    attachment = base64.b64decode(inbox[4]["attachment"][0]["content"])
    assert b"Weekend classes only" in attachment and b"30,000" not in attachment
    tab.goto(local + "/customer")
    expect(tab.locator("#outreach [name=permission]")).not_to_be_checked()
    tab.select_option("#outreach select", label="Kenya")
    tab.fill("#outreach [name=business]", "Example Academy")
    tab.check("#outreach [name=permission]")
    tab.click("#outreach [value=subscribe]")
    expect(tab.locator("#outreach")).to_contain_text("You requested")
    tab.click("#outreach [value=withdraw]")
    expect(tab.locator("#outreach")).to_contain_text("are stopped")
    assert len(inbox) == 5
    print("Optional mobile opt-in and withdrawal passed without triggering email")
    assert not errors, errors
    print("Desktop owner review, simulated checkout, signed capture and single attachment passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
