"""验证十三香礼包按背包排序位置识别，不连接真实游戏窗口。"""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from function.globals import g_resources
from function.globals.get_paths import PATHS
from function.scattered import bag_operations as bag


PACK_PREFIX = bag._THIRTEEN_SPICE_PACK_PREFIX
GIFT = bag._THIRTEEN_SPICE_GIFT_NAME
HIGH_NAMES = {f"{PACK_PREFIX}{star}" for star in range(3, 10)}
LOW_NAMES = {f"{PACK_PREFIX}{star}" for star in range(1, 3)}
EMPTY = bag.BagItem(None, None, None)


def cell(name=None, *, bound=False):
    return bag.BagItem(name, 1, bound)


def snapshot(*rows):
    """按真实扫描结果的绝对行列构造快照。"""
    return tuple(
        bag._BagRow(108 + 49 * index, tuple(cells), b"row")
        for index, cells in enumerate(rows)
    )


class ThirteenSpicePositionTests(unittest.TestCase):
    def test_sorted_order_wraps_to_next_row_and_only_picks_between_boundaries(self):
        rows = [
            [*(EMPTY for _ in range(7)), cell(f"{PACK_PREFIX}8"), cell(f"{PACK_PREFIX}9")],
            [cell(GIFT, bound=True), cell(f"{PACK_PREFIX}1"), cell(f"{PACK_PREFIX}2"),
             cell(GIFT, bound=True), cell(GIFT), *(EMPTY for _ in range(4))],
        ]
        positions = bag._thirteen_spice_gift_positions(snapshot(*rows), HIGH_NAMES, LOW_NAMES)
        self.assertEqual(positions, {(1, 0)})

    def test_unbound_gift_and_gift_outside_boundaries_are_not_candidates(self):
        rows = [
            [cell(GIFT, bound=True), cell(f"{PACK_PREFIX}3"), cell(GIFT, bound=True),
             cell(GIFT), cell(f"{PACK_PREFIX}9"), cell(f"{PACK_PREFIX}1"), cell(GIFT, bound=True),
             cell(GIFT), EMPTY],
            [cell(GIFT, bound=True), cell(f"{PACK_PREFIX}2"), *(EMPTY for _ in range(7))],
        ]
        positions = bag._thirteen_spice_gift_positions(snapshot(*rows), HIGH_NAMES, LOW_NAMES)
        self.assertEqual(positions, set())

    def test_missing_either_card_boundary_skips_all_gifts(self):
        only_high = snapshot([cell(f"{PACK_PREFIX}3"), cell(GIFT, bound=True), EMPTY])
        only_low = snapshot([cell(GIFT, bound=True), cell(f"{PACK_PREFIX}2"), EMPTY])
        for rows in (only_high, only_low):
            with self.subTest(rows=rows):
                self.assertEqual(bag._thirteen_spice_gift_positions(rows, HIGH_NAMES, LOW_NAMES), set())

    def test_unbound_card_pack_still_establishes_sort_position(self):
        rows = snapshot([
            cell(f"{PACK_PREFIX}4"), cell(f"{PACK_PREFIX}9", bound=False),
            cell(GIFT, bound=True), cell(f"{PACK_PREFIX}1", bound=False),
        ])
        self.assertEqual(bag._thirteen_spice_gift_positions(rows, HIGH_NAMES, LOW_NAMES), {(0, 2)})


class ThirteenSpiceTemplateTests(unittest.TestCase):
    def test_reuses_all_nine_card_enhancer_pack_images_and_existing_gift_icon(self):
        from function.card_enhancer.runtime.vision import read_image

        source = PATHS["card_enhancer_resources"]
        gift_image = read_image(str(
            Path(PATHS["config"]) / "cus_images" / "未激活_可使用道具" / "任意通用包裹.png"))
        with patch.object(g_resources, "RESOURCE_CP",
                          {"未激活_可使用道具": {"任意通用包裹.png": gift_image}}):
            templates, gift = bag._load_thirteen_spice_templates()

        self.assertEqual(set(templates), {f"{PACK_PREFIX}{star}" for star in range(1, 10)})
        np.testing.assert_array_equal(gift, gift_image)
        for star in range(1, 10):
            expected = read_image(str(f"{source}/pack_{star}.png"))
            np.testing.assert_array_equal(templates[f"{PACK_PREFIX}{star}"], expected)


class ThirteenSpiceBagSessionTests(unittest.TestCase):
    def run_inventory(self, rows, *, enabled=True):
        """运行真实扫描结果到真实额度账本的消费规划，只替换窗口动作。"""
        pages = snapshot(*rows)
        calls, verified = [], []

        class FakePages:
            def __init__(self, *_args, **_kwargs):
                self.offset = 0
                self.first_phase = 108

            def scan(self):
                return pages

            def iterate(self, _scan):
                yield bag._BagPage(108, 108, 108, pages)

            def verify(self, name, point):
                verified.append((name, point))

        fake_templates = {
            f"{PACK_PREFIX}{star}": np.zeros((44, 44, 4), dtype=np.uint8)
            for star in range(1, 10)
        }
        gift_image = np.ones((44, 44, 4), dtype=np.uint8)

        def use(session, name, point):
            calls.append((name, point))
            session.used[name] = session.items[name]
            return 0

        faa = SimpleNamespace(player=1, action_bottom_menu=Mock(return_value=True), action_exit=Mock())
        with patch.object(g_resources, "RESOURCE_CP", {"背包_装备_需使用的": {}}), \
                patch.object(bag, "_load_thirteen_spice_templates", return_value=(fake_templates, gift_image)), \
                patch.object(bag, "_BagPages", FakePages), \
                patch.object(bag._BagUseSession, "use", use), \
                patch.object(bag, "sort_equipment_inventory"), \
                patch.object(bag.time, "sleep"):
            used = bag._use_named_bag_consumables(
                faa, {}, bound_only=True, open_thirteen_spice=enabled)
        return used, calls, verified, faa

    def test_real_session_uses_only_bound_gift_between_high_and_low_packs(self):
        rows = [
            [*(EMPTY for _ in range(7)), cell(f"{PACK_PREFIX}4"), cell(f"{PACK_PREFIX}9")],
            [cell(GIFT, bound=True), cell(f"{PACK_PREFIX}1"), cell(f"{PACK_PREFIX}2"),
             cell(GIFT, bound=True), cell(GIFT), *(EMPTY for _ in range(4))],
        ]
        used, calls, verified, faa = self.run_inventory(rows)

        expected = [(GIFT, (490, 181))]
        self.assertEqual(calls, expected)
        self.assertEqual(verified, expected)
        self.assertEqual(used, {GIFT: 999})
        faa.action_bottom_menu.assert_called_once_with(mode="背包")
        faa.action_exit.assert_called_once_with(mode="普通红叉")

    def test_disabled_option_does_not_load_or_open_gift_templates(self):
        used, calls, verified, faa = self.run_inventory([], enabled=False)
        self.assertEqual((used, calls, verified), ({}, [], []))
        faa.action_bottom_menu.assert_not_called()

    def test_option_is_rejected_for_explicit_or_targeted_use(self):
        cases = (
            {"items": {"A": 1}},
            {"scan_only": True},
            {"inventory_reader": Mock(return_value=())},
            {"item_locator": Mock(return_value=(490, 132))},
            {"use_checker": Mock(return_value=True)},
            {"inventory_sorter": Mock()},
            {"use_ready": Mock(return_value=True)},
            {"control": Mock()},
        )
        for kwargs in cases:
            with self.subTest(kwargs=tuple(kwargs)), self.assertRaises(ValueError):
                bag.use_bag_consumables(Mock(), open_thirteen_spice=True, **kwargs)

    def test_empty_default_whitelist_still_attempts_only_when_option_enabled(self):
        faa = SimpleNamespace(action_bottom_menu=Mock())
        with patch.object(g_resources, "RESOURCE_CP", {"背包_装备_需使用的": {}}):
            self.assertEqual(bag.use_bag_consumables(faa), {})
        faa.action_bottom_menu.assert_not_called()


class ThirteenSpiceTaskTests(unittest.TestCase):
    def test_task_entry_forwards_option_to_each_selected_player(self):
        from function.core import todo

        task = SimpleNamespace(
            check_player=Mock(return_value=[1, 2]),
            model_start_print=Mock(), model_end_print=Mock(),
            faa_dict={pid: SimpleNamespace(use_bag_consumables=Mock(return_value={}))
                      for pid in (1, 2)},
        )
        with patch.object(todo, "sleep"), patch("function.globals.SIGNAL.PRINT_TO_UI", Mock()):
            todo.ThreadTodo.batch_use_bag_consumables(task, player=[1, 2], open_thirteen_spice=True)
        for pid in (1, 2):
            task.faa_dict[pid].use_bag_consumables.assert_called_once_with(open_thirteen_spice=True)

    def test_task_entry_defaults_to_disabled_for_old_tasks(self):
        from function.core import todo

        task = SimpleNamespace(
            check_player=Mock(return_value=[1]),
            model_start_print=Mock(), model_end_print=Mock(),
            faa_dict={1: SimpleNamespace(use_bag_consumables=Mock(return_value={}))},
        )
        with patch.object(todo, "sleep"), patch("function.globals.SIGNAL.PRINT_TO_UI", Mock()):
            todo.ThreadTodo.batch_use_bag_consumables(task, player=[1])
        task.faa_dict[1].use_bag_consumables.assert_called_once_with(open_thirteen_spice=False)


if __name__ == "__main__":
    unittest.main()
