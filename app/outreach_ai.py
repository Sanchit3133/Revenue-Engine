"""Internal inference API for outreach. No network, credentials or stored inputs.

A small TF-IDF nearest-centroid classifier trained on curated phrases selects
reviewed text. It cannot generate claims, change eligibility or send mail.
"""
from collections import Counter
from functools import lru_cache
from math import log, sqrt
import re

# Each label maps to training examples, a topic and one customer-facing question.
BUSINESS = {
    "appointment": (
        "physiotherapy physiotherapist chiropractor dentist dentistry orthodontics "
        "optometry hairdresser hairdressing grooming wellness yoga pilates massage",
        "an appointment", "Would a morning or an afternoon appointment suit you better?"),
    "tour": (
        "safari safaris trek trekking excursions expeditions adventure holidays "
        "homestay homestays lodge guesthouse hostel villas getaway getaways",
        "a trip", "Would you prefer a shorter itinerary or one with more time at each stop?"),
    "education": (
        "tutors tutoring preschool kindergarten classes workshops learning language "
        "education educators maths coding music conservatory",
        "a course", "Would a sample lesson or the class schedule help you decide?"),
    "retail": (
        "jewellery jewelry apparel clothing fashion textiles footwear florist flowers "
        "ceramics decor electronics stationery furnishings",
        "a product", "Would you like a closer photo or a comparison with a similar item?"),
    "trade": (
        "roofing painters painting carpentry carpenters locksmith landscaping "
        "landscapers renovation renovations flooring tiling masonry welding",
        "an estimate", "Would it help to separate the essential work from the optional extras?"),
    "service": (
        "accountants accounting bookkeeping consultancy consultants branding "
        "creative marketing architects architecture engineering advisory",
        "a project", "Would you like an outline of the first step or a list of what to prepare?"),
    "events": (
        "catering caterers banquet weddings wedding photography photographers "
        "videography events venue venues rentals",
        "an event", "Would checking the date or comparing package options help more?"),
}

PROJECT = {
    "schedule": ("calendar availability slots timetable scheduling reschedule "
                 "calendly calendars reminders cancellations",
                 "Should visitors choose a confirmed slot or request a time for your team to approve?"),
    "sync": ("sync synchronise synchronize syncing records spreadsheets sheets "
             "import export csv reconciliation duplicates airtable database",
             "If two records disagree, which system should be treated as the source of truth?"),
    "inbox": ("inbox enquiries leads intake enquiry replies routing "
              "messages gmail outlook notifications autoresponder mailbox",
              "Who should receive a new enquiry, and how should the team know someone has replied?"),
    "integration": ("api endpoints endpoint rest flask backend oauth integration "
                    "connect authentication subscription subscriptions telegram",
                    "Which API operation should work first, and what should happen if the service is unavailable?"),
    "store": ("cart inventory orders shipping fulfilment fulfillment shopify "
              "woocommerce ecommerce stock tracking products",
              "Which order update should customers receive first, and where is it recorded?"),
}


def _tokens(text):
    return set(re.findall(r"[a-z]{3,}", text[:3200].casefold()))


@lru_cache(maxsize=2)
def _fit(task):
    corpus = BUSINESS if task == "business" else PROJECT
    docs = {key: _tokens(row[0]) for key, row in corpus.items()}
    counts = Counter(word for words in docs.values() for word in words)
    idf = {word: 1 + log((1 + len(docs)) / (1 + count)) for word, count in counts.items()}
    norms = {key: sqrt(sum(idf[w] ** 2 for w in words)) for key, words in docs.items()}
    return docs, idf, norms


def predict(task, text):
    """Return a reviewed label or abstain on unknown or mixed evidence."""
    if task not in ("business", "project") or not isinstance(text, str):
        return None
    docs, idf, norms = _fit(task)
    tokens = _tokens(text).intersection(idf)
    if not tokens:
        return None
    norm = sqrt(sum(idf[w] ** 2 for w in tokens))
    scores = sorted(((sum(idf[w] ** 2 for w in tokens & words) / (norm * norms[key]), key)
                     for key, words in docs.items()), reverse=True)
    best, label = scores[0]
    if best < 0.20 or scores[1][0] > best * 0.6:
        return None
    return label


def first_contact(name, topic, example):
    """Preserve existing specific examples. Never pass contact details here."""
    if topic == "pricing" and name != "your business":
        try:
            label = predict("business", name)
            if label in BUSINESS:
                return BUSINESS[label][1:]
        except Exception:
            # Inference is optional. Do not log private input.
            pass
    return topic, example


def project_question(title, detail, fallback):
    try:
        label = predict("project", title) or predict("project", detail)
        if label in PROJECT:
            return PROJECT[label][1]
    except Exception:
        pass
    return fallback
