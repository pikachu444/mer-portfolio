import unittest

from datetime import date

from portfolio_output import build_output_model, build_markdown_report, public_status_note, recent_post_briefs
from telegram_notify import build_structured_summary, split_telegram_message


def _item(name="삼성전자", code="005930", target=1.5, actual=1.5, **extra):
    return {
        "name": name,
        "code": code,
        "market": extra.pop("market", "KR"),
        "asset_type": extra.pop("asset_type", "stock"),
        "decision_actor": "AI",
        "action": extra.pop("action", "매수"),
        "basis": "종목 분석",
        "decision_date": "2026-07-15",
        "evidence_posts": [],
        "source_mentioned": True,
        "proposed_weight": target,
        "change_reason": "과거 action은 오늘 상태가 아님",
        "investment_rationale": "핵심 사업의 장기 경쟁력을 추적",
        "allocation_role": "satellite",
        "_actual_for_test": actual,
        **({"provenance_status": "verified", "origin_signal_type": "MER_THESIS", "origin_signal_ids": ["sig-1"]} if extra.pop("verified", True) else {"provenance_status": "legacy_unvalidated", "origin_signal_type": "LEGACY_UNVALIDATED", "origin_signal_ids": []}),
        **extra,
    }


def _state(items):
    return {
        "portfolio": items,
        "watchlist": [],
        "watchlist_archive": [],
        "closed_positions": [],
        "decision_history": [],
        "insights": [],
        "signal_events": [],
        "last_watchlist_changes": {"date": None, "added": [], "updated": [], "promoted": [], "rejected": [], "expired": [], "archived": []},
    }


def _performance(items):
    return {
        "portfolio_return_krw": 1.2,
        "inception_date": "2026-07-14",
        "actual_cash_weight": 97.0 - sum(float(x.get("actual_weight") or 0) for x in items),
        "active_positions": [
            {"key": f"{x['asset_type']}:{x['market']}:{x['code']}", "code": x["code"], "actual_weight": x.get("_actual_for_test"), "return_pct_krw": 2.0, "current_price": 100.0}
            for x in items if x.get("_actual_for_test") is not None
        ],
        "risk_metrics": {"max_drawdown": -0.01, "excess_return": 0.002},
        "cumulative_costs": 0.1,
    }


class UserOutputPolicyTest(unittest.TestCase):
    def test_historical_action_is_not_today_signal(self):
        item = _item(action="매수", target=1.5, actual=1.5)
        output = build_output_model(_state([item]), _performance([item]), today_str="2026-07-15")
        self.assertEqual(output["portfolio"][0]["today_action"], "유지")
        self.assertEqual(output["today_changes"], [])
        self.assertNotIn("매수", build_structured_summary(_state([item]), "2026-07-15", _performance([item])))

    def test_only_target_drift_is_today_change(self):
        first = _item(target=2.0, actual=1.0)
        second = _item(name="LS", code="006220", target=0.6, actual=0.6)
        output = build_output_model(_state([first, second]), _performance([first, second]), today_str="2026-07-15")
        self.assertEqual([x["name"] for x in output["today_changes"]], ["삼성전자"])
        self.assertEqual(output["today_changes"][0]["today_action"], "비중확대 검토")

    def test_missing_actual_is_not_target_disguised(self):
        item = _item(actual=None, target=10.0)
        output = build_output_model(_state([item]), _performance([item]), today_str="2026-07-15")
        self.assertIsNone(output["portfolio"][0]["actual_weight"])
        self.assertEqual(output["portfolio"][0]["today_action"], "데이터 없음")
        summary = build_structured_summary(_state([item]), "2026-07-15", _performance([item]))
        self.assertIn("실제 집계 전 / 목표 10.00%", summary)

    def test_legacy_is_not_user_output(self):
        item = _item(name="레거시", code="000001", verified=False)
        output = build_output_model(_state([item]), _performance([]), today_str="2026-07-15")
        self.assertEqual(output["portfolio"], [])
        self.assertNotIn("재검증", build_markdown_report(output))

    def test_duplicate_watchlist_is_merged(self):
        state = _state([])
        state["watchlist"] = [
            {"name": "HLB", "code": "028300", "market": "KR", "latest_material_signal_date": "2026-07-12", "thesis_id": "a"},
            {"name": "HLB", "code": "028300", "market": "KR", "latest_material_signal_date": "2026-07-11", "thesis_id": "b"},
        ]
        output = build_output_model(state, {}, today_str="2026-07-15")
        self.assertEqual(len(output["watchlist"]), 1)

    def test_internal_note_is_sanitized(self):
        note = "포트폴리오 안전 검증으로 변경 보류: decisions[1] links signals incompatible"
        self.assertNotIn("decisions[", public_status_note(note))
        self.assertIn("기존 포트폴리오를 유지", public_status_note(note))

    def test_message_keeps_all_holdings_and_two_decimal_weights(self):
        items = [_item(name=f"종목{i}", code=f"{i:06d}", target=1.0, actual=1.0) for i in range(1, 21)]
        summary = build_structured_summary(_state(items), "2026-07-15", _performance(items))
        self.assertEqual(sum(f"종목{i}" in summary for i in range(1, 21)), 20)
        self.assertIn("1.00%", summary)
        self.assertNotIn("외 20건", summary)

    def test_message_split_does_not_drop_holdings(self):
        text = "상단\n" + "\n".join(f"• 종목{i} 1.00%" for i in range(50)) + "\n" + ("긴 인사이트 " * 500)
        parts = split_telegram_message(text, max_length=400)
        joined = "\n".join(parts)
        self.assertIn("종목49", joined)

    def test_deferred_run_does_not_present_drift_as_approved_trade(self):
        item = _item(target=10.0, actual=10.8)
        summary = build_structured_summary(
            _state([item]),
            "2026-07-15",
            _performance([item]),
            no_changes=True,
            status_note="오늘 제안된 조정안이 내부 검증 기준을 충족하지 않아 기존 포트폴리오를 유지합니다.",
        )
        self.assertIn("오늘의 변경", summary)
        self.assertIn("변경 없음", summary)
        self.assertNotIn("비중축소 검토", summary)


class RecentPostBriefTest(unittest.TestCase):
    def _post(self, title, day, **extra):
        return {
            "title": title,
            "date": day,
            "url": f"https://blog.naver.com/ranto28/{title}",
            "summary": f"{title} 요약 본문.",
            "summary_status": "ok",
            "investment_relevant": True,
            "signal_candidates": [],
            "analysis_status": "completed",
            **extra,
        }

    def test_selects_recent_summaries_and_counts_skipped_posts(self):
        posts = [
            self._post("오래된 글", "2026-12-07"),
            self._post(
                "새 글",
                "2026-12-09",
                signal_candidates=[
                    {"classification": "DIRECTIONAL_THESIS", "entity_name": "블랙스톤", "direction": "수혜"},
                    {"classification": "MENTION_ONLY", "entity_name": "KKR", "direction": ""},
                    {"classification": "MER_DIRECT", "entity_name": "삼성전자", "direction": "매수", "exact_text": "나는 삼성전자를 샀다."},
                ],
            ),
            self._post("잡담", "2026-12-10", investment_relevant=False),
            self._post("보류 글", "2026-12-10", summary_status="deferred", summary=""),
        ]

        briefs = recent_post_briefs(posts, date(2026, 12, 10))

        self.assertEqual([item["title"] for item in briefs["items"]], ["새 글"])
        self.assertEqual(
            briefs["items"][0]["signals"],
            [
                {"label": "AI 분류: 메르 직접 언급", "entities": ["삼성전자(매수)"], "quotes": ["나는 삼성전자를 샀다."]},
                {"label": "AI 분류: 글의 논지", "entities": ["블랙스톤(수혜)"], "quotes": []},
            ],
        )
        summary = build_structured_summary(_state([_item()]), "2026-12-10", _performance([]), post_briefs=briefs)
        self.assertIn("└ AI 분류: 메르 직접 언급: 삼성전자(매수)\n     원문: “나는 삼성전자를 샀다.”", summary)
        self.assertEqual((briefs["unrelated"], briefs["pending"], briefs["omitted"]), (1, 1, 0))

    def test_telegram_shows_post_briefs_and_marks_stale_insights(self):
        state = _state([_item()])
        state["last_rebalanced_date"] = "2026-10-09"
        state["insights"] = [{"title": "10월 논지", "summary": "옛 요약", "investment_implication": "옛 조건"}]
        briefs = recent_post_briefs([self._post("오늘 글", "2026-12-10")], date(2026, 12, 10))

        summary = build_structured_summary(state, "2026-12-10", _performance([]), post_briefs=briefs)

        self.assertIn("*오늘 글* (12-10)", summary)
        self.assertNotIn("옛 요약", summary)
        self.assertIn("마지막 AI 판단 2026-10-09, 62일 전 기준", summary)

    def test_telegram_shows_partial_isolation_note(self):
        note = "일부 종목은 새 근거가 확인되지 않아 기존 판단을 유지합니다: 미국국채 10년물"

        summary = build_structured_summary(_state([_item()]), "2026-12-10", _performance([]), status_note=note)

        self.assertIn(f"ℹ️ {note}", summary)

    def test_insight_age_uses_latest_adopted_decision_not_rebalance_date(self):
        state = _state([_item()])
        state["last_rebalanced_date"] = "2026-12-10"
        state["decision_history"] = [{"decision_date": "2026-12-10"}, {"decision_date": "2026-12-11"}]
        state["insights"] = [{"title": "논지", "summary": "요약", "investment_implication": "조건"}]
        briefs = recent_post_briefs([], date(2026, 12, 12))

        summary = build_structured_summary(state, "2026-12-12", _performance([]), post_briefs=briefs)

        self.assertIn("마지막 AI 판단 2026-12-11, 1일 전 기준", summary)

    def test_telegram_warns_first_when_ai_is_stopped_or_stale(self):
        status = {
            "operator_action": "Gemini 결제·크레딧 문제",
            "last_decision_date": "2026-10-09",
            "decision_age_days": 62,
            "decision_stale": True,
            "waiting_posts": 25,
        }
        summary = build_structured_summary(
            _state([_item()]), "2026-12-10", _performance([]), ai_status=status
        )

        self.assertTrue(summary.startswith("🚨 *AI 분석 중단*: Gemini 결제·크레딧 문제"))
        self.assertIn("AI 판단이 62일째 갱신되지 않았습니다 (마지막 판단 2026-10-09)", summary)
        self.assertIn("기다리는 글이 25건", summary)

        healthy = {**status, "operator_action": "", "decision_stale": False}
        summary = build_structured_summary(
            _state([_item()]), "2026-12-10", _performance([]), ai_status=healthy
        )
        self.assertTrue(summary.startswith("📌 *메르AI 투자 브리핑*"))

    def test_telegram_lists_new_watchlist_ideas(self):
        state = _state([_item()])
        state["watchlist"] = [{"thesis_id": "t1", "name": "양자내성암호", "observation_reason": "PQC 전환 관찰"}]
        state["last_watchlist_changes"]["added"] = ["t1"]

        summary = build_structured_summary(state, "2026-12-10", _performance([]))

        self.assertIn("*관심 아이디어* (비중 없음)", summary)
        self.assertIn("신규: 양자내성암호 — PQC 전환 관찰", summary)


if __name__ == "__main__":
    unittest.main()
