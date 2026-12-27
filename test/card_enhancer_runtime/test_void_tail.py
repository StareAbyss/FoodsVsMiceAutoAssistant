"""背包末行的小幅翻页回归，不读取游戏窗口或私人截图。"""

import unittest

import numpy as np

from function.card_enhancer.runtime.models import CellKind, RecognitionError
from function.card_enhancer.runtime.pagination import RowAccumulator
from function.card_enhancer.runtime.vision import SynthesisVision, row_signature


class VoidTailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        templates = {f"star_{level}": np.full((8, 6, 3), level, np.uint8)
                     for level in range(1, 17)}
        cls.vision = SynthesisVision(templates=templates, card_images={}, item_images={})

    @staticmethod
    def scene(offset, opened, padding=1, change=None):
        """按57px行高及真实滑块模型生成12行卡格；末格可模拟固定底边色差。"""
        image = np.zeros((596, 950, 3), dtype=np.uint8)
        for index in range(12):
            top = 91 + 57 * index - offset
            # 先在独立行中生成，再裁到实际视口，避免首尾行超出图像。
            row = np.full((57, 343, 3), [99, 66, 26], np.uint8)
            row[0, 10] = [65, 31, 0]
            row[23, 12] = [100 + index, 66, 26]
            if index == 11:
                for column in range(opened, 7):
                    row[:, column * 49:(column + 1) * 49] = [81, 45, 0]
                if change == "void":
                    # 最后一格仍明确未开放：九个底边像素变化，开闭状态不变。
                    assert opened < 7
                    row[33:36, 6 * 49 + 34:6 * 49 + 37] = [200, 180, 100]
                elif change == "empty":
                    row[33:36, 34:37] = [200, 180, 100]
                elif change == "opened":
                    assert opened < 7
                    row[:, opened * 49:(opened + 1) * 49] = [99, 66, 26]
                elif change == "closed":
                    row[:, 0:49] = [81, 45, 0]
                    row[0, 10] = [65, 31, 0]
                    row[1, 10] = [99, 66, 26]
            start, end = max(91, top), min(546, top + 57)
            if start < end:
                image[start:end, 559:902] = row[start-top:end-top]
        image[108:530, 910] = [113, 73, 5]
        thumb = round(422 * 8 / 12)
        maximum = 228 + padding
        bar = 108 + round((422 - thumb) * offset / maximum)
        image[bar:bar+thumb, 910] = [180, 160, 130]
        return image

    def frame(self, offset, opened, padding=1, change=None):
        return self.vision.grid_frame(self.scene(offset, opened, padding, change))

    def scan(self, opened, shift, padding, final_change=None):
        maximum = 228 + padding
        accumulator = RowAccumulator(self.frame(0, opened, padding), 8)
        accumulator.advance(self.frame(110, opened, padding))
        # 最终一次滚动前，末行仍完整可见；非满行故意加入已确认VOID的像素差。
        penultimate = self.frame(maximum - shift, opened, padding, "void" if opened < 7 else None)
        accumulator.advance(penultimate)
        final = self.frame(maximum, opened, padding, final_change)
        accumulator.advance(final)
        return accumulator.finish(), accumulator.offset

    def test_all_open_counts_and_small_final_shifts(self):
        """1..7格和0/+1px末页偏移：真实识别、相位、拼接及容量核对完整通过。"""
        for opened in range(1, 8):
            for padding in (0, 1):
                for shift in range(2, 11):
                    with self.subTest(opened=opened, shift=shift, padding=padding):
                        rows, offset = self.scan(opened, shift, padding)
                        self.assertEqual(offset, 228 + padding)
                        self.assertEqual([row.index for row in rows], list(range(12)))
                        self.assertEqual(sum(card.kind != CellKind.VOID for row in rows for card in row.cells),
                                         77 + opened)
                        self.assertEqual([cell.kind for cell in rows[-1].cells],
                                         [CellKind.EMPTY] * opened + [CellKind.VOID] * (7 - opened))

    def test_open_slot_pixel_change_is_still_rejected(self):
        """开放空格即使识别状态不变，只要识别区像素改变，仍不能拼接。"""
        with self.assertRaises(RecognitionError):
            self.scan(5, 5, 1, "empty")

    def test_void_state_change_is_still_rejected(self):
        """未开放和真实空格不互通；容量变化不能当成仅有像素差。"""
        for change in ("opened", "closed"):
            with self.subTest(change=change):
                with self.assertRaises(RecognitionError):
                    self.scan(5, 5, 1, change)

    def test_unknown_occupied_pixels_and_recipe_are_still_strict(self):
        """未知占用和配方保持严格取样，不因未开放格的修复而放宽。"""
        image = self.scene(0, 7)
        image[112:127, 571:596] = [13, 14, 15]
        row = self.vision.grid_frame(image).rows[0]
        self.assertEqual(row.cells[0].kind, CellKind.UNKNOWN)
        modified = image.copy()
        modified[112, 571] = [35, 36, 37]
        after = self.vision.grid_frame(modified).rows[0]
        self.assertEqual(after.cells[0].kind, CellKind.UNKNOWN)
        self.assertNotEqual(row.signature, after.signature)
        self.assertNotEqual(row_signature(image, 91, "recipe"), row_signature(modified, 91, "recipe"))


if __name__ == "__main__":
    unittest.main()
