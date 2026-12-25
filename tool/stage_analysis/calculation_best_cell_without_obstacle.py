"""列出指定模式的关卡中始终无障碍的格子。"""

import argparse
import json
import os

from function.globals.get_paths import PATHS
from function.globals.location_card_cell_in_battle import COORDINATE_CARD_CELL_IN_BATTLE


DEFAULT_MODES = ("NO", "EX", "CS")
STAGE_CONFIG_FILES = ("stage_info_extra.json", "stage_info_online.json", "stage_info.json")


def load_stage_obstacles(config_dir: str, modes: tuple[str, ...]) -> dict[str, dict[str, list[str]]]:
    """读取指定模式中已配置关卡的障碍位置。

    Args:
        config_dir: 关卡配置所在目录。
        modes: 要统计的关卡模式代号。

    Returns:
        各模式的关卡编号与障碍格子列表。未配置关卡的模式对应空字典。
    """
    configs = []
    for filename in STAGE_CONFIG_FILES:
        with open(os.path.join(config_dir, filename), encoding="utf-8") as file:
            configs.append(json.load(file))

    default_obstacles = configs[-1]["default"]["obstacle"]
    obstacles_by_mode = {mode: {} for mode in modes}
    for config in configs:
        for mode, obstacles_by_stage in obstacles_by_mode.items():
            for map_id, stages in config.get(mode, {}).items():
                if not map_id.isdecimal():
                    continue
                for stage_id, stage in stages.items():
                    if stage_id.isdecimal() and stage:
                        # 高优先级配置按整关覆盖，缺少 obstacle 时取基础文件的默认值。
                        stage_code = f"{mode}-{map_id}-{stage_id}"
                        obstacles_by_stage.setdefault(stage_code, stage.get("obstacle", default_obstacles))
    return obstacles_by_mode


def main() -> None:
    """打印各模式的无障碍格子及所选模式的交集。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modes", nargs="*", default=DEFAULT_MODES, type=str.upper,
                        metavar="模式", help="关卡模式代号，默认 NO EX CS")
    args = parser.parse_args()
    obstacles_by_mode = load_stage_obstacles(PATHS["config"], tuple(args.modes))
    missing_modes = [mode for mode, stages in obstacles_by_mode.items() if not stages]
    if missing_modes:
        parser.error(f"以下模式没有已配置的关卡：{'、'.join(missing_modes)}")

    all_cells = COORDINATE_CARD_CELL_IN_BATTLE.keys()
    common_cells = set(all_cells)
    for mode, stages in obstacles_by_mode.items():
        free_cells = all_cells - set().union(*stages.values())
        common_cells.intersection_update(free_cells)
        print(f"{mode}（{len(stages)} 关）始终无障碍的格子共 {len(free_cells)} 个")
        print("、".join(sorted(free_cells)) or "无")

    stage_count = sum(len(stages) for stages in obstacles_by_mode.values())
    print(f"\n所选模式共 {stage_count} 关，始终无障碍的格子共 {len(common_cells)} 个")
    print("、".join(sorted(common_cells)) or "没有在所选模式的所有关卡中都无障碍的格子。")


if __name__ == "__main__":
    main()
