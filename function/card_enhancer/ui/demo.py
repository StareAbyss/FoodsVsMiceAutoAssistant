"""FAA 强卡器的独立 PyQt6 界面原型。

不接入 FAA 主程序；执行器显式确认后，单向复用FAA配置及操作函数。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path

from function.card_enhancer.ui.stage_constraints import (
    MAX_ENHANCEMENT_LEVEL, SIDE_ONE_OR_TWO, allowed_side_stars, side_star_choices, side_star_text, used_side_stars,
)

from PyQt6.QtCore import QEvent, QPointF, QPropertyAnimation, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFontMetrics, QIcon, QPainter, QPalette, QPen, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from function.common.theme import create_theme_palette
from function.globals.get_paths import PATHS
from function.widget.CardNameSelector import (
    PRIMARY_TEXT_ROLE,
    SECONDARY_TEXT_ROLE,
    SHRINK_LINE_ROLE,
    CardCatalog,
    CompactCardItemDelegate,
    apply_faa_application_style,
)
from function.widget.CusIcon import create_qt_icon
from function.card_enhancer.ui.card_catalog import (
    CARD_CATALOG,
    CATALOG_SOURCE,
    CATEGORY_ORDER,
    UNCLASSIFIED_CARDS,
    CatalogCard,
    card_id_order,
    cards_for_quality,
)
from function.card_enhancer.ui.plan_store import (
    BINDING_POLICY_LABELS, DEFAULT_PLAN_FILENAME, DEFAULT_PLAN_UUID, PLAN_VERSION,
    PlanStore, binding_policies_for_mode, local_plan_store, new_metadata, save_risk_messages, validate_plan,
)
from function.card_enhancer.ui.card_pack_policy import (
    PACK_PATH_MESSAGE, PACK_QUALITIES, PACK_SELECTION_MESSAGE, normalize_card_pack_plan, required_pack_cards,
    validate_card_pack_constraints,
)
from function.card_enhancer.ui.card_pack_cards import PACK_ONLY_QUALITIES
from function.card_enhancer.ui.wheel_guard import disable_setting_wheel_interactions
from function.card_enhancer.ui.executor import EnhancementExecutor
from function.card_enhancer.ui.statistics_page import StatisticsPage
from function.card_enhancer.runtime.policy import material_source_hint
from function.globals import EXTRA
from function.card_enhancer.ui.enhancement_reference import (
    BOUND_RECOMMENDED_STAGES,
    GUILD_BONUSES,
    PACK_RECOMMENDED_SIDES,
    RECOMMENDED_STAGES,
    VIP_BONUSES,
    recommended_clovers,
    success_probability,
)


QUALITY_LABELS = {
    "good": "好卡",
    "medium": "中卡",
    "bad": "差卡",
}
QUALITY_ORDER = ("good", "medium", "bad")


class PlanSaveCancelled(Exception):
    """导入的写入前校验被用户取消；不作为格式错误弹窗。"""


CLOVER_OPTIONS = (
    "X",
    "1级",
    "2级",
    "3级",
    "4级",
    "5级",
    "6级",
    "超能",
    "SS",
    "SSS",
    "SSR",
    "生肖",
)


@dataclass(frozen=True)
class MaterialCard:
    """原型中一项有序素材卡配置。"""

    name: str
    quality: str


class QualityChoiceWidget(QWidget):
    """总开关关闭时统一显示仅限好卡；开启后前三行手选，其余行只读。"""

    selection_changed = pyqtSignal()

    def __init__(self, stage_label: str, *, editable: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.stage_label = stage_label
        self.editable = editable
        self.forced_all = False
        self._updating = False
        self._available_qualities: set[str] = set()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 0, 3, 0)
        layout.setSpacing(8)
        self.checkboxes: dict[str, QCheckBox] = {}
        self.description_label = QLabel(self)
        self.description_label.setWordWrap(False)
        self.description_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if not editable:
            layout.addWidget(self.description_label)
            return
        for quality in QUALITY_ORDER:
            checkbox = QCheckBox(QUALITY_LABELS[quality], self)
            checkbox.toggled.connect(self._on_toggled)
            self.checkboxes[quality] = checkbox
            layout.addWidget(checkbox)
        layout.addWidget(self.description_label)
        self.description_label.hide()
        layout.addStretch(1)

    def set_available_qualities(self, qualities: set[str], *, forced_all: bool = False) -> None:
        """按素材卡设置刷新可用品质；新增可用品质默认选中。"""
        previous = self.selected_qualities()
        self._updating = True
        self.forced_all = forced_all
        try:
            for quality, checkbox in self.checkboxes.items():
                available = quality in qualities
                was_enabled = quality in self._available_qualities
                checkbox.setEnabled(available and self.editable and not forced_all)
                checkbox.setToolTip("开卡包时必须允许好中差卡" if forced_all else
                                    ("" if self.editable else "自动生成：由非好卡总开关和用卡列表决定，不可逐行修改"))
                # 只有好卡可用时没有可选分支，避免隐藏勾选后留下空品质导致无法保存。
                if not self.editable or forced_all or qualities == {"good"}:
                    checkbox.setChecked(available)
                elif available and not was_enabled:
                    checkbox.setChecked(True)
                elif not available:
                    checkbox.setChecked(False)
            self._available_qualities = set(qualities)
        finally:
            self._updating = False
        if self.selected_qualities() != previous:
            self.selection_changed.emit()

    def set_side_description(self, side_stars: list[int | str | None], *, good_only: bool = False) -> None:
        """按本行实际使用的副卡星级分组，不把主卡阶段当作品质权限。

        Args:
            side_stars: 三个副卡槽位的星级；None为不放卡，特殊值表示单槽1或2星。
            good_only: 总开关关闭时隐藏品质勾选，统一显示“仅限好卡”，不列星级。
        """
        for checkbox in self.checkboxes.values():
            checkbox.setVisible(not good_only)
        self.description_label.setVisible(good_only or not self.editable)
        if good_only:
            self.description_label.setText("仅限好卡")
            self.description_label.setToolTip("仅限好卡")
            return
        if self.editable:
            return
        groups: dict[tuple[str, ...], list[int]] = {}
        for star in sorted(used_side_stars(side_stars)):
            qualities = tuple(quality for quality in QUALITY_ORDER if quality in self._available_qualities and
                              (star <= 9 or quality == "good"))
            groups.setdefault(qualities, []).append(star)
        lines = []
        for qualities, stars in sorted(groups.items(), key=lambda group: (group[0] != ("good",), group[1][0])):
            if qualities == ("good",):
                title = "仅限好卡"
            elif qualities == tuple(QUALITY_ORDER):
                title = "任意品质卡片"
            elif qualities:
                title = "、".join(QUALITY_LABELS[quality] for quality in qualities)
            else:
                title = "没有可用品质"
            levels = "、".join(f"{star}星" for star in stars)
            lines.append(f"{title}（{levels}）")
        self.description_label.setText("；".join(lines) if lines else "不使用副卡")
        self.description_label.setToolTip(self.description_label.text())

    def selected_qualities(self) -> list[str]:
        if not self.editable:
            return [quality for quality in QUALITY_ORDER if quality in self._available_qualities]
        return [
            quality
            for quality, checkbox in self.checkboxes.items()
            if quality in self._available_qualities and checkbox.isChecked()
        ]

    def _on_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        if self.forced_all:
            self.set_available_qualities(self._available_qualities, forced_all=True)
            return
        if not self.editable:
            return
        checkbox = self.sender()
        if not checked and not self.selected_qualities():
            self._updating = True
            checkbox.setChecked(True)
            self._updating = False
            QMessageBox.warning(
                self,
                "副卡品质不能为空",
                f"{self.stage_label} 至少选择一种可用的副卡品质。",
            )
            return
        self.selection_changed.emit()


class RemovableCardRow(QFrame):
    """卡片行；鼠标进入时才显示右侧删除按钮。"""

    remove_requested = pyqtSignal(str)

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card_name = name
        self.required = False
        self.setObjectName("materialCardRow")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 4, 3)
        self.name_label = QLabel(split_card_face(name)[0], self)
        self.remove_button = QToolButton(self)
        self.remove_button.setText("×")
        self.remove_button.setToolTip(f"移除 {name}")
        self.remove_button.setAutoRaise(True)
        self.remove_button.setFixedSize(18, 18)
        # 隐藏时仍预留删除按钮位置，悬停显示不能改变行高或挤压卡名。
        remove_size_policy = self.remove_button.sizePolicy()
        remove_size_policy.setRetainSizeWhenHidden(True)
        self.remove_button.setSizePolicy(remove_size_policy)
        self.remove_button.setVisible(False)
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self.card_name))
        layout.addWidget(self.name_label, 1)
        layout.addWidget(self.remove_button)
        # QList式卡名行不可被父布局压到字高以下；超出的必选卡走纵向滚动。
        self.setMinimumHeight(max(24, QFontMetrics(self.name_label.font()).height() + 6))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_required(self, required: bool) -> None:
        self.required = required
        self.remove_button.setEnabled(not required)
        self.remove_button.setVisible(False)
        self.setToolTip(("卡包专属：取消开卡包后自动移除" if self.card_name in PACK_ONLY_QUALITIES else
                        "开卡包时必须使用，取消开卡包后可移除") if required else "")

    def enterEvent(self, event: QEvent) -> None:
        self.remove_button.setVisible(not self.required)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self.remove_button.setVisible(False)
        super().leaveEvent(event)


class MaterialQualityColumn(QGroupBox):
    """一个由程序确定品质的素材卡列。"""

    changed = pyqtSignal()
    picker_requested = pyqtSignal(str)

    def __init__(self, quality: str, parent: QWidget | None = None) -> None:
        super().__init__(QUALITY_LABELS[quality], parent)
        self.quality = quality
        self._names: list[str] = []
        self.required_names: set[str] = set()
        layout = QVBoxLayout(self)
        self.source_hint = QLabel(self)
        self.source_hint.setObjectName("materialSourceHint")
        self.source_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.source_hint.setWordWrap(True)
        self.source_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.source_hint.installEventFilter(self)
        self._fit_source_hint_height()
        layout.addWidget(self.source_hint)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.StyledPanel)
        self.rows_widget = QWidget(scroll)
        self.rows_layout = QVBoxLayout(self.rows_widget)
        self.rows_layout.setContentsMargins(4, 4, 4, 4)
        self.rows_layout.setSpacing(3)
        self.rows_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.rows_layout.addStretch(1)
        scroll.setWidget(self.rows_widget)
        scroll.setMinimumHeight(150)
        layout.addWidget(scroll)

        enter_button = QPushButton(f"进入{QUALITY_LABELS[quality]}选卡器…", self)
        enter_button.clicked.connect(lambda: self.picker_requested.emit(self.quality))
        layout.addWidget(enter_button)
        self._refresh_count()

    def names(self) -> list[str]:
        return list(self._names)

    def set_source_hint(self, text: str, tooltip: str) -> None:
        """来源说明左对齐，沿用正常正文字号；窄列内换行而不缩小文字。"""
        # 按获取方式分行，避免窄列把“获取”的最后一个字孤立在第二行。
        self.source_hint.setText(text.replace("，仅", "，\n仅"))
        self.source_hint.setToolTip(tooltip)
        self._fit_source_hint_height()

    def _fit_source_hint_height(self) -> None:
        """三列均保留两行正文高度，让短提示和长提示下方的卡片列表保持对齐。"""
        self.source_hint.setFixedHeight(2 * QFontMetrics(self.source_hint.font()).lineSpacing())

    def eventFilter(self, watched, event) -> bool:
        if watched is self.source_hint and event.type() == QEvent.Type.FontChange:
            self._fit_source_hint_height()
        return super().eventFilter(watched, event)

    def add_name(self, name: str, *, emit: bool = True) -> bool:
        if name in self._names:
            return False
        self._names.append(name)
        row = RemovableCardRow(name, self.rows_widget)
        row.set_required(name in self.required_names)
        row.remove_requested.connect(self.remove_name)
        self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
        self._refresh_count()
        if emit:
            self.changed.emit()
        return True

    def remove_name(self, name: str) -> None:
        if name not in self._names or name in self.required_names:
            return
        self._names.remove(name)
        for index in range(self.rows_layout.count() - 1):
            widget = self.rows_layout.itemAt(index).widget()
            if isinstance(widget, RemovableCardRow) and widget.card_name == name:
                self.rows_layout.removeWidget(widget)
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
                break
        self._refresh_count()
        self.changed.emit()

    def clear_cards(self) -> None:
        for name in list(self._names):
            self.remove_name(name)

    def set_required_names(self, names: set[str]) -> None:
        self.required_names = set(names)
        for index in range(self.rows_layout.count() - 1):
            row = self.rows_layout.itemAt(index).widget()
            if isinstance(row, RemovableCardRow):
                row.set_required(row.card_name in self.required_names)

    def _refresh_count(self) -> None:
        self.setTitle(f"{QUALITY_LABELS[self.quality]} - 已选{len(self._names)}张")


class MaterialCardTile(QToolButton):
    """仅展示不转职卡面；普通选中用绿勾，开包必选用红框和锁头。"""

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card_name = name
        self.pack_only = name in PACK_ONLY_QUALITIES
        self.required = False
        self.setCheckable(True)
        self.setFixedSize(58, 84)
        self.setText(name)
        self.setToolTip(f"{name}（不转职）")
        image_path = Path(PATHS["image"]["card"]) / "准备房间" / f"{name}-0.png"
        self.card_pixmap = QPixmap(str(image_path))
        if image_path.is_file():
            self.setIcon(QIcon(str(image_path)))
        else:
            self.setToolTip(f"{name}：缺少不转职卡面资源")
        self.toggled.connect(self.update)

    def set_required(self, required: bool) -> None:
        """标记开包强制项；锁头在卡块内部绘制，不改变尺寸或网格间距。"""
        self.required = required
        if required:
            self.setChecked(True)
        self.setEnabled(not required)
        self.update()

    def fitted_label_font(self):
        font = self.font()
        for pixel_size in range(12, 5, -1):
            font.setPixelSize(pixel_size)
            if QFontMetrics(font).horizontalAdvance(self.card_name) <= self.width() - 6:
                break
        return font

    def paintEvent(self, event: QEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        border = QRect(1, 1, self.width() - 3, self.height() - 3)
        if self.isChecked():
            painter.setPen(QPen(QColor("#e45a5a" if self.required else "#36b65b"), 2))
            painter.setBrush(QColor(228, 90, 90, 25) if self.required else QColor(54, 182, 91, 25))
            painter.drawRoundedRect(border, 6, 6)
        elif self.underMouse():
            painter.setPen(QPen(QColor(54, 182, 91, 95), 1))
            painter.setBrush(QColor(54, 182, 91, 12))
            painter.drawRoundedRect(border, 6, 6)

        if not self.card_pixmap.isNull():
            image = self.card_pixmap.scaled(
                QSize(40, 50),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter.drawPixmap((self.width() - image.width()) // 2, 5, image)
            if self.pack_only:
                banner_font = self.font()
                banner_font.setPixelSize(10)
                banner_font.setBold(True)
                painter.setFont(banner_font)
                # 两行覆盖在卡面上，不加高卡块，也不挤压下方名称。
                banner = QRect((self.width() - image.width()) // 2, 18, image.width(), 28)
                painter.fillRect(banner, QColor(0, 0, 0, 190))
                painter.setPen(QColor("#ffd16b"))
                painter.drawText(banner, Qt.AlignmentFlag.AlignCenter, "不可制作\n卡包专属")
        painter.setFont(self.fitted_label_font())
        painter.setPen(self.palette().color(QPalette.ColorRole.ButtonText))
        label = painter.fontMetrics().elidedText(self.card_name, Qt.TextElideMode.ElideRight, self.width() - 6)
        painter.drawText(QRect(3, 56, self.width() - 6, 20), Qt.AlignmentFlag.AlignCenter, label)

        if self.isChecked():
            center = QPointF(self.width() - 10, 10)
            painter.setPen(QPen(QColor("#ffffff"), 1))
            painter.setBrush(QColor("#c34444" if self.required else "#249f49"))
            painter.drawEllipse(center, 7, 7)
            painter.setPen(QPen(QColor("#ffffff"), 1.5, cap=Qt.PenCapStyle.RoundCap))
            if self.required:
                x, y = int(center.x()), int(center.y())
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawArc(QRect(x - 3, y - 5, 6, 7), 0, 180 * 16)
                painter.setBrush(QColor("#ffffff"))
                painter.drawRoundedRect(QRect(x - 4, y - 1, 8, 6), 1, 1)
                painter.setPen(QPen(QColor("#c34444"), 1.5))
                painter.drawLine(x, y + 1, x, y + 3)
            else:
                painter.drawLine(QPointF(center.x() - 3, center.y()), QPointF(center.x() - 1, center.y() + 2))
                painter.drawLine(QPointF(center.x() - 1, center.y() + 2), QPointF(center.x() + 4, center.y() - 3))


class CardPickerDialog(QDialog):
    """展示可制作副卡及卡包专属卡，后者只能随开包开关自动选用。"""

    cards_selected = pyqtSignal(list)

    def __init__(self, quality: str, selected_names: list[str] | set[str], parent: QWidget | None = None,
                 *, required_names: set[str] | None = None) -> None:
        super().__init__(parent)
        self.quality = quality
        self.catalog = cards_for_quality(quality)
        self.selected_names = list(selected_names)
        self.required_names = set(required_names or ()) & {card.name for card in self.catalog}
        self.unavailable_names = set(PACK_ONLY_QUALITIES) - self.required_names
        self.selected_names = [name for name in self.selected_names if name not in self.unavailable_names]
        self.selected_names.extend(card.name for card in self.catalog
                                   if card.name in self.required_names and card.name not in self.selected_names)
        self.category = CATEGORY_ORDER[0]
        self.setWindowTitle(f"{QUALITY_LABELS[quality]}选卡器")
        self.resize(900, 620)
        layout = QVBoxLayout(self)

        header = QHBoxLayout()
        title = QLabel(f"选择{QUALITY_LABELS[quality]}", self)
        title.setObjectName("dialogTitle")
        card_ids, workbook_name = card_id_order()
        if workbook_name and all(card.name in card_ids for card in self.catalog):
            sort_note = "按不转职卡 ID 升序"
        elif workbook_name:
            sort_note = "按不转职卡 ID 升序；缺失 ID 的卡排末尾"
        else:
            sort_note = "资源 Excel 不可用，沿用原始顺序"
        pending_note = f" · {len(UNCLASSIFIED_CARDS)} 张待确认品质" if UNCLASSIFIED_CARDS else ""
        quality_note = ("品质来自 XML 分组及已确认的卡包专属清单" if CATALOG_SOURCE != "离线规则快照" else
                        "品质使用离线旧表及已确认的卡包专属清单")
        title.setToolTip(f"合成关系：{CATALOG_SOURCE} · {quality_note}{pending_note} · {sort_note}")
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)

        category_group = QGroupBox("默认分类", self)
        category_layout = QVBoxLayout(category_group)
        category_tip = QLabel("卡包专属卡仅在允许开卡包时自动选用；数量是当前品质下的卡片数。", category_group)
        category_tip.setObjectName("helperText")
        category_tip.setWordWrap(True)
        category_layout.addWidget(category_tip)
        self.category_buttons = QButtonGroup(self)
        self.category_add_buttons = {}
        self.category_remove_buttons = {}
        for row, category in enumerate(CATEGORY_ORDER):
            line = QHBoxLayout()
            filter_button = QPushButton(f"{category}（{len(self._cards_in_category(category))}）", category_group)
            filter_button.setCheckable(True)
            self.category_buttons.addButton(filter_button, row)
            filter_button.clicked.connect(lambda _checked=False, c=category: self._show_category(c))
            add_all = QPushButton("一键添加该分类", category_group)
            add_all.clicked.connect(lambda _checked=False, c=category: self._add_category(c))
            remove_all = QPushButton("一键移除该分类", category_group)
            remove_all.clicked.connect(lambda _checked=False, c=category: self._remove_category(c))
            locked_category = bool(self.required_names) and all(
                card.name in self.required_names for card in self._cards_in_category(category))
            for button in (add_all, remove_all):
                button.setEnabled(not locked_category)
                if locked_category:
                    button.setToolTip("开卡包时此分类必须全部选中")
            self.category_add_buttons[category] = add_all
            self.category_remove_buttons[category] = remove_all
            line.addWidget(filter_button, 1)
            line.addWidget(add_all)
            line.addWidget(remove_all)
            category_layout.addLayout(line)
            if row == 0:
                filter_button.setChecked(True)
        layout.addWidget(category_group)

        self.card_scroll = QScrollArea(self)
        self.card_scroll.setWidgetResizable(True)
        self.card_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.card_group = QGroupBox("卡包可开出", self.card_scroll)
        self.card_grid = QGridLayout(self.card_group)
        self.card_grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.card_grid.setSpacing(6)
        self.card_scroll.setWidget(self.card_group)
        layout.addWidget(self.card_scroll, 1)
        self._show_category(self.category)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._accept_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _clear_card_grid(self) -> None:
        while self.card_grid.count():
            item = self.card_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _cards_in_category(self, category: str) -> list[CatalogCard]:
        return [card for card in self.catalog if category in card.categories]

    def _show_category(self, category: str) -> None:
        self.category = category
        self.card_group.setTitle(category)
        self._clear_card_grid()
        cards = self._cards_in_category(category)
        if not cards:
            self.card_grid.addWidget(QLabel("该品质下暂无此分类卡片", self.card_group), 0, 0)
            return
        for index, card in enumerate(cards):
            tile = MaterialCardTile(card.name, self.card_group)
            tile.setChecked(card.name in self.selected_names)
            if card.name in self.required_names:
                tile.set_required(True)
                tile.setToolTip(f"{card.name}：" + ("不可制作，卡包专属；取消开卡包后自动移除" if tile.pack_only else
                                                   "开卡包时必须使用，取消开卡包后可移除"))
            elif card.name in self.unavailable_names:
                tile.setEnabled(False)
                tile.setToolTip(f"{card.name}：不可制作，卡包专属；启用允许开卡包后自动选用")
            tile.toggled.connect(lambda checked, name=card.name: self._toggle_name(name, checked))
            self.card_grid.addWidget(tile, index // 13, index % 13)

    def _toggle_name(self, name: str, checked: bool) -> None:
        if name in self.unavailable_names:
            if name in self.selected_names:
                self.selected_names.remove(name)
            tile = self.sender()
            if isinstance(tile, MaterialCardTile) and checked:
                tile.blockSignals(True)
                tile.setChecked(False)
                tile.blockSignals(False)
            return
        if name in self.required_names:
            if name not in self.selected_names:
                self.selected_names.append(name)
            tile = self.sender()
            if isinstance(tile, MaterialCardTile) and not checked:
                tile.blockSignals(True)
                tile.setChecked(True)
                tile.blockSignals(False)
            return
        if checked and name not in self.selected_names:
            self.selected_names.append(name)
        elif not checked and name in self.selected_names:
            self.selected_names.remove(name)

    def _add_category(self, category: str) -> None:
        for card in self._cards_in_category(category):
            if card.name not in self.selected_names and card.name not in self.unavailable_names:
                self.selected_names.append(card.name)
        self._show_category(category)

    def _remove_category(self, category: str) -> None:
        category_names = {card.name for card in self._cards_in_category(category)}
        self.selected_names = [name for name in self.selected_names
                               if name not in category_names or name in self.required_names]
        self._show_category(category)

    def _accept_selection(self) -> None:
        self.selected_names = [name for name in self.selected_names if name not in self.unavailable_names]
        self.selected_names.extend(card.name for card in self.catalog
                                   if card.name in self.required_names and card.name not in self.selected_names)
        self.cards_selected.emit(list(self.selected_names))
        self.accept()


class TargetCardPickerDialog(QDialog):
    """A 模式专用：先选具体卡片，再选固定转职阶段并确认。"""

    def __init__(
        self,
        forbidden_names: set[str],
        selected_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.catalog = CardCatalog()
        self.forbidden_names = set(forbidden_names)
        self.selected_name = selected_name
        self.setWindowTitle("选择 A 模式目标卡")
        layout = QVBoxLayout(self)

        tip = QLabel("先选卡片与转职阶段；目标卡必须绑定，素材卡不可作目标卡。", self)
        tip.setObjectName("helperText")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("搜索具体卡片名称…")
        self.search_input.setClearButtonEnabled(True)
        layout.addWidget(self.search_input)

        content_row = QHBoxLayout()
        card_column = QWidget(self)
        card_column_layout = QVBoxLayout(card_column)
        card_column_layout.setContentsMargins(0, 0, 0, 0)
        self.card_list = QListWidget(card_column)
        self.card_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.card_list.setFlow(QListWidget.Flow.LeftToRight)
        self.card_list.setWrapping(True)
        self.card_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.card_list.setMovement(QListWidget.Movement.Static)
        self.card_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.card_list.setIconSize(QSize(40, 50))
        self.card_list.setGridSize(QSize(58, 76))
        self.card_list.setWordWrap(True)
        self.card_list.setItemDelegate(CompactCardItemDelegate(self.card_list))
        card_column_layout.addWidget(self.card_list, 1)
        card_column_layout.addStretch(0)
        content_row.addWidget(card_column, 1)

        self.stage_panel = QGroupBox("转职阶段", self)
        self.stage_panel.setFixedWidth(88)
        stage_layout = QVBoxLayout(self.stage_panel)
        stage_layout.setContentsMargins(3, 5, 3, 4)
        stage_layout.setSpacing(3)
        self.stage_hint = QLabel("请先选择左侧卡片", self.stage_panel)
        self.stage_hint.setObjectName("helperText")
        self.stage_hint.setWordWrap(True)
        stage_layout.addWidget(self.stage_hint)
        self.stage_list = QListWidget(self.stage_panel)
        self.stage_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.stage_list.setFlow(QListWidget.Flow.TopToBottom)
        self.stage_list.setWrapping(False)
        self.stage_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.stage_list.setMovement(QListWidget.Movement.Static)
        self.stage_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stage_list.setIconSize(QSize(58, 68))
        self.stage_list.setGridSize(QSize(74, 100))
        self.stage_list.setWordWrap(False)
        self.stage_list.setFixedHeight(3 * 100 + 2 * self.stage_list.frameWidth() + 2)
        self.stage_list.setItemDelegate(CompactCardItemDelegate(self.stage_list))
        stage_layout.addWidget(self.stage_list)
        stage_layout.addStretch(1)
        content_row.addWidget(self.stage_panel)
        layout.addLayout(content_row, 1)
        self.count_label = QLabel(self)
        self.count_label.setObjectName("helperText")
        layout.addWidget(self.count_label)
        self.search_input.textChanged.connect(self._refresh_cards)
        self.card_list.itemClicked.connect(self._choose_card)
        self.stage_list.itemClicked.connect(self._choose_stage)
        # 五列卡片 + 滚动条 + 边框 + 6px 余量，再加右侧面板与布局间距。
        card_grid_width = 5 * self.card_list.gridSize().width()
        scrollbar_width = self.card_list.style().pixelMetric(
            QStyle.PixelMetric.PM_ScrollBarExtent, None, self.card_list,
        )
        left_width = card_grid_width + scrollbar_width + 2 * self.card_list.frameWidth() + 6
        dialog_width = (
            left_width + self.stage_panel.width() + content_row.spacing()
            + layout.contentsMargins().left() + layout.contentsMargins().right()
        )
        self.setMinimumWidth(dialog_width)
        self.resize(dialog_width, 480)
        self._refresh_cards()

    def _refresh_cards(self) -> None:
        self.card_list.clear()
        self.stage_list.clear()
        self.stage_hint.setText("请先选择左侧卡片")
        cards = self.catalog.filter_cards(self.search_input.text())
        if len(cards) <= 15:
            visible_rows = max(1, (len(cards) + 4) // 5)
            self.card_list.setFixedHeight(visible_rows * 76 + 2 * self.card_list.frameWidth() + 2)
        else:
            self.card_list.setMinimumHeight(0)
            self.card_list.setMaximumHeight(16777215)
        selected_base, _ = split_card_face(self.selected_name)
        for card in cards:
            stage = 0 if 0 in card.stage_paths else min(card.stage_paths)
            name = card.base_name
            item = QListWidgetItem(QIcon(card.stage_paths[stage]), name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setData(PRIMARY_TEXT_ROLE, name)
            item.setData(SECONDARY_TEXT_ROLE, "")
            item.setData(SHRINK_LINE_ROLE, 1)
            if name in self.forbidden_names:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip("已在用卡设置中，不能作为目标卡")
            else:
                item.setToolTip(name)
            self.card_list.addItem(item)
            if name == selected_base and name not in self.forbidden_names:
                self.card_list.setCurrentItem(item)
                self._show_stages(card)
        self.count_label.setText(f"显示 {len(cards)} 张具体卡片")

    def _choose_card(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        if name in self.forbidden_names:
            return
        self._show_stages(self.catalog.cards[name])

    def _show_stages(self, card) -> None:
        self.stage_list.clear()
        self.stage_hint.setText(card.base_name)
        self.stage_hint.setToolTip("选择固定转职卡面")
        # 三行时占满视口；四行起为垂直滚动条预留 16px。
        needs_scroll = len(card.stage_paths) > 3
        self.stage_list.setIconSize(QSize(52, 66) if needs_scroll else QSize(58, 68))
        self.stage_list.setGridSize(QSize(58 if needs_scroll else 74, 100))
        for stage in sorted(card.stage_paths):
            precise_name = f"{card.base_name}-{stage}"
            stage_label = card.stage_label(stage)
            compact_label = f"{stage_label}-{stage}"
            item = QListWidgetItem(QIcon(card.stage_paths[stage]), compact_label)
            item.setData(Qt.ItemDataRole.UserRole, precise_name)
            item.setData(PRIMARY_TEXT_ROLE, compact_label)
            item.setData(SECONDARY_TEXT_ROLE, "")
            item.setData(SHRINK_LINE_ROLE, 1)
            item.setToolTip(precise_name)
            self.stage_list.addItem(item)
            if precise_name == self.selected_name:
                self.stage_list.setCurrentItem(item)

    def _choose_stage(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        base_name, _ = split_card_face(name)
        if base_name in self.forbidden_names:
            return
        answer = QMessageBox.question(
            self,
            "确认目标卡",
            f"将「{name}」设为 A 模式唯一目标卡？\n"
            "背包中必须仅有一张对应绑定卡；强化途中保持此转职卡面不变。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.selected_name = name
            self.accept()


def split_card_face(precise_name: str) -> tuple[str, int | None]:
    """解析固定卡面名称，未选定转职阶段时返回 None。"""
    base_name, separator, stage_text = precise_name.rpartition("-")
    if separator and stage_text.isdigit():
        return base_name, int(stage_text)
    return precise_name, None


class MaterialCardList(QWidget):
    """按内置品质划分的好/中/差三列素材卡设置。"""

    cards_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        tip = QLabel("顺序自上而下，越靠上的卡片越优先被使用。拖拽可调整顺序。增减卡片请使用选择器。")
        tip.setObjectName("helperText")
        layout.addWidget(tip)

        columns_layout = QHBoxLayout()
        self.columns: dict[str, MaterialQualityColumn] = {}
        for quality in ("good", "medium", "bad"):
            column = MaterialQualityColumn(quality, self)
            column.changed.connect(self.cards_changed.emit)
            column.picker_requested.connect(self.open_picker)
            self.columns[quality] = column
            columns_layout.addWidget(column, 1)
        layout.addLayout(columns_layout)

        for card in (
            MaterialCard("瓜皮护罩", "good"),
            MaterialCard("巧克力面包", "good"),
            MaterialCard("冰冻小笼包", "medium"),
            MaterialCard("老鼠夹子", "bad"),
        ):
            self.add_card(card, emit=False)

    def add_card(self, card: MaterialCard, *, emit: bool = True) -> bool:
        if card.quality not in self.columns:
            raise ValueError(f"未知卡片品质: {card.quality}")
        if any(existing.name == card.name for existing in self.cards()):
            return False
        return self.columns[card.quality].add_name(card.name, emit=emit)

    def cards(self) -> list[MaterialCard]:
        return [
            MaterialCard(name, quality)
            for quality in ("good", "medium", "bad")
            for name in self.columns[quality].names()
        ]

    def available_qualities(self) -> set[str]:
        return {quality for quality, column in self.columns.items() if column.names()}

    def clear_cards(self) -> None:
        for column in self.columns.values():
            column.clear_cards()

    def set_required_cards(self, cards) -> None:
        """追加并锁定必选卡；关闭开包仅移除专属，其余选择和优先级不回滚。"""
        cards = tuple(cards)
        for quality, column in self.columns.items():
            column.set_required_names({card.name for card in cards if card.quality == quality})
            for name in column.names():
                if name in PACK_ONLY_QUALITIES and name not in column.required_names:
                    column.remove_name(name)
        changed = False
        for card in cards:
            changed |= self.add_card(MaterialCard(card.name, card.quality), emit=False)
        if changed:
            self.cards_changed.emit()

    def open_picker(self, quality: str) -> None:
        column = self.columns[quality]
        dialog = CardPickerDialog(quality, column.names(), self, required_names=column.required_names)
        disable_setting_wheel_interactions(dialog)
        dialog.cards_selected.connect(lambda names, q=quality: self._replace_quality(q, names))
        dialog.exec()

    def _replace_quality(self, quality: str, names: list[str]) -> None:
        column = self.columns[quality]
        required = set(column.required_names)
        names = list(dict.fromkeys([*names, *(name for name in column.names() if name in required)]))
        names = [name for name in names if name not in PACK_ONLY_QUALITIES or name in required]
        column.blockSignals(True)
        try:
            column.set_required_names(set())
            column.clear_cards()
            for name in names:
                column.add_name(name, emit=False)
            column.set_required_names(required)
        finally:
            column.blockSignals(False)
        self.cards_changed.emit()


class StagePlanTable(QTableWidget):
    """0→1 至 13→14 的逐星方案表。"""

    plan_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(MAX_ENHANCEMENT_LEVEL, 7, parent)
        self.setHorizontalHeaderLabels(("强化阶段", "副卡 1", "副卡 2", "副卡 3", "四叶草", "允许品质", "成功率"))
        self.verticalHeader().setVisible(False)
        # 强化路径统一底色，不使用可能带系统主题色的 AlternateBase 隔行背景。
        self.setAlternatingRowColors(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.quality_widgets: dict[int, QualityChoiceWidget] = {}
        self.side_combos: dict[tuple[int, int], QComboBox] = {}
        self.clover_combos: dict[int, QComboBox] = {}
        self.probability_items: dict[int, QTableWidgetItem] = {}
        self._max_level = MAX_ENHANCEMENT_LEVEL
        self._use_card_packs = False
        self._ordinary_three_side = 1
        # 格式1.0保留16条路径，隐藏的两条只用于无损往返旧方案，不参与预览或执行。
        self._unused_config_stages = [
            {"subs": list(stage.sides), "clover_level": stage.clover_level}
            for stage in RECOMMENDED_STAGES[MAX_ENHANCEMENT_LEVEL:]
        ]

        for star in range(self.rowCount()):
            stage_item = QTableWidgetItem(f"{star} → {star + 1}")
            stage_item.setFlags(stage_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            stage_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.setItem(star, 0, stage_item)

            defaults = RECOMMENDED_STAGES[star].sides
            for slot, default in enumerate(defaults, start=1):
                combo = QComboBox(self)
                options = allowed_side_stars(star, slot - 1)
                fixed_unused = options == (None,)
                for side_star in options:
                    combo.addItem("×" if side_star is None else side_star_text(side_star), side_star)
                    if side_star is None:
                        combo.setItemData(combo.count() - 1, "不使用该副卡槽位", Qt.ItemDataRole.ToolTipRole)
                combo.setCurrentIndex(combo.findData(default))
                combo.setEnabled(combo.count() > 1)
                if fixed_unused:
                    combo.setToolTip("0→1至5→6仅使用副卡1，该槽位固定不使用")
                if slot == 2:
                    combo.currentIndexChanged.connect(lambda _index, row=star: self._sync_third_side(row))
                combo.currentIndexChanged.connect(self.plan_changed.emit)
                self.side_combos[(star, slot - 1)] = combo
                self.setCellWidget(star, slot, combo)

            self._sync_third_side(star)
            clover = QComboBox(self)
            clover.addItems(CLOVER_OPTIONS[:1] if star < 3 else CLOVER_OPTIONS)
            clover.setEnabled(clover.count() > 1)
            if star < 3:
                clover.setToolTip("0→1、1→2、2→3 固定不使用四叶草")
            clover.currentIndexChanged.connect(self.plan_changed.emit)
            self.clover_combos[star] = clover
            self.setCellWidget(star, 4, clover)

            quality_widget = QualityChoiceWidget(f"{star}→{star + 1}", editable=star < 3, parent=self)
            quality_widget.selection_changed.connect(self.plan_changed.emit)
            self.quality_widgets[star] = quality_widget
            self.setCellWidget(star, 5, quality_widget)
            probability_item = QTableWidgetItem("—")
            probability_item.setFlags(probability_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            probability_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.probability_items[star] = probability_item
            self.setItem(star, 6, probability_item)
            for column in range(1, 6):
                background_item = QTableWidgetItem()
                background_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self.setItem(star, column, background_item)
            self.setRowHeight(star, 35)

        header = self.horizontalHeader()
        header.setStretchLastSection(False)
        for column in range(7):
            header.setSectionResizeMode(column, header.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, header.ResizeMode.Stretch)
        header.setMinimumSectionSize(65)
        self.fit_all_rows_height()

    def fit_all_rows_height(self) -> None:
        """完整展示表头和 14 行；页面外层滚动区负责纵向滚动。"""
        for star, widget in self.quality_widgets.items():
            height = 35
            if not widget.editable:
                label = widget.description_label
                height = max(height, QFontMetrics(label.font()).height() + 6)
            self.setRowHeight(star, height)
        height = self.horizontalHeader().sizeHint().height() + self.verticalHeader().length()
        self.setFixedHeight(height + 2 * self.frameWidth() + 2)

    def resizeEvent(self, event) -> None:
        """窗口宽度改变后重新计算只读说明的行高。"""
        super().resizeEvent(event)
        if hasattr(self, "quality_widgets") and len(self.quality_widgets) == self.rowCount():
            self.fit_all_rows_height()

    def _sync_third_side(self, star: int) -> None:
        """副卡必须从左向右连续放置，清空第二槽时同步清空并锁定第三槽。"""
        third = self.side_combos[(star, 2)]
        has_second = self.side_combos[(star, 1)].currentData() is not None
        if not has_second:
            third.setCurrentIndex(third.findData(None))
        third.setEnabled(star < self._max_level and has_second and third.count() > 1)

    def set_max_level(self, max_level: int) -> None:
        """到达目标星级之后的行保留展示，但不可编辑并置灰。"""
        self._max_level = max_level
        for star in range(self.rowCount()):
            active = star < max_level
            for column in range(self.columnCount()):
                item = self.item(star, column)
                flags = item.flags()
                item.setFlags(flags | Qt.ItemFlag.ItemIsEnabled if active else flags & ~Qt.ItemFlag.ItemIsEnabled)
                item.setBackground(QBrush() if active else QBrush(QColor(0, 0, 0, 55)))
            for column in range(1, 6):
                widget = self.cellWidget(star, column)
                if widget is not None:
                    # 单选也可能是固定星级或卡包“1或2”，不能因提高强化上限而重新解锁。
                    fixed_choice = isinstance(widget, QComboBox) and widget.count() <= 1
                    widget.setEnabled(active and not fixed_choice)
            self._sync_third_side(star)

    def set_card_pack_mode(self, enabled: bool) -> None:
        """开包时3→4固定为1或2；关闭后恢复此前普通路径，不扩展其他槽位。"""
        if self._use_card_packs == enabled:
            return
        combo = self.side_combos[(3, 0)]
        if enabled:
            self._ordinary_three_side = combo.currentData()
        self._use_card_packs = enabled
        combo.blockSignals(True)
        try:
            combo.clear()
            options = (SIDE_ONE_OR_TWO,) if enabled else allowed_side_stars(3, 0)
            for value in options:
                combo.addItem(side_star_text(value), value)
            combo.setCurrentIndex(0 if enabled else max(0, combo.findData(self._ordinary_three_side)))
            combo.setToolTip("卡包强化固定使用一张1星或2星副卡，二选一，不同时使用" if enabled else "")
        finally:
            combo.blockSignals(False)
        combo.setEnabled(3 < self._max_level and combo.count() > 1)

    def update_quality_availability(self, qualities: set[str], allow_non_good: bool, *, use_card_packs=False) -> None:
        for star, widget in self.quality_widgets.items():
            non_good_slot = star < 3 or any(level <= 9 for slot in range(3)
                                          for level in side_star_choices(self.side_combos[(star, slot)].currentData()))
            allowed = qualities if allow_non_good and non_good_slot else qualities & {"good"}
            forced_all = use_card_packs and 1 <= star <= 9
            widget.set_available_qualities(set(PACK_QUALITIES) if forced_all else allowed, forced_all=forced_all)
            widget.set_side_description([self.side_combos[(star, slot)].currentData() for slot in range(3)],
                                        good_only=not allow_non_good)
        self.fit_all_rows_height()

    def stage_plan(self, main_star: int) -> dict:
        main_star = max(0, min(self.rowCount() - 1, main_star))
        return {
            "stage": f"{main_star}-{main_star + 1}",
            "active": main_star < self._max_level,
            "subs": [
                self.side_combos[(main_star, slot)].currentData()
                for slot in range(3)
            ],
            "clover": self.clover_combos[main_star].currentText(),
            "clover_level": self.clover_combos[main_star].currentIndex(),
            "qualities": self.quality_widgets[main_star].selected_qualities(),
        }

    def all_stage_plans(self) -> list[dict]:
        return [self.stage_plan(star) for star in range(self.rowCount())]

    def apply_recommended_path(self, *, binding_policy="unbound_only", card_packs=False) -> None:
        """按绑定策略选择推荐路径。保留低星品质和未提供的行。"""
        clovers = recommended_clovers(binding_policy)
        self.blockSignals(True)
        try:
            stages = RECOMMENDED_STAGES if binding_policy == "unbound_only" else BOUND_RECOMMENDED_STAGES
            paths = PACK_RECOMMENDED_SIDES if card_packs else tuple(stage.sides for stage in stages)
            for star, sides in enumerate(paths[:self.rowCount()]):
                for slot, side_star in enumerate(sides):
                    combo = self.side_combos[(star, slot)]
                    if star == 3 and slot == 0 and self._use_card_packs:
                        side_star = SIDE_ONE_OR_TWO
                    combo.setCurrentIndex(combo.findData(side_star))
            for star, level in enumerate(clovers):
                self.clover_combos[star].setCurrentIndex(level)
        finally:
            self.blockSignals(False)
        self.plan_changed.emit()

    def sync_recommended_clovers(self, binding_policy: str) -> None:
        """只跟随切换完整的推荐表，已手调的草保留到用户主动点击一键设定。"""
        current = tuple(self.clover_combos[star].currentIndex() for star in range(self.rowCount()))
        target = recommended_clovers(binding_policy)
        other = "unbound_only" if binding_policy == "bound_only" else "bound_only"
        if current == target or current != recommended_clovers(other):
            return
        self.blockSignals(True)
        try:
            for star, level in enumerate(target):
                self.clover_combos[star].setCurrentIndex(level)
        finally:
            self.blockSignals(False)
        self.plan_changed.emit()

    def refresh_probabilities(self, guild_bonus: float, vip_bonus: float) -> None:
        for star in range(self.rowCount()):
            plan = self.stage_plan(star)
            if SIDE_ONE_OR_TWO in plan["subs"]:
                probabilities = [success_probability(star, (level, None, None), plan["clover_level"], guild_bonus, vip_bonus)
                                 for level in (1, 2)]
                item = self.probability_items[star]
                if all(value is not None for value in probabilities):
                    low, high = sorted(probabilities)
                    item.setText(f"{low * 100:.2f}～{high * 100:.2f}%")
                    item.setToolTip("好卡副卡基准：" + "；".join(f"{level}星 {value:.2%}" for level, value in zip((1, 2), probabilities)))
                else:
                    item.setText("—")
                    item.setToolTip("缺少1或2星副卡的好卡基准数据")
                continue
            probability = success_probability(
                star, tuple(plan["subs"]), plan["clover_level"], guild_bonus, vip_bonus,
            )
            item = self.probability_items[star]
            item.setText("—" if probability is None else f"{probability:.2%}")
            item.setToolTip(
                "表格仅提供好卡副卡的基础数据；勾选中/差卡时此处仍显示好卡基准。"
                if probability is not None else
                "此路径缺少首副卡或超出表格支持的星级差，无法按表格计算。"
            )


class ReservationPanel(QGroupBox):
    """A 模式目标卡三槽预留的只读运行预览。"""

    current_star_changed = pyqtSignal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("A 模式 · 目标卡强化插入", parent)
        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.target_name_label = QLabel("付费战斗卡（示例）", self)
        self.current_star_spin = QSpinBox(self)
        self.current_star_spin.setRange(0, MAX_ENHANCEMENT_LEVEL - 1)
        self.current_star_spin.setValue(11)
        self.current_star_spin.setToolTip("仅用于原型预览；正式运行时由背包扫描获得")
        self.current_star_spin.valueChanged.connect(self.current_star_changed.emit)
        self.target_limit_label = QLabel("12 星", self)
        form.addRow("唯一目标卡", self.target_name_label)
        form.addRow("模拟识别星级", self.current_star_spin)
        form.addRow("强化上限", self.target_limit_label)
        layout.addLayout(form)

        self.slot_labels: list[QLabel] = []
        slot_grid = QGridLayout()
        for slot in range(3):
            title = QLabel(f"预留槽 {slot + 1}", self)
            value = QLabel("待计算", self)
            value.setFrameShape(QFrame.Shape.StyledPanel)
            value.setAlignment(Qt.AlignmentFlag.AlignCenter)
            value.setMinimumHeight(42)
            slot_grid.addWidget(title, 0, slot)
            slot_grid.addWidget(value, 1, slot)
            self.slot_labels.append(value)
        layout.addLayout(slot_grid)

        self.insert_status = QLabel("等待当前路径副卡准备完成", self)
        self.insert_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.insert_status.setFrameShape(QFrame.Shape.StyledPanel)
        self.insert_status.setMinimumHeight(32)
        layout.addWidget(self.insert_status)

        batch_tip = QLabel("按当前路径批量准备副卡；目标强化后，按实际星级重新准备。", self)
        batch_tip.setObjectName("helperText")
        batch_tip.setWordWrap(True)
        layout.addWidget(batch_tip)

    def refresh(
        self,
        target_name: str,
        target_limit: int,
        stage_plan: dict,
        enabled: bool,
    ) -> None:
        self.setEnabled(enabled)
        self.target_name_label.setText(target_name or "尚未选择")
        self.target_limit_label.setText(f"{target_limit} 星")
        if not enabled:
            for label in self.slot_labels:
                label.setText("B 模式不使用")
            self.insert_status.setText("当前运行 B 模式素材循环")
            return
        for slot, star in enumerate(stage_plan["subs"]):
            self.slot_labels[slot].setText("不使用" if star is None else f"需要 {side_star_text(star)} 星\n尚未预留")
        self.insert_status.setText("预留齐全后：立即插入一次目标卡强化")


class CardEnhancerPrototype(QMainWindow):
    """共用强化方案编辑器；运行可以交给 FAA 主序列或独立体验版。"""

    def __init__(self, plan_directory: Path | None = None, *, start_in_faa=None, stop_in_faa=None, parent=None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.start_in_faa, self.stop_in_faa = start_in_faa, stop_in_faa
        standalone = "enhancer_faa_config" in PATHS
        self.plan_store = PlanStore(plan_directory) if plan_directory is not None else local_plan_store()
        self.setObjectName("cardEnhancerWindow")
        self.plan_metadata = new_metadata()
        self.current_plan_path: Path | None = None
        self.plan_editable = True
        self._loading_plan = False
        self._close_after_run = False
        self.setWindowTitle("FAA强卡" if start_in_faa else ("FAA 强卡器 · 体验版" if standalone else "FAA 强卡器 · TEST"))
        self.resize(760, 860)
        self.setMinimumSize(720, 720)
        self._initial_palette = QPalette(QApplication.palette())
        self._build_ui()
        disable_setting_wheel_interactions(self)
        self._connect_signals()
        self._apply_faa_style()
        self._refresh_mode()
        self._refresh_material_dependent_controls()
        self._refresh_preview()
        self._clean_config = deepcopy(self.collect_config())
        try:
            default_path = self.plan_store.restore_default()
            # FAA 可能正在按 UUID 查找同一方案；不能在打开详情页时自动改写它的身份。
            conflicts = [] if self.start_in_faa else self.plan_store.repair_uuid_conflicts()
            self._refresh_plan_list()
            self.load_plan(default_path)
        except (OSError, ValueError) as error:
            if not self.start_in_faa:
                raise
            self._show_operation_status(f"无法打开方案库：{error}", color_level=1)
            return
        if conflicts:
            QMessageBox.warning(self, "方案 UUID 已调整", "\n".join(conflicts))

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        shell_layout = QVBoxLayout(central)
        shell_layout.setContentsMargins(6, 6, 6, 6)
        self.primary_tabs = QTabWidget(central)
        self.editor_page = QWidget(self.primary_tabs)
        self.statistics_page = StatisticsPage(self.primary_tabs)
        self.reserved_page = QWidget(self.primary_tabs)
        self.executor = EnhancementExecutor(self.plan_store, card_id_order()[0], self.primary_tabs,
                                            start_in_faa=self.start_in_faa, stop_in_faa=self.stop_in_faa)
        self.executor.running_changed.connect(self._set_running_ui)
        self.primary_tabs.addTab(self.editor_page, "强化方案编辑器")
        self.primary_tabs.addTab(self.executor, "强化详情" if self.start_in_faa else "强化执行器")
        self.primary_tabs.addTab(self.statistics_page, "强化统计数据")
        self.primary_tabs.addTab(self.reserved_page, "预留")
        shell_layout.addWidget(self.primary_tabs)
        root_layout = QVBoxLayout(self.editor_page)
        root_layout.setContentsMargins(14, 12, 14, 12)
        root_layout.setSpacing(10)

        title_layout = QHBoxLayout()
        title_block = QVBoxLayout()
        title = QLabel("FAA 强卡器" if "enhancer_faa_config" in PATHS else "FAA 内置强卡器", self)
        title.setObjectName("pageTitle")
        title.setToolTip(f"方案保存位置：{self.plan_store.directory}")
        title_block.addWidget(title)
        title_layout.addLayout(title_block)
        title_layout.addStretch(1)
        logic_button = QPushButton("查看强化逻辑…", self)
        logic_button.clicked.connect(self._show_logic_dialog)
        title_layout.addWidget(logic_button)
        self.prototype_badge = QLabel("TEST", self)
        self.prototype_badge.setObjectName("statusBadge")
        self.prototype_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_layout.addWidget(self.prototype_badge)
        self.prototype_badge.setVisible(not self.start_in_faa)
        root_layout.addLayout(title_layout)

        toolbar = QFrame(self)
        self.plan_toolbar = toolbar
        toolbar.setObjectName("planToolbar")
        plan_row = QHBoxLayout(toolbar)
        plan_row.setContentsMargins(12, 8, 12, 8)
        plan_row.addWidget(QLabel("浏览方案", toolbar))
        self.plan_selector = QComboBox(toolbar)
        plan_row.setSpacing(6)
        self.plan_selector.setFixedWidth(150)
        self.plan_selector.setToolTip("选择后直接打开对应的强卡方案")
        self.plan_selector.activated.connect(self._open_selected_plan)
        plan_row.addWidget(self.plan_selector)
        for attribute, label, callback in (("new_button", "新建", self._new_plan),
                                           ("save_button", "保存", self._save_plan),
                                           ("delete_button", "删除", self._delete_plan)):
            button = QPushButton(label, toolbar)
            button.setFixedWidth(54)
            button.clicked.connect(callback)
            setattr(self, attribute, button)
            plan_row.addWidget(button)
        self.new_button.setToolTip("复制当前方案，生成新 UUID 并立即保存")
        self.import_button = QPushButton("从外部导入 JSON…", toolbar)
        self.import_button.setFixedWidth(108)
        self.import_button.clicked.connect(self._import_plan)
        plan_row.addWidget(self.import_button)
        self.operation_status_label = QLabel(toolbar)
        self.operation_status_label.setObjectName("operationStatus")
        status_size_policy = QSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        status_size_policy.setRetainSizeWhenHidden(True)
        self.operation_status_label.setSizePolicy(status_size_policy)
        self.operation_status_label.setFixedWidth(154)
        self.operation_status_label.hide()
        self.operation_status_effect = QGraphicsOpacityEffect(self.operation_status_label)
        self.operation_status_label.setGraphicsEffect(self.operation_status_effect)
        self.operation_status_animation = QPropertyAnimation(self.operation_status_effect, b"opacity", self)
        self.operation_status_animation.setDuration(800)
        self.operation_status_animation.finished.connect(self.operation_status_label.hide)
        self.operation_status_timer = QTimer(self)
        self.operation_status_timer.setSingleShot(True)
        self.operation_status_timer.setInterval(2600)
        self.operation_status_timer.timeout.connect(self._fade_operation_status)
        plan_row.addWidget(self.operation_status_label)
        plan_row.addStretch(1)
        root_layout.addWidget(toolbar)

        self.plan_information_group = QGroupBox("方案信息", self)
        self.plan_information_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        plan_information_layout = QVBoxLayout(self.plan_information_group)
        plan_information_layout.setContentsMargins(12, 16, 12, 10)
        plan_information_layout.setSpacing(8)
        self.default_plan_notice = QLabel(
            "当前为内置强卡基准方案，仅供查阅，不可编辑、保存、重命名或删除。点击“新建”复制后编辑。", central
        )
        self.default_plan_notice.setObjectName("defaultPlanNotice")
        self.default_plan_notice.setWordWrap(True)
        self.default_plan_notice.hide()
        root_layout.addWidget(self.default_plan_notice)
        self.plan_uuid_label = QLabel(self.plan_information_group)
        self.plan_uuid_label.setObjectName("helperText")
        self.plan_uuid_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        plan_information_layout.addWidget(self.plan_uuid_label)
        tips_row = QHBoxLayout()
        tips_row.addWidget(QLabel("方案名称", self.plan_information_group))
        self.plan_name_edit = QLineEdit(self.plan_information_group)
        self.plan_name_edit.setMaximumWidth(180)
        self.plan_name_edit.setToolTip("修改名称后保存即可重命名当前方案")
        tips_row.addWidget(self.plan_name_edit)
        tips_row.addWidget(QLabel("方案说明", self.plan_information_group))
        self.plan_tips_edit = QLineEdit(self.plan_information_group)
        self.plan_tips_edit.textChanged.connect(self._refresh_preview)
        tips_row.addWidget(self.plan_tips_edit, 1)
        plan_information_layout.addLayout(tips_row)
        root_layout.addWidget(self.plan_information_group)

        self.settings_scroll = self._build_settings_scroll()
        root_layout.addWidget(self.settings_scroll, 1)

        self.logic_dialog = self._build_logic_dialog()
        self.config_preview_dialog = QDialog(self)
        self.config_preview_dialog.setWindowTitle("TEST · 配置预览")
        self.config_preview_dialog.resize(700, 720)
        preview_layout = QVBoxLayout(self.config_preview_dialog)
        preview_layout.addWidget(self._build_test_config_panel())

        bottom_layout = QHBoxLayout()
        self.validation_label = QLabel("就绪", self)
        self.validation_label.setObjectName("helperText")
        bottom_layout.addWidget(self.validation_label, 1)
        self.validate_button = QPushButton("检查当前设置" if self.start_in_faa else "TEST · 检查当前设置", self.editor_page)
        self.preview_button = QPushButton("TEST · 查看配置预览", self.editor_page)
        self.validate_button.clicked.connect(self.validate_and_report)
        self.preview_button.clicked.connect(self._show_config_preview)
        bottom_layout.addWidget(self.validate_button)
        bottom_layout.addWidget(self.preview_button)
        self.preview_button.setVisible(not self.start_in_faa)
        root_layout.addLayout(bottom_layout)

    def _build_settings_scroll(self) -> QScrollArea:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(10)

        mode_group = QGroupBox("强化模式", body)
        mode_layout = QVBoxLayout(mode_group)
        self.mode_a_radio = QRadioButton("A · 目标卡插入模式", mode_group)
        self.mode_b_radio = QRadioButton("B · 素材卡强化模式", mode_group)
        self.mode_a_radio.setChecked(True)
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.mode_a_radio, 0)
        self.mode_group.addButton(self.mode_b_radio, 1)
        mode_layout.addWidget(self.mode_a_radio)
        a_tip = QLabel(
            "在B模式基础上，优先[目标卡]强化，预留素材，并插入强化。 "
            "目标卡必须绑定。请确保[目标卡]在背包中仅有一张，多余的放入储藏室。", mode_group)
        a_tip.setObjectName("helperText")
        a_tip.setWordWrap(True)
        mode_layout.addWidget(a_tip)
        mode_layout.addWidget(self.mode_b_radio)
        b_tip = QLabel("所有已选好卡均可作为强化主卡，先推进高星；同星按用卡顺序优先选择，不再等待某一卡面的库存清零。", mode_group)
        b_tip.setObjectName("helperText")
        b_tip.setWordWrap(True)
        mode_layout.addWidget(b_tip)
        layout.addWidget(mode_group)

        target_group = QGroupBox("目标与停止条件", body)
        self.target_group = target_group
        target_layout = QVBoxLayout(target_group)
        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_input_row = QWidget(target_group)
        target_input_layout = QHBoxLayout(target_input_row)
        target_input_layout.setContentsMargins(0, 0, 0, 0)
        target_input_layout.setSpacing(4)
        self.target_card_edit = QLineEdit(target_input_row)
        self.target_card_edit.setReadOnly(True)
        self.target_card_edit.setPlaceholderText("点击右侧放大镜选择")
        self.target_search_button = QToolButton(target_input_row)
        self.target_search_button.setToolTip("从具体卡片中选择 A 模式目标卡")
        self.target_search_button.setFixedWidth(30)
        self.target_search_button.clicked.connect(self._open_target_picker)
        target_input_layout.addWidget(self.target_card_edit, 1)
        target_input_layout.addWidget(self.target_search_button)
        self.enhancement_limit_combo = QComboBox(target_group)
        for star in range(1, MAX_ENHANCEMENT_LEVEL + 1):
            self.enhancement_limit_combo.addItem(f"{star} 星", star)
        self.enhancement_limit_combo.setCurrentIndex(self.enhancement_limit_combo.findData(12))
        self.enhancement_limit_combo.setToolTip(
            "A 模式：目标卡到达该星级后停止；B 模式：只统计绑定符合策略、恰为该星级的所选好卡，超星不计。"
        )
        self.max_result_count_spin = QSpinBox(target_group)
        self.max_result_count_spin.setRange(1, 9999)
        self.max_result_count_spin.setValue(1)
        self.max_result_count_spin.setSuffix(" 张")
        self.max_result_count_spin.setToolTip("仅 B 模式使用：绑定符合策略的所选素材好卡（不转-0），恰为目标星级的总数达到此数量时停止；已有计入，超星不计。")
        self.binding_combo = QComboBox(target_group)
        for policy in binding_policies_for_mode("material_rotation"):
            self.binding_combo.addItem(BINDING_POLICY_LABELS[policy], policy)
        self.binding_combo.setToolTip(
            "仅不绑：主卡、副卡、四叶草、香料均不绑（仅 B 模式）。\n"
            "仅绑定：主卡和香料必须绑定。不绑卡只能直接用作副卡，不能先强化。"
        )

        def target_column(label_text: str, control: QWidget) -> QWidget:
            column = QWidget(target_group)
            column_layout = QVBoxLayout(column)
            column_layout.setContentsMargins(0, 0, 0, 0)
            column_layout.setSpacing(4)
            column_layout.addWidget(QLabel(label_text, column))
            column_layout.addWidget(control)
            return column

        self.limit_column = target_column("强化上限星级", self.enhancement_limit_combo)
        self.binding_column = target_column("绑定策略", self.binding_combo)
        self.mode_option_stack = QStackedWidget(target_group)
        target_page = target_column("A 模式目标卡", target_input_row)
        count_page = target_column("B 模式最大强化数", self.max_result_count_spin)
        self.target_card_label = target_page.layout().itemAt(0).widget()
        self.max_result_count_label = count_page.layout().itemAt(0).widget()
        self.mode_option_stack.addWidget(target_page)
        self.mode_option_stack.addWidget(count_page)
        target_row.addWidget(self.limit_column, 1)
        target_row.addWidget(self.binding_column, 1)
        target_row.addWidget(self.mode_option_stack, 1)
        target_layout.addLayout(target_row)
        supply_options = QVBoxLayout()
        supply_options.setSpacing(4)
        self.unbound_side_row = QWidget(target_group)
        side_row = QHBoxLayout(self.unbound_side_row)
        side_row.setContentsMargins(0, 0, 0, 0)
        side_row.addWidget(QLabel("允许使用的不绑副卡最高星级", self.unbound_side_row))
        self.unbound_side_combo = QComboBox(self.unbound_side_row)
        for star in range(MAX_ENHANCEMENT_LEVEL):
            self.unbound_side_combo.addItem(f"{star} 星", star)
        self.unbound_side_combo.setToolTip("0 星始终允许。仅直接用作副卡，仍需符合用卡、路径和品质设置。")
        side_row.addWidget(self.unbound_side_combo)
        side_row.addStretch()
        self.use_card_pack_checkbox = QCheckBox("允许开卡包补充卡片", target_group)
        self.clover_fallback_checkbox = QCheckBox("绑定草耗尽时，允许使用同级不绑四叶草（仅1、2级）", target_group)
        self.clover_fallback_checkbox.setToolTip("优先使用绑定四叶草。1级只能用1级替代，2级只能用2级替代。")
        supply_options.addWidget(self.use_card_pack_checkbox)
        supply_options.addWidget(self.clover_fallback_checkbox)
        supply_options.addWidget(self.unbound_side_row)
        target_layout.addLayout(supply_options)
        self.binding_policy_hint = QLabel(target_group)
        self.binding_policy_hint.setObjectName("helperText")
        self.binding_policy_hint.setWordWrap(True)
        target_layout.addWidget(self.binding_policy_hint)
        layout.addWidget(target_group)

        material_group = QGroupBox("用卡设置（有序）", body)
        material_layout = QVBoxLayout(material_group)
        self.material_cards = MaterialCardList(material_group)
        material_layout.addWidget(self.material_cards)
        layout.addWidget(material_group)

        stage_group = QGroupBox("逐星强化方案", body)
        self.stage_group = stage_group
        stage_layout = QVBoxLayout(stage_group)
        bonus_row = QHBoxLayout()
        bonus_row.addWidget(QLabel("公会合成屋等级", stage_group))
        self.guild_level_combo = QComboBox(stage_group)
        for level in range(7):
            self.guild_level_combo.addItem(f"{level} 级", level)
        self.guild_level_combo.setCurrentIndex(self.guild_level_combo.findData(6))
        self.guild_level_combo.setToolTip("0 级为无加成；1～6 级对应 3%、4%、6%、8%、12%、16%")
        bonus_row.addWidget(self.guild_level_combo)
        self.guild_bonus_label = QLabel("公会加成 16%", stage_group)
        bonus_row.addWidget(self.guild_bonus_label)
        bonus_row.addWidget(QLabel("VIP 等级", stage_group))
        self.vip_level_combo = QComboBox(stage_group)
        for level in range(13):
            self.vip_level_combo.addItem(f"{level} 级", level)
        self.vip_level_combo.setCurrentIndex(self.vip_level_combo.findData(9))
        bonus_row.addWidget(self.vip_level_combo)
        self.vip_bonus_label = QLabel("VIP 加成 9%", stage_group)
        bonus_row.addWidget(self.vip_bonus_label)
        bonus_row.addStretch(1)
        self.recommended_bound_path_button = QPushButton("一键设定路径：绑定", stage_group)
        self.recommended_unbound_path_button = QPushButton("一键设定路径：不绑", stage_group)
        self.recommended_unbound_path_button.setToolTip("填写不绑副卡和四叶草推荐（0→1至13→14）。")
        self.recommended_path_button = self.recommended_unbound_path_button
        for button in (self.recommended_bound_path_button, self.recommended_unbound_path_button):
            bonus_row.addWidget(button)
        stage_layout.addLayout(bonus_row)
        self.allow_non_good_checkbox = QCheckBox("允许0-9星中差卡作为副卡", stage_group)
        self.allow_non_good_checkbox.setChecked(True)
        self.allow_non_good_checkbox.setToolTip(
            "0→1、1→2、2→3 可手动选品质；3→4 起按此开关和用卡列表自动生成。"
        )
        stage_layout.addWidget(self.allow_non_good_checkbox)
        self.card_pack_path_hint = QLabel(PACK_PATH_MESSAGE, stage_group)
        self.card_pack_path_hint.setObjectName("helperText")
        self.card_pack_path_hint.setWordWrap(True)
        self.card_pack_path_hint.hide()
        stage_layout.addWidget(self.card_pack_path_hint)
        source_tip = QLabel(
            "成功率仅供好卡参考。",
            stage_group,
        )
        source_tip.setObjectName("helperText")
        source_tip.setWordWrap(True)
        stage_layout.addWidget(source_tip)
        self.stage_table = StagePlanTable(stage_group)
        self.stage_table.set_max_level(self.enhancement_limit_combo.currentData())
        self.stage_table.apply_recommended_path()
        self.recommended_bound_path_button.clicked.connect(
            lambda: self.stage_table.apply_recommended_path(
                binding_policy=self.binding_combo.currentData(), card_packs=self.use_card_pack_checkbox.isChecked()))
        self.recommended_unbound_path_button.clicked.connect(lambda: self.stage_table.apply_recommended_path())
        stage_layout.addWidget(self.stage_table)
        layout.addWidget(stage_group)
        layout.addStretch(1)

        scroll.setWidget(body)
        return scroll

    def _build_preview_panel(self) -> QWidget:
        panel = QWidget(self)
        panel.setMinimumWidth(390)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.setSpacing(10)

        self.reservation_panel = ReservationPanel(panel)
        layout.addWidget(self.reservation_panel)

        cursor_group = QGroupBox("B 素材循环状态预览", panel)
        cursor_form = QFormLayout(cursor_group)
        self.material_main_label = QLabel("瓜皮护罩", cursor_group)
        self.recipe_cursor_label = QLabel("瓜皮护罩配方", cursor_group)
        self.rotation_rule_label = QLabel("按用卡顺序选择可制造配方，不锁定主卡卡面", cursor_group)
        self.pending_rule_label = QLabel("全部已选好卡：高星优先，同星按用卡顺序", cursor_group)
        cursor_form.addRow("同星优先卡面", self.material_main_label)
        cursor_form.addRow("优先配方候选", self.recipe_cursor_label)
        cursor_form.addRow("制卡选择", self.rotation_rule_label)
        cursor_form.addRow("主卡选择", self.pending_rule_label)
        layout.addWidget(cursor_group)

        rules_group = QGroupBox("当前模式说明", panel)
        rules_layout = QVBoxLayout(rules_group)
        self.mode_summary = QLabel(rules_group)
        self.mode_summary.setWordWrap(True)
        self.mode_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rules_layout.addWidget(self.mode_summary)
        layout.addWidget(rules_group)

        layout.addStretch(1)
        return panel

    def _build_logic_dialog(self) -> QDialog:
        dialog = QDialog(self)
        dialog.setWindowTitle("强化逻辑说明与运行状态预览")
        dialog.resize(680, 680)
        layout = QVBoxLayout(dialog)
        intro = QLabel(
            "此窗口用于解释当前设置对应的强化行为；关闭后不影响已设置参数。",
            dialog,
        )
        intro.setObjectName("helperText")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(self._build_preview_panel(), 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.hide)
        layout.addWidget(buttons)
        return dialog

    def _show_logic_dialog(self) -> None:
        self._refresh_preview()
        self.logic_dialog.show()
        self.logic_dialog.raise_()
        self.logic_dialog.activateWindow()

    def _show_config_preview(self) -> None:
        self._refresh_preview()
        self.config_preview_dialog.show()
        self.config_preview_dialog.raise_()
        self.config_preview_dialog.activateWindow()

    def _build_test_config_panel(self) -> QWidget:
        """构建仅用于独立 Demo 调试的只读配置分页。"""
        panel = QWidget(self)
        panel.setObjectName("testConfigPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(6, 0, 0, 0)

        preview_group = QGroupBox("TEST · 配置预览（只读）", panel)
        preview_layout = QVBoxLayout(preview_group)
        preview_group.setToolTip("此处展示实际保存的强卡方案JSON；测试版方案保存在独立plans目录。")
        self.config_preview = QPlainTextEdit(preview_group)
        self.config_preview.setReadOnly(True)
        self.config_preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        preview_layout.addWidget(self.config_preview)
        layout.addWidget(preview_group)
        return panel

    def _connect_signals(self) -> None:
        self.mode_group.idToggled.connect(lambda _id, checked: checked and self._refresh_mode())
        self.target_card_edit.textChanged.connect(self._refresh_preview)
        self.enhancement_limit_combo.currentIndexChanged.connect(
            lambda _index: self.stage_table.set_max_level(self.enhancement_limit_combo.currentData())
        )
        self.enhancement_limit_combo.currentIndexChanged.connect(self._refresh_preview)
        self.max_result_count_spin.valueChanged.connect(self._refresh_preview)
        self.binding_combo.currentIndexChanged.connect(self._on_binding_changed)
        self.binding_combo.currentIndexChanged.connect(self._refresh_preview)
        self.material_cards.cards_changed.connect(self._refresh_material_dependent_controls)
        self.material_cards.cards_changed.connect(self._refresh_preview)
        self.allow_non_good_checkbox.toggled.connect(self._refresh_material_dependent_controls)
        self.allow_non_good_checkbox.toggled.connect(self._refresh_preview)
        self.use_card_pack_checkbox.toggled.connect(self._on_card_pack_toggled)
        self.unbound_side_combo.currentIndexChanged.connect(self._refresh_preview)
        self.clover_fallback_checkbox.toggled.connect(self._refresh_preview)
        self.stage_table.plan_changed.connect(self._refresh_reservation)
        self.stage_table.plan_changed.connect(self._refresh_material_dependent_controls)
        self.stage_table.plan_changed.connect(self._refresh_preview)
        self.stage_table.plan_changed.connect(self._refresh_probabilities)
        self.guild_level_combo.currentIndexChanged.connect(self._refresh_probabilities)
        self.guild_level_combo.currentIndexChanged.connect(self._refresh_preview)
        self.vip_level_combo.currentIndexChanged.connect(self._refresh_probabilities)
        self.vip_level_combo.currentIndexChanged.connect(self._refresh_preview)
        self.reservation_panel.current_star_changed.connect(self._refresh_reservation)
        self.reservation_panel.current_star_changed.connect(self._refresh_preview)

    def _apply_faa_style(self) -> None:
        from function.globals import EXTRA

        self.setFont(EXTRA.Q_FONT)
        helper_color = EXTRA.get_user_text_color(
            9,
            "dark" if self.palette().color(QPalette.ColorRole.Window).lightness() < 128 else "light",
        )
        point_size = max(8, self.font().pointSize() - 1)
        # 系统的 AlternateBase 可能是高饱和主题色；大面积面板只使用页面中性色。
        window_color = self.palette().color(QPalette.ColorRole.Window)
        text_color = self.palette().color(QPalette.ColorRole.WindowText)
        panel_color = QColor(
            round(window_color.red() * 0.96 + text_color.red() * 0.04),
            round(window_color.green() * 0.96 + text_color.green() * 0.04),
            round(window_color.blue() * 0.96 + text_color.blue() * 0.04),
        ).name()
        panel_border = QColor(
            round(window_color.red() * 0.88 + text_color.red() * 0.12),
            round(window_color.green() * 0.88 + text_color.green() * 0.12),
            round(window_color.blue() * 0.88 + text_color.blue() * 0.12),
        ).name()
        self.setStyleSheet(
            f"""
            QMainWindow#cardEnhancerWindow {{ background-color: {window_color.name()}; color: {text_color.name()}; }}
            QLabel#pageTitle {{ font-size: {self.font().pointSize() + 4}pt; }}
            QLabel#dialogTitle {{ font-size: {self.font().pointSize() + 2}pt; }}
            QLabel#helperText {{ color: #{helper_color}; font-size: {point_size}pt; }}
            QLabel#materialSourceHint {{ color: #{helper_color}; }}
            QFrame#planToolbar, QFrame#statisticsMetric {{
                background-color: {panel_color}; border: 1px solid {panel_border}; border-radius: 6px;
            }}
            QLabel#defaultPlanNotice, QLabel#statisticsAttempt {{
                background-color: {panel_color}; padding: 8px 12px; border-radius: 6px;
            }}
            QLabel#statusBadge {{ border: 1px solid palette(mid); padding: 4px 9px; border-radius: 4px; }}
            QFrame#materialCardRow:hover {{ border-color: palette(highlight); }}
            QFrame#materialCardRow QToolButton {{ font-weight: bold; }}
            QAbstractItemView, QLineEdit, QTextEdit, QPlainTextEdit {{
                selection-background-color: palette(highlight);
                selection-color: palette(highlighted-text);
            }}
            """
        )
        # 等级下拉框按实际字体预留文字、箭头及弹出列表滚动条的宽度。
        # 部分 Qt 风格的 sizeHint 会低估两位数选项，切换主题后也需重新计算。
        for combo in (self.unbound_side_combo, self.enhancement_limit_combo,
                      self.guild_level_combo, self.vip_level_combo):
            metrics = QFontMetrics(combo.font())
            text_width = max(metrics.horizontalAdvance(combo.itemText(i)) for i in range(combo.count()))
            scrollbar_width = combo.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent, None, combo)
            combo.setMinimumWidth(max(combo.sizeHint().width(), text_width + 24) + scrollbar_width)
        self.target_search_button.setIcon(
            create_qt_icon(self.palette().color(QPalette.ColorRole.ButtonText), "magnifier")
        )
        self._apply_operation_status_color()

    @staticmethod
    def _softened_system_palette(source: QPalette) -> QPalette:
        """保留少量系统主题色，避免红色等强调色形成大面积高对比色块。"""
        palette = QPalette(source)
        for group in (
            QPalette.ColorGroup.Active,
            QPalette.ColorGroup.Inactive,
            QPalette.ColorGroup.Disabled,
        ):
            base = palette.color(group, QPalette.ColorRole.Base)
            accent = palette.color(group, QPalette.ColorRole.Highlight)
            # 用不透明混色模拟 12% 强调色透明覆盖，兼容原生 Windows 控件。
            softened = QColor(
                round(base.red() * 0.88 + accent.red() * 0.12),
                round(base.green() * 0.88 + accent.green() * 0.12),
                round(base.blue() * 0.88 + accent.blue() * 0.12),
            )
            palette.setColor(group, QPalette.ColorRole.Highlight, softened)
            palette.setColor(
                group,
                QPalette.ColorRole.HighlightedText,
                palette.color(group, QPalette.ColorRole.Text),
            )
        return palette

    def set_theme_mode(self, theme: str) -> None:
        if theme == "system":
            palette = self._softened_system_palette(self._initial_palette)
            QApplication.setPalette(palette)
            self.setPalette(palette)
        elif theme in {"light", "dark"}:
            palette = create_theme_palette(theme)
            QApplication.setPalette(palette)
            self.setPalette(palette)
        else:
            raise ValueError(f"未知主题: {theme}")
        self._apply_faa_style()
        self.stage_table.fit_all_rows_height()

    def is_mode_a(self) -> bool:
        return self.mode_a_radio.isChecked()

    def _refresh_mode(self) -> None:
        mode_a = self.is_mode_a()
        previous_policy = self.binding_combo.currentData()
        policies = binding_policies_for_mode("target_card_interrupt" if mode_a else "material_rotation")
        self.binding_combo.blockSignals(True)
        self.binding_combo.clear()
        for policy in policies:
            self.binding_combo.addItem(BINDING_POLICY_LABELS[policy], policy)
        self.binding_combo.setCurrentIndex(self.binding_combo.findData(
            previous_policy if previous_policy in policies else "bound_only"
        ))
        self.binding_combo.blockSignals(False)
        self.binding_combo.setEnabled(len(policies) > 1)
        if mode_a and previous_policy == "unbound_only" and not self._loading_plan:
            self.stage_table.sync_recommended_clovers("bound_only")
            self._show_operation_status("A 模式仅支持绑定，已切换为仅绑定", 9)
        self.target_card_edit.setEnabled(mode_a)
        self.target_search_button.setEnabled(mode_a)
        self.mode_option_stack.setCurrentIndex(0 if mode_a else 1)
        self._refresh_card_pack_constraints()
        self._refresh_reservation()
        self._refresh_mode_summary()
        self._refresh_preview()

    def _open_target_picker(self) -> None:
        forbidden = {card.name for card in self.material_cards.cards()}
        dialog = TargetCardPickerDialog(
            forbidden_names=forbidden,
            selected_name=self.target_card_edit.text(),
            parent=self,
        )
        disable_setting_wheel_interactions(dialog)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_name:
            self.target_card_edit.setText(dialog.selected_name)

    def _refresh_material_dependent_controls(self) -> None:
        packs = self.use_card_pack_checkbox.isChecked() and self.binding_combo.currentData() != "unbound_only"
        if packs and not self.allow_non_good_checkbox.isChecked():
            self.allow_non_good_checkbox.blockSignals(True)
            self.allow_non_good_checkbox.setChecked(True)
            self.allow_non_good_checkbox.blockSignals(False)
        qualities = self.material_cards.available_qualities()
        enabled = self.allow_non_good_checkbox.isChecked()
        self.stage_table.set_card_pack_mode(packs)
        self.stage_table.update_quality_availability(qualities, enabled, use_card_packs=packs)

    def _on_card_pack_toggled(self, checked: bool) -> None:
        if self._loading_plan:
            return
        if checked:
            target_base, _ = split_card_face(self.target_card_edit.text().strip())
            if self.binding_combo.currentData() == "unbound_only":
                self._refresh_card_pack_constraints()
                return
            if self.is_mode_a() and target_base in {card.name for card in required_pack_cards()}:
                self.use_card_pack_checkbox.blockSignals(True)
                self.use_card_pack_checkbox.setChecked(False)
                self.use_card_pack_checkbox.blockSignals(False)
                QMessageBox.warning(self, "目标卡与开卡包冲突", "目标卡不能同时作为副卡。请先更换A模式目标卡，再允许开卡包。")
                return
            answer = QMessageBox.question(self, "开卡包设置确认", PACK_SELECTION_MESSAGE + "\n\n是否允许开卡包补充卡片？",
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                         QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self.use_card_pack_checkbox.blockSignals(True)
                self.use_card_pack_checkbox.setChecked(False)
                self.use_card_pack_checkbox.blockSignals(False)
        self._refresh_card_pack_constraints()
        self._refresh_preview()

    def _on_binding_changed(self) -> None:
        if not self._loading_plan:
            self.stage_table.sync_recommended_clovers(self.binding_combo.currentData())
            self._refresh_card_pack_constraints()

    def _refresh_card_pack_constraints(self) -> None:
        if self._loading_plan or getattr(self, "_pack_updating", False):
            return
        self._pack_updating = True
        try:
            zero_qualities = self.stage_table.quality_widgets[0].selected_qualities()
            unbound = self.binding_combo.currentData() == "unbound_only"
            bound_only = self.binding_combo.currentData() == "bound_only"
            self.unbound_side_row.setVisible(bound_only)
            self.clover_fallback_checkbox.setVisible(bound_only)
            if not bound_only:
                self.unbound_side_combo.setCurrentIndex(0)
                self.clover_fallback_checkbox.setChecked(False)
            self.use_card_pack_checkbox.setVisible(not unbound)
            if unbound:
                self.use_card_pack_checkbox.blockSignals(True)
                self.use_card_pack_checkbox.setChecked(False)
                self.use_card_pack_checkbox.blockSignals(False)
            packs = self.use_card_pack_checkbox.isChecked()
            self.recommended_bound_path_button.setVisible(not unbound)
            self.recommended_unbound_path_button.setVisible(unbound)
            self.recommended_bound_path_button.setText("一键设定路径：卡包强卡" if packs else "一键设定路径：绑定")
            sides = "卡包副卡（0→1至13→14）" if packs else "绑定副卡（0→1至12→13）"
            self.recommended_bound_path_button.setToolTip(f"填写{sides}，并按绑定策略设定四叶草至14星。")
            self.card_pack_path_hint.setVisible(packs)
            self.material_cards.set_required_cards(required_pack_cards() if packs else ())
            if packs:
                self.allow_non_good_checkbox.setChecked(True)
            self.allow_non_good_checkbox.setEnabled(not packs)
            self.allow_non_good_checkbox.setToolTip("开卡包时必须允许使用非好卡作为副卡" if packs else
                "前三条路径可逐行选择品质；3→4起按用卡列表自动生成。")
            self._refresh_material_dependent_controls()
            if packs and zero_qualities:
                # 开包锁定1→2和2→3的0星品质，但不能顺带改掉0→1的手选项。
                widget = self.stage_table.quality_widgets[0]
                widget._updating = True
                try:
                    for quality, checkbox in widget.checkboxes.items():
                        checkbox.setChecked(quality in zero_qualities)
                finally:
                    widget._updating = False
        finally:
            self._pack_updating = False

    def _refresh_probabilities(self) -> None:
        guild_bonus = GUILD_BONUSES[self.guild_level_combo.currentData()]
        vip_bonus = VIP_BONUSES[self.vip_level_combo.currentData()]
        self.guild_bonus_label.setText(f"公会加成 {guild_bonus:.0%}")
        self.vip_bonus_label.setText(f"VIP 加成 {vip_bonus:.0%}")
        self.stage_table.refresh_probabilities(guild_bonus, vip_bonus)

    def _refresh_reservation(self) -> None:
        current_star = self.reservation_panel.current_star_spin.value()
        self.reservation_panel.refresh(
            target_name=self.target_card_edit.text().strip(),
            target_limit=self.enhancement_limit_combo.currentData(),
            stage_plan=self.stage_table.stage_plan(current_star),
            enabled=self.is_mode_a(),
        )

    def _refresh_mode_summary(self) -> None:
        if self.is_mode_a():
            text = (
                "A = 完整 B 素材循环 + 当前目标星级的三槽预留 + 预留完成后的目标卡强化插入。\n\n"
                "目标卡必须绑定，固定到所选转职卡面，且必须与所有素材卡和配方目标不同。"
                "目标预留相关制卡每次恒为 1 张。"
            )
        else:
            text = (
                "B 模式不设置固定目标卡，符合绑定策略的已选好卡均可继续强化。"
                "先推进高星，同星按用户用卡顺序选择。"
                "配方耗尽只影响制造，不排除该卡库存，也不等待某一卡面的库存清零。\n\n"
                f"每张素材卡强化到 {self.enhancement_limit_combo.currentData()} 星后不再继续强化；"
                f"背包中绑定符合策略的所选素材好卡（不转-0），恰为该星级的总数达到 {self.max_result_count_spin.value()} 张时停止；"
                "已有计入，超星不计。"
            )
        grass_rule = ("1、2级绑定草耗尽可用同级不绑草，其他草须绑定。"
                      if self.clover_fallback_checkbox.isChecked() else "四叶草须绑定。")
        binding_summary = {
            "unbound_only": "仅不绑：主卡、副卡、草、香料全不绑；绑定物品视为不存在。",
            "bound_only": f"仅绑定：主卡和香料须绑定。{grass_rule}不绑卡只能直接用作副卡，不能先强化。"
        }.get(self.binding_combo.currentData(), "")
        self.mode_summary.setText(text + "\n\n" + binding_summary)
        self.binding_policy_hint.setText(binding_summary)

    def validation_errors(self) -> list[str]:
        errors: list[str] = []
        cards = self.material_cards.cards()
        good_cards = [card for card in cards if card.quality == "good"]
        mode = "target_card_interrupt" if self.is_mode_a() else "material_rotation"
        if self.binding_combo.currentData() not in binding_policies_for_mode(mode):
            errors.append("绑定策略与当前模式不兼容；A 模式不支持仅不绑。")
        if not good_cards and not self.is_mode_a():
            errors.append("用卡设置中至少需要一张好卡，供 B 素材循环选择强化主卡。")
        if self.is_mode_a():
            target_name = self.target_card_edit.text().strip()
            target_base, target_stage = split_card_face(target_name)
            if not target_name:
                errors.append("A 模式必须设置唯一目标卡卡面。")
            elif target_stage is None:
                errors.append("A 模式目标卡必须选定具体转职阶段。")
            if any(card.name == target_base for card in cards):
                errors.append("目标卡不能同时出现在用卡设置中，否则可能被制作或合成。")
        for star, widget in self.stage_table.quality_widgets.items():
            if star < self.enhancement_limit_combo.currentData() and not widget.selected_qualities():
                errors.append(f"{star}→{star + 1} 至少选择一种副卡品质。")
        try:
            validate_card_pack_constraints(self.collect_config(), require_path_coverage=True)
        except ValueError as error:
            errors.append(str(error))
        return errors

    def collect_preview(self) -> dict:
        current_target_star = self.reservation_panel.current_star_spin.value()
        target_name = self.target_card_edit.text().strip()
        target_base, target_stage = split_card_face(target_name)
        data = {
            "prototype_only": True,
            "mode": "target_card_interrupt" if self.is_mode_a() else "material_rotation",
            "enhancement_limit": self.enhancement_limit_combo.currentData(),
            "binding_policy": self.binding_combo.currentText(),
            "max_unbound_side_star": self.unbound_side_combo.currentData(),
            "allow_unbound_low_clovers": self.clover_fallback_checkbox.isChecked(),
            "use_cards": [
                {
                    **asdict(card),
                    "precise_name": f"{split_card_face(card.name)[0]}-0",
                    "transfer_stage": 0,
                }
                for card in self.material_cards.cards()
            ],
            "allow_non_good_0_9": self.allow_non_good_checkbox.isChecked(),
            "use_card_packs": self.use_card_pack_checkbox.isChecked(),
            "probability_settings": {
                "guild_house_level": self.guild_level_combo.currentData(),
                "guild_bonus_percent": GUILD_BONUSES[self.guild_level_combo.currentData()] * 100,
                "vip_level": self.vip_level_combo.currentData(),
                "vip_bonus_percent": VIP_BONUSES[self.vip_level_combo.currentData()] * 100,
                "basis": "锑食.xlsx 强卡页好卡基准；公会与 VIP 加成按用户对照图",
            },
            "material_loop": {
                "result_star": max(used_side_stars(self.stage_table.stage_plan(current_target_star)["subs"]), default=0)
                               if self.is_mode_a() else self.enhancement_limit_combo.currentData(),
                "max_result_count": None if self.is_mode_a() else self.max_result_count_spin.value(),
                "main_card_transfer_stage": 0,
                "side_card_transfer_stage": 0,
                "main_selection": "all_selected_good_cards",
                "main_priority": ["star_desc", "use_cards_order"],
                "recipe_selection": "first_makeable_selected_recipe",
            },
            "target_card": None,
            "stages": self.stage_table.all_stage_plans(),
        }
        if self.is_mode_a():
            data["target_card"] = {
                "name": target_name,
                "base_name": target_base,
                "transfer_stage": target_stage,
                "fixed_transfer_stage": True,
                "require_inventory_count": 1,
                "require_bound": True,
                "detected_star_preview": current_target_star,
                "max_level": self.enhancement_limit_combo.currentData(),
                "forbid_in_use_cards": True,
                "make_target": False,
                "enhance_count_per_insert": 1,
                "reserve_preview": self.stage_table.stage_plan(current_target_star)["subs"],
                "insert_when": "all_required_slots_ready",
            }
        return data

    def collect_config(self) -> dict:
        """持久化用户选择；品质、卡面、成功率和运行状态均在使用时推导。"""
        metadata = dict(self.plan_metadata, tips=self.plan_tips_edit.text())
        config = {
            "meta_data": metadata,
            "mode": "target_card_interrupt" if self.is_mode_a() else "material_rotation",
            "enhancement_limit": self.enhancement_limit_combo.currentData(),
            "binding_policy": self.binding_combo.currentData(),
            "use_cards": [card.name for card in self.material_cards.cards()],
            "allow_non_good_0_9": self.allow_non_good_checkbox.isChecked(),
            "use_card_packs": self.use_card_pack_checkbox.isChecked(),
            "probability_settings": {
                "guild_house_level": self.guild_level_combo.currentData(),
                "vip_level": self.vip_level_combo.currentData(),
            },
            "stages": [],
        }
        if config["binding_policy"] == "bound_only":
            config["max_unbound_side_star"] = self.unbound_side_combo.currentData()
        # 未开启时沿用已有方案格式，旧方案不会因此自动允许消耗不绑草。
        if config["binding_policy"] == "bound_only" and self.clover_fallback_checkbox.isChecked():
            config["allow_unbound_low_clovers"] = True
        for star in range(self.stage_table.rowCount()):
            source = self.stage_table.stage_plan(star)
            stage = {"subs": source["subs"], "clover_level": source["clover_level"]}
            if star < 3:
                stage["qualities"] = source["qualities"]
            config["stages"].append(stage)
        config["stages"].extend(deepcopy(self.stage_table._unused_config_stages))
        if self.is_mode_a():
            config["target_card"] = self.target_card_edit.text().strip()
        else:
            config["max_result_count"] = self.max_result_count_spin.value()
        return config

    def _catalog_for_config(self, config: dict) -> dict[str, CatalogCard]:
        validate_plan(config)
        catalog = {card.name: card for card in CARD_CATALOG}
        missing = [name for name in config["use_cards"] if name not in catalog or catalog[name].quality == "unknown"]
        if missing:
            raise ValueError("卡片资源不可用或品质未确认：" + "、".join(missing))
        qualities = {catalog[name].quality for name in config["use_cards"]}
        if "good" not in qualities:
            raise ValueError("用卡设置中至少需要一张好卡")
        allowed = qualities if config["allow_non_good_0_9"] else {"good"}
        if any(not set(stage["qualities"]) <= allowed for stage in config["stages"][:3]):
            raise ValueError("低星路径的允许品质与用卡或非好卡开关不一致")
        if config["mode"] == "target_card_interrupt":
            image = Path(PATHS["image"]["card"]) / "准备房间" / f"{config['target_card']}.png"
            if not image.is_file():
                raise ValueError("目标卡面资源不可用：" + config["target_card"])
        return catalog

    def apply_config(self, config: dict) -> None:
        config = normalize_card_pack_plan(config)
        catalog = self._catalog_for_config(config)
        self._loading_plan = True
        try:
            self.plan_metadata = deepcopy(config["meta_data"])
            self.plan_tips_edit.setText(self.plan_metadata["tips"])
            self.material_cards.set_required_cards(())
            self.material_cards.clear_cards()
            for name in config["use_cards"]:
                self.material_cards.add_card(MaterialCard(name, catalog[name].quality), emit=False)
            self.enhancement_limit_combo.setCurrentIndex(self.enhancement_limit_combo.findData(config["enhancement_limit"]))
            (self.mode_a_radio if config["mode"] == "target_card_interrupt" else self.mode_b_radio).setChecked(True)
            self._refresh_mode()
            self.binding_combo.setCurrentIndex(self.binding_combo.findData(config["binding_policy"]))
            self.unbound_side_combo.setCurrentIndex(self.unbound_side_combo.findData(config.get("max_unbound_side_star", 0)))
            self.clover_fallback_checkbox.setChecked(config.get("allow_unbound_low_clovers", False))
            self.use_card_pack_checkbox.setChecked(config["use_card_packs"])
            self.allow_non_good_checkbox.setChecked(config["allow_non_good_0_9"])
            for key, combo in (("guild_house_level", self.guild_level_combo), ("vip_level", self.vip_level_combo)):
                combo.setCurrentIndex(combo.findData(config["probability_settings"][key]))
            self.target_card_edit.setText(config.get("target_card", ""))
            self.max_result_count_spin.setValue(config.get("max_result_count", 1))
            self._refresh_material_dependent_controls()
            self.stage_table._unused_config_stages = deepcopy(config["stages"][MAX_ENHANCEMENT_LEVEL:])
            for star, stage in enumerate(config["stages"][:MAX_ENHANCEMENT_LEVEL]):
                for slot, value in enumerate(stage["subs"]):
                    combo = self.stage_table.side_combos[(star, slot)]
                    combo.setCurrentIndex(combo.findData(value))
                self.stage_table.clover_combos[star].setCurrentIndex(stage["clover_level"])
                if star < 3:
                    widget = self.stage_table.quality_widgets[star]
                    widget._updating = True
                    try:
                        for quality, checkbox in widget.checkboxes.items():
                            checkbox.setChecked(quality in stage["qualities"])
                    finally:
                        widget._updating = False
            self.stage_table.set_max_level(config["enhancement_limit"])
        finally:
            self._loading_plan = False
        self._clean_config = deepcopy(self.collect_config())
        self._set_plan_editable(config["meta_data"]["uuid"] != DEFAULT_PLAN_UUID)
        self._refresh_mode()
        self._refresh_preview()

    def _refresh_plan_list(self) -> None:
        entries, errors = self.plan_store.scan()
        self.plan_selector.blockSignals(True)
        try:
            self.plan_selector.clear()
            for path, plan in entries:
                self.plan_selector.addItem(path.stem, str(path))
                self.plan_selector.setItemData(self.plan_selector.count() - 1, plan["meta_data"]["uuid"], Qt.ItemDataRole.ToolTipRole)
            if self.current_plan_path:
                self.plan_selector.setCurrentIndex(self.plan_selector.findData(str(self.current_plan_path)))
        finally:
            self.plan_selector.blockSignals(False)
        self.plan_selector.setToolTip("\n".join(errors) if errors else str(self.plan_store.directory))
        self.executor.refresh_plans(entries)
        self.statistics_page.plan_names = {plan["meta_data"]["uuid"]: path.stem for path, plan in entries}
        self._refresh_preview()

    def load_plan(self, path: Path) -> None:
        config = self.plan_store.load(path)
        self.apply_config(config)
        self.current_plan_path = path.resolve()
        self.plan_name_edit.setText(path.stem)
        self._set_plan_editable(config["meta_data"]["uuid"] != DEFAULT_PLAN_UUID)
        self._clean_config = deepcopy(self.collect_config())
        self._refresh_plan_list()
        self._show_operation_status(f"已切换：{path.name}" if self.plan_editable else f"正在查阅：{path.name}")

    def save_plan(self, path: Path, *, save_as: bool = False, confirm_risks: bool = True) -> bool:
        errors = self.validation_errors()
        if errors:
            raise ValueError("；".join(errors))
        config = self.collect_config()
        self._catalog_for_config(config)
        if confirm_risks and not self._confirm_save_risks(config):
            return False
        config = self.plan_store.save(path, config, save_as=save_as)
        self.plan_metadata = config["meta_data"]
        self.current_plan_path = path.resolve()
        self.plan_name_edit.setText(path.stem)
        self._set_plan_editable(config["meta_data"]["uuid"] != DEFAULT_PLAN_UUID)
        self._clean_config = deepcopy(self.collect_config())
        self._refresh_plan_list()
        return True

    def _confirm_save_risks(self, config: dict) -> bool:
        for message in save_risk_messages(config):
            answer = QMessageBox.question(
                self, "强卡方案消耗风险确认", message + "\n\n仍要保存此方案吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._show_operation_status("已取消保存，修改未写入", 9)
                return False
        return True

    def _validate_import_for_save(self, config: dict) -> None:
        validate_plan(config, require_pack_coverage=True)
        self._catalog_for_config(config)
        if not self._confirm_save_risks(config):
            raise PlanSaveCancelled()

    def _confirm_discard(self) -> bool:
        name_unchanged = self.current_plan_path is None or self.plan_name_edit.text() == self.current_plan_path.stem
        if self.collect_config() == self._clean_config and name_unchanged:
            return True
        return QMessageBox.question(self, "尚未保存", "当前方案有未保存的修改，放弃修改并继续？") == QMessageBox.StandardButton.Yes

    def _try_open_plan(self, path: Path) -> None:
        if not self._confirm_discard():
            self._refresh_plan_list()
            return
        try:
            self.load_plan(path)
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self, "方案打开失败", str(error))
            self._refresh_plan_list()

    def _open_selected_plan(self, index: int) -> None:
        path = self.plan_selector.itemData(index)
        if path:
            self._try_open_plan(Path(path))
        else:
            self._refresh_plan_list()

    def _save_plan(self) -> None:
        if not self.plan_editable or self.current_plan_path is None:
            self._show_operation_status("基准方案仅供查阅，请点击新建", 9)
            return
        try:
            target = self.plan_store.path_for_name(self.plan_name_edit.text().strip())
            if target != self.current_plan_path and target.exists():
                raise ValueError("已有同名方案，请修改名称后保存")
            errors = self.validation_errors()
            if errors:
                raise ValueError("；".join(errors))
            config = self.collect_config()
            self._catalog_for_config(config)
            if not self._confirm_save_risks(config):
                return
            original = self.current_plan_path
            messages = self.plan_store.repair_uuid_conflicts({original})
            old_identity = self.plan_metadata["uuid"]
            self.save_plan(original, confirm_risks=False)
            if target != original:
                self.current_plan_path = self.plan_store.rename(original, target.stem)
                self.plan_name_edit.setText(target.stem)
                self._refresh_plan_list()
            self._show_operation_status(f"已保存：{self.current_plan_path.name}")
            if self.plan_metadata["uuid"] != old_identity:
                messages.append(f"当前方案 UUID {old_identity} 与其他方案冲突，已改为：{self.plan_metadata['uuid']}")
            if messages:
                QMessageBox.warning(self, "方案 UUID 已调整", "\n".join(messages))
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self, "方案保存失败", str(error))

    def _set_plan_editable(self, editable: bool) -> None:
        self.plan_editable = editable
        self.settings_scroll.widget().setEnabled(editable)
        self.plan_tips_edit.setEnabled(editable)
        self.plan_tips_edit.setReadOnly(not editable)
        self.plan_name_edit.setEnabled(editable)
        self.plan_name_edit.setReadOnly(not editable)
        self.save_button.setEnabled(editable)
        self.delete_button.setEnabled(editable)
        self.reservation_panel.current_star_spin.setEnabled(editable)
        self.default_plan_notice.setVisible(not editable)

    def _new_plan(self) -> None:
        try:
            config = self.collect_config()
            self._catalog_for_config(config)
            if not self._confirm_save_risks(config):
                return
            config["meta_data"] = new_metadata()
            target = self.plan_store.unique_path("新的方案")
            self.plan_store.save(target, config)
            self.load_plan(target)
            self._show_operation_status(f"已新建：{target.name}")
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self, "新建失败", str(error))

    def _import_plan(self) -> None:
        source, _ = QFileDialog.getOpenFileName(self, "从外部导入强卡方案", str(self.plan_store.directory), "JSON 文件 (*.json)")
        if not source or not self._confirm_discard():
            return
        try:
            target, _config, notice = self.plan_store.import_plan(Path(source), validator=self._validate_import_for_save)
            self.load_plan(target)
            self._show_operation_status(f"已导入：{target.name}")
            if notice:
                QMessageBox.warning(self, "导入方案 UUID 已调整", notice)
        except PlanSaveCancelled:
            return
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self, "导入失败", str(error))

    def _delete_plan(self) -> None:
        if not self.plan_editable or self.current_plan_path is None:
            self._show_operation_status("基准方案不可删除", 9)
            return
        answer = QMessageBox.question(self, "确认删除强卡方案", f"确定将【{self.current_plan_path.stem}】移入系统回收站吗？", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            deleted = self.current_plan_path
            self.plan_store.delete(deleted)
            self.load_plan(self.plan_store.restore_default())
            self._show_operation_status(f"已移入回收站：{deleted.name}")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "删除失败", str(error))

    def _show_operation_status(self, text: str, color_level: int = 3) -> None:
        self.operation_status_animation.stop()
        self.operation_status_timer.stop()
        self.operation_status_effect.setOpacity(1.0)
        self.operation_status_label.setText(text)
        self.operation_status_label.setToolTip(text)
        self.operation_status_label.setProperty("colorLevel", color_level)
        self._apply_operation_status_color()
        self.operation_status_label.show()
        self.operation_status_timer.start()

    def _apply_operation_status_color(self) -> None:
        theme = "dark" if self.palette().color(QPalette.ColorRole.Window).lightness() < 128 else "light"
        level = self.operation_status_label.property("colorLevel") or 3
        palette = QPalette(self.operation_status_label.palette())
        palette.setColor(QPalette.ColorRole.WindowText, QColor(f"#{EXTRA.get_user_text_color(level, theme)}"))
        self.operation_status_label.setPalette(palette)

    def _fade_operation_status(self) -> None:
        self.operation_status_animation.setStartValue(self.operation_status_effect.opacity())
        self.operation_status_animation.setEndValue(0.0)
        self.operation_status_animation.start()

    def _refresh_preview(self) -> None:
        if self._loading_plan:
            return
        if self.plan_editable and hasattr(self, "_clean_config") and self.collect_config() != self._clean_config:
            self.plan_metadata["version"] = PLAN_VERSION
            self.plan_metadata["faa_version"] = EXTRA.VERSION
        self._refresh_probabilities()
        self._refresh_reservation()
        self._refresh_mode_summary()
        cards = self.material_cards.cards()
        scope_plan = self.collect_config()
        for quality, column in self.material_cards.columns.items():
            column.set_source_hint(material_source_hint(scope_plan, quality),
                "只考虑强化上限以内的有效路径；中差卡只制造路径实际使用的0星卡。已有合格库存仍优先使用。"
                "\n启用卡包补卡时，从路径允许的星级中优先开包。")
        first_good = next((card.name for card in cards if card.quality == "good"), "没有可用好卡")
        self.material_main_label.setText(
            f"{split_card_face(first_good)[0]}-0" if first_good != "没有可用好卡" else first_good
        )
        self.recipe_cursor_label.setText(f"{first_good}配方" if cards else "没有可用配方")
        self.config_preview.setPlainText(json.dumps(self.collect_config(), ensure_ascii=False, indent=2))
        self.plan_uuid_label.setText(f"UUID：{self.plan_metadata['uuid']}   ·   格式：{self.plan_metadata['version']}   ·   FAA：{self.plan_metadata.get('faa_version') or '未记录'}")
        self.default_plan_notice.setVisible(self.plan_metadata["uuid"] == DEFAULT_PLAN_UUID)
        errors = self.validation_errors()
        self.validation_label.setText("；".join(errors) if errors else "设置检查通过")

    def validate_and_report(self) -> None:
        errors = self.validation_errors()
        if errors:
            QMessageBox.warning(self, "设置检查", "\n".join(f"• {error}" for error in errors))
        else:
            QMessageBox.information(self, "设置检查", "设置检查通过。")

    def save_screenshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.grab().save(str(path))

    def _set_running_ui(self, running: bool) -> None:
        """开始时切到执行器、收尾后允许关闭；方案编辑只影响后续运行。"""
        # 执行线程已深拷贝启动方案，编辑器无需锁定；基准方案仍由自身只读规则约束。
        if running:
            self.primary_tabs.setCurrentWidget(self.executor)
        elif self._close_after_run:
            self.close()

    def closeEvent(self, event) -> None:
        """关闭运行窗口先请求中止，等后台核对结束后关闭，绝不强杀线程。"""
        if self.executor.workers:
            self._close_after_run = True
            self.executor.stop_execution()
            event.ignore()
        else:
            event.accept()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="FAA 强卡器独立 UI 原型")
    parser.add_argument("--screenshot", type=Path, help="离屏保存截图后退出")
    parser.add_argument(
        "--theme",
        choices=("system", "light", "dark"),
        default="system",
        help="跟随系统，或强制亮色/暗色评审",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.screenshot:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication(sys.argv)
    apply_faa_application_style(app)
    app.setApplicationName("FAA 强卡器 · 体验版" if "enhancer_faa_config" in PATHS else "FAA 强卡器 · TEST")
    window = CardEnhancerPrototype()
    window.set_theme_mode(args.theme)
    window.show()
    if args.screenshot:
        QTimer.singleShot(
            350,
            lambda: (window.save_screenshot(args.screenshot), app.quit()),
        )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
