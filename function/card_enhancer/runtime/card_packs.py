"""用户确认的随机彩色卡包；九星绿色桶、岛屿包及X星包不在白名单。"""

from dataclasses import dataclass
from copy import copy
import hashlib
from pathlib import Path

import numpy as np

from function.globals.get_paths import PATHS

from function.card_enhancer.runtime.models import GridFrame, GridRow, ItemInfo, RecognitionError, ScrollInfo
from function.card_enhancer.runtime.pagination import GridPosition, RowAccumulator
from function.scattered.bag_operations import equipment_cell_empty, equipment_row_tops, sort_equipment_inventory
from function.card_enhancer.runtime.vision import read_image, recognize_binding
from function.card_enhancer.runtime.visual_wait import wait_visual


PACK_NAMES = {level: f"随机{name}星卡牌包" for level, name in enumerate("一二三四五六七八九", 1)}
PACK_IDS = {1: "0x13b40230", 2: "0x13b40330", **{
    level: identity for level, identity in enumerate(
        ("0x13b17430", "0x13b17530", "0x13b17630", "0x13b17730", "0x13b17830", "0x13b17930", "0x13b18030"), 3)}}


@dataclass(frozen=True)
class PackAction:
    """一份有界获取需求；品质/卡名随机，不对预测库存许诺具体卡面。"""
    star: int
    count: int


class EquipmentPackScanner:
    """沿用合成屋的实际位移拼接器；装备栏九列，不把重叠页重复累加数量。"""

    def __init__(self, transport, vision, control):
        self.transport, self.vision, self.control = transport, vision, control
        directory = Path(PATHS["card_enhancer_resources"])
        self.images = {name: read_image(str(directory / f"pack_{level}.png")) for level, name in PACK_NAMES.items()}
        self.selected = None
        self.locations = {}
        self.position = None
        self.sorted = False
        self.memory_remaining = 0
        self.awaiting_empty = False

    def frame(self, image, recognize_items=True):
        tops = equipment_row_tops(image)
        if not tops:
            raise RecognitionError("[卡包扫描] 未找到装备栏真实49px格线")
        phase = tops[0]
        while phase >= 137:
            phase -= 49
        strip = image[108:413, 918, :3]
        indices = np.flatnonzero(np.max(np.abs(strip.astype(int) - [113, 73, 5]), axis=1) > 3)
        if not len(indices) or len(indices) != indices[-1] - indices[0] + 1:
            raise RecognitionError("[卡包扫描] 装备栏滑块未完整确认")
        scroll = ScrollInfo(108 + int(indices[0]), 109 + int(indices[-1]), 108, 413)
        rows = []
        for y in tops:
            cells = []
            unknown_patterns = []
            for column in range(9):
                x = 466 + column * 49
                block = image[y:y + 49, x:x + 49]
                if not recognize_items or equipment_cell_empty(image, x, y, include_unopened=True):
                    cells.append(ItemInfo(None, None, None, True))
                    continue
                item = self.read_cell(image, y, column)
                cells.append(item)
                if item.name is None:
                    unknown_patterns.append(block[10:35, 10:35, :3].tobytes())
            signature = hashlib.sha256(repr(tuple(cells)).encode() + b"".join(unknown_patterns)).hexdigest()
            rows.append(GridRow(y, tuple(cells), signature))
        return GridFrame(phase, 49, scroll, tuple(rows))

    def read_cell(self, image, top, column):
        """只读指定装备格；未知道具保留占用，不通过整页匹配核对一个卡包。"""
        from function.common.bg_img_match import match_p_in_w
        from function.globals import g_resources

        left = 466 + column * 49
        if equipment_cell_empty(image, left, top, include_unopened=True):
            return ItemInfo(None, None, None, True)
        block = image[top:top + 49, left:left + 49]
        found = []
        for name, template in self.images.items():
            status, _ = match_p_in_w(source_img=block, template=template,
                                     mask=g_resources.RESOURCE_P["item"]["物品-掩模-不绑定.png"],
                                     match_tolerance=.99)
            if status == 0:
                raise RecognitionError("[卡包扫描] 卡包模板匹配出错")
            if status == 2:
                found.append(name)
        if len(found) > 1:
            raise RecognitionError("[卡包扫描] 同一格命中多个卡包模板")
        # 装备栏数字相对合成屋道具格右移2px、下移1px，沿用同一数字模板。
        return (ItemInfo(found[0], self.vision.recognize_count(image[top + 1:top + 50, left + 2:left + 51]),
                         recognize_binding(block, (4, 34, 6, 36))) if found else
                ItemInfo(None, None, None, False))

    def _capture(self):
        self.control.check()
        return self.frame(self.transport.capture())

    def _wait_view(self, observe, message, timeout=3.0):
        """装备可读性统一40/20轮询；解析过渡帧可重查，不重发翻页或使用。"""
        def readable(image):
            try:
                return observe(image)
            except RecognitionError:
                return None

        return wait_visual(self.transport.capture, readable, self.control.check,
                           timeout=timeout, message=message)

    def _scroll(self, previous, y, accumulator=None):
        """一次翻页后等待两帧一致且能唯一拼接，不把滑块先刷新当作图标已刷新。

        Args:
            previous: 点击前已确认的装备栏观察。
            y: 装备栏轨道点击位置。
            accumulator: 扫描时的行账本；仅核验通过后由调用方合并。

        Returns:
            GridFrame: 已变化且稳定的装备栏观察。

        Raises:
            RecognitionError: 三秒内仍无法确认，不再次翻页或发布部分库存。
        """
        self.control.check()
        self.transport.click(918, y)
        stable = None
        reason = "滚动条未变化"

        def observe(image):
            nonlocal stable, reason
            try:
                frame = self.frame(image)
            except RecognitionError as error:
                stable, reason = None, str(error)
                return None  # 轨道先动、图标未就绪时重拍，不增加页数。
            if frame.scroll == previous.scroll:
                stable = None
                return None
            if any(item.name in PACK_NAMES.values() and (type(item.count) is not int or item.count < 1 or
                   type(item.bound) is not bool) for row in frame.rows for item in row.cells):
                stable = None
                return None
            if accumulator is not None:
                # 试算不改变真实行账本，坏帧不能留下部分合并的行或累计位移。
                trial = copy(accumulator)
                trial.rows = dict(accumulator.rows)
                try:
                    trial.advance(frame)
                except RecognitionError as error:
                    stable, reason = None, str(error)
                    return None
            if frame == stable:
                return frame
            stable = frame
            return None

        try:
            return self._wait_view(observe, "[卡包扫描] 翻页后3秒仍未确认稳定位置；不重复发送滚动或返回假库存")
        except RecognitionError as error:
            raise RecognitionError(f"{error}：{reason}") from error

    def top(self):
        stable = None

        def observe(image):
            nonlocal stable
            try:
                frame = self.frame(image)
                if any(item.name in PACK_NAMES.values() and (type(item.count) is not int or item.count < 1 or
                       type(item.bound) is not bool) for row in frame.rows for item in row.cells):
                    stable = None
                    return None
                if frame == stable:
                    return frame
                stable = frame
            except RecognitionError:
                stable = None
            return None

        frame = self._wait_view(observe, "[卡包扫描] 装备栏尚未稳定，不使用任何道具", timeout=5)
        for _ in range(3):
            if frame.scroll.at_top:
                return frame
            frame = self._scroll(frame, 98 if frame.scroll.top <= 110 else 109)
        raise RecognitionError("[卡包扫描] 未确认装备栏顶部")

    def scan(self, _faa=None):
        """整理后仅扫描占用前缀；未知装备是占用，只有真实蓝色空图案才截断。"""
        frame = self.top()
        accumulator = RowAccumulator(frame, 7)
        at_empty = False
        for _ in range(100):
            if getattr(self, "sorted", False) and any(item.empty for row in frame.rows for item in row.cells):
                cells = [item for row in frame.rows for item in row.cells]
                boundary = next(index for index, item in enumerate(cells) if item.empty)
                if any(not item.empty for item in cells[boundary:]):
                    raise RecognitionError("[卡包扫描] 整理后空格后仍有装备，不能提前结束或返回部分库存")
                at_empty = True
                break
            if frame.scroll.at_bottom:
                break
            frame = self._scroll(frame, min(frame.scroll.bottom + 2, 412), accumulator)
            accumulator.advance(frame)
        if not (frame.scroll.at_bottom or at_empty) or sorted(accumulator.rows) != list(range(len(accumulator.rows))):
            raise RecognitionError("[卡包扫描] 尚未完整遍历装备栏")
        items = tuple(item for row in accumulator.rows.values() for item in row.cells if item.name in PACK_NAMES.values())
        self.last_items = items
        if any(type(item.count) is not int or item.count < 1 or type(item.bound) is not bool for item in items):
            raise RecognitionError("[卡包扫描] 已找到卡包但数量或绑定未知，不视为0")
        self.position = GridPosition.from_scan(accumulator)
        self.scanned_rows = dict(accumulator.rows)
        self.locations = {}
        for index, row in accumulator.rows.items():
            for column, item in enumerate(row.cells):
                if item.name in PACK_NAMES.values() and item.bound is True:
                    self.locations.setdefault(item.name, []).append((index, column, item))
        self.selected = None
        self.memory_remaining = 0
        self.awaiting_empty = False
        return items

    def sort(self, faa, control=None):
        """整理全部装备并使行列记忆失效；后续scan重建位置及各堆叠数量。"""
        self.sorted = False
        self.selected = None
        self.locations = {}
        self.position = None
        self.memory_remaining = 0
        self.awaiting_empty = False
        sort_equipment_inventory(faa, control or self.control)
        self.sorted = True

    def locate_cached(self, _faa, targets):
        """同一堆连续使用直接复用坐标；换堆时按绝对行定位并核准一次卡包图标。"""
        if self.selected is not None and self.selected[1].name in targets and self.memory_remaining > 0:
            return self.selected[0]
        record = next((record for name in targets for record in self.locations.get(name, ()) if record[2].count > 0), None)
        if record is None:
            return None
        index, column, expected = record
        if self.position is None:
            raise RecognitionError("[开卡包] 卡包行列记忆未初始化")
        def observe_geometry(image):
            geometry = self.frame(image, recognize_items=False)
            return image, geometry, self.position.rows_in(geometry)

        image, geometry, visible = self._wait_view(observe_geometry, "[开卡包] 装备视图未就绪，不按旧格定位")
        if index not in visible:
            first = max(0, min(index - 3, self.position.total_rows - self.position.visible_rows))
            self.transport.click(918, self.position.click_y(first))
            stable = None

            def aligned(image):
                nonlocal stable
                geometry = self.frame(image, recognize_items=False)
                visible = self.position.rows_in(geometry)
                if index in visible and geometry == stable:
                    return image, geometry, visible
                stable = geometry
                return None

            image, geometry, visible = self._wait_view(aligned, "[开卡包] 记忆行定位未完成，不按猜测坐标点击")
        # 换堆才核对图标和数字；连续使用同一堆不再逐包跑整页模板/数字识别。
        top = visible[index].top

        def selected(image):
            item = self.read_cell(image, top, column)
            return item if item == expected else None

        item = self._wait_view(selected, "[开卡包] 首次选堆与扫描位置或数量不符，不使用其他物品")
        point = (466 + column * 49 + 24, top + 24)
        self.selected = (point, item)
        self.memory_remaining = item.count
        self.awaiting_empty = False
        return point

    def confirm_cached_use(self, faa, targets, point):
        """预计剩余只管理坐标和上限；预计用完才查真实空格并整理重扫，最终实扣另算。"""
        if self.selected is None or self.selected[0] != tuple(point) or self.selected[1].name not in targets:
            raise RecognitionError("[开卡包] 使用位置未经本轮选堆核准")
        if not self.awaiting_empty:
            self.memory_remaining -= 1
            if self.memory_remaining < 0:
                raise RecognitionError("[开卡包] 预计堆叠数量为负，不继续使用")
            if self.memory_remaining > 0:
                return True
            self.awaiting_empty = True
        # 吞操作时会仍有图标，不把内存0当实际耗尽；外层3秒截止，不再追加使用。
        image = self.transport.capture()
        if not equipment_cell_empty(image, point[0] - 24, point[1] - 24):
            return False
        self.sort(faa, self.control)
        self.scan(faa)
        return True

    def locate(self, _faa, targets):
        def find(frame):
            for row in frame.rows:
                for column, item in enumerate(row.cells):
                    if item.name in targets and item.count and item.bound is True:
                        point = (466 + column * 49 + 24, row.top + 24)
                        self.selected = (point, item)
                        return point
            return None
        # 连续开同一叠时先核对当前页，避免每包都从顶部重新遍历。
        if self.selected is not None:
            point = find(self._capture())
            if point is not None:
                return point
        frame = self.top()
        for _ in range(100):
            point = find(frame)
            if point is not None:
                return point
            if frame.scroll.at_bottom:
                return None
            frame = self._scroll(frame, min(frame.scroll.bottom + 2, 412))
        raise RecognitionError("[开卡包] 遍历超限，未使用其他物品")

    def confirm_use(self, _faa, targets, point):
        """只看道具数量，不识别开出的卡；单次扣1确认后才允许下次使用。"""
        if self.selected is None or self.selected[0] != tuple(point) or self.selected[1].name not in targets:
            raise RecognitionError("[开卡包] 使用位置未经本次定位确认")
        previous = self.selected[1]
        try:
            frame = self._capture()
        except RecognitionError:
            return False  # 奖励窗/在途画面不算完成，调用方限时等待，不再次提交。
        column = (point[0] - 490) // 49
        row = next((row for row in frame.rows if row.top + 24 == point[1]), None)
        if row is None:
            return False
        current = row.cells[column]
        if current.name != previous.name or current.bound != previous.bound:
            return previous.count == 1 and current.empty
        if current.count is None:
            return False
        if current.count < previous.count - 1 or current.count > previous.count:
            raise RecognitionError("[开卡包] 单次道具扣减异常，不再继续使用")
        return current.count == previous.count - 1
