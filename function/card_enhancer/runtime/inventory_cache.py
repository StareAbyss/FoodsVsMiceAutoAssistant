"""本次运行的库存账本；从完整扫描建账，只按已确认操作更新，不按点击次数扣减。"""

from dataclasses import dataclass, replace

from function.card_enhancer.runtime.models import CardInfo, CellKind, InventoryRow, RecognitionError
from function.card_enhancer.runtime.policy import SelectedCard
from function.card_enhancer.runtime.reconciliation import compare_card_inventory


def enhanced_main_selection(rows, selected, after_main):
    """从已确认用卡位置追踪同一实物的新格位，不在同名同星卡之间重新猜选。

    Args:
        rows: 本次强化前的完整逻辑账本，含原主卡和全部副卡。
        selected: 已核验的主副卡物理位置，主卡排在首位。
        after_main: 强化槽中已确认的实际主卡结果。

    Returns:
        SelectedCard: 副卡删除前移后，此张主卡的新逻辑位置与真实属性。
    """
    positions = [index for index, card in enumerate(card for row in rows for card in row.cells)
                 if card.kind != CellKind.VOID]
    original = selected[0].row * 7 + selected[0].column
    preceding = sum(value.row * 7 + value.column < original for value in selected[1:])
    position = positions[positions.index(original) - preceding]
    return SelectedCard(position // 7, position % 7, after_main)


def enhancement_inventory(rows, selected, after_main):
    """保留主卡原位更新属性，再删除副卡并前移；不按星级或绑定重新排序。

    Args:
        rows: 完整七列逻辑背包；连续运行时包含已确认留在槽内的主卡。
        selected: 按主卡、副卡顺序记录的物理行列，不能重复。
        after_main: 提交结束后从主卡槽识别的真实结果。

    Returns:
        tuple[InventoryRow, ...]: 同容量的新账本；未开放格保持原位置，尾部补已开放空格。

    Raises:
        RecognitionError: 位置或身份不一致、结果未知或星级变化不符合强化规则。
    """
    compare_card_inventory(rows, rows)
    if not 2 <= len(selected) <= 4:
        raise RecognitionError("[强卡测试] [库存记账] 主副卡数量无效")
    cells = [card for row in rows for card in row.cells]
    positions = [value.row * 7 + value.column for value in selected]
    if len(set(positions)) != len(positions) or any(not 0 <= value.column < 7 or value.row < 0 for value in selected):
        raise RecognitionError("[强卡测试] [库存记账] 卡片位置重复或越界")
    fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)
    for value, index in zip(selected, positions):
        if index >= len(cells) or fields(cells[index]) != fields(value.card) or value.card.kind != CellKind.CARD:
            raise RecognitionError("[强卡测试] [库存记账] 本次用卡与账本位置不符")
    main = selected[0].card
    legal_stars = (main.star + 1, main.star - 1 if main.star >= 6 else main.star)
    if (after_main.kind != CellKind.CARD or after_main.precise_name != main.precise_name or
            after_main.star not in legal_stars or type(after_main.bound) is not bool):
        raise RecognitionError("[强卡测试] [库存记账] 未确认主卡合法结果")
    cells[positions[0]] = after_main
    open_positions = [index for index, card in enumerate(cells) if card.kind != CellKind.VOID]
    values = [card for index, card in enumerate(cells) if card.kind != CellKind.VOID and index not in positions[1:]]
    values.extend(CardInfo(CellKind.EMPTY) for _ in positions[1:])
    for index, card in zip(open_positions, values):
        cells[index] = card
    return tuple(InventoryRow(row.index, tuple(cells[row.index * 7:row.index * 7 + 7]), "按已确认强化更新") for row in rows)


def subtract_stack(items, selected, amount, index=None):
    """只扣本批实际选中的一个堆叠；归零移除，不能向别的绑定或种类借数量。"""
    if type(amount) is not int or amount < 0:
        raise RecognitionError("[强卡测试] [库存记账] 扣减数量必须为非负整数")
    values = list(items)
    try:
        index = values.index(selected) if index is None else index
        if not 0 <= index < len(values) or values[index] != selected:
            raise ValueError("指定源堆叠与实物不符")
    except ValueError as error:
        raise RecognitionError("[强卡测试] [库存记账] 选中堆叠不在本次账本") from error
    if type(selected.count) is not int or type(selected.bound) is not bool or selected.count < amount:
        raise RecognitionError("[强卡测试] [库存记账] 已确认消耗超过堆叠余量，不生成负库存")
    if amount == selected.count:
        values.pop(index)
    else:
        values[index] = replace(selected, count=selected.count - amount)
    return tuple(values)


@dataclass
class InventoryCache:
    """一个账号的数量账本；刷新/未知操作重建，已确认周期重进只令卡片位置失效。"""
    cards: tuple
    recipes: tuple
    spices: tuple
    clovers: tuple

    def crafted(self, rows, recipe, spice, actual, recipe_index=None, spice_index=None):
        """先核算两个堆叠，全部有效才提交；actual来自制卡后的完整背包差异。"""
        flattened = tuple(item for row in self.recipes for item in row.cells)
        remaining = subtract_stack(flattened, recipe, actual, recipe_index)
        recipes = tuple(InventoryRow(index // 7, remaining[index:index + 7], "按实际制卡产量更新")
                        for index in range(0, len(remaining), 7))
        spices = subtract_stack(self.spices, spice, actual * 5, spice_index) if spice is not None else self.spices
        self.cards, self.recipes, self.spices = rows, recipes, spices

    def enhanced(self, selected, after_main, clover):
        """全部副卡槽清空且主卡结果稳定后才记一次；四叶草扣所选堆叠的一份。"""
        cards = enhancement_inventory(self.cards, selected, after_main)
        clovers = subtract_stack(self.clovers, clover, 1) if clover is not None else self.clovers
        self.cards, self.clovers = cards, clovers
