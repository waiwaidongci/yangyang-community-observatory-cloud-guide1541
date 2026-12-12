"""Phone-relay shift planning over the published evidence and registered audiences.

A shift fixes one open answer (a citation query plus its observation slot) and a
roster of candidate calls.  A call can only be placed when both parties can issue
the same edition and the same citation group on the written channel at that slot.
One fixed table is then evaluated against every recorded night; line outages and
empty handoffs are simulated without mutating published state.
"""
from itertools import combinations
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import audiences, decisions, index, releases

MAX_NIGHTS = 8
MAX_CALLS = 20
MAX_SLOT_SPAN = 32
MAX_LINES = 16
LIVE_NIGHT = "live"


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS relay_shifts (
        shift TEXT PRIMARY KEY, shelf TEXT NOT NULL REFERENCES live_shelf(id),
        duty_actor TEXT NOT NULL, start_slot INTEGER NOT NULL, end_slot INTEGER NOT NULL,
        query TEXT NOT NULL, captains TEXT NOT NULL,
        opened_clock INTEGER NOT NULL, opened_generation INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS relay_nights (
        shift TEXT NOT NULL REFERENCES relay_shifts(shift), night TEXT NOT NULL,
        broken_lines TEXT NOT NULL, PRIMARY KEY(shift,night)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS relay_roster (
        shift TEXT NOT NULL REFERENCES relay_shifts(shift), call_id TEXT NOT NULL,
        slot INTEGER NOT NULL, caller TEXT NOT NULL, callee TEXT NOT NULL,
        channel TEXT NOT NULL, line TEXT NOT NULL,
        eligible INTEGER NOT NULL, reason TEXT,
        PRIMARY KEY(shift,call_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS relay_plans (
        shift TEXT NOT NULL REFERENCES relay_shifts(shift), version INTEGER NOT NULL,
        basis TEXT NOT NULL CHECK(basis IN ('opening','continuation')),
        from_slot INTEGER NOT NULL, through_slot INTEGER NOT NULL,
        plan_calls TEXT NOT NULL, worst_teams INTEGER NOT NULL, full_nights INTEGER NOT NULL,
        frontier TEXT NOT NULL, selected INTEGER NOT NULL,
        PRIMARY KEY(shift,version)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS relay_receipts (
        shift TEXT NOT NULL REFERENCES relay_shifts(shift), night TEXT NOT NULL,
        call_id TEXT NOT NULL, slot INTEGER NOT NULL,
        caller TEXT NOT NULL, callee TEXT NOT NULL, channel TEXT NOT NULL, line TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('signed','skipped','unreachable','ineligible')),
        reason TEXT, edition TEXT, generation INTEGER, profile_epoch INTEGER,
        citations TEXT, broken_lines TEXT NOT NULL, receipt_no TEXT UNIQUE,
        PRIMARY KEY(shift,night,call_id)
    )""")


# ---------------------------------------------------------------------------
# Admission helpers
# ---------------------------------------------------------------------------

def _line_list(raw, *, allow_empty=True, maximum=MAX_LINES):
    if not isinstance(raw, list) or not (allow_empty or raw) or len(raw) > maximum:
        raise ValueError(f"Use at most {maximum} line identifiers")
    lines = [releases.key(item) for item in raw]
    if len(set(lines)) != len(lines):
        raise ValueError("Duplicate line entry")
    return lines


def _parse_nights(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_NIGHTS:
        raise ValueError(f"Provide one to {MAX_NIGHTS} nights")
    nights, seen = [], set()
    for item in raw:
        releases.fields(item, ("night", "broken_lines"))
        name = releases.key(item["night"])
        if name in seen:
            raise ValueError("Duplicate night entry")
        seen.add(name)
        nights.append({"night": name, "broken_lines": frozenset(_line_list(item["broken_lines"]))})
    return nights


def _parse_roster(raw, start_slot, end_slot, actors):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_CALLS:
        raise ValueError(f"Provide one to {MAX_CALLS} candidate calls")
    calls, full_keys = [], set()
    for offset, item in enumerate(raw, 1):
        releases.fields(item, ("slot", "caller", "callee", "channel", "line"))
        slot = releases.integer(item["slot"])
        if not start_slot <= slot <= end_slot:
            raise ValueError("Call slot is outside the reported shift range")
        caller, callee = releases.key(item["caller"]), releases.key(item["callee"])
        if caller == callee:
            raise ValueError("A call needs two distinct parties")
        channel, line = releases.key(item["channel"]), releases.key(item["line"])
        for actor in (caller, callee):
            if actor not in actors:
                raise ValueError(f"Actor {actor} has no registered audience profile")
        signature = (slot, caller, callee, channel, line)
        if signature in full_keys:
            raise ValueError("Duplicate candidate call")
        full_keys.add(signature)
        calls.append({"call_id": f"c{offset}", "slot": slot, "caller": caller, "callee": callee,
                      "channel": channel, "line": line})
    return calls


def _conflict_free(subset):
    """A placed table may occupy each person at most once per slot."""
    busy = set()
    for call in subset:
        for actor in (call["caller"], call["callee"]):
            mark = (call["slot"], actor)
            if mark in busy:
                return False
            busy.add(mark)
    return True


def _known_actors(db, shelf_id):
    return {row["actor"] for row in db.execute(
        "SELECT DISTINCT actor FROM reader_profiles WHERE shelf=?", (shelf_id,))}


# ---------------------------------------------------------------------------
# Per-slot issuability, evaluated against a simulated evidence clock
# ---------------------------------------------------------------------------

def eligibility(db, shelf_id, slot, actor, channel, query):
    """Return whether this actor can issue the open answer on this channel at slot."""
    shelf = dict(releases.head(db, shelf_id))
    shelf["clock"] = slot
    try:
        reader = audiences.require(db, shelf, actor, channel)
        visible, excluded, _ = index.candidates(db, shelf, reader, query)
        decision, references = decisions.compile_answer(
            query, visible, reader, channel, excluded, slot)
    except ServiceError as exc:
        return {"ok": False, "reason": exc.code}
    if not decision["issuable"]:
        return {"ok": False, "reason": decision["state"]}
    citations = [index.citation(record, shelf, reader, channel) for record in references]
    group = tuple(sorted((item["document"], item["revision"]) for item in citations))
    return {"ok": True, "edition": shelf["active"], "generation": shelf["generation"],
            "epoch": reader.epoch, "group": group, "citations": citations}


def _mark_roster(db, shift, calls, query):
    for call in calls:
        sender = eligibility(db, shift["shelf"], call["slot"], call["caller"], call["channel"], query)
        if not sender["ok"]:
            call["eligible"], call["reason"] = False, sender["reason"]
            continue
        receiver = eligibility(db, shift["shelf"], call["slot"], call["callee"], call["channel"], query)
        if not receiver["ok"]:
            call["eligible"], call["reason"] = False, receiver["reason"]
        elif (sender["edition"], sender["group"]) != (receiver["edition"], receiver["group"]):
            call["eligible"], call["reason"] = False, "citation_set_differs"
        else:
            call["eligible"], call["reason"] = True, None


# ---------------------------------------------------------------------------
# Fixed-table simulation and Pareto frontier search
# ---------------------------------------------------------------------------

def _all_subsets(items):
    for size in range(len(items) + 1):
        for subset in combinations(items, size):
            yield subset


def _apply_slot(masks, subset, night_lines, bit):
    """Propagate one slot; recipients can only relay from the next slot."""
    outcome = []
    for night_index, mask in enumerate(masks):
        broken = night_lines[night_index]
        added = 0
        for call in subset:
            if (mask >> bit[call["caller"]]) & 1 and call["line"] not in broken:
                added |= 1 << bit[call["callee"]]
        outcome.append(mask | added)
    return tuple(outcome)


def _score_masks(masks, captain_mask, captain_count):
    counts = [(mask & captain_mask).bit_count() for mask in masks]
    return min(counts), sum(count == captain_count for count in counts)


def _merge_identical(states):
    """States that produce the same per-night masks differ only in table choice;
    keep the lexicographically smallest concrete table, which still reaches them."""
    kept = {}
    for masks, plan in states.items():
        previous = kept.get(masks)
        if previous is None or plan < previous:
            kept[masks] = plan
    return kept


def _frontier_from_states(states, captain_mask, captain_count):
    scored = []
    for masks, plan in states.items():
        worst, full = _score_masks(masks, captain_mask, captain_count)
        scored.append({"worst_teams": worst, "full_nights": full,
                       "plan_calls": list(plan), "masks": masks})
    if not scored:
        scored.append({"worst_teams": 0, "full_nights": 0, "plan_calls": [], "masks": ()})
    # Strict Pareto domination: a table is dropped only when a different table is at
    # least as good on both metrics and strictly better on at least one.  Equal-score
    # tables survive here; identical score pairs are de-duplicated afterwards.
    frontier = [row for row in scored if not any(
        other is not row
        and other["worst_teams"] >= row["worst_teams"]
        and other["full_nights"] >= row["full_nights"]
        and (other["worst_teams"] > row["worst_teams"]
             or other["full_nights"] > row["full_nights"])
        for other in scored)]
    frontier.sort(key=lambda row: (-row["worst_teams"], -row["full_nights"],
                                   (len(row["plan_calls"]), row["plan_calls"])))
    paired, seen_pairs = [], set()
    for row in frontier:
        pair = (row["worst_teams"], row["full_nights"])
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            paired.append(row)
    return paired


def _advance_states(states, candidates, night_lines, bit):
    next_states = {}
    for masks, plan in states.items():
        for subset in _all_subsets(candidates):
            if not _conflict_free(subset):
                continue
            new_masks = _apply_slot(masks, subset, night_lines, bit)
            new_plan = plan + tuple(call["call_id"] for call in subset)
            previous = next_states.get(new_masks)
            if previous is None or new_plan < previous:
                next_states[new_masks] = new_plan
    return _merge_identical(next_states)


def _search(calls, nights, slots, bit, duty_bit, captain_mask, captain_count):
    night_lines = [night["broken_lines"] for night in nights]
    initial = tuple(1 << duty_bit for _ in nights)
    states = {initial: ()}
    by_slot = {}
    for call in calls:
        if call["eligible"]:
            by_slot.setdefault(call["slot"], []).append(call)
    for slot in slots:
        states = _advance_states(states, by_slot.get(slot, []), night_lines, bit)
    return _frontier_from_states(states, captain_mask, captain_count)


def _trace(plan_ids, roster, nights, slots, bit, duty_bit, captains):
    roster_by_id = {call["call_id"]: call for call in roster}
    report = []
    for night in nights:
        holders, paths, earliest = {duty_bit}, {duty_bit: []}, {}
        for slot in slots:
            # Recipients can only relay from the next slot: every call at this slot is
            # judged against the holders present when the slot opened.
            start_holders = set(holders)
            next_holders = set(holders)
            for call_id in plan_ids:
                call = roster_by_id[call_id]
                if call["slot"] != slot or call["line"] in night["broken_lines"]:
                    continue
                sender_bit = bit[call["caller"]]
                receiver_bit = bit[call["callee"]]
                if sender_bit in start_holders and receiver_bit not in next_holders:
                    next_holders.add(receiver_bit)
                    paths[receiver_bit] = paths[sender_bit] + [call_id]
                    earliest[receiver_bit] = slot
            holders = next_holders
        report.append({"night": night["night"], "captains": [
            {"captain": captain, "received": bit[captain] in holders,
             "slot": earliest.get(bit[captain]), "path": paths.get(bit[captain], [])}
            for captain in captains]})
    return report


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _shift(db, shift_id):
    row = db.execute("SELECT * FROM relay_shifts WHERE shift=?",
                     (releases.key(shift_id),)).fetchone()
    if row is None:
        raise ServiceError(404, "relay_shift_unknown", "Relay shift is unavailable")
    return dict(row)


def _load_roster(db, shift_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM relay_roster WHERE shift=? ORDER BY call_id", (shift_id,))]


def _load_nights(db, shift_id):
    return [{"night": row["night"], "broken_lines": frozenset(json.loads(row["broken_lines"]))}
            for row in db.execute("SELECT * FROM relay_nights WHERE shift=? ORDER BY night", (shift_id,))]


def _active_plan(db, shift_id):
    row = db.execute("SELECT * FROM relay_plans WHERE shift=? ORDER BY version DESC LIMIT 1",
                     (shift_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "relay_plan_unknown", "Relay shift has no plan")
    return dict(row)


def _bit_index(actors):
    return {actor: offset for offset, actor in enumerate(sorted(actors))}


def _persist_plan(db, shift, version, basis, from_slot, through_slot, frontier, selected_row):
    db.execute("UPDATE relay_plans SET selected=0 WHERE shift=?", (shift["shift"],))
    db.execute("INSERT INTO relay_plans VALUES(?,?,?,?,?,?,?,?,?,?)", (
        shift["shift"], version, basis, from_slot, through_slot,
        encode(selected_row["plan_calls"]), selected_row["worst_teams"],
        selected_row["full_nights"],
        encode([{key: row[key] for key in ("worst_teams", "full_nights", "plan_calls")}
                for row in frontier]), 1))


def _plan_summary(row):
    return {"version": row["version"], "basis": row["basis"], "selected": bool(row["selected"]),
            "from_slot": row["from_slot"], "through_slot": row["through_slot"],
            "plan_calls": json.loads(row["plan_calls"]),
            "worst_teams": row["worst_teams"], "full_nights": row["full_nights"],
            "frontier": json.loads(row["frontier"])}


def open_shift(db, raw):
    releases.fields(raw, ("shelf", "shift", "duty_actor", "start_slot", "end_slot",
                          "captains", "nights", "calls", "query"))
    shelf = releases.head(db, raw["shelf"])
    shift_id = releases.key(raw["shift"])
    if db.execute("SELECT 1 FROM relay_shifts WHERE shift=?", (shift_id,)).fetchone():
        raise ServiceError(409, "relay_shift_exists", "Relay shift identifier is already in use")
    start_slot = releases.integer(raw["start_slot"])
    end_slot = releases.integer(raw["end_slot"], start_slot)
    if end_slot < start_slot:
        raise ValueError("The shift end slot cannot precede its start slot")
    if end_slot - start_slot + 1 > MAX_SLOT_SPAN:
        raise ValueError(f"Shift can cover at most {MAX_SLOT_SPAN} slots")
    duty = releases.key(raw["duty_actor"])
    captains = decisions.keys(raw["captains"], minimum=1, maximum=12)
    if duty in captains:
        raise ValueError("The duty actor already holds the answer and cannot be a captain")
    query = decisions.query(raw["query"])
    nights = _parse_nights(raw["nights"])
    actors = _known_actors(db, shelf["id"])
    for actor in (duty, *captains):
        if actor not in actors:
            raise ValueError(f"Actor {actor} has no registered audience profile")
    # The duty actor must currently hold a live, unrevoked profile.
    audiences.require(db, shelf, duty)
    calls = _parse_roster(raw["calls"], start_slot, end_slot, actors)
    shift = {"shift": shift_id, "shelf": shelf["id"], "duty_actor": duty,
             "start_slot": start_slot, "end_slot": end_slot}
    _mark_roster(db, shift, calls, query)
    db.execute("INSERT INTO relay_shifts VALUES(?,?,?,?,?,?,?,?,?)",
               (shift_id, shelf["id"], duty, start_slot, end_slot, encode(query),
                encode(captains), shelf["clock"], shelf["generation"]))
    db.executemany("INSERT INTO relay_nights VALUES(?,?,?)",
                   ((shift_id, night["night"], encode(sorted(night["broken_lines"]))) for night in nights))
    db.executemany("INSERT INTO relay_roster VALUES(?,?,?,?,?,?,?,?,?)",
                   ((shift_id, call["call_id"], call["slot"], call["caller"], call["callee"],
                     call["channel"], call["line"], int(call["eligible"]), call["reason"])
                    for call in calls))
    slots = list(range(start_slot, end_slot + 1))
    all_actors = actors & {duty, *captains,
                           *(name for call in calls for name in (call["caller"], call["callee"]))}
    bit = _bit_index(all_actors)
    captain_mask = sum(1 << bit[captain] for captain in captains)
    frontier = _search(calls, nights, slots, bit, bit[duty], captain_mask, len(captains))
    selected = frontier[0]
    _persist_plan(db, {**shift, "shift": shift_id}, 1, "opening", start_slot, end_slot, frontier, selected)
    best_worst = max(row["worst_teams"] for row in frontier)
    best_full = max(row["full_nights"] for row in frontier)
    return _opening_response(shift_id, shelf, duty, start_slot, end_slot, query, captains,
                             nights, calls, frontier, selected, best_worst, best_full)


def _opening_response(shift_id, shelf, duty, start_slot, end_slot, query, captains,
                      nights, calls, frontier, selected, best_worst, best_full):
    return {"shift": shift_id, "shelf": shelf["id"], "slots": [start_slot, end_slot],
            "duty_actor": duty, "query": query, "captains": captains,
            "nights": [{"night": night["night"], "broken_lines": sorted(night["broken_lines"])}
                       for night in nights],
            "roster": [{"call_id": call["call_id"], "slot": call["slot"], "caller": call["caller"],
                        "callee": call["callee"], "channel": call["channel"], "line": call["line"],
                        "eligible": call["eligible"], "reason": call["reason"]} for call in calls],
            "frontier": [{key: row[key] for key in ("worst_teams", "full_nights", "plan_calls")}
                         for row in frontier],
            "selected": {"version": 1, "plan_calls": selected["plan_calls"],
                         "worst_teams": selected["worst_teams"], "full_nights": selected["full_nights"]},
            "best": {"worst_teams": best_worst, "full_nights": best_full},
            "gaps": {"teams": best_worst - selected["worst_teams"],
                     "nights": best_full - selected["full_nights"]}}


def inspect(db, raw):
    releases.fields(raw, ("shift",))
    shift = _shift(db, raw["shift"])
    shift_id = shift["shift"]
    roster = _load_roster(db, shift_id)
    nights = _load_nights(db, shift_id)
    captains, query = json.loads(shift["captains"]), json.loads(shift["query"])
    plans = [_plan_summary(dict(row)) for row in db.execute(
        "SELECT * FROM relay_plans WHERE shift=? ORDER BY version", (shift_id,))]
    active = _active_plan(db, shift_id)
    selected_calls = json.loads(active["plan_calls"])
    slots = list(range(shift["start_slot"], shift["end_slot"] + 1))
    all_actors = {shift["duty_actor"], *captains,
                  *(name for call in roster for name in (call["caller"], call["callee"]))}
    bit = _bit_index(all_actors)
    delivery = _trace(selected_calls, roster, nights, slots, bit, bit[shift["duty_actor"]], captains)
    frontier = json.loads(active["frontier"])
    best_worst = max(row["worst_teams"] for row in frontier)
    best_full = max(row["full_nights"] for row in frontier)
    return {"shift": shift_id, "shelf": shift["shelf"], "slots": [shift["start_slot"], shift["end_slot"]],
            "duty_actor": shift["duty_actor"], "query": query, "captains": captains,
            "nights": [{"night": night["night"], "broken_lines": sorted(night["broken_lines"])}
                       for night in nights],
            "roster": [{"call_id": call["call_id"], "slot": call["slot"], "caller": call["caller"],
                        "callee": call["callee"], "channel": call["channel"], "line": call["line"],
                        "eligible": bool(call["eligible"]), "reason": call["reason"]} for call in roster],
            "plans": plans,
            "selected": {"version": active["version"], "plan_calls": selected_calls,
                         "worst_teams": active["worst_teams"], "full_nights": active["full_nights"]},
            "best": {"worst_teams": best_worst, "full_nights": best_full},
            "gaps": {"teams": best_worst - active["worst_teams"],
                     "nights": best_full - active["full_nights"]},
            "delivery": delivery}


# ---------------------------------------------------------------------------
# Live slot registration and receipts
# ---------------------------------------------------------------------------

def _receipt_number(shift_id, night, call_id):
    return "relay-" + payload_hash([shift_id, night, call_id])[:32]


def register_slot(db, raw):
    releases.fields(raw, ("shift", "slot"), ("night", "broken_lines"))
    shift = _shift(db, raw["shift"])
    shift_id = shift["shift"]
    slot = releases.integer(raw["slot"])
    if not shift["start_slot"] <= slot <= shift["end_slot"]:
        raise ValueError("Slot is outside the reported shift range")
    night = releases.key(raw.get("night", LIVE_NIGHT))
    broken = frozenset(_line_list(raw.get("broken_lines", [])))
    shelf = releases.head(db, shift["shelf"])
    if shelf["clock"] != slot:
        raise ServiceError(409, "relay_slot_not_due", "Advance the evidence clock to this slot first")
    previous = [dict(row) for row in db.execute(
        "SELECT * FROM relay_receipts WHERE shift=? AND night=? AND slot=? ORDER BY call_id",
        (shift_id, night, slot))]
    if previous:
        return {"shift": shift_id, "night": night, "slot": slot,
                "outcomes": [_outcome(row) for row in previous], "replayed": True}
    last = db.execute("SELECT coalesce(max(slot),?) FROM relay_receipts WHERE shift=? AND night=?",
                      (shift["start_slot"] - 1, shift_id, night)).fetchone()[0]
    if slot != last + 1:
        raise ServiceError(409, "relay_slot_moved", "Register this night's slots in order")
    active = _active_plan(db, shift_id)
    planned = set(json.loads(active["plan_calls"]))
    roster = [call for call in _load_roster(db, shift_id)
              if call["slot"] == slot and call["call_id"] in planned]
    holders = {shift["duty_actor"]}
    holders.update(row["callee"] for row in db.execute(
        "SELECT callee FROM relay_receipts WHERE shift=? AND night=? AND status='signed'",
        (shift_id, night)))
    query = json.loads(shift["query"])
    outcomes = []
    for call in roster:
        status, reason, edition, generation, epoch, citations = "signed", None, None, None, None, None
        if call["caller"] not in holders:
            status, reason = "skipped", "sender_without_answer"
        elif call["line"] in broken:
            status, reason = "unreachable", "line_down"
        else:
            sender = eligibility(db, shift["shelf"], slot, call["caller"], call["channel"], query)
            receiver = eligibility(db, shift["shelf"], slot, call["callee"], call["channel"], query)
            if not sender["ok"]:
                status, reason = "ineligible", sender["reason"]
            elif not receiver["ok"]:
                status, reason = "ineligible", receiver["reason"]
            elif (sender["edition"], sender["group"]) != (receiver["edition"], receiver["group"]):
                status, reason = "ineligible", "citation_set_differs"
            else:
                edition, generation = receiver["edition"], receiver["generation"]
                epoch, citations = receiver["epoch"], receiver["citations"]
        receipt_no = None
        if status == "signed":
            receipt_no = _receipt_number(shift_id, night, call["call_id"])
        db.execute("INSERT INTO relay_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (shift_id, night, call["call_id"], slot, call["caller"], call["callee"],
                    call["channel"], call["line"], status, reason, edition, generation, epoch,
                    encode(citations if citations is not None else []), encode(sorted(broken)),
                    receipt_no))
        row = {"call_id": call["call_id"], "status": status, "reason": reason,
               "receipt_no": receipt_no}
        outcomes.append(row)
    return {"shift": shift_id, "night": night, "slot": slot, "outcomes": outcomes, "replayed": False}


def _outcome(row):
    return {"call_id": row["call_id"], "status": row["status"], "reason": row["reason"],
            "receipt_no": row["receipt_no"]}


def read_receipt(db, raw):
    releases.fields(raw, ("shift", "receipt_no", "actor"))
    shift = _shift(db, raw["shift"])
    receipt_no = releases.key(raw["receipt_no"])
    actor = releases.key(raw["actor"])
    row = db.execute("SELECT * FROM relay_receipts WHERE shift=? AND receipt_no=?",
                     (shift["shift"], receipt_no)).fetchone()
    if row is None:
        raise ServiceError(404, "relay_receipt_unknown", "Receipt number is unavailable")
    if row["callee"] != actor:
        raise ServiceError(403, "relay_receipt_denied", "The receipt belongs to another receiver")
    base = {"receipt_no": receipt_no, "shift": shift["shift"], "night": row["night"],
            "signed_at": row["slot"], "profile_epoch": row["profile_epoch"],
            "edition": row["edition"], "generation": row["generation"],
            "call": {"call_id": row["call_id"], "slot": row["slot"], "caller": row["caller"],
                     "callee": row["callee"], "channel": row["channel"], "line": row["line"]}}
    shelf = releases.head(db, shift["shelf"])
    try:
        reader = audiences.require(db, shelf, actor, row["channel"])
        stored = json.loads(row["citations"])
        scopes = []
        for citation in stored:
            scope_row = db.execute(
                "SELECT scope FROM document_revisions WHERE shelf=? AND document=? AND digest=?",
                (shift["shelf"], citation["document"], citation["revision"])).fetchone()
            scopes.append(scope_row["scope"] if scope_row else "unknown")
        if any(not reader.permits(scope) for scope in scopes):
            raise ServiceError(403, "relay_scope_lost", "A cited document is no longer readable")
    except ServiceError as exc:
        return base | {"redacted": True, "reason": exc.code, "citations": []}
    return base | {"redacted": False, "reason": None, "citations": json.loads(row["citations"])}


# ---------------------------------------------------------------------------
# Continuation planning after revocation or line stoppage
# ---------------------------------------------------------------------------

def replan(db, raw):
    releases.fields(raw, ("shift",), ("expected_version", "disabled_lines"))
    shift = _shift(db, raw["shift"])
    shift_id = shift["shift"]
    active = _active_plan(db, shift_id)
    if "expected_version" in raw and releases.integer(raw["expected_version"], 1) != active["version"]:
        raise ServiceError(409, "relay_plan_moved", "Refresh the selected relay plan")
    disabled = frozenset(_line_list(raw.get("disabled_lines", [])))
    boundary = db.execute("SELECT coalesce(max(slot),?) FROM relay_receipts WHERE shift=?",
                          (shift["start_slot"] - 1, shift_id)).fetchone()[0]
    from_slot = max(boundary + 1, shift["start_slot"])
    slots = list(range(from_slot, shift["end_slot"] + 1))
    query = json.loads(shift["query"])
    roster = _load_roster(db, shift_id)
    for call in roster:
        call["eligible"] = False
        call["reason"] = "slot_passed"
    remaining = [call for call in roster if call["slot"] >= from_slot]
    _mark_roster(db, shift, remaining, query)
    historical_nights = _load_nights(db, shift_id)
    runtime_nights = [row["night"] for row in db.execute(
        "SELECT DISTINCT night FROM relay_receipts WHERE shift=? ORDER BY night", (shift_id,))]
    historical_names = {night["night"] for night in historical_nights}
    nights, initial_holders = [], {}
    # Recorded nights remain what-if evaluations of the remaining table: each night
    # restarts from the duty actor and only its remaining slots use its outage set.
    for night in historical_nights:
        nights.append({"night": night["night"],
                       "broken_lines": night["broken_lines"] | disabled})
        initial_holders[night["night"]] = {shift["duty_actor"]}
    # Live nights resume from the duty actor plus everyone who actually signed.
    for night in runtime_nights:
        if night in historical_names:
            continue
        observed = set()
        for row in db.execute("SELECT broken_lines FROM relay_receipts WHERE shift=? AND night=?",
                              (shift_id, night)):
            observed.update(json.loads(row["broken_lines"]))
        nights.append({"night": night, "broken_lines": observed | disabled})
        holders = {shift["duty_actor"]}
        holders.update(row["callee"] for row in db.execute(
            "SELECT callee FROM relay_receipts WHERE shift=? AND night=? AND status='signed'",
            (shift_id, night)))
        initial_holders[night] = holders
    captains = json.loads(shift["captains"])
    all_actors = {shift["duty_actor"], *captains,
                  *(name for call in roster for name in (call["caller"], call["callee"]))}
    bit = _bit_index(all_actors)
    night_lines = [night["broken_lines"] for night in nights]
    initial_masks = []
    for night in nights:
        initial_masks.append(sum(1 << bit[actor] for actor in initial_holders[night["night"]]
                                 if actor in bit))
    states = {tuple(initial_masks): ()}
    by_slot = {}
    for call in remaining:
        if call["eligible"]:
            by_slot.setdefault(call["slot"], []).append(call)
    captain_mask = sum(1 << bit[captain] for captain in captains)
    for slot in slots:
        states = _advance_states(states, by_slot.get(slot, []), night_lines, bit)
    paired = _frontier_from_states(states, captain_mask, len(captains))
    selected = paired[0]
    version = active["version"] + 1
    past_calls = [row["call_id"] for row in db.execute(
        "SELECT DISTINCT call_id FROM relay_receipts WHERE shift=? AND status='signed' ORDER BY call_id",
        (shift_id,))]
    full_plan = past_calls + selected["plan_calls"]
    selected_row = selected | {"plan_calls": full_plan}
    _persist_plan(db, shift, version, "continuation", from_slot, shift["end_slot"],
                  [row | {"plan_calls": past_calls + row["plan_calls"]} for row in paired],
                  selected_row)
    best_worst = max(row["worst_teams"] for row in paired)
    best_full = max(row["full_nights"] for row in paired)
    return {"shift": shift_id, "version": version, "basis": "continuation",
            "from_slot": from_slot, "through_slot": shift["end_slot"],
            "roster": [{"call_id": call["call_id"], "slot": call["slot"], "caller": call["caller"],
                        "callee": call["callee"], "channel": call["channel"], "line": call["line"],
                        "eligible": bool(call["eligible"]), "reason": call["reason"]}
                       for call in roster],
            "frontier": [{"worst_teams": row["worst_teams"], "full_nights": row["full_nights"],
                          "plan_calls": past_calls + row["plan_calls"]} for row in paired],
            "selected": {"version": version, "plan_calls": full_plan,
                         "worst_teams": selected["worst_teams"], "full_nights": selected["full_nights"]},
            "best": {"worst_teams": best_worst, "full_nights": best_full},
            "gaps": {"teams": best_worst - selected["worst_teams"],
                     "nights": best_full - selected["full_nights"]}}
