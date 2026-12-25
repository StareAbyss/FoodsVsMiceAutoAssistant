"""独立测试循环的协作式中止；不强杀线程，不把未确认结果当失败重试。"""

import threading
from contextlib import contextmanager

from function.card_enhancer.runtime.models import RuntimeStopped


class RunControl:
    """消费提交与中止共用锁；已提交的一次操作仍允许核对、取回和扫描。"""

    def __init__(self):
        self.requested = threading.Event()
        self._lock = threading.Lock()
        self._submitted = False
        self._cleaning = False

    def request_stop(self):
        """只禁止后续提交；已进入FAA队列的那一次算作在途操作。"""
        with self._lock:
            self.requested.set()

    def check(self):
        if self.requested.is_set() and not (self._submitted or self._cleaning):
            raise RuntimeStopped("用户已中止强卡")

    def commit_click(self, click):
        """中止检查紧邻入队；停止后不再放入新的制作或强化点击。"""
        with self._lock:
            if self.requested.is_set():
                raise RuntimeStopped("用户已中止强卡，未提交新的操作")
            click()
            self._submitted = True

    @contextmanager
    def operation(self):
        self.check()
        try:
            yield
        finally:
            self._submitted = False

    @contextmanager
    def cleanup(self):
        """仅供已知安全的取回卡槽/道具，不用于继续制作或强化。"""
        self._cleaning = True
        try:
            yield
        finally:
            self._cleaning = False
