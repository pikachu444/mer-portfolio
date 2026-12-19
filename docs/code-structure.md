# 메르AI 포트폴리오 코드 구조

| 단계 | 주요 파일 | 책임 |
|---|---|---|
| 글 수집·요약 | `fetch_mer.py` | 메르 블로그 글 수집과 글별 요약 |
| 판단 | `analyze.py`, `system_prompt.py` | 투자 관련성, 핵심 논지, 직접 언급/AI 추론, 참고 종목 판단 |
| 상태 검증 | `portfolio_schema.py`, `portfolio_provenance.py` | 원문 근거와 현재 상태 보존 |
| 비중 보호 | `portfolio_allocator.py`, `portfolio_runtime.py` | 제안 비중의 종목별 상한과 잔여 현금 계산 |
| 성과 비교 | `track_returns.py`, `portfolio_metrics.py` | 원장·수익률과 KOSPI200/S&P500 비교 벤치마크 |
| 사용자 출력 | `portfolio_output.py`, `telegram_notify.py`, `generate_dashboard.py` | Telegram, HTML, Markdown 생성. Telegram "오늘 읽은 글"은 `posts_db.json`에서 `recent_post_briefs`로 직접 만든다(판단 상태와 분리) |

`output/portfolio_state.json`은 현재 참고 포트폴리오 상태이고, `output/model_portfolio_ledger.json`은 과거 거래·NAV 이력을 보존한다. 광범위 지수 ETF 자동 편입 정책에서 제외된 기존 기록은 원장에 행정적 정책 제거 기록으로 남긴다.

판단이 형식 검증이나 포트폴리오 안전 검증에서 거절되면 `output/decision_rejected_<시각>.json`에 거절 사유, 판단 모델의 원본 응답, 파싱된 판단을 남긴다. 진단 전용이라 다시 입력으로 읽지 않는다. git에는 커밋하지 않고(`.gitignore`) 운영 실행에서는 Actions artifact `mer-ai-decision-rejected-<run_id>`로 30일 보관한다.

판단 반영 직전 `main.py`는 `isolate_incompatible_verified_links`로 검증된 보유 종목에 미검증 신호를 붙인 판단만 빼고
(그 종목은 기존 상태 유지) 나머지를 `apply_analysis_decision`에 넘긴다. 격리 내역은 `decision_rejected_*.json`에 기록된다.

AI 상태 경고: `gemini_utils`가 운영 조치가 필요한 오류를 기록하고, `main._build_ai_status`가 마지막 판단일과 함께
`run_status.json`의 `ai_status`로 저장한다. Telegram 맨 위 경고와 워크플로 `Enforce AI availability` 단계가 이 값을 쓴다.

## 판단 입력 예산

`inference_state.py`는 판단 요청 전용 JSON을 만든다. `analyze.py`는 전체 상태로 새 아이디어를 구분한 뒤
현재 보유와 대상 글을 유지한 채 과거 자료의 양을 줄인다. `count_tokens`로 사용자 메시지를 재고,
시스템 지시문과 응답 스키마의 UTF-8 바이트 수를 별도 여유분으로 둔다. 일반 입력은 65,536 이내로 줄이고, 최소 구성이나 교정 요청이 131,072
한도를 넘으면 `InputBudgetError`로 중단한다. 응답 검증과 상태 반영에는 기존 전체 상태만 쓴다.

`python check_inference_budget.py`는 저장 파일을 읽기만 하며 외부 호출 없이 리밸런싱 입력을 비교한다.
실패 당시 입력은 `--artifact 파일.zip --date YYYY-MM-DD`로 검사한다. 기본 단위는 UTF-8 바이트이며
`--sp-model 파일.model`로 로컬 SentencePiece 토큰 수를 비교할 수 있다.

## 판단 모델 설정

`gemini_utils.configured_decision_model()`은 공백을 제거한 `GEMINI_DECISION_MODEL` 값을 읽고, 미지정 또는 빈 값에는 `gemini-helium`을 사용한다. Actions의 수동 입력으로 다른 모델을 지정할 수 있다.
`run_status.json`의 `configured_decision_model`은 요청에 설정한 모델이다. 실제 응답의 모델 버전은 채택된 판단의 `decision_model_id`에 남는다. 판단 보류 여부는 `ai_status`와 `status_note`로 확인한다.

## 글 요약과 호출 한도

`fetch_mer.summarize_single_post`는 신규 글에 Helium을 먼저 사용한다. `summary_budget.py`는 미국 태평양 날짜와 시도 횟수만 `.mer-summary-budget.json`에 기록한다. 토큰 계산 전 1회를 차감하고 하루 15회까지 허용한다. 같은 브랜치의 직렬 Actions 실행은 이 파일을 캐시로 공유한다. 실패한 분석도 캐시 저장을 시도한다. 별도 클라이언트 사용량이나 캐시 유실은 감지할 수 없다.

API 오류 시 남은 글은 3.1 Flash-Lite로 처리한다. 요약 형식 오류는 해당 글만 다시 처리한다. 기존 보류 글과 캐시 갱신도 Flash-Lite를 쓴다. 모델을 바꾸면 원문으로 토큰을 다시 계산하며 동일한 원문 검증을 적용한다. 성공한 글의 `summary_model_id`와 `summary_model_version`이 근거 기록에 전달된다. 두 모델이 모두 실패하면 기존 보류 정책을 따른다. 판단과 교정은 요약 전환에 영향을 받지 않는다.
