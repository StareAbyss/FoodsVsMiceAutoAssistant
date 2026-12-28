"""等级下拉框与库存展示的离线回归，不操作游戏。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFontMetrics
from PyQt6.QtWidgets import QApplication, QMessageBox

from function.widget.CardNameSelector import apply_faa_application_style
from function.card_enhancer.runtime.execution_session import ExecutionSettings
from function.card_enhancer.runtime.models import ItemInfo
from function.card_enhancer.runtime.rules import CraftRule
from function.card_enhancer.runtime.state_feed import LiveState
from function.card_enhancer.ui.demo import CardEnhancerPrototype
from function.card_enhancer.ui.live_status import LiveStatusPage, inventory_count
from function.globals.get_paths import PATHS


class SettingsDropdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_faa_application_style(cls.app)

    def setUp(self):
        settings_patch = patch("function.card_enhancer.ui.executor.load_execution_settings",
                               return_value=ExecutionSettings(("一号 | 假窗口", "二号 | 假窗口"),
                                                              (True, True), {"base_settings": {}}))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        question_patch = patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)
        question_patch.start()
        self.addCleanup(question_patch.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.window = CardEnhancerPrototype(Path(directory.name))
        self.window._new_plan()
        self.window.mode_a_radio.setChecked(True)
        self.window.target_card_edit.clear()
        self.window.enhancement_limit_combo.setCurrentIndex(self.window.enhancement_limit_combo.findData(12))
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.app.processEvents()

    def test_level_dropdowns_show_full_text_with_scrollbar(self):
        from PyQt6.QtWidgets import QStyleFactory

        original_style = self.app.style().objectName()
        try:
            for style in QStyleFactory.keys():
                self.app.setStyle(style)
                for theme in ("dark", "light"):
                    with self.subTest(style=style, theme=theme):
                        self.window.set_theme_mode(theme)
                        self.window.resize(self.window.minimumWidth(), 860)
                        self.app.processEvents()
                        for combo in (self.window.unbound_side_combo, self.window.enhancement_limit_combo,
                                      self.window.guild_level_combo, self.window.vip_level_combo):
                            self.window.settings_scroll.ensureWidgetVisible(combo)
                            original_index = combo.currentIndex()
                            original_limit = combo.maxVisibleItems()
                            view = combo.view()
                            original_policy = view.verticalScrollBarPolicy()
                            try:
                                combo.setMaxVisibleItems(4)
                                view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
                                combo.showPopup()
                                self.app.processEvents()
                                metrics = QFontMetrics(view.font())
                                width = view.viewport().width()
                                for i in range(combo.count()):
                                    self.assertGreaterEqual(width, metrics.horizontalAdvance(combo.itemText(i)) + 6,
                                                            (style, theme, combo.itemText(i)))
                                self.assertEqual(combo.currentIndex(), original_index)
                            finally:
                                combo.hidePopup()
                                combo.setMaxVisibleItems(original_limit)
                                view.setVerticalScrollBarPolicy(original_policy)
                        self.assertEqual(self.window.settings_scroll.horizontalScrollBar().maximum(), 0)
                        self.assertEqual(self.window.stage_table.horizontalScrollBar().maximum(), 0)
        finally:
            self.app.setStyle(original_style)


class InventoryDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_faa_application_style(cls.app)

    def setUp(self):
        self.page = LiveStatusPage({"瓜皮护罩": 2, "巧克力面包": 1, "双层小笼包": 3})
        self.page.resize(750, 780)
        self.page.show()
        rules = (CraftRule("瓜皮护罩", "瓜皮护罩配方", "good"),
                 CraftRule("巧克力面包", "巧克力面包配方", "good"),
                 CraftRule("双层小笼包", "双层小笼包配方", "good"),
                 CraftRule("冰冻小笼包", "冰冻小笼包配方", "medium"),
                 CraftRule("老鼠夹子", "老鼠夹子配方", "bad"))
        with open(os.path.join(PATHS["card_enhancer_resources"], "!默认.json"), encoding="utf-8") as file:
            plan = json.load(file)
        self.state = LiveState("离线回归", ("瓜皮护罩", "巧克力面包", "冰冻小笼包", "老鼠夹子"),
                               rules, "bound_only", True, enhancement_limit=9,
                               clover_levels=tuple(stage["clover_level"] for stage in plan["stages"]),
                               stages=tuple((tuple(stage["subs"]), tuple(stage.get("qualities", ())))
                                            for stage in plan["stages"]))
        self.app.processEvents()
        self.addCleanup(self.page.close)

    def test_count_does_not_treat_unknown_as_zero(self):
        self.assertIsNone(inventory_count(None, "天然香料"))
        self.assertEqual(inventory_count((), "天然香料"), 0)
        self.assertIsNone(inventory_count((ItemInfo("天然香料", None, True),), "天然香料", True))
        self.assertIsNone(inventory_count((ItemInfo("天然香料", 3, None),), "天然香料", True))
        self.assertEqual(inventory_count((ItemInfo("天然香料", 3, True), ItemInfo("天然香料", 7, False)),
                                        "天然香料", False), 7)


    def test_unknown_bar_item_preserves_known_spice_counts_after_crafting(self):
        spices = (ItemInfo("天然香料", 15, True), ItemInfo(None, 60, False),
                  ItemInfo("天然香料", 7, False), ItemInfo("天然香料", 10, True),
                  ItemInfo("秘制香料", 3, True))
        self.page.apply_state(replace(self.state, spices=spices))
        tiles = self.page.spice_rows[None].tiles
        self.assertEqual(tiles["天然香料", True].count, 25)
        self.assertEqual(tiles["天然香料", False].count, 7)
        self.assertEqual(tiles["秘制香料", True].count, 3)
        self.assertEqual(tiles["秘制香料", True].reason, "耗尽")
        self.assertEqual(tiles["上等香料", True].count, 0)
        self.assertIsNone(tiles["上等香料", False].count)
        self.assertEqual(tiles["上等香料", False].reason, "")
        updated = (replace(spices[0], count=5), *spices[1:])
        self.page.apply_state(replace(self.state, spices=updated, spices_source="按实际产量更新"))
        self.assertEqual(self.page.spice_rows[None].tiles["天然香料", True].count, 15)
        self.assertEqual(self.page.spice_rows[None].tiles["天然香料", False].count, 7)


    def test_pack_stock_unknown_does_not_report_empty(self):
        from function.card_enhancer.runtime.card_packs import PACK_NAMES
        self.page.apply_state(replace(self.state, use_card_packs=True, packs=None))
        tile = self.page.pack_rows[None].tiles[PACK_NAMES[1]]
        self.assertIsNone(tile.count)
        self.assertEqual(tile.reason, "")


    def test_unknown_inventory_and_binding_semantics(self):
        items = (ItemInfo("天然香料", 10, True), ItemInfo(None, None, None))
        self.assertEqual(inventory_count(items, "天然香料"), 10)
        self.assertEqual(inventory_count(items, "天然香料", True), 10)
        self.assertIsNone(inventory_count(items, "天然香料", False))
        self.assertIsNone(inventory_count(items, "秘制香料"))
        self.assertIsNone(inventory_count(items + (ItemInfo("天然香料", None, True),), "天然香料"))
        self.assertIsNone(inventory_count(items + (ItemInfo("天然香料", 5, None),), "天然香料", True))
        self.assertEqual(inventory_count((ItemInfo("天然香料", 10, True),
                                         ItemInfo("天然香料", None, False)), "天然香料", True), 10)


if __name__ == "__main__":
    unittest.main()
