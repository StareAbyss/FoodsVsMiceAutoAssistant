"""周期整局刷新；自包含假窗口回归，不操作真实游戏或读取凭据。"""
import json
import os
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from function.globals.get_paths import PATHS
from function.card_enhancer.runtime.b_runner import BRunner, GAME_REFRESH_INTERVAL
from function.card_enhancer.runtime.b_planner import CraftAction, EnhanceAction, StopAction
from function.card_enhancer.runtime.card_packs import PackAction
from function.card_enhancer.runtime.inventory_cache import InventoryCache
from function.card_enhancer.runtime.models import (
    ButtonKind, CardInfo, CellKind, InventoryRow, ItemInfo, PageKind, PopupKind,
    ProductionState, RecognitionError, RecoveryFailed, RuntimeStopped, SubmissionTimedOut,
)
from function.card_enhancer.runtime.policy import SelectedCard, choose_item, validate_enhancement
from function.card_enhancer.runtime.rules import CraftRule
from function.card_enhancer.runtime.run_control import RunControl
from function.card_enhancer.runtime.runtime import SynthesisRuntime
from function.card_enhancer.runtime.vision import SPICE_LEVELS



EMPTY_CARD = CardInfo(CellKind.EMPTY)

EMPTY_ITEM = ItemInfo(None, None, None, True)

RULES = {"瓜皮护罩": CraftRule("瓜皮护罩", "瓜皮护罩配方", "good"),
         "巧克力面包": CraftRule("巧克力面包", "巧克力面包配方", "good"),
         "冰冻小笼包": CraftRule("冰冻小笼包", "冰冻小笼包配方", "medium"),
         "老鼠夹子": CraftRule("老鼠夹子", "老鼠夹子配方", "bad")}

def make_plan():
    """只读取固定默认模板，与用户正在编辑的方案无关。"""
    with open(os.path.join(PATHS["card_enhancer_resources"], "!默认.json"), encoding="utf-8") as file:
        return json.load(file)

def rows_for(cards):
    """保留空位和连续行；不能只列出可用卡冒充完整背包。"""
    values = list(cards)
    values += [EMPTY_CARD] * ((7 - len(values) % 7) % 7)
    return tuple(InventoryRow(index // 7, tuple(values[index:index + 7]), str(index)) for index in range(0, len(values), 7))


def plan_for(cap=3, count=1, policy="bound_only"):
    plan = make_plan()
    plan.update(enhancement_limit=cap, max_result_count=count, binding_policy=policy, use_card_packs=False)
    return plan

def card(name="瓜皮护罩", star=0, bound=True):
    return CardInfo(CellKind.CARD, name + "-0", star, bound)

def recipe_rows(names=("瓜皮护罩", "巧克力面包"), count=30, bound=False):
    return (InventoryRow(0, tuple(ItemInfo(RULES[name].recipe_name, count, bound) for name in names), "recipes"),)


class FakeTransport:
    def __init__(self):
        self.clicks = []

    def capture(self):
        return np.zeros((596, 950, 3), dtype=np.uint8)

    def click(self, x, y):
        self.clicks.append((x, y))

class FakeVision:
    def insurance_unchecked(self, image):
        return True

    def __init__(self, popup=PopupKind.NONE):
        self.popup = popup
        card = CardInfo(CellKind.CARD, "海盐粉-0", 1, True, 1.0)
        self.slots = (card, card, CardInfo(CellKind.EMPTY), CardInfo(CellKind.EMPTY))

    def detect_popup(self, image):
        return self.popup

    def detect_page(self, image):
        return PageKind.ENHANCE

    def recognize_slots(self, image):
        return self.slots

    def recognize_item_slot(self, image, mode):
        return ItemInfo(None, None, None, True)

    def detect_button(self, image, page):
        return ButtonKind.READY


ENHANCE = EnhanceAction((SelectedCard(0, 0, card()), SelectedCard(0, 1, card("老鼠夹子"))))

CRAFT = CraftAction("瓜皮护罩", 1, 7)

STOP = StopAction("测试结束")

class ReplayRuntime:
    """只复现执行器所需的已确认返回值，卡片消耗/排序由其他库存测试独立验证。"""

    def __init__(self):
        self.stop_event = threading.Event()
        self.rows = rows_for([card(), card("老鼠夹子")] + [EMPTY_CARD] * 12)
        self.inventory_cache = None
        self.trace = []
        self.success = False
        self.after_enhance = lambda: None
        self.reentry_error = None

    def prepare_house_for_run(self):
        self.trace.append("startup")
        return True

    def read_slots(self):
        return (EMPTY_CARD,) * 4

    def select_clover(self, *_args):
        pass

    def clear_production_slots(self):
        pass

    def scan_cards(self, **_kwargs):
        self.trace.append("scan_cards")
        return self.rows

    def scan_recipes(self, **_kwargs):
        self.trace.append("scan_recipes")
        return ()

    def scan_spices(self):
        self.trace.append("scan_spices")
        return ()

    def scan_clovers(self):
        self.trace.append("scan_clovers")
        return ()

    def initialize_inventory_cache(self, *_args):
        self.inventory_cache = object()

    def enhance_once(self, *_args):
        self.trace.append("enhance")
        self.after_enhance()
        return SimpleNamespace(success=self.success, after_main=card(star=int(self.success)),
                               inventory_after=self.rows, clovers_after=(), warnings=())

    def reopen_house_before_crafting(self, _policy):
        self.run_control.check()
        self.trace.append("reopen")
        if self.reentry_error is not None:
            raise self.reentry_error

    def craft_batch(self, rule, star, requested, *_args):
        self.trace.append(("craft", rule.name, star, requested))
        return SimpleNamespace(actual=1, attempted=requested, inventory_after=self.rows,
                               recipes_after=(), spices_after=(), warnings=())

class ReplayPlanner:
    """事先安排若干现成强化、制卡和停止，核对执行器没有额外规划或清除需求。"""

    def __init__(self, plan, actions):
        self.plan = plan
        self.actions = iter(actions)
        self.current_main = "瓜皮护罩"
        self.target_count = 0
        self.blocked_recipes = {"巧克力面包"}
        self.pending = [CraftAction("巧克力面包", 2, 5)]

    def check_target_inventory(self, _rows):
        return None

    def progress_text(self):
        return "测试库存进度"

    def next_action(self, *_args):
        return next(self.actions)

    def note_craft(self, _name):
        pass


class RoundWindow(SynthesisRuntime):
    """仅模拟制作反馈；执行真实craft_round，并通过最终扫描故意返回少产等实物差异。"""

    def __init__(self, cards=(), capacity=70, recipes=None, spices=None):
        super().__init__(FakeTransport(), FakeVision(), run_control=RunControl())
        self.values, self.capacity = list(cards), capacity
        rows = rows_for(self.values + [EMPTY_CARD] * (capacity - len(cards)))
        recipes = recipe_rows(count=100) if recipes is None else recipes
        spices = tuple(ItemInfo(name, 1000, False) for name in SPICE_LEVELS) if spices is None else spices
        self.initialize_inventory_cache(rows, recipes, spices, ())
        self.goto_page, self.clear_production_slots, self._publish_inventory_cache = Mock(), Mock(), Mock()
        self.read_slots, self.read_clover = Mock(return_value=(EMPTY_CARD,) * 4), Mock(return_value=EMPTY_ITEM)
        self.scans, self.submissions = 0, []
        self.shortage_at = {}
        self.actual_limits = {}
        self.group_attempts = {}
        self.stop_after = None
        self.unknown_after = None
        self.extra_card = None

    def select_recipe(self, name, policy, recipes):
        """测试只读取传入的本轮预算，检查上一档确认后的余量是否传给下一档。"""
        recipe = next(item for row in recipes for item in row.cells if item.name == name and item.count > 0)
        self._selected_recipe, self._recipe_confirmed = (559, 90, recipe), 0

    def select_spice(self, star, policy):
        if star:
            name = next(name for name, level in SPICE_LEVELS.items() if level == star)
            budget = self._craft_resource_cache or self.inventory_cache
            spice = choose_item(budget.spices, name, policy, "spice", 5)
            self._selected_bar_item = ("spice", 33, spice)

    def _wait_production_ready(self, rule, star, policy, **_kwargs):
        disabled = self.shortage_at.get((rule.name, star)) == 0
        return ProductionState(self._selected_recipe[2], self._selected_bar_item[2] if star else EMPTY_ITEM, (EMPTY_ITEM,) * 3,
                               ButtonKind.DISABLED if disabled else ButtonKind.READY)

    def _submit_production_once(self, rule, star, policy, **_kwargs):
        """每次先走真实中止锁，再模拟单次结果确认，不向Windows发送鼠标消息。"""
        self._commit_click(285, 422)
        key = (rule.name, star)
        number = self.group_attempts.get(key, 0) + 1
        self.group_attempts[key] = number
        self.submissions.append(key)
        if self.unknown_after == len(self.submissions):
            self.stop_event.set()
            raise RuntimeStopped("模拟提交后结果未知")
        self._recipe_confirmed += 1
        if number <= self.actual_limits.get(key, 1000):
            bound = self._selected_recipe[2].bound or (star > 0 and self._selected_bar_item[2].bound)
            self.values.append(card(rule.name, star, bool(bound)))
        if self.stop_after == len(self.submissions):
            self.run_control.request_stop()
        disabled = self.shortage_at.get(key) == number
        return ProductionState(self._selected_recipe[2], self._selected_bar_item[2] if star else EMPTY_ITEM, (EMPTY_ITEM,) * 3,
                               ButtonKind.DISABLED if disabled else ButtonKind.READY)

    def scan_cards(self, **_kwargs):
        self.scans += 1
        values = self.values + ([self.extra_card] if self.extra_card is not None else [])
        if len(values) > self.capacity:
            raise AssertionError("模拟背包爆仓")
        return rows_for(values + [EMPTY_CARD] * (self.capacity - len(values)))


class RetainedWindow:
    """模拟强化槽的确认结果。"""
    def place_card(self, row, column, slot, expected, following_rows=()):
        self.placements.append((row, column, slot))
        values = list(self.slots)
        values[slot] = expected
        self.slots = tuple(values)

    def submit_checked_enhancement(self, *args, **kwargs):
        main = self.slots[0]
        check = validate_enhancement(args[0], args[1], args[2], self.slots, EMPTY_ITEM, args[3], args[4])
        after = replace(main, star=main.star + 1 if self.success else main.star - (main.star >= 6), bound=check.expected_bound)
        self._retained_main = None
        self._enhancement_submitted = True
        self.slots = (after, EMPTY_CARD, EMPTY_CARD, EMPTY_CARD)
        return self.slots

    def take_back_cards(self, confirmed_result=None):
        if confirmed_result is not None and self.slots[0] != confirmed_result[0]:
            raise RecognitionError("模拟主卡与已确认结果不同")
        self.returns.append(self.slots[0])
        self.slots = (EMPTY_CARD,) * 4
        self._retained_main = None


class LoopWindow(RoundWindow):
    """用真实BRunner、真实多档执行和真实主卡准备验证整个循环的接口连接。"""

    def __init__(self, cards=(), capacity=70):
        super().__init__(cards, capacity)
        self.slots = (EMPTY_CARD,) * 4
        self.success, self.placements, self.returns = True, [], []
        self.read_slots = lambda: self.slots
        self.vision.recognize_slots = lambda _image: self.slots
        self.select_clover = Mock()
        self.result_count = 0
        self.stop_on_result = None
        self.unknown_on_result = None
        self._publish_inventory_cache = self.publish

    def prepare_house_for_run(self):
        return False

    def scan_recipes(self, **_kwargs):
        return self.inventory_cache.recipes

    def scan_spices(self):
        return self.inventory_cache.spices

    def scan_clovers(self):
        return self.inventory_cache.clovers

    def publish(self, **_kwargs):
        self.values = [value for row in self.inventory_cache.cards for value in row.cells if value.kind == CellKind.CARD]

    place_card = RetainedWindow.place_card
    take_back_cards = RetainedWindow.take_back_cards

    def submit_checked_enhancement(self, *args, **kwargs):
        self._retained_main = None
        self._commit_click(285, 436)
        self._enhancement_submitted = True
        self.result_count += 1
        if self.result_count == self.unknown_on_result:
            self.stop_event.set()
            raise RuntimeStopped("模拟本次强化提交后结果未知")
        result = RetainedWindow.submit_checked_enhancement(self, *args, **kwargs)
        if self.result_count == self.stop_on_result:
            self.run_control.request_stop()
        return result


class RecoveringWindow(LoopWindow):
    """真实B循环与恢复入口；物理库存独立于旧账本，模拟服务器已处理但画面卡住。"""

    def __init__(self, cards=()):
        super().__init__(cards)
        cache = self.inventory_cache
        self.physical = InventoryCache(cache.cards, cache.recipes, cache.spices, cache.clovers)
        self.refreshes = 0
        self.prepared_runs = 0
        self.item_scans = [0, 0, 0]
        self.craft_timeout_at = None
        self.enhance_timeouts = 0
        self.apply_unknown_enhancement = False
        self.stop_on_timeout = False
        self.stop_on_refresh = False
        self.fail_refresh = False
        self.enhance_submissions = 0
        self.transport.recover_game = self.refresh

    def prepare_house_for_run(self):
        self.prepared_runs += 1
        return False

    def scan_recipes(self, **_kwargs):
        self.item_scans[0] += 1
        return self.physical.recipes

    def scan_spices(self):
        self.item_scans[1] += 1
        return self.physical.spices

    def scan_clovers(self):
        self.item_scans[2] += 1
        return self.physical.clovers

    def publish(self, **kwargs):
        super().publish(**kwargs)
        cache = self.inventory_cache
        self.physical = InventoryCache(cache.cards, cache.recipes, cache.spices, cache.clovers)

    def _submit_production_once(self, rule, star, policy, **kwargs):
        state = super()._submit_production_once(rule, star, policy, **kwargs)
        recipe = next(item for row in self.physical.recipes for item in row.cells if item.name == rule.recipe_name)
        spice = next(item for item in self.physical.spices if item.name == self._selected_bar_item[2].name) if star else None
        self.physical.crafted(rows_for(self.values + [EMPTY_CARD] * (self.capacity - len(self.values))), recipe, spice, 1)
        if len(self.submissions) == self.craft_timeout_at:
            if self.stop_on_timeout:
                self.run_control.request_stop()
            raise SubmissionTimedOut("制作", 10)
        return state

    def submit_checked_enhancement(self, *args, **kwargs):
        self.enhance_submissions += 1
        if self.enhance_timeouts:
            self.enhance_timeouts -= 1
            self._retained_main = None
            self._commit_click(285, 436)
            self._enhancement_submitted = True
            self._last_enhancement_check = validate_enhancement(args[0], args[1], args[2], self.slots,
                                                               EMPTY_ITEM, args[3], args[4])
            if self.apply_unknown_enhancement:
                after = replace(self.slots[0], star=self.slots[0].star + 1,
                                bound=self._last_enhancement_check.expected_bound)
                self.physical.enhanced(args[2], after, None)
                self.values = [value for row in self.physical.cards for value in row.cells if value.precise_name]
            if self.stop_on_timeout:
                self.run_control.request_stop()
            raise SubmissionTimedOut("强化", 10)
        return super().submit_checked_enhancement(*args, **kwargs)

    def refresh(self, control, report):
        if self.inventory_cache is not None or self._retained_main is not None or self._craft_resource_cache is not None:
            raise AssertionError("刷新前旧账本、主卡凭据和制作预算未作废")
        self.refreshes += 1
        if self.fail_refresh:
            raise RuntimeStopped("模拟FAA刷新失败")
        if self.stop_on_refresh:
            control.request_stop()
            control.check()
        self.slots = (EMPTY_CARD,) * 4


class RefreshWindow(ReplayRuntime):
    """记录两种刷新及重扫；第二次规划必须重新决定，不沿用旧动作。"""

    def __init__(self):
        super().__init__()
        self.refresh_error = None
        self.cancel_on_refresh = False
        self.retained = False
        self.goto_page = Mock()
        self.take_back_cards = Mock()

    def enhance_once(self, *args):
        result = super().enhance_once(*args)
        self.retained = True
        return result

    def release_retained_main(self):
        if self.retained:
            self.trace.append("return_main")
            self.retained = False

    def refresh_after_settlement(self, _report):
        assert not self.retained
        self.trace.append("refresh")
        self.inventory_cache = None
        if self.cancel_on_refresh:
            self.run_control.request_stop()
            self.run_control.check()
        if self.refresh_error is not None:
            raise self.refresh_error

    def recover_after_timeout(self, _error, _report):
        self.trace.append("timeout_refresh")
        self.inventory_cache = None
        self.retained = False

    def open_pack_batch(self, _action, _policy):
        self.trace.append("pack")
        self.retained = False
        return SimpleNamespace(actual=1, inventory_after=self.rows, packs_after=(), rewards=None)

class RefreshPlanner(ReplayPlanner):
    def __init__(self, plan, actions):
        super().__init__(plan, actions)
        self.packs, self.empty_pack_stars = (), set()
        self.observe_enhancement = Mock()

    def check_pack_inventory(self):
        return None

    def observe_pack_round(self, *_args):
        pass

class PeriodicRefreshTests(unittest.TestCase):
    def runner(self, actions, *, runtime=None, recorder=None, uploads=None):
        runtime = runtime or RefreshWindow()
        control = RunControl()
        messages = []
        factory = lambda plan, _rules, _log: RefreshPlanner(plan, actions)
        runner = BRunner(runtime, plan_for(), RULES, control, messages.append, recorder,
                         planner_type=factory, uploads=uploads)
        return runner, runtime, control, messages

    def test_1999_does_not_refresh_and_2000_stopping_does_not_refresh(self):
        self.assertEqual(GAME_REFRESH_INTERVAL, 2000)
        for count in (1999, 2000):
            runner, runtime, _, _ = self.runner([ENHANCE] * count + [STOP])
            self.assertEqual(runner.run(), STOP.reason)
            self.assertEqual(runner.game_attempts, count)
            self.assertNotIn("refresh", runtime.trace)

    def test_2000_refreshes_before_next_action_and_recounts_from_zero(self):
        recorder, uploads = Mock(), Mock()
        # 首次 CRAFT 是刷新前的旧规划，刷新后重新选出强化而非继续旧制作。
        runner, runtime, _, messages = self.runner([ENHANCE] * 2000 + [CRAFT, ENHANCE, STOP],
                                                    recorder=recorder, uploads=uploads)
        runtime.success = False
        self.assertEqual(runner.run(), STOP.reason)
        self.assertEqual(runner.attempts, 2001)
        self.assertEqual(runner.game_attempts, 1)
        self.assertEqual(runner.house_attempts, 1)
        self.assertEqual(recorder.record.call_count, 2001)
        self.assertEqual(uploads.append.call_count, 2001)
        self.assertTrue(all(call.args[0].result is False for call in uploads.append.call_args_list))
        i = runtime.trace.index("refresh")
        self.assertEqual(runtime.trace[:i].count("enhance"), 2000)
        self.assertEqual(runtime.trace[i - 1], "return_main")
        self.assertEqual(runtime.trace[i + 1:i + 6],
                         ["startup", "scan_cards", "scan_recipes", "scan_spices", "scan_clovers"])
        self.assertNotIn("reopen", runtime.trace)
        self.assertFalse(any(isinstance(v, tuple) for v in runtime.trace))
        self.assertEqual(runner.planner.pending, [])
        self.assertEqual(runner.planner.blocked_recipes, {"巧克力面包"})
        self.assertIn("[周期刷新]", "\n".join(messages))
        self.assertNotIn("结果未知", "\n".join(messages))

    def test_success_counts_and_refresh_repeats_each_2000(self):
        actions = [ENHANCE] * 2000 + [CRAFT] + [ENHANCE] * 2000 + [CRAFT, ENHANCE, STOP]
        runner, runtime, _, _ = self.runner(actions)
        runtime.success = True
        runner.run()
        self.assertEqual(runtime.trace.count("refresh"), 2)
        self.assertEqual(runtime.trace.count("startup"), 3)
        self.assertEqual((runner.attempts, runner.game_attempts), (4001, 1))

    def test_house_reentry_and_pack_do_not_reset_game_count(self):
        runner, runtime, _, _ = self.runner([ENHANCE] * 100 + [CRAFT, PackAction(1, 1)] +
                                              [ENHANCE] * 1900 + [CRAFT, ENHANCE, STOP])
        runner.run()
        i = runtime.trace.index("refresh")
        self.assertEqual(runtime.trace[:i].count("enhance"), 2000)
        self.assertEqual(runtime.trace.count("reopen"), 1)
        self.assertEqual(runtime.trace.count("pack"), 1)
        self.assertEqual(runner.attempts, 2001)
        self.assertEqual(runner.game_attempts, 1)

    def test_timeout_refresh_resets_periodic_count_without_fabricating_record(self):
        runner, runtime, _, messages = self.runner([ENHANCE] * 1999 + [ENHANCE, ENHANCE, STOP])
        original = runtime.enhance_once
        def timeout_at_2000(*args):
            if runtime.trace.count("enhance") == 1999 and "timeout_refresh" not in runtime.trace:
                runtime.trace.append("unknown_enhance")
                raise SubmissionTimedOut("强化", 10)
            return original(*args)
        runtime.enhance_once = timeout_at_2000
        runner.run()
        self.assertEqual(runtime.trace.count("timeout_refresh"), 1)
        self.assertNotIn("refresh", runtime.trace)
        self.assertEqual((runner.attempts, runner.game_attempts), (2000, 1))
        self.assertNotIn("[周期刷新]", "\n".join(messages))

    def test_cancel_after_confirmed_threshold_never_refreshes(self):
        runner, runtime, control, _ = self.runner([ENHANCE] * 2000 + [CRAFT, STOP])
        runtime.after_enhance = lambda: control.request_stop() if runtime.trace.count("enhance") == 2000 else None
        self.assertIn("已按用户请求中止", runner.run())
        self.assertEqual(runner.attempts, 2000)
        self.assertNotIn("refresh", runtime.trace)

    def test_cancel_during_periodic_refresh_never_reenters(self):
        runner, runtime, _, _ = self.runner([ENHANCE] * 2000 + [CRAFT, ENHANCE, STOP])
        runtime.cancel_on_refresh = True
        self.assertIn("已按用户请求中止周期刷新", runner.run())
        self.assertEqual(runtime.trace.count("startup"), 1)
        self.assertEqual(runtime.trace.count("enhance"), 2000)
        runtime.take_back_cards.assert_not_called()

    def test_refresh_failure_never_reenters_or_resets_count(self):
        for error in (RuntimeStopped("模拟刷新失败"), RecoveryFailed("模拟密码失败")):
            with self.subTest(error=error):
                runner, runtime, _, _ = self.runner([ENHANCE] * 2000 + [CRAFT, ENHANCE, STOP])
                runtime.refresh_error = error
                with self.assertRaisesRegex(RuntimeStopped, str(error)):
                    runner.run()
                self.assertEqual(runtime.trace.count("startup"), 1)
                self.assertEqual(runner.game_attempts, 2000)
                runtime.take_back_cards.assert_not_called()

    def test_player_counters_are_independent(self):
        first, a, _, _ = self.runner([ENHANCE] * 2000 + [CRAFT, ENHANCE, STOP])
        second, b, _, _ = self.runner([ENHANCE] * 1999 + [STOP])
        first.run()
        second.run()
        self.assertEqual((a.trace.count("refresh"), b.trace.count("refresh")), (1, 0))
        self.assertEqual((first.game_attempts, second.game_attempts), (1, 1999))

    def test_actual_runtime_refresh_reuses_invalidation_and_password_transport(self):
        transport, control = FakeTransport(), RunControl()
        runtime = SynthesisRuntime(transport, FakeVision(), run_control=control)
        runtime.inventory_cache = object()
        runtime._grid_positions = {"cards": object()}
        runtime._last_observation = object()
        def refresh(_control, _report):
            self.assertIs(_control, control)
            self.assertIsNone(runtime.inventory_cache)
            self.assertFalse(runtime._grid_positions)
            self.assertIsNone(runtime._last_observation)
            self.assertTrue(runtime.recovery_in_progress)
        transport.recover_game = Mock(side_effect=refresh)
        runtime.refresh_after_settlement(Mock())
        transport.recover_game.assert_called_once()
        self.assertFalse(runtime.recovery_in_progress)

    def test_actual_runtime_unsupported_transport_fails_without_invalidation(self):
        runtime = SynthesisRuntime(FakeTransport(), FakeVision(), run_control=RunControl())
        cache = runtime.inventory_cache = object()
        with self.assertRaisesRegex(RuntimeStopped, "周期刷新.*不支持FAA刷新"):
            runtime.refresh_after_settlement(Mock())
        self.assertIs(runtime.inventory_cache, cache)

    def test_real_planner_and_runtime_reenter_and_rebuild_after_threshold(self):
        runtime = RecoveringWindow([card(star=2), card("巧克力面包", 0)] * 2)
        recorder = Mock()
        runner = BRunner(runtime, plan_for(count=2), RULES, runtime.run_control, recorder=recorder)
        runner.game_attempts = 1999  # 用一个真实循环结算跨过阈值，不进行2000次真实消费。
        self.assertIn("达到停止条件", runner.run())
        self.assertEqual((runtime.refreshes, runtime.prepared_runs), (1, 2))
        self.assertEqual(runtime.item_scans, [2, 2, 2])
        self.assertEqual(runtime.inventory_cache.cards, runtime.physical.cards)
        self.assertEqual(recorder.record.call_count, runner.attempts)
        self.assertEqual(runner.game_attempts, runner.attempts - 1)


if __name__ == "__main__":
    unittest.main()
