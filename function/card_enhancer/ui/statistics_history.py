"""只读强化历史，按实测结果统计成功率、降星和消耗。"""

import csv
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from function.card_enhancer.runtime.policy import POLICIES, binding_allowed


BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True, slots=True)
class Attempt:
    time: datetime
    player: str
    session: str
    plan: str
    mode: str
    policy: str
    quality: str
    after_name: str
    main: str
    star: int
    bound: bool
    role: str
    subs: tuple
    clover: str
    clover_bound: bool | None
    base: float | None
    bonus: float | None
    result: bool | None
    after: int | None
    after_bound: bool | None
    after_state: str
    note: str

    @property
    def expected(self):
        """按每次识别的两项读数估算，不能作为游戏直接给出的最终成功率。"""
        if self.base is not None and self.bonus is not None:
            return min(100.0, self.base + self.bonus)
        return None

    @property
    def dropped(self):
        return self.result is False and self.after is not None and self.after < self.star


def _rate(value):
    if not value:
        return None
    number = float(value)
    return number if 0 <= number <= 100 else None


def _parse(row, player):
    """保留实际槽位和绑定，写入中断的半行不能当作失败或零星。"""
    if row.get("note") is None or None in row or not all(row[k] for k in (
            "attempt_uuid", "session_uuid", "plan_uuid", "main_name")):
        raise ValueError("记录不完整")
    flag = {"True": True, "False": False}
    result = {"success": True, "failure": False, "unknown": None}[row["result_status"]]
    if row["result"] != ("" if result is None else str(result)):
        raise ValueError("结果冲突")
    star = int(row["main_star"])
    if not 0 <= star < 16:
        raise ValueError("主卡星级无效")
    subs = tuple((slot, row[f"sub_name{slot}"], int(row[f"sub_star{slot}"]),
                  flag[row[f"sub_bind{slot}"]], row[f"sub_quality{slot}"])
                 for slot in range(1, 4) if row[f"sub_name{slot}"])
    if not subs:
        raise ValueError("缺少副卡")
    observed = row["main_after_state"] == "observed"
    return Attempt(
        datetime.fromtimestamp(float(row["timestamp"]), BEIJING), player, row["session_uuid"], row["plan_uuid"],
        row["mode"], row["binding_policy"], row["main_quality"], row["main_after_name"],
        row["main_name"], star, flag[row["main_bind"]], row["main_role"], subs,
        row["clover_name"], flag[row["clover_bind"]] if row["clover_name"] else None,
        _rate(row["original_success_rate"]), _rate(row["extra_success_rate"]), result,
        int(row["main_after_star"]) if observed else None, flag[row["main_after_bind"]] if observed else None,
        row["main_after_state"], row["note"])


def _run_logs(directory):
    """历史 CSV 未写玩家，用运行日志列出的确切文件名匹配，不靠相近的时间猜测。"""
    logs = defaultdict(set)
    for path in directory.glob("b_run_*_p[12]/run.log"):
        try:
            # 路径在启动段，限制读取量，避免遍历历史强化明细。日志被清理时仍可读取统计。
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream.read(65536).splitlines():
                    if "本次强化CSV：" in line:
                        name = line.split("本次强化CSV：", 1)[1].strip().replace("\\", "/").split("/")[-1]
                        logs[name].add(path)
                        break
        except OSError:
            continue
    return {name: next(iter(values)) for name, values in logs.items() if len(values) == 1}


_CRAFT = re.compile(r"(?:制作完成：.*?，|中断制作轮)实际新增([0-9]+)张")
_PACK = re.compile(r"开包完成：计划[0-9]+包，确认奖励([0-9]+)次，实扫新增([0-9]+)张")


@dataclass
class RunFacts:
    """只读该次运行的方案和已核对的消耗，不能套用编辑器里后来修改的目标。"""

    plan: dict = field(default_factory=dict)
    recipes: Counter = field(default_factory=Counter)
    packs: Counter = field(default_factory=Counter)
    mismatches: set[date] = field(default_factory=set)

    def product_group(self, event):
        plan = self.plan
        limit = plan.get("enhancement_limit")
        if (type(limit) is not int or not 1 <= limit <= 16 or event.policy not in (*POLICIES, "mixed_prefer_bound")
                or plan.get("mode") != event.mode or plan.get("binding_policy") != event.policy):
            return None
        if event.mode == "target_card_interrupt" and plan.get("target_card"):
            return "A", limit
        if event.mode == "material_rotation" and isinstance(plan.get("use_cards"), list):
            return "B", limit
        return None

    def finished(self, event, group):
        mode, limit = group
        if not (event.result and event.star + 1 == event.after == limit and event.after_name == event.main):
            return False
        if mode == "A":
            return event.role == "target" and event.after_bound and event.main == self.plan["target_card"]
        return (event.quality == "good" and event.main.endswith("-0")
                and event.main[:-2] in self.plan["use_cards"]
                and (event.policy == "mixed_prefer_bound" or binding_allowed(event.policy, event.after_bound, "main", limit)))


def _read_run(log, plan_id):
    facts = RunFacts()
    try:
        plan = json.loads(log.with_name("plan.json").read_text(encoding="utf-8-sig"))
        if (isinstance(plan, dict) and isinstance(plan.get("meta_data"), dict)
                and plan["meta_data"].get("uuid") == plan_id):
            facts.plan = plan
    except (OSError, ValueError):
        pass
    # 日志只有时分秒。按目录中的北京时间起算，跨午夜的批次计入次日。
    day = datetime.strptime(log.parent.name.split("_")[2], "%Y%m%d").date()
    previous = ""
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.startswith("[") or line[9:10] != "]":
                continue
            clock = line[1:9]
            if previous > clock and previous[:2] > clock[:2]:
                day += timedelta(days=1)
            previous = clock
            if "实际新增" in line and (match := _CRAFT.search(line)):
                facts.recipes[day] += int(match[1])
            elif "开包完成" in line and (match := _PACK.search(line)):
                facts.packs[day] += int(match[1])
                if match[1] != match[2]:
                    facts.mismatches.add(day)
    return facts


@dataclass
class History:
    attempts: list[Attempt] = field(default_factory=list)
    runs: dict[str, RunFacts] = field(default_factory=dict)
    skipped: int = 0
    duplicates: int = 0
    errors: list[str] = field(default_factory=list)


def read_history(directory: Path) -> History:
    """读取 FAA 统计目录，跳过重复事件及损坏的行，保留其他可核对的记录。"""
    history = History()
    if not directory.exists():
        return history
    logs = _run_logs(directory.parent / "runs")
    seen = set()
    for path in sorted(directory.glob("card_stats_*.csv")):
        log = logs.get(path.name)
        player = log.parent.name[-1] + "P" if log else "未标注"
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream, strict=True)
                if not {"attempt_uuid", "result_status", "main_star", "note"} <= set(reader.fieldnames or ()):
                    raise ValueError("缺少强化统计表头")
                for row in reader:
                    try:
                        attempt = _parse(row, player)
                    except (ValueError, TypeError, KeyError, OverflowError, OSError):
                        history.skipped += 1
                        continue
                    if log and attempt.session not in history.runs:
                        try:
                            history.runs[attempt.session] = _read_run(log, attempt.plan)
                        except (OSError, ValueError) as error:
                            history.errors.append(f"{log.parent.name} · {error}")
                        log = None
                    identity = row["attempt_uuid"]
                    if identity in seen:
                        history.duplicates += 1
                        continue
                    seen.add(identity)
                    history.attempts.append(attempt)
        except (OSError, UnicodeError, csv.Error, ValueError) as error:
            # 文件被占用或末尾引号未写完时保留已读完的记录，用户刷新即可重新核对。
            history.errors.append(f"{path.name} · {error}")
    history.attempts.sort(key=lambda event: event.time)
    return history


@dataclass
class Outcomes:
    successes: int = 0
    failures: int = 0
    drops: int = 0
    unknown: int = 0
    estimates: int = 0
    expected_total: float = 0

    def add(self, event):
        """未知结果不参与实测和预期成功率，缺少概率读数时仅统计实测结果。"""
        if event.result is None:
            self.unknown += 1
            return
        self.successes += event.result
        self.failures += not event.result
        self.drops += event.dropped
        if event.expected is not None:
            self.estimates += 1
            self.expected_total += event.expected

    @property
    def confirmed(self):
        return self.successes + self.failures

    @property
    def rate(self):
        return 100 * self.successes / self.confirmed if self.confirmed else None

    @property
    def expected(self):
        return self.expected_total / self.estimates if self.estimates else None


class Summary:
    """消耗按运行和日期汇总，成品只计本次强化实际到达目标的主卡。"""

    def __init__(self, attempts, runs=None, start=None, end=None):
        self.total = Outcomes()
        self.stages = defaultdict(Outcomes)
        self.clovers = defaultdict(Counter)
        self.sub_stars = defaultdict(Counter)
        self.sub_cards = defaultdict(Counter)
        self.sub_qualities = defaultdict(Counter)
        self.products = Counter()
        self.recipes = self.packs = 0
        self.log_count = self.goal_count = 0
        self.pack_mismatch = False
        sessions = {}
        for event in attempts:
            if event.session not in sessions:
                facts = runs.get(event.session) if runs else None
                group = facts.product_group(event) if facts else None
                sessions[event.session] = (facts, group)
                if facts:
                    self.log_count += 1
                    self._add_costs(facts, start, end)
                if group:
                    self.goal_count += 1
                    self.products[group] += 0
            facts, group = sessions[event.session]
            if group and facts.finished(event, group):
                self.products[group] += 1
            self.total.add(event)
            self.stages[event.star].add(event)
            if event.result is None:
                continue
            if event.clover:
                self.clovers[event.clover][event.clover_bound] += 1
            for _, name, star, bound, quality in event.subs:
                self.sub_stars[star][bound] += 1
                self.sub_cards[name][bound] += 1
                self.sub_qualities[quality][bound] += 1

    def _add_costs(self, facts, start, end):
        def selected(day):
            return (not start or day >= start) and (not end or day <= end)

        self.recipes += sum(n for day, n in facts.recipes.items() if selected(day))
        self.packs += sum(n for day, n in facts.packs.items() if selected(day))
        self.pack_mismatch |= any(selected(day) for day in facts.mismatches)
