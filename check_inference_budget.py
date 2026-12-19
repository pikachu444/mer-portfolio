"""Read-only diagnostic for the scheduled rebalance input. No client or network."""
import argparse
import hashlib
import json
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import analyze
from fetch_mer import select_rebalance_posts
from portfolio_provenance import prepare_post_signal_events
from portfolio_schema import load_or_migrate_portfolio_state, signal_event_id


def legacy(state):
    """Recreate the state sent by 79793cc for a side-by-side comparison."""
    refs = {
        sid for row in state["portfolio"] + state["watchlist"]
        for key in ("origin_signal_ids", "linked_signal_ids") for sid in row[key]
    }
    return {
        "schema_version": state["schema_version"],
        "portfolio": state["portfolio"],
        "watchlist": state["watchlist"],
        "closed_positions": state["closed_positions"][-10:],
        "decision_history": state["decision_history"][-20:],
        "signal_events": [e for e in state["signal_events"] if e["signal_id"] in refs],
        "insights": state["insights"],
        "last_watchlist_changes": state["last_watchlist_changes"],
        "last_rebalanced_date": state["last_rebalanced_date"],
    }


def legacy_message(state_text, ideas, date, context):
    return (
        f"분석일: {date}\n실행 유형: rebalance\n\n"
        f"현재 모델 포트폴리오와 관심종목:\n{state_text}\n\n"
        + (f"새 아이디어 후보(포트폴리오·관심종목에 없는 이번 글의 방향성 대상):\n{ideas}\n\n" if ideas else "")
        + f"분석할 메르 블로그 글:\n{context}\n\n위 근거만 사용해 지정한 JSON 객체 하나를 출력하십시오."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("output/portfolio_state.json"))
    parser.add_argument("--posts", type=Path, default=Path("output/posts_db.json"))
    parser.add_argument("--artifact", type=Path, help="read state and articles directly from a failure ZIP")
    parser.add_argument("--date", default=datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat())
    parser.add_argument("--sp-model", type=Path, help="optional local SentencePiece model")
    args = parser.parse_args()
    if args.sp_model:
        import sentencepiece
        sp = sentencepiece.SentencePieceProcessor(model_file=str(args.sp_model))
        def count(text):
            return len(sp.encode(text))
        print("Local proxy only, tokenizer SHA256", hashlib.sha256(args.sp_model.read_bytes()).hexdigest())
    else:
        def count(text):
            return len(text.encode("utf-8"))
        print("UTF-8 bytes as a conservative offline test metric. Not Gemini tokens.")

    if args.artifact:
        with zipfile.ZipFile(args.artifact) as archive:
            raw = archive.read("portfolio_state.json")
            cached = json.loads(archive.read("posts_db.json"))
    else:
        raw = args.state.read_bytes()
        cached = json.loads(args.posts.read_bytes())
    print("State SHA256", hashlib.sha256(raw).hexdigest())
    state = load_or_migrate_portfolio_state(json.loads(raw)).to_dict()
    rows = select_rebalance_posts(cached, state["last_rebalanced_date"], datetime.fromisoformat(args.date))
    if not rows:
        raise SystemExit("No eligible cached articles for this rebalance.")
    posts, _ = prepare_post_signal_events(rows, created_at=args.date, model_id="offline")
    before = legacy(state)
    def pretty(obj):
        return json.dumps(obj, ensure_ascii=False, indent=2)
    base = pretty(before)
    for key, value in before.items():
        without = pretty({k: v for k, v in before.items() if k != key})
        print(key, "rows", len(value) if isinstance(value, list) else "-", "chars", len(base) - len(without),
              "delta", count(base) - count(without))
    context = analyze._structured_context(posts)
    ideas = analyze._idea_candidates(posts, state)
    print("cached eligible", len(posts), "ideas", len(ideas.splitlines()), "legacy_state", count(base))
    # At low=0 the old binary search still sent the suffix and all ideas.
    suffix = "\n...(전송용 분석 문맥 끝부분 생략)"
    print("legacy_no_ideas_or_context", count(legacy_message(base, "", args.date, "")),
          "legacy_ideas_only", count(ideas),
          "legacy_empty", count(legacy_message(base, ideas, args.date, "")),
          "legacy_floor", count(legacy_message(base, ideas, args.date, suffix)),
          "legacy_full", count(legacy_message(base, ideas, args.date, context)))

    def count_tokens(*, model, contents):
        return SimpleNamespace(total_tokens=count(contents))
    client = SimpleNamespace(models=SimpleNamespace(count_tokens=count_tokens))
    message = analyze._fit_context_to_budget(client, posts, args.date, "rebalance", state)
    sent, _ = json.JSONDecoder().raw_decode(message[message.index("{"):])
    size = analyze._input_size(client, message)
    if context not in message or size > analyze._input_limit():
        raise SystemExit("Missing context or over budget")
    def positions(obj):
        return [(r["market"], r["code"], r["name"], r["proposed_weight"]) for r in obj["portfolio"]]
    if positions(state) != positions(sent):
        raise SystemExit("Position identity or weight changed")
    ids = {event["signal_id"] for event in sent["signal_events"]}
    for event in sent["signal_events"]:
        if signal_event_id(event) != event["signal_id"] or not set(event["parent_signal_ids"]) <= ids:
            raise SystemExit("Signal integrity failure")
    for item in sent["portfolio"] + sent["watchlist"]:
        if not set(item["origin_signal_ids"] + item["linked_signal_ids"]) <= ids:
            raise SystemExit("Missing referenced signal")
    print("projected_state", count(json.dumps(sent, ensure_ascii=False, separators=(",", ":"))),
          "user_message", count(message), "with_reserve", size, "PASS")


if __name__ == "__main__":
    main()
