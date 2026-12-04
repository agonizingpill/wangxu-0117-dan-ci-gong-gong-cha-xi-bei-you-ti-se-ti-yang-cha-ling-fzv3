"""Coverage for the limited post-revision remeasurement queue."""
from concurrent.futures import ThreadPoolExecutor

from runtime import storage
from runtime.errors import BusinessError
from tests import CupCase

DAY = "2026-12-04"


class RecheckCase(CupCase):
    def setUp(self):
        super().setUp()
        self.chart()  # GLAZE-PALE 升到 revision 2，四只旧版杯需要复测

    def quota(self, capacity=3):
        return self.call("recheck.quota",
                         {"family": "GLAZE-PALE", "work_day": DAY, "capacity": capacity})

    def dispatch(self, order, cup, shift="day", day=DAY):
        return self.call("recheck.dispatch",
                         {"order": order, "cup": cup, "shift": shift, "work_day": day}, "operator")

    def start(self, order):
        return self.call("recheck.start", {"order": order, "work_day": DAY}, "operator")

    def reading(self, order, mark, intake, *, chart="CHART-PALE-2", lightness=81, **extra):
        form = {"order": order, "physical_mark": mark, "chart_ref": chart,
                "lightness": lightness, "a_axis": .1, "b_axis": 4.0, "height_mm": 65,
                "finish": "matte", "intake_ref": intake, **extra}
        return self.call("recheck.submit", form, "operator")


class CalibrationTests(RecheckCase):
    def test_without_pairs_plan_recommends_calibration_and_issues_no_estimates(self):
        bias = self.call("recheck.bias", {"family": "GLAZE-PALE"})
        self.assertIsNone(bias["bias"])
        self.assertEqual(bias["calibration_cup"]["cup"], "CUP-ALPHA")
        plan = self.call("recheck.plan", {"family": "GLAZE-PALE"})
        self.assertFalse(any(item["estimated"] for item in plan["queue"]))
        self.assertTrue(all(item["best_fit"] is None for item in plan["queue"]))
        self.assertEqual(plan["calibration_cup"]["cup"], "CUP-ALPHA")

    def test_estimates_never_enter_the_checkout_candidate_pool(self):
        # 即便后来有了配对估值，match.rank 仍只认真实复测转正的杯。
        self.quota()
        self.dispatch("ORD-CAL", "CUP-ALPHA")
        self.start("ORD-CAL")
        self.reading("ORD-CAL", "MARK-ALPHA", "INT-CAL")
        plan = self.call("recheck.plan", {"family": "GLAZE-PALE"})
        self.assertTrue(plan["estimates_excluded_from_checkout_candidates"])
        ranked = self.rank("QUERY-RECHECK")
        self.assertEqual([row["cup"] for row in ranked["candidates"]], ["CUP-ALPHA"])
        self.assertEqual(ranked["exclusion_counts"]["obsolete_chart"], 3)

    def test_paired_bias_ranks_queue_by_fill_confidence(self):
        self.quota()
        self.dispatch("ORD-CAL", "CUP-ALPHA")
        self.start("ORD-CAL")
        # 校准杯新读数整体 L 轴 +1：配对偏差就是 lightness +1。
        self.reading("ORD-CAL", "MARK-ALPHA", "INT-CAL")
        bias = self.call("recheck.bias", {"family": "GLAZE-PALE"})["bias"]
        self.assertEqual(bias["paired_cups"], ["CUP-ALPHA"])
        self.assertEqual(bias["shift"]["lightness"], 1.0)
        plan = self.call("recheck.plan", {"family": "GLAZE-PALE"})
        queue = plan["queue"]
        # BETA 投影后正好落在空位色带内，排在最前；DARK 超色差排后。
        self.assertEqual(queue[0]["cup"], "CUP-BETA")
        self.assertTrue(queue[0]["best_fit"]["estimated_eligible"])
        dark = next(item for item in queue if item["cup"] == "CUP-DARK")
        self.assertFalse(dark["best_fit"]["estimated_eligible"])
        self.assertLess(dark["fill_confidence"], queue[0]["fill_confidence"])


class QuotaTests(RecheckCase):
    def test_two_shifts_share_one_daily_capacity(self):
        self.quota(capacity=2)
        self.dispatch("ORD-1", "CUP-ALPHA", "day")
        self.dispatch("ORD-2", "CUP-BETA", "night")
        self.dispatch("ORD-3", "CUP-DARK", "day")
        self.start("ORD-1")
        self.start("ORD-2")
        status = self.call("recheck.quota_status", {"family": "GLAZE-PALE", "work_day": DAY})
        self.assertEqual((status["capacity"], status["used"], status["remaining"]), (2, 2, 0))
        self.deny("recheck.start", {"order": "ORD-3", "work_day": DAY}, "quota_exhausted", "operator")

    def test_start_without_published_quota_is_rejected(self):
        self.dispatch("ORD-1", "CUP-ALPHA")
        self.deny("recheck.start", {"order": "ORD-1", "work_day": DAY}, "quota_missing", "operator")

    def test_same_cup_same_revision_dispatched_only_once_even_across_shifts(self):
        self.dispatch("ORD-1", "CUP-ALPHA", "day")
        self.deny("recheck.dispatch",
                  {"order": "ORD-2", "cup": "CUP-ALPHA", "shift": "night", "work_day": DAY},
                  "order_duplicate", "operator")

    def test_concurrent_starts_share_the_single_remaining_slot(self):
        self.quota(capacity=1)
        self.dispatch("ORD-1", "CUP-ALPHA", "day")
        self.dispatch("ORD-2", "CUP-BETA", "night")

        def begin(order):
            try:
                return self.start(order)["state"]
            except BusinessError as reject:
                return reject.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            observed = list(pool.map(begin, ("ORD-1", "ORD-2")))
        self.assertCountEqual(observed, ["started", "quota_exhausted"])
        status = self.call("recheck.quota_status", {"family": "GLAZE-PALE", "work_day": DAY})
        self.assertEqual(status["used"], 1)


class ChartRevisionTests(RecheckCase):
    def test_another_chart_withdraws_queued_but_keeps_started_orders_on_quota(self):
        self.quota()
        self.dispatch("ORD-QUEUED", "CUP-DARK", "day")
        self.dispatch("ORD-OPEN", "CUP-BETA", "night")
        self.start("ORD-OPEN")
        revised = self.call("stock.chart",
                            {"family": "GLAZE-PALE", "expected_revision": 2, "chart_ref": "CHART-PALE-3"})
        self.assertEqual(revised["withdrawn_recheck_orders"], 1)
        self.assertEqual(self.call("recheck.view", {"order": "ORD-QUEUED"})["state"], "withdrawn")
        opened = self.call("recheck.view", {"order": "ORD-OPEN"})
        self.assertEqual(opened["state"], "started")
        # 已开工的单照扣额度，撤下的排队单不扣。
        status = self.call("recheck.quota_status", {"family": "GLAZE-PALE", "work_day": DAY})
        self.assertEqual((status["used"], status["remaining"]), (1, 2))
        # 新卡之后不能再启动指向旧版的排队单。
        self.deny("recheck.start", {"order": "ORD-QUEUED", "work_day": DAY},
                  "order_not_queued", "operator")

    def test_late_old_revision_reading_archives_to_its_order_without_touching_stock(self):
        self.quota()
        self.dispatch("ORD-LATE", "CUP-BETA", "day")
        self.start("ORD-LATE")
        self.call("stock.chart",
                  {"family": "GLAZE-PALE", "expected_revision": 2, "chart_ref": "CHART-PALE-3"})
        outcome = self.reading("ORD-LATE", "MARK-BETA", "INT-LATE",
                               chart="CHART-PALE-2", lightness=82, a_axis=.4, b_axis=4.3, height_mm=67)
        self.assertEqual(outcome["stock_effect"], "archived_under_original_order")
        self.assertFalse(outcome["inventory_touched"])
        self.assertEqual(outcome["current_revision"], 3)
        # 新版库存没有被晚到的旧版记录覆盖。
        cup = self.call("stock.cup", {"cup": "CUP-BETA"})
        self.assertEqual(cup["glaze_revision"], 1)
        archived = self.call("recheck.view", {"order": "ORD-LATE"})
        self.assertEqual(archived["reading"]["chart_ref"], "CHART-PALE-2")
        self.assertEqual(archived["reading"]["intake_ref"], "INT-LATE")
        # 实物杯仍需按当前卡重新复测。
        self.assertTrue(cup["requires_recheck"])

    def test_submit_guards_marker_and_named_chart(self):
        self.quota()
        self.dispatch("ORD-1", "CUP-ALPHA")
        self.start("ORD-1")
        self.deny("recheck.submit",
                  {"order": "ORD-1", "physical_mark": "MARK-WRONG", "chart_ref": "CHART-PALE-2",
                   "lightness": 81, "a_axis": .1, "b_axis": 4.0, "height_mm": 65,
                   "finish": "matte", "intake_ref": "INT-BAD-MARK"},
                  "physical_mark", "operator")
        self.deny("recheck.submit",
                  {"order": "ORD-1", "physical_mark": "MARK-ALPHA", "chart_ref": "CHART-PALE-1",
                   "lightness": 81, "a_axis": .1, "b_axis": 4.0, "height_mm": 65,
                   "finish": "matte", "intake_ref": "INT-BAD-CHART"},
                  "glaze_obsolete", "operator")


class IdempotencyTests(RecheckCase):
    def test_resubmitted_reading_replays_original_record_without_double_work(self):
        self.quota()
        self.dispatch("ORD-1", "CUP-ALPHA")
        self.start("ORD-1")
        body = {"order": "ORD-1", "physical_mark": "MARK-ALPHA", "chart_ref": "CHART-PALE-2",
                "lightness": 81, "a_axis": .1, "b_axis": 4.0, "height_mm": 65,
                "finish": "matte", "intake_ref": "INT-ONCE"}
        first = self.call("recheck.submit", body, "operator", request_key="KEY-SUBMIT")
        before = storage.connect(self.path).execute("SELECT count(*) FROM service_events").fetchone()[0]
        replay = self.call("recheck.submit", body, "operator", request_key="KEY-SUBMIT")
        after = storage.connect(self.path).execute("SELECT count(*) FROM service_events").fetchone()[0]
        self.assertEqual(replay, first)
        self.assertEqual(before, after)  # 重试不重复记工
        view = self.call("recheck.view", {"order": "ORD-1"})
        self.assertEqual(view["reading"]["intake_ref"], "INT-ONCE")

    def test_dispatch_and_start_are_also_replay_safe(self):
        self.quota()
        dispatch_body = {"order": "ORD-1", "cup": "CUP-ALPHA", "shift": "day", "work_day": DAY}
        first = self.call("recheck.dispatch", dispatch_body, "operator", request_key="KEY-DISPATCH")
        again = self.call("recheck.dispatch", dispatch_body, "operator", request_key="KEY-DISPATCH")
        self.assertEqual(again, first)
        start_body = {"order": "ORD-1", "work_day": DAY}
        opened = self.call("recheck.start", start_body, "operator", request_key="KEY-START")
        replay = self.call("recheck.start", start_body, "operator", request_key="KEY-START")
        self.assertEqual(replay, opened)
        status = self.call("recheck.quota_status", {"family": "GLAZE-PALE", "work_day": DAY})
        self.assertEqual(status["used"], 1)
        orders = self.call("recheck.list", {"family": "GLAZE-PALE"})["orders"]
        self.assertEqual(len(orders), 1)
