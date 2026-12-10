"""Compare post-summary models on recent posts without touching operations.

Reads ``output/posts_db.json`` read-only, sends each post through the same
summary prompt and validator the operational pipeline uses, and writes the
results under ``evaluation_runs/``.  It never writes the post cache, the
portfolio state, or Telegram.

Usage (PowerShell):
    $env:PYTHONUTF8='1'; python scripts/evaluate_summary_models.py --provider groq --list-models
    $env:PYTHONUTF8='1'; python scripts/evaluate_summary_models.py --provider groq --model <id> --limit 15
    $env:PYTHONUTF8='1'; python scripts/evaluate_summary_models.py --provider gemini --model gemini-3.8-flash --limit 15

API keys are read from the environment or the gitignored ``.env`` file:
GROQ_API_KEY for Groq, GEMINI_API_KEY for Gemini.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env")
except ImportError:  # pragma: no cover - optional dependency
    pass

import os  # noqa: E402

import fetch_mer  # noqa: E402

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
RUNS_DIR = ROOT_DIR / "evaluation_runs"
# Set by --schema: enforce the operational summary schema like the Gemini path does.
GROQ_USE_SCHEMA = False


def _safe_name(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "-", value).strip("-") or "model"


def select_posts(posts: list[dict[str, Any]], days: int, limit: int) -> list[dict[str, Any]]:
    """Recent posts that have source text and a current Gemini baseline summary."""
    cutoff = date.today() - timedelta(days=days)
    selected = []
    for post in posts:
        try:
            post_date = date.fromisoformat(str(post.get("date")))
        except ValueError:
            continue
        if post_date < cutoff:
            continue
        if not str(post.get("content") or "").strip():
            continue
        if post.get("summary_version") != fetch_mer.SUMMARY_VERSION:
            continue
        if post.get("summary_status") not in (None, "ok"):
            continue
        selected.append(post)
    selected.sort(key=lambda item: item["date"], reverse=True)
    return selected[:limit]


def build_request_text(content: str) -> str:
    """Same text layout the operational summary request uses (without trimming)."""
    return "블로그 글:\n" + content + "\n\n" + fetch_mer.MAP_SUMMARY_PROMPT


def _require_key(name: str) -> str:
    key = os.environ.get(name, "").strip()
    if not key:
        raise SystemExit(f"{name} 미설정: .env 파일 또는 환경변수에 추가하세요.")
    return key


def groq_list_models() -> list[str]:
    response = requests.get(
        f"{GROQ_BASE_URL}/models",
        headers={"Authorization": f"Bearer {_require_key('GROQ_API_KEY')}"},
        timeout=30,
    )
    response.raise_for_status()
    return sorted(item["id"] for item in response.json().get("data", []))


def groq_summarize(model: str, request_text: str) -> tuple[str, dict[str, Any]]:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": request_text}],
        "temperature": 0.2,
        "max_tokens": fetch_mer.SUMMARY_OUTPUT_TOKEN_LIMIT * 2,
        "response_format": (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "post_summary",
                    "schema": fetch_mer.SUMMARY_RESPONSE_SCHEMA,
                },
            }
            if GROQ_USE_SCHEMA
            else {"type": "json_object"}
        ),
    }
    headers = {"Authorization": f"Bearer {_require_key('GROQ_API_KEY')}"}
    for attempt in range(2):
        response = requests.post(
            f"{GROQ_BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
            timeout=180,
        )
        if response.status_code == 429 and attempt == 0:
            wait = float(response.headers.get("retry-after") or 30)
            print(f"    429 rate limit, {wait:.0f}s 대기 후 1회 재시도")
            time.sleep(min(wait, 120))
            continue
        break
    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    body = response.json()
    text = body["choices"][0]["message"].get("content") or ""
    return text, {"usage": body.get("usage", {}), "finish_reason": body["choices"][0].get("finish_reason")}


def gemini_summarize(model: str, request_text: str) -> tuple[str, dict[str, Any]]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=_require_key("GEMINI_API_KEY"))
    response = client.models.generate_content(
        model=model,
        contents=request_text,
        config=types.GenerateContentConfig(
            max_output_tokens=fetch_mer.SUMMARY_OUTPUT_TOKEN_LIMIT,
            response_mime_type="application/json",
            response_schema=fetch_mer.SUMMARY_RESPONSE_SCHEMA,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
        ),
    )
    usage = getattr(response, "usage_metadata", None)
    return response.text or "", {
        "usage": {
            "input_tokens": getattr(usage, "prompt_token_count", None),
            "output_tokens": getattr(usage, "candidates_token_count", None),
        }
    }


def _raw_candidate_count(text: str) -> int | None:
    try:
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        payload = json.loads(stripped)
        candidates = payload.get("signal_candidates")
        return len(candidates) if isinstance(candidates, list) else None
    except (json.JSONDecodeError, AttributeError):
        return None


def evaluate_post(provider: str, model: str, post: dict[str, Any]) -> dict[str, Any]:
    request_text = build_request_text(post["content"])
    started = time.monotonic()
    record: dict[str, Any] = {
        "date": post["date"],
        "title": post.get("title", ""),
        "url": post.get("url", ""),
        "baseline_model": post.get("summary_model_id"),
        "baseline_relevant": post.get("investment_relevant"),
        "baseline_signal_count": len(post.get("signal_candidates") or []),
        "baseline_entities": sorted({c.get("entity_name", "") for c in post.get("signal_candidates") or []}),
    }
    try:
        if provider == "groq":
            text, meta = groq_summarize(model, request_text)
        else:
            text, meta = gemini_summarize(model, request_text)
    except Exception as error:  # report every failure in the result table
        record.update({"ok": False, "error": f"{type(error).__name__}: {error}"[:500]})
        record["latency_s"] = round(time.monotonic() - started, 2)
        return record
    record["latency_s"] = round(time.monotonic() - started, 2)
    record["meta"] = meta
    record["raw_response"] = text
    record["raw_signal_count"] = _raw_candidate_count(text)
    try:
        parsed = fetch_mer._parse_summary_response(
            text,
            source_text=post["content"],
            source_key=post.get("url", ""),
        )
    except fetch_mer.SummaryResponseError as error:
        record.update({"ok": False, "error": str(error)})
        return record
    record.update({
        "ok": True,
        "summary": parsed["summary"],
        "relevant": parsed["investment_relevant"],
        "relevance_reason": parsed["relevance_reason"],
        "signal_count": len(parsed["signal_candidates"]),
        "entities": sorted({c.get("entity_name", "") for c in parsed["signal_candidates"]}),
        "relevance_matches_baseline": parsed["investment_relevant"] == post.get("investment_relevant"),
    })
    return record


def write_report(run_dir: Path, provider: str, model: str, records: list[dict[str, Any]]) -> str:
    ok = [r for r in records if r.get("ok")]
    raw_total = sum(r.get("raw_signal_count") or 0 for r in ok)
    valid_total = sum(r.get("signal_count", 0) for r in ok)
    lines = [
        f"# 요약 모델 평가: {provider} / {model}",
        "",
        f"- 실행: {datetime.now().isoformat(timespec='seconds')}",
        f"- 글 수: {len(records)}, 형식 통과: {len(ok)}, 실패: {len(records) - len(ok)}",
        f"- 투자 관련성 판정 일치(기준: 운영 Gemini 요약): "
        f"{sum(bool(r.get('relevance_matches_baseline')) for r in ok)}/{len(ok)}",
        f"- 신호 후보: 검증 통과 {valid_total} / 모델 출력 {raw_total} "
        f"(운영 기준 {sum(r['baseline_signal_count'] for r in records)})",
        f"- 평균 응답 시간: {sum(r['latency_s'] for r in records) / max(len(records), 1):.1f}s",
        "",
        "| 날짜 | 제목 | 결과 | 관련성(평가/기준) | 신호(통과/출력/기준) | 시간 |",
        "|---|---|---|---|---|---|",
    ]
    for r in records:
        title = r["title"][:28].replace("|", "/")
        if r.get("ok"):
            result = "통과"
            relevance = f"{r['relevant']}/{r['baseline_relevant']}"
            signals = f"{r['signal_count']}/{r.get('raw_signal_count')}/{r['baseline_signal_count']}"
        else:
            result = "실패: " + r["error"][:60].replace("|", "/")
            relevance = f"-/{r['baseline_relevant']}"
            signals = f"-/{r.get('raw_signal_count')}/{r['baseline_signal_count']}"
        lines.append(f"| {r['date']} | {title} | {result} | {relevance} | {signals} | {r['latency_s']}s |")
    report = "\n".join(lines) + "\n"
    (run_dir / "report.md").write_text(report, encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["groq", "gemini"], required=True)
    parser.add_argument("--model")
    parser.add_argument("--list-models", action="store_true")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--days", type=int, default=120)
    parser.add_argument("--sleep", type=float, default=5.0, help="seconds between calls")
    parser.add_argument("--posts", default=str(ROOT_DIR / "output" / "posts_db.json"))
    parser.add_argument("--schema", action="store_true", help="groq: enforce the summary JSON schema")
    args = parser.parse_args()
    global GROQ_USE_SCHEMA
    GROQ_USE_SCHEMA = args.schema

    if args.list_models:
        if args.provider != "groq":
            raise SystemExit("--list-models는 groq만 지원합니다.")
        print("\n".join(groq_list_models()))
        return
    if not args.model:
        raise SystemExit("--model이 필요합니다.")

    posts = json.loads(Path(args.posts).read_text(encoding="utf-8"))
    selected = select_posts(posts, args.days, args.limit)
    if not selected:
        raise SystemExit("평가할 최근 글이 없습니다.")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = RUNS_DIR / f"summary-{args.provider}-{_safe_name(args.model)}-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=False)
    print(f"{len(selected)}편 평가 → {run_dir}")

    records = []
    for index, post in enumerate(selected, start=1):
        print(f"  [{index}/{len(selected)}] {post['date']} {post.get('title', '')[:40]}")
        record = evaluate_post(args.provider, args.model, post)
        print(f"    {'통과' if record.get('ok') else '실패: ' + record.get('error', '')[:120]} ({record['latency_s']}s)")
        records.append(record)
        (run_dir / "results.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        if index < len(selected):
            time.sleep(args.sleep)

    (run_dir / "metadata.json").write_text(json.dumps({
        "provider": args.provider,
        "model": args.model,
        "post_count": len(selected),
        "days": args.days,
        "summary_version": fetch_mer.SUMMARY_VERSION,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print()
    print(write_report(run_dir, args.provider, args.model, records))


if __name__ == "__main__":
    main()
