"""实时状态展示和像素布局回归；只用内存库存，不操作游戏。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QSplitter

from function.card_enhancer.runtime.execution_session import ExecutionSettings
from function.card_enhancer.runtime.models import CardInfo, CellKind, InventoryRow, ItemInfo
from function.card_enhancer.runtime.rules import CraftRule
from function.card_enhancer.runtime.state_feed import BackpackPicture, LiveState
from function.card_enhancer.ui.demo import CardEnhancerPrototype
from function.card_enhancer.ui.live_status import TILE_WIDTH, LiveStatusPage, StatusTile
from function.globals.get_paths import PATHS
from function.widget.CardNameSelector import apply_faa_application_style


RULES = (CraftRule("瓜皮护罩", "瓜皮护罩配方", "good"),
         CraftRule("巧克力面包", "巧克力面包配方", "good"),
         CraftRule("双层小笼包", "双层小笼包配方", "good"),
         CraftRule("冰冻小笼包", "冰冻小笼包配方", "medium"),
         CraftRule("老鼠夹子", "老鼠夹子配方", "bad"))


class LiveStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_faa_application_style(cls.app)

    def setUp(self):
        self.page = LiveStatusPage({"瓜皮护罩": 2, "巧克力面包": 1, "双层小笼包": 3})
        self.page.resize(750, 780)
        self.page.show()
        with open(os.path.join(PATHS["card_enhancer_resources"], "!默认.json"), encoding="utf-8") as file:
            stages = json.load(file)["stages"]
        self.state = LiveState("离线回归", ("瓜皮护罩", "巧克力面包", "冰冻小笼包", "老鼠夹子"),
                               RULES, "bound_only", True, enhancement_limit=9,
                               clover_levels=tuple(stage["clover_level"] for stage in stages),
                               stages=tuple((tuple(stage["subs"]), tuple(stage.get("qualities", ())))
                                            for stage in stages))
        self.app.processEvents()
        self.addCleanup(self.page.close)

    def recipes(self, count=10):
        return (InventoryRow(0, tuple(ItemInfo(rule.recipe_name, count, False) for rule in RULES), "r"),)

    def test_fourth_row_star_eight_keeps_every_pixel(self):
        with np.load(os.path.join(PATHS["card_enhancer_resources"], "templates.npz")) as templates:
            star = templates["star_8"][:, :, :3]
        pixels = np.zeros((57 * 8 - 1, 343, 3), dtype=np.uint8)
        top = 3 * 57 + 8
        pixels[top:top + 8, 9:15] = star
        card = CardInfo(CellKind.CARD, "瓜皮护罩-0", 8, True)
        rows = tuple(InventoryRow(i, (card,) * 7, str(i)) for i in range(8))
        picture = BackpackPicture(343, len(pixels), pixels.tobytes())
        self.page.apply_state(replace(self.state, cards=rows, picture=picture))
        canvas = self.page.backpack
        for width in (720, 1000):
            self.page.resize(width, 780)
            self.app.processEvents()
            image = QImage(canvas.size(), QImage.Format.Format_RGB32)
            canvas.render(image)
            for y in range(8):
                for x in range(6):
                    self.assertEqual(image.pixelColor(22 + 9 + x, top + y).getRgb()[:3], tuple(star[y, x, ::-1]))

    def test_backpack_width_is_stable_across_completed_marks_title_and_scrollbar_changes(self):
        card = CardInfo(CellKind.CARD, "瓜皮护罩-0", 9, True)
        for width in (720, 1000):
            self.page.resize(width, 780)
            self.page.apply_state(replace(self.state, recipes=self.recipes(), spices=(), clovers=()))
            self.app.processEvents()
            baseline = (self.page.backpack_group.width(), self.page.backpack_scroll.viewport().width(),
                        self.page.backpack.width(), self.page.backpack.cell_width())
            self.assertGreaterEqual(baseline[1], 365)
            self.assertEqual(baseline[2:], (365, 49))
            for total, star, source in ((1, 9, "完整扫描"), (58, 8, "首空截止扫描（空白尾部按容量推定）"),
                                        (58, 9, "扫描＋已确认强化更新"), (1, 8, "完整扫描")):
                rows = tuple(InventoryRow(index, (replace(card, star=star),) * 7, str(index)) for index in range(total))
                picture = BackpackPicture(343, total * 57 - 1, bytes(343 * (total * 57 - 1) * 3))
                self.page.apply_state(replace(self.state, cards=rows, picture=picture, cards_source=source,
                                              cards_at="12:34:56", recipes=self.recipes(), spices=(), clovers=()))
                self.app.processEvents()
                self.page.grab()
                with self.subTest(width=width, rows=total, star=star):
                    self.assertEqual((self.page.backpack_group.width(), self.page.backpack_scroll.viewport().width(),
                                      self.page.backpack.width(), self.page.backpack.cell_width()), baseline)
            self.assertEqual(self.page.backpack_scroll.verticalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOn)

    def test_resource_images_keep_native_sizes_in_seven_columns(self):
        self.page.apply_state(replace(self.state, use_card_packs=True, recipes=self.recipes(), spices=(), clovers=()))
        self.app.processEvents()
        kinds = set()
        for tile in self.page.findChildren(StatusTile):
            if not tile.pixmap.isNull():
                kinds.add(tile.kind)
                self.assertEqual(tile.image_rect().size(), tile.pixmap.size(), tile.name)
                self.assertTrue(tile.rect().contains(tile.image_rect()))
        self.assertEqual(kinds, {"card", "pack", "spice", "clover"})

    def test_monitor_columns_have_fixed_proportion_and_no_draggable_splitter(self):
        self.assertEqual(self.page.findChildren(QSplitter), [])
        self.assertEqual([self.page.columns_layout.stretch(index) for index in range(2)], [350, 380])
        for width in (720, 1000):
            self.page.resize(width, 780)
            self.page.apply_state(replace(self.state, recipes=self.recipes(), spices=(), clovers=()))
            self.app.processEvents()
            left, right = self.page.resources_scroll.width(), self.page.backpack_group.width()
            expected = max(self.page.resources_scroll.minimumWidth(), (left + right) * 350 / 730)
            self.assertLessEqual(abs(left - expected), 2)
            viewport = self.page.resources_scroll.viewport().width()
            self.assertGreaterEqual(viewport - 12, 7 * TILE_WIDTH)
            self.assertEqual(self.page.resources_scroll.horizontalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.assertEqual(self.page.resources_scroll.horizontalScrollBar().maximum(), 0)

    def test_actual_window_keeps_native_picture_in_both_player_views(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("function.card_enhancer.ui.executor.load_execution_settings",
                       return_value=ExecutionSettings(("fake1", "fake2"), (True, True), {"base_settings": {}})):
                window = CardEnhancerPrototype(Path(directory), start_in_faa=lambda *_: None)
            try:
                window.show()
                window.primary_tabs.setCurrentWidget(window.executor)
                for width in (720, 840, 1100):
                    window.resize(width, 860)
                    for player in (1, 2):
                        window.executor.select_monitor(player, "visual")
                        self.app.processEvents()
                        page = window.executor.live_pages[player]
                        self.assertTrue(page.isVisible())
                        self.assertEqual(page.backpack.width(), 365)
                        self.assertEqual(page.backpack.cell_width(), 49)
                        self.assertGreaterEqual(page.backpack_scroll.viewport().width(), 365)
                        self.assertGreaterEqual(page.resources_scroll.viewport().width() - 12, 7 * TILE_WIDTH)
                        self.assertEqual(page.resources_scroll.horizontalScrollBar().maximum(), 0)
            finally:
                window.close()
                self.app.processEvents()
