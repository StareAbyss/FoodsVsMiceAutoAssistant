"""独立强化事件 CSV 记录接口；不生成模拟事件，不启动 UI 或游戏执行器。"""

from __future__ import annotations

import csv
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid1

from function.card_enhancer.paths import enhancer_data_dir
from function.card_enhancer.ui.plan_store import validate_plan


STATISTICS_VERSION = "1.0"
DEFAULT_STATISTICS_DIRECTORY = enhancer_data_dir() / "statistics"
# 保持天知 AsyncStatistic.py 原 CSV 的前 18 列及顺序。
TENCHI_COLUMNS = (
    "timestamp", "main_star", "main_name", "main_bind",
    "sub_star1", "sub_name1", "sub_bind1",
    "sub_star2", "sub_name2", "sub_bind2",
    "sub_star3", "sub_name3", "sub_bind3",
    "clover_name", "clover_bind", "original_success_rate", "extra_success_rate", "result",
)
CSV_COLUMNS = TENCHI_COLUMNS + (
    "statistics_version", "session_uuid", "attempt_uuid", "plan_uuid", "plan_version", "faa_version",
    "mode", "binding_policy", "guild_house_level", "vip_level", "main_role",
    "main_quality", "sub_quality1", "sub_quality2", "sub_quality3", "game_success_rate",
    "result_status", "main_after_state", "main_after_star", "main_after_name", "main_after_bind", "note",
)


@dataclass(frozen=True)
class CardSnapshot:
    """强化前/后实际识别的卡面，名称允许包含转职后缀。"""

    name: str
    star: int
    bound: bool
    quality: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("卡面名称不能为空")
        if type(self.star) is not int or not 0 <= self.star <= 16:
            raise ValueError("卡片星级必须为 0～16")
        if type(self.bound) is not bool:
            raise ValueError("绑定状态必须为布尔值")
        if self.quality not in (None, "good", "medium", "bad"):
            raise ValueError("卡片品质必须为 good/medium/bad 或未知")


@dataclass(frozen=True)
class EnhancementRecord:
    """一次已提交强化的事实；result=None 表示结果未知，而非强化失败。"""

    main: CardSnapshot
    subs: tuple[CardSnapshot | None, CardSnapshot | None, CardSnapshot | None]
    result: bool | None
    timestamp: float = field(default_factory=time.time)
    attempt_uuid: str = field(default_factory=lambda: str(uuid1()))
    clover_name: str | None = None
    clover_bound: bool | None = None
    original_success_rate: float | None = None
    extra_success_rate: float | None = None
    game_success_rate: float | None = None
    main_after: CardSnapshot | None = None
    main_after_missing: bool = False
    main_role: str = "material"
    note: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.main, CardSnapshot) or self.main.star == 16:
            raise ValueError("强化前主卡必须为 0～15 星卡片快照")
        if not isinstance(self.subs, tuple) or len(self.subs) != 3:
            raise ValueError("必须按槽位保存三个副卡，空槽用 None")
        if not any(self.subs) or any(card is not None and not isinstance(card, CardSnapshot) for card in self.subs):
            raise ValueError("至少需要一个副卡快照")
        if self.result is not None and type(self.result) is not bool:
            raise ValueError("强化结果必须是 True/False/None")
        if type(self.timestamp) not in (float, int) or not math.isfinite(self.timestamp) or self.timestamp < 0:
            raise ValueError("时间戳必须为有限的非负 Unix 秒数")
        try:
            if str(UUID(self.attempt_uuid)) != self.attempt_uuid:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ValueError("强化事件 UUID 不正确") from None
        if self.clover_name is None:
            if self.clover_bound is not None:
                raise ValueError("未使用四叶草时绑定状态必须为空")
        elif not isinstance(self.clover_name, str) or not self.clover_name.strip() or type(self.clover_bound) is not bool:
            raise ValueError("使用四叶草时必须记录名称和绑定状态")
        for value in (self.original_success_rate, self.extra_success_rate, self.game_success_rate):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100):
                raise ValueError("成功率须为 0～100 的百分数数值，未知用 None")
        if self.main_after is not None and not isinstance(self.main_after, CardSnapshot):
            raise ValueError("强化后主卡必须为快照或未知")
        if type(self.main_after_missing) is not bool or (self.main_after_missing and self.main_after is not None):
            raise ValueError("主卡确认消失不能同时提供强化后主卡快照")
        if self.main_role not in ("target", "material", "temporary") or not isinstance(self.note, str):
            raise ValueError("主卡用途或备注不正确")


class EnhancementStatsRecorder:
    """每次运行单独 CSV，逐条刷新到磁盘；写失败上抛，调用方必须停止任务。"""

    def __init__(self, plan: dict, directory: Path = DEFAULT_STATISTICS_DIRECTORY):
        validate_plan(plan)
        self.session_uuid = str(uuid1())
        started = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
        self.path = Path(directory) / f"card_stats_{started}_{self.session_uuid}.csv"
        meta = plan["meta_data"]
        self._context = {
            "statistics_version": STATISTICS_VERSION, "session_uuid": self.session_uuid,
            "plan_uuid": meta["uuid"], "plan_version": meta["version"], "faa_version": meta.get("faa_version"),
            "mode": plan["mode"], "binding_policy": plan["binding_policy"],
            **plan["probability_settings"],
        }
        self._lock = threading.Lock()
        self._stream = None
        self._writer = None
        self._closed = False
        self._seen: set[str] = set()

    def record(self, event: EnhancementRecord) -> None:
        if not isinstance(event, EnhancementRecord):
            raise TypeError("统计记录必须为 EnhancementRecord")
        row = dict.fromkeys(CSV_COLUMNS)
        row.update(self._context)
        row.update(timestamp=event.timestamp, attempt_uuid=event.attempt_uuid,
                   main_star=event.main.star, main_name=event.main.name, main_bind=event.main.bound,
                   main_quality=event.main.quality, main_role=event.main_role,
                   clover_name=event.clover_name, clover_bind=event.clover_bound,
                   original_success_rate=event.original_success_rate, extra_success_rate=event.extra_success_rate,
                   game_success_rate=event.game_success_rate, result=event.result,
                   result_status="unknown" if event.result is None else "success" if event.result else "failure",
                   main_after_state="observed" if event.main_after else "missing" if event.main_after_missing else "unknown",
                   note=event.note)
        for slot, card in enumerate(event.subs, 1):
            if card is not None:
                row.update({f"sub_star{slot}": card.star, f"sub_name{slot}": card.name,
                            f"sub_bind{slot}": card.bound, f"sub_quality{slot}": card.quality})
        if event.main_after is not None:
            row.update(main_after_star=event.main_after.star, main_after_name=event.main_after.name,
                       main_after_bind=event.main_after.bound)
        # CSV 面向 Excel；把可能被识别为公式的文本作为字面值保存。
        row = {key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
               else value for key, value in row.items()}
        with self._lock:
            if self._closed:
                raise RuntimeError("统计记录器已关闭或写入失败，不可继续追加")
            if event.attempt_uuid in self._seen:
                raise ValueError("同一强化事件不能重复记录")
            try:
                if self._stream is None:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    # 独占创建，不覆盖其他运行的统计；utf-8-sig 供 Excel 直接读中文。
                    self._stream = self.path.open("x", newline="", encoding="utf-8-sig")
                    self._writer = csv.DictWriter(self._stream, fieldnames=CSV_COLUMNS)
                    self._writer.writeheader()
                self._writer.writerow(row)
                self._stream.flush()
                os.fsync(self._stream.fileno())
                self._seen.add(event.attempt_uuid)
            except Exception:
                self._closed = True
                if self._stream is not None:
                    try:
                        self._stream.close()
                    except OSError:
                        pass
                raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._stream is not None:
                self._stream.close()

    def __enter__(self) -> EnhancementStatsRecorder:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
