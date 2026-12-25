"""有界视觉轮询；只重拍，不替调用者重新发送任何游戏操作。"""

import math
import time

from function.card_enhancer.runtime.enhancement_timing import POLL_INTERVAL, RESULT_SETTLE_DELAY
from function.card_enhancer.runtime.models import RecognitionError


class VisualWaitTimedOut(RecognitionError):
    """只读确认配额耗尽；与未知弹窗、句柄改变等立即停止的异常分开。"""


def wait_visual(capture, observe, check_running, *, timeout, message):
    """先等40ms再读取新帧，观察返回非None后等20ms；同时约束次数和墙钟。

    Args:
        capture: 取得新画面的只读接口，禁止在其中重发提交。
        observe: 接受新帧，未就绪返回None，成功返回结果；安全异常原样上抛。
        check_running: 协作中止检查，等待前后及成功返回前均检查。
        timeout: 本检查允许的秒数；截图和识别也计入截止时间。
        message: 耗尽时的错误说明，不允许返回部分结果。
    """
    if timeout <= 0:
        raise ValueError("视觉确认时间必须大于0")
    deadline = time.monotonic() + timeout
    for _ in range(math.ceil(timeout / POLL_INTERVAL)):
        check_running()
        if time.monotonic() + POLL_INTERVAL > deadline + 1e-9:
            break
        time.sleep(POLL_INTERVAL)
        check_running()
        image = capture()
        if time.monotonic() > deadline + 1e-9:
            break
        result = observe(image)
        if time.monotonic() > deadline + 1e-9:
            break
        if result is not None:
            time.sleep(RESULT_SETTLE_DELAY)
            check_running()
            return result
    raise VisualWaitTimedOut(message)
