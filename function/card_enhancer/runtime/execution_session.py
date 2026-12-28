"""独立执行器只读获取FAA设置，并让1P/2P共用本进程的动作队列。"""

from copy import deepcopy
from dataclasses import dataclass
import json
import os
import threading

from function.globals.get_paths import PATHS
from function.scattered.get_channel_name import get_channel_name


def require_auto_unlock(player, enabled, password):
    """强卡超时后必须能自动重新解锁，不能依赖本次登录的手动解锁状态。"""
    if enabled is not True or not isinstance(password, str) or not password.strip():
        raise ValueError(f"请在 FAA「进阶功能 → 二级功能」中启用 {player}P 并填写二级密码。"
                         "强卡启动和超时恢复时需要刷新游戏并自动解锁。")


def check_player_passwords(players, settings):
    """在首个账号开始操作前检查所有选中账号，错误信息不包含凭据。"""
    for player in players:
        key = f"{player}p"
        enabled = settings.get("level_2", {}).get(key, {}).get("active")
        password = settings.get("login_credentials", {}).get("level_2", {}).get(key, {}).get("password")
        require_auto_unlock(player, enabled, password)


@dataclass(frozen=True)
class ExecutionSettings:
    """运行前的一份设置快照；不解密凭据、不迁移或写回FAA配置。"""
    channels: tuple[str, str]
    auto_unlock: tuple[bool, bool]
    settings: dict


def load_execution_settings():
    """只读settings.json中的窗口名称和自动二级密码开关。

    Returns:
        ExecutionSettings: 经FAA函数拼接的两P窗口、对应开关及本次设置快照。

    Raises:
        ValueError: 游戏名、昵称或开关格式不正确，禁止默认为其他玩家窗口。
        OSError: 配置文件无法读取；不生成或覆盖FAA设置。
    """
    config = PATHS.get("enhancer_faa_config", PATHS["config"])
    with open(os.path.join(config, "settings.json"), encoding="utf-8") as file:
        settings = json.load(file)
    if not isinstance(settings, dict):
        raise ValueError("FAA设置必须为JSON对象")
    base = settings.get("base_settings", {})
    level_2 = settings.get("level_2", {})
    if not isinstance(base, dict) or not isinstance(level_2, dict):
        raise ValueError("FAA窗口或自动二级密码设置格式不正确")
    names = (base.get("name_1p", ""), base.get("name_2p", ""))
    game = base.get("game_name")
    if not isinstance(game, str) or not game.strip() or not all(isinstance(name, str) for name in names):
        raise ValueError("FAA窗口设置无效，请检查游戏名及1P/2P昵称")
    player_options = tuple(level_2.get(f"{player}p", {}) for player in (1, 2))
    if any(not isinstance(value, dict) for value in player_options):
        raise ValueError("FAA自动二级密码设置格式不正确")
    switches = tuple(value.get("active", False) for value in player_options)
    if any(type(value) is not bool for value in switches):
        raise ValueError("FAA自动二级密码开关格式不正确")
    return ExecutionSettings(get_channel_name(game, *names), switches, deepcopy(settings))


_QUEUE_LOCK = threading.Lock()
_QUEUE_OWNER = None


class ExecutionSession:
    """本次选中的两P共同持有队列；全部结束才停止，不接管其他FAA任务的队列。"""

    def __init__(self, channels, auto_unlock):
        self.channels = dict(channels)
        self.auto_unlock = dict(auto_unlock)
        if not self.channels or any(player not in (1, 2) for player in self.channels):
            raise ValueError("执行玩家无效")
        if any(not isinstance(channel, str) or not channel.strip() for channel in self.channels.values()):
            raise ValueError("执行窗口名称无效")
        if any(type(self.auto_unlock.get(player)) is not bool for player in self.channels):
            raise ValueError("自动二级密码开关无效")
        if len(set(self.channels.values())) != len(self.channels):
            raise ValueError("1P与2P指向同一窗口，不能同时执行")
        # 与 FAA 主窗口一致，在界面线程创建会话时读取系统 DPI。
        from function.common.get_system_dpi import get_system_dpi

        self.zoom_rate = get_system_dpi() / 96
        if self.zoom_rate <= 0:
            raise ValueError("无法取得有效的系统缩放倍率")
        self.remaining = set(self.channels)
        self.handles = {}
        self.queue = None
        self.error = None

    def acquire(self, player, control):
        """首次进入时检查所有目标窗口、加载一次本地图像并启动一次动作队列。

        Args:
            player: 本次执行的1或2；两个线程必须使用同一会话。
            control: 等待另一P准备队列期间仍允许协作中止。

        Returns:
            tuple[int, int]: 本玩家的360与Flash句柄，刷新后仍须重新获取。

        Raises:
            RuntimeError: 窗口无效、两P句柄相同或其他任务拥有队列；未发送点击。
        """
        global _QUEUE_OWNER
        while not _QUEUE_LOCK.acquire(timeout=.1):
            control.check()
        try:
            control.check()
            if player not in self.remaining:
                raise RuntimeError("该玩家不属于当前执行会话")
            if self.error is not None:
                raise RuntimeError(self.error)
            if self.queue is None:
                try:
                    from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER
                    from function.scattered.gat_handle import faa_get_handle
                    from function.globals import g_resources
                    from function.core.faa import faa_action_interface_jump

                    if _QUEUE_OWNER is not None or T_ACTION_QUEUE_TIMER.isRunning():
                        raise RuntimeError("动作队列已被其他任务使用，强卡器不会接管它")
                    # 双P在任何点击前整体检查，不能让1P已开始消费后才发现2P指向同一窗口。
                    for target, channel in self.channels.items():
                        root, flash = faa_get_handle(channel, "360"), faa_get_handle(channel, "flash")
                        if not root or (not flash and not self.auto_unlock[target]):
                            raise RuntimeError(f"找不到{target}P游戏窗口：{channel}；未发送点击")
                        self.handles[target] = root, flash
                    if len({pair[0] for pair in self.handles.values()}) != len(self.handles):
                        raise RuntimeError("1P与2P指向同一游戏窗口，未发送点击")
                    g_resources.fresh_resource_img()
                    faa_action_interface_jump.RESOURCE_P = g_resources.RESOURCE_P
                    control.check()
                    T_ACTION_QUEUE_TIMER.set_zoom_rate(self.zoom_rate)
                    T_ACTION_QUEUE_TIMER.start()
                    self.queue, _QUEUE_OWNER = T_ACTION_QUEUE_TIMER, self
                except Exception as error:
                    # 准备失败由两P共同停止；另一线程不能在同一轮重新初始化后继续消费。
                    self.error = str(error)
                    raise
            return self.handles[player]
        finally:
            _QUEUE_LOCK.release()

    def finish(self, player):
        """包括准备失败/尚未启动的玩家在内，全部退出后才释放本会话拥有的队列。"""
        global _QUEUE_OWNER
        with _QUEUE_LOCK:
            self.remaining.discard(player)
            if not self.remaining and _QUEUE_OWNER is self:
                try:
                    self.queue.stop()
                finally:
                    _QUEUE_OWNER = None
