"""用实际滚动距离和整行内容拼接背包，不按截图数量追加行。"""

from dataclasses import dataclass

from function.card_enhancer.runtime.models import CardInfo, CellKind, GridFrame, InventoryRow, RecognitionError, ScrollInfo


class RowAccumulator:
    """从背包顶部开始，为每行建立唯一绝对行号；含相同的重复行和空行。"""

    def __init__(self, first: GridFrame, visible_rows: int):
        """首帧必须已回顶部，否则不能把当前页误当第0行。"""
        if not first.scroll.at_top:
            raise RecognitionError("[强卡识别] [翻页] 没有回到顶部，禁止建立完整背包")
        self.first_phase = first.phase
        self.offset = 0
        self.visible_rows = visible_rows
        self.previous = first
        self.rows = {}
        self._merge(first)

    def _merge(self, frame):
        """同一绝对行覆盖旧观察；内容冲突说明卡片变化或翻页位置有误。"""
        for row in frame.rows:
            position = self.offset + row.top - self.first_phase
            index, remainder = divmod(position, frame.row_height)
            if remainder or index < 0:
                raise RecognitionError("[强卡识别] [翻页] 行坐标不连续，拒绝补造行号")
            existing = self.rows.get(index)
            if existing and existing.signature != row.signature:
                raise RecognitionError(f"[强卡识别] [翻页] 第{index + 1}行重合内容不同，扫描已失效")
            self.rows[index] = InventoryRow(index, row.cells, row.signature)

    def advance(self, frame: GridFrame):
        """由网格相位、滑块位移和重合行共同确定实际距离，无法唯一确定时拒绝合并。"""
        old = self.previous
        if frame.row_height != old.row_height:
            raise RecognitionError("[强卡识别] [翻页] 网格尺寸发生变化")
        bar_delta = frame.scroll.top - old.scroll.top
        if bar_delta <= 0:
            raise RecognitionError("[强卡识别] [翻页] 滚动条未前进，不能当作新页")
        if abs((frame.scroll.bottom - frame.scroll.top) - (old.scroll.bottom - old.scroll.top)) > 1:
            raise RecognitionError("[强卡识别] [翻页] 背包大小或滚动条发生变化，需重新扫描")
        base_delta = (old.phase - frame.phase) % old.row_height
        # 同一箭头在不同背包中移动距离不同：小号3为11px，小号1为142px。
        # 相位只表示整行余数，必须结合滑块和重合行；允许跨整行，但必须保留至少一行重合。
        thumb = old.scroll.bottom - old.scroll.top
        max_shift = (self.visible_rows - 1) * old.row_height
        candidates = []
        for delta in range(base_delta, max_shift + 1, old.row_height):
            if delta == 0:
                continue
            expected_bar_delta = thumb * delta / (self.visible_rows * old.row_height)
            if abs(expected_bar_delta - bar_delta) > 2:
                continue
            overlaps = 0
            valid = True
            for row in frame.rows:
                index, remainder = divmod(self.offset + delta + row.top - self.first_phase, old.row_height)
                previous_row = self.rows.get(index)
                if remainder or index < 0:
                    valid = False
                    break
                if previous_row:
                    overlaps += 1
                    if previous_row.signature != row.signature:
                        valid = False
                        break
            if valid and overlaps:
                candidates.append(delta)
        if len(candidates) != 1:
            raise RecognitionError(f"[强卡识别] [翻页] 实际位移无法唯一确认，可能翻过头或背包已变化: 相位{old.phase}->{frame.phase}, 滑块位移{bar_delta}, 累计{self.offset}, 候选{candidates}")
        self.offset += candidates[0]
        self._merge(frame)
        self.previous = frame

    def finish(self):
        """到底后核对实际行号和七格；已验证的末页边框裁切不当作缺行。"""
        if not self.previous.scroll.at_bottom:
            raise RecognitionError("[强卡识别] [翻页] 尚未到底，不能返回完整背包")
        whole_rows = round(self.offset / self.previous.row_height)
        padding = self.offset - whole_rows * self.previous.row_height
        # 扩容后的一号/二号末页比整行多滚动1px，顶端只裁边框，全部识别区域仍完整。
        # 仅接受已确认的0/1px；配方保留原2px边框容差，其他偏差仍拒绝，不能泛化为忽略末页校验。
        aligned = abs(padding) <= 2 if self.visible_rows == 4 else padding in (0, 1)
        if not aligned:
            raise RecognitionError(f"[强卡识别] [翻页] 末页位置无法对齐完整行：累计{self.offset}px，"
                                   f"行高{self.previous.row_height}px，边框偏移{padding}px，"
                                   f"首尾相位{self.first_phase}/{self.previous.phase}，已记录{len(self.rows)}行")
        expected = whole_rows + self.visible_rows
        if sorted(self.rows) != list(range(expected)):
            raise RecognitionError("[强卡识别] [翻页] 存在漏行或额外行，停止扫描")
        if any(len(row.cells) != 7 for row in self.rows.values()):
            raise RecognitionError("[强卡识别] [翻页] 完整背包存在缺格，不补造卡片或空位")
        return tuple(self.rows[index] for index in range(expected))

    def finish_recipes(self):
        """首个非配方格已确认时返回连续配方前缀，不要求到栏底部、不伪造七格。"""
        if self.previous.recipe_end is None:
            raise RecognitionError("[强卡识别] [配方] 没有确认连续配方段的结束位置")
        top, column = self.previous.recipe_end
        index, remainder = divmod(self.offset + top - self.first_phase, self.previous.row_height)
        if remainder or sorted(self.rows) != list(range(index + 1)):
            raise RecognitionError("[强卡识别] [配方] 边界之前缺行，不能返回部分配方")
        if any(len(self.rows[row].cells) != 7 for row in range(index)) or len(self.rows[index].cells) != column:
            raise RecognitionError("[强卡识别] [配方] 边界之前缺格或边界列不一致")
        return tuple(self.rows[row] for row in range(index + bool(column)))

    def first_card_empty(self):
        """按绝对位置找真正空格；未知卡仍占位，空格之后出现占用则拒绝提前结束。"""
        boundary = None
        for index in sorted(self.rows):
            for column, card in enumerate(self.rows[index].cells):
                if card.kind == CellKind.EMPTY and boundary is None:
                    boundary = (index, column)
                elif boundary is not None and card.kind not in (CellKind.EMPTY, CellKind.VOID):
                    raise RecognitionError("[强卡识别] [空格截止] 空格后仍有卡片或未知占用，不能推定空白尾部")
        return boundary

    def finish_cards_at_empty(self, layout):
        """容量在本次运行中不变；首空之后补逻辑空位，未开放格沿用初始化实扫。

        未观察的行标明空尾推定，不能把该签名或空位当成本次真实截图证据。
        """
        boundary = self.first_card_empty()
        if boundary is None:
            raise RecognitionError("[强卡识别] [空格截止] 没有确认真正空格")
        if ([row.index for row in layout] != list(range(len(layout))) or
                any(len(row.cells) != 7 for row in layout) or
                sorted(self.rows) != list(range(max(self.rows) + 1)) or
                max(self.rows) >= len(layout)):
            raise RecognitionError("[强卡识别] [空格截止] 初始容量或已扫描前缀不完整")
        unopened = False
        for row in layout:
            for card in row.cells:
                if card.kind == CellKind.VOID:
                    unopened = True
                elif unopened:
                    raise RecognitionError("[强卡识别] [空格截止] 初始未开放格不是连续尾部")
        result = []
        for original in layout:
            observed = self.rows.get(original.index)
            if observed is not None:
                if (len(observed.cells) != 7 or any((old.kind == CellKind.VOID) != (new.kind == CellKind.VOID)
                                                  for old, new in zip(original.cells, observed.cells))):
                    raise RecognitionError("[强卡识别] [空格截止] 已开放格边界变化，旧容量失效")
                result.append(observed)
            else:
                cells = tuple(card if card.kind == CellKind.VOID else CardInfo(CellKind.EMPTY)
                              for card in original.cells)
                result.append(InventoryRow(original.index, cells, f"空尾推定:{original.index}"))
        return tuple(result)


@dataclass(frozen=True)
class GridPosition:
    """本轮扫描得到的轨道几何；只用于直接定位，不冒充新的库存快照。"""
    total_rows: int
    visible_rows: int
    row_height: int
    first_phase: int
    scroll: ScrollInfo
    # 到底扫描时记录真实像素行程，不能用整数行数丢弃扩容末页的1px边框位移。
    maximum_offset: int | None = None

    @classmethod
    def from_scan(cls, accumulator, total_rows=None):
        """完整卡包使用真实行数；配方前缀用实际位移校准整栏几何，不扫描材料段。"""
        first, last = accumulator.rows, accumulator.previous
        initial = last.scroll
        thumb = initial.bottom - initial.top
        track = initial.track_bottom - initial.track_top
        if total_rows is None:
            bar_delta = initial.top - initial.track_top
            if bar_delta:
                total_rows = round((track - thumb) * accumulator.offset / (bar_delta * last.row_height) + accumulator.visible_rows)
            else:
                total_rows = round(track * accumulator.visible_rows / thumb)
        if total_rows < accumulator.visible_rows or (first and max(first) >= total_rows):
            raise RecognitionError("[强卡识别] [定位] 滑块校准的行数不能覆盖已读取的配方")
        return cls(total_rows, accumulator.visible_rows, last.row_height, accumulator.first_phase, initial,
                   accumulator.offset if last.scroll.at_bottom else None)

    def rows_in(self, frame):
        """用真实滑块位置和格线相位确定每行绝对位置，量化误差过大就拒绝定位。"""
        thumb = self.scroll.bottom - self.scroll.top
        if (frame.row_height != self.row_height or frame.scroll.track_top != self.scroll.track_top or
                frame.scroll.track_bottom != self.scroll.track_bottom or
                abs(frame.scroll.bottom - frame.scroll.top - thumb) > 1):
            raise RecognitionError("[强卡识别] [定位] 轨道尺寸或滑块变化，旧定位信息已失效")
        maximum = (self.maximum_offset if self.maximum_offset is not None else
                   (self.total_rows - self.visible_rows) * self.row_height)
        travel = self.scroll.track_bottom - self.scroll.track_top - thumb
        expected = 0 if not travel else (frame.scroll.top - frame.scroll.track_top) * maximum / travel
        remainder = (self.first_phase - frame.phase) % self.row_height
        offset = remainder + round((expected - remainder) / self.row_height) * self.row_height
        tolerance = min((self.row_height - 1) / 2, max(2, (maximum / travel * 2 + 2) if travel else 2))
        if offset < 0 or abs(offset - expected) > tolerance:
            raise RecognitionError("[强卡识别] [定位] 滑块位置和网格相位不一致")
        result = {}
        for row in frame.rows:
            index, residual = divmod(offset + row.top - self.first_phase, self.row_height)
            if residual or not 0 <= index < self.total_rows:
                raise RecognitionError("[强卡识别] [定位] 绝对行号超出校准范围")
            result[index] = row
        return result

    def click_y(self, first_row):
        """按目标视图中心计算滑块位置；端点单独处理，避免超出轨道。"""
        if not 0 <= first_row <= self.total_rows - self.visible_rows:
            raise ValueError("目标视图首行超出范围")
        top, bottom = self.scroll.track_top, self.scroll.track_bottom
        if first_row == 0:
            return top + 2
        if first_row == self.total_rows - self.visible_rows:
            return bottom - 1
        return top + (bottom - top) * (2 * first_row + self.visible_rows) // (2 * self.total_rows)
