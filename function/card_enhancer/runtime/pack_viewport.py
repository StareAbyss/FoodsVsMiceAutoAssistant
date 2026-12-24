"""整理后的卡包集中视区；复用FAA消耗品执行，不逐堆翻页或全栏计数。"""

from dataclasses import replace
from pathlib import Path

from function.globals.get_paths import PATHS

from function.scattered.bag_operations import equipment_cell_empty, equipment_row_tops, sort_equipment_inventory, find_bag_reward_close
from function.card_enhancer.runtime.card_packs import EquipmentPackScanner, PACK_NAMES
from function.card_enhancer.runtime.models import RecognitionError
from function.card_enhancer.runtime.vision import read_image


class FixedPackViewport(EquipmentPackScanner):
    """首次建立绝对格位记忆，最多三行直接定位，分散布局保留完整扫描。

    运行中只消耗卡包，不新增或移走其他装备，整理后卡包只会在已确认区域向前
    收缩。刷新或另一个窗口会丢弃整个对象，不能沿用旧位置。
    """

    def __init__(self, transport, vision, control):
        super().__init__(transport, vision, control)
        self.anchor = None
        self.columns = {}
        self.view_tops = None
        self.initialized = False
        self.compact = False
        self.window_key = (transport.faa.handle, transport.faa.handle_360)
        self.reward_title = read_image(str(Path(PATHS["card_enhancer_resources"]) / "pack_reward_title.png"))

    def _menu(self, image):
        from function.common.bg_img_match import match_p_in_w
        from function.globals import g_resources

        for name in ("物品-背包-使用.png", "物品-背包-使用-被选中.png"):
            status, point = match_p_in_w(source_img=image, source_range=[466, 86, 950, 500],
                                          template=g_resources.RESOURCE_P["item"][name], match_tolerance=.98)
            if status == 0:
                raise RecognitionError("[开卡包] 操作菜单识别失败，不继续使用")
            if status == 2:
                return (point[0] + 466, point[1] + 86)
        return None

    def _reward(self, image):
        if self._reward_title(image):
            return True
        try:
            return find_bag_reward_close(image) is not None
        except RuntimeError as error:
            raise RecognitionError("[开卡包] 奖励窗识别失败，不继续使用") from error

    def _reward_title(self, image):
        """已知随机宝箱奖励窗标题；卡面未知不影响判断，不读奖励卡。"""
        from function.common.bg_img_match import match_p_in_w

        title = getattr(self, "reward_title", None)
        if title is None:
            return False
        status, _ = match_p_in_w(source_img=image, source_range=[103, 170, 250, 220],
                                 template=title, match_tolerance=.99)
        if status == 0:
            raise RecognitionError("[开卡包] 奖励窗标题识别失败，不继续使用")
        return status == 2

    def use_ready(self, _faa, _targets, _point):
        """单包回复以已知奖励窗为依据，不把500ms或菜单仍显示视为已经用完。"""
        image = self.transport.capture()
        return self._reward_title(image) and self._menu(image) is None

    def _clear_old_menu(self):
        """只取消进入背包前留下的菜单；在途使用期间禁止改选其他物品。"""
        image, point = self._wait_view(lambda image: (image, self._menu(image)), "[开卡包] 旧菜单无法确认", timeout=1)
        if point is None:
            return
        # 装备网格内选中非卡包/空格可关闭旧使用菜单；左侧空白不触发该处理。
        # 排除菜单覆盖区，且绝不点击使用、移动或一键使用。
        for top in equipment_row_tops(image):
            for column in range(9):
                x, y = 490 + 49 * column, top + 24
                if point[0] - 50 <= x <= point[0] + 50 and point[1] - 20 <= y <= point[1] + 85:
                    continue
                if self.read_cell(image, top, column).name in PACK_NAMES.values():
                    continue
                self.transport.click(x, y)
                self._wait_view(lambda image: True if self._menu(image) is None else None,
                                "[开卡包] 旧物品菜单未关闭，请在背包取消选择后重试；没有使用物品", timeout=1)
                return
        raise RecognitionError("[开卡包] 没有可安全取消旧菜单的格子，请先取消选择；没有使用物品")

    def sort(self, faa, control=None):
        """整理可能让后面的堆向前补位，保留原始范围，重新读取其中的堆。"""
        self.selected, self.view_tops = None, None
        self.locations = {}
        self.memory_remaining, self.awaiting_empty, self.sorted = 0, False, False
        self._clear_old_menu()
        sort_equipment_inventory(faa, control or self.control)
        self.sorted = True

    def _align(self):
        """打开或整理后最多一次轨道定位，使卡包所在行完整可见。"""
        def observe_geometry(image):
            geometry = self.frame(image, recognize_items=False)
            return image, geometry, self.position.rows_in(geometry)

        image, geometry, visible = self._wait_view(observe_geometry, "[开卡包] 装备视图3秒未就绪，不按旧坐标定位")
        needed = tuple(self.columns)
        if not all(row in visible for row in needed):
            first = max(0, min(self.anchor - 2, self.position.total_rows - self.position.visible_rows))
            self.transport.click(918, self.position.click_y(first))
            stable = None

            def aligned(image):
                nonlocal stable
                try:
                    image, geometry, visible = observe_geometry(image)
                except RecognitionError:
                    stable = None
                    return None
                if all(row in visible for row in needed) and geometry == stable:
                    return image, geometry, visible
                stable = geometry
                return None

            image, geometry, visible = self._wait_view(aligned, "[开卡包] 卡包所在行定位未完成，没有重复翻页或使用物品")
        self.view_tops = {row: visible[row].top for row in needed}
        return image

    def scan(self, faa=None):
        """首次核准分布，之后只查首包到末包的原始格位，空洞不截断。"""
        if not self.initialized or not self.compact:
            items = super().scan(faa)
            cells = [(index, col) for index, row in self.scanned_rows.items()
                     for col, item in enumerate(row.cells) if item.name in PACK_NAMES.values()]
            self.initialized = True
            if cells:
                (first, left), (last, right) = min(cells), max(cells)
                if last - first < 3:
                    self.anchor = first
                    self.columns = {row: range(left if row == first else 0, right + 1 if row == last else 9)
                                    for row in range(first, last + 1)}
                    self.compact = True
                    # 初始化只统计库存，即将退出背包。真正选包时才需要跳转轨道。
                    self.view_tops = None
            return items
        if self.view_tops is None:
            self._align()

        def observe(image):
            if self._reward(image) or self._menu(image) is not None:
                return None
            items, locations = [], {}
            for index, top in self.view_tops.items():
                for column in self.columns[index]:
                    item = self.read_cell(image, top, column)
                    if item.name not in PACK_NAMES.values():
                        continue
                    if type(item.count) is not int or item.count < 1 or type(item.bound) is not bool:
                        return None
                    items.append(item)
                    if item.bound is True:
                        locations.setdefault(item.name, []).append((index, column, item))
            return tuple(items), locations

        self.last_items, self.locations = self._wait_view(observe, "[开卡包] 卡包数量或绑定持续未知，不记为0")
        self.selected = None
        self.memory_remaining, self.awaiting_empty = 0, False
        return self.last_items

    def locate_cached(self, faa, targets):
        if not self.compact:
            return super().locate_cached(faa, targets)
        if self.selected is not None and self.selected[1].name in targets and self.memory_remaining > 0:
            return self.selected[0]
        record = next((record for name in targets for record in self.locations.get(name, ())
                       if record[2].count > 0), None)
        if record is None:
            return None
        index, column, expected = record
        if self.view_tops is None:
            self._align()
        if index not in self.view_tops:
            raise RecognitionError("[开卡包] 卡包所在行未确认，不按旧格点击")
        top = self.view_tops[index]
        observed = self._wait_view(lambda image: expected if self.read_cell(image, top, column) == expected else None,
                                   "[开卡包] 新堆图标、数量或绑定与记忆不符，没有使用")
        point = (490 + 49 * column, top + 24)
        self.selected = (point, observed)
        self.memory_remaining, self.awaiting_empty = observed.count, False
        return point

    def confirm_cached_use(self, faa, targets, point):
        """通用入口已确认新奖励窗关闭。装备未整理，后面的堆仍沿用本轮绝对格位。"""
        if self.selected is None or self.selected[0] != tuple(point) or self.selected[1].name not in targets:
            raise RecognitionError("[开卡包] 奖励对应的格位未经核准")
        image = self.transport.capture()
        if self._reward(image) or self._menu(image) is not None:
            return False
        name = self.selected[1].name
        self.memory_remaining -= 1
        if not self.memory_remaining:
            if equipment_cell_empty(image, point[0] - 24, point[1] - 24):
                self.sort(faa, self.control)
                self.scan(faa)
                return True
            if self.compact:
                # 最后一包开完若后堆已自动补位，旧格不能再代表原堆。相同旧图仍按显示滞后处理。
                replacement = self.read_cell(image, point[1] - 24, (point[0] - 490) // 49)
                if replacement.name in PACK_NAMES.values() and replacement.name != name:
                    self.scan(faa)
                    return True
        # locate_cached 总是先取此档首个未耗尽堆。跳过显示滞后的空堆，
        # 否则最后一个包仍显示为1时会再次被选中。
        records = self.locations[name]
        index = next(i for i, (_, _, item) in enumerate(records) if item.count > 0)
        row, col, item = records[index]
        updated = replace(item, count=self.memory_remaining)
        records[index] = row, col, updated
        self.selected = (tuple(point), updated) if self.memory_remaining else None
        return True
