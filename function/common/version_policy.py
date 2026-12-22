import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from queue import Empty, SimpleQueue
from typing import Callable

import requests
from PyQt6 import QtCore


VERSION_POLICY_URL = "https://raw.githubusercontent.com/StareAbyss/FoodsVsMiceAutoAssistant/main/version_policy.json"
VERSION_POLICY_CACHE = os.path.join("update_cache", "version_policy.json")
VERSION_POLICY_CHECKED_AT = "version_policy_last_checked_at"
CHECK_INTERVAL_SECONDS = 24 * 60 * 60
DOWNLOAD_TIMEOUT_MS = 10_000
MAX_POLICY_BYTES = 4096
RELEASE_VERSION = r"v[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}"
LOCAL_VERSION = re.compile(
    r"v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?:[-+].+)?"
)
RELEASE_DIRECTORY = re.compile(
    rf"FAA-({RELEASE_VERSION}) ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} [0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}})"
)


def version_key(version: str) -> tuple[int, int, int]:
    """只取版本主体的三段数字，构建标记不影响最低版本判断。"""
    match = LOCAL_VERSION.fullmatch(version)
    if not match:
        raise ValueError(f"无法识别 FAA 版本号：{version}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


@dataclass(frozen=True)
class VersionPolicy:
    latest_release_directory: str
    minimum_supported_version: str | None

    @classmethod
    def parse(cls, data: object) -> "VersionPolicy":
        """只接受可显示的正式发行目录和明确的最低正式版本。"""
        if not isinstance(data, dict):
            raise ValueError("版本规则不是 JSON 对象")
        directory = data.get("latest_release_directory")
        match = RELEASE_DIRECTORY.fullmatch(directory) if isinstance(directory, str) else None
        if not match or "minimum_supported_version" not in data:
            raise ValueError("缺少最低版本字段，或发行目录不符合 FAA 发行命名")
        datetime.strptime(match[2], "%Y-%m-%d %H-%M-%S")
        minimum = data["minimum_supported_version"]
        if minimum is not None:
            if not isinstance(minimum, str) or not re.fullmatch(RELEASE_VERSION, minimum):
                raise ValueError("最低版本必须是 v主版本.功能版本.修订版本 或 null")
            if version_key(minimum) > version_key(match[1]):
                raise ValueError("最低版本不能高于发行目录对应的版本")
        return cls(directory, minimum)

    def requires_update(self, version: str) -> bool:
        """最低版本本身仍可运行。"""
        return self.minimum_supported_version is not None and version_key(version) < version_key(
            self.minimum_supported_version
        )


def check_is_recent(checked_at: object, now: int) -> bool:
    """时钟回拨产生的未来时间不能无限延迟检查。"""
    return type(checked_at) is int and checked_at > 0 and 0 <= now - checked_at < CHECK_INTERVAL_SECONDS


def read_policy_cache(path: str, checked_at: int) -> VersionPolicy | None:
    """仅复用最近一次尝试的成功结果；更新尝试失败后不继续沿用旧门槛。"""
    try:
        with open(path, "rb") as file:
            content = file.read(MAX_POLICY_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_POLICY_BYTES:
        raise ValueError("本地版本规则超出大小限制")
    data = json.loads(content)
    if not isinstance(data, dict) or data.get("checked_at") != checked_at:
        return None
    return VersionPolicy.parse(data.get("policy"))


def write_policy_cache(path: str, checked_at: int, policy: VersionPolicy) -> None:
    """只在完整写入后覆盖文件，避免程序退出时留下半份规则。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    content = json.dumps({"checked_at": checked_at, "policy": {
        "latest_release_directory": policy.latest_release_directory,
        "minimum_supported_version": policy.minimum_supported_version,
    }}).encode("utf-8")
    file = QtCore.QSaveFile(path)
    if not file.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(file.errorString())
    if file.write(content) != len(content):
        file.cancelWriting()
        raise OSError(file.errorString())
    if not file.commit():
        raise OSError(file.errorString())


def download_version_policy(
    owner: QtCore.QObject, on_result: Callable[[VersionPolicy | None, str | None], None],
) -> None:
    """后台下载版本规则，主线程在总时限内只接收一次结果。"""
    timeout = DOWNLOAD_TIMEOUT_MS / 1000
    deadline = time.monotonic() + timeout
    results = SimpleQueue()

    def download() -> None:
        """Qt 网络请求在本机启动时曾触发原生崩溃，下载线程只使用 requests。"""
        try:
            with requests.get(VERSION_POLICY_URL, headers={"Cache-Control": "no-cache"},
                              allow_redirects=False, stream=True, timeout=timeout) as response:
                if response.status_code != 200:
                    raise ValueError(f"HTTP {response.status_code}")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=1024):
                    if time.monotonic() >= deadline:
                        return
                    content.extend(chunk)
                    if len(content) > MAX_POLICY_BYTES:
                        raise ValueError("版本规则超出大小限制")
                policy = VersionPolicy.parse(json.loads(content))
        except requests.exceptions.Timeout:
            results.put((None, "下载超过 10 秒"))
        except (requests.exceptions.RequestException, ValueError, RecursionError) as error:
            results.put((None, str(error)))
        else:
            results.put((policy, None))

    timer = QtCore.QTimer(owner)
    timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)

    def poll() -> None:
        """到期即放行，迟到的后台结果不会改变本次的启动状态。"""
        if time.monotonic() >= deadline:
            result = (None, "下载超过 10 秒")
        else:
            try:
                result = results.get_nowait()
            except Empty:
                return
        timer.stop()
        timer.deleteLater()
        on_result(*result)

    timer.timeout.connect(poll)
    threading.Thread(target=download, daemon=True, name="FAA版本规则").start()
    timer.start(20)
