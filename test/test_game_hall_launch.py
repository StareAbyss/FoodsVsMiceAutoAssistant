"""隔离桌面和进程操作，验证游戏大厅启动时的进程归属与回退条件。"""

import subprocess
import unittest
from unittest.mock import call, patch

from function.common import process_manager as manager


class GameHallLaunchTest(unittest.TestCase):
    def setUp(self):
        self.path = r"C:\游戏 大厅\360Game.exe"
        self.args = ["-action:opengame", "-gid:1", "-gaid:2"]
        self.exists = self.enterContext(patch.object(manager.os.path, "isfile", return_value=True))
        self.initialize = self.enterContext(patch.object(manager.pythoncom, "CoInitializeEx"))
        self.release = self.enterContext(patch.object(manager.pythoncom, "CoUninitialize"))
        self.dispatch = self.enterContext(patch.object(manager.dynamic, "Dispatch"))
        self.popen = self.enterContext(patch.object(subprocess, "Popen"))
        self.enterContext(patch("builtins.print"))

    def test_desktop_launch_does_not_create_a_child_of_faa(self):
        """启动请求必须交给桌面实例，不能再由 FAA 创建同一个大厅进程。"""
        desktop = self.dispatch.return_value.Windows.return_value.FindWindowSW.return_value
        self.assertTrue(manager.start_software_with_args(self.path, *self.args))
        desktop.Document.Application.ShellExecute.assert_called_once_with(
            self.path, "-action:opengame -gid:1 -gaid:2", r"C:\游戏 大厅", "open", manager.win32con.SW_SHOWNORMAL
        )
        self.initialize.assert_called_once_with(manager.pythoncom.COINIT_APARTMENTTHREADED)
        self.release.assert_called_once_with()
        self.popen.assert_not_called()

    def test_unavailable_desktop_tries_to_leave_job_before_direct_launch(self):
        """桌面不可用且启动器不允许脱离 Job 时，保留普通启动能力。"""
        self.dispatch.side_effect = manager.pythoncom.com_error(-2147024891, "拒绝访问", None, None)
        self.popen.side_effect = [OSError(0, "拒绝访问", None, 5), object()]
        self.assertTrue(manager.start_software_with_args(self.path, *self.args))
        self.release.assert_called_once_with()
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        self.assertEqual(self.popen.call_args_list, [
            call([self.path, *self.args], creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB),
            call([self.path, *self.args], creationflags=flags),
        ])

    def test_invalid_path_never_reaches_shell(self):
        """错误路径和非程序文件都不能交给桌面打开。"""
        self.assertFalse(manager.start_software_with_args("说明.txt", *self.args))
        self.exists.return_value = False
        self.assertFalse(manager.start_software_with_args(self.path, *self.args))
        self.dispatch.assert_not_called()
        self.popen.assert_not_called()
