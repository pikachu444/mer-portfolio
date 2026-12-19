"""Read-only projections for decision prompts. Never use these as ledger state."""

from dataclasses import dataclass
from heapq import nlargest


@dataclass(frozen=True)
class View:
    watch: int
    insights: int
    history: int
    links: int
    minimal: bool = False


# Transmission limits only. The final serialized request still needs a token count.
VIEWS = (
    View(watch=32, insights=8, history=20, links=4),
    View(watch=12, insights=3, history=0, links=2),
    View(watch=4, insights=0, history=0, links=1),
    View(watch=0, insights=0, history=0, links=1, minimal=True),
)

_IDENTITY = "name code market asset_type decision_actor decision_date"
_SOURCE = "basis source_scope source_mentioned provenance_status origin_signal_type thesis_id"
_WEIGHTS = "action previous_weight proposed_weight"


def _fields(row, names):
    return {key: row[key] for key in names.split() if key in row}


def _recent(rows, count):
    # Avoid [-0:], which would put the entire archive back into the request.
    return rows[-count:] if count else []


def compact_state(current_state, view=VIEWS[0], relevant=frozenset()):
    """Preserve all positions and the evidence chain of every displayed signal."""
    if not current_state:
        return {}
    events = {event["signal_id"]: event for event in current_state.get("signal_events") or []}
    included = {}

    def include(signal_id):
        pending = [signal_id]
        while pending:
            key = pending.pop()
            if key in included:
                continue
            if key not in events:
                raise ValueError("판단 입력에서 참조 신호의 원본을 찾을 수 없습니다.")
            event = events[key]
            # signal_event_id hashes even the horizon and invalidation fields.
            # Reduce the set of events, never rewrite a retained event.
            included[key] = event
            pending.extend(event.get("parent_signal_ids") or [])

    def select_ids(row, field):
        def priority(key):
            event = events.get(key, {})
            matching_origin = (
                field == "origin_signal_ids"
                and event.get("signal_type") == row.get("origin_signal_type")
            )
            return matching_origin, event.get("published_date", "")

        return nlargest(view.links, dict.fromkeys(row.get(field) or []), key=priority)

    def active(row, extra):
        result = _fields(row, f"{_IDENTITY} {_SOURCE} {extra}")
        result["evidence_posts"] = nlargest(
            view.links, row.get("evidence_posts") or [], key=lambda p: p.get("published_date", "")
        )
        for field in ("origin_signal_ids", "linked_signal_ids"):
            selected = select_ids(row, field)
            for key in selected:
                include(key)
            result[field] = selected
        return result

    holdings = current_state.get("portfolio") or []
    watch = current_state.get("watchlist") or []
    insights = current_state.get("insights") or []
    history = current_state.get("decision_history") or []
    closed = current_state.get("closed_positions") or []

    def watch_priority(row):
        return (
            any(str(row.get(k) or "").strip().casefold() in relevant for k in ("name", "code")),
            row.get("latest_material_signal_date") or row.get("latest_evidence_date") or row.get("decision_date") or "",
        )

    details = "weight_source allocation_role investment_rationale current_entry_reason change_reason"
    portfolio = []
    for row in holdings:
        item = active(row, _WEIGHTS + ("" if view.minimal else " " + details))
        if not view.minimal:
            item["key_risks"] = (row.get("key_risks") or [])[:4]
        portfolio.append(item)
    watchlist = [
        active(row, "status observation_reason watchlist_entry_date latest_evidence_date")
        for row in nlargest(view.watch, watch, key=watch_priority)
    ]
    # History shows transitions only. Do not repeat the full current decisions.
    return {
        **_fields(current_state, "schema_version last_rebalanced_date"),
        "portfolio": portfolio,
        "watchlist": watchlist,
        "signal_events": list(included.values()),
        "insights": [
            {**_fields(row, "id title summary investment_implication"),
             "evidence_posts": _recent(row.get("evidence_posts") or [], view.links)}
            for row in _recent(insights, view.insights)
        ],
        "decision_history": [
            _fields(row, f"{_IDENTITY} {_WEIGHTS}")
            for row in _recent(history, view.history)
        ],
        "closed_positions": [
            _fields(row, f"{_IDENTITY} closed_date action")
            for row in _recent(closed, view.history // 2)
        ],
        "source_counts": {
            "watchlist": len(watch), "insights": len(insights),
            "decision_history": len(history), "closed_positions": len(closed),
        },
    }
