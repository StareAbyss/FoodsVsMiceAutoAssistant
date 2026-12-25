"""合成屋滚动轨道定位：复用FAA动作队列，不逐次点箭头查找目标。"""

from function.card_enhancer.runtime.models import PageKind, RecognitionError, CardInfo, InventoryLayoutChanged
from function.card_enhancer.runtime.enhancement_timing import VIEW_TIMEOUT
from function.card_enhancer.runtime.visual_wait import VisualWaitTimedOut


class GridNavigationMixin:
    """依赖运行器的截图及稳定网格接口；保留定位后的实物核验职责。"""

    def _grid_observation(self, mode, recipe_prefix=False, timeout=VIEW_TIMEOUT, changed_from=None):
        """等待新帧网格可读；页签先刷新时不复用旧图，不强制等待两帧整网格。"""
        def observe(image):
            try:
                frame = (self.vision.grid_frame(image, mode, recipe_prefix=True) if recipe_prefix else
                         self.vision.grid_frame(image, mode))
            except RecognitionError:
                return None
            return (frame, image) if changed_from is None or frame.scroll != changed_from else None

        return self._wait_visual(observe, page=PageKind.ENHANCE if mode == "card" else PageKind.PRODUCE,
                                 timeout=timeout, message="[强卡测试] [网格] 网格持续不可读或滑块未变化，未重复点击",
                                 evidence="grid_unreadable")

    def _scroll_grid(self, mode, y, old, recipe_prefix=False, timeout=3.0, stable=True):
        """只发送一次滚动点击，等待实际滑块变化及两帧稳定；超时不反复入队。"""
        self._observation(PageKind.ENHANCE if mode == "card" else PageKind.PRODUCE)
        self._click(910, y)
        # 同一截止覆盖移动及可读性，不嵌套多个各自3秒的等待。
        if stable:
            return self._stable_grid(mode, timeout=timeout, recipe_prefix=recipe_prefix, changed_from=old.scroll)
        return self._grid_observation(mode, recipe_prefix, timeout=timeout, changed_from=old.scroll)

    def _top_grid(self, mode, max_steps=3, recipe_prefix=False, stable=True):
        """直接点轨道顶部；靠顶点击会落入滑块时用上箭头校正，最多三次。"""
        frame, image = (self._stable_grid(mode, recipe_prefix=recipe_prefix) if stable else
                        self._grid_observation(mode, recipe_prefix))
        for _ in range(max_steps):
            if frame.scroll.at_top:
                return frame, image
            top = frame.scroll.track_top
            y = 98 if frame.scroll.top <= top + 3 else top + 2
            frame, image = self._scroll_grid(mode, y, frame, recipe_prefix, stable=stable)
        if frame.scroll.at_top:
            return frame, image
        raise RecognitionError("[强卡测试] [翻页] 快速回顶后仍未对齐真实顶部")

    def _forward_grid(self, mode, frame, recipe_prefix=False):
        """卡片约翻四分之三页、配方半页，留下完整重合行供原拼接器校验。"""
        thumb = frame.scroll.bottom - frame.scroll.top
        y = frame.scroll.top + (thumb * 5 // 4 if mode == "card" else thumb)
        y = min(y, frame.scroll.track_bottom - 1)
        # 极短滑块的整数取整可能把点击留在滑块里，此时仅用已验证的下箭头前进。
        if y < frame.scroll.bottom:
            y = 538 if mode == "card" else 277
        return self._scroll_grid(mode, y, frame, recipe_prefix)

    def _confirm_grid_cell(self, mode, row_index, column, expected, row, image, *, recipe_count_limit=None):
        """点击前确认目标格；暂时读不清只重拍，持续变化才让上层安全重扫。"""
        def matches(row):
            if column >= len(row.cells):
                return False
            actual = row.cells[column]
            if isinstance(expected, CardInfo):
                fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)
                return fields(actual) == fields(expected)
            if mode == "recipe" and recipe_count_limit is not None:
                # 服务器卡顿可能吞掉制作操作。多出的余量只用于核对，不能提前增加本轮预算。
                return (not actual.empty and actual.name == expected.name and actual.bound is expected.bound
                        and type(actual.count) is int and expected.count <= actual.count <= recipe_count_limit)
            return actual == expected

        if matches(row):
            return row, image  # 定位已完成40/20等待，复用同帧的实际格，不再重复拍。
        if mode not in self._grid_positions:
            raise RecognitionError("[强卡测试] [定位] 背包位置内容变化且缺少轨道记忆，不点击旧位置")

        def observe(image):
            try:
                frame = self.vision.grid_frame(image, mode)
                rows = self._grid_positions[mode].rows_in(frame)
            except RecognitionError:
                return None
            row = rows.get(row_index)
            return (row, image) if row is not None and matches(row) else None

        try:
            return self._wait_visual(observe, page=PageKind.ENHANCE if mode == "card" else PageKind.PRODUCE,
                                     timeout=VIEW_TIMEOUT, message="[强卡测试] [定位] 背包格持续与记忆不符，不点击旧位置")
        except VisualWaitTimedOut as error:
            if mode == "card":
                raise InventoryLayoutChanged(str(error)) from error
            raise

    def _locate_grid_row(self, mode, row_index, following_rows=()):
        """当前能看到就复用；否则按目标行直接定位，优先兼顾后续待取卡。

        Args:
            mode: card或recipe。
            row_index: 最近一次扫描记录的绝对行号，从0开始。
            following_rows: 同次放卡后续目标的绝对行，顺序保持不变。

        Returns:
            tuple: 目标GridRow及定位后的原始截图；调用方仍需核对目标格实物。

        Raises:
            RecognitionError: 轨道变化、相位不能校准或目标行无法完整显示。
        """
        if mode not in self._grid_positions:
            self.scan_cards() if mode == "card" else self.scan_recipes()
        position = self._grid_positions[mode]
        if not 0 <= row_index < position.total_rows:
            raise RecognitionError("[强卡测试] [定位] 目标行超出当前栏范围")
        frame, image = self._grid_observation(mode)
        try:
            current = position.rows_in(frame)
        except RecognitionError:
            self._grid_positions.pop(mode, None)
            raise
        if row_index in current:
            return current[row_index], image

        # 轨道点击存在像素取整，视口末行可能只显示一部分；不要把目标压在最后一行。
        # 预留一行能减少“先跳一次才发现目标未完整显示，再校正”的额外点击。
        # 最末行没有空间再预留一行，只能使用末页；否则候选范围会倒置而无法定位末行。
        minimum = min(max(row_index - position.visible_rows + 2, 0), position.total_rows - position.visible_rows)
        maximum = min(row_index, position.total_rows - position.visible_rows)
        def score(start):
            """优先同时显示按顺序要取的后续卡，同分时尽量少移动视图。"""
            covered = 0
            for row in following_rows:
                if not start <= row < start + position.visible_rows:
                    break
                covered += 1
            return covered, -abs(start - min(current))
        start = max(range(minimum, maximum + 1), key=score)
        for _ in range(2):
            if start == 0:
                frame, image = self._top_grid(mode, stable=False)
            else:
                y = position.click_y(start)
                # 直接点击当前滑块不会移动，先跳远端。已经包含目标时前面已返回。
                if frame.scroll.top <= y < frame.scroll.bottom:
                    far_y = frame.scroll.track_top + 2 if 2 * start >= position.total_rows - position.visible_rows else frame.scroll.track_bottom - 1
                    frame, image = self._scroll_grid(mode, far_y, frame, stable=False)
                frame, image = self._scroll_grid(mode, y, frame, stable=False)
            actual = position.rows_in(frame)
            if row_index in actual:
                return actual[row_index], image
            # 视口两端可能不足完整卡格，将目标放到尽量靠前的位置后只校正一次。
            start = min(row_index, position.total_rows - position.visible_rows)
        raise RecognitionError("[强卡测试] [定位] 直接跳转后目标行仍未完整显示")
