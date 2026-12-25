"""强卡单步识别的数据；未知状态不能冒充空格、0星或不绑定。"""

from dataclasses import dataclass
from enum import StrEnum


class PageKind(StrEnum):
    UNKNOWN = "未知页面"
    PRODUCE = "卡片制作"
    ENHANCE = "卡片强化"


class CellKind(StrEnum):
    CARD = "卡片"
    EMPTY = "空格"
    VOID = "未开放格子"
    UNKNOWN = "占用但未识别"


class PopupKind(StrEnum):
    NONE = "无弹窗"
    PROCESSING = "请求提交中"
    BIND_CARD = "绑定防御卡"
    BIND_CLOVER = "绑定四叶草"
    BIND_BOTH = "绑定防御卡和四叶草"
    UNKNOWN = "未知弹窗"


class ButtonKind(StrEnum):
    READY = "可点击"
    DISABLED = "不可点击"
    UNKNOWN = "未识别"


@dataclass(frozen=True)
class CardInfo:
    """一张真实卡的识别结果；precise_name保留转职后缀。"""
    kind: CellKind
    precise_name: str | None = None
    star: int | None = None
    bound: bool | None = None
    score: float = 0.0


@dataclass(frozen=True)
class ItemInfo:
    """配方、香料、草或材料；槽内不显示数量时为None，库存不默认成1。"""
    name: str | None
    count: int | None
    bound: bool | None
    empty: bool = False


@dataclass(frozen=True)
class ProductionState:
    """新截图中的制作台；材料数量读不清不等于材料不足或数量为1。"""
    recipe: ItemInfo
    spice: ItemInfo
    materials: tuple[ItemInfo, ...]
    button: ButtonKind


@dataclass(frozen=True)
class GridRow:
    """一行内容及画面坐标；配方边界行可不足七格，signature用于核对重合行。"""
    top: int
    cells: tuple[CardInfo | ItemInfo, ...]
    signature: str


@dataclass(frozen=True)
class ScrollInfo:
    """实际滚动条位置；缺少可确认的滑块时扫描会拒绝建立完整数据。"""
    top: int
    bottom: int
    track_top: int
    track_bottom: int

    @property
    def at_top(self):
        return self.top == self.track_top

    @property
    def at_bottom(self):
        return self.bottom == self.track_bottom


@dataclass(frozen=True)
class GridFrame:
    """一次截图解析结果，不能直接把每帧的行追加到完整背包中。"""
    phase: int
    row_height: int
    scroll: ScrollInfo
    rows: tuple[GridRow, ...]
    # 配方段提前结束的位置：(屏幕行顶, 列号)。该格及后续格不属于返回的配方。
    recipe_end: tuple[int, int] | None = None


@dataclass(frozen=True)
class InventoryRow:
    """绝对行号从0开始；卡片保留七格，配方末行仅保留真正的配方前缀。"""
    index: int
    cells: tuple[CardInfo | ItemInfo, ...]
    signature: str

    @property
    def first(self):
        return self.cells[0]


class RecognitionError(RuntimeError):
    """识别或翻页无法可靠确认；不返回假装完整的背包数据。"""


class InventoryLayoutChanged(RecognitionError):
    """提交前发现物理位置变化；未消耗时可取回槽内卡并重新扫描，不能按旧格点击。"""


class RuntimeStopped(RuntimeError):
    """已停止本次强卡操作，调用方必须结束当前线程工作。"""


SUBMISSION_TIMEOUT = 10.0


class SubmissionUnconfirmed(RuntimeStopped):
    """已发出消费请求但无法确认是否生效，连续执行时只允许刷新后重新建账。"""

    def __init__(self, operation, message):
        self.operation = operation
        super().__init__(message)


class SubmissionTimedOut(SubmissionUnconfirmed):
    """单次消费提交达到总时限。"""

    def __init__(self, operation, seconds):
        self.seconds = seconds
        super().__init__(operation, f"[强卡测试] [提交超时] 单次{operation}提交后{seconds:g}秒仍未完成，结果未知")


class RecoveryFailed(RuntimeStopped):
    """FAA刷新或密码验证明确失败；即使FAA发出END，也不能误报为用户主动中止。"""
