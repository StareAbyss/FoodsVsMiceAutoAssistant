# 关卡格子与障碍分析

在项目根目录运行以下命令，结果打印到终端。

| 入口 | 用途 |
| --- | --- |
| `.\.venv\Scripts\python.exe -m tool.stage_analysis.get_cell_position` | 根据预设的起点和间距，生成 9 列 7 行的格子坐标及带 `dpi` 缩放的代码片段 |
| `.\.venv\Scripts\python.exe -m tool.stage_analysis.get_all_obstacle` | 读取配置，统计预设编号范围内 `NO`、`EX`、`CS` 关卡各格子的障碍出现次数 |
| `.\.venv\Scripts\python.exe -m tool.stage_analysis.calculation_best_cell_without_obstacle` | 列出 `NO`（主线）、`EX`（番外）、`CS`（跨服）各自始终无障碍的格子，以及三个模式共有的格子 |

在命令末尾加模式代号可缩小计算范围，例如只比较主线和跨服。

```powershell
.\.venv\Scripts\python.exe -m tool.stage_analysis.calculation_best_cell_without_obstacle NO CS
```

无障碍格子计算只统计关卡配置中存在的关卡，按 `stage_info_extra.json`、`stage_info_online.json`、`stage_info.json` 的顺序取第一个有效配置。关卡缺少 `obstacle` 时使用基础配置的默认值。格子编号为 `列-行`。
