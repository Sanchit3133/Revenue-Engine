"""Build a public review list from the project's RSS integrations. Never send."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import os
import re
from urllib.request import Request, urlopen
from xml.etree import ElementTree

# The hosted workflow executes this file directly from the repository root.
if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.outreach_ai import project_question

FEEDS = {
    "Make": "https://community.make.com/c/hire-a-pro/hire-help/74.rss",
    "n8n": "https://community.n8n.io/c/jobs/13.rss",
    "WordPress": "https://jobs.wordpress.net/feed/",
}
LIMIT = 2_000_000
SKIP = re.compile(
    r"\b(closed|filled|hired|cancelled|unpaid|volunteer|internship|for hire|"
    r"translator|translation|apague|open to work|offering services|application for|how to apply|guidelines)\b", re.I)
SERVICE = re.compile(
    r"automati|make \+|wordpress|word press|integrat|website|web dev|booking|crm|python|flask|api\b|webhook|"
    r"form\b|e-?mail|payment|landing page|backend|back.end|wordpress|n8n|make\.com", re.I)
INDIA = re.compile(
    r"\b(india|inr|guwahati|delhi|mumbai|bengaluru|bangalore|kolkata|hyderabad|"
    r"pune|chennai|jaipur|kochi|ahmedabad)\b|₹", re.I)



# Only trusted prompts are published. Treat every feed as untrusted input.
QUESTIONS = (
    (r"quickbooks|qb.s payment|invoice paid|review after .*payment",
     "Should partial payments wait until the invoice balance reaches zero, and how should repeat customers be handled?"),
    (r"print.on.demand|coloring book",
     "Does the printer need one finished PDF per order or separate files for the cover and interior?"),
    (r"voice|inbound call",
     "When a caller needs a person, where should the conversation and callback details go?"),
    (r"gravity forms?|renewal",
     "Can we trace one test submission from the form through CRM tagging to its confirmation email?"),
    (r"playwright|lighthouse",
     "Which pages should pass the first automated audit, and what should happen on timeout?"),
    (r"booking|appointment|reservation",
     "Does the customer need an instant reservation or should someone confirm availability first?"),
    (r"stripe|payment notification|checkout",
     "If the payment notification arrives twice, which order ID can we use to prevent duplicate fulfilment?"),
    (r"ai automation|ai implementation|ai agent",
     "Which decisions can run automatically, and which ones require a person to approve them?"),
    (r"webhook",
     "Which events should trigger the integration, and how do you identify a duplicate event?"),
    (r"security|permission",
     "What should each user role be allowed to change, and is there a staging site for testing?"),
    (r"form|enquir|contact page",
     "Are visitors seeing submission errors, or do successful submissions go missing before they reach the team?"),
    (r"crm|follow.up|email",
     "Which event starts the follow-up, and what should stop it when a customer replies?"),
    (r"website|web design|wordpress|landing page",
     "What is the main task a visitor should be able to finish on a phone?"),
)


def scope_question(title, detail):
    for part in (title, detail):
        for pattern, question in QUESTIONS:
            if re.search(pattern, part, re.I):
                return question
    return project_question(
        title, detail, "Which manual step would you like to replace first, and how would you verify the result?"
    )


def parse(source, raw, now):
    if len(raw) > LIMIT or b"<!DOCTYPE" in raw.upper() or b"\0" in raw:
        raise ValueError("unsafe or oversized feed")
    items = ElementTree.fromstring(raw).findall("./channel/item")
    host = FEEDS[source].split("/")[2]
    result = {}
    valid = 0
    for item in items:
        link = (item.findtext("link") or "").strip().split("?")[0].split("#")[0]
        if not re.fullmatch(r"https://" + re.escape(host) + r"/[A-Za-z0-9_/-]+", link):
            continue
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
            if date.tzinfo is None:
                continue
            date = date.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            continue
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        valid += 1
        if not now - timedelta(days=7) <= date <= now or SKIP.search(title):
            continue
        detail = re.sub(r"<[^>]*>", " ", item.findtext("description") or "")[:3000]
        if not SERVICE.search(title) and not (source == "Make" and SERVICE.search(detail)):
            continue
        # Never reproduce untrusted titles, contact details or HTML in a public report.
        region = "India mentioned" if INDIA.search(title + " " + detail) else "Check location"
        tags = [tag for tag, pattern in (
            ("Web", r"web|landing|wordpress"), ("Python", r"python|flask"),
            ("Enquiries", r"lead|crm|form|book|mail"), ("Payments", r"payment|checkout"),
            ("Integration", r"api|webhook|integrat|automat|n8n|make\.com")
        ) if re.search(pattern, title, re.I)]
        result[link] = (date, source, region, ", ".join(tags) or "Review scope",
                        scope_question(title, detail))
    if not valid:
        raise ValueError("no usable RSS entries")
    return result


def check(source):
    try:
        request = Request(FEEDS[source], headers={"User-Agent": "RevenueEngine/1.0 (RSS reader)"})
        with urlopen(request, timeout=15) as response:
            if response.geturl() != FEEDS[source]:
                raise ValueError("unexpected redirect")
            return parse(source, response.read(LIMIT + 1), datetime.now(timezone.utc))
    except Exception as exc:
        print(f"::warning::{source} feed failed ({type(exc).__name__})")
        return None


def build(check_feed=check):
    rows = {}
    lines = ["## Opportunity finder · previous seven days", "",
             "Public leads for review only. Check the original terms, open status, "
             "location and prior contact before responding. No marketing consent inferred.", ""]
    healthy = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, batch in zip(FEEDS, pool.map(check_feed, FEEDS)):
            if batch is not None:
                healthy += 1
                rows.update(batch)
            lines.append(f"- {name} · " + ("unavailable" if batch is None else f"{len(batch)} matches"))
    lines.extend(["", "Published UTC | Source | Service | Region | Suggested scope question", "---|---|---|---|---"])
    for url, (date, source, region, tags, question) in sorted(
            rows.items(), key=lambda pair: pair[1][0], reverse=True):
        lines.append(f"{date:%Y-%m-%d %H:%M} | [{source}]({url}) | {tags} | {region} | {question}")
    return "\n".join(lines), healthy


if __name__ == "__main__":
    report, count = build()
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            print(report, file=output)
    if not count:
        raise SystemExit("No healthy integrations")
