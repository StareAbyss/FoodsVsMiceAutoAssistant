"""强卡截图及坐标转换回归：模拟 DPI 和 Win32 投递，不操作真实窗口。"""

from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

import numpy as np

from function.card_enhancer.runtime.models import RecognitionError
from function.card_enhancer.runtime.runtime import FAAWindowTransport
from function.globals import thread_action_queue


class TransportDPITests(unittest.TestCase):
    def setUp(self):
        self.transport = FAAWindowTransport(SimpleNamespace(handle=12, handle_360=11), shared_faa=True)
        window = patch.object(self.transport, "_check_window")
        window.start()
        self.addCleanup(window.stop)

    def test_original_pixels_and_single_coordinate_conversion(self):
        frame = np.zeros((596, 950, 4), dtype=np.uint8)
        frame[:, 475:, :3] = 255
        for scale in (1.0, 1.25, 1.5, 2.0):
            with self.subTest(scale=scale):
                queue = thread_action_queue.ThreadActionQueueTimer()
                queue.set_zoom_rate(scale)
                with patch.object(thread_action_queue, "T_ACTION_QUEUE_TIMER", queue), \
                        patch.object(queue, "isRunning", return_value=True), \
                        patch("function.common.bg_img_screenshot.capture_image_png", return_value=frame) as capture, \
                        patch.object(thread_action_queue.windll.user32, "PostMessageW", return_value=1) as post, \
                        patch.object(thread_action_queue.FAA_VIEW_EVENTS, "click") as marker:
                    self.assertIs(self.transport.capture(), frame)
                    capture.assert_called_once_with(12, [0, 0, 950, 600], 11)
                    self.transport.click(285, 436)
                    action = queue.action_queue.get_nowait()
                    self.assertEqual(action, ("click", 12, [285, 436]))
                    queue.do_something(*action)
                    lparam = int(436 * scale) << 16 | int(285 * scale)
                    self.assertEqual(post.call_args_list, [call(12, 0x0201, 0, lparam),
                                                          call(12, 0x0202, 0, lparam)])
                    marker.assert_called_once_with(12, 285, 436)

    def test_invalid_scale_or_stopped_queue_never_enqueue(self):
        queue = thread_action_queue.ThreadActionQueueTimer()
        for running, scale in ((False, 1.0), (True, None), (True, 0), (True, -1),
                               (True, float("nan")), (True, float("inf"))):
            with self.subTest(running=running, scale=scale), \
                    patch.object(thread_action_queue, "T_ACTION_QUEUE_TIMER", queue), \
                    patch.object(queue, "isRunning", return_value=running):
                queue.set_zoom_rate(scale)
                with self.assertRaises(RecognitionError):
                    self.transport.click(285, 436)
                self.assertTrue(queue.action_queue.empty())

    def test_bad_coordinates_remain_blocked(self):
        queue = thread_action_queue.ThreadActionQueueTimer()
        queue.set_zoom_rate(1.5)
        with patch.object(thread_action_queue, "T_ACTION_QUEUE_TIMER", queue), \
                patch.object(queue, "isRunning", return_value=True):
            for x, y in ((-1, 0), (950, 0), (0, -1), (0, 590)):
                with self.subTest(x=x, y=y), self.assertRaises(ValueError):
                    self.transport.click(x, y)
            self.assertTrue(queue.action_queue.empty())


if __name__ == "__main__":
    unittest.main()
