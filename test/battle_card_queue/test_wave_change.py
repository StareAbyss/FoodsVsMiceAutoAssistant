import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


def load_change_card_plan():
    """隔离加载 change_card_plan, 避免导入战斗模块时创建窗口或清空运行日志。"""
    path = Path(__file__).resolve().parents[2] / "function/core_battle/card_manager.py"
    source = ast.parse(path.read_text(encoding="utf-8"))
    manager_class = next(
        node for node in source.body
        if isinstance(node, ast.ClassDef) and node.name == "CardManager"
    )
    method = next(
        node for node in manager_class.body
        if isinstance(node, ast.FunctionDef) and node.name == "change_card_plan"
    )
    namespace = {
        "time": SimpleNamespace(time=Mock(return_value=1000.0)),
        "CUS_LOGGER": SimpleNamespace(info=Mock()),
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["change_card_plan"]


class ChangeCardPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.change_card_plan = staticmethod(load_change_card_plan())

    def make_manager(self, has_plan_results):
        faas = {}
        for pid, has_plan in has_plan_results.items():
            faas[pid] = SimpleNamespace(
                wave=-1,
                has_wave_plan=Mock(return_value=has_plan),
                apply_wave=Mock(return_value=has_plan),
            )
        manager = SimpleNamespace(
            pid_list=list(has_plan_results),
            faa_dict=faas,
            start_time=0.0,
            stop_sub_threads=Mock(),
            init_from_battle_plan=Mock(),
            start_sub_threads=Mock(),
        )
        return manager

    def test_no_plan_wave_only_syncs_wave_without_rebuild(self):
        manager = self.make_manager({1: False, 2: False})

        self.change_card_plan(manager, 3)

        for pid in (1, 2):
            self.assertEqual(manager.faa_dict[pid].wave, 3)
            manager.faa_dict[pid].apply_wave.assert_not_called()
        manager.stop_sub_threads.assert_not_called()
        manager.init_from_battle_plan.assert_not_called()
        manager.start_sub_threads.assert_not_called()
        self.assertEqual(manager.start_time, 0.0)

    def test_any_plan_wave_applies_all_and_rebuilds(self):
        # 只有副号(2)有该波次方案, 也必须触发整体重建
        manager = self.make_manager({1: False, 2: True})

        self.change_card_plan(manager, 5)

        for pid in (1, 2):
            # 每个号都由 manager 统一下发 apply_wave, 不依赖各自识图
            manager.faa_dict[pid].apply_wave.assert_called_once_with(wave=5)
        manager.stop_sub_threads.assert_called_once()
        manager.init_from_battle_plan.assert_called_once()
        manager.start_sub_threads.assert_called_once()
        self.assertEqual(manager.start_time, 1000.0)


if __name__ == "__main__":
    unittest.main()
