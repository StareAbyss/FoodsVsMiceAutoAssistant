"""背包物品配额、数量核对和三次未减少防护；全部使用假窗口。"""

from contextlib import contextmanager
import json
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import numpy as np

from function.core.faa.faa_core import FAABase
from function.globals import g_resources
from function.scattered.bag_consumable_outcomes import BagConsumableOutcomes, OUTCOME_FILENAME, icon_digest
from function.scattered.bag_operations import (
    BagItem, _BagPage, _BagPages, _BagRow, _BagTemplates, _BagUseSession, _wait_bag_count, read_bag_item_count,
    _use_selected_bag_consumable, close_bag_reward_windows, use_bag_consumables, use_targeted_consumables,
)
from test.output_paths import get_test_output_dir


@contextmanager
def virtual_clock():
    """模拟背包轮询的单线程时钟，不引入强卡器运行时。"""
    clock, delays = [0.0], []

    def sleep(delay):
        delays.append(delay)
        clock[0] += delay

    with patch("function.scattered.bag_operations.time.monotonic", side_effect=lambda: clock[0]), \
            patch("function.scattered.bag_operations.time.sleep", side_effect=sleep):
        yield clock, delays


class BagDictionaryTests(unittest.TestCase):
    def setUp(self):
        self.faa = SimpleNamespace(handle=1, handle_360=2, player=1,
                                   action_bottom_menu=Mock(return_value=True), action_exit=Mock(), print_debug=Mock(),
                                   reload_game=Mock(return_value=(True, "")))
        self.templates = {name: np.full((26, 31, 4), index, np.uint8)
                          for index, name in enumerate(("A.png", "B.png", "C.png"))}
        resources = patch.dict(g_resources.RESOURCE_P, {
            "item": dict(self.templates, **{"物品-背包-使用.png": object(), "物品-背包-使用-被选中.png": object()}),
            "common": {"退出.png": object(), "退出_被选中.png": object()},
        })
        resources.start()
        self.addCleanup(resources.stop)
        self.dialog = Mock()

    def execute(self, items, *, stock=None, outcomes=None, scan_only=False, rewards=None, popup=False,
                cleanup_error=None):
        """运行真实计量及单次使用，只替换页面识别、数字读取、队列和时钟。"""
        names = tuple(items)
        stock = {name: 20 for name in names} if stock is None else dict(stock)
        self.stock = stock
        events = []

        def row():
            return _BagRow(88, tuple(BagItem(name, stock[name], False) if stock.get(name, 0) > 0
                                    else BagItem(None, 0, None, True) for name in names), b"page")

        def snapshot():
            events.append("scan")
            return (row(),)

        pages = SimpleNamespace(check=Mock(), scan=Mock(side_effect=snapshot),
                                iterate=lambda _scan: iter((_BagPage(88, 108, 413, (row(),)),)),
                                offset=0, first_phase=88, verify=Mock())
        self.scans, self.events = pages.scan, events
        self.finish = Mock()
        self.finish.reward.side_effect = cleanup_error or close_bag_reward_windows
        self.finish.attach_mock(self.faa.action_exit, "backpack")
        self.finish.attach_mock(self.dialog.emit, "dialog")
        points = {(490 + 49 * i, 112): name for i, name in enumerate(names)}
        outcome = iter(outcomes) if outcomes is not None else None
        submitted, selected = [], [None]
        reward_close = ((432, 178, 466, 208), (448, 192))
        reward_visible = False

        def click(**kwargs):
            nonlocal reward_visible
            point = (kwargs["x"], kwargs["y"])
            if point in points:
                selected[0] = points[point]
            elif point == (486, 116):
                name = selected[0]
                selected[0] = None
                submitted.append(name)
                events.append(name)
                if outcome is None or next(outcome):
                    stock[name] -= 1
                    for child, amount in (rewards or {}).get(name, {}).items():
                        stock[child] = stock.get(child, 0) + amount
                    reward_visible = popup
            elif point == reward_close[1]:
                reward_visible = False

        def count(_faa, point, _control=None, previous=None, **_kwargs):
            return stock[points[tuple(point)]]

        with patch("function.scattered.bag_operations.BagConsumableOutcomes") as outcomes, \
                patch("function.scattered.bag_operations._BagPages", return_value=pages), \
                patch("function.scattered.bag_operations._wait_bag_count", side_effect=count), \
                patch("function.scattered.bag_operations.sort_equipment_inventory", side_effect=lambda *_args: events.append("sort")), \
                patch("function.scattered.bag_operations._find_bag_use_button",
                      side_effect=lambda _image: (486, 116) if selected[0] else None), \
                patch("function.scattered.bag_operations.find_bag_reward_close",
                      side_effect=lambda *_args, **_kwargs: reward_close if reward_visible else None), \
                patch("function.scattered.bag_operations.close_bag_reward_windows", self.finish.reward), \
                patch("function.common.bg_img_screenshot.capture_image_png", return_value=np.zeros((596, 950, 4), np.uint8)), \
                patch("function.globals.thread_action_queue.T_ACTION_QUEUE_TIMER.add_click_to_queue", side_effect=click), \
                patch("function.globals.SIGNAL.PRINT_TO_UI", self.finish.log), \
                patch("function.globals.SIGNAL.DIALOG", self.dialog), virtual_clock():
            outcomes.return_value.get.return_value = {"single" if popup else "none"}
            result = FAABase.use_bag_consumables(self.faa, items=items, scan_only=scan_only)
        return result, submitted

    def test_A_three_B_six_in_one_session(self):
        result, submitted = self.execute({"A.png": 3, "B.png": 6})
        self.assertEqual(result, {"A.png": 3, "B.png": 6})
        self.assertEqual(submitted, ["A.png"] * 3 + ["B.png"] * 6)
        self.faa.action_bottom_menu.assert_called_once_with(mode="背包")
        self.faa.action_exit.assert_called_once_with(mode="普通红叉")

    def test_scan_uses_zero_dictionary_and_never_submits(self):
        result, submitted = self.execute({"A.png": 0, "B.png": 0}, stock={"A.png": 3, "B.png": 6}, scan_only=True)
        self.assertEqual((result, submitted), ({"A.png": 3, "B.png": 6}, []))

    def test_999_stops_at_empty_or_requested_limit(self):
        for stock in (2, 1200):
            with self.subTest(stock=stock):
                result, submitted = self.execute({"C.png": 999}, stock={"C.png": stock})
                self.assertEqual(result, {"C.png": min(stock, 999)})
                self.assertEqual(len(submitted), min(stock, 999))

    def test_three_failures_stop_all_items_and_emit_existing_dialog(self):
        result, submitted = self.execute({"A.png": 999, "B.png": 999}, outcomes=[False] * 6)
        self.assertEqual((result, submitted), ({"A.png": 0, "B.png": 0}, ["A.png"] * 6))
        self.faa.reload_game.assert_called_once()
        self.dialog.emit.assert_called_once_with(title="[1P] 物品使用已停止", text="背包满了，不再重试。")

    def test_rate_card_stale_quantity_never_replays_click(self):
        for name in ("物品-双暴卡.png", "物品-三暴卡.png"):
            for refreshed_count in (9, 10):
                with self.subTest(name=name, refreshed_count=refreshed_count):
                    self.faa.reload_game.reset_mock()
                    amount = {name: 10}
                    self.faa.reload_game.side_effect = lambda: (self.stock.update({name: refreshed_count}) or True, "")
                    with patch.dict(g_resources.RESOURCE_P["item"], {name: self.templates["A.png"]}):
                        result, clicks = self.execute({name: 1}, outcomes=[False], stock=amount)
                    self.assertEqual(clicks, [name])
                    self.assertEqual(result[name], 10 - refreshed_count)
                    self.faa.reload_game.assert_called_once()

    def test_failure_on_B_preserves_A_confirmed_usage(self):
        result, submitted = self.execute({"A.png": 1, "B.png": 6}, outcomes=[True, True] + [False] * 5)
        self.assertEqual(result, {"A.png": 1, "B.png": 1})
        self.assertEqual(submitted, ["A.png"] + ["B.png"] * 6)

    def test_success_resets_failure_streak(self):
        result, submitted = self.execute({"A.png": 999}, stock={"A.png": 3},
                                         outcomes=[False, False, True, False, False, True, True])
        self.assertEqual((result["A.png"], len(submitted)), (3, 7))
        self.faa.reload_game.assert_not_called()

    def test_invalid_dictionary_and_scan_quantities_do_not_open_bag(self):
        for items, scan in (({}, False), (["A.png"], False), ({"A.png": -1}, False),
                            ({"A.png": True}, False), ({"A.png": None}, False),
                            ({"A.png": 1}, True), ({"不存在.png": 1}, False)):
            with self.subTest(items=items), self.assertRaises(ValueError):
                use_bag_consumables(self.faa, items=items, scan_only=scan)
        self.faa.action_bottom_menu.assert_not_called()

    def test_zero_without_scan_does_not_open_bag(self):
        self.assertEqual(use_bag_consumables(self.faa, items={"A.png": 0}), {"A.png": 0})
        self.faa.action_bottom_menu.assert_not_called()

    def test_new_item_in_an_earlier_empty_cell_is_used_in_the_next_round(self):
        result, submitted = self.execute({"A.png": 999, "B.png": 999}, stock={"A.png": 0, "B.png": 1},
                                         rewards={"B.png": {"A.png": 1}})
        self.assertEqual(result, {"A.png": 1, "B.png": 1})
        self.assertEqual(submitted, ["B.png", "A.png"])
        self.assertEqual(self.events, ["sort", "scan", "B.png", "sort", "scan", "A.png", "sort", "scan"])

    def test_generated_item_cycles_stop_after_three_rounds(self):
        result, submitted = self.execute(
            {"C.png": 999, "B.png": 999, "A.png": 999}, stock={"A.png": 1, "B.png": 0, "C.png": 0},
            rewards={"A.png": {"B.png": 1}, "B.png": {"C.png": 1}, "C.png": {"A.png": 1}})
        self.assertEqual(submitted, ["A.png", "B.png", "C.png"])
        self.assertEqual(result, {"A.png": 1, "B.png": 1, "C.png": 1})
        self.assertEqual(self.scans.call_count, 3)

    def test_last_package_can_refill_its_slot_only_for_the_next_scan(self):
        for limit, used in ((999, 3), (2, 2)):
            with self.subTest(limit=limit):
                result, submitted = self.execute({"A.png": limit}, stock={"A.png": 1},
                                                 rewards={"A.png": {"A.png": 1}}, popup=True)
                self.assertEqual((result, submitted), ({"A.png": used}, ["A.png"] * used))
                self.assertEqual(self.events, ["sort", "scan", "A.png"] * used)
                self.dialog.emit.assert_not_called()

    def test_unchanged_last_item_without_reward_stops_after_one_attempt(self):
        result, submitted = self.execute({"A.png": 999}, stock={"A.png": 1}, outcomes=[False, False],
                                         cleanup_error=RuntimeError("奖励窗关闭失败"))
        self.assertEqual((result, submitted), ({"A.png": 0}, ["A.png"] * 2))
        self.assertEqual(self.events, ["sort", "scan", "A.png"] * 2)
        self.faa.reload_game.assert_called_once()
        self.faa.action_exit.assert_called_once_with(mode="普通红叉", raw_range=[896, 39, 938, 82])

    def test_rounds_do_not_reset_item_allowances(self):
        result, submitted = self.execute({"A.png": 1, "B.png": 2}, stock={"A.png": 1, "B.png": 1},
                                         rewards={"B.png": {"A.png": 2}})
        self.assertEqual((result, submitted), ({"A.png": 1, "B.png": 0}, ["A.png"]))
        self.assertEqual(self.scans.call_count, 3)

    def test_scan_only_is_one_round(self):
        self.execute({"A.png": 0}, stock={"A.png": 2}, scan_only=True)
        self.assertEqual(self.events, ["sort", "scan"])

    def test_later_stacks_of_the_same_item_remain_in_the_plan(self):
        first = BagItem("A.png", 1, True)
        second = BagItem("A.png", 4, True)
        rows = (_BagRow(88, (first,), b"first"), _BagRow(137, (second,), b"second"))
        pages = SimpleNamespace(check=Mock(), scan=Mock(return_value=rows), offset=0, first_phase=88,
                                verify=Mock(), iterate=lambda _scan: iter((_BagPage(88, 108, 413, rows),)))
        amounts = {(490, 112): 1, (490, 161): 4}
        consumed = []

        def use(faa, names, point, **kwargs):
            amounts[point] -= 1
            consumed.append(point)
            return "single" if point == (490, 112) else "multiple"

        pages.scan.side_effect = [rows, ()]
        aliases = dict.fromkeys(self.templates, self.templates["A.png"])
        with patch.dict(g_resources.RESOURCE_CP, {"背包_装备_需使用的": aliases}), \
                patch.dict(g_resources.RESOURCE_P["item"], aliases), \
                patch("function.scattered.bag_operations._BagTemplates", wraps=_BagTemplates) as templates, \
                patch("function.scattered.bag_operations._BagPages", return_value=pages), \
                patch("function.scattered.bag_operations._use_selected_bag_consumable", use), \
                patch("function.scattered.bag_operations._wait_bag_count",
                      side_effect=lambda faa, point, *args, **kwargs: amounts[point]), \
                patch("function.scattered.bag_operations.BagConsumableOutcomes"), \
                patch("function.scattered.bag_operations.sort_equipment_inventory"), virtual_clock():
            result = use_bag_consumables(self.faa)
        self.assertEqual(result, {"A.png": 5, "B.png": 0, "C.png": 0})
        self.assertEqual(list(templates.call_args.args[0]), ["A.png"])
        self.assertEqual(consumed, [(490, 112)] + [(490, 161)] * 4)


class BagRewardCloseTests(unittest.TestCase):
    def exercise(self, frames, window="gift", outcomes=(), preferred=None):
        """模拟使用菜单延迟退出及奖励关闭动画，执行真实单件处理。"""
        sequence = iter(frames)
        self.clicks = []
        self.capture = Mock(side_effect=lambda **_kwargs: next(sequence, frames[-1]))

        def match(**kwargs):
            frame, template = kwargs["source_img"], kwargs["template"]
            rect = [680, 188, 714, 218] if window == "gift" else [432, 178, 466, 208]
            if kwargs["source_range"] == rect:
                name = "退出_被选中.png" if frame == "hover" else "退出.png"
                if frame in ("reward", "hover", "error", "residual") and template is g_resources.RESOURCE_P["common"][name]:
                    return (0, None) if frame == "error" else (2, (16, 14))
            if frame in ("menu", "residual") and template is g_resources.RESOURCE_P["item"]["物品-背包-使用.png"]:
                return 2, (20, 30)
            return 1, None

        with patch("function.common.bg_img_match.match_p_in_w", side_effect=match), \
                patch("function.common.bg_img_screenshot.capture_image_png", self.capture), \
                patch("function.globals.thread_action_queue.T_ACTION_QUEUE_TIMER.add_click_to_queue",
                      side_effect=lambda **kwargs: self.clicks.append((kwargs["x"], kwargs["y"]))), virtual_clock() as (_, delays):
            self.delays = delays
            return _use_selected_bag_consumable(SimpleNamespace(handle=1, handle_360=2), ("A",), (490, 112),
                                                outcomes=outcomes, preferred=preferred)

    def test_delayed_reward_and_hover_close_wait_for_real_disappearance(self):
        for window, point in (("single", (448, 192)), ("gift", (696, 202))):
            for reward in ("reward", "hover"):
                with self.subTest(window=window, reward=reward):
                    self.assertEqual(self.exercise(["menu", "pending", "pending", reward, reward, reward, "closed"], window),
                                     "single" if window == "single" else "multiple")
                    self.assertEqual(self.clicks, [(490, 112), (486, 116), point])
                    self.assertEqual(self.capture.call_count, 7)

    def test_stuck_reward_stops_without_repeated_close_or_consumption(self):
        with self.assertRaisesRegex(RuntimeError, "2秒内未关闭"):
            self.exercise(["menu", "reward"])
        self.assertEqual(self.clicks, [(490, 112), (486, 116), (696, 202)])

    def test_no_reward_window_never_clicks_a_fixed_close_point(self):
        self.assertEqual(self.exercise(["menu", "closed"]), "none")
        self.assertEqual(self.clicks, [(490, 112), (486, 116)])
        self.assertAlmostEqual(sum(self.delays), 2.25)
        self.assertEqual(self.exercise(["menu", "closed"], outcomes={"none"}), "none")
        self.assertEqual(self.delays, [.2, .05])

    def test_expected_reward_timeout_defers_to_count_verification(self):
        self.assertEqual(self.exercise(["menu", "closed"], outcomes={"multiple"}), "none")
        self.assertAlmostEqual(sum(self.delays), 2.25)
        self.assertEqual(self.clicks, [(490, 112), (486, 116)])

    def test_learned_popup_type_still_accepts_the_other_verified_position(self):
        self.assertEqual(self.exercise(["menu", "reward", "closed"], window="single", outcomes={"multiple"}), "single")
        self.assertEqual(self.clicks, [(490, 112), (486, 116), (448, 192)])

    def test_new_stack_with_possible_popup_waits_even_if_no_popup_is_also_known(self):
        known = {"none", "multiple"}
        self.assertEqual(self.exercise(["menu", "closed"], outcomes=known), "none")
        self.assertAlmostEqual(sum(self.delays), 2.25)
        self.assertEqual(self.exercise(["menu", "closed"], outcomes=known, preferred="none"), "none")
        self.assertEqual(self.delays, [.2, .05])

    def test_recognition_error_does_not_count_as_closed(self):
        with self.assertRaisesRegex(RuntimeError, "奖励窗识别失败"):
            self.exercise(["menu", "error"])
        self.assertEqual(self.clicks, [(490, 112), (486, 116)])

    def test_residual_reward_blocks_consumption_even_when_use_button_is_visible(self):
        with self.assertRaisesRegex(RuntimeError, "使用前仍有奖励窗"):
            self.exercise(["residual"])
        self.assertEqual(self.clicks, [(490, 112)])


class BagOutcomeCacheTests(unittest.TestCase):
    def test_sha256_uses_actual_image_and_ignores_opaque_alpha_channel(self):
        image = np.full((44, 44, 4), 255, dtype=np.uint8)
        self.assertEqual(icon_digest(image), icon_digest(image[:, :, :3].copy()))
        changed = image.copy()
        changed[2, 5, 1] = 0
        self.assertNotEqual(icon_digest(image), icon_digest(changed))

    def test_preserves_three_lists_and_shares_learned_result_across_players(self):
        from function.globals.get_paths import PATHS

        with TemporaryDirectory(dir=get_test_output_dir("card_enhancer_runtime", "unit")) as folder, \
                patch.dict(PATHS, {"logs": folder}):
            seed = os.path.join(PATHS["root"], "resource", "template", OUTCOME_FILENAME)
            with open(seed, encoding="utf-8") as stream:
                expected = json.load(stream)
            first, second = BagConsumableOutcomes(), BagConsumableOutcomes()
            with open(first.path, encoding="utf-8") as stream:
                self.assertEqual(json.load(stream), expected)
            first.learn("1" * 64, "single")
            second.learn("2" * 64, "none")
            self.assertEqual(first.get("2" * 64), {"none"})
            self.assertEqual(second.get("1" * 64), {"single"})
            first.learn("1" * 64, "multiple")
            with open(first.path, encoding="utf-8") as stream:
                result = json.load(stream)
            self.assertIn("1" * 64, result["single"])
            self.assertIn("1" * 64, result["multiple"])
            self.assertIn("2" * 64, result["none"])
            with patch("function.scattered.bag_consumable_outcomes._CURRENT", {}):
                self.assertEqual(BagConsumableOutcomes().get("1" * 64), {"single", "multiple"})

    def test_failed_deduction_does_not_learn_a_scene(self):
        faa = SimpleNamespace(handle=1, handle_360=2)
        with patch("function.scattered.bag_operations.BagConsumableOutcomes") as cache, \
                patch("function.scattered.bag_operations._wait_bag_count", side_effect=[4, 4, 4, 3]), \
                patch("function.scattered.bag_operations._use_selected_bag_consumable", return_value="none"):
            cache.return_value.get.return_value = frozenset()
            session = _BagUseSession(faa, {"A": 2}, digests={"A": "1" * 64})
            self.assertEqual(session.use("A", (490, 112)), 4)
            cache.return_value.learn.assert_not_called()
            self.assertEqual(session.use("A", (490, 112)), 3)
            cache.return_value.learn.assert_called_once_with("1" * 64, "none")

    def test_confirmed_popup_is_preferred_only_for_the_current_stack(self):
        faa = SimpleNamespace(handle=1, handle_360=2)
        digest = "1" * 64
        known = frozenset({"single", "multiple"})
        with patch("function.scattered.bag_operations.BagConsumableOutcomes") as cache, \
                patch("function.scattered.bag_operations._wait_bag_count", side_effect=[3, 2, 2, 1, 2, 1]), \
                patch("function.scattered.bag_operations._use_selected_bag_consumable",
                      side_effect=["multiple", "multiple", "single"]) as use:
            cache.return_value.get.side_effect = [frozenset({"single"}), known, known]
            session = _BagUseSession(faa, {"A": 3}, digests={"A": digest})
            session.use("A", (490, 112))
            session.use("A", (490, 112))
            session.begin_stack()
            session.use("A", (539, 112))
        self.assertEqual([call.kwargs["preferred"] for call in use.call_args_list], [None, "multiple", None])
        cache.return_value.learn.assert_called_once_with(digest, "multiple")

    def test_expected_popup_absent_and_quantity_unchanged_stops_without_learning(self):
        faa = SimpleNamespace(handle=1, handle_360=2)
        with patch("function.scattered.bag_operations.BagConsumableOutcomes") as cache, \
                patch("function.scattered.bag_operations._wait_bag_count", side_effect=[4, 4]), \
                patch("function.scattered.bag_operations._use_selected_bag_consumable", return_value="none") as use:
            cache.return_value.get.return_value = {"single"}
            session = _BagUseSession(faa, {"A": 2}, digests={"A": "1" * 64})
            with self.assertRaisesRegex(RuntimeError, "未确认奖励窗或数量扣减"):
                session.use("A", (490, 112))
        use.assert_called_once()
        cache.return_value.learn.assert_not_called()

    def test_late_reward_finishes_last_item_without_reading_replacement_count(self):
        faa = SimpleNamespace(handle=1, handle_360=2)
        reward = ((680, 188, 714, 218), (696, 202))
        with patch("function.scattered.bag_operations.BagConsumableOutcomes") as cache, \
                patch("function.scattered.bag_operations._wait_bag_count", side_effect=[1, reward]) as count, \
                patch("function.scattered.bag_operations._use_selected_bag_consumable", return_value="none"), \
                patch("function.scattered.bag_operations.close_bag_reward_windows") as close:
            cache.return_value.get.return_value = {"none"}
            session = _BagUseSession(faa, {"A": 2}, templates=Mock(), digests={"A": "1" * 64})
            self.assertEqual(session.use("A", (490, 112)), 0)
        self.assertEqual(count.call_count, 2)
        close.assert_called_once_with(faa, None, reward=reward)
        cache.return_value.learn.assert_called_once_with("1" * 64, "multiple")
        self.assertEqual(session.used, {"A": 1})


class CountedBagRoundsTests(unittest.TestCase):
    def test_callback_reader_finds_new_earlier_item_after_resorting(self):
        faa = SimpleNamespace(action_bottom_menu=Mock(return_value=True), action_exit=Mock())
        stock = {"A": 0, "B": 1}
        reader = Mock(side_effect=lambda _faa: tuple(BagItem(name, count, True) for name, count in stock.items()))
        sorter = Mock()
        consumed = []

        def locate(_faa, names):
            return (490 if names[0] == "A" else 539, 112) if stock[names[0]] else None

        def use(session, name, _point):
            consumed.append(name)
            stock[name] -= 1
            if name == "B":
                stock["A"] += 1
            session.used[name] += 1
            session.submitted += 1
            return stock[name]

        with patch("function.scattered.bag_operations._BagUseSession.use", use):
            result = use_targeted_consumables(faa, {"A": 1, "B": 1}, inventory_reader=reader,
                                              inventory_sorter=sorter, item_locator=locate, use_checker=Mock())
        self.assertEqual(consumed, ["B", "A"])
        self.assertEqual(result.completed, 2)
        self.assertEqual(sorter.call_count, 2)
        self.assertEqual(reader.call_count, 3)

    def test_callback_unknown_quantity_is_not_treated_as_absent(self):
        faa = SimpleNamespace(action_bottom_menu=Mock(return_value=True))
        locate = Mock()
        with self.assertRaisesRegex(RuntimeError, "数量未知"):
            use_targeted_consumables(faa, {"A": 1}, inventory_reader=Mock(return_value=(BagItem("A", None, True),)),
                                     inventory_sorter=Mock(), item_locator=locate, use_checker=Mock())
        locate.assert_not_called()


class BagQuantityTests(unittest.TestCase):
    def test_drop_rate_originals_match_with_or_without_backpack_binding_and_quantity(self):
        from function.common.image_processing.overlay_images import overlay_images

        resources = g_resources.RESOURCE_P["item"]
        names = ("物品-双暴卡.png", "物品-三暴卡.png")
        matcher = _BagTemplates({name: resources[name] for name in names})
        background = np.full((44, 44, 4), [61, 38, 20, 255], dtype=np.uint8)
        for name in names:
            for bound in (False, True):
                with self.subTest(name=name, bound=bound):
                    icon = overlay_images(background, resources[name])
                    if bound:
                        icon = overlay_images(icon, resources["物品-绑定角标-背包.png"])
                    icon[36:42, 36:43, :3] = 255
                    cell = np.zeros((49, 49, 4), dtype=np.uint8)
                    cell[1:45, 1:45] = icon
                    self.assertEqual([target for target in names if matcher.matches(cell, target)], [name])

    def test_last_item_replaced_by_another_one_is_not_retried_or_used(self):
        original = np.ones((596, 950, 3), np.uint8)
        replacement = np.full_like(original, 2)
        current = [original]
        templates = SimpleNamespace(entries={"A": 1, "B": 2})
        templates.matches = lambda block, name: np.all(block == templates.entries[name])
        session = _BagUseSession(SimpleNamespace(handle=1, handle_360=2), {"A": 2}, templates=templates)

        with patch("function.common.bg_img_screenshot.capture_image_png", side_effect=lambda **_kwargs: current[0]), \
                patch("function.scattered.bag_operations.find_bag_reward_close", return_value=None), \
                patch("function.scattered.bag_operations._find_bag_use_button", return_value=None), \
                patch("function.scattered.bag_operations._use_selected_bag_consumable",
                      side_effect=lambda *_args, **_kwargs: current.__setitem__(0, replacement)) as consume, virtual_clock():
            self.assertEqual(session.use("A", (490, 112)), 0)
            self.assertEqual(session.used, {"A": 1})
            self.assertEqual(session.failures, {"A": 0})
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                session.use("A", (490, 112))
        consume.assert_called_once()

    def test_stable_unknown_replacement_is_not_counted_as_exhausted(self):
        image = np.full((596, 950, 3), 2, np.uint8)
        templates = SimpleNamespace(matches=Mock(return_value=False), entries={"A": 1})
        with patch("function.scattered.bag_operations._capture_bag", return_value=image), \
                patch("function.scattered.bag_operations.find_bag_reward_close", return_value=None), \
                patch("function.scattered.bag_operations._find_bag_use_button", return_value=None), virtual_clock():
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                _wait_bag_count(SimpleNamespace(), (490, 112), previous=1, templates=templates, name="A")

    def test_full_memory_scan_stops_at_real_empty_tail_but_keeps_unknown_cells(self):
        unknown = BagItem(None, None, None)
        empty = BagItem(None, 0, None, True)
        rows = (_BagRow(88, (unknown,) * 9, b"unknown"),
                _BagRow(137, (BagItem("A", 4, True),) + (empty,) * 8, b"tail"))
        scanner = _BagPages(SimpleNamespace(handle=1), {})
        scanner.wait = Mock(return_value=_BagPage(88, 108, 200, rows))
        with patch("function.globals.thread_action_queue.T_ACTION_QUEUE_TIMER.add_click_to_queue") as click:
            memory = scanner.scan()
        self.assertEqual(len(memory), 2)
        self.assertFalse(memory[0].cells[0].empty)
        self.assertEqual(memory[1].cells[0].count, 4)
        click.assert_not_called()

    def test_scan_refuses_occupied_cells_after_a_sorted_empty_cell(self):
        empty, occupied = BagItem(None, 0, None, True), BagItem(None, None, None)
        scanner = _BagPages(SimpleNamespace(handle=1), {})
        scanner.wait = Mock(return_value=_BagPage(88, 108, 413, (
            _BagRow(88, (empty, occupied) + (empty,) * 7, b"invalid"),)))
        with self.assertRaisesRegex(RuntimeError, "空格后仍有物品"):
            scanner.scan()

    def test_template_matching_checks_every_cell_using_template_sized_crops(self):
        images = {"A": np.zeros((44, 44, 4), np.uint8)}
        matcher = _BagTemplates(images)
        block = np.zeros((49, 49, 3), np.uint8)
        with patch("function.common.bg_img_match.match_p_in_w", return_value=(2, (0, 0))) as match:
            self.assertTrue(matcher.matches(block, "A"))
            self.assertTrue(matcher.matches(block, "A"))
        self.assertEqual(match.call_count, 2)
        for call in match.call_args_list:
            self.assertEqual(call.kwargs["source_img"].shape[:2], call.kwargs["template"].shape[:2])

    def test_small_template_calibrates_within_one_cell_then_uses_the_same_crop(self):
        image = np.zeros((26, 31, 4), np.uint8)
        matcher = _BagTemplates({"A": image})
        block = np.zeros((49, 49, 3), np.uint8)
        with patch("function.common.bg_img_match.match_p_in_w", side_effect=[(1, None), (2, (7, 5)), (2, (0, 0))]) as match:
            self.assertTrue(matcher.matches(block, "A"))
            self.assertTrue(matcher.matches(block, "A"))
        self.assertEqual(matcher.origins["A"], (7, 5))
        self.assertEqual([call.kwargs["source_img"].shape[:2] for call in match.call_args_list],
                         [(26, 31), (49, 49), (26, 31)])

    def test_numbers_include_red_outline_and_32767(self):
        for number in (1, 2, 14, 110, 1274, 32767, 99999):
            for color in ([72, 35, 13], [0, 0, 255]):
                image = np.zeros((596, 950, 3), np.uint8)
                left = 40 - (len(str(number)) - 1) * 7
                image[122:132, 466 + left - 1:513] = color
                for place, digit in enumerate(reversed(str(number))):
                    x = 466 + 40 - place * 7
                    mask = np.all(g_resources.RESOURCE_P["number"][f"{digit}.png"][:, :, :3] >= 250, axis=2)
                    image[123:131, x:x + 6][mask] = 255
                with self.subTest(number=number, color=color):
                    self.assertEqual(read_bag_item_count(image, (490, 112)), number)

    def test_empty_is_zero_corruption_is_unknown(self):
        image = np.zeros((596, 950, 3), np.uint8)
        image[98:121, 476:499] = [99, 66, 26]
        self.assertEqual(read_bag_item_count(image, (490, 112)), 0)
        image[110, 480] = [1, 2, 3]
        image[122:132, 505:513] = [72, 35, 13]
        self.assertIsNone(read_bag_item_count(image, (490, 112)))

    def test_unreadable_count_never_becomes_full_bag_failure(self):
        with patch("function.common.bg_img_screenshot.capture_image_png"), \
                patch("function.scattered.bag_operations.find_bag_reward_close", return_value=None), \
                patch("function.scattered.bag_operations._find_bag_use_button", return_value=None), \
                patch("function.scattered.bag_operations.read_bag_item_count", return_value=None), \
                patch("function.globals.SIGNAL.DIALOG", Mock()) as dialog, virtual_clock():
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                _wait_bag_count(SimpleNamespace(handle=1, handle_360=2), (490, 112), previous=20)
        dialog.emit.assert_not_called()

    def test_overlapping_pages_count_absolute_rows_once(self):
        def page(first, top):
            rows = tuple(_BagRow(88 + i * 49, (BagItem("A", first + i + 1, True),), bytes([first + i])) for i in range(7))
            return _BagPage(88, top, top + 92, rows)

        scanner = _BagPages(SimpleNamespace(), {})
        scanner.first_phase = 88
        first, second = page(0, 108), page(3, 147)
        scanner.merge(first)
        delta = scanner.advance(first, second)
        self.assertEqual(delta, 147)
        scanner.offset += delta
        scanner.merge(second)
        self.assertEqual(sum(row.cells[0].count for row in scanner.rows.values()), 55)


class DoubleCardScheduleTests(unittest.TestCase):
    def test_workdays_delegate_with_dictionary(self):
        for weekday in range(5):
            faa = SimpleNamespace(use_bag_consumables=Mock())
            with self.subTest(weekday=weekday), patch("function.core.faa.faa_core.datetime") as clock:
                clock.now.return_value.weekday.return_value = weekday
                FAABase.use_items_double_card(faa, 3)
            self.assertEqual(str(clock.now.call_args.args[0]), "Asia/Shanghai")
            faa.use_bag_consumables.assert_called_once_with(items={"物品-双暴卡.png": 3})

    def test_three_times_uses_only_the_three_times_drop_rate_card(self):
        faa = SimpleNamespace(use_bag_consumables=Mock())
        with patch("function.core.faa.faa_core.datetime") as clock:
            clock.now.return_value.weekday.return_value = 0
            FAABase.use_items_double_card(faa, max_times=2, multiplier=3)
        faa.use_bag_consumables.assert_called_once_with(items={"物品-三暴卡.png": 2})

    def test_weekends_skip(self):
        for weekday in (5, 6):
            for multiplier in (2, 3):
                faa = SimpleNamespace(use_bag_consumables=Mock())
                with self.subTest(weekday=weekday, multiplier=multiplier), \
                        patch("function.core.faa.faa_core.datetime") as clock, \
                        patch("function.globals.SIGNAL.PRINT_TO_UI", SimpleNamespace(emit=Mock())):
                    clock.now.return_value.weekday.return_value = weekday
                    FAABase.use_items_double_card(faa, 3, multiplier=multiplier)
                faa.use_bag_consumables.assert_not_called()


class BagTaskEntryTests(unittest.TestCase):
    def test_selected_players_use_consumables_and_report_confirmed_total(self):
        from function.core import todo

        used = {1: {"A.png": 2, "B.png": 3}, 2: {}}
        for players in ([1], [2], [1, 2]):
            with self.subTest(players=players):
                task = SimpleNamespace(
                    check_player=Mock(return_value=players), model_start_print=Mock(), model_end_print=Mock(),
                    faa_dict={pid: SimpleNamespace(use_bag_consumables=Mock(return_value=used[pid])) for pid in used},
                )
                with patch.object(todo, "sleep"), patch("function.globals.SIGNAL.PRINT_TO_UI", Mock()) as output:
                    todo.ThreadTodo.batch_use_bag_consumables(task, player=players)
                for pid in (1, 2):
                    self.assertEqual(task.faa_dict[pid].use_bag_consumables.call_count, int(pid in players))
                self.assertCountEqual(output.emit.call_args_list, [
                    call(text=f"[使用绑定消耗品] [{pid}P] 本次运行总计使用了{sum(used[pid].values())}个物品")
                    for pid in players
                ])
                task.model_end_print.assert_called_once_with(text="使用绑定消耗品")


if __name__ == "__main__":
    unittest.main()
