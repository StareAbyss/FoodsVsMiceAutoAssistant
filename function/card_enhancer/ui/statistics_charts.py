"""强化历史图表，沿用窗口配色和游戏道具图标。"""

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QWidget, QToolTip

from function.card_enhancer.runtime.policy import CLOVER_NAMES
from function.card_enhancer.ui.live_status import status_pixmap


QUALITY_NAMES = {"good": "好卡", "medium": "中卡", "bad": "差卡", "": "未知品质"}
RATE_TIP = "实测成功率只统计已确认的结果。预期值取每次基础概率与额外加成之和，最高按 100% 计算，再对有完整读数的记录求平均。"


def percent(value):
    return "—" if value is None else f"{value:.1f}%"


def stage_name(star):
    return f"{star} → {star + 1}"


def colors(widget):
    """深浅主题分别保证数字和标记对比度。"""
    if widget.palette().window().color().lightness() < 128:
        return "#52d7bf", "#ffbf69", "#84bbff", "#fa929d"
    return "#008371", "#b56700", "#236bba", "#c14454"


class StatisticsChart(QWidget):
    """同一批记录绘制分阶段成功率或分类消耗。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.summary = None
        self.targets = []
        self.hover = None
        self.icons = {}

    def display(self, summary, resources=False):
        """只在筛选变化时重新排版，重绘和悬停不再访问文件。"""
        self.summary = summary
        self.resources = resources
        self.hover = None
        self.targets.clear()
        self.row_height = max(26, self.fontMetrics().height() + 7) if resources else max(39, self.fontMetrics().height() + 18)
        if resources:
            self.groups = sorted(summary.sub_stars)
            levels = {name: level for level, name in CLOVER_NAMES.items()}
            self.herbs = sorted(summary.clovers, key=lambda k: levels.get(k, 99))
            for key in self.herbs:
                if key not in self.icons:
                    self.icons[key] = status_pixmap(key, "clover")
            self.product_height = 82 + 28 * max(0, (len(summary.products) - 1) // 3)
            height = self.product_height + self._section_height(self.groups) + self._section_height(self.herbs) + 10
        else:
            height = self._section_height(summary.stages)
        self.setFixedHeight(height)
        self.update()

    def _section_height(self, rows):
        return 79 + self.row_height * max(1, len(rows))

    def mouseMoveEvent(self, event):
        hit = next((target for target in self.targets if target[0].contains(event.position())), None)
        if self.hover != hit:
            self.hover = hit
            if hit:
                QToolTip.showText(event.globalPosition().toPoint(), hit[1], self)
            else:
                QToolTip.hideText()
            self.update()

    def leaveEvent(self, event):
        self.hover = None
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        if self.summary is None:
            return
        self.targets.clear()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.ink = self.palette().windowText().color()
        self.soft = QColor(self.ink)
        self.soft.setAlpha(175)
        self.line = QColor(self.ink)
        self.line.setAlpha(30)
        self.green, self.gold, self.blue, self.red = map(QColor, colors(self))
        self.right = self.width() - 16
        if self.resources:
            self._products(painter)
            self._materials(painter, self.product_height, "副卡消耗", "副卡星级", self.groups, self.summary.sub_stars)
            self._materials(painter, self.product_height + self._section_height(self.groups) + 10,
                            "四叶草消耗", "四叶草", self.herbs, self.summary.clovers)
        else:
            self._stages(painter)
        painter.end()

    def _text(self, painter, x, y, width, value, color=None, *, right=False, title=False):
        font = self.font()
        if title:
            font.setBold(True)
            font.setPointSizeF(font.pointSizeF() + 1)
        painter.setFont(font)
        painter.setPen(color or self.ink)
        flag = Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft
        label = painter.fontMetrics().elidedText(str(value), Qt.TextElideMode.ElideRight, max(0, int(width)))
        painter.drawText(QRectF(x, y - 15, width, 30), Qt.AlignmentFlag.AlignVCenter | flag, label)

    def _panel(self, painter, y, height, title, divider=40):
        fill = QColor(self.ink)
        fill.setAlpha(7)
        painter.setBrush(fill)
        painter.setPen(self.line)
        painter.drawRoundedRect(QRectF(1, y + 1, self.width() - 2, height - 2), 7, 7)
        self._text(painter, 16, y + 22, 160, title, title=True)
        painter.setPen(self.line)
        painter.drawLine(16, y + divider, self.right, y + divider)

    def _bar(self, painter, left, y, width, fraction, color):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.line)
        painter.drawRoundedRect(QRectF(left, y - 4, width, 8), 4, 4)
        if fraction:
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(left, y - 4, max(2, width * fraction), 8), 4, 4)

    def _stages(self, painter):
        """每段横条共用 0～100% 刻度，金色竖线标出本档预期。"""
        stages = self.summary.stages
        self._panel(painter, 0, self._section_height(stages), "分阶段成功率")
        r = self.right
        self._text(painter, r - 300, 22, 300, "绿条为实测值，金线为预期值", self.soft, right=True)
        self._text(painter, 16, 56, 80, "强化阶段", self.soft)
        self._text(painter, 100, 56, r - 423, "成功率", self.soft)
        columns = [(r - 318, 63), (r - 246, 62), (r - 177, 92), (r - 76, 76)]
        for (x, width), name in zip(columns, ("实测", "预期", "成功次数", "总计")):
            self._text(painter, x, 56, width, name, self.soft, right=True)
        for i, (star, group) in enumerate(sorted(stages.items())):
            y = 68 + (i + .5) * self.row_height
            area = QRectF(6, y - self.row_height / 2, r + 4, self.row_height)
            tip = (f"{stage_name(star)} 星    成功 {group.successes}    总计 {group.confirmed}    未知 {group.unknown}"
                   f"\n预期样本 {group.estimates} 次。{RATE_TIP}")
            self.targets.append((area, tip, star))
            if self.hover and self.hover[2] == star:
                painter.fillRect(area, self.line)
            self._text(painter, 16, y, 83, stage_name(star))
            width = r - 432
            self._bar(painter, 100, y, width, (group.rate or 0) / 100, self.green)
            if group.expected is not None:
                x = 100 + width * group.expected / 100
                painter.setPen(QPen(self.gold, 2.5))
                painter.drawLine(QPointF(x, y - 7), QPointF(x, y + 7))
            values = (percent(group.rate), percent(group.expected), f"{group.successes:,}", f"{group.confirmed:,}")
            for (x, w), value, color in zip(columns, values, (self.green, self.gold, self.ink, self.soft)):
                self._text(painter, x, y, w, value, color, right=True)

    def _products(self, painter):
        summary = self.summary
        divider = self.product_height - 42
        self._panel(painter, 0, self.product_height - 10, "成品产出", divider)
        width = (self.right - 123) // 3
        if not summary.products:
            self._text(painter, 123, 22, width, "—", self.soft)
        for i, ((mode, star), count) in enumerate(sorted(summary.products.items())):
            self._text(painter, 123 + i % 3 * width, 22 + i // 3 * 28, width,
                       f"{mode} 模式 · {star} 星   {count:,} 张", self.green, title=True)
        y = divider + 16
        for x, name, count in ((16, "配方消耗", summary.recipes), (self.right // 2, "卡包消耗", summary.packs)):
            self._text(painter, x, y, 95, name, self.soft)
            self._text(painter, x + 107, y, 140, f"{count:,}" if summary.log_count else "—")
        self.targets.append((QRectF(0, 0, self.right, divider),
                             "只统计强化成功且达到方案目标星级的成品，不含已有库存。", None))
        self.targets.append((QRectF(0, divider, self.right, 32),
                             "配方按制作后核对的新增卡片数统计，卡包按确认的奖励次数统计。", None))

    def _materials(self, painter, top, title, category, keys, data):
        self._panel(painter, top, self._section_height(keys), title)
        total = sum(count.total() for count in data.values())
        r = self.right
        self._text(painter, r - 240, top + 22, 240, f"合计 {total:,}", self.soft, right=True)
        self._text(painter, 16, top + 56, 144, category, self.soft)
        self._text(painter, 180, top + 56, 120, "消耗占比", self.soft)
        for i, text in enumerate(("占比", "绑定", "不绑", "合计")):
            self._text(painter, r - 288 + 74 * i, top + 56, 66, text, self.soft, right=True)
        if not total:
            self._text(painter, 16, top + 84, 300, "本次筛选没有确认消耗", self.soft)
            return
        for i, key in enumerate(keys):
            y = top + 68 + (i + .5) * self.row_height
            count = data[key]
            fraction = count.total() / total
            x = 16
            icon = self.icons.get(key)
            if icon and not icon.isNull():
                painter.drawPixmap(x, int(y) - 12, 24, 24, icon)
                x += 32
            label = f"{key} 星" if isinstance(key, int) else QUALITY_NAMES.get(key, key)
            self._text(painter, x, y, 173 - x, label)
            self._bar(painter, 180, y, r - 478, fraction, self.blue)
            for col, value in enumerate((percent(fraction * 100), f"{count[True]:,}", f"{count[False]:,}", f"{count.total():,}")):
                self._text(painter, r - 288 + 74 * col, y, 66, value, self.blue if not col else self.ink, right=True)
