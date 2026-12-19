"""
analyze.py
Google AI Studio (Gemini) 무료 API를 이용한 메르AI 분석 모듈.

투자 판단은 무료 티어의 안정 모델인 gemini-3.5-flash를 사용한다.
글별 요약 모델은 fetch_mer.py에서 별도로 설정한다.

API 키 발급: https://aistudio.google.com/app/apikey
환경변수: GEMINI_API_KEY
"""

import json
import os
import re
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, List, Dict, Tuple

from google import genai
from google.genai import types

from inference_state import VIEWS, compact_state as _compact_state_for_inference
from portfolio_schema import (
    AnalysisDecisionV2,
    apply_analysis_decision,
    parse_analysis_decision,
    parse_portfolio_state,
)
from system_prompt import (
    DECISION_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_decision_user_message,
    build_user_message,
)
from gemini_utils import (
    DEFAULT_HTTP_TIMEOUT_MS,
    RETRY_BUDGET_SECONDS,
    generate_content_with_retry,
    is_daily_quota_error,
)


# ─── 모델 설정 ────────────────────────────────────────────────────────────────
#
# 역할별 모델을 명시해 모델 이름에 따른 암묵적 라우팅을 금지한다.
DECISION_MODEL = os.environ.get(
    "GEMINI_DECISION_MODEL",
    "gemini-3.5-flash",
).strip()
DECISION_MAX_ATTEMPTS = int(os.environ.get("GEMINI_DECISION_MAX_ATTEMPTS", "3"))
# Prefer compact prompts even when the configured ceiling permits a larger one.
MODEL_INPUT_TARGET = 65_536
MODEL_INPUT_TOKEN_LIMIT = 131_072
MODEL_INPUT_SAFE_RATIO = 1.0
DECISION_OUTPUT_TOKEN_LIMIT = 24_576

_EVIDENCE_POST_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "title": {"type": "string"},
        "url": {"type": "string"},
        "published_date": {"type": "string", "format": "date"},
    },
    "required": ["title", "url", "published_date"],
}

_INSIGHT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "investment_implication": {"type": "string"},
        "evidence_posts": {"type": "array", "items": _EVIDENCE_POST_SCHEMA},
        "related_decision_codes": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "id",
        "title",
        "summary",
        "investment_implication",
        "evidence_posts",
        "related_decision_codes",
    ],
}

_PORTFOLIO_DECISION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string"},
        "code": {"type": "string"},
        "market": {"type": "string"},
        "asset_type": {"type": "string", "enum": ["stock", "etf"]},
        "decision_actor": {"type": "string", "enum": ["메르", "AI"]},
        "action": {
            "type": "string",
            "enum": ["매수", "보유", "비중확대", "비중축소", "매도"],
        },
        "basis": {
            "type": "string",
            "enum": ["직접 발언", "종목 분석", "섹터 분석", "이전 판단 유지"],
        },
        "decision_date": {"type": "string", "format": "date"},
        "evidence_posts": {"type": "array", "items": _EVIDENCE_POST_SCHEMA},
        "source_mentioned": {"type": "boolean"},
        "previous_weight": {
            "anyOf": [{"type": "number"}, {"type": "null"}],
        },
        "proposed_weight": {"type": "number", "minimum": 0, "maximum": 100},
        "weight_source": {
            "type": "string",
            "enum": ["메르 직접 발언 기반", "AI 제안"],
        },
        "change_reason": {"type": "string"},
        "allocation_role": {
            "type": "string",
            "enum": ["core", "satellite", "risk", "defensive", "watch"],
        },
        "source_scope": {
            "type": "string",
            "enum": [
                "blogger_trade_disclosure",
                "source_named_security",
                "sector_only",
                "previous_decision",
            ],
        },
        "investment_rationale": {"type": "string"},
        "current_entry_reason": {"type": "string"},
        "key_risks": {"type": "array", "items": {"type": "string"}},
        "linked_insight_ids": {"type": "array", "items": {"type": "string"}},
        "linked_signal_ids": {"type": "array", "items": {"type": "string"}},
        "thesis_id": {"type": "string"},
        "issuer_id": {"type": "string"},
        "theme_ids": {"type": "array", "items": {"type": "string"}},
        "country_code": {"type": "string"},
        "quality_components": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "explicitness": {"type": "number", "minimum": 0, "maximum": 1},
                "causality": {"type": "number", "minimum": 0, "maximum": 1},
                "catalyst": {"type": "number", "minimum": 0, "maximum": 1},
                "confirmation": {"type": "number", "minimum": 0, "maximum": 1},
                "invalidation": {"type": "number", "minimum": 0, "maximum": 1},
                "recency": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": [
                "explicitness", "causality", "catalyst", "confirmation",
                "invalidation", "recency",
            ],
        },
    },
    "required": [
        "name",
        "code",
        "market",
        "asset_type",
        "decision_actor",
        "action",
        "basis",
        "decision_date",
        "evidence_posts",
        "source_mentioned",
        "previous_weight",
        "proposed_weight",
        "weight_source",
        "change_reason",
        "allocation_role",
        "source_scope",
        "investment_rationale",
        "current_entry_reason",
        "key_risks",
        "linked_insight_ids",
        "linked_signal_ids",
        "thesis_id",
        "issuer_id",
        "theme_ids",
        "country_code",
        "quality_components",
    ],
}

_WATCHLIST_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string"},
        "code": {"type": "string"},
        "market": {"type": "string"},
        "asset_type": {"type": "string", "enum": ["stock", "etf", "sector"]},
        "decision_actor": {"type": "string", "enum": ["메르", "AI"]},
        "basis": {
            "type": "string",
            "enum": ["직접 발언", "종목 분석", "섹터 분석", "이전 판단 유지"],
        },
        "decision_date": {"type": "string", "format": "date"},
        "evidence_posts": {"type": "array", "items": _EVIDENCE_POST_SCHEMA},
        "source_mentioned": {"type": "boolean"},
        "watchlist_entry_date": {"type": "string", "format": "date"},
        "latest_evidence_date": {"type": "string", "format": "date"},
        "watchlist_duration_days": {"type": "integer", "minimum": 0},
        "portfolio_entry_date": {
            "anyOf": [{"type": "string", "format": "date"}, {"type": "null"}],
        },
        "watchlist_closed_date": {
            "anyOf": [{"type": "string", "format": "date"}, {"type": "null"}],
        },
        "status": {
            "type": "string",
            "enum": ["관심", "재검토 필요", "포트폴리오 편입", "종료"],
        },
        "source_scope": {
            "type": "string",
            "enum": [
                "blogger_trade_disclosure",
                "source_named_security",
                "sector_only",
                "previous_decision",
            ],
        },
        "observation_reason": {"type": "string"},
        "linked_signal_ids": {"type": "array", "items": {"type": "string"}},
        "thesis_id": {"type": "string"},
        "watchlist_kind": {
            "type": "string",
            "enum": ["mention", "event", "cyclical", "structural"],
        },
    },
    "required": [
        "name",
        "code",
        "market",
        "asset_type",
        "decision_actor",
        "basis",
        "decision_date",
        "evidence_posts",
        "source_mentioned",
        "watchlist_entry_date",
        "latest_evidence_date",
        "watchlist_duration_days",
        "portfolio_entry_date",
        "watchlist_closed_date",
        "status",
        "source_scope",
        "observation_reason",
        "linked_signal_ids",
        "thesis_id",
        "watchlist_kind",
    ],
}

DECISION_RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "analysis_date": {"type": "string", "format": "date"},
        "run_type": {"type": "string", "enum": ["regular", "rebalance"]},
        "insights": {"type": "array", "items": _INSIGHT_SCHEMA},
        "portfolio_decisions": {
            "type": "array",
            "items": _PORTFOLIO_DECISION_SCHEMA,
        },
        "watchlist": {"type": "array", "items": _WATCHLIST_SCHEMA},
    },
    "required": [
        "analysis_date",
        "run_type",
        "insights",
        "portfolio_decisions",
        "watchlist",
    ],
}

# 투자 분석 특성상 안전 필터 완화 (주식 분석 용어 오탐 방지)
SAFETY_SETTINGS = [
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
]


@dataclass(frozen=True)
class StructuredAnalysisResult:
    decision: AnalysisDecisionV2
    report: str
    decision_model_version: str


_MODEL_VERSION_BY_ID: dict[str, str] = {}


# ─── API 클라이언트 초기화 ────────────────────────────────────────────────────

def _get_client() -> genai.Client:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY 환경변수가 설정되지 않았습니다.\n"
            "발급 방법: https://aistudio.google.com/app/apikey\n"
            "설정 방법: export GEMINI_API_KEY='your-key-here'"
        )
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=DEFAULT_HTTP_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


# ─── API 호출 재시도 헬퍼 ────────────────────────────────────────────────────

def call_gemini_with_retry(
    client: genai.Client,
    model: str,
    contents,
    config,
    max_retries: int = 3,
    *,
    retry_budget_seconds: float | None = None,
):
    """
    Gemini API 호출 시 rate limit 계열 오류가 발생하면 대기 후 재시도한다.
    """
    return generate_content_with_retry(
        client=client,
        model=model,
        contents=contents,
        config=config,
        max_retries=max_retries,
        http_timeout_ms=DEFAULT_HTTP_TIMEOUT_MS,
        retry_budget_seconds=retry_budget_seconds,
    )


# ─── 모델별 분석 시도 ─────────────────────────────────────────────────────────

def _model_sequence() -> list[str]:
    """Legacy Markdown analysis also uses the explicit decision model only."""
    return [DECISION_MODEL]


def _retry_count_for_model(model_name: str) -> int:
    return DECISION_MAX_ATTEMPTS


def _decision_model() -> str:
    return DECISION_MODEL


def _try_model(
    client: genai.Client,
    model_name: str,
    user_message: str,
    max_retries: int | None = None,
) -> Tuple[bool, str]:
    """
    특정 모델로 분석 시도.
    Returns: (성공 여부, 결과 텍스트 or 오류 메시지)
    """
    try:
        print(f"  모델 시도: {model_name}")

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            max_output_tokens=DECISION_OUTPUT_TOKEN_LIMIT,
            safety_settings=SAFETY_SETTINGS,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MEDIUM,
            ),
        )

        # Rate limit 재시도 헬퍼를 경유하여 API 호출
        response = call_gemini_with_retry(
            client=client,
            model=model_name,
            contents=user_message,
            config=config,
            max_retries=max_retries if max_retries is not None else _retry_count_for_model(model_name),
        )

        text = response.text
        
        # [강화된 응답 검증]
        if not text:
            return False, "응답이 완전히 비어 있음"
            
        # 1. 최소 길이 검증
        if len(text) < 1500:
            return False, f"응답 길이가 너무 짧아 분석 중단으로 의심됨 ({len(text)}자)"
            
        # 2. 필수 마크다운 세션 검증 (정규식 파싱 안전성 보증)
        required_headers = ["포트폴리오 추천"]
        missing_headers = [h for h in required_headers if h not in text]
        if missing_headers:
            return False, f"필수 세션 누락: {', '.join(missing_headers)} (Gemini 답변 중간 끊김 발생)"

        return True, text

    except Exception as e:
        err = str(e)

        # 재시도 후에도 남은 일시 오류 또는 할당량 초과
        if any(x in err.lower() for x in ("429", "quota", "rate", "resource", "503", "unavailable", "high demand")):
            print(f"    Gemini API 일시 오류 또는 quota 초과: {model_name} — {err[:180]}")
            return False, f"Gemini API 오류: {err}"
        # 모델 없음
        if "404" in err or "not found" in err.lower() or "invalid" in err.lower():
            print(f"    모델 없음/유효하지 않음: {model_name}")
            return False, f"모델 없음: {err}"
        # 기타 오류
        import traceback
        print(f"    ❌ API 예외 발생: {type(e).__name__} — {err[:120]}")
        print("    [상세 에러 트레이스백]")
        traceback.print_exc()
        return False, err


def _call_model_text(
    client: genai.Client,
    model_name: str,
    user_message: str,
    system_instruction: str,
    response_mime_type: str | None = None,
    max_retries: int | None = None,
    response_json_schema: dict | None = None,
    retry_budget_seconds: float | None = None,
) -> str:
    """Call one Gemini model and require a non-empty text response."""
    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        max_output_tokens=DECISION_OUTPUT_TOKEN_LIMIT,
        safety_settings=SAFETY_SETTINGS,
        response_mime_type=response_mime_type,
        response_json_schema=response_json_schema,
        thinking_config=types.ThinkingConfig(
            thinking_level=types.ThinkingLevel.MEDIUM,
        ),
    )
    response = call_gemini_with_retry(
        client=client,
        model=model_name,
        contents=user_message,
        config=config,
        max_retries=max_retries if max_retries is not None else _retry_count_for_model(model_name),
        retry_budget_seconds=retry_budget_seconds,
    )
    response_model_version = getattr(response, "model_version", None)
    if isinstance(response_model_version, str) and response_model_version.strip():
        _MODEL_VERSION_BY_ID[model_name] = response_model_version.strip()
    text = response.text
    if not text or not text.strip():
        raise RuntimeError("응답이 완전히 비어 있음")
    return text


# Raw decision-model responses of the most recent decision call, kept so a
# rejected decision can be diagnosed.  Diagnostics only: never an input.
_LAST_DECISION_ATTEMPTS: list[dict] = []


def clear_decision_attempts() -> None:
    _LAST_DECISION_ATTEMPTS.clear()


def get_last_decision_attempts() -> list[dict]:
    """Return the raw responses and validation errors of the last decision call."""
    return [dict(item) for item in _LAST_DECISION_ATTEMPTS]


def _call_investment_decision(
    client: genai.Client,
    user_message: str,
    validator: Callable[[str], object],
) -> object:
    """Run a fail-closed investment decision with one explicit model."""
    stage_name = "1차 포트폴리오 판단"
    model_name = _decision_model()
    started_at = time.monotonic()
    _LAST_DECISION_ATTEMPTS.clear()

    def remaining_budget() -> float:
        return max(0.0, RETRY_BUDGET_SECONDS - (time.monotonic() - started_at))

    try:
        print(f"  {stage_name} 모델 시도: {model_name}")
        text = _call_model_text(
            client,
            model_name,
            user_message,
            DECISION_SYSTEM_PROMPT,
            response_mime_type="application/json",
            max_retries=DECISION_MAX_ATTEMPTS,
            response_json_schema=DECISION_RESPONSE_SCHEMA,
            retry_budget_seconds=remaining_budget(),
        )
        _LAST_DECISION_ATTEMPTS.append({"model": model_name, "response_text": text})
        try:
            return validator(text)
        except Exception as validation_error:
            _LAST_DECISION_ATTEMPTS[-1]["validation_error"] = str(validation_error)
            print(
                f"    {stage_name} 형식 교정 재시도 1/1: {model_name} - "
                f"{str(validation_error)[:180]}"
            )
            repair_message = (
                user_message
                + "\n\n직전 응답은 다음 검증 오류가 있었습니다:\n"
                + str(validation_error)[:512]
                + "\n누락된 근거와 필수 필드를 보완하여 요구 형식의 전체 응답을 다시 출력하십시오."
            )
            if _input_size(client, repair_message) > _input_limit():
                raise InputBudgetError("교정 요청이 모델 입력 예산을 초과합니다.") from validation_error
            repaired_text = _call_model_text(
                client,
                model_name,
                repair_message,
                DECISION_SYSTEM_PROMPT,
                response_mime_type="application/json",
                max_retries=DECISION_MAX_ATTEMPTS,
                response_json_schema=DECISION_RESPONSE_SCHEMA,
                retry_budget_seconds=remaining_budget(),
            )
            _LAST_DECISION_ATTEMPTS.append(
                {"model": model_name, "response_text": repaired_text, "repair": True}
            )
            try:
                return validator(repaired_text)
            except Exception as repair_error:
                _LAST_DECISION_ATTEMPTS[-1]["validation_error"] = str(repair_error)
                raise
    except InputBudgetError:
        raise
    except Exception as exc:
        message = str(exc)
        print(f"    {stage_name} 보류: {model_name} - {message[:180]}")
        raise RuntimeError(
            f"Gemini 투자 판단 보류. model={model_name}. {message}"
        ) from exc


# ─── 입력 구성 헬퍼 ──────────────────────────────────────────────────────────

def _analysis_text_for_post(post: Dict) -> tuple[str, str]:
    """Use only the per-post summary as the final decision-model input."""
    summary = post.get("summary", "").strip()
    if summary:
        return "1차 요약", summary

    title = post.get("title", "제목 없음")
    raise ValueError(f"요약 없는 글은 투자 판단 입력으로 사용할 수 없습니다: {title}")


def _format_report_date(today_str: str) -> str:
    """LLM이 날짜를 잘못 쓰지 않도록 보고서 날짜를 코드에서 고정한다."""
    match = re.match(r"^\s*(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일\s*$", today_str)
    if not match:
        return today_str

    year, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _normalize_report_metadata(
    report: str,
    today_str: str,
    post_count: int,
    start_date: str,
    end_date: str,
) -> str:
    """보고서 상단의 결정적 메타데이터는 입력값으로 보정한다."""
    replacements = {
        r"(?m)^\*\*분석 기간:\*\*.*$": f"**분석 기간:** {start_date} ~ {end_date}",
        r"(?m)^\*\*리포트 생성:\*\*.*$": f"**리포트 생성:** {_format_report_date(today_str)}",
        r"(?m)^\*\*학습 글 수:\*\*.*$": f"**학습 글 수:** {post_count}편",
    }

    normalized = report
    for pattern, replacement in replacements.items():
        if re.search(pattern, normalized):
            normalized = re.sub(pattern, replacement, normalized, count=1)

    return normalized


def _structured_context(posts: List[Dict]) -> str:
    """Build the shared blog context for both structured-analysis calls."""
    blocks = []
    for index, post in enumerate(posts, 1):
        label, text = _analysis_text_for_post(post)
        signal_candidates = [
            candidate
            for candidate in post.get("signal_candidates", [])
            if isinstance(candidate, dict)
            and candidate.get("signal_id")
            and candidate.get("evidence_sha256")
        ]
        signal_payload = json.dumps(
            signal_candidates,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        blocks.append(
            f"[{index}/{len(posts)}] 제목: {post['title']}\n"
            f"날짜: {post['date']}\n"
            f"URL: {post.get('url', '')}\n"
            f"{label}:\n{text}\n"
            f"호스트 검증 원문 신호 후보(JSON):\n{signal_payload}\n"
            f"{'─' * 50}"
        )
    return "\n\n".join(blocks)


_IDEA_SIGNAL_TYPES = {"MER_DIRECT", "DIRECTIONAL_THESIS"}


def _identity_text(value: object) -> str:
    return re.sub(r"[\s()·,./&-]", "", str(value or "")).lower()


def _idea_candidates(posts: List[Dict], state: dict | None, *, short=False) -> str:
    """List directional signal targets not yet tracked, so new ideas are not skipped."""
    known = [
        _identity_text(item.get(field))
        for item in (state or {}).get("portfolio", []) + (state or {}).get("watchlist", [])
        for field in ("name", "code")
        if _identity_text(item.get(field))
    ]
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for index, post in enumerate(posts, 1):
        for candidate in post.get("signal_candidates", []) or []:
            if not isinstance(candidate, dict) or not candidate.get("signal_id"):
                continue
            if candidate.get("classification") not in _IDEA_SIGNAL_TYPES:
                continue
            name = str(candidate.get("entity_name") or "").strip()
            identity = _identity_text(name)
            if not identity or any(identity in item or item in identity for item in known):
                continue
            direction = str(candidate.get("direction") or "").strip()
            if (identity, direction) in seen:
                continue
            seen.add((identity, direction))
            if short:
                lines.append(f"- {name} | 글 {index} | signal_id: {candidate['signal_id']}")
                continue
            lines.append(
                f"- {name} | {candidate['classification']} | 방향: {direction or '불명확'} | "
                f"글: {post.get('title', '')} ({post.get('date', '')}) | signal_id: {candidate['signal_id']}"
            )
    return "\n".join(lines)


def _count_tokens(client: genai.Client, model: str, contents: str) -> int | None:
    """Return request tokens when the live client supports token counting."""
    models = getattr(client, "models", None)
    if models is None or not hasattr(models, "count_tokens"):
        return None
    response = models.count_tokens(model=model, contents=contents)
    return int(response.total_tokens)


class InputBudgetError(ValueError):
    """A complete, grounded request did not fit. Do not enter the service fallback."""


def _input_limit() -> int:
    return int(MODEL_INPUT_TOKEN_LIMIT * MODEL_INPUT_SAFE_RATIO)


def _input_size(client, message: str) -> int:
    # Count exactly the contents used by generate_content. Reserve UTF-8 bytes
    # for the separately supplied system instruction and response schema.
    tokens = _count_tokens(client, _decision_model(), message)
    if tokens is None:
        tokens = len(message.encode("utf-8"))
    if tokens <= 0:
        raise InputBudgetError("모델 입력 토큰 수가 유효하지 않습니다.")
    overhead = DECISION_SYSTEM_PROMPT + json.dumps(DECISION_RESPONSE_SCHEMA, ensure_ascii=False)
    return tokens + len(overhead.encode("utf-8"))


def _fit_context_to_budget(client, posts, analysis_date, run_type, current_state) -> str:
    """Fit the entire decision request without cutting an article or a signal."""
    context = _structured_context(posts)
    # Membership must be checked against the full state, including omitted rows.
    ideas = _idea_candidates(posts, current_state)
    relevant = {
        str(candidate[key]).strip().casefold()
        for post in posts
        for candidate in post.get("signal_candidates") or []
        if isinstance(candidate, dict)
        for key in ("entity_name", "code")
        if candidate.get(key)
    }
    limit = _input_limit()
    target = min(MODEL_INPUT_TARGET, limit)
    previous_message = None
    for view in VIEWS:
        if view.minimal:
            # The full article still contains direction, classification, title and date.
            ideas = _idea_candidates(posts, current_state, short=True)
        state = _compact_state_for_inference(current_state, view, relevant)
        message = build_decision_user_message(
            context=context,
            analysis_date=analysis_date,
            run_type=run_type,
            current_state=state,
            idea_candidates=ideas,
        )
        if message == previous_message:
            continue
        previous_message = message
        size = _input_size(client, message)
        print(
            f"  판단 입력(시스템·스키마 여유분 포함)={size}/{limit} 목표={target} "
            f"글={len(posts)} 관심={len(state.get('watchlist', []))} "
            f"신호={len(state.get('signal_events', []))} 이력={len(state.get('decision_history', []))}"
        )
        if size <= target:
            return message
    # Identical views skip recounting. The last measured size still applies.
    if size <= limit:
        print(f"  필수 근거 보존을 위해 최소 구성으로 입력 목표 초과 허용: {size}/{limit}")
        return message
    raise InputBudgetError(
        f"필수 보유 상태와 글·신호를 포함한 모델 입력 예산 초과: {size}/{limit} "
        f"(글 문맥 {len(context)}자, 아이디어 {len(ideas)}자, 전체 {len(message)}자)"
    )


def _decision_for_pre_provenance_projection(
    decision: AnalysisDecisionV2,
) -> AnalysisDecisionV2:
    """Make a state-valid preview before main.py attaches source events.

    The decision model is shown host-created signal IDs, but the corresponding
    events are deliberately appended only later in ``main.py`` after their
    URL, entity, and direction have been validated.  Applying the raw model
    decision here used to reject a perfectly valid candidate because those
    new IDs were not in the persisted ledger *yet*.  This preview is used
    solely for first-call consistency checks and the deterministic draft
    report; it never changes the decision returned to main.py.
    """
    payload = deepcopy(decision.to_dict())
    for item in payload["portfolio_decisions"]:
        item["linked_signal_ids"] = []
        item["origin_signal_ids"] = []
        item["provenance_status"] = "legacy_unvalidated"
        item["origin_signal_type"] = "LEGACY_UNVALIDATED"
        item["rejected_linked_signal_ids"] = []
    for item in payload["watchlist"]:
        item["linked_signal_ids"] = []
        item["origin_signal_ids"] = []
        item["provenance_status"] = "legacy_unvalidated"
        item["origin_signal_type"] = "LEGACY_UNVALIDATED"
    return parse_analysis_decision(payload)


def analyze_posts_structured(
    posts: List[Dict],
    analysis_date: str,
    current_state: dict | None,
    *,
    is_rebalance: bool = False,
    decision_validator: Callable[[AnalysisDecisionV2], object] | None = None,
) -> StructuredAnalysisResult:
    """Generate validated decision JSON first, then a Markdown report."""
    if not posts:
        raise ValueError("분석할 포스트가 없습니다.")

    run_type = "rebalance" if is_rebalance else "regular"
    client = _get_client()
    decision_message = _fit_context_to_budget(
        client, posts, analysis_date, run_type, current_state
    )
    decision = _call_investment_decision(
        client,
        decision_message,
        lambda text: _parse_and_validate_model_decision_json(
            text,
            current_state,
            decision_validator,
            expected_analysis_date=analysis_date,
            expected_run_type=run_type,
        ),
    )
    assert isinstance(decision, AnalysisDecisionV2)
    decision_model_version = _MODEL_VERSION_BY_ID.get(
        _decision_model(),
        _decision_model(),
    )
    decision_payload = decision.to_dict()
    for item in decision_payload["portfolio_decisions"]:
        item["decision_model_id"] = decision_model_version
    decision = parse_analysis_decision(decision_payload)

    projected_state = current_state or {}
    if current_state and current_state.get("schema_version") in {"2.0", "2.1"}:
        projected_state = apply_analysis_decision(
            parse_portfolio_state(current_state),
            _decision_for_pre_provenance_projection(decision),
        ).to_dict()

    # main.py는 구조화 결과로 최종 사용자 보고서를 다시 생성한다. 여기서는
    # 검증된 판단으로 결정론적 보고서만 만들어 불필요한 두 번째 LLM 호출을 막는다.
    report = _build_deterministic_report(
        decision,
        projected_state,
        analysis_date,
    )
    return StructuredAnalysisResult(
        decision=decision,
        report=report,
        decision_model_version=decision_model_version,
    )


def _build_deterministic_report(
    decision: AnalysisDecisionV2,
    projected_state: dict,
    analysis_date: str,
) -> str:
    """Build a Markdown report from validated state when the second LLM call fails."""
    insights = projected_state.get("insights", decision.insights)
    portfolio = projected_state.get("portfolio", [])
    watchlist = projected_state.get("watchlist", [])
    closed = projected_state.get("closed_positions", [])
    changes = decision.portfolio_decisions

    lines = [
        f"# 메르AI 포트폴리오 보고서 ({analysis_date})",
        "",
        "## 핵심 인사이트",
        "",
    ]
    if insights:
        for item in insights:
            lines.append(f"### {item.get('title', '제목 없음')}")
            lines.append("")
            lines.append(str(item.get("summary", "")).strip() or "요약 없음")
            implication = str(item.get("investment_implication", "")).strip()
            if implication:
                lines.append("")
                lines.append(f"**투자 시사점:** {implication}")
            evidence = item.get("evidence_posts", [])
            if evidence:
                lines.append("")
                lines.append("**근거 글:**")
                for post in evidence:
                    lines.append(
                        f"- [{post.get('title', '제목 없음')}]({post.get('url', '')})"
                        f" · {post.get('published_date', '')}"
                    )
            lines.append("")
    else:
        lines.extend(["표시할 핵심 인사이트가 없습니다.", ""])

    lines.extend([
        "## 현재 모델 포트폴리오",
        "",
        "메르 블로거의 실제 보유 내역이 아니라, 블로그 근거와 AI 해석을 구분해 만든 모델 포트폴리오입니다.",
        "",
        "| 종목 | 코드 | 판단 주체 | 행동 | 비중 | 근거 |",
        "|---|---:|---|---|---:|---|",
    ])
    if portfolio:
        for item in portfolio:
            lines.append(
                f"| {item.get('name', '')} | {item.get('code', '')} | "
                f"{item.get('decision_actor', '')} | {item.get('action', '')} | "
                f"{item.get('proposed_weight', 0):g}% | {item.get('change_reason', '')} |"
            )
    else:
        lines.append("| 편입 종목 없음 |  |  |  |  |  |")

    lines.extend([
        "",
        "## Watchlist",
        "",
        "| 항목 | 코드 | 상태 | 관찰 이유 |",
        "|---|---:|---|---|",
    ])
    if watchlist:
        for item in watchlist:
            lines.append(
                f"| {item.get('name', '')} | {item.get('code', '')} | "
                f"{item.get('status', '')} | {item.get('observation_reason', '')} |"
            )
    else:
        lines.append("| 표시할 항목 없음 |  |  |  |")

    lines.extend([
        "",
        "## 변경 및 종료 포지션",
        "",
        "### 이번 분석 변경",
        "",
        "| 종목 | 코드 | 행동 | 이전 비중 | 제안 비중 | 변경 이유 |",
        "|---|---:|---|---:|---:|---|",
    ])
    if changes:
        for item in changes:
            previous = item.get("previous_weight")
            previous_text = "-" if previous is None else f"{previous:g}%"
            lines.append(
                f"| {item.get('name', '')} | {item.get('code', '')} | "
                f"{item.get('action', '')} | {previous_text} | "
                f"{item.get('proposed_weight', 0):g}% | {item.get('change_reason', '')} |"
            )
    else:
        lines.append("| 변경 없음 |  |  |  |  |  |")

    lines.extend([
        "",
        "### 종료 포지션",
        "",
        "| 종목 | 코드 | 종료일 | 종료 이유 |",
        "|---|---:|---|---|",
    ])
    if closed:
        for item in closed:
            lines.append(
                f"| {item.get('name', '')} | {item.get('code', '')} | "
                f"{item.get('closed_date', '')} | {item.get('close_reason', '')} |"
            )
    else:
        lines.append("| 종료 포지션 없음 |  |  |  |")

    report = "\n".join(lines)
    return _validate_markdown_report(report)


def _validate_markdown_report(report: str) -> str:
    required_headers = [
        "핵심 인사이트",
        "현재 모델 포트폴리오",
        "Watchlist",
        "변경 및 종료 포지션",
    ]
    missing_headers = [header for header in required_headers if header not in report]
    if missing_headers:
        raise ValueError("필수 보고서 섹션 누락: " + ", ".join(missing_headers))
    if len(report) > 20_000:
        raise ValueError(f"보고서가 비정상적으로 깁니다: {len(report)}자")
    longest_line = max((len(line) for line in report.splitlines()), default=0)
    if longest_line > 3_000:
        raise ValueError(f"보고서 한 줄이 비정상적으로 깁니다: {longest_line}자")
    return report


def _parse_model_decision_json(text: str) -> AnalysisDecisionV2:
    """Exclude untradeable portfolio suggestions before strict schema validation."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    payload = json.loads(stripped)
    decisions = payload.get("portfolio_decisions", [])
    if not isinstance(decisions, list):
        return parse_analysis_decision(payload)
    tradeable = []
    for item in decisions:
        if (
            isinstance(item, dict)
            and item.get("asset_type") in {"stock", "etf"}
            and (not isinstance(item.get("code"), str) or not item["code"].strip())
        ):
            print(
                "    거래 불가능 포트폴리오 제안 제외: "
                + str(item.get("name") or "이름 없음")
            )
            continue
        tradeable.append(item)
    payload["portfolio_decisions"] = tradeable
    return parse_analysis_decision(payload)


def _parse_and_validate_model_decision_json(
    text: str,
    current_state: dict | None,
    decision_validator: Callable[[AnalysisDecisionV2], object] | None = None,
    *,
    expected_analysis_date: str | None = None,
    expected_run_type: str | None = None,
) -> AnalysisDecisionV2:
    """Require the model decision to produce an applicable target portfolio."""
    decision = _parse_model_decision_json(text)
    if expected_analysis_date is not None and decision.analysis_date != expected_analysis_date:
        raise ValueError(
            f"analysis_date must be {expected_analysis_date}, got {decision.analysis_date}"
        )
    if expected_run_type is not None and decision.run_type != expected_run_type:
        raise ValueError(f"run_type must be {expected_run_type}, got {decision.run_type}")
    if decision_validator is not None:
        validated = decision_validator(decision)
        if isinstance(validated, AnalysisDecisionV2):
            decision = validated
    if current_state and "schema_version" in current_state:
        state = parse_portfolio_state(current_state)
        current_by_key = {
            (
                str(item.get("asset_type") or "").lower(),
                str(item.get("market") or "").upper(),
                str(item.get("code") or "").upper(),
            ): item
            for item in state.portfolio
        }
        for item in decision.portfolio_decisions:
            key = (
                str(item.get("asset_type") or "").lower(),
                str(item.get("market") or "").upper(),
                str(item.get("code") or "").upper(),
            )
            current = current_by_key.get(key)
            previous = item.get("previous_weight")
            if current is None:
                if previous not in (None, 0, 0.0):
                    raise ValueError(f"new position {key} previous_weight must be null or 0")
            elif previous is None or abs(float(previous) - float(current["proposed_weight"])) > 1e-9:
                raise ValueError(
                    f"existing position {key} previous_weight must equal current target "
                    f"{current['proposed_weight']}"
                )
            proposed = float(item.get("proposed_weight") or 0.0)
            previous_value = float(previous or 0.0)
            action = item.get("action")
            if action == "비중확대" and proposed <= previous_value:
                raise ValueError(f"{key} 비중확대 must increase proposed_weight")
            if action == "비중축소" and proposed >= previous_value:
                raise ValueError(f"{key} 비중축소 must decrease proposed_weight")
            if action == "보유" and abs(proposed - previous_value) > 1e-9:
                raise ValueError(f"{key} 보유 must keep proposed_weight unchanged")
            if action == "매도" and proposed != 0.0:
                raise ValueError(f"{key} 매도 must set proposed_weight to 0")
        apply_analysis_decision(
            state,
            _decision_for_pre_provenance_projection(decision),
        )
    return decision


# ─── 메인 분석 함수 ───────────────────────────────────────────────────────────

def analyze_posts(
    posts: List[Dict],
    today_str: str,
    run_mode: str = "scheduled",
    current_holdings_text: str = "",
    is_rebalance: bool = False,
) -> str:
    """
    [2단계 분석]
    수집된 글의 1차 요약을 병합한 뒤 최종 포트폴리오 리포트를 생성한다.
    """
    if not posts:
        raise ValueError("분석할 포스트가 없습니다.")

    # 1. 요약 캐시가 있으면 사용하고, 없으면 API 호출 없이 원문을 사용한다.
    print("\n[3/7-1] 1단계: 블로그 글 요약 캐시 로드 중...")
    summarized_blocks = []
    for i, post in enumerate(posts, 1):
        label, text = _analysis_text_for_post(post)
        if label == "원문":
            print(f"      요약 캐시 없음, 원문 사용: {post.get('title', '제목 없음')[:30]}...")
            
        summarized_blocks.append(
            f"[{i}/{len(posts)}] 제목: {post['title']}\n"
            f"날짜: {post['date']}\n"
            f"{label}:\n{text}\n"
            f"{'─' * 50}"
        )

    # 요약된 블록만 병합해 최종 분석 입력을 줄인다.
    reduced_context = "\n\n".join(summarized_blocks)
    
    start_date = posts[-1]["date"]
    end_date = posts[0]["date"]

    # 2단계: 요약본을 전달하여 최종 포트폴리오 리포트 생성
    user_message = build_user_message(
        context=reduced_context,
        today_str=today_str,
        post_count=len(posts),
        start_date=start_date,
        end_date=end_date,
        run_mode=run_mode,
        current_holdings_text=current_holdings_text,
        is_rebalance=is_rebalance,
    )

    total_chars = len(user_message)
    print(f"\n[3/7-2] 2단계: 최종 분석 입력 크기: {total_chars:,}자")
    models = _model_sequence()
    print(f"  최종 분석 모델 순서: {' -> '.join(models)}")

    client = _get_client()
    last_model = models[-1]
    last_error = ""

    for model_name in models:
        success, result = _try_model(client, model_name, user_message)
        if success:
            result = _normalize_report_metadata(result, today_str, len(posts), start_date, end_date)
            print(f"  최종 분석 완료: {model_name} (출력: {len(result):,}자)")
            return result

        last_model = model_name
        last_error = result

        if "필수 세션 누락" in result or "응답 길이가 너무 짧" in result:
            print("  필수 섹션이 누락되어 형식 지시를 강화해 같은 모델로 한 번 재시도합니다.")
            retry_message = (
                user_message
                + "\n\n중요: 출력은 반드시 '# 메르AI 포트폴리오 리포트'로 시작하고, "
                + "'## 📌 시장 분석 핵심 인사이트', '## 📊 포트폴리오 추천', "
                + "'## 💬 한 줄 코멘트' 섹션을 모두 포함해야 합니다. "
                + "토큰이 부족하면 각 항목을 짧게 줄이더라도 섹션을 생략하지 마세요."
            )
            success, result = _try_model(client, model_name, retry_message, max_retries=1)
            if success:
                result = _normalize_report_metadata(result, today_str, len(posts), start_date, end_date)
                print(f"  최종 분석 완료: {model_name} (형식 재시도, 출력: {len(result):,}자)")
                return result
            last_error = result

        if model_name != models[-1]:
            print(f"  {model_name} 실패 -> 다음 모델로 fallback합니다.")

    if is_daily_quota_error(last_error):
        print(f"  {last_model} daily quota exceeded.")

    raise RuntimeError(
        f"{' -> '.join(models)} 호출 실패. 기존 리포트를 유지합니다.\n"
        f"Google API 오류: {last_error}\n\n"
        "해결 방법:\n"
        "1. GitHub Actions 로그에서 quota 또는 rate limit 원인을 확인하세요.\n"
        "2. 필요하면 Google AI Studio 결제 연동, 실행 빈도 조정, 또는 호출 간격 조정을 검토하세요."
    )


# ─── 직접 실행 테스트 ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    from fetch_mer import fetch_recent_posts

    print("=== 분석 모듈 테스트 ===")
    posts = fetch_recent_posts(days=7)
    if not posts:
        print("수집된 글 없음")
    else:
        today_str = datetime.now().strftime("%Y년 %m월 %d일")
        report = analyze_posts(posts, today_str)
        print("\n=== 리포트 미리보기 (앞 1000자) ===")
        print(report[:1000])
