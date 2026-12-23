"""强卡方案文件与 UUID 管理。"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from uuid import UUID, uuid1, uuid4

from function.common.file_name_sort import sort_file_names_like_windows
from function.globals import EXTRA
from function.globals.get_paths import PATHS
from function.card_enhancer.paths import enhancer_plan_dir
from function.card_enhancer.ui.card_pack_policy import (
    PACK_RISK_MESSAGE, normalize_card_pack_plan, validate_card_pack_constraints,
)
from function.card_enhancer.ui.stage_constraints import (
    MAX_ENHANCEMENT_LEVEL, SIDE_ONE_OR_TWO, allowed_side_stars, side_star_text,
)

PLAN_VERSION = "1.0"
DEFAULT_PLAN_UUID = "00000000-0000-0000-0000-000000000000"
DEFAULT_PLAN_FILENAME = "!默认.json"
DEFAULT_TEMPLATE_PATH = Path(PATHS["card_enhancer_resources"]) / DEFAULT_PLAN_FILENAME
MODES = ("target_card_interrupt", "material_rotation")
BINDING_POLICIES = ("bound_only", "unbound_only")
BINDING_POLICY_LABELS = {
    "unbound_only": "仅不绑",
    "bound_only": "仅绑定",
}
QUALITIES = ("good", "medium", "bad")


def local_plan_store():
    """编辑器、任务选择和实际执行共用当前程序的方案库。"""
    return PlanStore(enhancer_plan_dir())


def binding_policies_for_mode(mode: str) -> tuple[str, ...]:
    return tuple(policy for policy in BINDING_POLICIES
                 if not (mode == MODES[0] and policy == "unbound_only"))


def save_risk_messages(plan: dict) -> list[str]:
    """不绑卡按策略固定提醒，草检查有效路径，高星检查上限；不推断库存。"""
    policy = plan["binding_policy"]
    permits_unbound = policy == "unbound_only"
    stages = plan["stages"][:plan["enhancement_limit"]]
    prefix = "【仅不绑模式】"
    messages = []
    if plan["mode"] == "target_card_interrupt":
        messages.append("【A模式目标】目标卡必须绑定。\n"
                        "【A模式目标】背包中同名且同转职卡面必须仅有一张，不同星级也算重复；多余请放储藏室。")
    if permits_unbound:
        messages.append(f"{prefix}会消耗1星及以上不绑卡片。")
    elif plan.get("max_unbound_side_star", 0):
        messages.append(f"【仅绑定模式】可直接消耗0～{plan['max_unbound_side_star']}星不绑副卡。")
    if permits_unbound and any(stage["clover_level"] >= 4 for stage in stages):
        messages.append(f"{prefix}会消耗4级及以上不绑四叶草。")
    if plan["enhancement_limit"] >= 13:
        messages.append("【高星强化】该方案允许强化到13星及以上，"
                        f"当前上限为{plan['enhancement_limit']}星。")
    if any(stage["clover_level"] >= 8 for stage in stages):
        messages.append("【四叶草】该方案会消耗SS级及以上四叶草。")
    if plan["use_card_packs"]:
        messages.append(PACK_RISK_MESSAGE)
    return messages


def new_metadata(tips: str = "") -> dict:
    return {"uuid": str(uuid1()), "version": PLAN_VERSION, "faa_version": EXTRA.VERSION, "tips": tips}


def validate_plan(plan: dict, *, require_pack_coverage=False) -> None:
    """先验证整个文件，再交给界面；拒绝错误版本与不完整的路径。"""
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    def integer(value, low: int, high: int) -> bool:
        return type(value) is int and low <= value <= high

    require(isinstance(plan, dict), "方案必须是 JSON 对象")
    meta = plan.get("meta_data")
    require(isinstance(meta, dict), "缺少方案元数据")
    try:
        require(str(UUID(meta.get("uuid", ""))) == meta.get("uuid"), "UUID 格式不正确")
    except (ValueError, AttributeError, TypeError):
        raise ValueError("UUID 格式不正确") from None
    require(meta.get("version") == PLAN_VERSION, "不支持此强卡方案版本")
    require(meta.get("faa_version") is None or isinstance(meta.get("faa_version"), str), "FAA 版本必须为文本")
    require(isinstance(meta.get("tips"), str), "方案说明必须为文本")
    require(plan.get("mode") in MODES, "强化模式不正确")
    require(integer(plan.get("enhancement_limit"), 1, MAX_ENHANCEMENT_LEVEL),
            f"强化上限必须为 1～{MAX_ENHANCEMENT_LEVEL} 星")
    require(plan.get("binding_policy") in BINDING_POLICIES, "绑定策略不正确")
    require(plan.get("binding_policy") in binding_policies_for_mode(plan["mode"]),
            "A 模式目标卡必须绑定，不支持仅不绑策略")
    cards = plan.get("use_cards")
    require(isinstance(cards, list) and bool(cards), "用卡列表不能为空")
    require(all(isinstance(name, str) and name.strip() == name and name for name in cards), "用卡列表只能保存卡名")
    require(len(cards) == len(set(cards)), "用卡列表不能重复")
    for key in ("allow_non_good_0_9", "use_card_packs"):
        require(type(plan.get(key)) is bool, f"{key} 必须为布尔值")
    side_limit = plan.get("max_unbound_side_star", 0)
    require(integer(side_limit, 0, MAX_ENHANCEMENT_LEVEL - 1),
            f"不绑副卡最高星级必须为 0～{MAX_ENHANCEMENT_LEVEL - 1} 星")
    require(not side_limit or plan["binding_policy"] == "bound_only", "仅绑定策略才能设置不绑副卡最高星级")
    fallback = plan.get("allow_unbound_low_clovers", False)
    require(type(fallback) is bool, "低级四叶草替代选项必须为布尔值")
    require(not fallback or plan["binding_policy"] == "bound_only", "仅绑定策略才能开启低级四叶草替代")
    levels = plan.get("probability_settings")
    require(isinstance(levels, dict), "缺少公会与 VIP 等级")
    require(integer(levels.get("guild_house_level"), 0, 6), "公会等级必须为 0～6")
    require(integer(levels.get("vip_level"), 0, 12), "VIP 等级必须为 0～12")
    if plan["mode"] == MODES[0]:
        target = plan.get("target_card")
        require(isinstance(target, str) and bool(target), "A 模式必须选择目标卡面")
        base, separator, stage = target.rpartition("-")
        require(bool(base) and separator == "-" and stage in ("0", "1", "2", "3"), "目标卡必须包含转职阶段")
        require(base not in cards, "目标卡不能出现在用卡列表中")
        require("max_result_count" not in plan, "A 模式不保存 B 模式停止数量")
    else:
        require(integer(plan.get("max_result_count"), 1, 9999), "B 模式最大强化数必须为 1～9999")
        require("target_card" not in plan, "B 模式不保存目标卡")
    stages = plan.get("stages")
    require(isinstance(stages, list) and len(stages) == 16, "必须包含 16 条逐星路径")
    for star, stage in enumerate(stages):
        require(isinstance(stage, dict), f"{star}→{star + 1} 路径不正确")
        subs = stage.get("subs")
        require(isinstance(subs, list) and len(subs) == 3, "路径必须包含三个副卡槽位")
        require(all(value is None or integer(value, 0, 16) or value == SIDE_ONE_OR_TWO for value in subs), "副卡星级不正确")
        require(subs[0] is not None, f"{star}→{star + 1} 的副卡 1 必须选择星级，不能选择X")
        require(integer(stage.get("clover_level"), 0, 11), "四叶草等级不正确")
        if star < 3:
            require(subs[1:] == [None, None] and stage["clover_level"] == 0,
                    f"{star}→{star + 1} 的副卡 2、3 必须不使用，四叶草必须不使用")
            qualities = stage.get("qualities")
            require(isinstance(qualities, list) and bool(qualities), "低星路径至少选择一种品质")
            require(all(q in QUALITIES for q in qualities) and len(qualities) == len(set(qualities)), "允许品质不正确")
        else:
            require("qualities" not in stage, "3→4 起的品质由用卡和开关自动推导")
        for slot, value in enumerate(subs):
            options = allowed_side_stars(star, slot, use_card_packs=plan["use_card_packs"])
            choices = "、".join(side_star_text(option) for option in options)
            require(value in options, f"{star}→{star + 1} 的副卡 {slot + 1} 只能选择{choices}，实际为{value}")
        require(subs[1] is not None or subs[2] is None,
                f"{star}→{star + 1} 的副卡必须连续填写，副卡 2 为 X 时不能使用副卡 3")
    validate_card_pack_constraints(plan, require_path_coverage=require_pack_coverage)


class PlanStore:
    """文件名可修改，UUID 保持身份；另存新文件生成新身份。"""

    def __init__(self, directory: Path):
        self.directory = directory.resolve()

    def _path(self, path: Path) -> Path:
        path = path.resolve()
        if path.parent != self.directory or path.suffix.lower() != ".json":
            raise ValueError("请在强卡方案目录中选择 JSON 文件")
        return path

    def load(self, path: Path) -> dict:
        path = self._path(path)
        plan = json.loads(path.read_text(encoding="utf-8"))
        if path.name == DEFAULT_PLAN_FILENAME and isinstance(plan, dict) and isinstance(plan.get("meta_data"), dict):
            plan["meta_data"]["uuid"] = DEFAULT_PLAN_UUID
        plan = normalize_card_pack_plan(plan)
        validate_plan(plan)
        return plan

    def restore_default(self) -> Path:
        """与 FAA 的模板检查一致：基准缺失、损坏或被改动时恢复备份。"""
        plan = json.loads(DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8"))
        validate_plan(plan)
        if plan["meta_data"]["uuid"] != DEFAULT_PLAN_UUID:
            raise ValueError("内置强卡模板必须使用全零 UUID")
        path = self.directory / DEFAULT_PLAN_FILENAME
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if existing != plan:
            self._write(path, plan)
        return path

    def unique_path(self, preferred_name: str) -> Path:
        path = self.path_for_name(preferred_name)
        sequence = 2
        while path.exists():
            path = self.path_for_name(f"{preferred_name} ({sequence})")
            sequence += 1
        return path

    def import_plan(self, source: Path, *, validator=None) -> tuple[Path, dict, str | None]:
        """复制外部文件；保留有效无冲突 UUID，原文件不修改。"""
        plan = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(plan, dict) or not isinstance(plan.get("meta_data"), dict):
            raise ValueError("方案缺少 meta_data 对象")
        old_identity = plan["meta_data"].get("uuid")
        try:
            identity = str(UUID(str(old_identity)))
        except (ValueError, TypeError, AttributeError):
            identity = None
        entries, _ = self.scan()
        owner = next((path for path, data in entries if data["meta_data"]["uuid"] == identity), None)
        notice = None
        if identity is None or identity == DEFAULT_PLAN_UUID or owner is not None:
            identity = new_metadata()["uuid"]
            reason = f"与【{owner.stem}】冲突" if owner else "无效或为保留编号"
            notice = f"导入方案的 UUID {old_identity} {reason}，已改为：{identity}"
        plan["meta_data"]["uuid"] = identity
        plan = normalize_card_pack_plan(plan)
        validate_plan(plan, require_pack_coverage=True)
        if validator is not None:
            validator(plan)
        preferred_name = "导入的方案" if source.stem == "!默认" else source.stem
        target = self.unique_path(preferred_name)
        self._write(target, plan)
        return target, plan, notice

    def delete(self, path: Path) -> None:
        """与微调编辑器一致，只使用系统回收站。"""
        from PyQt6.QtCore import QFile

        path = self._path(path)
        if path.name == DEFAULT_PLAN_FILENAME or self.load(path)["meta_data"]["uuid"] == DEFAULT_PLAN_UUID:
            raise ValueError("内置基准方案不可删除")
        if not QFile.moveToTrash(str(path)):
            raise OSError("无法移入系统回收站，文件未被删除")

    def scan(self) -> tuple[list[tuple[Path, dict]], list[str]]:
        entries, errors = [], []
        seen: dict[str, Path] = {}
        for filename in sort_file_names_like_windows(path.name for path in self.directory.glob("*.json")):
            path = self.directory / filename
            try:
                plan = self.load(path)
                identity = plan["meta_data"]["uuid"]
                if identity in seen:
                    errors.append(f"重复 UUID：{seen[identity].name} / {path.name}")
                else:
                    seen[identity] = path
                entries.append((path, plan))
            except (OSError, ValueError, TypeError) as error:
                errors.append(f"{path.name}：{error}")
        return entries, errors

    def find_by_uuid(self, identity: str) -> Path | None:
        entries, _ = self.scan()
        matches = [path for path, plan in entries if plan["meta_data"]["uuid"] == identity]
        if len(matches) > 1:
            raise ValueError("多个方案使用相同 UUID，请重新打开编辑器修复冲突")
        return matches[0] if matches else None

    def repair_uuid_conflicts(self, excluded_paths: set[Path] | None = None) -> list[str]:
        """与微调编辑器一致，在打开和保存时修复无效或重复身份。"""
        excluded = {path.resolve() for path in (excluded_paths or set())}
        owners = {DEFAULT_PLAN_UUID: self.directory / DEFAULT_PLAN_FILENAME}
        messages = []
        for filename in sort_file_names_like_windows(path.name for path in self.directory.glob("*.json")):
            path = self.directory / filename
            if path.resolve() in excluded or filename == DEFAULT_PLAN_FILENAME:
                continue
            try:
                plan = normalize_card_pack_plan(json.loads(path.read_text(encoding="utf-8")))
                original = plan["meta_data"].get("uuid")
                try:
                    identity = str(UUID(str(original)))
                except (ValueError, TypeError, AttributeError):
                    identity = None
                if identity is None or identity in owners:
                    plan["meta_data"]["uuid"] = new_metadata()["uuid"]
                    validate_plan(plan)
                    self._write(path, plan)
                    messages.append(f"【{path.stem}】的 UUID {original} 无效或冲突，已改为：{plan['meta_data']['uuid']}")
                    identity = plan["meta_data"]["uuid"]
                else:
                    validate_plan(plan)
                owners[identity] = path
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                # 其他格式错误仍由目录扫描报告，不擅自修复业务内容。
                continue
        return messages

    def rename(self, path: Path, name: str) -> Path:
        path = self._path(path)
        if self.load(path)["meta_data"]["uuid"] == DEFAULT_PLAN_UUID:
            raise ValueError("基准方案名称固定，请点击新建复制当前方案")
        destination = self.path_for_name(name)
        if destination == path:
            return path
        if destination.exists():
            raise ValueError("已有同名方案")
        path.rename(destination)
        return destination

    def path_for_name(self, name: str) -> Path:
        if not name or name != name.strip() or any(char in name for char in '<>:"/\\|?*') or name.endswith("."):
            raise ValueError("方案名称不能包含路径或 Windows 文件名保留字符")
        if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
            raise ValueError("方案名称不能使用 Windows 保留名称")
        return self._path(self.directory / f"{name}.json")

    def save(self, path: Path, plan: dict, *, save_as: bool = False) -> dict:
        path = self._path(path)
        saved = deepcopy(plan)
        if path.exists() and save_as:
            # 兼容文件导出：覆盖已有文件时保留被覆盖方案的身份。
            saved["meta_data"]["uuid"] = self.load(path)["meta_data"]["uuid"]
        elif save_as:
            saved["meta_data"]["uuid"] = new_metadata()["uuid"]
        if path.name == DEFAULT_PLAN_FILENAME:
            saved["meta_data"]["uuid"] = DEFAULT_PLAN_UUID
        if saved["meta_data"]["uuid"] == DEFAULT_PLAN_UUID:
            raise ValueError("内置基准方案只供查阅，不可保存；请点击新建复制当前方案")
        saved["meta_data"]["version"] = PLAN_VERSION
        saved["meta_data"]["faa_version"] = EXTRA.VERSION
        validate_plan(saved, require_pack_coverage=True)
        entries, _ = self.scan()
        if any(owner != path and data["meta_data"]["uuid"] == saved["meta_data"]["uuid"] for owner, data in entries):
            saved["meta_data"]["uuid"] = new_metadata()["uuid"]
        self._write(path, saved)
        return saved

    def _write(self, path: Path, plan: dict) -> None:
        """在同目录写完临时文件再替换，写入失败保留原方案。"""
        path = self._path(path)
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / f"{uuid4().hex}.tmp"
        # Windows 上 tempfile 可能把目录拒绝写入误当作文件名冲突，反复重试。
        # 独占创建只试一次，权限错误立即交给调用方提示。
        stream = temporary.open(mode="x", encoding="utf-8")
        try:
            with stream:
                json.dump(plan, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
