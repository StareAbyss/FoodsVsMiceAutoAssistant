"""比较完整背包快照，区分真实数量变化与卡槽清空，不猜测副卡消耗。"""

from collections import Counter
from dataclasses import dataclass

from function.card_enhancer.runtime.models import CellKind, InventoryRow, RecognitionError


@dataclass(frozen=True)
class CardAmount:
    """同卡面、星级和绑定的实际增减数量；不是强卡方案配置字段。"""
    precise_name: str
    star: int
    bound: bool
    count: int


@dataclass(frozen=True)
class InventoryDifference:
    """两份完整库存的变化（实扫或已确认事件记账），新增/减少均为正数条目。"""
    before_count: int
    after_count: int
    added: tuple[CardAmount, ...]
    removed: tuple[CardAmount, ...]


@dataclass(frozen=True)
class ItemAmount:
    """指定种类物品按名称、绑定的实际增减份数。"""
    name: str
    bound: bool
    count: int


@dataclass(frozen=True)
class ItemDifference:
    """取回槽内预留物后比较指定物品，不能将临时扣入卡槽当作消耗。"""
    added: tuple[ItemAmount, ...]
    removed: tuple[ItemAmount, ...]


def compare_item_inventory(before, after, names):
    """比较明确指定的物品，不将香料栏中的未知非香料误算为道具消耗。

    名称匹配但数量/绑定未知时拒绝计数；未识别名称可能遮蔽所需物品的风险
    由选择阶段的库存识别和最终卡片产量复核控制，不宣称统计了所有未知物品。
    """
    names = set(names)
    def count_items(values):
        """配方接受连续前缀行（末行可不足七格），香料/草接受横栏，保留同名不同绑定。"""
        counts = Counter()
        for value in values:
            for item in value.cells if isinstance(value, InventoryRow) else (value,):
                if item.empty or item.name not in names:
                    continue
                if type(item.count) is not int or item.count < 0 or type(item.bound) is not bool:
                    raise RecognitionError("[强卡测试] [物品复核] 指定物品数量或绑定未知，不能确认消耗")
                counts[(item.name, item.bound)] += item.count
        return counts
    previous, following = count_items(before), count_items(after)
    return ItemDifference(tuple(ItemAmount(*key, count) for key, count in sorted((following - previous).items())),
                          tuple(ItemAmount(*key, count) for key, count in sorted((previous - following).items())))


def compare_card_inventory(before_rows, after_rows):
    """对比操作前后完整背包，不能把暂时放在卡槽中的卡片算作已消耗。

    Args:
        before_rows: 操作前完整实扫或已确认事件更新的库存，四槽须为空。
        after_rows: 取回所有槽内卡后全扫的完整结果，或按已确认强化结果更新的完整账本。
            操作期间须独占账号，不允许夹杂用户或其他任务的操作；比较函数本身不验证来源。

    Returns:
        InventoryDifference: 总数量及按卡面、星级、绑定拆分的增减。
            单张升星表示原星级减少1、新星级增加1，不等于副卡减少。

    Raises:
        RecognitionError: 快照缺行、不足七列，或声称已识别的卡缺少必要属性。
    """
    def count_cards(rows):
        """未知卡计入物理占用但不参与用卡数量差异，不因游戏新增卡片阻断已知卡。"""
        if not rows or [row.index for row in rows] != list(range(len(rows))):
            raise RecognitionError("[强卡测试] [背包复核] 快照缺行，不能比较实物数量")
        counts = Counter()
        occupied = 0
        for row in rows:
            if len(row.cells) != 7:
                raise RecognitionError("[强卡测试] [背包复核] 每行必须保留七格")
            for card in row.cells:
                if card.kind in (CellKind.EMPTY, CellKind.VOID):
                    continue
                occupied += 1
                if card.kind == CellKind.UNKNOWN:
                    continue
                if card.kind != CellKind.CARD or card.precise_name is None or card.star is None or card.bound is None:
                    raise RecognitionError("[强卡测试] [背包复核] 存在未知卡，不能确认具体增减")
                counts[(card.precise_name, card.star, card.bound)] += 1
        return counts, occupied

    before, before_count = count_cards(before_rows)
    after, after_count = count_cards(after_rows)
    return InventoryDifference(before_count, after_count,
                               tuple(CardAmount(*key, count) for key, count in sorted((after - before).items())),
                               tuple(CardAmount(*key, count) for key, count in sorted((before - after).items())))
