import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from scripts import check_sales as notifier


GROUP_ID = "852118640"
CONFIG = {"id": int(GROUP_ID), "webhook": "https://discord.invalid/test"}


def transaction(token="purchase-1", **updates):
    value = {
        "purchaseToken": token,
        "created": "2026-11-11T20:50:00Z",
        "agent": {"id": 1513288327, "name": "ExampleBuyer"},
        "details": {"id": 1234, "name": "TF2 Dustbowl Background", "type": "Asset"},
        "currency": {"amount": 60},
        "isPending": True,
    }
    value.update(updates)
    return value


def ledger(tokens=()):
    return {GROUP_ID: {"tokens": list(tokens), "seeded": True}}


def response(status=200, **body):
    return Mock(status_code=status, json=Mock(return_value=body))


def payout(token=None, amount=24, created="2026-11-11T20:50:00Z", payout_id=888, **updates):
    row = {
        "id": payout_id,
        "purchaseToken": token,
        "created": created,
        "agent": {"id": int(GROUP_ID), "name": "/Background Check", "type": "Group"},
        "details": {"type": "GroupRevenuePayout"},
        "currency": {"amount": amount, "type": "Robux"},
        "isPending": True,
    }
    row.update(updates)
    return row


class RevenueReconciliationTests(unittest.TestCase):
    def test_inverse_floor_rounding(self):
        self.assertEqual(notifier.revenue_candidates(24, 0), [60])
        self.assertEqual(notifier.revenue_candidates(24, 1), [61, 62])
        self.assertEqual(notifier.revenue_candidates(18, 0), [45])
        self.assertEqual(notifier.revenue_candidates(0, 2), [])
        for total in range(1, 1001):
            member = total * 40 // 100
            remainder = total - member - total * 60 // 100
            self.assertIn(total, notifier.revenue_candidates(member, remainder))

    def test_exact_purchase_token_shows_combined_net(self):
        sale = transaction(currency={"amount": 0})
        self.assertEqual(notifier.reconcile_revenues([sale], [payout("purchase-1")], GROUP_ID),
                         {"purchase-1": "60 R$"})

    def test_pending_timestamp_only_is_marked_inferred(self):
        sale = transaction(currency={"amount": 0})
        self.assertEqual(notifier.reconcile_revenues([sale], [payout()], GROUP_ID),
                         {"purchase-1": "≈60 R$"})

    def test_regional_sale_uses_real_payout_not_global_price(self):
        sale = transaction(currency={"amount": 0})
        self.assertEqual(notifier.reconcile_revenues([sale], [payout("purchase-1", 18)], GROUP_ID),
                         {"purchase-1": "45 R$"})

    def test_rounding_ambiguity_shows_range_not_guess(self):
        sale = transaction(currency={"amount": 1})
        self.assertEqual(notifier.reconcile_revenues([sale], [payout("purchase-1")], GROUP_ID),
                         {"purchase-1": "61–62 R$ (rounding)"})

    def test_timestamp_collisions_rejected_in_both_directions(self):
        sale1 = transaction("one", currency={"amount": 0})
        sale2 = transaction("two", currency={"amount": 0})
        self.assertEqual(notifier.reconcile_revenues([sale1, sale2], [payout()], GROUP_ID), {})
        self.assertEqual(notifier.reconcile_revenues([sale1], [payout(), payout(payout_id=889)], GROUP_ID), {})

    def test_explicit_tokens_disambiguate_same_time_sales(self):
        sale1 = transaction("one", currency={"amount": 0})
        sale2 = transaction("two", currency={"amount": 0})
        self.assertEqual(notifier.reconcile_revenues(
            [sale1, sale2], [payout("two", 18), payout("one", 24, payout_id=889)], GROUP_ID),
            {"one": "60 R$", "two": "45 R$"})

    def test_pending_timestamp_ignores_manual_or_wrong_group_payouts(self):
        sale = transaction(currency={"amount": 0})
        for row in (payout(isPending=False), payout(agent={"id": 42, "type": "Group"}),
                    payout(agent={"id": int(GROUP_ID), "type": "User"}),
                    payout(created="2026-11-11T20:50:03Z"), payout("different")):
            with self.subTest(row=row):
                self.assertEqual(notifier.reconcile_revenues([sale], [row], GROUP_ID), {})

    def test_payout_history_pagination_duplicate_does_not_create_ambiguity(self):
        sale = transaction(currency={"amount": 0})
        row = payout()
        self.assertEqual(notifier.reconcile_revenues([sale], [row, row], GROUP_ID),
                         {"purchase-1": "≈60 R$"})

    def test_fetch_only_authenticated_mastersai_and_matching_group(self):
        wrong = Mock()
        wrong.get.return_value = response(200, name="cxj4ranzr3", displayName="MasterSai", id=123)
        with patch.object(notifier.requests, "Session") as factory:
            factory.return_value.__enter__.return_value = wrong
            self.assertIsNone(notifier.fetch_master_payouts("example", int(GROUP_ID), []))
            self.assertEqual(wrong.get.call_count, 1)
        session = Mock()
        session.get.side_effect = [
            response(200, name="actual_unique_username", displayName="MasterSai", id=notifier.MASTER_PAYOUT_USER_ID),
            response(200, data=[payout(), payout(agent={"id": 42, "type": "Group"})], nextPageCursor=None),
        ]
        with patch.object(notifier.requests, "Session") as factory:
            factory.return_value.__enter__.return_value = session
            self.assertEqual(notifier.fetch_master_payouts("example", int(GROUP_ID), []), [payout()])
            self.assertEqual(session.get.call_args.args[0], f"https://economy.roblox.com/v2/users/{notifier.MASTER_PAYOUT_USER_ID}/transactions")
            self.assertEqual(session.get.call_args.kwargs["params"]["transactionType"], "GroupPayout")
            self.assertFalse(session.get.call_args.kwargs["allow_redirects"])


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "last_seen.json"
        self.addCleanup(patch.stopall)
        patch.object(notifier, "STATE_FILE", str(self.path)).start()
        patch.dict(os.environ, {"GITHUB_ACTIONS": "false", "PERSIST_STATE_TO_GIT": "0"}).start()
        patch.object(notifier.time, "sleep").start()
        self.post = patch.object(notifier.requests, "post", return_value=response()).start()

    def process(self, state, transactions):
        return notifier.process_transactions(state, "/Background Check", CONFIG, transactions)

    def test_reconciled_message_contains_only_total_revenue(self):
        config = dict(notifier.GROUPS["/Background Check"], webhook=CONFIG["webhook"])
        state = ledger()
        self.assertEqual(notifier.process_transactions(
            state, "/Background Check", config,
            [transaction(currency={"amount": 0})], payout_rows=[payout("purchase-1")]), 1)
        fields = self.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        self.assertEqual({f["name"]: f["value"] for f in fields}["Revenue"], "60 R$")
        self.assertEqual({f["name"] for f in fields}, {"Item", "Type", "Revenue", "Buyer"})
        saved = self.path.read_text()
        self.assertNotIn("60 R$", saved)
        self.assertNotIn("24 R$", saved)

    def test_recent_sale_waits_for_payout_then_posts_once(self):
        config = dict(notifier.GROUPS["/Background Check"], webhook=CONFIG["webhook"])
        state = ledger()
        created = notifier.datetime.now(notifier.timezone.utc).isoformat()
        sale = transaction(created=created, currency={"amount": 0})
        self.assertEqual(notifier.process_transactions(
            state, "/Background Check", config, [sale], payout_rows=[], await_payouts=True), 0)
        self.post.assert_not_called()
        self.assertEqual(notifier.process_transactions(
            state, "/Background Check", config, [sale],
            payout_rows=[payout("purchase-1", created=created)], await_payouts=True), 1)
        self.post.assert_called_once()
        self.assertEqual(notifier.process_transactions(
            notifier.load_state(), "/Background Check", config, [sale],
            payout_rows=[payout("purchase-1", created=created)], await_payouts=True), 0)

    def test_background_single_revenue_field_without_split_or_remainder(self):
        config = notifier.GROUPS["/Background Check"].copy()
        config["webhook"] = CONFIG["webhook"]
        self.assertEqual(notifier.process_transactions(
            ledger(), "/Background Check", config,
            [transaction(currency={"amount": 0})]), 1)
        fields = self.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        by_name = {f["name"]: f["value"] for f in fields}
        self.assertEqual(by_name["Revenue"], "Pending verification")
        self.assertEqual(set(by_name), {"Item", "Type", "Revenue", "Buyer"})

    def test_rounding_remainder_is_not_used_to_infer_total(self):
        for remainder in [0, 1, 20, None]:
            fields = notifier.revenue_fields({"revenue": remainder}, True)
            self.assertEqual(fields, [{"name": "Revenue", "value": "Pending verification", "inline": True}])

    def test_missing_amount_is_not_a_zero_sale(self):
        for currency in ({}, None, {"amount": None}, {"amount": "0"}, {"amount": True}):
            with self.subTest(currency=currency):
                sale = notifier.parse_transaction(transaction(currency=currency))
                fields = notifier.revenue_fields(sale)
                self.assertEqual(fields[0]["value"], "Unavailable")

    def test_ordinary_groups_still_report_revenue(self):
        self.process(ledger(), [transaction()])
        fields = self.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        by_name = {f["name"]: f["value"] for f in fields}
        self.assertEqual(by_name["Revenue"], "60 R$")
        self.assertNotIn("Group retained", by_name)


    def test_repeated_rows_and_next_run_post_once(self):
        state = ledger()
        self.assertEqual(self.process(state, [transaction(), transaction()]), 1)
        self.assertEqual(self.process(notifier.load_state(), [transaction()]), 0)
        self.post.assert_called_once()

    def test_settlement_change_does_not_repeat_sale(self):
        state = ledger()
        self.process(state, [transaction()])
        self.process(notifier.load_state(), [transaction(isPending=False)])
        self.post.assert_called_once()

    def test_distinct_purchases_same_buyer_item_and_amount_both_post(self):
        self.assertEqual(self.process(ledger(), [transaction("one"), transaction("two")]), 2)
        self.assertEqual(self.post.call_count, 2)

    def test_group_ledgers_are_independent(self):
        state = ledger()
        state["42"] = {"tokens": [], "seeded": True}
        self.process(state, [transaction()])
        notifier.process_transactions(state, "Other", dict(CONFIG, id=42), [transaction()])
        self.assertEqual(self.post.call_count, 2)

    def test_legacy_ledger_is_preserved(self):
        state = ledger(["already-sent"])
        notifier.save_state(state)
        self.assertEqual(notifier.load_state(), state)
        self.process(notifier.load_state(), [transaction("already-sent")])
        self.post.assert_not_called()

    def test_first_run_seeds_without_sending(self):
        state = {}
        self.process(state, [transaction(), transaction()])
        self.assertEqual(notifier.load_state()[GROUP_ID]["tokens"], ["purchase-1"])
        self.post.assert_not_called()

    def test_pre_send_checkpoint_exists_at_http_call(self):
        def send(*args, **kwargs):
            saved = notifier.load_state()[GROUP_ID]
            self.assertIn("purchase-1", saved["tokens"])
            self.assertEqual(saved["delivery_issues"]["purchase-1"]["status"], "unconfirmed")
            self.assertEqual(kwargs["params"], {"wait": "true"})
            self.assertFalse(kwargs["allow_redirects"])
            return response()
        self.post.side_effect = send
        self.process(ledger(), [transaction()])
        self.assertEqual(notifier.load_state()[GROUP_ID]["delivery_issues"], {})

    def test_timeout_is_not_retried_after_restart(self):
        self.post.side_effect = requests.ReadTimeout("private webhook URL must not leak")
        with self.assertRaises(notifier.DiscordUncertain) as raised:
            self.process(ledger(), [transaction()])
        self.assertNotIn("private", str(raised.exception))
        self.process(notifier.load_state(), [transaction()])
        self.post.assert_called_once()

    def test_server_error_is_not_retried(self):
        self.post.return_value = response(500)
        with self.assertRaises(notifier.DiscordUncertain):
            self.process(ledger(), [transaction()])
        self.process(notifier.load_state(), [transaction()])
        self.post.assert_called_once()

    def test_runner_death_after_reservation_does_not_resend(self):
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.process(ledger(), [transaction()])
        self.process(notifier.load_state(), [transaction()])
        self.post.assert_called_once()

    def test_failure_saving_before_send_blocks_http(self):
        with patch.object(notifier.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.process(ledger(), [transaction()])
        self.post.assert_not_called()

    def test_failure_saving_after_send_keeps_durable_reservation(self):
        real_persist = notifier.persist_state
        count = 0
        def persist(state):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("disk full")
            real_persist(state)
        with patch.object(notifier, "persist_state", side_effect=persist):
            with self.assertRaises(OSError):
                self.process(ledger(), [transaction()])
        self.process(notifier.load_state(), [transaction()])
        self.post.assert_called_once()

    def test_429_retries_only_definitive_rejections(self):
        self.post.side_effect = [response(429, retry_after=0), response()]
        self.assertEqual(self.process(ledger(), [transaction()]), 1)
        self.assertEqual(self.post.call_count, 2)

    def test_exhausted_429_is_not_marked_sent_and_unattempted_sales_remain_new(self):
        self.post.return_value = response(429, retry_after=0)
        with self.assertRaises(notifier.DiscordRejected):
            self.process(ledger(), [transaction("newer"), transaction("older")])
        self.assertEqual(notifier.load_state()[GROUP_ID]["tokens"], [])
        self.assertEqual(self.post.call_count, 3)
        self.post.return_value = response()
        self.assertEqual(self.process(notifier.load_state(), [transaction("newer"), transaction("older")]), 2)

    def test_definitive_rejection_can_retry_next_run(self):
        self.post.return_value = response(403)
        with self.assertRaises(notifier.DiscordRejected):
            self.process(ledger(), [transaction()])
        self.assertEqual(notifier.load_state()[GROUP_ID]["tokens"], [])
        self.post.return_value = response()
        self.assertEqual(self.process(notifier.load_state(), [transaction()]), 1)

    def test_old_tokens_are_not_evicted(self):
        state = ledger([f"old-{i}" for i in range(600)])
        self.process(state, [transaction()])
        self.process(notifier.load_state(), [transaction("old-599")])
        self.post.assert_called_once()

    def test_corrupt_missing_and_invalid_state_fail_closed(self):
        with self.assertRaises(FileNotFoundError):
            notifier.load_state()
        for text in ("broken", "[]", '{"852118640": {"tokens": "invalid", "seeded": true}}'):
            with self.subTest(text=text):
                self.path.write_text(text)
                with self.assertRaises(ValueError):
                    notifier.load_state()
        self.post.assert_not_called()


class GitCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        self.first = self.root / "first"
        self.second = self.root / "second"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(self.root, "clone", str(self.remote), str(self.first))
        self.configure(self.first)
        (self.first / "scripts").mkdir()
        (self.first / "scripts/last_seen.json").write_text(json.dumps(ledger()))
        self.git(self.first, "add", ".")
        self.git(self.first, "commit", "-m", "Initial ledger")
        self.git(self.first, "push", "origin", "main")
        self.git(self.root, "clone", str(self.remote), str(self.second))
        self.configure(self.second)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"PERSIST_STATE_TO_GIT": "1"}).start()
        patch.object(notifier.time, "sleep").start()
        self.post = patch.object(notifier.requests, "post", return_value=response()).start()

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def configure(self, repo):
        self.git(repo, "config", "user.name", "Test")
        self.git(repo, "config", "user.email", "test@example.invalid")

    def process(self, repo, state, txns):
        with patch.object(notifier, "STATE_FILE", str(repo / "scripts/last_seen.json")):
            return notifier.process_transactions(state, "Test", CONFIG, txns)

    def test_remote_reservation_is_visible_before_discord(self):
        def send(*args, **kwargs):
            remote_state = json.loads(self.git(self.remote, "show", "main:scripts/last_seen.json"))
            self.assertIn("purchase-1", remote_state[GROUP_ID]["tokens"])
            self.assertIn("purchase-1", remote_state[GROUP_ID]["delivery_issues"])
            return response()
        self.post.side_effect = send
        self.process(self.first, ledger(), [transaction()])
        self.post.assert_called_once()

    def test_stale_runner_cannot_send_already_claimed_sale(self):
        # Reproduces two queued runs starting from the same pre-sale snapshot.
        self.process(self.first, ledger(), [transaction()])
        with self.assertRaises(subprocess.CalledProcessError):
            self.process(self.second, ledger(), [transaction()])
        self.post.assert_called_once()

    def test_competing_claim_while_first_delivery_is_in_flight_is_rejected(self):
        def send(*args, **kwargs):
            with self.assertRaises(subprocess.CalledProcessError):
                self.process(self.second, ledger(), [transaction()])
            return response()
        self.post.side_effect = send
        self.process(self.first, ledger(), [transaction()])
        self.post.assert_called_once()

    def test_remote_push_failure_blocks_discord(self):
        self.git(self.first, "remote", "set-url", "origin", str(self.root / "missing.git"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.process(self.first, ledger(), [transaction()])
        self.post.assert_not_called()

    def test_restart_from_remote_skips_ambiguous_delivery(self):
        self.post.side_effect = requests.ReadTimeout()
        with self.assertRaises(notifier.DiscordUncertain):
            self.process(self.first, ledger(), [transaction()])
        self.git(self.second, "pull", "--ff-only", "origin", "main")
        state = json.loads((self.second / "scripts/last_seen.json").read_text())
        self.process(self.second, state, [transaction()])
        self.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
