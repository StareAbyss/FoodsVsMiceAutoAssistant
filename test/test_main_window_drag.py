"""主窗口拖动与回位的 Qt 离屏测试，不操作真实桌面窗口或游戏。"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtTest import QTest

from function.core.qmw_0_load_ui_file import QMainWindowLoadUI


LEFT = QtCore.Qt.MouseButton.LeftButton
NO_BUTTON = QtCore.Qt.MouseButton.NoButton


class DragWindow(QMainWindowLoadUI):
    """实际主窗拖动实现，只有标题栏和屏幕范围使用离线夹具。"""

    def __init__(self):
        self.available = QtCore.QRect(0, 0, 1000, 760)
        self.positions = []
        QtWidgets.QMainWindow.__init__(self)
        self.setWindowFlag(QtCore.Qt.WindowType.FramelessWindowHint)
        self.setCentralWidget(QtWidgets.QFrame(self))
        self.centralWidget().setObjectName("FrameTitle")
        self.resize(360, 220)
        self.move(100, 100)
        self.show()

    def screen(self):
        return SimpleNamespace(availableGeometry=lambda: self.available)

    def moveEvent(self, event):
        super().moveEvent(event)
        self.positions.append(self.pos())


class MainWindowDragTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = DragWindow()
        self.app.processEvents()

    def tearDown(self):
        if self.window._return_animation is not None:
            self.window._return_animation.stop()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def _mouse(self, kind, global_point, button=NO_BUTTON, buttons=NO_BUTTON, *, on=None):
        """显式固定全局事件坐标，模拟连续拖动过程不依赖宿主鼠标位置。"""
        on = on or self.window
        local = on.mapFromGlobal(global_point)
        event = QtGui.QMouseEvent(kind, QtCore.QPointF(local), QtCore.QPointF(global_point),
                                  button, buttons, QtCore.Qt.KeyboardModifier.NoModifier)
        self.app.sendEvent(on, event)

    def _press_title(self):
        self.offset = QtCore.QPoint(30, 20)
        self._mouse(QtCore.QEvent.Type.MouseButtonPress, self.window.pos() + self.offset,
                    LEFT, LEFT, on=self.window.centralWidget())
        self.assertTrue(self.window._isTracking)

    def _drag(self, x, y):
        self._mouse(QtCore.QEvent.Type.MouseMove, QtCore.QPoint(x, y) + self.offset,
                    buttons=LEFT)
        self.assertEqual(self.window.pos(), QtCore.QPoint(x, y))

    def _release(self):
        self._mouse(QtCore.QEvent.Type.MouseButtonRelease, self.window.pos() + self.offset, LEFT,
                    on=self.window.centralWidget())
        self.assertFalse(self.window._isTracking)

    def _wait_animation(self):
        self.assertIsNotNone(self.window._return_animation)
        QTest.qWait(380)
        self.assertEqual(self.window._return_animation.state(), QtCore.QAbstractAnimation.State.Stopped)

    def test_drag_keeps_offscreen_position_until_release_then_bounces_once(self):
        self._press_title()
        for x in (-10, -100, -130, -100, -110):
            self._drag(x, 65)
        QTest.qWait(300)
        self.assertEqual(self.window.pos(), QtCore.QPoint(-110, 65))
        self.assertIsNone(self.window._return_animation)
        self._release()
        animation = self.window._return_animation
        self.assertEqual(animation.state(), QtCore.QAbstractAnimation.State.Running)
        self.assertEqual(animation.easingCurve().type(), QtCore.QEasingCurve.Type.OutBack)
        self._wait_animation()
        self.assertEqual(self.window.pos(), QtCore.QPoint(0, 65))
        # OutBack 动画应轻微超过目标、一次回落，不应被 moveEvent 拦在边界。
        self.assertTrue(any(pos.x() > 0 for pos in self.window.positions[self.window.positions.index(QtCore.QPoint(-110, 65)) + 1:]))
        count = len(self.window.positions)
        QTest.qWait(80)
        self.assertEqual(len(self.window.positions), count)

    def test_inside_desktop_release_does_not_animate(self):
        self._press_title()
        self._drag(200, 280)
        self._release()
        self.assertIsNone(self.window._return_animation)
        self.assertEqual(self.window.pos(), QtCore.QPoint(200, 280))

    def test_right_bottom_recovery_keeps_entire_frame_visible_without_one_pixel_gap(self):
        self._press_title()
        self._drag(800, 650)
        self._release()
        self._wait_animation()
        self.assertEqual(self.window.pos(), QtCore.QPoint(640, 540))
        self.assertTrue(self.window.available.contains(self.window.frameGeometry()))

    def test_negative_origin_screen_and_oversized_window_are_stable(self):
        self.window.available = QtCore.QRect(-900, -500, 500, 300)
        self.window.resize(650, 400)
        self._press_title()
        self._drag(-950, -530)
        self._release()
        self._wait_animation()
        self.assertEqual(self.window.pos(), QtCore.QPoint(-900, -500))
        count = len(self.window.positions)
        QTest.qWait(80)
        self.assertEqual(len(self.window.positions), count)

    def test_grab_again_while_bouncing_interrupts_animation(self):
        self._press_title()
        self._drag(-250, 80)
        self._release()
        QTest.qWait(50)
        self._press_title()
        self.assertEqual(self.window._return_animation.state(), QtCore.QAbstractAnimation.State.Stopped)
        self._drag(150, 200)
        QTest.qWait(350)
        self.assertEqual(self.window.pos(), QtCore.QPoint(150, 200))
        self._release()
        self.assertEqual(self.window._return_animation.state(), QtCore.QAbstractAnimation.State.Stopped)

    def test_direct_programmatic_move_still_clamps_and_missing_mouse_release_recovers(self):
        self.window.move(-200, 120)
        self.app.processEvents()
        self.assertEqual(self.window.pos(), QtCore.QPoint(0, 120))
        self._press_title()
        self._drag(-80, -40)
        # 切换焦点导致没有正常收到鼠标松键事件，仍应回位。
        self.app.sendEvent(self.window, QtCore.QEvent(QtCore.QEvent.Type.WindowDeactivate))
        self.assertFalse(self.window._isTracking)
        self._wait_animation()
        self.assertEqual(self.window.pos(), QtCore.QPoint(0, 0))


if __name__ == "__main__":
    unittest.main()
