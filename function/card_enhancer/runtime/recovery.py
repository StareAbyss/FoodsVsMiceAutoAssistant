"""独立Demo复用FAA的刷新/二级密码能力；不复制登录、密码或合成屋坐标。"""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import threading

from function.globals.get_paths import PATHS
from function.card_enhancer.runtime.models import RuntimeStopped


def build_recovery_faa(channel, report, control, *, player=None, settings=None):
    """首次恢复时创建完整FAA对象，读取已有凭据但不迁移、改写或输出密码。

    Args:
        channel: 已接管的完整窗口名，不能改为配置中的其他窗口。
        report: TEST日志回调，FAA日志仍通过该入口展示。
        control: 当前运行的中止控制。
        player: 可显式指定1P/2P；必须与本次FAA设置快照的窗口一致。
        settings: 可传入本次只读设置快照；None时仍读取本地settings.json。

    Returns:
        FAA: 使用同一窗口及对应1P/2P配置的FAA对象。

    Raises:
        RuntimeStopped: 本地配置/凭据不可用；未调用刷新、密码或消费操作。
    """
    from function.core.faa.faa_mix import FAA
    from function.core.faa import faa_core, faa_action_interface_jump
    from function.core.login_credentials import load_login_credentials
    from function.globals import g_resources
    from function.scattered.get_channel_name import get_channel_name
    import pythoncom

    control.check()
    config = PATHS.get("enhancer_faa_config", PATHS["config"])
    if settings is None:
        with open(os.path.join(config, "settings.json"), encoding="utf-8") as file:
            settings = json.load(file)
    else:
        settings = deepcopy(settings)
    base = settings["base_settings"]
    channels = get_channel_name(base["game_name"], base["name_1p"], base["name_2p"])
    if player is None:
        player = 2 if channel == channels[1] and channel != channels[0] else 1
    elif player not in (1, 2) or channel != channels[player - 1]:
        raise RuntimeStopped("[强卡器] [启动] 玩家与FAA窗口设置不一致，未刷新或输入密码")
    path = Path(os.path.join(config, "login_credentials.json"))
    if not path.is_file():
        raise RuntimeStopped("[强卡测试] [恢复] FAA登录凭据文件不存在，请先在FAA保存登录及二级密码设置")
    # 二级密码解密会通过WMI读取机器码；Qt工作线程没有自动初始化COM，必须成对初始化/释放。
    pythoncom.CoInitialize()
    try:
        settings["login_credentials"] = load_login_credentials(path)
    finally:
        pythoncom.CoUninitialize()
    # UI启动已统一加载资源；这里只同步旧模块的引用，不再次更新或下载原始资源。
    faa_core.RESOURCE_P = faa_action_interface_jump.RESOURCE_P = g_resources.RESOURCE_P
    report(f"[强卡测试] [恢复] 窗口：{channel}；使用FAA {player}P登录及二级密码设置。")
    faa = FAA(channel=channel, player=player, opt=settings)

    def log(text, player=None):
        """复用FAA进度日志，并在已有日志边界检查中止，不强杀刷新线程。"""
        control.check()
        report(f"[强卡测试] [FAA恢复] {text}")

    for name in ("print_debug", "print_info", "print_warning", "print_error"):
        setattr(faa, name, log)
    return faa


_FAA_SIGNAL_LOCK = threading.RLock()


@contextmanager
def faa_log_bridge(report, control):
    """独立进程中将FAA密码提示桥接到TEST日志；退出或失败后恢复原全局信号。

    Args:
        report: TEST运行日志回调；不记录密码值。
        control: 当前运行中止控制，END只停止本次Demo。
    """
    from function.globals import SIGNAL

    def print_message(text, **_kwargs):
        """FAA进度更新仍尊重本次中止，不访问正式主界面。"""
        control.check()
        report(text)

    def dialog(title="", text="", **_kwargs):
        """密码错误只报告原因，不在工作线程创建模态Qt窗口。"""
        report(f"{title}：{text}")

    # FAA密码流程仍使用全局信号。双P必须串行借用、成对恢复，否则失败可能中止另一P。
    while not _FAA_SIGNAL_LOCK.acquire(timeout=.1):
        control.check()
    previous = SIGNAL.PRINT_TO_UI, SIGNAL.DIALOG, SIGNAL.END
    try:
        control.check()
        SIGNAL.PRINT_TO_UI = SimpleNamespace(emit=print_message)
        SIGNAL.DIALOG = SimpleNamespace(emit=dialog)
        SIGNAL.END = SimpleNamespace(emit=control.request_stop)
        yield
    finally:
        SIGNAL.PRINT_TO_UI, SIGNAL.DIALOG, SIGNAL.END = previous
        _FAA_SIGNAL_LOCK.release()
