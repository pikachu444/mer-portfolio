"""No client creation, model, price lookup, persistence or notification."""
import json
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import analyze
from inference_state import VIEWS, compact_state
from portfolio_provenance import prepare_post_signal_events
from portfolio_schema import parse_portfolio_state, signal_event_id
from test_portfolio_schema import decision, insight, signal_event, state_payload
from test_structured_analysis import DECISION_RESPONSE, POSTS


def offline(counter):
    def count_tokens(*, model, contents):
        return SimpleNamespace(total_tokens=counter(contents))
    return SimpleNamespace(models=SimpleNamespace(count_tokens=count_tokens))


def decode(message):
    return json.JSONDecoder().raw_decode(message[message.index("{"):])[0]


def posts_with_signal():
    posts, _ = prepare_post_signal_events(
        [POSTS[0], dict(POSTS[0], url="https://blog.naver.com/ranto28/456",
                        signal_candidates=[{
                            "classification": "DIRECTIONAL_THESIS", "entity_name": "신규기업",
                            "direction": "수혜", "entity_type": "company",
                            "exact_text": "공급망 재편으로 수혜가 예상된다.",
                        }])],
        created_at="2026-06-01", model_id="test",
    )
    return posts


class BudgetTest(unittest.TestCase):
    def test_long_lived_valid_state_and_full_source_survive(self):
        state = parse_portfolio_state(state_payload()).to_dict()
        events = [signal_event(post_id=str(i), evidence_text=f"원문 {i}") for i in range(2000)]
        ids = [event["signal_id"] for event in events]
        state["signal_events"] = events
        state["portfolio"][0].update(linked_signal_ids=ids, origin_signal_ids=[ids[0]],
                                     origin_signal_type="MER_DIRECT", provenance_status="verified")
        state["watchlist"] = [
            dict(state["watchlist"][0], name=f"항목{i}", thesis_id=f"t{i}", linked_signal_ids=[sid])
            for i, sid in enumerate(ids)
        ]
        state["decision_history"] = [decision()] * 10000
        state["insights"] = [insight(id=f"i{i}") for i in range(2000)]
        state["last_watchlist_changes"]["added"] = ids
        state = parse_portfolio_state(state).to_dict()
        posts = posts_with_signal()
        before = deepcopy((state, posts))
        client = offline(lambda text: len(text.encode()))
        message = analyze._fit_context_to_budget(client, posts, "2026-06-01", "rebalance", state)
        sent = decode(message)
        self.assertEqual((state, posts), before)
        self.assertLessEqual(analyze._input_size(client, message), 65536)
        self.assertEqual(sent["source_counts"]["watchlist"], 2000)
        self.assertLessEqual(len(sent["watchlist"]), VIEWS[0].watch)
        self.assertLessEqual(len(sent["insights"]), VIEWS[0].insights)
        self.assertLessEqual(len(sent["decision_history"]), 20)
        self.assertEqual(sent["portfolio"][0]["proposed_weight"], state["portfolio"][0]["proposed_weight"])
        self.assertIn(ids[0], sent["portfolio"][0]["origin_signal_ids"])
        by_id = {event["signal_id"]: event for event in sent["signal_events"]}
        for item in sent["portfolio"] + sent["watchlist"]:
            for field in ("origin_signal_ids", "linked_signal_ids"):
                self.assertTrue(set(item[field]).issubset(by_id))
        self.assertIn(analyze._structured_context(posts), message)
        self.assertIn("신규기업", message)

    def test_parent_chain_deduplicated_with_exact_evidence(self):
        parent = signal_event()
        child = signal_event(signal_type="AI_INFERRED", parent_signal_ids=[parent["signal_id"]])
        row = {"origin_signal_ids": [child["signal_id"]], "linked_signal_ids": [child["signal_id"]]}
        state = {"portfolio": [row], "signal_events": [parent, child, signal_event(post_id="unused")]}
        projected = compact_state(state, VIEWS[-1])
        events = {e["signal_id"]: e for e in projected["signal_events"]}
        self.assertEqual(len(events), 2)
        for source in (parent, child):
            sent = events[source["signal_id"]]
            self.assertEqual(source, sent)
            self.assertEqual(signal_event_id(sent), sent["signal_id"])
        with self.assertRaises(ValueError):
            compact_state(dict(state, signal_events=[child]))

    def test_relevant_watch_first_and_no_false_new_idea_when_omitted(self):
        rows = [{"name": f"항목{i}", "decision_date": "2026-05-31"} for i in range(100)]
        rows.append({"name": "신규기업", "decision_date": "2026-05-01"})
        state = {"watchlist": rows, "decision_history": rows, "closed_positions": rows}
        posts = posts_with_signal()
        message = analyze._fit_context_to_budget(offline(len), posts, "2026-06-01", "regular", state)
        self.assertEqual(decode(message)["watchlist"][0]["name"], "신규기업")
        def counter(text):
            return 70000 if decode(text)["watchlist"] else len(text)
        minimal = analyze._fit_context_to_budget(offline(counter), posts, "2026-06-01", "regular", state)
        for key in ("watchlist", "decision_history", "closed_positions"):
            self.assertEqual(decode(minimal)[key], [])
        self.assertNotIn("새 아이디어 후보", minimal)
        self.assertIn(analyze._structured_context(posts), minimal)

    def test_minimum_request_keeps_all_candidate_ids(self):
        posts = posts_with_signal()
        state = {"watchlist": [{"name": "별도기업", "observation_reason": "장문" * 50000}]}
        message = analyze._fit_context_to_budget(offline(len), posts, "2026-06-01", "regular", state)
        self.assertIn("새 아이디어 후보", message)
        self.assertIn(analyze._structured_context(posts), message)
        self.assertIn("글 2 | signal_id: " + posts[-1]["signal_candidates"][0]["signal_id"], message)

    def test_exact_boundary_and_reported_overflow_stop_before_generation(self):
        reserve = analyze._input_size(offline(lambda _: 1), "x") - 1
        exact = 131072 - reserve
        client = offline(lambda _: exact)
        self.assertTrue(analyze._fit_context_to_budget(client, POSTS, "2026-06-01", "regular", {}))
        for count in (exact + 1, 0):
            with self.subTest(count=count), patch.object(analyze, "_get_client", return_value=offline(lambda _: count)), \
                 patch.object(analyze, "_call_model_text") as generate:
                with self.assertRaises(analyze.InputBudgetError):
                    analyze.analyze_posts_structured(POSTS, "2026-06-01", {})
                generate.assert_not_called()

    def test_above_target_keeps_mandatory_context_after_compaction(self):
        posts = posts_with_signal()
        state = {"decision_history": [decision()] * 20, "watchlist": [{"name": "다른종목"}]}
        client = offline(lambda _: 66696)
        message = analyze._fit_context_to_budget(client, posts, "2026-12-19", "rebalance", state)
        self.assertEqual(decode(message)["decision_history"], [])
        self.assertEqual(decode(message)["watchlist"], [])
        self.assertIn(analyze._structured_context(posts), message)
        self.assertGreater(analyze._input_size(client, message), analyze.MODEL_INPUT_TARGET)
        self.assertLessEqual(analyze._input_size(client, message), analyze.MODEL_INPUT_TOKEN_LIMIT)

    def test_mandatory_sources_or_holdings_cannot_be_silently_discarded(self):
        posts = posts_with_signal()
        huge_post = dict(posts[-1], summary="필수 근거" * 40000)
        huge_state = {"portfolio": [{"code": f"CODE{i}", "proposed_weight": 0.01}
                                    for i in range(2000)]}
        for batch, state in (([posts[0], huge_post], {}), (posts, huge_state)):
            with patch.object(analyze, "_get_client", return_value=offline(len)), \
                 patch.object(analyze, "_call_model_text") as generate:
                with self.assertRaises(analyze.InputBudgetError):
                    analyze.analyze_posts_structured(batch, "2026-06-01", state)
                generate.assert_not_called()

    def test_matching_origin_survives_newer_signal_with_wrong_type(self):
        direct = signal_event(signal_type="MER_DIRECT", published_date="2026-01-01")
        newer = signal_event(signal_type="MER_THESIS", published_date="2026-03-01")
        row = {"origin_signal_type": "MER_DIRECT",
               "origin_signal_ids": [newer["signal_id"], direct["signal_id"]]}
        state = {"portfolio": [row], "signal_events": [direct, newer]}
        sent = compact_state(state, VIEWS[-1])
        self.assertEqual(sent["portfolio"][0]["origin_signal_ids"], [direct["signal_id"]])
        self.assertEqual(sent["signal_events"], [direct])

    def test_repair_is_recounted_and_cannot_bypass_limit(self):
        calls = []
        def count(text):
            calls.append(text)
            return 131073 if "직전 응답" in text else len(text)
        with patch.object(analyze, "_get_client", return_value=offline(count)), \
             patch.object(analyze, "_call_model_text", return_value="{}") as generate:
            with self.assertRaises(analyze.InputBudgetError):
                analyze.analyze_posts_structured(POSTS, "2026-06-01", {})
        self.assertEqual(len(calls), 2)
        generate.assert_called_once()

    def test_full_state_reaches_validation_even_if_history_is_hidden(self):
        state = state_payload()
        state["decision_history"] = [decision()] * 25
        before = deepcopy(state)
        response = dict(DECISION_RESPONSE, portfolio_decisions=[])
        with patch.object(analyze, "_get_client", return_value=offline(len)), \
             patch.object(analyze, "_call_model_text", return_value=json.dumps(response)) as generate, \
             patch.object(analyze, "parse_portfolio_state", wraps=parse_portfolio_state) as parse:
            analyze.analyze_posts_structured(POSTS, "2026-06-01", state)
        self.assertEqual(len(decode(generate.call_args.args[2])["decision_history"]), 20)
        self.assertIs(parse.call_args_list[0].args[0], state)
        self.assertEqual(state, before)
