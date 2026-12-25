"""强卡数据上传。仅接受本次运行确认的事件，不回传历史 CSV 或运行日志。"""

import hashlib
import json
import math
import os
import queue
import threading
import time
import unicodedata
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests

from function.card_enhancer.paths import enhancer_data_dir
from function.card_enhancer.runtime.policy import CLOVER_NAMES
from function.globals import EXTRA


BATCH_SIZE = 1000
QUALITY_CODES = {"bad": 0, "medium": 1, "good": 2}
CLOVER_CODES = {name: level for level, name in CLOVER_NAMES.items()}
CLOVER_CODES.update({"S四叶草": 7, "蛇草": 11})
BACKOFF = (5, 15, 60)

# 公开客户端分发标识，仅用于标记 FAA 来源和限流，不是用户账号或管理密钥。
DEFAULT_BASE_URL = "https://game.mstrack.cn"
DEFAULT_UPLOAD_KEY = "677FFDD6C1D5516269B5C3CF95D326B21FB89FF918E15A937A5242B43D026C77"


def _warn(message):
    """只输出本地定义的错误原因，不记录请求头、响应正文或含凭据的网络异常。"""
    from function.globals.log import CUS_LOGGER

    CUS_LOGGER.warning(f"[强卡器] [统计上传] {message}")


def _card(card):
    """按强化前快照转换卡名、星级和品质，不能用好卡代替未知品质。"""
    name = card.name.strip()
    base, _, suffix = name.rpartition("-")
    if base and suffix in ("0", "1", "2", "3"):
        name = base.strip()
    if (not 1 <= len(name) <= 64 or any(unicodedata.category(c) == "Cc" for c in name)
            or not 0 <= card.star <= 15 or card.quality not in QUALITY_CODES):
        raise ValueError("卡名、星级或品质不符合接口要求")
    return {"名称": name, "星级": card.star, "卡质": QUALITY_CODES[card.quality],
            "绑定": None if card.bound is None else int(card.bound)}


def upload_record(event, confirmed_ms):
    """按接口白名单取值，概率使用屏幕原值，丢弃未知结果。"""
    if event.result is None:
        return None
    if type(confirmed_ms) is not int or confirmed_ms <= 0:
        raise ValueError("缺少确认时间")
    original = event.original_success_rate
    record = {
        "时间戳": confirmed_ms,
        "主卡": _card(event.main),
        "副卡": [_card(card) for card in event.subs if card is not None],
        "四叶草": 0 if event.clover_name is None else CLOVER_CODES.get(event.clover_name),
        "成功率": original if original is not None else event.game_success_rate,
        "额外成功率": event.extra_success_rate if original is not None else None,
        "成功": int(event.result),
    }
    if event.clover_name is not None:
        # 使用四叶草时记录强化前的绑定状态；等级未知仍可记录绑定，未用草则省略字段。
        record["四叶草绑定"] = None if event.clover_bound is None else int(event.clover_bound)
    return record


def _valid_record(record):
    """恢复磁盘队列时也限定可发送的字段，防止目录里混入其他 JSON。"""
    def number(value, low, high):
        return type(value) is int and low <= value <= high

    def card(value):
        return (isinstance(value, dict) and set(value) == {"名称", "星级", "卡质", "绑定"}
                and isinstance(value["名称"], str) and 1 <= len(value["名称"]) <= 64
                and value["名称"] == value["名称"].strip()
                and not any(unicodedata.category(c) == "Cc" for c in value["名称"])
                and number(value["星级"], 0, 15) and number(value["卡质"], 0, 2)
                and (value["绑定"] is None or number(value["绑定"], 0, 1)))

    def rate(value):
        return value is None or (type(value) in (int, float) and math.isfinite(value) and value >= 0)

    required = {"时间戳", "主卡", "副卡", "四叶草", "成功率", "成功"}
    optional = {"额外成功率", "四叶草绑定"}
    if not isinstance(record, dict) or not required <= set(record) <= required | optional:
        return False
    clover_bound = record.get("四叶草绑定")
    extra_rate = record.get("额外成功率")
    return (type(record["时间戳"]) is int and record["时间戳"] > 0 and card(record["主卡"])
            and isinstance(record["副卡"], list) and 1 <= len(record["副卡"]) <= 3
            and all(card(value) for value in record["副卡"])
            and (record["四叶草"] is None or number(record["四叶草"], 0, 11))
            and (clover_bound is None or (record["四叶草"] != 0 and number(clover_bound, 0, 1)))
            and rate(record["成功率"]) and rate(extra_rate)
            and (record["成功率"] is not None or extra_rate is None)
            and number(record["成功"], 0, 1))


def _retry_delay(value, fallback):
    """Retry-After 可以是秒数或 HTTP 日期。无效时使用本轮退避秒数。"""
    if value:
        try:
            if value.strip().isdigit():
                return int(value)
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return fallback


class UploadQueue:
    """同一进程共用一个后台发送线程。每个站点独立暂存，换标识不会改变批次身份。"""

    def __init__(self, base, key, directory):
        parts = urlsplit(base)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
                or parts.port == 0 or any(c.isspace() or c in "?#\\" for c in base)
                or parts.path not in ("", "/") or parts.query or parts.fragment or not key
                or not key.isascii() or not key.isprintable()):
            raise ValueError("上传地址或标识不正确")
        self.url = base.rstrip("/") + "/api/faa/data"
        self._key = key
        self.directory = Path(directory) / hashlib.sha256(self.url.encode()).hexdigest()[:16]
        self._jobs = queue.Queue()
        self.paused = False

    def start(self):
        """启动时只恢复本客户端生成的待发批次，不重新拆分历史记录。"""
        self.directory.mkdir(parents=True, exist_ok=True)
        for path in sorted(self.directory.glob("*.json")):
            self._jobs.put(path)
        threading.Thread(target=self._worker, name="FAA-CardUpload", daemon=True).start()

    def enqueue(self, records):
        """先完整落盘再入队。崩溃后可用相同 ID 和原始字节继续提交。"""
        if not 1 <= len(records) <= BATCH_SIZE:
            raise ValueError("上传批次大小无效")
        identity = str(uuid4())
        batch = {"批次ID": identity, "版本号": EXTRA.VERSION, "记录": records}
        payload = json.dumps(batch, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        path = self.directory / f"{identity}.json"
        with NamedTemporaryFile(dir=self.directory, delete=False, suffix=".tmp") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
        if not self.paused:
            self._jobs.put(path)

    def _worker(self):
        while not self.paused:
            path = self._jobs.get()
            try:
                self._send(path)
            except Exception:
                # 本地读写故障也不能中止游戏或丢掉原包，下次启动再处理。
                _warn("待发批次处理异常，已保留原文件。")
            finally:
                self._jobs.task_done()

    def _send(self, path):
        """回执必须匹配批次和数量。网络错误保留原包，明确拒绝的内容隔离待检查。"""
        payload = path.read_bytes()
        batch = json.loads(payload)
        identity = batch["批次ID"]
        records = batch["记录"]
        if (path.stem != identity or UUID(identity).version != 4 or set(batch) != {"批次ID", "版本号", "记录"}
                or not isinstance(batch["版本号"], str) or not 1 <= len(batch["版本号"]) <= 64
                or not isinstance(records, list) or not 1 <= len(records) <= BATCH_SIZE
                or not all(_valid_record(item) for item in records)):
            raise ValueError("待发文件不符合批次格式")
        headers = {"Content-Type": "application/json", "X-FAA-Key": self._key}
        for attempt in range(len(BACKOFF) + 1):
            retry_after = None
            try:
                # 仅携带接口标识，不读取用户的 .netrc 登录信息，也不把标识转到重定向站点。
                with requests.Session() as session:
                    session.trust_env = False
                    response = session.post(self.url, data=payload, headers=headers, timeout=(5, 30),
                                            allow_redirects=False)
                status = response.status_code
                if status == 200:
                    ack = response.json()
                    if (isinstance(ack, dict) and type(ack.get("success")) is int and ack["success"] == 1
                            and ack.get("batch_id") == identity and type(ack.get("processed")) is int
                            and ack["processed"] == len(records)):
                        path.unlink(missing_ok=True)
                        return
                elif status in (401, 403):
                    self.paused = True
                    _warn(f"HTTP {status}，已暂停自动上传，请核对 FAA 标识后重新启动。")
                    return
                elif status == 429 or 500 <= status < 600:
                    retry_after = response.headers.get("Retry-After")
                elif status in (400, 409, 415, 422):
                    path.rename(path.with_suffix(f".{status}.rejected"))
                    _warn(f"HTTP {status}，批次 {identity} 已保留待核对，不自动重新提交。")
                    return
                else:
                    _warn(f"HTTP {status}，未确认写入，批次将在下次启动时重发。")
                    return
            except (requests.RequestException, ValueError):
                # 超时或无效回执时服务端可能已经写入，须原样重发。
                pass
            if attempt < len(BACKOFF):
                time.sleep(_retry_delay(retry_after, BACKOFF[attempt]))
        _warn(f"批次 {identity} 未收到匹配的成功回执，已保留待下次启动重发。")


_sender = None
_sender_lock = threading.Lock()


def _upload_config():
    """默认使用正式客户端配置；自定义站点必须显式提供自己的标识。"""
    base = os.getenv("FAA_BASE_URL", DEFAULT_BASE_URL).strip()
    key = os.getenv("FAA_UPLOAD_KEY")
    if key is None:
        key = DEFAULT_UPLOAD_KEY if base.rstrip("/") == DEFAULT_BASE_URL.rstrip("/") else ""
    return base, key.strip()


def start_uploads():
    """初始化后台发送；显式清空标识时只写原有本地统计。"""
    global _sender
    with _sender_lock:
        if _sender is not None:
            return _sender
        base, key = _upload_config()
        if not key:
            return None
        try:
            sender = UploadQueue(base, key, enhancer_data_dir() / "upload_queue")
            sender.start()
        except (ValueError, OSError, RuntimeError):
            _warn("上传配置或待发目录不可用，本次只保留本地强化统计。")
            return None
        _sender = sender
        return sender


class RunUploads:
    """每个玩家的单次运行独立累计，刷新游戏不换批次，退出时封存余量。"""

    def __init__(self, sender):
        self.sender = sender
        self.records = []

    def append(self, event, confirmed_ms):
        if self.sender is None or event.result is None:
            return
        try:
            record = upload_record(event, confirmed_ms)
        except ValueError:
            _warn("本次强化缺少接口必需的卡片信息或确认时间，仅写入本地统计。")
            return
        self.records.append(record)
        if len(self.records) == BATCH_SIZE:
            self.flush()

    def flush(self):
        if not self.records:
            return
        try:
            self.sender.enqueue(self.records)
        except (OSError, ValueError):
            # 上传缓存故障不能破坏已完成的本地记账，未持久化的批次绝不直接发送。
            _warn(f"无法保存待发批次，{len(self.records)} 条记录只保留在本地统计中。")
        self.records = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.flush()
