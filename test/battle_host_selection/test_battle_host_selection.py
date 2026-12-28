"""验证关卡房主规则在建房、邀请、方案、重试和退出中的一致性。"""

import json
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, call, mock_open, patch

from function.core import todo
from function.core.faa import faa_action_interface_jump as stage_jump
from function.core.faa import faa_core
from function.core.faa.faa_core import FAABase
from function.core.faa.tweak_plan import get_tweak_plan_random_interval


class BattleHostSelectionTest(unittest.TestCase):
    def setUp(self):
        """隔离截图、点击和等待，保留任务编排与建房邀请的真实代码。"""
        self.tweak = "00000000-0000-0000-0000-000000000000"
        self.signal = SimpleNamespace(PRINT_TO_UI=SimpleNamespace(emit=Mock()))
        self.queue = Mock()
        self.matcher = Mock(return_value=True)
        templates = {
            "common": {"战斗": {
                "战斗前_创建房间.png": "create",
                "战斗前_开始按钮.png": "start",
                "战斗前_接受邀请.png": "accept",
            }},
            "stage": {"NO-1-7.png": "stage", "MU-1.png": "multiplayer"},
        }
        for module in (todo, stage_jump):
            self.enterContext(patch.object(module, "RESOURCE_P", templates))
            self.enterContext(patch.object(module, "T_ACTION_QUEUE_TIMER", self.queue))
            self.enterContext(patch.object(module, "loop_match_p_in_w", self.matcher))
        self.enterContext(patch.object(todo, "SIGNAL", self.signal))
        self.enterContext(patch.object(faa_core, "SIGNAL", self.signal))
        self.enterContext(patch.object(todo, "CUS_LOGGER", Mock()))
        self.enterContext(patch.object(todo.time, "sleep"))
        self.enterContext(patch.object(todo.g_resources, "RESOURCE_B", {"p1": {}, "p2": {}}))
        self.enterContext(patch.object(todo.g_resources, "RESOURCE_T", {self.tweak: {}}))
        self.enterContext(patch.object(todo.EXTRA, "BATTLE_PLAN_UUID_TO_PATH", {
            "p1": "1P.json", "p2": "2P.json",
        }))
        self.enterContext(patch.object(todo.EXTRA, "TWEAK_BATTLE_PLAN_UUID_TO_PATH", {
            self.tweak: "微调.json",
        }))

    def make_task(self):
        """创建无窗口副作用的双账号任务，返回保留真实邀请方法的任务对象。"""
        players = {}
        for pid in (1, 2):
            faa = SimpleNamespace(
                player=pid, channel=f"{pid}P", handle=pid, handle_360=pid + 10, random_seed=0, is_used_key=False,
                action_goto_stage=Mock(), action_goto_map=Mock(),
                action_change_activity_list=Mock(), action_exit=Mock(), set_battle_plan=Mock(),
                check_stage_id_is_true=Mock(return_value=True),
                check_stage_is_active=Mock(return_value=True), check_level=Mock(return_value=True),
            )

            def configure_player(faa=faa, **config):
                """同步角色与关卡，使真实跳转方法能读取当前任务的配置。"""
                faa.__dict__.update(config)
                faa.stage_info = {"id": config["stage_id"], "b_id": config["stage_id"]}

            faa.set_config_for_battle = Mock(side_effect=configure_player)
            players[pid] = faa
        task = SimpleNamespace(
            faa_dict=players, battle=Mock(return_value=(0, {}, 1)),
            batch_reload_game=Mock(return_value=None), output_battle_loot=Mock(),
        )
        task.goto_stage_and_invite = MethodType(todo.ThreadTodo.goto_stage_and_invite, task)
        task.invite = MethodType(todo.ThreadTodo.invite, task)
        return task

    def run_battle(self, task, **overrides):
        """将覆盖参数合入有效战斗配置，返回真实单关流程的结果。"""
        options = {
            "stage_id": "MU-1-1", "player": [1, 2], "need_key": False, "max_times": 1,
            "dict_exit": {
                "other_time_player_a": ["房主中途退出"], "other_time_player_b": ["队友中途退出"],
                "last_time_player_a": ["房主末次退出"], "last_time_player_b": ["队友末次退出"],
            },
            "global_plan_active": False, "deck": 1, "battle_plan_1p": "p1", "battle_plan_2p": "p2",
            "quest_card": None, "ban_card_list": None, "max_card_num": None, "extra_title": None,
        }
        options.update(overrides)
        return todo.ThreadTodo.battle_1_1_n(task, **options)

    def test_multi_round_loot_is_reported_once_before_stage_completion(self):
        """双人同场不重复计数，一方识别失败仍保留另一方的物品。"""
        task = self.make_task()
        task.output_battle_loot = todo.ThreadTodo.output_battle_loot
        task.battle.side_effect = [
            (0, {1: {"loots": {"砂纸": 1, "木块": 2}, "chests": {"煤油": 1}},
                 2: {"loots": {"木块": 3}, "chests": {}}}, 1),
            (0, {1: {"loots": None, "chests": None},
                 2: {"loots": {"木块": 1}, "chests": {"煤油": 2}}}, 1),
            (0, {}, 1),
        ]
        events = Mock()
        events.attach_mock(self.signal.PRINT_TO_UI.emit, "log")
        self.signal.IMAGE_TO_UI = events.images
        with (
            patch.object(todo, "ranking_read_data", return_value={"ranking": ["木块"]}),
            patch.object(todo, "create_drops_image", side_effect=lambda count_dict: count_dict),
        ):
            self.assertIsNone(self.run_battle(task, max_times=3))

        events.images.emit.assert_called_once()
        self.assertEqual([event[0] for event in events.mock_calls[-3:]], ["log", "images.emit", "log"])
        self.assertIn("正常场次:3次", events.mock_calls[-3].kwargs["text"])
        self.assertIn("3次 完成", events.mock_calls[-1].kwargs["text"])
        report = events.images.emit.call_args.kwargs
        self.assertEqual(report["summary"], "有效识别场次2场，总计10个物品。")
        self.assertEqual(report["player_id"], 0)
        self.assertEqual(list(report["image"].items()), [
            ("1P 战利品 · 有效识别 1 场", {"木块": 2, "砂纸": 1}),
            ("1P 宝箱 · 有效识别 1 场", {"煤油": 1}),
            ("2P 战利品 · 有效识别 2 场", {"木块": 4}),
            ("2P 宝箱 · 有效识别 2 场", {"煤油": 2}),
        ])

    def test_solo_loot_keeps_player_route_and_both_images(self):
        """单人轮战仅汇报当前角色，识别全部失败时仍能查看两张空图。"""
        self.signal.IMAGE_TO_UI = Mock()
        with (
            patch.object(todo, "ranking_read_data", return_value={"ranking": []}),
            patch.object(todo, "create_drops_image", side_effect=lambda count_dict: count_dict),
        ):
            for pid in (1, 2):
                with self.subTest(player=pid):
                    self.signal.IMAGE_TO_UI.reset_mock()
                    todo.ThreadTodo.output_battle_loot([pid], [{"loot_dict_list": {}}])
                    self.signal.IMAGE_TO_UI.emit.assert_called_once_with(
                        image={f"{pid}P 战利品 · 有效识别 0 场": {}, f"{pid}P 宝箱 · 有效识别 0 场": {}},
                        summary="有效识别场次0场，总计0个物品。",
                        player_id=pid,
                    )

    def test_mu_creates_and_invites_from_second_player_and_keeps_account_plans(self):
        """使用真实 MU 建房及邀请代码，检查两轮战斗和退出始终沿用 2P 房主。"""
        task = self.make_task()
        for faa in task.faa_dict.values():
            faa.action_goto_stage = MethodType(stage_jump.FAAActionInterfaceJump.action_goto_stage, faa)
        original_players = [1, 2]
        self.assertIsNone(self.run_battle(task, player=original_players, max_times=2))
        self.assertEqual(original_players, [1, 2])
        task.faa_dict[2].action_change_activity_list.assert_called_once_with(serial_num=3)
        task.faa_dict[1].action_change_activity_list.assert_not_called()
        for template, handle in (("create", 2), ("start", 2), ("accept", 1)):
            matches = [entry.kwargs for entry in self.matcher.call_args_list
                       if entry.kwargs["template"] == template]
            self.assertEqual(len(matches), 1, template)
            self.assertEqual(matches[0]["source_handle"], handle, template)
        invitation_clicks = [entry.kwargs["handle"] for entry in self.queue.add_click_to_queue.call_args_list
                             if entry.kwargs["x"] == 410]
        self.assertEqual(invitation_clicks, [2])
        task.battle.assert_has_calls([
            call(player_a=2, player_b=1, change_card=True),
            call(player_a=2, player_b=1, change_card=False),
        ])
        for pid in (1, 2):
            faa = task.faa_dict[pid]
            self.assertEqual(faa.is_main, pid == 2)
            self.assertTrue(faa.is_group)
            self.assertEqual(faa.set_battle_plan.call_count, 2)
            self.assertEqual(faa.set_battle_plan.call_args.kwargs["battle_plan_uuid"], f"p{pid}")
        task.faa_dict[2].action_exit.assert_has_calls([
            call(mode="房主中途退出"), call(mode="房主末次退出"),
        ])
        task.faa_dict[1].action_exit.assert_has_calls([
            call(mode="队友中途退出"), call(mode="队友末次退出"),
        ])
        self.assertTrue(any("【玩家-2P房主】" in entry.kwargs["text"]
                            for entry in self.signal.PRINT_TO_UI.emit.call_args_list))

    def test_normal_team_always_uses_second_player_without_changing_input(self):
        """普通关卡、公会副本和双人魔塔均由 2P 当房主，不改写任务中的原始顺序。"""
        for stage_id in ("MU-1-1", "NO-1-1", "GD-0-1", "MT-2-1"):
            for order in ([1, 2], [2, 1]):
                with self.subTest(stage_id=stage_id, order=order):
                    task = self.make_task()
                    original = list(order)
                    self.assertIsNone(self.run_battle(task, stage_id=stage_id, player=order))
                    task.battle.assert_called_once_with(player_a=2, player_b=1, change_card=True)
                    self.assertTrue(task.faa_dict[2].is_main)
                    self.assertFalse(task.faa_dict[1].is_main)
                    self.assertEqual(order, original)

    def test_cross_server_always_uses_first_player(self):
        """跨服保留 1P 房主规则，使用专有进房流程。"""
        for order in ([1, 2], [2, 1]):
            with self.subTest(order=order):
                task = self.make_task()
                self.matcher.reset_mock()
                original = list(order)
                self.assertIsNone(self.run_battle(task, stage_id="CS-1-1", player=order))
                task.battle.assert_called_once_with(player_a=1, player_b=2, change_card=True)
                self.assertTrue(task.faa_dict[1].is_main)
                self.assertFalse(task.faa_dict[2].is_main)
                self.matcher.assert_not_called()
                self.assertEqual(order, original)

    def test_dual_tower_expands_either_solo_selection_to_second_player_host(self):
        for order in ([1], [2]):
            with self.subTest(order=order):
                task = self.make_task()
                self.assertIsNone(self.run_battle(task, stage_id="MT-2-1", player=order))
                task.battle.assert_called_once_with(player_a=2, player_b=1, change_card=True)

    def test_dual_tower_skips_when_two_distinct_windows_are_unavailable(self):
        for single_mode in (True, False):
            with self.subTest(single_mode=single_mode):
                task = self.make_task()
                if single_mode:
                    del task.faa_dict[2]
                else:
                    task.faa_dict[2].channel = task.faa_dict[1].channel
                self.assertIsNone(self.run_battle(task, stage_id="MT-2-0", player=[2, 1]))
                task.battle.assert_not_called()
                for faa in task.faa_dict.values():
                    faa.action_goto_stage.assert_not_called()

    def test_invalid_player_list_is_not_silently_reassigned(self):
        task = self.make_task()
        for players in ([2, 2], [True], [1, 2, 1], []):
            with self.subTest(players=players):
                self.assertIsNone(self.run_battle(task, stage_id="MT-2-1", player=players))
        task.battle.assert_not_called()

    def test_custom_room_tower_map_does_not_force_group_or_navigation(self):
        task = self.make_task()
        del task.faa_dict[2]
        self.assertIsNone(self.run_battle(task, stage_id="MT-2-1", player=[1], is_cu=True))
        task.battle.assert_called_once_with(player_a=1, player_b=None, change_card=True)
        task.faa_dict[1].action_goto_stage.assert_not_called()

    def test_single_player_keeps_selected_account(self):
        """单人任务继续使用选定账号，包括 2P 单人魔塔。"""
        for stage_id in ("MU-1-1", "NO-1-1", "MT-1-1"):
            for pid in (1, 2):
                with self.subTest(stage_id=stage_id, pid=pid):
                    task = self.make_task()
                    self.assertIsNone(self.run_battle(task, stage_id=stage_id, player=[pid]))
                    task.battle.assert_called_once_with(player_a=pid, player_b=None, change_card=True)
                    self.assertFalse(task.faa_dict[pid].is_group)
                    task.faa_dict[3 - pid].set_config_for_battle.assert_not_called()

    def test_solo_stages_disable_group_before_host_selection(self):
        """单人魔塔、密室和世界 Boss 的组队输入降为 1P 单人，不再应用多人房主规则。"""
        for stage_id in ("MT-1-1", "MT-3-1", "WB-1-1"):
            for order in ([1, 2], [2, 1]):
                with self.subTest(stage_id=stage_id, order=order):
                    task = self.make_task()
                    self.signal.PRINT_TO_UI.emit.reset_mock()
                    original = list(order)
                    self.assertIsNone(self.run_battle(task, stage_id=stage_id, player=order))
                    task.battle.assert_called_once_with(player_a=1, player_b=None, change_card=True)
                    self.assertFalse(task.faa_dict[1].is_group)
                    task.faa_dict[2].set_config_for_battle.assert_not_called()
                    self.assertEqual(order, original)
                    self.assertFalse(any("多人常规关卡" in entry.kwargs["text"]
                                         for entry in self.signal.PRINT_TO_UI.emit.call_args_list))

    def test_world_boss_offseason_skips_all_rounds_without_reloading(self):
        """已在展示页、刚进入和加载较慢时，都应关闭首页并跳过剩余次数。"""
        templates = {
            "offseason_view.png": "view",
            "sweep": {"close_home.png": "close"},
            "WB-1.png": "boss",
            "WB-1-1.png": "buff",
        }
        self.enterContext(patch.dict(stage_jump.RESOURCE_P, {"world_boss": templates}))
        self.matcher.side_effect = lambda **options: options["template"] == "close"
        for misses in (0, 1, 2):
            with self.subTest(misses=misses):
                task = self.make_task()
                faa = task.faa_dict[1]
                faa.action_top_menu = Mock()
                faa.action_goto_stage = MethodType(stage_jump.FAAActionInterfaceJump.action_goto_stage, faa)
                self.queue.reset_mock()
                self.matcher.reset_mock()
                self.signal.PRINT_TO_UI.emit.reset_mock()
                with patch.object(stage_jump, "match_p_in_w", side_effect=[(1, None)] * misses + [(2, [10, 10])]):
                    self.assertIsNone(self.run_battle(task, stage_id="WB-0-0", player=[1], max_times=5))

                self.assertEqual(self.matcher.call_args.kwargs["template"], "close")
                self.assertTrue(self.matcher.call_args.kwargs["click"])
                self.assertNotIn(call(handle=1, x=770, y=560), self.queue.add_click_to_queue.call_args_list)
                faa.set_battle_plan.assert_not_called()
                task.battle.assert_not_called()
                task.batch_reload_game.assert_not_called()
                messages = [entry.kwargs["text"] for entry in self.signal.PRINT_TO_UI.emit.call_args_list]
                self.assertTrue(any("休赛季" in text for text in messages))
                self.assertFalse(any("5次 完成" in text for text in messages))

    def test_world_boss_sweep_skips_offseason_for_each_player(self):
        """1P 已在展示页，2P 从菜单进入后才加载出「查看」，两者都只关闭首页。"""
        templates = {
            "offseason_view.png": "view",
            "sweep": {"title.png": "title", "open.png": "open", "close_home.png": "close"},
        }
        self.enterContext(patch.dict(stage_jump.RESOURCE_P, {"world_boss": templates}))
        self.matcher.side_effect = lambda **options: options["template"] == "close"
        task = self.make_task()
        task.model_start_print = Mock()
        task.model_end_print = Mock()
        task.check_player = Mock(return_value=[1, 2])
        for faa in task.faa_dict.values():
            faa.action_top_menu = Mock(return_value=True)
            faa.action_world_boss_sweep = MethodType(stage_jump.FAAActionInterfaceJump.action_world_boss_sweep, faa)

        found = (2, [10, 10])
        missing = (1, None)
        with patch.object(stage_jump, "match_p_in_w", side_effect=[found, missing, missing, found]):
            todo.ThreadTodo.batch_world_boss_sweep(task, player=[1, 2])

        task.faa_dict[1].action_top_menu.assert_not_called()
        task.faa_dict[2].action_top_menu.assert_called_once_with(mode="巅峰对决")
        close_handles = [
            entry.kwargs["source_handle"] for entry in self.matcher.call_args_list
            if entry.kwargs["click"] and entry.kwargs["template"] == "close"
        ]
        self.assertEqual(close_handles, [1, 2])
        self.assertEqual(self.signal.PRINT_TO_UI.emit.call_args_list, [
            call(text=f"[巅峰对决扫荡] [{pid}P] 当前为休赛季，跳过本次扫荡") for pid in (1, 2)
        ])
        task.model_end_print.assert_called_once_with(text="巅峰对决扫荡")

    def test_world_boss_adds_delay_to_selected_tweak_settings(self):
        """继承和独立模式都能补上放卡间隔，并保留原微调方案的录制设置。"""
        selected_plan = {"meta_data": {"recording": {"active": True, "player": 2}}}
        todo.g_resources.RESOURCE_T[self.tweak] = selected_plan
        stage_plans = {
            "global": {"skip": False, "deck": 1, "battle_plan": ["p1", "p2"]},
            "WB-1-1": {"skip": False, "deck": 3, "battle_plan": ["p1", "p2"], "tweak_plan": self.tweak},
        }
        self.enterContext(patch.object(todo, "open", mock_open(read_data=json.dumps(stage_plans)), create=True))

        for inherit in (False, True):
            with self.subTest(inherit=inherit):
                self.signal.PRINT_TO_UI.emit.reset_mock()
                task = self.make_task()
                faa = task.faa_dict[2]
                faa.action_goto_stage.side_effect = lambda **_: faa.stage_info.update(b_id="WB-1-1")
                faa.set_battle_plan.side_effect = MethodType(FAABase.set_battle_plan, faa)
                self.assertIsNone(self.run_battle(
                    task, stage_id="WB-0-0", player=[2],
                    global_plan_active=inherit, battle_plan_tweak=self.tweak,
                ))
                faa.set_battle_plan.assert_called_once_with(
                    deck=3 if inherit else 1, auto_carry_card=False,
                    battle_plan_uuid="p2", battle_plan_tweak_uuid=self.tweak,
                )
                self.assertEqual(get_tweak_plan_random_interval(faa.battle_plan_tweak), (True, [0.05, 0.25]))
                self.assertEqual(faa.battle_plan_tweak["meta_data"]["recording"], {"active": True, "player": 2})
                self.assertNotIn("cd_after_use_random", selected_plan["meta_data"])
                self.assertIn(
                    call(text="[巅峰对决] [2P] 绿玩警告. 本场自动补上放卡后随机间隔 0.05～0.25 秒"),
                    self.signal.PRINT_TO_UI.emit.call_args_list,
                )

    def test_configured_delay_is_preserved_and_other_stages_do_not_get_a_delay(self):
        """巅峰对决保留已有间隔，其默认间隔不会带入下一关。"""
        selected_plan = {"meta_data": {"cd_after_use_random": {"active": True, "range": [0.15, 0.30]}}}
        todo.g_resources.RESOURCE_T[self.tweak] = selected_plan
        faa = SimpleNamespace(player=1, stage_info={"b_id": "WB-1-1"})
        FAABase.set_battle_plan(faa, 1, False, "p1", self.tweak)
        self.assertIs(faa.battle_plan_tweak, selected_plan)
        self.signal.PRINT_TO_UI.emit.assert_not_called()

        selected_plan["meta_data"]["cd_after_use_random"]["range"] = [0, 0]
        FAABase.set_battle_plan(faa, 1, False, "p1", self.tweak)
        self.assertEqual(get_tweak_plan_random_interval(faa.battle_plan_tweak), (True, [0.05, 0.25]))
        self.signal.PRINT_TO_UI.emit.assert_called_once_with(
            text="[巅峰对决] [1P] 绿玩警告. 本场自动补上放卡后随机间隔 0.05～0.25 秒",
        )

        self.signal.PRINT_TO_UI.emit.reset_mock()
        faa.stage_info["b_id"] = "NO-1-7"
        FAABase.set_battle_plan(faa, 1, False, "p1", self.tweak)
        self.assertIs(faa.battle_plan_tweak, selected_plan)
        self.signal.PRINT_TO_UI.emit.assert_not_called()

    def test_custom_room_keeps_user_host_and_skips_creation(self):
        """自建房按用户指定顺序开战，不触发自动建房邀请。"""
        for stage_id in ("MU-1-1", "CS-1-1"):
            for order in ([1, 2], [2, 1]):
                with self.subTest(stage_id=stage_id, order=order):
                    task = self.make_task()
                    original = list(order)
                    self.assertIsNone(self.run_battle(task, stage_id=stage_id, player=order, is_cu=True))
                    task.battle.assert_called_once_with(player_a=order[0], player_b=order[1], change_card=True)
                    self.assertTrue(task.faa_dict[order[0]].is_main)
                    self.assertFalse(task.faa_dict[order[1]].is_main)
                    for faa in task.faa_dict.values():
                        faa.action_goto_stage.assert_not_called()
                    self.assertEqual(order, original)

    def test_failed_round_keeps_second_player_host_after_reload(self):
        """战斗失败刷新并重新进房后，房主、队友和刷新顺序保持一致。"""
        task = self.make_task()
        task.battle.side_effect = [(1, {}, 0), (0, {}, 1)]
        self.assertIsNone(self.run_battle(task, max_times=2))
        task.batch_reload_game.assert_called_once_with(player=[2, 1])
        self.assertEqual(task.battle.call_args_list, [
            call(player_a=2, player_b=1, change_card=True),
            call(player_a=2, player_b=1, change_card=True),
        ])
        for faa in task.faa_dict.values():
            self.assertEqual(faa.action_goto_stage.call_count, 2)


if __name__ == "__main__":
    unittest.main()
