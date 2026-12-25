import unittest
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from function.core.faa import faa_core


class ReloadGameRetryTest(unittest.TestCase):
    def make_faa(self, platform="4399"):
        faa = SimpleNamespace(
            channel="测试窗口",
            player=1,
            opt={
                "login_settings": {
                    "platform": platform,
                    "qq_space_server": 0,
                    "server_wait_enabled": False,
                    "server_wait_seconds": 5,
                },
                "4399_login_info": {"use_password": False},
            },
            click_refresh_btn=Mock(return_value=True),
            print_info=Mock(),
            print_debug=Mock(),
            print_warning=Mock(),
            print_error=Mock(),
        )
        return faa

    def test_loading_timeout_follows_schedule_before_reporting_failure(self):
        faa = self.make_faa()
        dialog = Mock()
        now = 0
        refresh_times = []
        faa.click_refresh_btn.side_effect = lambda: refresh_times.append(now) or True

        def advance(seconds):
            nonlocal now
            now += seconds

        fake_time = SimpleNamespace(sleep=advance, monotonic=lambda: now)

        with (
            patch.object(faa_core, "SIGNAL", SimpleNamespace(DIALOG=SimpleNamespace(emit=dialog), PRINT_TO_UI=Mock())),
            patch.object(faa_core, "time", fake_time),
            patch.object(faa_core, "faa_get_handle", side_effect=lambda channel, mode: 0 if mode == "flash" else 1),
            patch.object(faa_core, "match_p_in_w", return_value=(1, None)),
            patch.object(faa_core, "loop_match_p_in_w", return_value=False),
            patch.object(faa_core.CUS_LOGGER, "warning"),
        ):
            success, reason = faa_core.FAABase.reload_game(faa)

        self.assertFalse(success)
        self.assertIn("连续5次刷新", reason)
        # 每次先检查小号列表，再等待页面基础加载和本次主页确认。
        self.assertEqual(len(refresh_times), 5)
        for actual, expected in zip(refresh_times, (0.15, 33.30, 66.45, 129.60, 252.75)):
            self.assertAlmostEqual(actual, expected)
        self.assertAlmostEqual(now, 435.75)
        dialog.assert_not_called()

    def test_invalid_platform_fails_without_refreshing(self):
        faa = self.make_faa(platform="不存在的区服")
        dialog = Mock()

        with patch.object(faa_core, "SIGNAL", SimpleNamespace(DIALOG=SimpleNamespace(emit=dialog))):
            success, reason = faa_core.FAABase.reload_game(faa)

        self.assertFalse(success)
        self.assertIn("区服设置", reason)
        faa.click_refresh_btn.assert_not_called()
        dialog.assert_not_called()

    def test_success_after_transient_refresh_failures_stops_retrying(self):
        faa = self.make_faa()
        faa.click_refresh_btn.side_effect = (False, False, True)
        dialog = Mock()
        print_to_ui = Mock()
        clock = count(step=0.1)
        fake_time = SimpleNamespace(sleep=Mock(), monotonic=lambda: next(clock))

        def find_image(**kwargs):
            if kwargs.get("template") is faa_core.RESOURCE_P["common"]["登录"]["通用"]["3_健康游戏公告_确定.png"]:
                return 2, (100, 100)
            return 1, None

        with (
            patch.object(faa_core, "SIGNAL", SimpleNamespace(
                DIALOG=SimpleNamespace(emit=dialog), PRINT_TO_UI=print_to_ui)),
            patch.object(faa_core, "time", fake_time),
            patch.object(faa_core, "faa_get_handle", return_value=1),
            patch.object(faa_core, "match_p_in_w", side_effect=find_image),
            patch.object(faa_core, "match_ps_in_w", return_value=[(1, 1)] * 3),
            patch.object(faa_core, "loop_match_p_in_w", return_value=False),
            patch.object(faa_core, "capture_image_png", return_value=object()),
            patch.object(faa_core, "T_ACTION_QUEUE_TIMER", SimpleNamespace(add_click_to_queue=Mock())) as actions,
        ):
            self.assertEqual(faa_core.FAABase.reload_game(faa), (True, ""))

        self.assertEqual(faa.click_refresh_btn.call_count, 3)
        actions.add_click_to_queue.assert_called_once_with(handle=1, x=100, y=100)
        self.assertEqual(print_to_ui.emit.call_args_list[-2:], [
            call(text="[刷新游戏] [1P] 尝试次数(3/5)，60秒内未进入游戏则重试", color_level=9),
            call(text="[进入游戏] [1P] 成功", color_level=9),
        ])
        dialog.assert_not_called()

    def test_home_without_health_notice_finishes_before_timeout(self):
        faa = self.make_faa()
        fake_sleep = Mock()
        clock = count(step=0.1)
        fake_time = SimpleNamespace(sleep=fake_sleep, monotonic=lambda: next(clock))
        with (
            patch.object(faa_core, "SIGNAL", SimpleNamespace(PRINT_TO_UI=Mock())),
            patch.object(faa_core, "time", fake_time),
            patch.object(faa_core, "faa_get_handle", return_value=1),
            patch.object(faa_core, "match_p_in_w", return_value=(1, None)),
            patch.object(faa_core, "match_ps_in_w", return_value=[(1, 1)] * 3) as match_home,
            patch.object(faa_core, "loop_match_p_in_w", return_value=False),
            patch.object(faa_core, "capture_image_png", return_value=object()),
        ):
            self.assertEqual(faa_core.FAABase.reload_game(faa), (True, ""))

        faa.click_refresh_btn.assert_called_once_with()
        self.assertEqual(match_home.call_count, 3)
        self.assertEqual(fake_sleep.call_args_list, [call(0.15), call(3), call(1), call(1)])

    def test_missing_credentials_stop_both_platforms_without_loading_wait_or_retry(self):
        for platform in ("4399", "QQ空间"):
            with self.subTest(platform=platform):
                faa = self.make_faa(platform)
                faa.opt["4399_login_info"]["use_password"] = True
                faa.opt["qq_login_info"] = {"use_password": True}
                faa.opt["login_credentials"] = {}
                login_images = faa_core.RESOURCE_P["common"]["登录"]["4399"]
                labels = {id(login_images[name]) for name in (
                    "4399_账号密码登录_已选中.png", "4399_用户名.png", "4399_密码.png", "4399_登录按钮.png",
                )}

                def find_image(**kwargs):
                    if id(kwargs.get("template")) in labels:
                        return 2, (100, 100)
                    return 1, None

                with (
                    patch.object(faa_core, "SIGNAL", SimpleNamespace(PRINT_TO_UI=Mock())),
                    patch.object(faa_core.time, "sleep"),
                    patch.object(faa_core.time, "monotonic", side_effect=count(step=1)),
                    patch.object(faa_core, "faa_get_handle", return_value=1),
                    patch.object(faa_core, "match_p_in_w", side_effect=find_image),
                    patch.object(faa_core, "loop_match_p_in_w", return_value=True),
                ):
                    success, reason = faa_core.FAABase.reload_game(faa)
                self.assertFalse(success)
                self.assertIn("账号或密码未正确设置", reason)
                self.assertEqual(faa.click_refresh_btn.call_count, 1)


if __name__ == "__main__":
    unittest.main()
