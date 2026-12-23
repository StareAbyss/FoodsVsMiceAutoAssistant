"""沿用 FAA 进阶设置的滚轮防误改行为，不阻止页面和列表滚动。"""

from PyQt6.QtCore import QEvent, QObject
from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QDial, QLineEdit, QSlider, QTabBar, QWidget


class _TabWheelGuard(QObject):
    def eventFilter(self, watched, event):
        # QTabBar 在 C++ 事件处理中切页，必须在分发前拦截。
        if event.type() == QEvent.Type.Wheel:
            event.accept()
            return True
        return super().eventFilter(watched, event)


def disable_setting_wheel_interactions(root: QWidget) -> None:
    # 这是为了防止鼠标滚轮滚动设置frame时，误触修改设置widget。
    # 与 FAA replace_widgets_no_wheel 一致：忽略事件，让外层滚动区继续处理。
    setting_types = (QAbstractSpinBox, QComboBox, QDial, QLineEdit, QSlider, QTabBar)
    # 内部 C++ 子控件的 Python 包装可能被回收，显式保留过滤器和控件。
    if not hasattr(root, "_setting_tab_wheel_guards"):
        root._setting_tab_wheel_guards = []
    for widget in (root, *root.findChildren(QWidget)):
        if isinstance(widget, QTabBar):
            if not hasattr(widget, "_setting_wheel_guard"):
                widget._setting_wheel_guard = _TabWheelGuard(widget)
                widget.installEventFilter(widget._setting_wheel_guard)
                root._setting_tab_wheel_guards.append((widget, widget._setting_wheel_guard))
        elif isinstance(widget, setting_types):
            widget.wheelEvent = lambda event: event.ignore()
