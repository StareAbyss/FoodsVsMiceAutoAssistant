"""FAA 运行框的历史区与双单人并行日志区。"""
import math

from PyQt6 import QtCore, QtWidgets
from PyQt6.QtCore import pyqtSignal

from function.globals import EXTRA


class ParallelLogPanel(QtWidgets.QFrame):
    """两个独立可滚动的角色区，结束后保留在当前运行历史中。"""

    def __init__(self, make_browser, before, parent=None):
        super().__init__(parent)
        self.before = before
        self.started = False
        self.closed = False
        self.cancelled = False
        self.finished = set()
        self.labels = {}
        self.browsers = {}
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                           QtWidgets.QSizePolicy.Policy.Fixed)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(5)
        for player_id in (1, 2):
            card = QtWidgets.QFrame(self)
            border = "#454b52" if EXTRA.THEME == "dark" else "#c8d3df"
            card.setStyleSheet(f"QFrame {{border:1px solid {border};}} QLabel {{border:0;}}")
            card.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                               QtWidgets.QSizePolicy.Policy.Fixed)
            card_layout = QtWidgets.QVBoxLayout(card)
            card_layout.setContentsMargins(6, 4, 6, 4)
            card_layout.setSpacing(3)
            label = QtWidgets.QLabel(card)
            label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                QtWidgets.QSizePolicy.Policy.Fixed)
            browser = make_browser(growing=False)
            browser.setFixedHeight(round(browser.fontMetrics().height() * 8.5))
            browser.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            card_layout.addWidget(label)
            card_layout.addWidget(browser)
            layout.addWidget(card)
            self.labels[player_id] = label
            self.browsers[player_id] = browser
            self.set_status(player_id, "运行中", 4 if player_id == 1 else 2)

    def set_status(self, player_id, status, level):
        label = self.labels[player_id]
        label.setText(f"{player_id}P · {status}")
        label.setStyleSheet(f"color:#{EXTRA.get_user_text_color(level)};border:0;")

    def mark_done(self, player_id):
        if not self.cancelled and player_id in self.labels:
            self.finished.add(player_id)
            self.set_status(player_id, "已完成", 3)

    def close_batch(self, *, cancelled=False):
        self.closed = True
        self.cancelled = self.cancelled or cancelled
        for player_id in (1, 2):
            if player_id not in self.finished:
                self.set_status(player_id, "已中止" if self.cancelled else "已结束", 9)


class RunLogPanel(QtWidgets.QScrollArea):
    """沿用 QTextBrowser 渲染普通日志，并在并行批次插入上下两个 QTextBrowser。"""

    anchorClicked = pyqtSignal(QtCore.QUrl)

    def __init__(self, original_browser):
        parent = original_browser.parentWidget()
        super().__init__(parent)
        self.setObjectName("RunLogPanel")
        self.setSizePolicy(original_browser.sizePolicy())
        self.setMinimumSize(original_browser.minimumSize())
        self.setMaximumSize(original_browser.maximumSize())
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = QtWidgets.QWidget()
        self.feed = QtWidgets.QVBoxLayout(self.body)
        self.feed.setContentsMargins(0, 0, 0, 0)
        self.feed.setSpacing(0)
        # 内容高度变化时更新外层滚动区的最小尺寸，确保长日志能够完整滚动。
        self.feed.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetMinimumSize)
        self.feed.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.setWidget(self.body)
        layout_item = parent.layout().replaceWidget(original_browser, self)
        if layout_item is None:
            raise RuntimeError("无法定位 FAA 运行框布局")
        self.original = original_browser
        self.groups = {}
        self.accepted_run_id = None
        self._configure_browser(self.original, growing=True)
        self.feed.addWidget(self.original)
        self.public = self.original
        self.verticalScrollBar().rangeChanged.connect(lambda _a, _b: self.scroll_to_latest())

    def _configure_browser(self, browser, *, growing):
        browser.setParent(self.body)
        browser.setOpenLinks(False)
        browser.anchorClicked.connect(self.anchorClicked.emit)
        browser.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        browser.setStyleSheet("QTextBrowser {border:0;}")
        browser.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                              QtWidgets.QSizePolicy.Policy.Fixed)
        browser.document().setDocumentMargin(4)
        if growing:
            browser.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            browser.document().documentLayout().documentSizeChanged.connect(
                lambda size, target=browser: self._resize_public(target, size))
            self._resize_public(browser, browser.document().size())
        return browser

    @staticmethod
    def _resize_public(browser, size):
        # 普通日志区随内容增高，由外层滚动条负责浏览；两角色日志区高度固定，内部独立滚动。
        height = max(browser.fontMetrics().height(), math.ceil(size.height()) + 2)
        if browser.height() != height:
            browser.setFixedHeight(height)

    def make_browser(self, *, growing=True):
        browser = QtWidgets.QTextBrowser(self.body)
        browser.setFont(self.original.font())
        return self._configure_browser(browser, growing=growing)

    def scroll_to_latest(self):
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())

    def start_log_run(self, run_id):
        self.accepted_run_id = run_id

    def stop_log_run(self):
        for route_key, group in self.groups.items():
            if route_key[0] == self.accepted_run_id and not group.closed:
                group.close_batch(cancelled=True)
        self.accepted_run_id = None

    @staticmethod
    def key(route):
        return (route.run_id, route.batch_id)

    def accepts_begin(self, route):
        return route is not None and route.run_id == self.accepted_run_id and self.key(route) not in self.groups

    def begin_batch(self, route):
        group = ParallelLogPanel(self.make_browser, self.public, self.body)
        self.groups[self.key(route)] = group
        self.feed.addWidget(group)
        self.public = self.make_browser()
        group.after = self.public
        self.feed.addWidget(self.public)
        self.scroll_to_latest()

    def browser_for(self, route=None):
        if route is None:
            return self.public
        group = self.groups.get(self.key(route))
        if group is None:
            # 清屏后晚到的旧批次消息只留文件日志，不能混进下一轮运行框。
            return None
        if route.player_id in (1, 2):
            group.started = True
            return group.browsers[route.player_id]
        if not group.started and not group.closed:
            return group.before
        return group.after

    def mark_done(self, route):
        group = self.groups.get(self.key(route)) if route is not None else None
        if group is not None:
            group.mark_done(route.player_id)

    def end_batch(self, route, *, cancelled=False):
        group = self.groups.get(self.key(route)) if route is not None else None
        if group is not None:
            group.close_batch(cancelled=cancelled)

    def clear(self):
        self.stop_log_run()
        while self.feed.count():
            item = self.feed.takeAt(0)
            widget = item.widget()
            if widget is not None and widget is not self.original:
                widget.hide()
                widget.deleteLater()
        self.groups.clear()
        self.original.clear()
        self.feed.addWidget(self.original)
        self.public = self.original
        self._resize_public(self.original, self.original.document().size())
