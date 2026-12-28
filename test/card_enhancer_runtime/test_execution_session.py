"""双P会话回归：假句柄/假队列，不点击游戏，不读取真实设置或凭据。"""

from contextlib import ExitStack
import json
import threading
import unittest
from unittest.mock import Mock, mock_open, patch

from function.card_enhancer.runtime import execution_session
from function.card_enhancer.runtime.execution_session import ExecutionSession, load_execution_settings
from function.card_enhancer.runtime.models import RuntimeStopped
from function.card_enhancer.runtime.recovery import faa_log_bridge
from function.card_enhancer.runtime.run_control import RunControl


class SettingsTests(unittest.TestCase):
    def read(self, settings):
        with patch.object(execution_session, "open", mock_open(read_data=json.dumps(settings)), create=True):
            return load_execution_settings()

    def test_FAA_channel_splicing_and_separate_unlock_switches(self):
        settings = {"base_settings": {"game_name": "假游戏", "name_1p": "一号", "name_2p": "二号"},
                    "level_2": {"1p": {"active": False}, "2p": {"active": True}}}
        with patch("function.core.login_credentials.load_login_credentials") as credentials:
            result = self.read(settings)
        self.assertEqual(result.channels, ("一号 | 假游戏", "二号 | 假游戏"))
        self.assertEqual(result.auto_unlock, (False, True))
        self.assertEqual(result.settings, settings)
        credentials.assert_not_called()

    def test_blank_nickname_uses_game_title_and_missing_switch_is_disabled(self):
        result = self.read({"base_settings": {"game_name": "假游戏", "name_1p": "", "name_2p": "二号"}})
        self.assertEqual(result.channels, ("假游戏", "二号 | 假游戏"))
        self.assertEqual(result.auto_unlock, (False, False))

    def test_malformed_settings_do_not_silently_use_another_window(self):
        for value in ([], {}, {"base_settings": []}, {"base_settings": {"game_name": ""}},
                      {"base_settings": {"game_name": "假游戏"}, "level_2": []},
                      {"base_settings": {"game_name": "假游戏"}, "level_2": {"2p": False}},
                      {"base_settings": {"game_name": "假游戏"}, "level_2": {"1p": {"active": 1}}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.read(value)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(execution_session, "_QUEUE_OWNER", None))
        self.queue = Mock()
        self.queue.isRunning.return_value = False
        self.stack.enter_context(patch("function.globals.thread_action_queue.T_ACTION_QUEUE_TIMER", self.queue))
        self.handles = self.stack.enter_context(patch("function.scattered.gat_handle.faa_get_handle",
            side_effect=lambda channel, kind: {("一号", "360"): 11, ("一号", "flash"): 12,
                                              ("二号", "360"): 21, ("二号", "flash"): 22}[channel, kind]))
        self.fresh = self.stack.enter_context(patch("function.globals.g_resources.fresh_resource_img"))
        # 源模块的旧资源引用也恢复，避免测试污染其他识图回归。
        from function.core.faa import faa_action_interface_jump
        self.stack.enter_context(patch.object(faa_action_interface_jump, "RESOURCE_P", {}))
        self.dpi = self.stack.enter_context(patch("function.common.get_system_dpi.get_system_dpi", return_value=96))
        self.session = ExecutionSession({1: "一号", 2: "二号"}, {1: False, 2: True})

    def test_prepare_once_finish_one_does_not_stop_peer(self):
        self.assertEqual(self.session.acquire(1, RunControl()), (11, 12))
        self.session.finish(1)
        self.queue.stop.assert_not_called()
        self.assertEqual(self.session.acquire(2, RunControl()), (21, 22))
        self.fresh.assert_called_once()
        self.queue.start.assert_called_once()
        self.queue.set_zoom_rate.assert_called_once_with(1.0)
        self.assertEqual(self.handles.call_count, 4)
        self.session.finish(2)
        self.session.finish(2)
        self.queue.stop.assert_called_once()
        self.assertIsNone(execution_session._QUEUE_OWNER)

    def test_standalone_session_uses_faa_system_dpi(self):
        for dpi, scale in ((96, 1.0), (120, 1.25), (144, 1.5), (192, 2.0)):
            with self.subTest(dpi=dpi):
                self.dpi.return_value = dpi
                self.queue.reset_mock()
                session = ExecutionSession({1: "一号"}, {1: True})
                session.acquire(1, RunControl())
                self.queue.set_zoom_rate.assert_called_once_with(scale)
                session.finish(1)

    def test_invalid_system_dpi_rejects_session_before_queue_start(self):
        self.dpi.return_value = 0
        with self.assertRaisesRegex(ValueError, "缩放倍率"):
            ExecutionSession({1: "一号"}, {1: True})
        self.queue.start.assert_not_called()

    def test_concurrent_acquire_still_initializes_once(self):
        errors, results = [], {}
        barrier = threading.Barrier(2)

        def run(player):
            try:
                barrier.wait(timeout=2)
                results[player] = self.session.acquire(player, RunControl())
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=run, args=(player,)) for player in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(results, {1: (11, 12), 2: (21, 22)})
        self.fresh.assert_called_once()
        self.queue.start.assert_called_once()
        self.session.finish(1)
        self.session.finish(2)

    def test_existing_external_queue_is_not_touched_or_taken_over(self):
        self.queue.isRunning.return_value = True
        with self.assertRaisesRegex(RuntimeError, "其他任务"):
            self.session.acquire(1, RunControl())
        self.session.finish(1)
        self.session.finish(2)
        self.fresh.assert_not_called()
        self.queue.start.assert_not_called()
        self.queue.stop.assert_not_called()
        self.handles.assert_not_called()

    def test_duplicate_channel_and_root_handles_rejected_before_any_click(self):
        with self.assertRaisesRegex(ValueError, "同一窗口"):
            ExecutionSession({1: "一号", 2: "一号"}, {1: False, 2: False})
        self.handles.side_effect = lambda _channel, kind: 11 if kind == "360" else 12
        with self.assertRaisesRegex(RuntimeError, "同一游戏窗口"):
            self.session.acquire(1, RunControl())
        self.fresh.assert_not_called()
        self.queue.start.assert_not_called()

    def test_missing_second_window_stops_both_and_no_retry(self):
        self.handles.side_effect = lambda channel, kind: 0 if channel == "二号" else 11
        with self.assertRaisesRegex(RuntimeError, "2P"):
            self.session.acquire(1, RunControl())
        previous = self.handles.call_count
        with self.assertRaisesRegex(RuntimeError, "2P"):
            self.session.acquire(2, RunControl())
        self.assertEqual(self.handles.call_count, previous)
        self.fresh.assert_not_called()
        self.queue.start.assert_not_called()

    def test_missing_flash_is_only_allowed_with_auto_refresh(self):
        self.handles.side_effect = lambda channel, kind: (11 if channel == "一号" else 21) if kind == "360" else 0
        with self.assertRaisesRegex(RuntimeError, "1P"):
            self.session.acquire(1, RunControl())
        session = ExecutionSession({2: "二号"}, {2: True})
        self.assertEqual(session.acquire(2, RunControl()), (21, 0))
        session.finish(2)

    def test_stop_before_acquire_does_not_start_queue(self):
        control = RunControl()
        control.request_stop()
        with self.assertRaises(RuntimeStopped):
            self.session.acquire(1, control)
        self.handles.assert_not_called()
        self.queue.start.assert_not_called()


class BridgeTests(unittest.TestCase):
    def test_two_password_flows_are_isolated_and_original_signals_restored(self):
        from function.globals import SIGNAL
        original = SIGNAL.PRINT_TO_UI, SIGNAL.DIALOG, SIGNAL.END
        controls = {1: RunControl(), 2: RunControl()}
        messages = {1: [], 2: []}
        entered, release, attempted, errors = threading.Event(), threading.Event(), threading.Event(), []

        def first():
            try:
                with faa_log_bridge(messages[1].append, controls[1]):
                    entered.set()
                    release.wait(timeout=2)
                    SIGNAL.PRINT_TO_UI.emit(text="1P解锁")
                    SIGNAL.END.emit()
            except Exception as error:
                errors.append(error)

        def second():
            try:
                attempted.set()
                with faa_log_bridge(messages[2].append, controls[2]):
                    SIGNAL.PRINT_TO_UI.emit(text="2P解锁")
            except Exception as error:
                errors.append(error)

        a, b = threading.Thread(target=first), threading.Thread(target=second)
        a.start()
        self.assertTrue(entered.wait(timeout=2))
        b.start()
        self.assertTrue(attempted.wait(timeout=2))
        release.set()
        for thread in (a, b):
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertEqual(messages, {1: ["1P解锁"], 2: ["2P解锁"]})
        self.assertTrue(controls[1].requested.is_set())
        self.assertFalse(controls[2].requested.is_set())
        self.assertEqual((SIGNAL.PRINT_TO_UI, SIGNAL.DIALOG, SIGNAL.END), original)


if __name__ == "__main__":
    unittest.main()
