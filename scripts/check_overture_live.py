"""Read-only, one-city Overture smoke check. Never persists leads or visits business sites."""
from scripts.overture_source import City, download_city_places
from scripts.overture_discovery import normalize_feature, _weighted_segment_order


def main():
    city = City("Indore", "IN", 22.7196, 75.8577, 0)
    try:
        features = download_city_places(city)
    except RuntimeError as exc:
        cause = exc.__cause__
        if getattr(cause, "stderr", None):
            print(cause.stderr[-1200:])
        raise
    print(f"Indore, India: {len(features)} live Overture places")
    from collections import Counter
    props = [f.get("properties", {}) for f in features]
    print("Top-level IDs", sum(bool(f.get("id")) for f in features))
    print("Field shapes", Counter((k, type(v).__name__) for p in props for k, v in p.items() if v))
    print("Source labels", Counter(s.get("dataset") for p in props for s in (p.get("sources") or []) if isinstance(s, dict)))
    segments = _weighted_segment_order()
    eligible = matches = 0
    for feature in features:
        place = normalize_feature(feature)
        if not place:
            continue
        eligible += 1
        text = (place["business_name"] + " " + place["category_text"]).lower()
        matches += any(term in text for segment in segments for term in segment[3])
    print(f"Normalized {eligible} eligible places, {matches} segment matches. No outreach or persistence.")
    if not matches:
        raise RuntimeError("No eligible segment matches in the bounded sample")


if __name__ == "__main__":
    main()
