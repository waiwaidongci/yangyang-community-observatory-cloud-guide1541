"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid],
            "violation_count": sum(not valid for _, valid in checks)}

CHANNELS = ("visitor-guidance", "telescope-desk")
KINDS = ("deck-policy", "checkpoint-observation", "tour-hours")


def validate(raw):
    base = common_record(raw, ("observatory", "deck", "season", "policy_revision", "kind", "details"))
    kind, detail = choice(raw["kind"], KINDS), raw["details"]
    if kind == "deck-policy":
        releases.fields(detail, ("checkpoints", "max_cloud_percent", "min_visibility_km10", "freshness"))
        parsed = {"checkpoints": keys(detail["checkpoints"], minimum=2),
                  "max_cloud_percent": releases.integer(detail["max_cloud_percent"], 0, 100),
                  "min_visibility_km10": releases.integer(detail["min_visibility_km10"], 0, 500),
                  "freshness": releases.integer(detail["freshness"], 1, 180)}
    elif kind == "checkpoint-observation":
        releases.fields(detail, ("checkpoint", "observed_at", "cloud_percent", "visibility_km10"))
        parsed = {"checkpoint": releases.key(detail["checkpoint"]), "observed_at": releases.integer(detail["observed_at"], 0, 1440),
                  "cloud_percent": releases.integer(detail["cloud_percent"], 0, 100),
                  "visibility_km10": releases.integer(detail["visibility_km10"], 0, 500)}
    else:
        releases.fields(detail, ("minutes", "group"))
        parsed = {"minutes": interval(detail["minutes"], 0, 1440), "group": releases.key(detail["group"])}
    return base | {name: releases.key(raw[name]) for name in ("observatory", "deck", "season", "policy_revision")} | {
        "kind": kind, "details": parsed}


def query(raw):
    base = common_query(raw, ("observatory", "deck", "season", "policy_revision", "group", "at"))
    return base | {name: releases.key(raw[name]) for name in ("observatory", "deck", "season", "policy_revision", "group")} | {
        "at": releases.integer(raw["at"], 0, 1439)}


def search_fields(record):
    return [(record["observatory"], 5), (record["deck"], 7), (record["season"], 2), (record["policy_revision"], 5),
            (record["details"].get("checkpoint", ""), 4)]


def relevance(question, row, clock):
    if any(question[name] != row[name] for name in ("observatory", "deck", "season", "policy_revision")):
        return None
    detail = row["details"]
    if row["kind"] == "tour-hours" and question["group"] != detail["group"]:
        return None
    if row["kind"] == "checkpoint-observation" and detail["observed_at"] > question["at"]:
        return None
    return 10


def narrow(scored):
    return scored


def _screen(question, policy, rows, tours):
    present = {}
    at = question["at"]
    for row in rows:
        point = row["checkpoint"]
        if point in policy["checkpoints"] and at - row["observed_at"] <= policy["freshness"]:
            present.setdefault(point, []).append(row)
    unknown = sorted(set(policy["checkpoints"]) - present.keys())
    clouds, visibility, conflict, selected_times = [], [], [], {}
    for point, values in sorted(present.items()):
        latest = max(row["observed_at"] for row in values)
        selected_times[point] = latest
        finalists = {(row["cloud_percent"], row["visibility_km10"]) for row in values if row["observed_at"] == latest}
        if len(finalists) > 1:
            conflict.append(point)
        if any(cloud > policy["max_cloud_percent"] for cloud, _ in finalists):
            clouds.append(point)
        if any(sight < policy["min_visibility_km10"] for _, sight in finalists):
            visibility.append(point)
    in_window = any(row["minutes"][0] <= at < row["minutes"][1] for row in tours)
    metrics = diagnosis("deck-checkpoint-weather-envelope",
        {"checkpoints": policy["checkpoints"], "max_cloud_percent": policy["max_cloud_percent"],
         "min_visibility_km10": policy["min_visibility_km10"], "freshness_minutes": policy["freshness"]},
        {"fresh_checkpoints": len(present), "missing_checkpoints": unknown, "overcast": clouds, "limited_visibility": visibility,
         "conflicting_checkpoints": conflict, "tour_window_open": in_window}, [
            ("fresh_checkpoint_coverage", not unknown), ("observation_consistency", not conflict), ("cloud_ceiling", not clouds),
            ("visibility", not visibility), ("scheduled_tour", in_window),
        ])
    return metrics, selected_times


def decide(question, ranked, reader, channel, hidden, clock):
    if hidden or channel not in CHANNELS or not ranked:
        return unverified()
    policy_rows = [row for _, row in ranked if row["payload"]["kind"] == "deck-policy"]
    if len(policy_rows) != 1:
        return result("weather_runbook_missing", False), policy_rows
    policy = policy_rows[0]["payload"]["details"]
    measures = [row["payload"]["details"] for _, row in ranked if row["payload"]["kind"] == "checkpoint-observation"]
    tours = [row["payload"]["details"] for _, row in ranked if row["payload"]["kind"] == "tour-hours"]
    report, selected_times = _screen(question, policy, measures, tours)
    cited = [row for _, row in ranked if row["payload"]["kind"] != "checkpoint-observation" or
             selected_times.get(row["payload"]["details"]["checkpoint"]) == row["payload"]["details"]["observed_at"]]
    if report["failed"]:
        return result("observatory_weather_review", False, diagnostic=report), cited
    return result("observatory_citation_ready", True, deck=question["deck"], for_group=question["group"],
                  at=question["at"], runbook=question["policy_revision"], diagnostic=report), cited
