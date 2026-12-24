"""只读运行状态桥：复用已发生的扫描，不为展示追加游戏操作。"""

from dataclasses import dataclass, replace
from datetime import datetime

import numpy as np

from function.card_enhancer.runtime.models import CellKind, RecognitionError
from function.card_enhancer.runtime.runtime import SynthesisRuntime
from function.card_enhancer.runtime.vision import SLOT_ORIGINS


@dataclass(frozen=True)
class BackpackPicture:
    """按绝对行拼接的BGR像素；首空截止时可复用真实空格样本，明确标记推定格数。"""
    width: int
    height: int
    pixels: bytes
    inferred_empty_cells: int = 0


@dataclass(frozen=True)
class LiveState:
    """保留完整扫描或已确认操作更新的库存；source区分来源，None为尚未初始化。"""
    channel: str
    use_cards: tuple[str, ...]
    rules: tuple
    binding_policy: str
    allow_non_good: bool
    mode: str = "material_rotation"
    enhancement_limit: int = 16
    stages: tuple = ()
    target_card: str | None = None
    use_card_packs: bool = False
    cards: tuple | None = None
    picture: BackpackPicture | None = None
    recipes: tuple | None = None
    spices: tuple | None = None
    clovers: tuple | None = None
    current_main: str | None = None
    current_craft: str | None = None
    blocked_recipes: frozenset[str] = frozenset()
    required_clover: str | None = None
    phase: str = "等待扫描"
    updated_at: str = ""
    cards_at: str = ""
    recipes_at: str = ""
    spices_at: str = ""
    clovers_at: str = ""
    revision: int = 0
    cards_source: str = "完整扫描"
    recipes_source: str = "完整扫描"
    spices_source: str = "完整扫描"
    clovers_source: str = "完整扫描"
    clover_levels: tuple[int, ...] = ()
    enhancement_count: int = 0
    run_elapsed_seconds: float = 0.0
    run_active: bool = False
    packs: tuple | None = None
    packs_at: str = ""
    packs_source: str = "完整扫描"
    allow_unbound_low_clovers: bool = False
    max_unbound_side_star: int = 0

    def scope_plan(self):
        """还原共享范围判定所需字段；路径以不可变的(subs, qualities)元组跨线程传递。"""
        return {"mode": self.mode, "use_cards": self.use_cards, "binding_policy": self.binding_policy,
                "max_unbound_side_star": self.max_unbound_side_star,
                "allow_unbound_low_clovers": self.allow_unbound_low_clovers,
                "allow_non_good_0_9": self.allow_non_good, "enhancement_limit": self.enhancement_limit,
                "use_card_packs": self.use_card_packs, "target_card": self.target_card,
                "stages": [{"subs": subs, "qualities": qualities} for subs, qualities in self.stages]}


class BackpackPictureCollector:
    """沿用绝对像素定位；卡面必须实扫，容量不变时仅可补空尾及原未开放格。"""

    def __init__(self):
        self.pixels, self.coverage = {}, {}

    def record(self, frame, image, offset, first_phase):
        """接收扫描器已确认的重合位移，不按截图张数或卡名推测行号。"""
        if frame.row_height != 57:
            raise RecognitionError("实时背包长图只能接收卡片网格")
        view = image[91:546, 559:902, :3]
        first = offset + 91 - first_phase
        last = first + len(view)
        for index in range(first // 57, (last - 1) // 57 + 1):
            if index < 0:
                raise RecognitionError("实时长图起点落在第一行之前")
            self.pixels.setdefault(index, np.zeros((57, 343, 3), dtype=np.uint8))
            self.coverage.setdefault(index, np.zeros(57, dtype=bool))
            start, end = max(first, index * 57), min(last, (index + 1) * 57)
            self.pixels[index][start - index * 57:end - index * 57] = view[start - first:end - first]
            self.coverage[index][start - index * 57:end - index * 57] = True

    def _fill_empty_tail(self, rows, previous, previous_rows):
        """只用真实空格样本补未扫描空位；未知/占用的卡面像素绝不推定。"""
        old = None
        if (previous is not None and previous_rows is not None and len(previous_rows) == len(rows) and
                previous.width == 343 and previous.height == len(rows) * 57 - 1):
            old = np.zeros((len(rows) * 57, 343, 3), np.uint8)
            old[:-1] = np.frombuffer(previous.pixels, np.uint8).reshape(previous.height, 343, 3)
        empty = None
        for row in rows:
            if row.index in self.coverage and self.coverage[row.index].all():
                for column, card in enumerate(row.cells):
                    if card.kind == CellKind.EMPTY:
                        empty = self.pixels[row.index][:, column * 49:(column + 1) * 49].copy()
                        break
            if empty is not None:
                break
        if empty is None and old is not None:
            for row in previous_rows[:-1]:
                column = next((index for index, card in enumerate(row.cells) if card.kind == CellKind.EMPTY), None)
                if column is not None:
                    empty = old[row.index * 57:(row.index + 1) * 57, column * 49:(column + 1) * 49].copy()
                    break
        inferred = 0
        for row in rows:
            index = row.index
            self.pixels.setdefault(index, np.zeros((57, 343, 3), np.uint8))
            self.coverage.setdefault(index, np.zeros(57, dtype=bool))
            needed = 56 if index == len(rows) - 1 else 57
            missing = ~self.coverage[index][:needed]
            if not missing.any():
                continue
            for column, card in enumerate(row.cells):
                if card.kind == CellKind.EMPTY and empty is not None:
                    tile = empty
                    inferred += 1
                elif (card.kind == CellKind.VOID and old is not None and
                      previous_rows[index].cells[column].kind == CellKind.VOID):
                    tile = old[index * 57:(index + 1) * 57, column * 49:(column + 1) * 49]
                else:
                    raise RecognitionError(f"实时长图第{index + 1}行第{column + 1}格缺实扫像素，禁止补造卡面")
                self.pixels[index][:needed, column * 49:(column + 1) * 49][missing] = tile[:needed][missing]
            self.coverage[index][:needed] = True
        return inferred

    def finish(self, rows, *, empty_tail=False, previous=None, previous_rows=None):
        """核对每行覆盖后冻结像素；最后不可见的1px边框仍不伪造。"""
        inferred = self._fill_empty_tail(rows, previous, previous_rows) if empty_tail else 0
        if not rows or sorted(self.pixels) != list(range(len(rows))):
            raise RecognitionError("实时长图与完整识别行数不一致")
        for index in range(len(rows)):
            needed = 56 if index == len(rows) - 1 else 57
            if not self.coverage[index][:needed].all():
                raise RecognitionError(f"实时长图第{index + 1}行缺少像素")
        image = np.concatenate([self.pixels[index] for index in range(len(rows))])[:-1]
        return BackpackPicture(343, len(image), image.tobytes(), inferred)


class LiveStateFeed:
    """展示错误只告警，不改变原执行器的决策、识别错误和中止规则。"""

    def __init__(self, plan, channel, rules, emit, warn=lambda text: None):
        self.state = LiveState(channel, tuple(plan["use_cards"]), tuple(rules.values()),
                               plan["binding_policy"], plan["allow_non_good_0_9"], plan["mode"],
                               enhancement_limit=plan["enhancement_limit"], target_card=plan.get("target_card"),
                               use_card_packs=plan["use_card_packs"],
                               max_unbound_side_star=plan.get("max_unbound_side_star", 0),
                               allow_unbound_low_clovers=plan.get("allow_unbound_low_clovers", False),
                               clover_levels=tuple(stage["clover_level"] for stage in plan["stages"]),
                               stages=tuple((tuple(stage["subs"]), tuple(stage.get("qualities", ()))) for stage in plan["stages"]))
        self.emit, self.warn = emit, warn

    def update(self, **changes):
        """发布不可变快照；显示失败不允许影响已经提交的制作或强化收尾。"""
        stamp = datetime.now().strftime("%H:%M:%S")
        for inventory in ("cards", "recipes", "spices", "clovers", "packs"):
            if inventory in changes:
                changes[inventory + "_at"] = stamp
        self.state = replace(self.state, **changes, revision=self.state.revision + 1, updated_at=stamp)
        try:
            self.emit(self.state)
        except Exception as error:
            self.warn(f"[强卡测试] [实时状态] 显示通知失败，执行规则未改变：{error}")

    def action(self, planner, action):
        """只读取调度结果，不自行调用next_action，也不推进游标。"""
        from function.card_enhancer.runtime.b_planner import CraftAction, EnhanceAction, StopAction
        from function.card_enhancer.runtime.policy import CLOVER_NAMES
        from function.card_enhancer.runtime.card_packs import PackAction
        craft, clover = None, None
        if isinstance(action, CraftAction):
            craft, phase = action.name, "制作中"
        elif isinstance(action, EnhanceAction):
            level = planner.plan["stages"][action.selected[0].card.star]["clover_level"]
            clover, phase = CLOVER_NAMES.get(level), "强化中"
        elif isinstance(action, PackAction):
            phase = f"开{action.star}星卡包"
        else:
            phase = action.reason if isinstance(action, StopAction) else "运行中"
        self.update(current_main=planner.current_main, current_craft=craft,
                    blocked_recipes=frozenset(planner.blocked_recipes), required_clover=clover, phase=phase)


class ObservedSynthesisRuntime(SynthesisRuntime):
    """UI专用只读适配器；原有扫描及所有点击仍由SynthesisRuntime执行。"""

    def __init__(self, *args, state_feed, **kwargs):
        super().__init__(*args, **kwargs)
        self.state_feed = state_feed

    def scan_cards(self, **kwargs):
        """在原扫描回调里收集像素；中途失败仍保留上一份完整快照。"""
        collector = BackpackPictureCollector()
        supplied = kwargs.pop("on_frame", None)
        display_error = None

        def observe(frame, image, offset, first_phase):
            """展示采样失败仅停用本次长图，用户显式证据回调仍保持原异常语义。"""
            nonlocal display_error
            if supplied is not None:
                supplied(frame, image, offset, first_phase)
            if display_error is None:
                try:
                    collector.record(frame, image, offset, first_phase)
                except Exception as error:
                    display_error = error

        rows = super().scan_cards(on_frame=observe, **kwargs)
        picture = None
        try:
            if display_error is not None:
                raise display_error
            picture = collector.finish(rows, empty_tail=self.last_card_scan_shortened,
                                       previous=self.state_feed.state.picture, previous_rows=self.state_feed.state.cards)
        except Exception as error:
            self.state_feed.warn(f"[强卡测试] [实时状态] 本次长图不可用，识别表仍有效：{error}")
        source = "首空截止扫描（空白尾部按容量推定）" if self.last_card_scan_shortened else "完整扫描"
        self.state_feed.update(cards=rows, picture=picture, cards_source=source)
        return rows

    def scan_recipes(self, **kwargs):
        """仅完整配方段返回后更新，不展示工作台暂放造成的局部扣减。"""
        rows = super().scan_recipes(**kwargs)
        self.state_feed.update(recipes=rows, recipes_source="完整扫描")
        return rows

    def scan_item_bar(self, mode, max_steps=100):
        """覆盖单次模块内部的香料/草重扫，展示与决策共用同一库存。"""
        items = super().scan_item_bar(mode, max_steps)
        name = "spices" if mode == "spice" else "clovers"
        self.state_feed.update(**{name: items, name + "_source": "完整扫描"})
        return items

    def _publish_inventory_cache(self, *, craft=False, selected=None):
        """发布已确认操作的账本；推导长图沿用实扫卡格，主卡使用刚刚的结果槽像素。"""
        cache = self.inventory_cache
        if craft:
            self.state_feed.update(recipes=cache.recipes, spices=cache.spices,
                                   recipes_source="按实际产量更新", spices_source="按实际产量更新")
            return
        picture = None
        try:
            picture = enhancement_picture(self.state_feed.state.picture, self.state_feed.state.cards,
                                          selected, self._last_enhancement_result_image)
        except Exception as error:
            # 推导图缺像素不触发额外全扫，也不能把旧的卡面配上新的识别表冒充当前库存。
            self.state_feed.warn(f"[强卡测试] [实时状态] 强化后长图更新失败，保留新账本但不显示旧图：{error}")
        self.state_feed.update(cards=cache.cards, picture=picture, clovers=cache.clovers,
                               cards_source="扫描＋已确认强化更新", clovers_source="按已确认强化扣减")


def enhancement_picture(picture, rows, selected, result_image):
    """保持原位更新主卡像素并移除副卡格；不会从卡片资源伪造星级或绑定角标。"""
    if picture is None or rows is None:
        return None
    if picture.width != 343 or picture.height != len(rows) * 57 - 1:
        raise RecognitionError("强化事件与实扫长图尺寸不符")
    pixels = np.zeros((len(rows) * 57, 343, 3), dtype=np.uint8)
    pixels[:-1] = np.frombuffer(picture.pixels, dtype=np.uint8).reshape(picture.height, picture.width, 3)
    cells = [card for row in rows for card in row.cells]
    tiles = [pixels[index // 7 * 57:index // 7 * 57 + 57,
                    index % 7 * 49:index % 7 * 49 + 49].copy() for index in range(len(cells))]
    empty = next((tiles[index] for index, card in enumerate(cells) if card.kind == CellKind.EMPTY), None)
    if empty is None:
        # 原满背包缺少真实空格像素，暂停长图展示而非画出伪造的“实扫”空格。
        return None
    indices = [value.row * 7 + value.column for value in selected]
    x, y = SLOT_ORIGINS[0]
    tiles[indices[0]] = result_image[y:y + 57, x:x + 49, :3].copy()
    opened = [index for index, card in enumerate(cells) if card.kind != CellKind.VOID]
    remaining = [tile for index, tile in enumerate(tiles) if cells[index].kind != CellKind.VOID and index not in indices[1:]]
    remaining.extend(empty.copy() for _ in indices[1:])
    for index, tile in zip(opened, remaining):
        pixels[index // 7 * 57:index // 7 * 57 + 57, index % 7 * 49:index % 7 * 49 + 49] = tile
    return BackpackPicture(343, len(pixels) - 1, pixels[:-1].tobytes(), picture.inferred_empty_cells)
