"""离屏验证正式掉落汇总信号、历史链接与滚动窗口，不初始化 FAA 日志。"""
import ast
import base64
import datetime
import math
from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, call
from uuid import uuid4
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import cv2
import numpy
import numpy as np
from PyQt6 import QtCore, QtWidgets
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import (QColor, QFontMetricsF, QPixmap, QTextBlockFormat, QTextCharFormat,
                         QTextCursor, QTextFormat, QTextFrameFormat, QTextLength)
from PyQt6.QtWidgets import QApplication
from function.common.run_log_context import current_log_route


class DropDetailLinksTest(TestCase):
    def test_queued_history_and_scroll(self):
        self.app = app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        class WindowBase(QtWidgets.QMainWindow):
            def __init__(self):
                super().__init__()
                container = QtWidgets.QWidget(self)
                self.setCentralWidget(container)
                layout = QtWidgets.QVBoxLayout(container)
                self.TextBrowser = QtWidgets.QTextBrowser(container)
                layout.addWidget(self.TextBrowser)

        logger, external = Mock(), Mock()
        extra = SimpleNamespace(THEME="light", USER_TEXT_COLOR_SCHEMES={"light": {9: "505050"}}, get_user_text_color=lambda _level: "505050")
        signal = SimpleNamespace()
        path = Path(__file__).resolve().parents[1] / "function/core/qmw_1_log.py"
        classes = [node for node in ast.parse(path.read_bytes()).body if isinstance(node, ast.ClassDef)]
        env = dict(globals(), QMainWindowLoadUI=WindowBase, EXTRA=extra, SIGNAL=signal,
                   CUS_LOGGER=logger, QDesktopServices=SimpleNamespace(openUrl=external))
        panel_path = path.parents[1] / "widget/run_log_panel.py"
        panel_classes = [node for node in ast.parse(panel_path.read_bytes()).body if isinstance(node, ast.ClassDef)]
        exec(compile(ast.Module(body=panel_classes, type_ignores=[]), str(panel_path), "exec"), env)
        exec(compile(ast.Module(body=classes, type_ignores=[]), str(path), "exec"), env)
        log = env["QMainWindowLog"]

        class Window(log):
            @staticmethod
            def start_print():
                pass

        win = Window()
        win.show()
        browser = win.TextBrowser.public
        self.addCleanup(win.close)
        def drain():
            for _ in range(5):
                app.processEvents()

        a = np.full((1800, 1200, 3), [0, 0, 255], np.uint8)
        b = np.full((40, 70, 3), [0, 255, 0], np.uint8)
        c = np.full((55, 80, 3), [255, 0, 0], np.uint8)
        s1 = "有效识别场次12场，总计30个物品。"
        s2 = "有效识别场次4场，总计8个物品。"

        def emit():
            signal.IMAGE_TO_UI.emit(
                {"1P 战利品": a, "1P 宝箱": b, "2P 战利品": c, "2P 宝箱": b}, summary=s1
            )
            a[:] = 0
            signal.IMAGE_TO_UI.emit({"2P 战利品": b, "2P 宝箱": c}, summary=s2, player_id=2)
            b[:] = 0
            signal.IMAGE_TO_UI.emit(
                {"1P 战利品": c, "1P 宝箱": c, "2P 战利品": c, "2P 宝箱": c}, summary=s1
            )

        thread = threading.Thread(target=emit)
        thread.start()
        thread.join()
        self.assertFalse(win._drop_details)
        drain()
        links = []
        block = browser.document().begin()
        while block.isValid():
            fragment = block.begin()
            while not fragment.atEnd():
                text = fragment.fragment()
                href = text.charFormat().anchorHref()
                if href and href not in links:
                    links.append(href)
                fragment += 1
            block = block.next()
        self.assertEqual(len(links), 3)
        self.assertEqual(browser.toPlainText().count("点击查看掉落详情"), 3)
        self.assertEqual(logger.info.call_args_list, [call(s1), call(s2), call(s1)])
        self.assertNotIn("<img", browser.toHtml())
        for idx, size, rgb in ((2, (80, 55), (0, 0, 255)), (0, (1200, 1800), (255, 0, 0)),
                               (1, (70, 40), (0, 255, 0)), (0, (1200, 1800), (255, 0, 0))):
            browser.anchorClicked.emit(QtCore.QUrl(links[idx]))
            drain()
            dialog = next(d for d in win.findChildren(QtWidgets.QDialog) if d.isVisible())
            scroll = dialog.findChild(QtWidgets.QScrollArea)
            grid = scroll.widget().layout()
            self.assertEqual(grid.count(), 4 if idx == 1 else 8)
            if idx == 2:
                self.assertEqual(grid.columnCount(), 2)
            for position, pid in enumerate((2,) if idx == 1 else (1, 2)):
                row, column = divmod(position, grid.columnCount())
                self.assertEqual(grid.itemAtPosition(row * 4, column).widget().text(), f"{pid}P 战利品")
                self.assertEqual(grid.itemAtPosition(row * 4 + 2, column).widget().text(), f"{pid}P 宝箱")
                self.assertFalse(grid.itemAtPosition(row * 4 + 3, column).widget().pixmap().isNull())
            label = grid.itemAtPosition(1, 0).widget()
            pixmap = label.pixmap()
            pixel = pixmap.toImage().pixelColor(0, 0)
            self.assertEqual((pixmap.width(), pixmap.height()), size)
            self.assertEqual((pixel.red(), pixel.green(), pixel.blue()), rgb)
            if idx == 0:
                self.assertEqual(label.size(), pixmap.size())
                self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
                self.assertGreater(scroll.horizontalScrollBar().maximum(), 0)
            dialog.close()
            app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            drain()
        win.open_text_browser_link(QtCore.QUrl("https://example.com"))
        self.assertEqual(external.call_count, 1)
        signal.IMAGE_TO_UI.emit(np.zeros((2, 2, 3), np.uint8))
        drain()
        self.assertIn("<img", browser.toHtml())
        signal.IMAGE_TO_UI.emit(np.empty((0, 0, 3), np.uint8), summary="失败", player_id=1)
        drain()
        self.assertEqual(len(win._drop_details), 3)
        self.assertEqual(logger.info.call_args_list[-1], call("失败"))
        win.clear_log_history()
        self.assertFalse(win._drop_details)
        self.assertTrue(browser.document().isEmpty())
        win.open_text_browser_link(QtCore.QUrl(links[0]))
        self.assertEqual(external.call_count, 1)


if __name__ == "__main__":
    main()
