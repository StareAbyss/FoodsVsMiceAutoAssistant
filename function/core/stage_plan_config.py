"""关卡总表配置的读写与老格式迁移。

新格式（config/stage_plan.json）：
    {
        "active": 0,
        "plans": [
            {"name": "默认", "global": {...}, "NO-5-7": {...}, ...}
        ]
    }
active 是 plans 的 index；保存时用 list.index 重新定位活跃方案，避免漂移。
"""
import copy
import json
import os
from typing import Any

from function.globals import EXTRA
from function.globals.get_paths import PATHS

DEFAULT_PLAN_NAME = "默认"

DEFAULT_GLOBAL: dict[str, Any] = {
    "skip": False,
    "deck": 0,
    "battle_plan": ["00000000-0000-0000-0000-000000000000",
                    "00000000-0000-0000-0000-000000000000"],
    "tweak_plan": "00000000-0000-0000-0000-000000000000",
}


def stage_plan_path() -> str:
    return os.path.join(PATHS["config"], "stage_plan.json")


def _normalize_plan(plan: dict, name: str | None = None) -> dict:
    """补齐 name/global，并修正明显错误字段。"""
    plan = dict(plan) if isinstance(plan, dict) else {}
    result: dict[str, Any] = {"name": name or plan.get("name") or DEFAULT_PLAN_NAME}
    g = plan.get("global")
    merged_global = copy.deepcopy(DEFAULT_GLOBAL)
    if isinstance(g, dict):
        merged_global.update(g)
        bp = merged_global.get("battle_plan")
        if not isinstance(bp, list) or len(bp) != 2:
            merged_global["battle_plan"] = copy.deepcopy(DEFAULT_GLOBAL["battle_plan"])
    result["global"] = merged_global
    for key, value in plan.items():
        if key in ("name", "global"):
            continue
        if isinstance(value, dict):
            result[key] = value
    return result


def normalize(data: Any) -> dict:
    """把老格式 dict 或新格式 dict 统一成 {active, plans}。"""
    if isinstance(data, dict) and "plans" in data and isinstance(data["plans"], list):
        plans = [_normalize_plan(p) for p in data["plans"] if isinstance(p, dict)]
        if not plans:
            plans = [_normalize_plan({}, DEFAULT_PLAN_NAME)]
        active = data.get("active", 0)
        if not isinstance(active, int) or not 0 <= active < len(plans):
            active = 0
        return {"active": active, "plans": plans}

    # 老格式：顶层就是一份方案 dict
    return {"active": 0, "plans": [_normalize_plan(data if isinstance(data, dict) else {}, DEFAULT_PLAN_NAME)]}


def load(write_back: bool = True) -> dict:
    """读取并自动迁移；老格式会即刻写回。"""
    path = stage_plan_path()
    try:
        with EXTRA.FILE_LOCK:
            with open(path, "r", encoding="UTF-8") as file:
                data = json.load(file)
    except (OSError, json.JSONDecodeError):
        data = {}
    result = normalize(data)
    if write_back and data != result:
        save(result)
    return result


def save(data: dict) -> None:
    with EXTRA.FILE_LOCK:
        with open(stage_plan_path(), "w", encoding="UTF-8") as file:
            json.dump(normalize(data), file, ensure_ascii=False, indent=4)


def active_plan(data: dict) -> dict:
    plans = data.get("plans") or []
    if not plans:
        return _normalize_plan({}, DEFAULT_PLAN_NAME)
    index = data.get("active", 0)
    if not isinstance(index, int) or not 0 <= index < len(plans):
        index = 0
    return plans[index]


def set_active_by_plan(data: dict, plan: dict) -> None:
    """用 list.index 按身份重定位活跃方案，避免 index 漂移。"""
    try:
        data["active"] = data["plans"].index(plan)
    except (ValueError, AttributeError):
        data["active"] = 0
