"""实时状态只读页面；数量来自运行快照，不触发扫描、不写入方案。"""

import os
import time
from functools import lru_cache
from math import floor

import numpy as np

from PyQt6.QtCore import QEvent, QRect, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLayout, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from function.globals.get_paths import PATHS
from function.card_enhancer.runtime.models import CellKind
from function.card_enhancer.runtime.policy import (
    CLOVER_NAMES, allows_clover_fallback, binding_allowed, can_make_material, can_make_recipe, card_scope_reason,
    is_completed_card, material_source_hint,
)
from function.card_enhancer.runtime.vision import SPICE_LEVELS
from function.card_enhancer.runtime.card_packs import PACK_NAMES


QUALITY_LABELS = {"good": "好卡", "medium": "中卡", "bad": "差卡"}
YELLOW, RED = "#dfb63e", "#e36767"
TARGET_COLORS = {"强化目标": "#67a8dc", "制作目标": "#69c49a"}
STATUS_LABELS = {"强化目标": "强化", "制作目标": "制作", "素材不足": "不足",
                 "数量不足": "不足", "配方耗尽": "耗尽"}
# 状态横幅全部叠在40×50卡面内，不再为外框、叉号或卡面下的提示额外留高。
# 道具原图有44和49两种边长，按最大图四周各留1px，配方与道具共用七列。
TILE_WIDTH, CARD_TILE_HEIGHT, ITEM_TILE_HEIGHT, TILE_GAP = 51, 68, 51, 0
RESOURCE_COLUMNS = 7


def inventory_count(items, name, bound=None):
    """按名称和绑定状态汇总已识别的堆叠，不把未知占用当作耗尽。

    Args:
        items: 已扫描的道具tuple，None表示尚未扫描。
        name: 正式资源名称。
        bound: True/False分绑定行，None为全绑定类型合计。

    Returns:
        int | None: 已识别的份数。未扫描、同名堆叠信息不全或无法确认耗尽时返回 None。
    """
    if items is None:
        return None
    total = 0
    has_unidentified = False
    for item in items:
        if item.empty:
            continue
        if bound is not None and type(item.bound) is bool and item.bound != bound:
            continue
        if item.name is None:
            # 香料栏也会出现非香料。未知格不抹掉已识别的数量，但可能遮住尚未识别的库存。
            has_unidentified = True
            continue
        if item.name != name:
            continue
        if type(item.count) is not int or item.count < 0 or (bound is not None and type(item.bound) is not bool):
            return None
        total += item.count
    return None if has_unidentified and total == 0 else total


@lru_cache(maxsize=1)
def _item_templates():
    """高级道具复用运行器已有的小模板包，不依赖外部旧工程目录。"""
    path = os.path.join(PATHS["card_enhancer_resources"], "templates.npz")
    try:
        with np.load(path) as templates:
            return {key[5:]: templates[key] for key in templates.files if key.startswith("item_")}
    except (OSError, ValueError):
        # 仅展示图标缺失，不补造图案，也不影响游戏识别器自己的资源异常处理。
        return {}


def status_pixmap(name, kind):
    """优先用FAA本地图像，缺失的高级道具使用同一运行器模板包。"""
    if kind == "card":
        paths = [os.path.join(PATHS["image"]["card"], "准备房间", name + "-0.png")]
    else:
        paths = [os.path.join(PATHS["image"]["item"], "战利品", "强化道具", name + ".png")]
        if kind == "pack":
            level = next(level for level, value in PACK_NAMES.items() if value == name)
            paths = [os.path.join(PATHS["card_enhancer_resources"], f"pack_{level}.png")]
    for path in paths:
        if os.path.isfile(path):
            return QPixmap(path)
    if kind != "card" and (template := _item_templates().get(name)) is not None:
        height, width, channels = template.shape
        image = QImage(template.tobytes(), width, height, width * channels,
                       QImage.Format.Format_ARGB32 if channels == 4 else QImage.Format.Format_BGR888).copy()
        return QPixmap.fromImage(image)
    return QPixmap()


@lru_cache(maxsize=1)
def binding_badge_pixmap():
    """复用FAA游戏道具左下绑定角标；只用于展示，不改变识别或库存数据。"""
    return QPixmap(os.path.join(PATHS["image"]["item"], "物品-绑定角标-战利品.png"))


class StatusTile(QWidget):
    """固定窄卡块；目标和不足状态直接覆盖卡面，不改变行高。"""

    def __init__(self, name, kind, parent=None):
        super().__init__(parent)
        self.name, self.kind = name, kind
        self.pixmap = status_pixmap(name, kind)
        self.setFixedSize(TILE_WIDTH, CARD_TILE_HEIGHT if kind == "card" else ITEM_TILE_HEIGHT)
        self.count = None
        self.bound = None
        self.allowed = True
        self.reason = ""
        self.status_color = None
        self.targets = ()

    def set_status(self, count, *, allowed=True, reason="", status_color=None, targets=(), tooltip="", bound=None):
        """更新只读状态；蒙版和横幅不改变卡块尺寸及排序。"""
        self.count, self.allowed = count, allowed
        # 不在本次使用范围的资源只灰显及保留数量，不叠不足提示或目标横幅。
        self.reason = reason if allowed else ""
        self.bound = bound
        self.status_color, self.targets = (status_color, targets) if allowed else (None, ())
        self.setToolTip(tooltip or self.name)
        self.update()

    def fitted_font(self, text, width, maximum=12):
        """按Qt实际文字宽度缩小，完整保留卡名而不强制省略。"""
        font = self.font()
        for size in range(maximum, 0, -1):
            font.setPixelSize(size)
            if QFontMetrics(font).horizontalAdvance(text) <= width:
                break
        return font

    def image_rect(self):
        """保留原图大小，只有超出格子的资源才等比缩小。"""
        box = QSize(40, 50) if self.kind == "card" else QSize(49, 49)
        size = box if self.pixmap.isNull() else self.pixmap.size()
        if size.width() > box.width() or size.height() > box.height():
            size = size.scaled(box, Qt.AspectRatioMode.KeepAspectRatio)
        top = 4 if self.kind == "card" else 1
        return QRect((self.width() - size.width()) // 2, top + (box.height() - size.height()) // 2,
                     size.width(), size.height())

    def status_banners(self):
        """返回卡面中央的文字、颜色和横幅范围；多状态分行且避开数量角标。"""
        lines = [(target, TARGET_COLORS[target]) for target in self.targets]
        if self.reason:
            lines.append((self.reason, self.status_color or "#aeb6c0"))
        if not lines:
            return ()
        card = self.image_rect()
        # 数量描边也需要1px空间；三条状态同时出现时，上移横幅而不覆盖数量。
        bottom = min(card.bottom() - 1, floor(self.quantity_path().boundingRect().top()) - 2)
        font = self.fitted_font("不足", card.width() - 2, 14)
        height = min(QFontMetrics(font).height() + 2, (bottom - card.top()) // len(lines))
        top = max(card.top() + 1, min(card.center().y() - len(lines) * height // 2,
                                     bottom - len(lines) * height + 1))
        return tuple((STATUS_LABELS.get(text, text), color, QRect(card.left(), top + index * height, card.width(), height))
                     for index, (text, color) in enumerate(lines))

    def status_font(self, text, rect):
        """两字横幅放大到14px，多状态时按卡面剩余高度适配，不盖住数量。"""
        font = self.fitted_font(text, rect.width() - 2, 14)
        while QFontMetrics(font).height() > rect.height() - 2 and font.pixelSize() > 1:
            font.setPixelSize(font.pixelSize() - 1)
        return font

    def quantity_path(self):
        """数量字形贴卡面右下角，五位数字自动缩小；描边仍留在卡面以内。"""
        text = "—" if self.count is None else str(self.count)
        card = self.image_rect()
        font = self.font()
        # 数量使用正体粗数字；FAA正文的斜体在小卡面上会压缩数字内部的白色空间。
        font.setFamily("Arial")
        font.setItalic(False)
        font.setBold(True)
        for size in range(13, 0, -1):
            font.setPixelSize(size)
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.WindingFill)
            path.addText(0, 0, font, text)
            bounds = path.boundingRect()
            if bounds.width() <= card.width() - 5 and bounds.height() <= card.height() - 5:
                break
        path.translate(card.right() - 2 - bounds.right(), card.bottom() - 2 - bounds.bottom())
        return path

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        card = self.image_rect()
        image = self.pixmap.toImage()
        if not self.allowed:
            image = image.convertToFormat(QImage.Format.Format_Grayscale8)
            painter.setOpacity(.48)
        if not image.isNull():
            painter.drawImage(card, image)
        else:
            painter.setPen(QColor("#8d949c"))
            painter.drawRect(card)
            painter.drawText(card, Qt.AlignmentFlag.AlignCenter, "?")
        painter.setOpacity(1)
        if self.status_color:
            mask = QColor(self.status_color)
            mask.setAlpha(76)
            painter.fillRect(card, mask)
        if self.kind != "card" and self.bound is True:
            # 角标叠在图标左下，不占布局宽度；数量和状态文字最后绘制，避免被角标盖住。
            painter.drawPixmap(card, binding_badge_pixmap())
        for text, color, rect in self.status_banners():
            painter.fillRect(rect, QColor(0, 0, 0, 185))
            painter.setFont(self.status_font(text, rect))
            painter.setPen(QColor(color))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        # 同游戏道具数量一样叠在图标上；黑色轮廓同时充当阴影，灰卡面也能清楚阅读。
        painter.save()
        path = self.quantity_path()
        # 轮廓先画、白字后填，不能让2px黑轮廓盖住小字号的白色笔画。
        painter.strokePath(path, QPen(QColor("#000000"), 2, join=Qt.PenJoinStyle.RoundJoin))
        painter.fillPath(path, QColor("#ffffff"))
        painter.restore()
        if self.kind == "card":
            text_width = self.width() - 4
            painter.setFont(self.fitted_font(self.name, text_width))
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.drawText(QRect(2, 54, text_width, 14), Qt.AlignmentFlag.AlignCenter, self.name)


class ResourceGrid(QWidget):
    """配方、香料、四叶草均按七列换行；只由左侧总区域纵向滚动。"""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.title = title
        self.label = QLabel(title + " · 暂无", self)
        self.label.setObjectName("helperText")
        layout.addWidget(self.label)
        self.body = QWidget(self)
        self.tiles_layout = QGridLayout(self.body)
        self.tiles_layout.setContentsMargins(0, 0, 0, 0)
        self.tiles_layout.setSpacing(TILE_GAP)
        self.tiles_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        for column in range(RESOURCE_COLUMNS):
            self.tiles_layout.setColumnMinimumWidth(column, TILE_WIDTH)
        layout.addWidget(self.body, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.tiles = {}
        self.body.hide()
        self.fit_content_height()

    def fit_content_height(self):
        """按实际行数及卡块高度留高，配方保留名称，道具不预留名称或滚动条空间。"""
        rows = (len(self.tiles) + RESOURCE_COLUMNS - 1) // RESOURCE_COLUMNS
        tile_height = max((tile.height() for tile in self.tiles.values()), default=0)
        self.body.setFixedSize(RESOURCE_COLUMNS * TILE_WIDTH + (RESOURCE_COLUMNS - 1) * TILE_GAP,
                               rows * tile_height + max(0, rows - 1) * TILE_GAP)

    def arrange(self, names, kind):
        """按名称或(名称,绑定)键重排；归零保留实例，同名绑定/不绑可处于同一网格。"""
        self.body.setVisible(bool(names))
        self.label.setText(self.title + ("" if names else " · 暂无"))
        if list(self.tiles) == list(names):
            return
        while self.tiles_layout.count():
            self.tiles_layout.takeAt(0)
        previous = self.tiles
        self.tiles = {}
        for index, key in enumerate(names):
            name = key[0] if isinstance(key, tuple) else key
            tile = previous.pop(key, None) or StatusTile(name, kind, self.body)
            self.tiles[key] = tile
            self.tiles_layout.addWidget(tile, index // RESOURCE_COLUMNS, index % RESOURCE_COLUMNS)
        for tile in previous.values():
            tile.deleteLater()
        self.fit_content_height()


class BackpackCanvas(QWidget):
    """按原图绘制七列卡片，防止缩小时丢失星级数字中仅一个像素的笔画。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.state = None
        self.image = QImage()
        self.gray_image = QImage()
        self.scope_reasons = ()
        self.completed_cards = ()
        self.setFixedWidth(22 + 7 * 49)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(320)

    def set_state(self, state):
        self.state = state
        picture = state.picture
        self.image = (QImage(picture.pixels, picture.width, picture.height, picture.width * 3,
                             QImage.Format.Format_BGR888).copy() if picture is not None else QImage())
        self.gray_image = self.image.convertToFormat(QImage.Format.Format_Grayscale8)
        plan, rules = state.scope_plan(), {rule.name: rule for rule in state.rules}
        rows = state.cards or ()
        targets = [card for row in rows for card in row.cells if card.kind == CellKind.CARD and
                   card.precise_name == state.target_card and card.bound is True and type(card.star) is int]
        target_count = sum(card.precise_name == state.target_card for row in rows for card in row.cells)
        unknown = any(card.kind == CellKind.UNKNOWN or (card.kind == CellKind.CARD and card.precise_name is None)
                      for row in rows for card in row.cells)
        target_star = targets[0].star if len(targets) == target_count == 1 and not unknown else None
        self.scope_reasons = tuple(tuple(card_scope_reason(plan, card, rules, target_star) for card in row.cells) for row in rows)
        self.completed_cards = tuple(tuple(is_completed_card(plan, card, rules, target_star) for card in row.cells)
                                     for row in rows)
        self.setFixedHeight(max(320, len(rows) * 57))
        self.update()

    def cell_width(self):
        return 49

    def name_font(self, text, width, height=None):
        """不截断名称；按当前实际格宽收缩到完整可见。"""
        font = self.font()
        for size in range(max(1, round(width * .22)), 0, -1):
            font.setPixelSize(size)
            metrics = QFontMetrics(font)
            if metrics.horizontalAdvance(text) <= width - 4 and (height is None or metrics.height() <= height):
                break
        return font

    def row_number_font(self, text):
        """行号独立使用14px正体，不套用窄卡名的比例缩小规则。"""
        font = self.font()
        font.setFamily("Arial")
        font.setItalic(False)
        font.setBold(True)
        for size in range(14, 0, -1):
            font.setPixelSize(size)
            if QFontMetrics(font).horizontalAdvance(text) <= 20:
                break
        return font

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().window())
        if self.state is None or self.state.cards is None:
            painter.drawText(self.rect().adjusted(10, 10, -10, -10), Qt.AlignmentFlag.AlignTop,
                             "暂无卡片背包数据")
            return
        cell = self.cell_width()
        if not self.image.isNull():
            painter.drawImage(22, 0, self.image)
        first = max(0, event.rect().top() // 57)
        last = min(len(self.state.cards), event.rect().bottom() // 57 + 1)
        for row in self.state.cards[first:last]:
            y = row.index * 57
            painter.setFont(self.row_number_font(str(row.index + 1)))
            painter.setPen(QColor("#8f9dab"))
            painter.drawText(QRectF(0, y, 20, 57), Qt.AlignmentFlag.AlignCenter, str(row.index + 1))
            for column, card in enumerate(row.cells):
                x = 22 + column * cell
                reason = self.scope_reasons[row.index][column]
                if reason and card.kind in (CellKind.CARD, CellKind.UNKNOWN) and not self.gray_image.isNull():
                    height = min(57, self.gray_image.height() - row.index * 57)
                    rect = QRectF(x, y, cell, height)
                    painter.fillRect(rect, self.palette().window())
                    painter.setOpacity(.48)
                    painter.drawImage(rect, self.gray_image, QRectF(column * 49, row.index * 57, 49, height))
                    painter.setOpacity(1)
                if self.completed_cards[row.index][column]:
                    self._draw_completed(painter, QRectF(x, y, cell, 48))
                text = (card.precise_name or "未识别") if card.kind == CellKind.CARD else {
                    CellKind.EMPTY: "空格", CellKind.VOID: "未开放", CellKind.UNKNOWN: "未识别",
                }.get(card.kind, "未知")
                color = ("#9da4ac" if reason else "#fff147") if card.kind == CellKind.CARD else (
                    "#ffb454" if card.kind == CellKind.UNKNOWN else "#99a5b2")
                if self.image.isNull():
                    painter.setPen(QColor("#59626d"))
                    painter.drawRect(QRectF(x + 1, y + 1, cell - 2, 57 - 2))
                    painter.drawText(QRectF(x, y, cell, 42), Qt.AlignmentFlag.AlignCenter, "图像暂不可用")
                rect = QRectF(x + 1, y + 48, cell - 2, 9)
                painter.fillRect(rect, QColor("#18212b"))
                painter.setFont(self.name_font(text, cell, rect.height()))
                painter.setPen(QColor(color))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _draw_completed(self, painter, rect):
        """在现有卡面内画成品勾和绿边，既不恢复彩色，也不占布局空间。"""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scale = rect.width() / 49
        painter.setPen(QPen(QColor("#47cf82"), 2 * scale))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(1.5 * scale, 1.5 * scale, -1.5 * scale, -1.5 * scale),
                                2 * scale, 2 * scale)
        check = QPainterPath()
        check.moveTo(rect.x() + rect.width() * .27, rect.y() + rect.height() * .5)
        check.lineTo(rect.x() + rect.width() * .44, rect.y() + rect.height() * .67)
        check.lineTo(rect.x() + rect.width() * .75, rect.y() + rect.height() * .32)
        for color, width in ((QColor(0, 0, 0, 190), 5), (QColor("#47cf82"), 3)):
            painter.setPen(QPen(color, width * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin))
            painter.drawPath(check)
        painter.restore()

    def mouseMoveEvent(self, event):
        """悬停查看完整名称、星级和绑定，未知信息仍明确显示为未知。"""
        if self.state is not None and self.state.cards:
            column = int((event.position().x() - 22) / self.cell_width())
            index = int(event.position().y() / 57)
            if event.position().x() >= 22 and 0 <= column < 7 and 0 <= index < len(self.state.cards):
                card = self.state.cards[index].cells[column]
                binding = "绑定未知" if card.bound is None else "绑定" if card.bound else "不绑"
                self.setToolTip(f"第{index + 1}行 · 第{column + 1}列\n{card.precise_name or card.kind.value}"
                                f"\n{'星级未知' if card.star is None else str(card.star) + '星'} · {binding}\n" +
                                ("已达目标星级，计入成品数量；受保护不使用" if self.completed_cards[index][column] else
                                 "当前不可使用：" + self.scope_reasons[index][column] if self.scope_reasons[index][column]
                                 else "在本次目标/主卡/副卡范围内，非当前已放入卡槽"))
                return
        self.setToolTip("")


class LiveStatusPage(QWidget):
    """左侧资源、右侧完整背包；仅消费快照，不能从此页修改强化方案。"""

    def __init__(self, card_ids=None, parent=None):
        super().__init__(parent)
        self.card_ids = card_ids or {}
        self.state = None
        self.seen_recipes = set()
        self._statistics_key = None
        self._statistics_anchor = time.monotonic()
        self.statistics_timer = QTimer(self)
        self.statistics_timer.setInterval(1000)
        self.statistics_timer.timeout.connect(self._refresh_run_statistics)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self.notice = QLabel("未运行", self)
        self.notice.setWordWrap(True)
        self.notice.setObjectName("helperText")
        self.notice.setToolTip("显示本次运行方案快照；库存来自完整扫描及已确认操作更新，未扫描/未知显示—。")
        header = QHBoxLayout()
        header.addWidget(self.notice, 1)
        self.run_statistics = QLabel("强化数量 0  平均 0.0张/分  已运行0m", self)
        self.run_statistics.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self.run_statistics.setFixedWidth(350)
        self.run_statistics.setToolTip("已确认强化次数（成功、失败均计入，含素材制备）；结果未确认的不计入。\n"
                                       "平均速度按本次整轮运行耗时计算，包含初始化、制作、等待和刷新恢复；停止后冻结。")
        header.addWidget(self.run_statistics)
        layout.addLayout(header)
        # 固定左右宽度比例，不能拖动分隔线挤窄七列配方；窗口整体缩放仍正常适配。
        self.columns_layout = QHBoxLayout()
        self.columns_layout.setContentsMargins(0, 0, 0, 0)
        self.columns_layout.setSpacing(6)
        layout.addLayout(self.columns_layout, 1)
        self.resources_scroll = QScrollArea(self)
        self.resources_scroll.setWidgetResizable(True)
        self.resources_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.resources_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.columns_layout.addWidget(self.resources_scroll, 350)
        body = QWidget(self.resources_scroll)
        resources = QVBoxLayout(body)
        self.resources_layout = resources
        # 库存增加/开包区显示后更新真实最小高度；只能滚动，不能压扁配方卡面和名称。
        resources.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        resources.setContentsMargins(0, 0, 6, 0)
        self.recipe_group = QGroupBox("配方数量 · 未扫描", body)
        self.recipe_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        recipes_layout = QVBoxLayout(self.recipe_group)
        recipes_layout.setContentsMargins(3, 14, 3, 4)
        recipes_layout.setSpacing(3)
        self.unused_recipe_group = QGroupBox("其他配方数量 · 未扫描", body)
        self.unused_recipe_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        unused_layout = QVBoxLayout(self.unused_recipe_group)
        unused_layout.setContentsMargins(3, 14, 3, 4)
        unused_layout.setSpacing(3)
        self.recipe_rows = {}
        for allowed in (True, False):
            group = self.recipe_group if allowed else self.unused_recipe_group
            rows_layout = recipes_layout if allowed else unused_layout
            for quality, label in QUALITY_LABELS.items():
                strip = ResourceGrid(f"{'允许使用' if allowed else '不允许使用'} · {label}", group)
                self.recipe_rows[(allowed, quality)] = strip
                rows_layout.addWidget(strip)
        self.unmatched_notice = QLabel(self.unused_recipe_group)
        self.unmatched_notice.setObjectName("helperText")
        self.unmatched_notice.setWordWrap(True)
        self.unmatched_notice.hide()
        unused_layout.addWidget(self.unmatched_notice)
        resources.addWidget(self.recipe_group)
        self.pack_group, self.pack_rows = self._item_group("卡包数量", body, resources, split_binding=False)
        self.pack_group.hide()
        self.spice_group, self.spice_rows = self._item_group("香料数量", body, resources, split_binding=False)
        self.clover_group, self.clover_rows = self._item_group("四叶草数量", body, resources)
        resources.addWidget(self.unused_recipe_group)
        # 技术来源及图例仅供悬停查看，不能作为常驻段落挤占用户关注的库存。
        self.resources_scroll.setToolTip("香料每张需5份，不足只跳过该香料。四叶草每次需1份；"
                                        "是否中止按当前强化路径与绑定策略判断，不因未使用种类为0中止。\n"
                                        "灰卡面=不参与使用；绿勾/绿边=已达标成品；蓝字=强化；绿字=制作；黄/红蒙版=不足。\n"
                                        "允许行按方案优先级；其余按卡片ID。")
        resources.addStretch(1)
        self.resources_scroll.setWidget(body)
        bag_group = QGroupBox("完整卡片背包 · 未扫描", self)
        # 标题的行数、来源文字会变化；禁止标题长度参与横向尺寸分配。
        bag_group.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.columns_layout.addWidget(bag_group, 380)
        self.backpack_group = bag_group
        bag_layout = QVBoxLayout(bag_group)
        bag_layout.setContentsMargins(4, 15, 4, 4)
        self.backpack_scroll = QScrollArea(bag_group)
        self.backpack_scroll.setWidgetResizable(True)
        self.backpack_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.backpack_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 预留纵向滚动条，短图变长图时也不改变卡面宽度；绿边始终为卡面内部绘制。
        self.backpack_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.backpack = BackpackCanvas(self.backpack_scroll)
        self.backpack_scroll.setWidget(self.backpack)
        self.backpack_scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        bag_layout.addWidget(self.backpack_scroll)
        for scroll in (self.resources_scroll, self.backpack_scroll):
            scroll.verticalScrollBar().installEventFilter(self)
        self._fit_columns()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.Resize):
            self._fit_columns()
        return super().eventFilter(watched, event)

    def _fit_columns(self):
        """两列分别预留滚动条和组框边距，宽窗口多出的空间留在原图两侧。"""
        def group_padding(group):
            group.ensurePolished()
            margins = group.contentsMargins() + group.layout().contentsMargins()
            return margins.left() + margins.right()

        margins = self.resources_layout.contentsMargins()
        self.resources_scroll.setMinimumWidth(
            RESOURCE_COLUMNS * TILE_WIDTH + group_padding(self.recipe_group) + margins.left() + margins.right()
            + self.resources_scroll.verticalScrollBar().sizeHint().width())
        self.backpack_group.setMinimumWidth(
            self.backpack.width() + group_padding(self.backpack_group)
            + self.backpack_scroll.verticalScrollBar().sizeHint().width())

    def _item_group(self, title, parent, layout, *, split_binding=True):
        """四叶草保留两个绑定区，香料合为一格区；每区七列换行，不随库存重排。"""
        group = QGroupBox(title + " · 未扫描", parent)
        group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        rows_layout = QVBoxLayout(group)
        # QGroupBox自身已为标题留高，不能再叠14px上边距。
        rows_layout.setContentsMargins(3, 1, 3, 4)
        rows_layout.setSpacing(3)
        rows = {}
        for bound in ((True, False) if split_binding else (None,)):
            rows[bound] = ResourceGrid("" if bound is None else "绑定" if bound else "不绑定", group)
            rows[bound].label.setVisible(split_binding)
            rows_layout.addWidget(rows[bound])
        layout.addWidget(group)
        return group, rows

    def begin_run(self):
        """新运行清掉旧账号快照，避免启动扫描时误看成当前库存。"""
        self.state, self.seen_recipes = None, set()
        self._statistics_key = None
        self.statistics_timer.stop()
        self._refresh_run_statistics()
        self.notice.setText("正在读取库存…")
        for strip in (*self.recipe_rows.values(), *self.spice_rows.values(), *self.clover_rows.values(), *self.pack_rows.values()):
            strip.arrange([], "card")
        for group, title in ((self.recipe_group, "配方数量"), (self.unused_recipe_group, "其他配方数量"), (self.spice_group, "香料数量"),
                             (self.clover_group, "四叶草数量"), (self.backpack_group, "完整卡片背包")):
            group.setTitle(title + " · 未扫描")
        self.pack_group.setTitle("卡包数量 · 未扫描")
        self.pack_group.hide()
        self.backpack_group.setToolTip("")
        self.unmatched_notice.clear()
        self.unmatched_notice.hide()
        self.backpack.state, self.backpack.image, self.backpack.gray_image = None, QImage(), QImage()
        self.backpack.scope_reasons, self.backpack.completed_cards = (), ()
        self.backpack.scope_reasons = ()
        self.backpack.setFixedHeight(320)
        self.backpack.update()
        self.resources_scroll.verticalScrollBar().setValue(0)
        self.backpack_scroll.verticalScrollBar().setValue(0)

    def apply_state(self, state):
        """主线程接收只读快照；配方归0不删除、不交换优先级。"""
        self.state = state
        # 两P方案/开包开关变化只切换可见性，不重排其余资源或残留上一P的顺序。
        self.pack_group.setVisible(state.use_card_packs)
        statistics_key = (state.enhancement_count, state.run_elapsed_seconds, state.run_active)
        if statistics_key != self._statistics_key:
            self._statistics_key = statistics_key
            self._statistics_anchor = time.monotonic()
        if state.run_active:
            if not self.statistics_timer.isActive():
                self.statistics_timer.start()
        else:
            self.statistics_timer.stop()
        self._refresh_run_statistics()
        self.notice.setText(f"{state.channel} · {state.phase}")
        rules = {rule.name: rule for rule in state.rules}
        plan = state.scope_plan()
        by_recipe = {rule.recipe_name: rule.name for rule in state.rules if rule.craftable}
        recipe_items = None if state.recipes is None else tuple(item for row in state.recipes for item in row.cells)
        if recipe_items is not None:
            self.seen_recipes.update(by_recipe[item.name] for item in recipe_items if item.name in by_recipe)
        names = self.seen_recipes | set(state.use_cards)
        priority = {name: index for index, name in enumerate(state.use_cards)}
        ordered = sorted(names, key=lambda name: (priority.get(name, len(priority)),
                          self.card_ids.get(name, 2 ** 64), name))
        for (allowed, quality), strip in self.recipe_rows.items():
            row_names = [name for name in ordered if name in rules and rules[name].craftable and rules[name].quality == quality and
                         (name in priority and can_make_recipe(plan, quality)) == allowed]
            strip.arrange(row_names, "card")
            for name, tile in strip.tiles.items():
                rule = rules[name]
                count = inventory_count(recipe_items, rule.recipe_name)
                reason = "配方耗尽" if count == 0 else "素材不足" if name in state.blocked_recipes else ""
                targets = tuple(text for match, text in ((state.current_main == name, "强化目标"),
                                                        (state.current_craft == name, "制作目标"))
                                if match and state.mode == "material_rotation")
                bound = inventory_count(recipe_items, rule.recipe_name, True)
                unbound = inventory_count(recipe_items, rule.recipe_name, False)
                tile.set_status(count, allowed=allowed, reason=reason, status_color=YELLOW if reason else None,
                                targets=targets, tooltip=f"{name} · {rule.recipe_name}\n绑定：{bound if bound is not None else '未知'}"
                                f"；不绑：{unbound if unbound is not None else '未知'}\n"
                                f"{material_source_hint(plan, quality) if name in priority else '未选用此卡'}。\n"
                                "素材不足来自已核验制作按钮不可用，不代表已读取原材料余量。")
            strip.fit_content_height()
        unmatched = [] if recipe_items is None else [item for item in recipe_items if not item.empty and item.name not in by_recipe]
        self.unmatched_notice.setText("暂不可用的配方：" + "；".join(
            f"{item.name or '未识别'} × {item.count if item.count is not None else '未知'}" for item in unmatched) if unmatched else "")
        self.unmatched_notice.setToolTip("缺少对应卡片图像，或尚未确认卡片品质，暂不能纳入用卡选择。")
        self.unmatched_notice.setVisible(bool(unmatched))
        self._set_inventory_title(self.recipe_group, "配方数量", state.recipes, state.recipes_at, state.recipes_source)
        self._set_inventory_title(self.unused_recipe_group, "其他配方数量", state.recipes, state.recipes_at, state.recipes_source)
        self._update_items(state.spices, self.spice_rows, tuple(SPICE_LEVELS), "spice", 5, state)
        self._update_items(state.clovers, self.clover_rows, tuple(CLOVER_NAMES.values()), "clover", 1, state)
        self._set_inventory_title(self.spice_group, "香料数量", state.spices, state.spices_at, state.spices_source)
        self._set_inventory_title(self.clover_group, "四叶草数量", state.clovers, state.clovers_at, state.clovers_source)
        if state.use_card_packs:
            strip = self.pack_rows[None]
            strip.arrange(tuple(PACK_NAMES.values()), "pack")
            for level, name in PACK_NAMES.items():
                count = inventory_count(state.packs, name, True)
                allowed = state.binding_policy != "unbound_only" and level < state.enhancement_limit
                strip.tiles[name].set_status(count, allowed=allowed, bound=True,
                    reason="耗尽" if count == 0 else "", status_color=YELLOW if count == 0 else None,
                    tooltip=f"{name} · 每包一张绑定卡；仅开强化上限减1星及以下。")
            strip.fit_content_height()
            self._set_inventory_title(self.pack_group, "卡包数量", state.packs, state.packs_at, state.packs_source)
        if (self.backpack.state is None or self.backpack.state.cards is not state.cards or self.backpack.state.picture is not state.picture
                or self.backpack.state.scope_plan() != plan or self.backpack.state.rules != state.rules):
            self.backpack.set_state(state)
        if state.cards is not None:
            count = sum(card.kind in (CellKind.CARD, CellKind.UNKNOWN) for row in state.cards for card in row.cells)
            title = f"卡片背包 · {len(state.cards)}行 · {count}张"
            self._set_inventory_title(self.backpack_group, title, state.cards, state.cards_at, state.cards_source)

    def _set_inventory_title(self, group, title, inventory, stamp, source):
        """常驻标题只展示用户关心的数量/时间；库存更新来源放到悬停提示。"""
        group.setTitle(title + " · " + ("未扫描" if inventory is None else stamp or "已更新"))
        group.setToolTip("尚未读取本次库存" if inventory is None else f"更新：{stamp or '未知时间'}\n来源：{source}")

    def _refresh_run_statistics(self):
        """只更新本地秒表和文本，等待服务器时平均速度也实时变化，不操作游戏。"""
        count = 0 if self.state is None else self.state.enhancement_count
        elapsed = 0.0 if self.state is None else self.state.run_elapsed_seconds
        if self.state is not None and self.state.run_active:
            elapsed += max(0.0, time.monotonic() - self._statistics_anchor)
        average = count * 60 / elapsed if elapsed > 0 else 0.0
        hours, minutes = divmod(int(elapsed) // 60, 60)
        duration = f"{hours}h{minutes}m" if hours else f"{minutes}m"
        self.run_statistics.setText(f"强化数量 {count}  平均 {average:.1f}张/分  已运行{duration}")

    def _update_items(self, items, strips, names, kind, minimum, state):
        """分绑定统计并绘制角标；香料9种绑定后接5种不绑，高级不绑香料不展示。"""
        plan = state.scope_plan()
        for bound, strip in strips.items():
            keys = (tuple((name, True) for name in names) +
                    tuple((name, False) for name in names if SPICE_LEVELS[name] <= 5)) if kind == "spice" else names
            strip.arrange(keys, kind)
            for key, tile in strip.tiles.items():
                name, item_bound = key if isinstance(key, tuple) else (key, bound)
                binding_ok = binding_allowed(state.binding_policy, item_bound, kind)
                fallback = kind == "clover" and allows_clover_fallback(plan, name)
                if fallback and not item_bound:
                    binding_ok = inventory_count(items, name, True) == 0
                # 只按本次有效路径/制备上限显示不足；灰掉的后续路径不能把高级草算进来。
                path_ok = (any(rule.name in state.use_cards and
                               can_make_material(plan, rule.quality, SPICE_LEVELS[name])
                               for rule in state.rules) if kind == "spice" else
                           any(CLOVER_NAMES.get(level) == name for level in state.clover_levels[:state.enhancement_limit]))
                allowed = binding_ok and path_ok
                count = inventory_count(items, name, item_bound)
                # 制作模块一次选中一个香料堆叠；2+3份不能当作一个可制作的5份堆叠。
                short = allowed and count is not None and not any(not item.empty and item.name == name and
                    item.bound == item_bound and type(item.count) is int and item.count >= minimum for item in items)
                if fallback and item_bound and short:
                    short = inventory_count(items, name, False) == 0
                usage = "本次允许使用" if binding_ok else "当前绑定策略不使用"
                if fallback and not item_bound:
                    usage = "绑定草已耗尽，允许替代" if binding_ok else "同级绑定草耗尽后可替代"
                color = YELLOW if kind == "spice" else RED
                reason = ("耗尽" if kind == "spice" else "数量不足") if short else ""
                tile.set_status(count, allowed=allowed, reason=reason, status_color=color if short else None, bound=item_bound,
                                tooltip=f"{name} · {'绑定' if item_bound else '不绑定'}\n单个堆叠每次需{minimum}份；"
                                f"{usage if path_ok else '本次有效路径不使用'}。"
                                "\n数量不足提示不自行触发中止；是否可用仍由原执行器核对当前所需种类、绑定及堆叠。")
            strip.fit_content_height()
