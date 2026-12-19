from collections import defaultdict
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fetch_mer as f
import gemini_utils as gemini
import summary_budget as budget


HELIUM = "gemini-helium"
LITE = "gemini-3.1-flash-lite"


def response(model):
    return SimpleNamespace(
        text=json.dumps(dict(investment_relevant=True, relevance_reason="산업", summary="요약", signal_candidates=[])),
        model_version=model + "-version",
    )


class SummaryRoutingTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.path = Path(tmp) / "budget.json"
        self.enterContext(patch.object(budget, "BUDGET_FILE", self.path))
        self.day = self.enterContext(patch.object(budget, "_quota_day", return_value="2026-12-19"))
        self.enterContext(patch.dict(os.environ, SUMMARY_BUDGET_UNAVAILABLE="false", GEMINI_SUMMARY_MODEL=" "))
        self.enterContext(patch.object(f, "SUMMARY_MODEL", gemini.configured_summary_model()))
        self.enterContext(patch.object(f, "_helium_unavailable", False))
        self.enterContext(patch.object(f, "ENABLE_POST_SUMMARIES", True))
        self.enterContext(patch.object(gemini, "_operator_action", ""))
        self.enterContext(patch.object(gemini, "_last_call_at", defaultdict(float)))
        self.enterContext(patch.object(gemini, "wait_for_model_slot"))
        self.enterContext(patch.object(gemini.time, "sleep"))
        self.client = Mock()
        self.enterContext(patch.object(f, "_get_summary_client", return_value=self.client))
        self.count = self.client.models.count_tokens
        self.count.return_value.total_tokens = 10
        self.generate = self.client.models.generate_content
        self.generate.side_effect = lambda **kw: response(kw["model"])

    def models(self):
        return [c.kwargs["model"] for c in self.generate.call_args_list]

    def test_default_helium_with_daily_limit_and_reset(self):
        self.assertGreater(gemini.get_min_interval(HELIUM), 60 / 5)
        for _ in range(15):
            self.assertEqual(f.summarize_single_post("글")["summary_model_id"], HELIUM)
        self.assertEqual(json.loads(self.path.read_text())["attempts"], 15)
        self.assertEqual(f.summarize_single_post("초과")["summary_model_id"], LITE)
        self.day.return_value = "2026-12-20"
        self.assertEqual(f.summarize_single_post("새 글")["summary_model_id"], HELIUM)
        self.assertEqual(json.loads(self.path.read_text())["attempts"], 1)
        self.assertEqual(self.models(), [HELIUM] * 15 + [LITE, HELIUM])

    def test_rate_limit_switches_same_post_and_remainder_of_batch(self):
        self.generate.side_effect = [RuntimeError("429 RESOURCE_EXHAUSTED"), response(LITE), response(LITE)]
        result = f._summary_fields("글 1", "제목")
        self.assertEqual(result["summary_status"], "ok")
        self.assertEqual(result["summary_model_version"], LITE + "-version")
        self.assertEqual(result["summary_model_id"], LITE)
        f.summarize_single_post("글 2")
        self.assertEqual(self.models(), [HELIUM, LITE, LITE])
        self.assertEqual([c.kwargs["model"] for c in self.count.call_args_list], self.models())
        self.assertEqual(self.generate.call_args_list[0].kwargs["contents"], self.generate.call_args_list[1].kwargs["contents"])
        self.assertEqual(json.loads(self.path.read_text())["attempts"], 1)
        self.assertEqual(gemini.configured_decision_model(), HELIUM)

    def test_count_timeout_recounts_on_lite(self):
        self.count.side_effect = [TimeoutError(), SimpleNamespace(total_tokens=2)]
        f.summarize_single_post("글")
        self.assertEqual([c.kwargs["model"] for c in self.count.call_args_list], [HELIUM, LITE])
        self.assertEqual(self.models(), [LITE])

    def test_bad_token_count_switches_before_generation(self):
        self.count.side_effect = [SimpleNamespace(total_tokens=None), SimpleNamespace(total_tokens=4)]
        self.assertEqual(f.summarize_single_post("글")["summary_model_id"], LITE)
        self.assertEqual(self.models(), [LITE])

    def test_service_failure_skips_helium_retry(self):
        self.generate.side_effect = [RuntimeError("503 UNAVAILABLE"), response(LITE)]
        self.assertEqual(f.summarize_single_post("글")["summary_model_id"], LITE)
        self.assertEqual(self.models(), [HELIUM, LITE])

    def test_bad_response_only_switches_affected_article(self):
        for text in ["", "{", '{"summary":"요약","relevance_reason":"기업","investment_relevant":true}']:
            self.generate.side_effect = [SimpleNamespace(text=text), response(LITE), response(HELIUM)]
            self.assertEqual(f.summarize_single_post("글")["summary_model_id"], LITE)
            self.assertEqual(f.summarize_single_post("다음")["summary_model_id"], HELIUM)

    def test_recovered_model_error_does_not_flag_failed_analysis(self):
        self.generate.side_effect = [RuntimeError("404 NOT_FOUND"), response(LITE)]
        self.assertEqual(f._summary_fields("글", "제목")["summary_status"], "ok")
        self.assertEqual(gemini.get_operator_action(), "")

    def test_both_fail_defer_and_keep_operator_warning(self):
        self.generate.side_effect = [RuntimeError("429 RESOURCE_EXHAUSTED"), RuntimeError("403 PERMISSION_DENIED")]
        result = f._summary_fields("글", "제목")
        self.assertEqual(result["summary_status"], "deferred")
        self.assertEqual(result["summary_model_id"], LITE)
        self.assertFalse(f.is_ready_for_analysis(result))
        self.assertTrue(gemini.get_operator_action())

    def test_historical_and_manual_lite_do_not_reserve_helium(self):
        f.summarize_single_post("보류", historical=True)
        with patch.object(f, "SUMMARY_MODEL", LITE):
            f.summarize_single_post("수동")
        self.assertEqual(self.models(), [LITE, LITE])
        self.assertFalse(self.path.exists())

    def test_bad_budget_or_failed_restore_defaults_to_lite(self):
        self.path.write_text("invalid")
        f.summarize_single_post("글")
        self.path.unlink()
        with patch.dict(os.environ, SUMMARY_BUDGET_UNAVAILABLE="true"):
            f.summarize_single_post("다음")
        self.assertEqual(self.models(), [LITE, LITE])

    def test_programming_error_is_not_a_quota_failure(self):
        self.generate.side_effect = TypeError("unexpected field")
        with self.assertRaises(TypeError):
            f._summary_fields("글", "제목")
        self.assertEqual(self.models(), [HELIUM])
