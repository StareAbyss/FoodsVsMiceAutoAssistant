"""验证主界面自动保存、任务启动和配置迁移的交互。"""

import copy
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton

from function.core import qmw_2_load_settings as settings
from function.core import qmw_3_service as service
from function.core.login_credentials import LOGIN_CREDENTIALS_TEMPLATE
from function.core.qmw_0_load_ui_file import QMainWindowLoadUI
from function.scattered import check_task_sequence
from function.scattered.get_channel_name import SINGLE_PLAYER_MODE


class MainSettingsAutosaveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.path = Path(temporary) / "settings.json"
        self.sequences = {"old": "old.json", "new": "new.json"}

        def load(window):
            template = Path(settings.PATHS["root"]) / "resource" / "template" / "settings.json"
            window.opt_path = str(self.path)
            window.login_credentials_path = str(self.path.with_name("login_credentials.json"))
            window.opt = json.loads(template.read_text(encoding="utf-8"))
            window.opt["base_settings"]["player_mode"] = SINGLE_PLAYER_MODE
            window.opt["current_plan"] = "old"
            window.opt["login_credentials"] = copy.deepcopy(LOGIN_CREDENTIALS_TEMPLATE)

        def scan_sequences():
            settings.EXTRA.TASK_SEQUENCE_UUID_TO_PATH = self.sequences
            return list(self.sequences)

        self.enterContext(patch.object(settings.EXTRA, "TASK_SEQUENCE_UUID_TO_PATH", {}, create=True))
        for owner, names in (
            (settings, ("ensure_file_exists", "ensure_file_same_as_template", "check_settings_file",
                        "check_all_battle_plan", "scan_and_migrate_tweak_plans", "check_all_tweak_plan_uuids",
                        "refresh_all_battle_plan", "refresh_all_tweak_plan")),
            (settings.g_resources, ("fresh_resource_cus_img", "fresh_resource_b", "fresh_resource_t")),
            (QMainWindowLoadUI, ("init_tray_icon",)),
        ):
            for name in names:
                self.enterContext(patch.object(owner, name))
        self.enterContext(patch.object(settings, "fresh_and_check_all_task_sequence", side_effect=scan_sequences))
        self.enterContext(patch("function.core.qmw_editor_of_task_sequence.fresh_and_check_all_task_sequence",
                                side_effect=scan_sequences))
        self.enterContext(patch.object(settings.QMainWindowLoadSettings, "json_to_opt", load))
        class Window(service.QMainWindowService):
            def __init__(self):
                settings.QMainWindowLoadSettings.__init__(self)
                self.is_start = self.is_ending = self.thread_todo_running = self.todo_timer_running = False
                self._version_policy_pending = False
                self._required_version_policy = None
                self._required_update_dialog = None
                self.todo_timer_manager = service.TodoTimerManager(self.opt, self.signal_todo_start)
                self.window_faa_view = None
                self.window_card_enhancer = None

        self.window = Window()

    def tearDown(self):
        self.window._settings_save_timer.stop()
        self.window.deleteLater()
        self.app.processEvents()

    def test_version_policy_blocks_all_automation_entry_points(self):
        window = self.window
        window._required_version_policy = service.version_policy.VersionPolicy(
            "FAA-v3.2.2 2026-11-26 19-30-39", "v3.2.2")
        with (
            patch.object(window, "_show_required_update") as show_required,
            patch.object(window, "prepare_run_settings") as prepare,
            patch.object(window.todo_timer_manager, "start") as start_timer,
            patch.object(service, "ThreadTodo") as create_todo,
        ):
            window.todo_click_btn()
            window.todo_timer_click_btn()
            window.todo_timer_start()
            window.todo_start("old")
            window.start_single_card_enhancer("plan", [1], False)
        self.assertEqual(show_required.call_count, 5)
        prepare.assert_not_called()
        start_timer.assert_not_called()
        create_todo.assert_not_called()

    def test_update_dialog_lists_three_choices_and_can_be_opened_again(self):
        window = self.window
        window._required_version_policy = service.version_policy.VersionPolicy(
            "FAA-v3.2.2 2026-11-26 19-30-39", "v3.2.2")
        self.assertFalse(window._allow_automation_start())
        dialog = window._required_update_dialog
        self.assertFalse(window._allow_automation_start())
        self.assertIs(dialog, window._required_update_dialog)
        for phrase in ("GitHub 发行版", "群文件", "自带的更新功能", "直连 GitHub"):
            self.assertIn(phrase, dialog.text())
        dialog.accept()
        self.assertIsNone(window._required_update_dialog)
        self.assertFalse(window._allow_automation_start())
        self.assertIsNot(dialog, window._required_update_dialog)
        window._required_update_dialog.accept()

    def test_startup_waits_for_policy_and_reuses_the_same_attempt_within_a_day(self):
        window = self.window
        policy_module = service.version_policy
        policy = policy_module.VersionPolicy("FAA-v3.2.2 2026-11-26 19-30-39", "v3.2.2")
        with (
            patch.dict(service.PATHS, {"root": str(self.path.parent)}),
            patch.object(service.EXTRA, "VERSION", "v3.2.1"),
            patch.object(policy_module, "download_version_policy") as download,
            patch.object(window, "_show_required_update") as show_required,
            patch.object(window, "todo_click_btn") as auto_start,
        ):
            window.check_minimum_version(start_after_check=True)
            self.assertFalse(window._allow_automation_start())
            auto_start.assert_not_called()
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertGreater(saved[policy_module.VERSION_POLICY_CHECKED_AT], 0)
            download.call_args.args[1](policy, None)
            show_required.assert_called_once()
            auto_start.assert_not_called()

            window.check_minimum_version(start_after_check=True)
            download.assert_called_once()
            self.assertEqual(show_required.call_count, 2)
            auto_start.assert_not_called()

    def test_failed_refresh_allows_autostart_without_reusing_old_restriction(self):
        window = self.window
        policy_module = service.version_policy
        window.opt[policy_module.VERSION_POLICY_CHECKED_AT] = 1
        policy = policy_module.VersionPolicy("FAA-v3.2.2 2026-11-26 19-30-39", "v3.2.2")
        policy_module.write_policy_cache(str(self.path.parent / policy_module.VERSION_POLICY_CACHE), 1, policy)
        with (
            patch.dict(service.PATHS, {"root": str(self.path.parent)}),
            patch.object(service.EXTRA, "VERSION", "v3.2.1"),
            patch.object(policy_module, "download_version_policy") as download,
            patch.object(window, "_show_required_update") as show_required,
            patch.object(window, "todo_click_btn") as auto_start,
        ):
            window.check_minimum_version(start_after_check=True)
            download.call_args.args[1](None, "下载超时")
            auto_start.assert_called_once()
            self.assertTrue(window._allow_automation_start())
            window.check_minimum_version(start_after_check=True)
            download.assert_called_once()
            show_required.assert_not_called()
            self.assertEqual(auto_start.call_count, 2)

    def test_changes_save_once_and_leave_credentials_out(self):
        window = self.window
        self.assertIsNone(window.findChild(QPushButton, "Button_Save"))
        with patch.object(window, "opt_to_json", wraps=window.opt_to_json) as save:
            window.Name1P_Input.setText("第一次")
            window.Name1P_Input.setText("第二次")
            window.Level1P_Input.setValue(43)
            window.AutoUseCard.setChecked(not window.AutoUseCard.isChecked())
            window.Login4399Password1PInput.setText("test-password")
            QTest.qWait(500)
            save.assert_called_once()

        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["base_settings"]["name_1p"], "第二次")
        self.assertEqual(saved["base_settings"]["level_1p"], 43)
        self.assertEqual(saved["advanced_settings"]["auto_use_card"], window.AutoUseCard.isChecked())
        self.assertNotIn("login_credentials", saved)
        self.assertEqual(window.opt["login_credentials"]["4399"]["1p"]["password"], "")
        self.assertFalse(Path(window.login_credentials_path).exists())

    def test_immediate_start_reads_pending_sequence_and_settings(self):
        window = self.window
        window.CurrentPlan.setCurrentIndex(1)
        self.sequences = {"added": "added.json", **self.sequences}
        window.task_editor.sequence_saved.emit()
        self.assertEqual(window.CurrentPlan.currentData()["uuid"], "new")
        self.assertGreaterEqual(window.CurrentPlan.findText("added"), 0)
        window.Name1P_Input.setText("立即启动")
        window.CusFlopTimesActive.setChecked(True)
        window.CusFlopTimesValueInput.setValue(4)
        window.Login4399Password1PInput.setText("test-password")
        window.MisuLogistics_Link.setText("https://test.invalid")

        with (
            patch.object(service, "T_ACTION_QUEUE_TIMER"),
            patch.object(service, "FAA"),
            patch.object(service, "ThreadTodo") as create_todo,
            patch.object(window, "start_print"),
            patch.object(service, "test_route_connectivity", side_effect=[(False, "不可达"), (True, "可达")]) as check_url,
            patch("function.core.login_credentials.encrypt_data", return_value="encrypted"),
        ):
            window.todo_click_btn()
            self.assertEqual(check_url.call_args_list, [call(url="https://test.invalid"), call()])
            self.assertEqual(create_todo.call_args.kwargs["running_task_sequence_uuid"], "new")
            opt = create_todo.call_args.kwargs["opt"]
            self.assertEqual(opt["base_settings"]["name_1p"], "立即启动")
            self.assertEqual(opt["advanced_settings"]["misu_logistics_link"], "")
            self.assertEqual(opt["login_credentials"]["4399"]["1p"]["password"], "test-password")
            self.assertEqual(service.EXTRA.FLOP_TIMES, 4)

        saved = json.loads(Path(window.login_credentials_path).read_text(encoding="utf-8"))
        self.assertEqual(saved["4399"]["1p"]["password"], "encrypted")
        window.CusFlopTimesValueInput.setValue(3)
        self.assertTrue(window.flush_settings())
        self.assertEqual(service.EXTRA.FLOP_TIMES, 4)

    def test_timer_start_flushes_completed_values(self):
        window = self.window
        previous_hour = window.opt["timer"]["1"]["h"]
        previous_name = window.opt["base_settings"]["name_1p"]
        window.Timer1_H.clear()
        window.Timer1_M.setText("5")
        window.Timer2_H.clear()
        QTest.keyClicks(window.Timer2_H, "8")
        self.assertTrue(window.Timer2_H.hasAcceptableInput())
        window.Timer1_Active.setChecked(True)
        window.CusFlopTimesActive.setChecked(True)
        window.CusFlopTimesValueInput.setValue(4)
        window.MisuLogistics_Link.setText("https://verified.invalid")
        with (
            patch.object(window.todo_timer_manager, "start"),
            patch.object(service, "test_route_connectivity", return_value=(True, "可达")) as check_url,
            patch.object(service, "save_login_credentials", wraps=service.save_login_credentials) as save_credentials,
            patch.object(service, "T_ACTION_QUEUE_TIMER"),
            patch.object(service, "FAA"),
            patch.object(service, "ThreadTodo") as create_todo,
            patch.object(window, "start_print"),
        ):
            window.todo_timer_click_btn()
            window.MisuLogistics_Link.setText("https://unchecked.invalid")
            window.Name1P_Input.setText("定时触发前的新窗口名")
            window.CusFlopTimesValueInput.setValue(3)
            self.assertTrue(window.flush_settings())
            window.todo_start("old")
            check_url.assert_called_once_with(url="https://verified.invalid")
            save_credentials.assert_called_once()
            self.assertEqual(create_todo.call_args.kwargs["running_task_sequence_uuid"], "old")
            run_opt = create_todo.call_args.kwargs["opt"]
            self.assertEqual(run_opt["advanced_settings"]["misu_logistics_link"], "https://verified.invalid")
            self.assertEqual(run_opt["base_settings"]["name_1p"], previous_name)
            self.assertEqual(service.EXTRA.FLOP_TIMES, 4)
        timer = window.todo_timer_manager.opt["timer"]["1"]
        self.assertEqual((timer["h"], timer["m"]), (previous_hour, 5))
        self.assertEqual(window.Timer1_H.text(), f"{previous_hour:02d}")
        self.assertEqual(window.Timer1_M.text(), "05")
        self.assertEqual(window.opt["advanced_settings"]["misu_logistics_link"], "https://unchecked.invalid")

    def test_save_failure_blocks_manual_start_and_timer_activation(self):
        window = self.window
        window.Name1P_Input.setText("尚未保存")
        with (
            patch.object(window, "opt_to_json", side_effect=OSError("测试写入失败")),
            patch.object(window, "prepare_run_settings", return_value=True),
            patch.object(window.todo_timer_manager, "start") as start_timer,
            patch.object(service, "ThreadTodo") as create_todo,
        ):
            window.todo_click_btn()
            window.todo_timer_click_btn()
        start_timer.assert_not_called()
        create_todo.assert_not_called()
        self.assertFalse(window.thread_todo_running)
        self.assertFalse(window.todo_timer_running)

    def test_close_flushes_pending_settings_and_keeps_window_open_on_error(self):
        window = self.window
        window.Name1P_Input.setText("关闭前的最后一次编辑")
        event = QCloseEvent()
        with (
            patch.object(window, "opt_to_json", side_effect=OSError("测试写入失败")),
            patch.object(service.QMessageBox, "warning") as warning,
            patch.object(QMainWindowLoadUI, "closeEvent") as base_close,
        ):
            window.closeEvent(event)
        warning.assert_called_once()
        base_close.assert_not_called()
        self.assertFalse(event.isAccepted())

        with patch.object(QMainWindowLoadUI, "closeEvent") as base_close:
            window.closeEvent(QCloseEvent())
        base_close.assert_called_once()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["base_settings"]["name_1p"], "关闭前的最后一次编辑")

    def test_repaired_sequence_appears_on_first_refresh(self):
        window = self.window
        old_format = self.path.with_name("旧格式.json")
        old_format.write_text('[{"task_type": "刷新游戏"}]', encoding="utf-8")
        with (
            patch.dict(check_task_sequence.PATHS, {"task_sequence": str(old_format.parent)}),
            patch.object(check_task_sequence.SIGNAL, "DIALOG"),
            patch.object(settings, "fresh_and_check_all_task_sequence", check_task_sequence.fresh_and_check_all_task_sequence),
        ):
            window.task_editor.sequence_saved.emit()
        repaired = json.loads(old_format.read_text(encoding="utf-8"))
        sequence_uuid = repaired[0]["meta_data"]["uuid"]
        self.assertEqual(window.CurrentPlan.currentData(), {"uuid": sequence_uuid})
        self.assertEqual(window.Timer1_Plan.currentData(), {"uuid": sequence_uuid})

    def test_failed_write_retries_and_migration_preserves_new_file(self):
        window = self.window
        window.Name1P_Input.setText("重新保存")
        with patch.object(window, "opt_to_json", side_effect=OSError("测试写入失败")):
            self.assertFalse(window.flush_settings())
        self.assertTrue(window.flush_settings())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["base_settings"]["name_1p"], "重新保存")

        self.path.write_text('{"migrated": true}', encoding="utf-8")
        window.Name1P_Input.setText("保留迁入文件")
        window.on_main_settings_migrated()
        self.assertTrue(window.flush_settings())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"migrated": True})
        window.todo_timer_running = True
        with patch.object(service, "ThreadTodo") as create_todo:
            window.todo_start("old")
        create_todo.assert_not_called()
        self.assertFalse(window.thread_todo_running)
