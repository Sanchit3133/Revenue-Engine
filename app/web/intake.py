"""Suggest editable intake fields from customer statements only."""
import re

from app.services import get_service

REVIEW_AT = 7
LIMIT = 10
RULES = (
    (r"payment|checkout|pay online|collect fees", "PAYMENT_PAGE"),
    (r"follow[ -]?up|reminders?", "FOLLOW_UP_SYSTEM"),
    (r"auto[ -]?(?:reply|response)|instant repl|respond automatically", "AUTO_RESPONSE"),
    (r"outreach|prospecting", "CUSTOM_OUTREACH_SYSTEM"),
    (r"landing page|website|web page", "LANDING_PAGE"),
    (r"capture|enquir|inquir|leads?|contact form", "LEAD_CAPTURE"),
    (r"integration|custom automation|connect my", "CUSTOM_AUTOMATION"),
    (r"automat|manual work|workflow", "BUSINESS_AUTOMATION"),
)
CURRENCY = r"(?:₹|\$|€|£|INR|USD|GBP|EUR|AED|CAD|AUD|Rs\.?|rupees?|dollars?)"
NUMBER = r"\d[\d,]*(?:\.\d+)?(?:\s*(?:k|lakh[s]?|million|thousand)\b)?"
AMOUNT = rf"(?:{CURRENCY}\s*)?{NUMBER}(?:\s*{CURRENCY})?"
BUDGET = re.compile(
    rf"\b(?:budget|can (?:spend|pay|afford)|allocated|willing to spend)"
    rf"\s*(?:is|of|=|:)?\s*((?:(?:up to|around|about|between|under|max)\s+)?"
    rf"{AMOUNT}(?:\s*(?:-|–|to|and)\s*{AMOUNT})?"
    rf"(?:\s*(?:per |/)?(?:month(?:ly)?|year(?:ly)?|week(?:ly)?|daily|total))?)",
    re.I,
)


def suggest(data, history):
    needs = []
    budget = ""
    previous = ""
    guided = [{"role": "user", "content": answer} for answer in data.get("answers", [])
              if isinstance(answer, str)]
    for item in guided + history:
        message = item["content"].strip()
        if item["role"] == "assistant":
            previous = message
            continue
        if message.endswith("?") and not re.match(r"(?i)^(can|could|would) you (build|make|create|design|automate)", message):
            continue
        match = BUDGET.search(message)
        if match:
            budget = match[1].strip()
            before = re.sub(r"(?i)\b(?:(?:and|with)\s+)?(?:my|our|the|a|updated|i)\s*$", "", message[:match.start()])
            message = before.rstrip(" ,.") + " " + message[match.end():].lstrip(" ,.")
        elif re.fullmatch(AMOUNT + r"[.!]?", message, re.I) and (
            "budget" in previous.lower() or re.search(CURRENCY, message, re.I)
        ):
            budget = message.rstrip(".!")
            continue
        message = re.sub(r"(?i)(?:\b(?:and|my|our)\s*)+$", "", message.strip(" .,;!"))
        if (len(message) >= 8 and message not in needs
                and not re.fullmatch(r"(?i)(thank you|thanks|looks good|please proceed|go ahead)[.! ]*", message)):
            needs.append(message)
    context = data.get("biggest_problem") or ""
    key, reason = next(((key, line) for line in [*reversed(needs), context]
                        for pattern, key in RULES if re.search(pattern, line, re.I)), (None, ""))
    service = get_service(key) if key else None
    return {
        "requirements": "\n".join(needs or [context])[:3000],
        "budget": budget,
        "service_key": key,
        "recommendation": (
            f"For {data.get('business_name') or 'your business'}, consider "
            f"{service.name} to address this need: {reason[:180]}"
            if service else "Choose the service that fits your needs or describe your goal in chat."
        ),
        "exchanges": sum(item["role"] == "user" for item in history),
        "limit": LIMIT,
    }
