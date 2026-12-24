"""FAA 强化统计数据页。历史文件只在打开页面或手动刷新时读取。"""

from datetime import datetime, timedelta

from PyQt6.QtCore import (
    QAbstractTableModel, QModelIndex, QObject, QRunnable, QSignalBlocker, Qt, QThreadPool, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QScrollArea,
    QSizePolicy, QStackedWidget, QStyle, QStyledItemDelegate, QTabBar, QTableView, QVBoxLayout, QWidget,
)

from function.card_enhancer.ui.enhancement_statistics import DEFAULT_STATISTICS_DIRECTORY
from function.card_enhancer.ui.statistics_charts import (
    QUALITY_NAMES, RATE_TIP, StatisticsChart, colors, percent, stage_name,
)
from function.card_enhancer.ui.statistics_history import BEIJING, History, Summary, read_history


class _Loaded(QObject):
    ready = pyqtSignal(object)


class _ReadHistory(QRunnable):
    """读取文件不占用主线程，也不访问执行器和游戏窗口。"""

    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.loaded = _Loaded()

    def run(self):
        try:
            data = read_history(self.directory)
        except Exception as error:
            # 目录整体不可读时也要恢复刷新按钮，不能让后台异常传出 Qt 线程。
            data = History(errors=[str(error)])
        self.loaded.ready.emit(data)


def _outcome(event):
    if event.result is None:
        return "未知"
    if event.result:
        return "成功"
    if event.dropped:
        return "降星"
    if event.after_state == "missing":
        return "消失"
    return "失败"


def _binding(value):
    return "绑定" if value else "不绑"


def _details(event, plan=None):
    """展示单次投入和事后实扫状态，空槽保留原编号。"""
    role = {"target": "目标卡", "temporary": "临时主卡", "material": "素材主卡"}.get(event.role, "主卡")
    mode = {"target_card_interrupt": "A模式", "material_rotation": "B模式"}.get(event.mode, "")
    lines = [f"{event.time:%Y-%m-%d %H:%M:%S}   {event.player}   {mode}   {role}",
             f"主卡    {event.main}   {event.star}星   {_binding(event.bound)}"]
    for slot, name, star, bound, quality in event.subs:
        lines.append(f"副卡{slot}    {name}   {star}星   {_binding(bound)}   {QUALITY_NAMES.get(quality, '')}")
    if event.clover:
        lines.append(f"{event.clover}    {_binding(event.clover_bound)}")
    if event.after is not None:
        lines.append(f"强化后    {event.after}星   {_binding(event.after_bound)}")
    if plan:
        # 长备注保留在悬停提示中，固定区只展示本次操作的投入和结果。
        return f"{lines[0]}    {plan}\n" + "     ·     ".join(lines[1:])
    if event.note:
        lines.append(event.note)
    return "\n".join(lines)


class _EventTable(QAbstractTableModel):
    """只为视口内的记录排版，避免为每次强化创建多列控件。"""

    columns = ("时间", "玩家", "主卡", "阶段", "副卡星级", "四叶草", "基础 + 加成", "结果")

    def __init__(self, table):
        super().__init__(table)
        self.rows = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.columns[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        event = self.rows[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.ToolTipRole:
            return _details(event)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if column == 0:
            return event.time.strftime("%m/%d %H:%M:%S")
        if column == 1:
            return event.player
        if column == 2:
            return event.main.removesuffix("-0")
        if column == 3:
            return stage_name(event.star)
        if column == 4:
            return " · ".join(str(item[2]) for item in event.subs)
        if column == 5:
            return event.clover.removesuffix("四叶草") or "—"
        if column == 6:
            return " + ".join(f"{rate:g}%" if rate is not None else "—" for rate in (event.base, event.bonus))
        return _outcome(event)


class _EventDelegate(QStyledItemDelegate):
    """行底色只区分结果，选中时轻微加深，避免系统高亮色盖住结果。"""

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect
        ink = option.palette.text().color()
        result = index.model().rows[index.row()].result
        selected = option.state & QStyle.StateFlag.State_Selected
        if result is not None:
            tint = QColor("#36ae73" if result else "#e35b65")
            tint.setAlpha(37 if selected else 15)
            painter.fillRect(rect, tint)
        if selected:
            accent = QColor(ink)
            accent.setAlpha(16)
            painter.fillRect(rect, accent)
        line = QColor(ink)
        line.setAlpha(22)
        painter.setPen(line)
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        painter.setPen(ink)
        painter.setFont(option.font)
        text = option.fontMetrics.elidedText(index.data(), Qt.TextElideMode.ElideRight, rect.width() - 4)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class StatisticsPage(QWidget):
    """各页共用运行范围，资源统计不受单卡和阶段筛选影响。"""

    def __init__(self, parent=None, directory=DEFAULT_STATISTICS_DIRECTORY):
        super().__init__(parent)
        self.directory = directory
        self.plan_names = {}
        self.history = History()
        self.selected = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(10)

        def choice(row, width, hint, entries=(), stretch=0):
            """超长方案名在下拉区横向收缩，不能撑大强卡窗口。"""
            combo = QComboBox(self)
            if stretch:
                combo.setMinimumWidth(width)
                combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            else:
                combo.setFixedWidth(width)
            combo.setToolTip(hint)
            for label, key in entries:
                combo.addItem(label, key)
            row.addWidget(combo, stretch)
            return combo

        filters = QHBoxLayout()
        self.period = choice(filters, 92, "按北京时间筛选", (("全部时间", None), ("今天", 1), ("近 7 天", 7), ("近 30 天", 30)))
        self.player = choice(filters, 88, "玩家")
        self.plan = choice(filters, 116, "按运行时的绑定策略筛选", (
            ("全部类型", None), ("绑定", "bound"), ("不绑定", "unbound_only")), stretch=2)
        self.session = choice(filters, 130, "按首次强化时间选择一次运行", stretch=3)
        self.refresh_button = QPushButton("刷新", self)
        self.refresh_button.clicked.connect(self.reload)
        filters.addWidget(self.refresh_button)
        folder = QPushButton("统计目录", self)
        folder.setToolTip(str(directory))
        folder.clicked.connect(self._open_directory)
        filters.addWidget(folder)
        layout.addLayout(filters)

        metrics = QHBoxLayout()
        metrics.setSpacing(7)
        self.metrics = []
        for title in ("强化次数", "实测成功率", "副卡消耗", "四叶草消耗", "强化方案"):
            frame = QFrame(self)
            frame.setObjectName("statisticsMetric")
            stack = QVBoxLayout(frame)
            stack.setContentsMargins(12, 9, 8, 9)
            stack.setSpacing(3)
            stack.addWidget(QLabel(title, frame))
            value, caption = QLabel("—", frame), QLabel(" ", frame)
            value.setStyleSheet("font-size: 21px; font-weight: bold;")
            value.setTextFormat(Qt.TextFormat.PlainText)
            if title == "强化方案":
                value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                value.setWordWrap(True)
            caption.setObjectName("helperText")
            stack.addWidget(value)
            stack.addWidget(caption)
            metrics.addWidget(frame, 1)
            self.metrics.append((value, caption))
        self.metrics[1][0].parent().setToolTip(RATE_TIP)
        layout.addLayout(metrics)

        views = QHBoxLayout()
        self.tabs = QTabBar(self)
        for name in ("成功率", "资源消耗产出", "逐次记录"):
            self.tabs.addTab(name)
        views.addWidget(self.tabs)
        self.outcome = choice(views, 105, "仅筛选下方记录", (
            ("全部结果", None), ("成功", "成功"), ("全部失败", "失败"), ("降星", "降星"), ("未知", "未知")))
        views.addStretch(1)
        self.main = choice(views, 118, "强化前的主卡", stretch=1)
        self.stage = choice(views, 96, "强化阶段")
        reset = QPushButton("重置", self)
        reset.clicked.connect(self._reset)
        views.addWidget(reset)
        layout.addLayout(views)

        self.content = QStackedWidget(self)
        self.canvas = StatisticsChart()
        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.canvas)
        self.content.addWidget(self.scroll)
        self.table = QTableView(self)
        self.model = _EventTable(self.table)
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setItemDelegate(_EventDelegate(self.table))
        for index, width in enumerate((112, 52, 106, 64, 82, 72, 130, 56)):
            self.table.setColumnWidth(index, width)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.content.addWidget(self.table)
        self.table.selectionModel().currentRowChanged.connect(self._show_attempt)
        self.empty = QLabel("正在读取强化记录…", self)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.content.addWidget(self.empty)
        self.content.setCurrentWidget(self.empty)
        layout.addWidget(self.content, 1)
        self.details = QLabel(self)
        self.details.setObjectName("statisticsAttempt")
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        self.details.hide()
        layout.addWidget(self.details)
        self.footer = QLabel(self)
        self.footer.setObjectName("helperText")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)

        self.filters = (self.period, self.player, self.plan, self.session, self.main, self.stage)
        for combo in self.filters:
            combo.currentIndexChanged.connect(self._filter)
        self.outcome.currentIndexChanged.connect(self._display)
        self.tabs.currentChanged.connect(self._filter)
        self.stage.hide()
        self.outcome.hide()

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()

    def reload(self):
        """再次打开或点击刷新时读到本轮刚落盘的记录，同一时间只读一次。"""
        if not self.refresh_button.isEnabled():
            return
        self.refresh_button.setEnabled(False)
        self.footer.setText("正在读取强化记录…")
        job = _ReadHistory(self.directory)
        job.loaded.ready.connect(self._loaded, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _open_directory(self):
        try:
            self.directory.mkdir(exist_ok=True, parents=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.directory))):
                self.footer.setText(f"无法打开统计目录  {self.directory}")
        except OSError as error:
            self.footer.setText(f"无法打开统计目录  {error}")

    @pyqtSlot(object)
    def _loaded(self, history):
        """刷新筛选候选，按原有身份保留选择，不靠列表序号匹配。"""
        self.refresh_button.setEnabled(True)
        self.history = history
        players, sessions, cards, stages = set(), {}, set(), set()
        for event in history.attempts:
            players.add(event.player)
            sessions.setdefault(event.session, event)
            cards.add(event.main)
            stages.add(event.star)

        def fill(combo, title, pairs):
            current = combo.currentData()
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem(title, None)
                for name, key in pairs:
                    combo.addItem(name, key)
                combo.setCurrentIndex(max(0, combo.findData(current)))

        fill(self.player, "全部玩家", ((p, p) for p in sorted(players)))
        fill(self.session, "全部运行", ((f"{e.time:%m/%d %H:%M:%S} · {e.player}", key)
                                   for key, e in reversed(sessions.items())))
        fill(self.main, "全部主卡", ((card, card) for card in sorted(cards)))
        fill(self.stage, "全部阶段", ((stage_name(s), s) for s in sorted(stages)))
        self._filter()

    def _reset(self):
        for combo in (*self.filters, self.outcome):
            with QSignalBlocker(combo):
                combo.setCurrentIndex(0)
        self._filter()

    def _filter(self):
        days, player, plan, session, main, star = (combo.currentData() for combo in self.filters)
        if self.tabs.currentIndex() != 2:
            star = None
        if self.tabs.currentIndex() == 1:
            main = None
        policies = ("bound_only", "mixed_prefer_bound") if plan == "bound" else (plan,)
        today = datetime.now(BEIJING).date()
        start = today - timedelta(days=days - 1) if days else None
        self.selected = [e for e in self.history.attempts
                         if (not start or start <= e.time.date() <= today)
                         and (not player or e.player == player) and (not plan or e.policy in policies)
                         and (not session or e.session == session) and (not main or e.main == main)
                         and (star is None or e.star == star)]
        self.summary = summary = Summary(self.selected, self.history.runs, start, today if days else None)
        names = {e.plan: self.plan_names.get(e.plan, f"历史方案 {e.plan[:8]}") for e in self.selected}
        name = "来自多个方案" if len(names) > 1 else next(iter(names.values()), "—")
        self.metrics[-1][0].setToolTip("\n".join(sorted(names.values())))
        total = summary.total
        green, gold, blue, _ = colors(self)
        values = (
            (f"{len(self.selected):,}", f"成功 {total.successes:,} 次", None),
            (percent(total.rate), f"预期 {percent(total.expected)}", green),
            (f"{sum(c.total() for c in summary.sub_stars.values()):,}", f"共 {len(summary.sub_cards)} 种卡片", blue),
            (f"{sum(c.total() for c in summary.clovers.values()):,}", f"共 {len(summary.clovers)} 种四叶草", gold),
            (name, f"共 {len(names)} 个方案", None),
        )
        for (label, caption), (value, detail, color) in zip(self.metrics, values):
            if label is self.metrics[-1][0]:
                label.setStyleSheet("font-size: 14px; font-weight: bold;")
                value = label.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, 113)
            else:
                label.setStyleSheet("font-size: 21px; font-weight: bold;" + (f"color: {color};" if color else ""))
            label.setText(value)
            caption.setText(detail)
        self._display()

    def _show_attempt(self, index):
        """选中某次强化后，直接列出对应卡槽和主卡变化。"""
        if not index.isValid():
            self.details.hide()
            return
        event = self.model.rows[index.row()]
        plan = self.plan_names.get(event.plan, f"历史方案 {event.plan[:8]}")
        self.details.setText(_details(event, plan))
        self.details.show()

    def _display(self):
        records = self.tabs.currentIndex() == 2
        resources = self.tabs.currentIndex() == 1
        self.main.setVisible(not resources)
        self.stage.setVisible(records)
        self.outcome.setVisible(records)
        self.details.hide()
        if not self.history.attempts:
            self.empty.setText("暂时没有强化记录" if not self.history.errors else "未读到有效的强化记录")
        else:
            self.empty.setText("没有符合筛选条件的记录")
        rows = self.selected
        if records:
            status = self.outcome.currentData()
            if status:
                rows = [e for e in rows if (e.result is False if status == "失败" else _outcome(e) == status)]
            self.model.replace(rows[::-1])
            self.table.scrollToTop()
        elif rows:
            self.canvas.display(self.summary, resources)
            self.scroll.verticalScrollBar().setValue(0)
        self.content.setCurrentWidget((self.table if records else self.scroll) if rows else self.empty)
        facts = []
        if self.selected:
            facts.append(f"{self.selected[0].time:%Y/%m/%d %H:%M} — {self.selected[-1].time:%Y/%m/%d %H:%M}")
            runs = len({e.session for e in self.selected})
            facts.append(f"{runs} 次运行")
            if resources:
                if self.summary.log_count < runs or self.summary.goal_count < runs:
                    facts.append("部分运行缺少日志或方案，仅汇总可核对的数据")
                if self.summary.pack_mismatch:
                    facts.append("开包与实扫有差异，按确认奖励计数")
            if self.summary.total.unknown:
                facts.append(f"结果未知 {self.summary.total.unknown} 次")
            if records:
                facts.append(f"显示 {len(rows):,} 条")
        for count, text in ((self.history.skipped, "无效行"), (self.history.duplicates, "重复记录"),
                            (len(self.history.errors), "文件读取异常")):
            if count:
                facts.append(f"{text} {count}")
        self.footer.setText("   ·   ".join(facts))
        self.footer.setToolTip("\n".join(self.history.errors))
