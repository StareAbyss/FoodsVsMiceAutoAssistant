import copy
import datetime
import json
import os
import threading
import time
from uuid import uuid4

from function.core.qmw_task_plan_editor import init_db
from function.core.stage_plan_config import load as load_stage_plan_config, active_plan as get_active_stage_plan
from function.scattered.resize_360_windows import batch_resize_window
from function.scattered.split_task import load_tasks_from_db_and_create_puzzle

from collections import defaultdict
from time import sleep

import requests
from PyQt6.QtCore import *
from requests import RequestException

from function.common.bg_img_match import loop_match_p_in_w, match_p_in_w
from function.common.process_manager import close_software_by_title, get_path_and_sub_titles, \
    close_all_software_by_name, start_software_with_args
from function.common.thread_with_exception import ThreadWithException
from function.common.run_log_context import RunLogRoute, current_log_route, use_log_route
from function.core.analyzer_of_loot_logs import update_dag_graph, find_longest_path_from_dag, ranking_read_data
from function.core.faa.card_limit import normalize_max_card_num
from function.core.faa.faa_mix import FAA
from function.core.faa.tweak_plan import get_tweak_plan_recording
from function.core.faa_extra_readimage import read_and_get_return_information, kill_process
from function.core_battle.card_manager import CardManager
from function.extension.extension_core import ExecuteThread
from function.globals import EXTRA, SIGNAL, g_resources
from function.globals.g_resources import RESOURCE_P
from function.globals.get_paths import PATHS
from function.globals.log import CUS_LOGGER
from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER
from function.scattered.create_drops_image import create_drops_image
from function.scattered.gat_handle import faa_get_handle
from function.scattered.get_task_sequence_list import get_task_sequence_list
from function.scattered.guild_manager import GuildManager
from function.scattered.loots_and_chest_data_save_and_post import loots_and_chests_detail_to_json, \
    loots_and_chests_data_post_to_sever, loots_and_chests_statistics_to_json


def _valid_battle_players(player) -> bool:
    """校验战斗的玩家列表，双人列表的顺序表示房主。"""
    return (
        isinstance(player, list)
        and all(type(pid) is int for pid in player)
        and player in ([1], [2], [1, 2], [2, 1])
    )


def _requires_two_battle_players(stage_id, *, is_cu=False) -> bool:
    """判断自动进关的玩法是否要求双人；自建房的地图编号不决定组队人数。"""
    return not is_cu and isinstance(stage_id, str) and stage_id.startswith("MT-2-")


def _has_two_battle_players(faa_dict: dict) -> bool:
    """判断本次运行是否有两个不同的账号窗口可用。"""
    return 1 in faa_dict and 2 in faa_dict and faa_dict[1].channel != faa_dict[2].channel


class ThreadTodo(QThread):
    """编排任务；业务动作正常完成或跳过返回 None，登录失败返回原因并逐层结束当前流程。"""
    signal_start_todo_2_battle = pyqtSignal(dict)
    signal_todo_lock = pyqtSignal(bool)
    signal_task_failed = pyqtSignal(str)

    signal_card_enhancer_event = pyqtSignal(object)

    def __init__(self, faa_dict, opt, todo_id, running_task_sequence_uuid=None, *, temporary_tasks=None,
                 enhancer_players=None, enhancer_save_images=False, enhancer_snapshot=None):
        """
        :param faa_dict:
        :param opt:
        :param running_todo_plan_index:
        :param todo_id: id == 1 默认 id==2 处理双单人多线程
        :param running_task_sequence_uuid: 如果提供，则运行指定的任务序列UUID而不是方案
        """
        super().__init__()

        # 用于暂停恢复
        self.mutex = QMutex()
        self.condition = QWaitCondition()
        self.is_paused = False

        # 功能需要
        self.faa_dict: dict[int, FAA] = faa_dict
        self.opt = copy.deepcopy(opt)  # 深拷贝 在作战中如果进行更改, 不会生效

        self.task_sequence_uuid = running_task_sequence_uuid
        self.temporary_tasks = copy.deepcopy(temporary_tasks)
        self.enhancer_players = enhancer_players
        self.enhancer_save_images = enhancer_save_images
        self.enhancer_snapshot = copy.deepcopy(enhancer_snapshot)
        self._enhancer_lock = threading.Lock()
        self._enhancer_control = None
        self._enhancer_stop_requested = False
        self._stop_after_enhancer = False

        self.battle_check_interval = 1  # 战斗线程中, 进行一次战斗结束和卡片状态检测的间隔, 其他动作的间隔与该时间成比例

        # 用于防止缺乏钥匙/次数时无限重复某些关卡, key: (player: int, quest_text: str), value: int
        self.auto_food_try_count_dict = {}

        # 多线程管理
        self.thread_1p: ThreadWithException | None = None
        self.thread_2p: ThreadWithException | None = None
        self.thread_card_manager: CardManager | None = None

        # 多人双Todo线程相关
        self.my_lock = False  # 多人单线程的互锁, 需要彼此完成方可解除对方的锁
        self.todo_id = todo_id
        self.log_run_id = uuid4().hex
        self.extra_opt = None  # 用来给双单人多线程的2P传递参数

        # 高级战斗 - 截图"进程"
        self.process = None

        # 公会管理器相关模块
        self.guild_manager = GuildManager()

        # 读取 米苏物流 url 到全局变量
        if self.faa_dict[1].player == 1:
            EXTRA.MISU_LOGISTICS = self.opt["advanced_settings"]["misu_logistics_link"]

    def stop(self):

        # 强卡可能已经提交消费，必须先确认结果，再允许停止动作队列。
        with self._enhancer_lock:
            control = self._enhancer_control
            self._enhancer_stop_requested = True
            if control is not None:
                control.request_stop()
        if control is not None:
            self.wait()

        # Q thread 线程 stop方法需要自己手写
        # python 默认线程 可用stop线程

        if self.thread_1p is not None:
            self.thread_1p.stop()
            # self.thread_1p.join()  # <- 执念: 罪魁祸首在此 深渊: 并没有问题!
            self.msleep(10)
            self.thread_1p = None  # 清除调用

        if self.thread_2p is not None:
            self.thread_2p.stop()
            # self.thread_2p.join()  # <- 执念: 罪魁祸首在此 深渊: 并没有问题!
            self.msleep(10)
            self.thread_2p = None  # 清除调用

        # 杀死识图进程
        if self.process is not None:
            # 使用危险方法强制杀死, 该方法可能导致内存泄漏或其他不知名问题
            # 这似乎是个多进程, 真的有terminate和join方法吗.... @执念
            self.process.terminate()
            self.process.join()
            self.msleep(10)

        if self.thread_card_manager is not None:
            # QThread, 基于事件循环的多线程编程, 使用exit和wait. 非常安全的退出!
            self.thread_card_manager.stop()
            self.thread_card_manager = None  # 清除调用
            self.msleep(10)

        # 释放战斗锁与无脑停止录制
        if self.faa_dict:
            for faa in self.faa_dict.values():
                if faa:
                    if faa.battle_lock.locked():
                        faa.battle_lock.release()
                    faa.stop_battle_recording()

        # 非安全退出超长的run方法. 该方法可能导致内存泄漏或其他不知名问题
        self.terminate()
        # 等待线程确实中断 QThread
        self.wait()
        # 删除对象 防止泄露
        self.deleteLater()

    def request_card_enhancer_stop(self):
        """停止当前强化事项，由序列线程完成核验和退出。"""
        with self._enhancer_lock:
            if self._enhancer_control is not None:
                self._enhancer_control.request_stop()
            elif self.temporary_tasks is not None:
                self._stop_after_enhancer = True

    def pause(self):
        """暂停"""
        self.mutex.lock()
        self.is_paused = True
        self.mutex.unlock()

    def resume(self):
        """恢复暂停"""
        self.mutex.lock()
        self.is_paused = False
        self.condition.wakeAll()
        self.mutex.unlock()

    """
    非脚本操作的业务代码
    """

    def check_player(self, title, player=None):
        # 默认值
        if player is None:
            player = [1, 2]
        # 如果只有一个角色
        if 2 not in self.faa_dict or self.faa_dict[1].channel == self.faa_dict[2].channel:
            if len(player) > 1:
                CUS_LOGGER.warning(f"[{title}] 您仅注册了一个角色却选择了双人选项, 已自动修正为1P单人")
            player = [1]
        return player

    @staticmethod
    def model_start_print(text):
        # 在函数执行前发送的信号
        SIGNAL.PRINT_TO_UI.emit(text=f"[{text}] Link Start!", color_level=1)

    @staticmethod
    def model_end_print(text):
        SIGNAL.PRINT_TO_UI.emit(text=f"[{text}] Completed!", color_level=1)

    def change_lock(self, my_bool):
        self.my_lock = my_bool

    def remove_outdated_log_images(self):

        now = datetime.datetime.now()

        CUS_LOGGER.info(f"正在清理过期的的log图片...")
        time1 = int(self.opt["log_settings"]["log_other_settings"])
        if time1 >= 0:
            expiration_period = datetime.timedelta(days=time1)
            deleted_files_count = 0

            directory_path = os.path.join(PATHS["logs"], 'loots_image')
            for filename in os.listdir(directory_path):
                file_path = os.path.join(directory_path, filename)
                file_mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(file_path))

                if now - file_mod_time > expiration_period and filename.lower().endswith('.png'):
                    os.remove(file_path)
                    deleted_files_count += 1

            directory_path = os.path.join(PATHS["logs"], 'chests_image')
            for filename in os.listdir(directory_path):
                file_path = os.path.join(directory_path, filename)
                file_mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(file_path))

                if now - file_mod_time > expiration_period and filename.lower().endswith('.png'):
                    os.remove(file_path)
                    deleted_files_count += 1

            SIGNAL.PRINT_TO_UI.emit(f"[日志清理] 清理过期战斗日志 - 图片{deleted_files_count}张.")
        else:
            SIGNAL.PRINT_TO_UI.emit(f"[日志清理] 战斗日志清理未激活, 请注意文件堆积.")

        CUS_LOGGER.info("正在清理过期的高级战斗log...")

        time2 = int(self.opt["log_settings"]["log_senior_settings"])
        if time2 >= 0:
            expiration_period = datetime.timedelta(days=time2)
            deleted_files_count = 0

            directory_path = os.path.join(PATHS["logs"], 'yolo_output', 'images')
            for filename in os.listdir(directory_path):
                file_path = os.path.join(directory_path, filename)
                file_mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(file_path))

                if now - file_mod_time > expiration_period and filename.lower().endswith('.png'):
                    os.remove(file_path)
                    deleted_files_count += 1

            directory_path = os.path.join(PATHS["logs"], 'yolo_output', 'labels')
            for filename in os.listdir(directory_path):
                file_path = os.path.join(directory_path, filename)
                file_mod_time = datetime.datetime.fromtimestamp(os.path.getmtime(file_path))

                if now - file_mod_time > expiration_period and filename.lower().endswith('.png'):
                    os.remove(file_path)
                    deleted_files_count += 1

            SIGNAL.PRINT_TO_UI.emit(f"[日志清理] 清理过期高级战斗log - 文件{deleted_files_count}份.")
        else:
            SIGNAL.PRINT_TO_UI.emit(f"[日志清理] 高级战斗日志清理未激活, 请注意文件堆积.")

    """
    业务代码 - 战斗以外
    """

    def batch_delete_items(self, player: list = None) -> str | None:
        """
        批量删除物品
        :param player: [1] [2] [1,2]
        :return:
        """
        title_text = "删除物品"
        self.model_start_print(text=title_text)

        # 默认值 单人判定 错误值
        player = list(self.check_player(title=title_text, player=player or None))
        if player not in [[1, 2], [1], [2]]:
            raise ValueError(f"batch_delete_items -  player not in [[1,2],[1],[2]], your value {player}.")

        # 根据配置是否激活，取交集，判空
        for cur_player in [1, 2]:
            if not self.opt["level_2"][f"{cur_player}p"]["active"]:
                if cur_player in player:
                    player.remove(cur_player)
        if not player:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 压根没有设定二级功能参数呢... 跳过!", color_level=2)
            self.model_end_print(text=title_text)
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 已启用，目标:{player}P", color_level=2)

        def run_delete(cur_player):
            """只在当前玩家的二级密码验证成功后删除物品。"""
            password = self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
            faa = self.faa_dict[cur_player]
            if faa.input_level_2_password(password=password):
                faa.delete_items()
                return True
            return False

        self.thread_1p = ThreadWithException(
            target=run_delete,
            name="1P Thread - DeleteItems",
            kwargs={"cur_player": 1})
        self.thread_2p = ThreadWithException(
            target=run_delete,
            name="2P Thread - DeleteItems",
            kwargs={"cur_player": 2})
        # 只操作启用二级功能的玩家，避免未启用的账号触发背包整理。
        threads = {1: self.thread_1p, 2: self.thread_2p}
        for cur_player in player:
            threads[cur_player].start()
        for cur_player in player:
            threads[cur_player].join()
        if any(threads[cur_player].return_value is not True for cur_player in player):
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 即将刷新游戏以清除二级输入的状态...", color_level=2)
        if error_message := self.batch_reload_game(player=player):
            return error_message

        self.model_end_print(text=title_text)
        return

    def batch_dark_crystal(self, player: list = None) -> str | None:
        """
        批量兑换暗晶
        :param player: [1] [2] [1,2]
        :return:
        """
        title_text = "兑换暗晶"
        self.model_start_print(text=title_text)

        # 默认值 单人判定 错误值
        player = list(self.check_player(title=title_text, player=player or None))
        if player not in [[1, 2], [1], [2]]:
            raise ValueError(f"batch_dark_crystal -  player not in [[1,2],[1],[2]], your value {player}.")

        # 根据配置是否激活，取交集，判空
        for cur_player in [1, 2]:
            if not self.opt["level_2"][f"{cur_player}p"]["active"]:
                if cur_player in player:
                    player.remove(cur_player)
        if not player:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 压根没有设定二级功能参数呢... 跳过!", color_level=2)
            self.model_end_print(text=title_text)
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 已启用，目标:{player}P", color_level=2)

        def run_get_dark_crystal(cur_player):
            """只在当前玩家的二级密码验证成功后兑换暗晶。"""
            password = self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
            faa = self.faa_dict[cur_player]
            if faa.input_level_2_password(password=password):
                faa.get_dark_crystal()
                return True
            return False

        self.thread_1p = ThreadWithException(
            target=run_get_dark_crystal,
            name="1P Thread - GetDarkCrystal",
            kwargs={"cur_player": 1})
        self.thread_2p = ThreadWithException(
            target=run_get_dark_crystal,
            name="2P Thread - GetDarkCrystal",
            kwargs={"cur_player": 2})
        # 只操作启用二级功能的玩家，避免未启用的账号触发背包整理。
        threads = {1: self.thread_1p, 2: self.thread_2p}
        for cur_player in player:
            threads[cur_player].start()
        for cur_player in player:
            threads[cur_player].join()
        if any(threads[cur_player].return_value is not True for cur_player in player):
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 即将刷新游戏以清除二级输入的状态...", color_level=2)
        if error_message := self.batch_reload_game(player=player):
            return error_message

        self.model_end_print(text=title_text)
        return

    def batch_buy_magic_tower_times(self, player: list = None, buy_times: int = 1) -> str | None:
        """批量输入二级密码、购买单人魔塔次数，并刷新游戏。"""

        title_text = "魔塔买次数"
        self.model_start_print(text=title_text)

        player = list(self.check_player(title=title_text, player=player))
        if player not in [[1, 2], [1], [2]]:
            raise ValueError(
                f"batch_buy_magic_tower_times - player not in [[1,2],[1],[2]], your value {player}."
            )

        # 仅保留已配置二级密码功能的玩家。
        player = [
            cur_player
            for cur_player in player
            if self.opt["level_2"][f"{cur_player}p"]["active"]
        ]
        if not player:
            SIGNAL.PRINT_TO_UI.emit(
                text=f"[{title_text}] 压根没有设定二级功能参数呢... 跳过!",
                color_level=2,
            )
            self.model_end_print(text=title_text)
            return

        SIGNAL.PRINT_TO_UI.emit(
            text=f"[{title_text}] 已启用，目标:{player}P，购买至第{buy_times}档",
            color_level=2,
        )

        password_results = {}

        def run_input_password(cur_player):
            password = self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
            password_results[cur_player] = self.faa_dict[cur_player].input_level_2_password(password=password)

        # 第一阶段：为所有目标玩家并行输入二级密码。
        password_threads = {}
        for cur_player in player:
            thread = ThreadWithException(
                target=run_input_password,
                name=f"{cur_player}P Thread - InputLevel2PasswordForMagicTower",
                kwargs={"cur_player": cur_player},
            )
            password_threads[cur_player] = thread
            if cur_player == 1:
                self.thread_1p = thread
            else:
                self.thread_2p = thread
            thread.start()
        for thread in password_threads.values():
            thread.join()

        ready_players = [cur_player for cur_player in player if password_results.get(cur_player)]
        failed_players = [cur_player for cur_player in player if cur_player not in ready_players]
        if failed_players:
            SIGNAL.PRINT_TO_UI.emit(
                text=f"[{title_text}] {failed_players}P输入二级密码失败，跳过对应角色",
                color_level=2,
            )

        # 第二阶段：仅让二级密码输入成功的玩家并行执行购买。
        purchase_threads = {}
        for cur_player in ready_players:
            thread = ThreadWithException(
                target=self.faa_dict[cur_player].buy_magic_tower_times,
                name=f"{cur_player}P Thread - BuyMagicTowerTimes",
                kwargs={"buy_times": buy_times},
            )
            purchase_threads[cur_player] = thread
            if cur_player == 1:
                self.thread_1p = thread
            else:
                self.thread_2p = thread
            thread.start()
        for thread in purchase_threads.values():
            thread.join()

        # 不论购买是否成功，都刷新所有尝试过二级密码的角色以清除状态。
        SIGNAL.PRINT_TO_UI.emit(
            text=f"[{title_text}] 即将刷新游戏以清除二级输入的状态...",
            color_level=2,
        )
        if error_message := self.batch_reload_game(player=player):
            return error_message

        self.model_end_print(text=title_text)
        return

    def batch_disenchant_gem(self, player: list = None) -> str | None:
        """
        批量分解宝石
        :param player: [1] [2] [1,2]
        :return:
        """
        title_text = "分解宝石"
        self.model_start_print(text=title_text)

        # 默认值 单人判定 错误值
        player = list(self.check_player(title=title_text, player=player or None))
        if player not in [[1, 2], [1], [2]]:
            raise ValueError(f"batch_disenchant_gem -  player not in [[1,2],[1],[2]], your value {player}.")

        # 根据配置是否激活，取交集，判空
        for cur_player in [1, 2]:
            if not self.opt["level_2"][f"{cur_player}p"]["active"]:
                if cur_player in player:
                    player.remove(cur_player)
        if not player:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 压根没有设定二级功能参数呢... 跳过!", color_level=2)
            self.model_end_print(text=title_text)
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 已启用，目标:{player}P", color_level=2)

        def run_gdisenchant_geml(cur_player):
            """只在当前玩家的二级密码验证成功后分解宝石。"""
            password = self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
            faa = self.faa_dict[cur_player]
            if faa.input_level_2_password(password=password):
                faa.disenchant_gem()
                return True
            return False

        self.thread_1p = ThreadWithException(
            target=run_gdisenchant_geml,
            name="1P Thread - DisenchantGem",
            kwargs={"cur_player": 1})
        self.thread_2p = ThreadWithException(
            target=run_gdisenchant_geml,
            name="2P Thread - DisenchantGem",
            kwargs={"cur_player": 2})
        # 只操作启用二级功能的玩家，避免未启用的账号触发背包整理。
        threads = {1: self.thread_1p, 2: self.thread_2p}
        for cur_player in player:
            threads[cur_player].start()
        for cur_player in player:
            threads[cur_player].join()
        if any(threads[cur_player].return_value is not True for cur_player in player):
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] 即将刷新游戏以清除二级输入的状态...", color_level=2)
        if error_message := self.batch_reload_game(player=player):
            return error_message

        self.model_end_print(text=title_text)
        return

    def batch_reload_game(self, player: list = None) -> str | None:
        """
        并行刷新目标角色，将登录失败原因汇总返回。

        Args:
            player: 目标玩家编号列表，省略时操作所有已注册角色。

        Returns:
            成功返回 None；失败返回包含玩家编号的原因，由任务入口统一提示。
        """

        player = self.check_player(title="刷新游戏", player=player)

        SIGNAL.PRINT_TO_UI.emit("刷新游戏, 开始", color_level=2)

        if self.opt["login_settings"]["fresh_resize_360_windows"]:
            # 获取窗口名称
            batch_resize_window(
                game_name=self.opt["base_settings"]["game_name"],
                name_1p=self.opt["base_settings"]["name_1p"],
                name_2p=self.opt["base_settings"]["name_2p"] if 2 in self.faa_dict else None,
                platform=self.opt["login_settings"]["platform"],
            )

        # 创建进程 -> 开始进程 -> 阻塞主进程
        if 1 in player:
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[1].reload_game,
                name="1P Thread - Reload",
                kwargs={})
        if 2 in player:
            self.thread_2p = ThreadWithException(
                target=self.faa_dict[2].reload_game,
                name="2P Thread - Reload",
                kwargs={})

        if 1 in player:
            self.thread_1p.start()
        if 2 in player:
            time.sleep(1)
            self.thread_2p.start()

        if 1 in player:
            self.thread_1p.join()
        if 2 in player:
            self.thread_2p.join()

        failed_players = []
        for player_id in player:
            thread = self.thread_1p if player_id == 1 else self.thread_2p
            if thread.return_value is None:
                # 异常或中断不会返回登录结果；异常堆栈由公用线程报告，此处只阻止继续调度。
                return f"{player_id}P登录流程已中断，未获得有效结果，详见日志。"
            success, reason = thread.return_value
            if success:
                continue
            failed_players.append(f"{player_id}P：{reason or '未能确认游戏主页'}")
        if failed_players:
            return "登录失败，已中断任务。\n" + "\n".join(failed_players)

        SIGNAL.PRINT_TO_UI.emit("刷新游戏, 完成", color_level=2)

    def batch_click_final_refresh_btn(self):

        SIGNAL.PRINT_TO_UI.emit("退回登录界面, 开始", color_level=1)

        for action in ("click_return_btn", "click_refresh_btn"):
            threads = {}
            for player, faa in self.faa_dict.items():
                thread = ThreadWithException(
                    target=getattr(faa, action), name=f"{player}P Thread - {action}", kwargs={})
                setattr(self, f"thread_{player}p", thread)
                threads[player] = thread
            for thread in threads.values():
                thread.start()
            for thread in threads.values():
                thread.join()

        SIGNAL.PRINT_TO_UI.emit("退回登录界面, 完成", color_level=1)

    def batch_get_warm_gift(self, player):
        """领取温馨礼包"""

        title_text = "领取温馨礼包"
        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        def send_request(pid, url):
            try:
                r = requests.get(url, timeout=10)  # 设置超时
                r.raise_for_status()  # 如果响应状态不是200，将抛出HTTPError异常
                message = r.json()['msg']
                SIGNAL.PRINT_TO_UI.emit(
                    text=f'[{pid}P] 领取温馨礼包情况:' + message,
                    color_level=2)
            except RequestException as e:
                # 网络问题、超时、服务器无响应
                SIGNAL.PRINT_TO_UI.emit(
                    text=f'[{pid}P] 领取温馨礼包情况: 失败, 欢乐互娱的服务器炸了, {e}',
                    color_level=2)

        for pid in player:

            if not self.opt["get_warm_gift"][f'{pid}p']["active"]:
                SIGNAL.PRINT_TO_UI.emit(f"[{pid}P] 未激活领取温馨礼包", color_level=2)
                continue

            openid = self.opt["get_warm_gift"][f'{pid}p']["link"]
            if openid == "":
                continue

            url = 'http://meishi.wechat.123u.com/meishi/gift?openid=' + openid

            # 创建进程 -> 开始进程 -> 阻塞主进程
            self.thread_1p = ThreadWithException(
                target=send_request,
                name=f"{pid}P Thread - GetWarmGift",
                kwargs={"pid": pid, "url": url}
            )

            self.thread_1p.start()
            self.thread_1p.join()

        self.model_end_print(text=title_text)

    def batch_top_up_money(self, player) -> str | None:
        """日氪"""

        title_text = "日氪"
        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        player_active = [pid for pid in player if self.opt["advanced_settings"].get(f"top_up_money_{pid}p")]
        if not player_active:
            return

        if EXTRA.ETHICAL_MODE:
            SIGNAL.PRINT_TO_UI.emit(
                f'经FAA伦理核心审查, 日氪模块违反"能量限流"协议, 已被临时性抑制以符合最高伦理标准.', color_level=2)
            return

        SIGNAL.PRINT_TO_UI.emit(
            f'FAA伦理核心已强制卸除, 日氪模块已通过授权, 即将激活并进入运行状态.', color_level=2)

        for pid in player_active:
            SIGNAL.PRINT_TO_UI.emit(f'[{pid}P] 日氪1元开始, 该功能执行较慢, 防止卡顿...', color_level=2)

            # 创建进程 -> 开始进程 -> 阻塞主进程
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[pid].sign_top_up_money,
                name=f"{pid}P Thread - TopUpMoney",
                kwargs={})
            self.thread_1p.start()
            self.thread_1p.join()

            money_result = self.thread_1p.get_return_value()
            if money_result is None:
                return f"{pid}P日氪流程已中断，未获得有效结果。"
            result_message, login_error = money_result
            if login_error:
                return f"{pid}P：{login_error}"
            SIGNAL.PRINT_TO_UI.emit(f'[{pid}P] 日氪1元结束, 结果: {result_message}', color_level=2)

        self.model_end_print(text=title_text)

    def batch_sign_in(self, player: list = None) -> str | None:
        """批量完成常规签到，再为已配置二级密码的角色盖章。"""

        title_text = "每日签到"

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        SIGNAL.PRINT_TO_UI.emit(
            f"开始双线程执行 - VIP签到 / 每日签到 / 美食活动 / 塔罗 / 法老 / 会长发任务 / 营地领钥匙 / 月卡礼包")

        # 创建进程

        if 1 in player:
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[1].sign_in,
                name="1P Thread - SignIn",
                kwargs={})
            self.thread_1p.start()

        if 2 in player:
            self.thread_2p = ThreadWithException(
                target=self.faa_dict[2].sign_in,
                name="2P Thread - SignIn",
                kwargs={})
            self.thread_2p.start()

        if 1 in player:
            self.thread_1p.join()
        if 2 in player:
            self.thread_2p.join()

        stamp_players = [
            cur_player for cur_player in player
            if self.opt["level_2"][f"{cur_player}p"]["active"]
            and self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
        ]
        if not stamp_players:
            SIGNAL.PRINT_TO_UI.emit(
                text="[签到] [盖章] 未设置二级密码，跳过盖章",
                color_level=2,
            )
            self.model_end_print(text=title_text)
            return

        def run_batch(target_players, action, stage_name):
            """让目标角色并行完成盖章流程的当前阶段。"""
            threads = {}
            for cur_player in target_players:
                thread = ThreadWithException(
                    target=action,
                    name=f"{cur_player}P Thread - {stage_name}",
                    kwargs={"cur_player": cur_player},
                )
                threads[cur_player] = thread
                if cur_player == 1:
                    self.thread_1p = thread
                else:
                    self.thread_2p = thread
                thread.start()
            for thread in threads.values():
                thread.join()
            return {cur_player: thread.return_value for cur_player, thread in threads.items()}

        def input_password(cur_player):
            """从当前任务配置读取该角色二级密码并输入。"""
            password = self.opt["login_credentials"]["level_2"][f"{cur_player}p"]["password"]
            return self.faa_dict[cur_player].input_level_2_password(password=password)

        def stamp(cur_player):
            """在已输入二级密码的角色窗口执行盖章。"""
            return self.faa_dict[cur_player].stamp_check_in()

        # 先全部输入二级密码，避免一名角色提前开始打卡并抢占另一名角色的焦点。
        password_results = run_batch(stamp_players, input_password, "InputLevel2PasswordForStamp")
        ready_players = [cur_player for cur_player in stamp_players if password_results[cur_player] is True]
        if ready_players:
            run_batch(ready_players, stamp, "StampCheckIn")
        for cur_player in stamp_players:
            if cur_player not in ready_players:
                SIGNAL.PRINT_TO_UI.emit(
                    text=f"[签到] [盖章] {cur_player}P输入二级密码失败，跳过盖章",
                    color_level=2,
                )

        # 只刷新尝试过输入二级密码的角色，清除本次输入留下的登录状态。
        if error_message := self.batch_reload_game(player=stamp_players):
            return error_message
        self.model_end_print(text=title_text)

    def batch_fed_and_watered(self, player: list = None) -> str | None:

        title_text = "浇水 施肥 摘果"

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        def water_one(faa: FAA) -> str:
            """将正常完成的 None 转为空字符串，保留线程无结果的 None 供调度识别中断。"""
            return faa.fed_and_watered() or ""

        for pid in player:
            # 创建进程 -> 开始进程 -> 阻塞主进程
            self.thread_1p = ThreadWithException(
                target=water_one,
                name=f"{pid}P Thread - FedAndWatered",
                kwargs={"faa": self.faa_dict[pid]})
            self.thread_1p.start()
            self.thread_1p.join()

            if self.thread_1p.return_value is None:
                return f"{pid}P浇水施肥流程已中断，未获得有效结果，详见日志。"
            if error_message := self.thread_1p.return_value:
                return f"{pid}P：{error_message}"

        self.model_end_print(text=title_text)

    def batch_scan_guild_info(self, player: 1 = int):

        title_text = "扫描公会"

        if not (player == 1 or player == 2):
            return

        def action(faa: FAA):
            # 进入公会页面 + 扫描 + 退出公会页面
            faa.action_bottom_menu(mode="公会")
            self.guild_manager.scan(handle=faa.handle, handle_360=faa.handle_360)
            faa.action_exit(mode="普通红叉")

        self.model_start_print(text=title_text)

        pid = player
        faa: FAA = self.faa_dict[pid]

        # 创建进程 -> 开始进程 -> 阻塞主进程
        self.thread_1p = ThreadWithException(
            target=action,
            name=f"{pid}P Thread - ScanGuildInfo",
            kwargs={"faa": faa})
        self.thread_1p.start()
        self.thread_1p.join()

        # 完成扫描 触发信号刷新数据
        SIGNAL.GUILD_MANAGER_FRESH.emit()

        self.model_end_print(text=title_text)

    def batch_receive_all_quest_rewards(self, player: list = None, quests: list = None):
        """
        :param player: 默认[1,2] 可选: [1] [2] [1,2] [2,1]
        :param quests: list 可包含内容: "普通任务" "公会任务" "情侣任务" "悬赏任务" "美食大赛" "大富翁" "营地任务" "魔塔"
        :return:
        """

        title_text = "领取奖励"

        player = self.check_player(title=title_text, player=player)

        if quests is None:
            quests = ["普通任务"]

        self.model_start_print(text=title_text)

        for mode in quests:

            # 创建进程 -> 开始进程 -> 阻塞主进程
            if 1 in player:
                self.thread_1p = ThreadWithException(
                    target=self.faa_dict[1].action_receive_quest_rewards,
                    name=f"1P Thread - ReceiveQuest - {mode}",
                    kwargs={
                        "mode": mode
                    })
                self.thread_1p.start()

            if 1 in player and 2 in player:
                sleep(0.333)

            if 2 in player:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[2].action_receive_quest_rewards,
                    name=f"2P Thread - ReceiveQuest - {mode}",
                    kwargs={
                        "mode": mode
                    })
                self.thread_2p.start()

            if 1 in player:
                self.thread_1p.join()
            if 2 in player:
                self.thread_2p.join()

        self.model_end_print(text=title_text)

    def batch_scan_all_task(self, player: list = None, quests: list = None) -> str | None:
        """
        :param player: 默认[1,2] 可选: [1] [2] [1,2] [2,1]
        :param quests: list 可包含内容: "扫描 刷关"
        :return:
        """

        title_text = "扫描任务"

        player = self.check_player(title=title_text, player=player)
        # 获取数据库连接
        db_conn = init_db(os.path.join(PATHS["db"], 'tasks.db'))
        # 创建拼图
        load_tasks_from_db_and_create_puzzle(db_conn)
        # 关闭连接
        db_conn.close()
        if quests is None:
            quests = ["扫描"]

        self.model_start_print(text=title_text)

        for mode in quests:

            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] [{mode}] 开始...")

            # 创建进程 -> 开始进程 -> 阻塞主进程
            if 1 in player:
                self.thread_1p = ThreadWithException(
                    target=self.faa_dict[1].action_scan_task_type,
                    name=f"1P Thread - ScanTask - {mode}",
                    kwargs={
                        "mode": mode
                    })
                self.thread_1p.start()

            if 1 in player and 2 in player:
                sleep(0.333)
            # 必须异步，不然会乱
            if 1 in player:
                pack1p = self.thread_1p.get_return_value()
                if pack1p:
                    if error_message := self.battle_1_n_n(quest_list=pack1p[0], task_names=pack1p[1]):
                        return error_message
            if 2 in player:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[2].action_scan_task_type,
                    name=f"2P Thread - ScanTask - {mode}",
                    kwargs={
                        "mode": mode
                    })
                self.thread_2p.start()

            if 2 in player:
                pack2p = self.thread_2p.get_return_value()
                if pack2p:
                    if error_message := self.battle_1_n_n(quest_list=pack2p[0], task_names=pack2p[1]):
                        return error_message

            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] [{mode}] 完成")

        self.model_end_print(text=title_text)

    def batch_use_bag_consumables(self, player: list = None, open_thirteen_spice: bool = False):

        title_text = "使用绑定消耗品"

        def use_and_report(player_id):
            """每位玩家用完后立即播报已确认的消耗量。"""
            used = self.faa_dict[player_id].use_bag_consumables(
                open_thirteen_spice=open_thirteen_spice)
            total = sum(used.values())
            SIGNAL.PRINT_TO_UI.emit(text=f"[{title_text}] [{player_id}P] 本次运行总计使用了{total}个物品")

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        # 创建进程 -> 开始进程 -> 阻塞主进程
        if 1 in player:
            self.thread_1p = ThreadWithException(
                target=use_and_report,
                name="1P Thread - UseItems",
                kwargs={"player_id": 1})
            self.thread_1p.start()

        if 1 in player and 2 in player:
            sleep(0.333)

        if 2 in player:
            self.thread_2p = ThreadWithException(
                target=use_and_report,
                name="2P Thread - UseItems",
                kwargs={"player_id": 2})
            self.thread_2p.start()

        if 1 in player:
            self.thread_1p.join()
        if 2 in player:
            self.thread_2p.join()

        self.model_end_print(text=title_text)

    def batch_world_boss_sweep(self, player: list[int]) -> None:
        """逐个角色完成巅峰对决扫荡，并报告已确认的次数。"""
        title = "巅峰对决扫荡"
        self.model_start_print(text=title)
        for player_id in self.check_player(title=title, player=player):
            count = self.faa_dict[player_id].action_world_boss_sweep()
            if count is None:
                detail = "未确认扫荡结果，请在游戏中查看"
            elif count == -1:
                detail = "当前为休赛季，跳过本次扫荡"
            elif count == 0:
                detail = "当前无可扫荡次数，请检查今日挑战积分、剩余次数和扫荡券"
            else:
                detail = f"已扫荡 {count} 次"
            SIGNAL.PRINT_TO_UI.emit(text=f"[{title}] [{player_id}P] {detail}")
        self.model_end_print(text=title)

    def batch_use_items_double_card(self, player: list = None, max_times: int = 1, multiplier: int = 2):

        title_text = f"使用{multiplier}倍爆率卡"

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)

        # 创建进程 -> 开始进程 -> 阻塞主进程
        if 1 in player:
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[1].use_items_double_card,
                name="1P Thread - UseItems - DoubleCard",
                kwargs={"max_times": max_times, "multiplier": multiplier})
            self.thread_1p.start()

        if 2 in player and 1 in player:
            sleep(0.333)

        if 2 in player:
            self.thread_2p = ThreadWithException(
                target=self.faa_dict[2].use_items_double_card,
                name="2P Thread - UseItems - DoubleCard",
                kwargs={"max_times": max_times, "multiplier": multiplier})
            self.thread_2p.start()

        if 1 in player:
            self.thread_1p.join()
        if 2 in player:
            self.thread_2p.join()

        self.model_end_print(text=title_text)

    def batch_loop_cross_server(self, player: list = None, deck: int = 1, name: str = "威望") -> str | None:

        title_text = "无限跨服刷" + name

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)
        if name == "威望":
            # 创建进程 -> 开始进程 -> 阻塞主进程
            if 1 in player:
                self.thread_1p = ThreadWithException(
                    target=self.faa_dict[1].loop_cross_server,
                    name="1P Thread - LoopCS",
                    kwargs={"deck": deck})
                self.thread_1p.start()

            if 2 in player and 1 in player:
                sleep(0.333)

            if 2 in player:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[2].loop_cross_server,
                    name="2P Thread - LoopCS",
                    kwargs={"deck": deck})
                self.thread_2p.start()

            threads = {pid: self.thread_1p if pid == 1 else self.thread_2p for pid in player}
            # 跨服循环正常情况下不会返回；任一角色退出后立即上报，不能等另一个无限循环结束。
            while all(thread.is_alive() for thread in threads.values()):
                time.sleep(0.1)
            failed_players = []
            for pid, thread in threads.items():
                if not thread.is_alive():
                    thread.join()
                    failed_players.append(f"{pid}P：{thread.return_value or '跨服远征流程已中断，详见日志。'}")
            return "\n".join(failed_players)
        else:
            quest_list = [
                {
                    "stage_id": "CS-4-6",
                    "max_times": 600,
                    "need_key": False,
                    "player": player,
                    "global_plan_active": True,
                    "deck": 0,
                    "battle_plan_1p": None,
                    "battle_plan_2p": None,
                    "dict_exit": {
                        "other_time_player_a": [],
                        "other_time_player_b": [],
                        "last_time_player_a": ["竞技岛"],
                        "last_time_player_b": ["竞技岛"]},
                    "is_cu": False
                }]
            if error_message := self.battle_1_n_n(quest_list=quest_list, extra_title=title_text):
                return error_message

    """
    业务代码 - 战斗相关
    """

    def invite(self, player_a, player_b):
        """
        号1邀请号2到房间 需要在同一个区
        :return: bool 是否最终找到了图片
        """

        faa_a = self.faa_dict[player_a]
        faa_b = self.faa_dict[player_b]

        find = loop_match_p_in_w(
            source_handle=faa_a.handle,
            source_root_handle=faa_a.handle_360,
            source_range=[796, 413, 950, 485],
            template=RESOURCE_P["common"]["战斗"]["战斗前_开始按钮.png"],
            after_sleep=0.3,
            click=False,
            match_failed_check=3.0)
        if not find:
            CUS_LOGGER.warning("邀请阶段, 进入房间后, 3s找不到开始游戏! 土豆服务器问题, 创建房间可能失败!")
            return False

        if not faa_a.stage_info["id"].split("-")[0] == "GD":

            # 点击[房间ui-邀请按钮]
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa_a.handle, x=410, y=546)
            time.sleep(0.5)

            # 点击[房间ui-邀请ui-好友按钮]
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa_a.handle, x=535, y=130)
            time.sleep(0.5)

            # 直接邀请
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa_a.handle, x=601, y=157)
            time.sleep(0.5)

            # p2接受邀请
            find = loop_match_p_in_w(
                source_handle=faa_b.handle,
                source_root_handle=faa_a.handle_360,
                source_range=[0, 0, 950, 600],
                template=RESOURCE_P["common"]["战斗"]["战斗前_接受邀请.png"],
                after_sleep=2.0,
                match_failed_check=2.0,
                click=True,
            )

            if not find:
                CUS_LOGGER.warning("2s没能组队? 土豆服务器问题, 尝试解决ing...")
                return False

            # p1关闭邀请窗口
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa_a.handle, x=590, y=491)
            time.sleep(1)

        return True

    def goto_stage_and_invite(self, stage_id, mt_wb_first_time, player_a, player_b) -> tuple[bool, str | None]:
        """
        :param stage_id:
        :param mt_wb_first_time: 世界boss或魔塔关卡, 第一次进入房间.
        :param player_a: 房主pid
        :param player_b: 队友pid
        :return: 是否成功邀请，以及登录失败原因；正常邀请失败的原因为 None。
        """

        is_cs = "CS" in stage_id
        is_mt = "MT" in stage_id

        faa_a = self.faa_dict[player_a]
        faa_b = self.faa_dict[player_b]

        for try_round in [1, 2, 3]:
            for try_count in [1, 2, 3]:

                if not is_mt:
                    # 非魔塔进入
                    faa_a.action_goto_stage()
                    faa_b.action_goto_stage()
                else:
                    # 魔塔进入
                    faa_a.action_goto_stage(mt_wb_first_time=mt_wb_first_time)
                    if mt_wb_first_time:
                        faa_b.action_goto_stage(mt_wb_first_time=mt_wb_first_time)

                if is_cs:
                    # 跨服副本，自带特殊邀请规则，直接退出
                    return True, None

                invite_success = self.invite(player_a=player_a, player_b=player_b)
                if invite_success:
                    SIGNAL.PRINT_TO_UI.emit(text="[单本轮战] 邀请成功")
                    # 邀请成功 返回退出
                    return True, None

                mt_wb_first_time = True

                SIGNAL.PRINT_TO_UI.emit(
                    text=f"[单本轮战] 邀请失败... 建房失败 or 服务器抽风, 回到竞技岛重试, 尝试({try_count}/3)")

                faa_a.action_exit(mode="竞技岛")
                faa_b.action_exit(mode="竞技岛")

            SIGNAL.PRINT_TO_UI.emit(text=f"[单本轮战] 多次邀请失败, 刷新后继续重试, 刷新({try_round}/3)")
            if error_message := self.batch_reload_game():
                return False, error_message

        return False, None

    def battle(self, player_a, player_b, change_card=True):
        """
        从进入房间到回到房间的流程
        :param player_a: 玩家A
        :param player_b: 玩家B
        :param change_card: 是否需要选择卡组
        :return:
            int id 用于判定战斗是 成功 或某种原因的失败 1-成功 2-服务器卡顿,需要重来 3-玩家设置的次数不足,跳过;
            dict 包含player_a和player_b的[战利品]和[宝箱]识别到的情况; 内容为聚合数量后的 dict。 如果识别异常, 返回值为两个None
            int 战斗消耗时间(秒);
        """

        is_group = self.faa_dict[player_a].is_group
        result_id = 0
        result_drop_by_list = {}  # {pid:{"loots":["item",...],"chest":["item",...]},...}
        result_drop_by_dict = {}  # {pid:{"loots":{"item":count,...},"chest":{"item":count,...}},...}
        result_spend_time = 0
        tweak_meta = self.faa_dict[player_a].battle_plan_tweak["meta_data"]
        senior_setting = tweak_meta.get("senior_setting", False)

        # 录屏开关、时间显示和录制窗口属于同一项战斗能力；战斗流程只消费
        # 微调方案 0.3 聚合结构的规范化结果。
        recording, seetime, recording_player = get_tweak_plan_recording(
            self.faa_dict[player_a].battle_plan_tweak
        )

        """检测是否成功进入房间"""
        if result_id == 0:

            # 创建并开始线程
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[player_a].check_create_room_success,
                name="{}P Thread - 战前准备".format(player_a),
                kwargs={})
            self.thread_1p.start()
            if is_group:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[player_b].check_create_room_success,
                    name="{}P Thread - 战前准备".format(player_b),
                    kwargs={})
                self.thread_2p.start()

            # 阻塞进程让进程执行完再继续本循环函数
            self.thread_1p.join()
            if is_group:
                self.thread_2p.join()

            # 获取返回值
            result_id = max(result_id, self.thread_1p.get_return_value())
            if is_group:
                result_id = max(result_id, self.thread_2p.get_return_value())

        CUS_LOGGER.info("[战斗主流程] 检测是否成功进入房间 已完成")

        """修改卡组"""
        if result_id == 0:

            if change_card:

                # 创建并开始线程
                self.thread_1p = ThreadWithException(
                    target=self.faa_dict[player_a].battle_preparation_change_deck,
                    name="{}P Thread - 修改卡组".format(player_a),
                    kwargs={})
                self.thread_1p.start()
                if is_group:
                    self.thread_2p = ThreadWithException(
                        target=self.faa_dict[player_b].battle_preparation_change_deck,
                        name="{}P Thread - 修改卡组".format(player_b),
                        kwargs={})
                    self.thread_2p.start()

                # 阻塞进程让进程执行完再继续本循环函数
                self.thread_1p.join()
                if is_group:
                    self.thread_2p.join()

                # 获取返回值 不允许失败
                if not self.thread_1p.get_return_value():
                    result_id = 3
                    SIGNAL.PRINT_TO_UI.emit(text=f"{player_a}P选卡失败! 请检查你的卡片是否满足战斗方案条件?")
                if is_group:
                    if not self.thread_2p.get_return_value():
                        result_id = 3
                        SIGNAL.PRINT_TO_UI.emit(text=f"{player_b}P选卡失败! 请检查你的卡片是否满足战斗方案条件?")

        CUS_LOGGER.info("[战斗主流程] 修改卡组 已完成")

        """不同时开始战斗, 并检测是否成功进入游戏"""
        if result_id == 0:

            # 创建并开始线程 注意 玩家B 是非房主 需要先开始
            if is_group:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[player_b].start_and_ensure_entry,
                    name="{}P Thread - 进入游戏".format(player_b),
                    kwargs={})
                self.thread_2p.start()
                # A 一定要后开始!!!
                time.sleep(2)

            self.thread_1p = ThreadWithException(
                target=self.faa_dict[player_a].start_and_ensure_entry,
                name="{}P Thread - 进入游戏".format(player_a),
                kwargs={})
            self.thread_1p.start()

            # 阻塞进程让进程执行完再继续本循环函数
            self.thread_1p.join()
            if is_group:
                self.thread_2p.join()

            # 获取返回值
            result_id = max(result_id, self.thread_1p.get_return_value())
            if is_group:
                result_id = max(result_id, self.thread_2p.get_return_value())

        CUS_LOGGER.info("[战斗主流程] 开始战斗 已完成")
        # 记录准确开始时间 如果加载时间少于0.3s 会造成等额的误差!
        start_time = time.time()

        """根据设定, 进行加速"""
        if result_id == 0:

            # 创建并开始线程
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[player_a].accelerate,
                name="{}P Thread - 进入游戏".format(player_a),
                kwargs={}
            )
            if is_group:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[player_b].accelerate,
                    name="{}P Thread - 进入游戏".format(player_b),
                    kwargs={}
                )

            self.thread_1p.start()
            if is_group:
                self.thread_2p.start()

            # 阻塞进程让进程执行完再继续本循环函数
            self.thread_1p.join()
            if is_group:
                self.thread_2p.join()

            # 获取返回值
            result_id = max(result_id, self.thread_1p.get_return_value())
            if is_group:
                result_id = max(result_id, self.thread_2p.get_return_value())

        CUS_LOGGER.info("[战斗主流程] 加速游戏 已完成")

        """多线程进行战斗 此处1p-ap 2p-bp 战斗部分没有返回值"""

        if result_id == 0:

            # 初始化多线程
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[player_a].battle_a_round_init_battle_plan,
                name="{}P Thread - Battle".format(player_a),
                kwargs={})
            self.thread_1p.start()

            if is_group:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[player_b].battle_a_round_init_battle_plan,
                    name="{}P Thread - Battle".format(player_b),
                    kwargs={})
                self.thread_2p.start()

            # 阻塞进程让进程执行完再继续本循环函数
            self.thread_1p.join()
            if is_group:
                self.thread_2p.join()

            if self.opt["senior_settings"]["auto_senior_settings"]:
                if senior_setting:  # 双重开关，当全局的启用了，对应的关卡也要启用
                    self.process, queue_todo = read_and_get_return_information(
                        self.faa_dict[player_a],
                        self.opt["senior_settings"]["senior_log_state"],
                        self.opt["senior_settings"]["gpu_settings"],
                        self.opt["senior_settings"]["interval"]
                    )
                else:
                    CUS_LOGGER.debug("警告：全局设置启用了高级战斗，但对应关卡未开启高级战斗")
                    queue_todo = None
                    self.process = None

            else:
                queue_todo = None
                self.process = None

            # 初始化放卡管理器
            self.thread_card_manager = CardManager(
                todo=self,
                faa_a=self.faa_dict[player_a],
                faa_b=self.faa_dict[player_b] if player_b else None,
                solve_queue=queue_todo,
                check_interval=self.battle_check_interval,
                senior_callback_interval=self.opt["senior_settings"]["interval"],
                start_time=start_time
            )
            if recording:
                if recording_player == 1:
                    self.faa_dict[player_a].start_battle_recording(seetime)
                else:
                    self.faa_dict[player_b].start_battle_recording(seetime)
                CUS_LOGGER.info(f"录制已启动: {self.faa_dict[1].player}P 战斗")
            self.thread_card_manager.start()
            self.exec()
            if recording:
                if recording_player == 1:
                    self.faa_dict[player_a].stop_battle_recording()
                else:
                    self.faa_dict[player_b].stop_battle_recording()
                CUS_LOGGER.info(f"录制已停止: {self.faa_dict[1].player}P 战斗")

            # 此处的重新变为None是为了让中止todo实例时时该属性仍存在
            self.thread_card_manager = None

            if self.opt["senior_settings"]["auto_senior_settings"]:
                if senior_setting:
                    kill_process(self.process)
                    self.process = None

            CUS_LOGGER.debug('thread_card_manager 退出事件循环并完成销毁线程')

            result_spend_time = time.time() - start_time

        CUS_LOGGER.info("[战斗主流程] 战斗循环 已完成")

        """多线程进行战利品和宝箱检查 此处1p-ap 2p-bp"""

        if result_id == 0:

            # 初始化多线程
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[player_a].perform_action_capture_match_for_loots_and_chests,
                name="{}P Thread - Battle - Screen".format(player_a),
                kwargs={})
            if is_group:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[player_b].perform_action_capture_match_for_loots_and_chests,
                    name="{}P Thread - Battle - Screen".format(player_b),
                    kwargs={})

            # 开始多线程
            self.thread_1p.start()
            if is_group:
                self.thread_2p.start()

            # 阻塞进程让进程执行完再继续本循环函数
            self.thread_1p.join()
            if is_group:
                self.thread_2p.join()

            result = self.thread_1p.get_return_value()
            result_id = max(result_id, result[0])
            if result[1]:
                result_drop_by_list[player_a] = result[1]  # 可能是None 或 dict 故判空

            if is_group:
                result = self.thread_2p.get_return_value()
                result_id = max(result_id, result[0])
                if result[1]:
                    result_drop_by_list[player_b] = result[1]  # 可能是None 或 dict 故判空

            """数据基础校验, 构建有向无环图, 完成高级校验, 并酌情发送至服务器和更新至Ranking"""
            # result_drop_by_list = {
            #   1:{"loots":["物品"...],"chests":["物品"...]} //数据 可能不存在 None
            #   2:{"loots":["物品"...],"chests":["物品"...]} //数据 可能不存在 None或不组队
            #   }
            update_dag_success_at_least_once = False

            for p_id, player_data in result_drop_by_list.items():

                title = f"[{p_id}P] [战利品识别]"

                # 两种战利品的数据
                loots_list = player_data["loots"]  # list[str,...]
                chests_list = player_data["chests"]  # list[str,...]

                # 默认表示识别异常
                result_drop_by_dict[p_id] = {"loots": None, "chests": None}

                def check_data_validity(data):
                    """确定同一个物品名总是相邻出现, 但香料和四叶草无视改规则"""

                    # 创建一个字典来记录每个值最后出现的位置
                    last_seen = {}

                    # 白名单, 不参与连续出现校验
                    # 识别失败也应当连续出现(三岛道具和其他临时道具优先级总最高, 会扎堆)
                    white_list = [
                        '5级四叶草', '4级四叶草', '3级四叶草', '2级四叶草', '1级四叶草',
                        '天使香料', '精灵香料', '魔幻香料', '皇室香料', '极品香料', '秘制香料', '上等香料', '天然香料'
                    ]

                    for index, item_name in enumerate(data):

                        # 如果物品在白名单, 不记录
                        if item_name in white_list:
                            continue

                        # 如果当前物品之前已经出现过, 且间隔 > 1 视为无效数据
                        if item_name in last_seen:
                            if index - last_seen[item_name] > 1:
                                return False

                        # 更新当前物品的最后出现位置
                        last_seen[item_name] = index

                    return True

                # 确定同一个物品名总是相邻出现
                if not check_data_validity(loots_list):
                    text = f"{title} [基础校验] 失败! 同一个物品在连续出现若干次后, 再次出现! 为截图有误!"
                    CUS_LOGGER.warning(text)
                    continue

                # 所有物品都是 识别失败
                if all(item == "识别失败" for item in loots_list):
                    text = f"{title} [基础校验] 失败! 识别失败过多! 为截图有误!"
                    CUS_LOGGER.warning(text)
                    continue

                def drop_list_to_dict(drop_list):
                    """
                    将列表转换为计数字典, 按照物品首次出现顺序,
                    """
                    drop_dict = defaultdict(int)
                    for item in drop_list:
                        drop_dict[item] += 1
                    return dict(drop_dict)

                loots_dict = drop_list_to_dict(loots_list)
                chests_dict = drop_list_to_dict(chests_list)

                # 使用战利品计数list, 更新item_dag_graph文件, 不包含识别失败
                best_match_items_success = [
                    item for item in copy.deepcopy(list(loots_dict.keys())) if item != "识别失败"]

                # 更新 item_dag_graph 文件
                update_dag_result = update_dag_graph(item_list_new=best_match_items_success)

                # 更新成功, 记录两个号中是否有至少一个号更新成功
                update_dag_success_at_least_once = update_dag_success_at_least_once or update_dag_result

                if not update_dag_result:
                    text = f"{title} [有向无环图] [更新] 失败! 本次数据无法构筑 DAG，存在环. 可能是截图卡住了. 放弃记录和上传"
                    CUS_LOGGER.warning(text)
                    continue

                CUS_LOGGER.info(f"{title} [有向无环图] [更新] 成功! 成功构筑 DAG.")

                """
                至此所有校验通过!
                """

                result_drop_by_dict[p_id] = {"loots": loots_dict, "chests": chests_dict}

                # 保存详细数据到json
                loots_and_chests_statistics_to_json(
                    faa=self.faa_dict[p_id],
                    loots_dict=loots_dict,
                    chests_dict=chests_dict)
                CUS_LOGGER.info(f"{title} [保存日志] [详细数据] 成功保存!")
                try:
                    # 保存汇总统计数据到json
                    detail_data = loots_and_chests_detail_to_json(
                        faa=self.faa_dict[p_id],
                        loots_dict=loots_dict,
                        chests_dict=chests_dict)
                    CUS_LOGGER.info(f"{title} [保存日志] [统计数据] 成功保存!")
                    CUS_LOGGER.debug(f"{title} [保存日志] [统计数据] 数据: {detail_data}")
                    # 发送到服务器
                    upload_result = loots_and_chests_data_post_to_sever(
                        detail_data=detail_data,
                        url=EXTRA.MISU_LOGISTICS)
                    if upload_result:
                        CUS_LOGGER.info(f"{title} [保存日志] [统计数据] 成功发送一条数据到米苏物流!")
                    else:
                        CUS_LOGGER.warning(f"{title} [保存日志] [统计数据] 超时! 可能是米苏物流服务器炸了...")
                except Exception as e:
                    CUS_LOGGER.warning(f"{title} [保存日志] [统计数据] 保存失败! 错误: {e}")

            if not update_dag_success_at_least_once:
                CUS_LOGGER.warning(
                    f"[战利品识别] [有向无环图] item_ranking_dag_graph.json 更新失败! 本次战斗未获得任何有效数据!")
            else:
                # 如果成功更新了 item_dag_graph.json, 更新ranking, 成功返回更新后的 ranking 失败返回None
                ranking_new = find_longest_path_from_dag()
                if ranking_new:
                    CUS_LOGGER.debug(
                        f"[战利品识别] [有向无环图] item_ranking_dag_graph.json 已成功更新")
                else:
                    CUS_LOGGER.error(
                        f"[战利品识别] [有向无环图] item_ranking_dag_graph.json 更新失败, "
                        f" 文件被删除 或 因程序错误成环! 请联系开发者!")

        CUS_LOGGER.info("[战斗主流程] 多线程进行战利品和宝箱检查 已完成")

        """分开进行战后检查"""
        if result_id == 0:
            result_id = self.faa_dict[player_a].battle_a_round_warp_up()
            if is_group:
                result_id = self.faa_dict[player_b].battle_a_round_warp_up()

        CUS_LOGGER.info("[战斗主流程] 战后检查完成 battle 函数执行结束")

        return result_id, result_drop_by_dict, result_spend_time

    def n_battle_customize_battle_error_print(self, success_battle_time) -> str | None:
        # 结束提示文本
        SIGNAL.PRINT_TO_UI.emit(
            text=f"[单本轮战] 第{success_battle_time}次, 出现未知异常! 刷新后卡死, 以防止更多问题, 出现此问题可上报作者")
        if error_message := self.batch_reload_game():
            return error_message
        sleep(60 * 60 * 24)

    def battle_1_1_n(
        self,
        stage_id: str,
        player: list[int],
        need_key: bool,
        max_times: int,
        dict_exit: dict,
        global_plan_active: bool,
        deck: int,
        battle_plan_1p: str,
        battle_plan_2p: str,
        quest_card: str | None,
        ban_card_list: list | None,
        max_card_num: int | None,
        extra_title: str,
        vase_num: int | None = None,
        battle_plan_tweak: str | None = None,
        is_cu: bool = False,
    ) -> str | None:
        """
        核心詹欧函数
        1轮次 1关卡 n次数
        副本外 -> (副本内战斗 * n次) -> 副本外
        player: [1], [2], [1,2], [2,1] 分别代表 1P单人 2P单人 1P队长 2P队长
        """

        """参数预处理"""
        title = f"[单本轮战] {extra_title}" if extra_title else f"[单本轮战] "

        if not _valid_battle_players(player):
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}{stage_id} 玩家配置无效（{player!r}），跳过")
            return None

        requires_two = _requires_two_battle_players(stage_id, is_cu=is_cu)
        if 2 not in self.faa_dict:
            player = [1]
        elif requires_two and len(player) == 1 and _has_two_battle_players(self.faa_dict):
            # 先补齐参战账号，再交给统一的房主规则确定顺序。
            player = [1, 2]

        # 判断是不是组队
        is_group = len(player) > 1

        SIGNAL.PRINT_TO_UI.emit(text=f"{title}{stage_id} {max_times}次 开始", color_level=5)

        """
        根据特定的关卡信息, 对任务参数进行调整
        """
        if is_group and ("MT-1" in stage_id or "MT-3" in stage_id or "WB" in stage_id):
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到组队进行单人关卡, 强制应用: 仅1P单人")
            player = [1]
            is_group = False

        if "MT-1" in stage_id:
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到魔塔单人, 强制应用: 特殊关卡退出策略, 不使用钥匙")
            dict_exit = {"other_time_player_a": [], "other_time_player_b": [],
                         "last_time_player_a": ["普通红叉"], "last_time_player_b": []}
            need_key = False

        if "MT-2" in stage_id:
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到魔塔双人, 强制应用: 特殊关卡退出策略, 战斗≤5次, 不使用钥匙")
            dict_exit = {"other_time_player_a": [], "other_time_player_b": ["回到上一级"],
                         "last_time_player_a": ["普通红叉"], "last_time_player_b": ["回到上一级"]}
            need_key = False
            if max_times > 5:
                max_times = 5

        if "MT-3" in stage_id:
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到魔塔密室, 强制应用: 特殊关卡退出策略, 战斗1次, 不使用钥匙")
            dict_exit = {
                "other_time_player_a": [],
                "other_time_player_b": [],
                "last_time_player_a": ["普通红叉"],
                "last_time_player_b": ["普通红叉"]}
            need_key = False
            max_times = 1

        if "NO-3" in stage_id:
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到火山遗迹, 强制应用: 战斗≤7次")
            if max_times > 7:
                max_times = 7

        if "WA" in stage_id:
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到勇士关卡, 强制应用: 特殊关卡退出策略")
            # 需要额外点掉勇士关卡的界面
            dict_exit = {
                "other_time_player_a": [],
                "other_time_player_b": [],
                "last_time_player_a": ["竞技岛", "普通红叉"],
                "last_time_player_b": ["竞技岛"]}

        if is_group and ("CS" in stage_id) and (not is_cu):
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到多人跨服, 强制应用: 1P房主")
            player = [1, 2]

        if is_group and ("CS" not in stage_id) and (not is_cu):
            SIGNAL.PRINT_TO_UI.emit(text=f"{title}检测到多人常规关卡, 强制应用: 2P房主")
            # 邀请固定点击好友首项，需由仅添加1P好友的2P创建房间。
            player = [2, 1]

        # 处理多人信息 (这些信息只影响函数内, 所以不判断是否组队)
        pid_a = player[0]  # 房主 创建房间者
        pid_b = (1 if pid_a == 2 else 2) if is_group else None
        faa_a = self.faa_dict[pid_a]
        faa_b = self.faa_dict[pid_b] if pid_b else None

        # 默认不跳过, 必须由全局关卡方案设定此值为 True
        skip = False

        def load_g_plan(
            skip_: bool,
            deck_: int,
            battle_plan_1p_: str,
            battle_plan_2p_: str,
            battle_plan_tweak_: str | None,
            stage_id_: str | None = None,
        ) -> tuple[bool, int, str, str | None, str | None]:
            """决定本次战斗实际使用的方案组合，并记录其来源。"""
            plan_source_log = ""

            if stage_id_ is None:
                stage_id_ = faa_a.stage_info["b_id"]

            if global_plan_active:
                # 获取 g_plan：config/stage_plan.json 的活跃方案（load 内含老格式迁移）
                stage_plan_data = load_stage_plan_config(write_back=True)
                stage_plan = get_active_stage_plan(stage_plan_data)
                plan_source_log = f"活跃总表「{stage_plan.get('name', '默认')}」"

                g_plan = stage_plan.get(stage_id_, None)
                plan_source_log += " - 关卡明确定义" if g_plan else " - 未定义, 使用 global"

                if not g_plan:
                    # 2.1.0-beta.2+ 包含全局方案的情况
                    g_plan = stage_plan.get("global", None)

                if not g_plan:
                    # 2.1.0-beta.1- 不包含全局方案的情况
                    plan_source_log += " - 总表无 global, 使用内置默认方案"
                    g_plan = {
                        "skip": False,
                        "deck": 0,
                        "battle_plan": [
                            "00000000-0000-0000-0000-000000000000",
                            "00000000-0000-0000-0000-000000000001"]}

                # 2.2.2- 不包含 tweak_plan 的情况
                if not g_plan.get("tweak_plan", None):
                    g_plan["tweak_plan"] = None

                # 加载 g_plan
                skip_ = g_plan["skip"]
                deck_ = g_plan["deck"]
                if g_plan.get("tweak_plan", None):
                    battle_plan_tweak_ = g_plan["tweak_plan"]

                if is_group:
                    # 双人组队
                    battle_plan_1p_ = g_plan["battle_plan"][0]
                    battle_plan_2p_ = g_plan["battle_plan"][1]
                else:
                    if "WB" in stage_id or "MT-1" in stage_id or "MT-3" in stage_id:
                        # 世界Boss关卡 魔塔单人和密室 完全单人关卡, 使用 1P 和 2P各自的 方案
                        battle_plan_1p_ = g_plan["battle_plan"][0]
                        battle_plan_2p_ = g_plan["battle_plan"][1]
                    else:
                        # 可组队关卡, 但设置了仅单人作战
                        battle_plan_1p_ = g_plan["battle_plan"][0]
                        battle_plan_2p_ = g_plan["battle_plan"][1]
            else:
                plan_source_log = "外部传入(任务/主配置)"

            # "f0a6a87f-abcc-11f0-9b77-f4c88a4ed544"是大赛专用花瓶方案
            if vase_num:
                if vase_num == 1:
                    battle_plan_1p_ = "f0a6a87f-abcc-11f0-9b77-f4c88a4ed544"
                    battle_plan_tweak_ = "00000000-0000-0000-0000-000000000003"
                    plan_source_log += " - 花瓶方案覆盖(1P)"
                elif vase_num == 2:
                    battle_plan_2p_ = "f0a6a87f-abcc-11f0-9b77-f4c88a4ed544"
                    battle_plan_tweak_ = "00000000-0000-0000-0000-000000000003"
                    plan_source_log += " - 花瓶方案覆盖(2P)"

            battle_plan_a_ = battle_plan_1p_ if pid_a == 1 else battle_plan_2p_
            battle_plan_b_ = (battle_plan_1p_ if pid_b == 1 else battle_plan_2p_) if is_group else None

            CUS_LOGGER.info(
                f"{title}[{stage_id_}] 战斗方案来源: {plan_source_log}; "
                f"卡组: {deck_}, 1P: {battle_plan_a_}, 2P: {battle_plan_b_}, 微调: {battle_plan_tweak_}"
            )
            return skip_, deck_, battle_plan_a_, battle_plan_b_, battle_plan_tweak_

        # 如果没有传入 battle_plan_tweak, 则设置为默认方案
        if not battle_plan_tweak:
            battle_plan_tweak = "00000000-0000-0000-0000-000000000000"
        # 加载全局关卡方案
        skip, deck, battle_plan_a, battle_plan_b, battle_plan_tweak = load_g_plan(
            skip_=skip,
            deck_=deck,
            battle_plan_1p_=battle_plan_1p,
            battle_plan_2p_=battle_plan_2p,
            battle_plan_tweak_=battle_plan_tweak,
            stage_id_=stage_id
        )

        def check_skip() -> bool:
            """
            检查各种条件 例如
            人物等级 / 次数 / 时间条件 是否充足
            """

            if skip:
                SIGNAL.PRINT_TO_UI.emit(text=f"{title} 根据全局关卡设置, 跳过")
                return False

            # 关卡名称正确性校验

            if not faa_a.check_stage_id_is_true():
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}[{pid_a}P] 关卡名称错误, 跳过")
                return False

            if requires_two and (not is_group or not _has_two_battle_players(self.faa_dict)):
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}{stage_id} 需要两个不同的账号窗口，已跳过")
                return False

            # 关卡激活校验

            if not faa_a.check_stage_is_active():
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}[{pid_a}P] 关卡未激活, 跳过")
                return False

            # 关卡等级校验

            if not faa_a.check_level():
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}[{pid_a}P] 等级不足, 跳过")
                return False

            if is_group:
                if not faa_b.check_level():
                    SIGNAL.PRINT_TO_UI.emit(text=f"{title}[{pid_b}P] 等级不足, 跳过")
                    return False

            # FAA内关卡的设置参数完整性校验

            if max_times < 1:
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}{stage_id} 设置次数不足, 跳过")
                return False

            if battle_plan_a not in g_resources.RESOURCE_B.keys():
                SIGNAL.PRINT_TO_UI.emit(
                    text=f"{title}[房主] 无法通过UUID{battle_plan_a}找到战斗方案! 您使用的全局方案&关卡方案已被删除. 请重新设置!")
                return False

            if is_group:
                if battle_plan_b not in g_resources.RESOURCE_B.keys():
                    SIGNAL.PRINT_TO_UI.emit(
                        text=f"{title}[队友] 无法通过UUID{battle_plan_b}找到战斗方案! 您使用的全局方案&关卡方案已被删除. 请重新设置!")
                    return False

            if battle_plan_tweak not in g_resources.RESOURCE_T.keys():
                SIGNAL.PRINT_TO_UI.emit(
                    text=f"{title}无法通过UUID{battle_plan_tweak}找到战斗微调方案! 您使用的微调关卡方案已被删除. 请重新设置!")
                return False

            return True

        def goto_stage(need_goto_stage, need_change_card):
            """
            :param need_goto_stage:
            :param need_change_card:
            :return: 是否进入关卡、是否换卡、是否重新进入关卡，以及登录失败原因。
            """
            # 自建房 直接返回
            if is_cu:
                return True, need_change_card, need_goto_stage, None

            # 非自建房
            if ("MT" in stage_id) and (not is_group):
                # 魔塔 单人前往副本
                faa_a.action_goto_stage(mt_wb_first_time=need_goto_stage)  # 第一次使用 mt_wb_first_time, 之后则不用
                return True, True, False, None

            if ("MT" in stage_id) and is_group:
                # 多人前往副本
                invite_success, error_message = self.goto_stage_and_invite(
                    stage_id=stage_id, mt_wb_first_time=need_goto_stage, player_a=pid_a, player_b=pid_b)
                return invite_success, True, False, error_message

            if "WB" in stage_id:
                entered = faa_a.action_goto_stage(mt_wb_first_time=need_goto_stage)
                return entered is not False, True, False, None

            # 非魔塔
            if need_goto_stage and (not is_group):
                # 常规 单人前往副本
                faa_a.action_goto_stage()
                return True, need_change_card, False, None

            if need_goto_stage and is_group:
                # 常规 多人前往副本
                invite_success, error_message = self.goto_stage_and_invite(
                    stage_id=stage_id, mt_wb_first_time=False, player_a=pid_a, player_b=pid_b)
                return invite_success, need_change_card, False, error_message

            if not need_goto_stage:
                return True, need_change_card, need_goto_stage, None

        def multi_round_battle():

            # 声明: 这些函数来自外部作用域, 以便进行修改
            nonlocal skip, deck, battle_plan_a, battle_plan_b, battle_plan_tweak

            # 标记是否需要进入副本
            need_goto_stage = True
            need_change_card = True

            result_list = []  # 记录成功场次的战斗结果记录
            last_one_battle_config_str = ""

            # 轮次作战
            for battle_count in range(1, max_times + 1):

                # 战斗开始前提示信息
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}第{battle_count}次, 开始")

                # 前往关卡, 尝试根据某些特征查找 战斗时的子关卡
                # 修正 faa类 内部的 stage info 的 b_id 参数;
                goto_stage_and_invite_success, need_change_card, need_goto_stage, error_message = goto_stage(
                    need_goto_stage=need_goto_stage, need_change_card=need_change_card)
                if error_message:
                    return [], error_message

                if not goto_stage_and_invite_success:
                    if stage_id.startswith("WB-"):
                        SIGNAL.PRINT_TO_UI.emit(text=f"[巅峰对决] [{pid_a}P] 当前为休赛季，跳过本次巅峰对决战斗。")
                        break
                    SIGNAL.PRINT_TO_UI.emit(
                        text=f"{title}第{battle_count}次, 邀请过程中多次失败,刷新次数达到上限, 跳过本次单本连战")
                    if error_message := self.batch_reload_game(player=player):
                        return [], error_message
                    break

                # 再次加载全局关卡方案 修正了b_id后会使用不同的配置
                skip, deck, battle_plan_a, battle_plan_b, battle_plan_tweak = load_g_plan(
                    skip_=skip,
                    deck_=deck,
                    battle_plan_1p_=battle_plan_1p,
                    battle_plan_2p_=battle_plan_2p,
                    battle_plan_tweak_=battle_plan_tweak,
                    stage_id_=None,
                )

                if faa_a.stage_info["b_id"] != stage_id:
                    SIGNAL.PRINT_TO_UI.emit(
                        text=f"{title}第{battle_count}次, 进入关卡时检测到子关卡, 使用{faa_a.stage_info["b_id"]}作为关卡ID")

                # 根据卡组编号(0-6), 转化为游戏内操作时选择的卡组编号(1-6)和是否激活启动带卡策略
                auto_carry_card = deck == 0
                battle_deck_a = battle_deck_b = 6 if auto_carry_card else deck
                if auto_carry_card:
                    advanced_settings = self.opt["advanced_settings"]
                    if advanced_settings["cus_auto_carry_card_active"]:
                        # 独立战斗调试入口可能直接读取尚未由主窗口迁移的旧配置。
                        legacy_deck = advanced_settings.get("cus_auto_carry_card_value", 6)
                        battle_deck_a = advanced_settings.get(f"cus_auto_carry_card_value_{pid_a}p", legacy_deck)
                        if is_group:
                            battle_deck_b = advanced_settings.get(f"cus_auto_carry_card_value_{pid_b}p", legacy_deck)

                # 将战斗方案加载至FAA
                faa_a.set_battle_plan(
                    deck=battle_deck_a,
                    auto_carry_card=auto_carry_card,
                    battle_plan_uuid=battle_plan_a,
                    battle_plan_tweak_uuid=battle_plan_tweak)
                if is_group:
                    faa_b.set_battle_plan(
                        deck=battle_deck_b,
                        auto_carry_card=auto_carry_card,
                        battle_plan_uuid=battle_plan_b,
                        battle_plan_tweak_uuid=battle_plan_tweak)

                # 每次战斗方案发生变化后, 打印一次当前使用配置
                if last_one_battle_config_str != f"{[skip, deck, battle_plan_a, battle_plan_b, battle_plan_tweak]}":
                    last_one_battle_config_str = f"{[skip, deck, battle_plan_a, battle_plan_b, battle_plan_tweak]}"

                    # 方案变化的时候刷新一次
                    text_for_print = (
                        f"{title}将使用以下配置："
                        f"【卡组: {"自动带卡" if auto_carry_card else battle_deck_a}】"
                    )

                    player_for_print = {(1,): "1P单人", (2,): '2P单人', (1, 2): '1P房主', (2, 1): '2P房主'}[
                        tuple(player)]
                    text_for_print += f"【玩家-{player_for_print}】"

                    if player == [1] or player == [2]:
                        player_a_plan_name = EXTRA.BATTLE_PLAN_UUID_TO_PATH[battle_plan_a].split("\\")[-1].split(".")[0]
                        text_for_print += f"【{player[0]}P方案-{player_a_plan_name}】"
                    else:
                        player_a_plan_name = EXTRA.BATTLE_PLAN_UUID_TO_PATH[battle_plan_a].split("\\")[-1].split(".")[0]
                        player_b_plan_name = EXTRA.BATTLE_PLAN_UUID_TO_PATH[battle_plan_b].split("\\")[-1].split(".")[0]
                        if player == [1, 2]:
                            text_for_print += f"【1P方案-{player_a_plan_name}】【2P方案-{player_b_plan_name}】"
                        else:
                            text_for_print += f"【1P方案-{player_b_plan_name}】【2P方案-{player_a_plan_name}】"

                    tweak_plan_name = \
                        EXTRA.TWEAK_BATTLE_PLAN_UUID_TO_PATH[battle_plan_tweak].split("\\")[-1].split(".")[0]
                    text_for_print += f"【微调方案: {tweak_plan_name}】"

                    SIGNAL.PRINT_TO_UI.emit(text=text_for_print)

                # 开始战斗循环
                result_id, result_drop, result_spend_time = self.battle(
                    player_a=pid_a,
                    player_b=pid_b,
                    change_card=need_change_card)

                if result_id == 0:
                    is_used_key = faa_a.is_used_key  # 获取是否使用了钥匙 仅查看房主(任意一个号用了钥匙都会更改为两个号都用了)
                    need_change_card = False  # 成功的战斗 之后不需要选择卡组

                    # WARNING 此处没有使用多线程！！！
                    if battle_count < max_times:
                        # 常规退出方式
                        for j in dict_exit["other_time_player_a"]:
                            faa_a.action_exit(mode=j)
                        if is_group:
                            for j in dict_exit["other_time_player_b"]:
                                faa_b.action_exit(mode=j)
                    else:
                        # 最后一次退出方式
                        for j in dict_exit["last_time_player_a"]:
                            faa_a.action_exit(mode=j)
                        if is_group:
                            for j in dict_exit["last_time_player_b"]:
                                faa_b.action_exit(mode=j)

                    # 加入结果统计列表
                    result_list.append({
                        "time_spend": result_spend_time,
                        "is_used_key": is_used_key,
                        "loot_dict_list": result_drop  # result_loot_dict_list = [{a掉落}, {b掉落}]
                    })

                    # 时间
                    SIGNAL.PRINT_TO_UI.emit(
                        text="{}第{}次, {}, 正常结束, 耗时:{}分{}秒".format(
                            title,
                            battle_count,
                            "使用钥匙" if is_used_key else "未使用钥匙",
                            *divmod(int(result_spend_time), 60)
                        )
                    )

                    # 如果使用钥匙情况和要求不符, 加入美食大赛黑名单
                    if is_used_key == need_key:
                        CUS_LOGGER.debug(
                            f"{title}钥匙使用要求和实际情况一致~ 要求: {need_key}, 实际: {is_used_key}")
                    else:
                        CUS_LOGGER.debug(
                            f"{title}钥匙使用要求和实际情况不同! 要求: {need_key}, 实际: {is_used_key}")
                    continue

                if is_cu and (result_id == 1 or result_id == 2):
                    # 进入异常 但是自定义
                    if error_message := self.n_battle_customize_battle_error_print(success_battle_time=battle_count):
                        return [], error_message
                    break

                if result_id == 1:
                    # 进入异常 重试本次(可能导致无限循环 请注意result=1 不要随便用)
                    SIGNAL.PRINT_TO_UI.emit(text=f"{title}第{battle_count}次, 流程出现错误, 重试本次, 重启再来")
                    need_goto_stage = True
                    need_change_card = True
                    if error_message := self.batch_reload_game(player=player):
                        return [], error_message

                if result_id == 2:
                    # 进入异常 跳过本次
                    SIGNAL.PRINT_TO_UI.emit(text=f"{title}第{battle_count}次, 流程出现错误, 跳过本次, 重启跳过")
                    need_goto_stage = True
                    need_change_card = True
                    if error_message := self.batch_reload_game(player=player):
                        return [], error_message
                    continue

                if result_id == 3:
                    # 放弃所有次数 自动选卡 但没有对应的卡片! 最严重的报错!
                    SIGNAL.PRINT_TO_UI.emit(text=f"{title}第{battle_count}次, 流程严重错误, 放弃本关全部作战!")
                    if error_message := self.batch_reload_game(player=player):
                        return [], error_message
                    break

            return result_list, None

        def end_statistic_print(result_list):
            """
            结束后进行 本次 多本轮战的 战利品 统计和输出, 由于其统计为本次多本轮战, 故不能改变其位置
            """

            CUS_LOGGER.debug("战斗数据, 最终统计: ")
            CUS_LOGGER.debug(str(result_list))

            valid_total_count = len(result_list)

            # 如果没有正常完成的场次, 直接跳过统计输出的部分
            if valid_total_count == 0:
                return

            # 时间
            sum_time_spend = 0
            count_used_key = 0
            for result in result_list:
                # 合计时间
                sum_time_spend += result["time_spend"]
                # 合计消耗钥匙的次数
                if result["is_used_key"]:
                    count_used_key += 1
            average_time_spend = sum_time_spend / valid_total_count

            SIGNAL.PRINT_TO_UI.emit(
                text="正常场次:{}次 使用钥匙:{}次 总耗时:{}分{}秒  场均耗时:{}分{}秒".format(
                    valid_total_count,
                    count_used_key,
                    *divmod(int(sum_time_spend), 60),
                    *divmod(int(average_time_spend), 60)
                ))

            if len(player) == 1:
                # 单人
                self.output_player_loot(player_id=pid_a, result_list=result_list)
            else:
                # 多人
                self.output_player_loot(player_id=1, result_list=result_list)
                self.output_player_loot(player_id=2, result_list=result_list)

        def main():

            # 填入战斗方案和关卡信息, 之后会大量动作和更改类属性, 所以需要判断是否组队
            faa_a.set_config_for_battle(
                is_main=True,
                is_group=is_group,
                need_key=need_key,
                quest_card=quest_card,
                ban_card_list=ban_card_list,
                max_card_num=max_card_num,
                stage_id=stage_id,
                is_cu=is_cu)

            if is_group:
                faa_b.set_config_for_battle(
                    is_main=False,
                    is_group=is_group,
                    need_key=need_key,
                    quest_card=quest_card,
                    ban_card_list=ban_card_list,
                    max_card_num=max_card_num,
                    stage_id=stage_id,
                    is_cu=is_cu)

            # 基本参数检测
            if not check_skip():
                return None

            # 进行 1本n次 返回 成功的每次战斗结果组成的list
            result_list, error_message = multi_round_battle()
            if error_message:
                return error_message

            # 根据多次战斗结果组成的list 打印 1本n次 的汇总结果
            end_statistic_print(result_list=result_list)

            if not stage_id.startswith("WB-") or len(result_list) == max_times:
                SIGNAL.PRINT_TO_UI.emit(text=f"{title}{stage_id} {max_times}次 完成 ", color_level=5)

            return None

        return main()

    @staticmethod
    def output_player_loot(player_id, result_list):
        """
        根据战斗的最终结果, 打印玩家战利品信息
        :param player_id:  player_a, player_b int 1 2
        :param result_list: [{一场战斗的信息}, ...]
        :return:
        关于 result_list
        """

        # 输入为
        count_dict = {"loots": {}, "chests": {}}  # 汇总每个物品的总掉落
        count_match_success_dict = {"loots": [], "chests": []}

        # 计数正确场次
        for _, a_battle_data in enumerate(result_list):
            for drop_type in ["loots", "chests"]:

                data = a_battle_data["loot_dict_list"][player_id][drop_type]
                # 如果标记为识别失败
                if data is None:
                    count_match_success_dict[drop_type].append(False)
                    continue
                count_match_success_dict[drop_type].append(True)

                for key, value in data.items():
                    if key in count_dict[drop_type].keys():
                        count_dict[drop_type][key] += value
                    else:
                        count_dict[drop_type][key] = value

        # 根据有向无环图的ranking_list 重新排序key

        def ranking_reorder_dict(count_dict, ranking_list):
            """
            根据 ranking_list 对 count_dict 中的元素进行重新排序。

            :param count_dict: 需要重新排序的字典
            :param ranking_list: 排序依据的列表
            :return: 重新排序后的字典
            """
            # 创建一个字典来存储排序后的结果
            sorted_dict = {}

            # 遍历 ranking_list 中的元素
            for key in ranking_list:
                if key in count_dict:
                    sorted_dict[key] = count_dict[key]

            # 将 count_dict 中不在 ranking_list 中的元素添加到排序后的字典中
            for key in count_dict:
                if key not in sorted_dict:
                    sorted_dict[key] = count_dict[key]

            return sorted_dict

        json_path = os.path.join(PATHS["config"], 'item_ranking_dag_graph.json')
        ranking_list = ranking_read_data(json_path=json_path)["ranking"]
        for drop_type in ["loots", "chests"]:
            count_dict[drop_type] = ranking_reorder_dict(
                count_dict=count_dict[drop_type], ranking_list=ranking_list)

        # 生成图片
        text = "[{}P] 战利品合计掉落, 识别有效场次:{}".format(player_id, sum(count_match_success_dict["loots"]))
        SIGNAL.IMAGE_TO_UI.emit(
            image=create_drops_image(count_dict=count_dict["loots"]), summary=text, player_id=player_id)

        text = "[{}P] 宝箱合计掉落, 识别有效场次:{}".format(player_id, sum(count_match_success_dict["chests"]))
        SIGNAL.IMAGE_TO_UI.emit(
            image=create_drops_image(count_dict=count_dict["chests"]), summary=text, player_id=player_id)

    def battle_1_n_n(self, quest_list, extra_title=None, need_lock=False, task_names=None) -> str | None:
        """
        1轮次 n关卡 n次数
        (副本外 -> (副本内战斗 * n次) -> 副本外) * 重复n次
        其中每一项dict必要参数:
        stage_id, player, need_key, max_times, dict_exit, global_plan_active, deck, battle_plan_1p, battle_plan_2p,
        可选参数:
        battle_plan_tweak, quest_card, ban_card_list, max_card_num, vase_num, is_cu
        :param quest_list: list[dict]任务清单
        :param extra_title: 输出中的额外文本 会自动加上 [ ]
        :param need_lock:  用于多线程单人作战时设定为True 以进行上锁解锁
        :param task_names:  用于显示单个任务名称

        Returns:
            正常完成返回 None；登录失败返回原因，不继续后续关卡或等待另一线程解锁。
        """
        # 输出文本的title
        extra_title = f"[{extra_title}] " if extra_title else ""
        title = f"[多本轮战] {extra_title}"

        if need_lock:
            # 上锁
            SIGNAL.PRINT_TO_UI.emit(text=f"[双线程单人] {self.todo_id}P已开始任务! 进行自锁!", color_level=3, shared=True)
            self.my_lock = True

        SIGNAL.PRINT_TO_UI.emit(text=f"{title}开始...", color_level=3)
        CUS_LOGGER.info(f"将要刷取清单{quest_list}")

        # 遍历完成每一个任务
        for i in range(len(quest_list)):

            quest = quest_list[i]
            if not _valid_battle_players(quest.get("player")):
                SIGNAL.PRINT_TO_UI.emit(
                    text=f"{title}{quest.get('stage_id')} 玩家配置无效（{quest.get('player')!r}），跳过")
                continue
            if not need_lock and (heading := quest.get("sequence_log_heading")):
                SIGNAL.PRINT_TO_UI.emit(heading, time=False, task_heading=True)
            if task_names is not None:
                SIGNAL.PRINT_TO_UI.emit(text=f"[双线程单人] {self.todo_id}P已开始任务{task_names[i]}!", color_level=3)

            # 处理允许缺失的值
            quest_card = quest.get("quest_card", None)
            ban_card_list = quest.get("ban_card_list", None)
            raw_max_card_num = quest.get("max_card_num", None)
            max_card_num = normalize_max_card_num(raw_max_card_num)
            if max_card_num != raw_max_card_num:
                quest["max_card_num"] = max_card_num
                CUS_LOGGER.warning(
                    f"限卡任务至少需要保留3张卡："
                    f"已将限制数量从 {raw_max_card_num} 修订为 {max_card_num}"
                )
            vase_num = quest.get("vase_player", None)
            is_cu = quest.get("is_cu", False)
            battle_plan_tweak = quest.get("battle_plan_tweak", None)

            text_parts = [
                "{}事项{}".format(title, quest['battle_id'] if 'battle_id' in quest else (i + 1)),
                "开始",
                "组队" if len(quest["player"]) == 2 else "单人",
                f"{quest['stage_id']}",
                f"{quest['max_times']}次",
            ]
            if quest_card:
                text_parts.append("带卡:{}".format(quest_card))
            if ban_card_list:
                text_parts.append("禁卡:{}".format(ban_card_list))
            if max_card_num:
                text_parts.append("限数:{}".format(max_card_num))
            if is_cu:
                text_parts.append("自建房:{}".format(is_cu))
            if vase_num:
                text_parts.append("花瓶玩家:{}p".format(vase_num))

            SIGNAL.PRINT_TO_UI.emit(text=",".join(text_parts), color_level=4)

            if error_message := self.battle_1_1_n(
                stage_id=quest["stage_id"],
                player=quest["player"],
                need_key=quest["need_key"],
                max_times=quest["max_times"],
                dict_exit=quest["dict_exit"],
                global_plan_active=quest["global_plan_active"],
                deck=quest["deck"],
                battle_plan_1p=quest["battle_plan_1p"],
                battle_plan_2p=quest["battle_plan_2p"],
                battle_plan_tweak=battle_plan_tweak,  # 可缺省
                quest_card=quest_card,  # 可缺省
                ban_card_list=ban_card_list,  # 可缺省
                max_card_num=max_card_num,  # 可缺省
                extra_title=extra_title,
                vase_num=vase_num,  # 可缺省
                is_cu=is_cu  # 可缺省
            ):
                return error_message

            SIGNAL.PRINT_TO_UI.emit(
                text="{}事项{}, 完成".format(
                    title,
                    quest["battle_id"] if "battle_id" in quest else (i + 1)
                ),
                color_level=4
            )

        SIGNAL.PRINT_TO_UI.emit(text=f"{title}完成", color_level=3)

        if need_lock:
            SIGNAL.PRINT_TO_UI.emit(
                text=f"双线程单人功能中, {self.todo_id}P已完成所有任务! 已解锁另一线程!",
                color_level=3, shared=True
            )
            route = current_log_route()
            if route is not None:
                SIGNAL.PRINT_TO_UI.emit(f"{self.todo_id}P 事项全部完成", color_level=3, parallel_event="done")

            # 为另一个todo解锁
            self.signal_todo_lock.emit(False)
            # 如果自身是主线程, 且未被解锁, 循环等待
            if self.todo_id == 1:
                while self.my_lock:
                    sleep(1)

    """
    使用battle_1_n_n为核心的变种 [单线程][单人或双人]
    """

    def easy_battle(
        self, text_, stage_id, player, max_times,
        global_plan_active, deck, battle_plan_1p, battle_plan_2p, dict_exit, is_cu=False
    ) -> str | None:
        """仅调用 n_battle的简易作战"""
        self.model_start_print(text=text_)

        if player is None or _valid_battle_players(player):
            player = self.check_player(title="通用战斗", player=player)

        quest_list = [
            {
                "stage_id": stage_id,
                "max_times": max_times,
                "need_key": True,
                "player": player,
                "global_plan_active": global_plan_active,
                "deck": deck,
                "battle_plan_1p": battle_plan_1p,
                "battle_plan_2p": battle_plan_2p,
                "dict_exit": dict_exit,
                "is_cu": is_cu
            }]
        if error_message := self.battle_1_n_n(quest_list=quest_list):
            return error_message

        self.model_end_print(text=text_)

    def offer_reward(self, text_, max_times_1, max_times_2, max_times_3, max_times_4,
                     global_plan_active, deck, battle_plan_1p, battle_plan_2p) -> str | None:

        self.model_start_print(text=text_)

        if 2 not in self.faa_dict or self.faa_dict[1].channel == self.faa_dict[2].channel:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 仅有一位角色, 即将强制跳过本步骤!", color_level=1)
            self.model_end_print(text=text_)
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 开始[多本轮战]...")

        quest_list = []
        for i in range(4):
            quest_list.append({
                "player": [2, 1],
                "need_key": True,
                "global_plan_active": global_plan_active,
                "deck": deck,
                "battle_plan_1p": battle_plan_1p,
                "battle_plan_2p": battle_plan_2p,
                "stage_id": "OR-0-" + str(i + 1),
                "max_times": [max_times_1, max_times_2, max_times_3, max_times_4][i],
                "dict_exit": {
                    "other_time_player_a": [],
                    "other_time_player_b": [],
                    "last_time_player_a": ["竞技岛"],
                    "last_time_player_b": ["竞技岛"]}
            })

        if error_message := self.battle_1_n_n(quest_list=quest_list):
            return error_message

        # 领取奖励
        self.faa_dict[1].action_receive_quest_rewards(mode="悬赏任务")
        self.faa_dict[2].action_receive_quest_rewards(mode="悬赏任务")

        self.model_end_print(text=text_)

    def guild_or_spouse_quest(
        self, text_, quest_mode,
        global_plan_active, deck, battle_plan_1p, battle_plan_2p, battle_plan_tweak, stage=False) -> str | None:
        """
        完成公会or情侣任务
        :param text_:
        :param quest_mode:
        :param global_plan_active:
        :param deck:
        :param battle_plan_1p:
        :param battle_plan_2p:
        :param battle_plan_tweak:
        :param stage: boll 是否执行跨服公会任务
        :return:
        """

        self.model_start_print(text=text_)

        if 2 not in self.faa_dict or self.faa_dict[1].channel == self.faa_dict[2].channel:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 仅有一位角色, 即将强制跳过本步骤!", color_level=1)
            self.model_end_print(text=text_)
            return

        # 领取奖励一次
        SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 检查领取奖励...")
        self.faa_dict[1].action_receive_quest_rewards(mode=quest_mode)
        self.faa_dict[2].action_receive_quest_rewards(mode=quest_mode)

        # 获取任务
        SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 获取任务列表...")
        quest_list_1 = self.faa_dict[1].match_quests(mode=quest_mode, qg_cs=stage)
        quest_list_2 = self.faa_dict[2].match_quests(mode=quest_mode, qg_cs=stage)
        quest_list = quest_list_1 + [i for i in quest_list_2 if i not in quest_list_1]

        for i in quest_list:
            text_parts = [f"副本:{i['stage_id']}"]
            quest_card = i.get("quest_card", None)
            ban_card_list = i.get("ban_card_list", None)
            max_card_num = i.get("max_card_num", None)
            if quest_card:
                text_parts.append("带卡:{}".format(quest_card))
            if ban_card_list:
                text_parts.append("禁卡:{}".format(ban_card_list))
            if max_card_num:
                text_parts.append("限数:{}".format(max_card_num))
            text = ",".join(text_parts)
            SIGNAL.PRINT_TO_UI.emit(text=text)

        for i in range(len(quest_list)):
            quest_list[i]["global_plan_active"] = global_plan_active
            quest_list[i]["deck"] = deck
            quest_list[i]["battle_plan_1p"] = battle_plan_1p
            quest_list[i]["battle_plan_2p"] = battle_plan_2p
            quest_list[i]["battle_plan_tweak"] = battle_plan_tweak

        # 完成任务
        if error_message := self.battle_1_n_n(quest_list=quest_list):
            return error_message

        # 激活删除物品高危功能(可选)
        if quest_mode == "公会任务":
            if error_message := self.batch_delete_items(player=[1, 2]):
                return error_message

        # 领取奖励一次 + 公会任务模式下领取普通任务奖励(公会点)一次
        SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 检查领取奖励中...")
        quests = [quest_mode]
        if quest_mode == "公会任务":
            quests.append("普通任务")
        self.batch_receive_all_quest_rewards(player=[1, 2], quests=quests)

        self.model_end_print(text=text_)

    def guild_dungeon(self, text_, global_plan_active, deck, battle_plan_1p, battle_plan_2p) -> str | None:

        self.model_start_print(text=text_)
        if 2 not in self.faa_dict or self.faa_dict[1].channel == self.faa_dict[2].channel:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 仅有一位角色, 即将强制跳过本步骤!", color_level=1)
            self.model_end_print(text=text_)
            return

        SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 开始[多本轮战]...")

        quest_list = []

        for i in range(3):
            quest_list.append({
                "deck": deck,
                "player": [2, 1],
                "need_key": True,
                "global_plan_active": global_plan_active,
                "battle_plan_1p": battle_plan_1p,
                "battle_plan_2p": battle_plan_2p,
                "stage_id": "GD-0-" + str(i + 1),
                "max_times": 3,
                "dict_exit": {
                    "other_time_player_a": [],
                    "other_time_player_b": [],
                    "last_time_player_a": ["竞技岛"],
                    "last_time_player_b": ["竞技岛"]}
            })

        if error_message := self.battle_1_n_n(quest_list=quest_list):
            return error_message

        self.model_end_print(text=text_)

    """
    使用battle_1_n_n为核心的变种 [双线程][单人]
    """

    def alone_magic_tower(self) -> str | None:

        c_opt = self.opt_todo_plans

        def one_player():
            for player in self.faa_dict:
                my_opt = c_opt[f"magic_tower_alone_{player}"]
                if my_opt["active"]:
                    if error_message := self.easy_battle(
                        text_="[魔塔单人] [多线程{}P]".format(player),
                        stage_id="MT-1-" + str(my_opt["stage"]),
                        player=[player],
                        max_times=int(my_opt["max_times"]),
                        global_plan_active=my_opt["global_plan_active"],
                        deck=my_opt["deck"],
                        battle_plan_1p=my_opt["battle_plan_1p"],
                        battle_plan_2p=my_opt["battle_plan_1p"],
                        dict_exit={
                            "other_time_player_a": [],
                            "other_time_player_b": [],
                            "last_time_player_a": ["普通红叉"],
                            "last_time_player_b": []
                        }
                    ):
                        return error_message

        def multi_player():
            quest_lists = {}
            for player in [1, 2]:
                my_opt = c_opt[f"magic_tower_alone_{player}"]
                quest_lists[player] = [
                    {
                        "player": [player],
                        "need_key": True,
                        "global_plan_active": my_opt["global_plan_active"],
                        "deck": my_opt["deck"],
                        "battle_plan_1p": my_opt["battle_plan_1p"],
                        "battle_plan_2p": my_opt["battle_plan_1p"],
                        "stage_id": "MT-1-" + str(my_opt["stage"]),
                        "max_times": int(my_opt["max_times"]),
                        "dict_exit": {
                            "other_time_player_a": [],
                            "other_time_player_b": [],
                            "last_time_player_a": ["普通红叉"],
                            "last_time_player_b": []
                        }
                    }
                ]

            # 信号无法使用 具名参数
            self.signal_start_todo_2_battle.emit({
                "quest_list": quest_lists[2],
                "extra_title": "多线程单人] [2P",
                "need_lock": True
            })
            if error_message := self.battle_1_n_n(
                quest_list=quest_lists[1],
                extra_title="多线程单人] [1P",
                need_lock=True):
                return error_message

        def main():
            text_ = "单人魔塔"
            # 计算需使用该功能的玩家数
            active_player_count = sum(c_opt[f"magic_tower_alone_{player_id}"]["active"] for player_id in self.faa_dict)
            if active_player_count == 1:
                # 单人情况 以easy battle 完成即可
                self.model_start_print(text=text_)
                if error_message := one_player():
                    return error_message
                self.model_end_print(text=text_)
            if active_player_count == 2:
                # 多人情况 直接调用以lock battle 完成1P 以信号调用另一个todo 完成2P
                self.model_start_print(text=text_)
                if error_message := multi_player():
                    return error_message
                self.model_end_print(text=text_)
                # 休息五秒, 防止1P后完成任务, 跨线程解锁2P需要一定时间, 却在1P线程中再次激发start2P线程, 导致2P线程瘫痪
                sleep(5)

        if error_message := main():
            return error_message

    def alone_magic_tower_prison(self) -> str | None:

        c_opt = self.opt_todo_plans

        def one_player():
            for player in self.faa_dict:
                my_opt = c_opt[f"magic_tower_prison_{player}"]
                if my_opt["stage"]:
                    stage_list = ["MT-3-1", "MT-3-2", "MT-3-3", "MT-3-4"]
                else:
                    stage_list = ["MT-3-1", "MT-3-3", "MT-3-4"]

                if my_opt["active"]:
                    quest_list = []
                    for stage in stage_list:
                        quest_list.append(
                            {
                                "player": [player],
                                "need_key": True,
                                "global_plan_active": my_opt["global_plan_active"],
                                "deck": my_opt["deck"],
                                "battle_plan_1p": my_opt["battle_plan_1p"],
                                "battle_plan_2p": my_opt["battle_plan_1p"],
                                "stage_id": stage,
                                "max_times": 1,
                                "dict_exit": {
                                    "other_time_player_a": [],
                                    "other_time_player_b": [],
                                    "last_time_player_a": ["普通红叉"],
                                    "last_time_player_b": ["普通红叉"]
                                }
                            }
                        )
                    if error_message := self.battle_1_n_n(quest_list=quest_list):
                        return error_message

        def multi_player():
            quest_lists = {}
            for player in [1, 2]:
                my_opt = c_opt[f"magic_tower_prison_{player}"]
                if my_opt["stage"]:
                    stage_list = ["MT-3-1", "MT-3-2", "MT-3-3", "MT-3-4"]
                else:
                    stage_list = ["MT-3-1", "MT-3-3", "MT-3-4"]
                quest_lists[player] = []
                for stage in stage_list:
                    quest_lists[player].append(
                        {
                            "player": [player],
                            "need_key": False,
                            "global_plan_active": my_opt["global_plan_active"],
                            "deck": my_opt["deck"],
                            "battle_plan_1p": my_opt["battle_plan_1p"],
                            "battle_plan_2p": my_opt["battle_plan_1p"],
                            "stage_id": stage,
                            "max_times": 1,
                            "dict_exit": {
                                "other_time_player_a": [],
                                "other_time_player_b": [],
                                "last_time_player_a": ["普通红叉"],
                                "last_time_player_b": ["普通红叉"]
                            }
                        }
                    )

            # 信号无法使用 具名参数
            self.signal_start_todo_2_battle.emit({
                "quest_list": quest_lists[2],
                "extra_title": "多线程单人] [2P",
                "need_lock": True})
            if error_message := self.battle_1_n_n(
                quest_list=quest_lists[1],
                extra_title="多线程单人] [1P",
                need_lock=True):
                return error_message

        def main():
            text_ = "魔塔密室"
            # 计算需使用该功能的玩家数
            active_player_count = sum(c_opt[f"magic_tower_prison_{player_id}"]["active"] for player_id in self.faa_dict)
            if active_player_count == 1:
                # 单人情况 以easy battle 完成即可
                self.model_start_print(text=text_)
                if error_message := one_player():
                    return error_message
                self.model_end_print(text=text_)
            if active_player_count == 2:
                # 多人情况 直接调用以lock battle 完成1P 以信号调用另一个todo 完成2P
                self.model_start_print(text=text_)
                if error_message := multi_player():
                    return error_message
                self.model_end_print(text=text_)
                # 休息五秒, 防止1P后完成任务, 跨线程解锁2P需要一定时间, 却在1P线程中再次激发start2P线程, 导致2P线程瘫痪
                sleep(5)

        if error_message := main():
            return error_message

    def pet_temple(self) -> str | None:

        c_opt = self.opt_todo_plans

        def one_player():
            for player in self.faa_dict:
                my_opt = c_opt[f"pet_temple_{player}"]
                if my_opt["active"]:
                    if error_message := self.easy_battle(
                        text_=f"[萌宠神殿] [{player}P]",
                        stage_id="PT-0-" + str(my_opt["stage"]),
                        player=[player],
                        max_times=1,
                        global_plan_active=my_opt["global_plan_active"],
                        deck=my_opt["deck"],
                        battle_plan_1p=my_opt["battle_plan_1p"],
                        battle_plan_2p=my_opt["battle_plan_1p"],
                        dict_exit={
                            "other_time_player_a": [],
                            "other_time_player_b": [],
                            "last_time_player_a": ["回到上一级", "普通红叉"],
                            "last_time_player_b": ["回到上一级", "普通红叉"]
                        }
                    ):
                        return error_message

        def multi_player():
            quest_lists = {}
            for player in [1, 2]:
                my_opt = c_opt[f"pet_temple_{player}"]
                quest_lists[player] = [
                    {
                        "player": [player],
                        "need_key": True,
                        "global_plan_active": my_opt["global_plan_active"],
                        "deck": my_opt["deck"],
                        "battle_plan_1p": my_opt["battle_plan_1p"],
                        "battle_plan_2p": my_opt["battle_plan_1p"],
                        "stage_id": "PT-0-" + str(my_opt["stage"]),
                        "max_times": 1,
                        "dict_exit": {
                            "other_time_player_a": [],
                            "other_time_player_b": [],
                            "last_time_player_a": ["回到上一级", "普通红叉"],  # "回到上一级","普通红叉" 但之后刷新 所以空
                            "last_time_player_b": ["回到上一级", "普通红叉"],
                        }
                    }
                ]

            # 信号无法使用 具名参数
            self.signal_start_todo_2_battle.emit({
                "quest_list": quest_lists[2],
                "extra_title": "多线程单人] [2P",
                "need_lock": True
            })
            if error_message := self.battle_1_n_n(
                quest_list=quest_lists[1],
                extra_title="多线程单人] [1P",
                need_lock=True):
                return error_message

        def main():
            text_ = "萌宠神殿"
            active_player_count = 0
            for player_id in self.faa_dict:
                my_opt = c_opt[f"pet_temple_{player_id}"]
                if my_opt["active"]:
                    active_player_count += 1
            if active_player_count == 1:
                # 单人情况 以easy battle 完成即可
                self.model_start_print(text=text_)
                if error_message := one_player():
                    return error_message
                self.model_end_print(text=text_)
            if active_player_count == 2:
                # 多人情况 直接调用以lock battle 完成1P 以信号调用另一个todo 完成2P
                self.model_start_print(text=text_)
                if error_message := multi_player():
                    return error_message
                self.model_end_print(text=text_)
                # 休息五秒, 防止1P后完成任务, 跨线程解锁2P需要一定时间, 却在1P线程中再次激发start2P线程, 导致2P线程瘫痪
                sleep(5)

        if error_message := main():
            return error_message

    """
    高级模式
    """

    def task_sequence(self, text_, task_begin_id: int, task_sequence_uuid: str, *, tasks=None,
                      log_depth: int = 0) -> tuple[bool, bool, str | None]:
        """
        自定义任务序列
        :param text_: 其实是title
        :param task_begin_id: 从第几号任务开始
        :param task_sequence_uuid: 任务序列的UUID
        :param log_depth: 主序列为 0，每嵌套一层加 1，仅用于运行框显示

        Returns:
            是否运行常规任务、是否运行自建房，以及登录失败原因；正常结束时原因为 None。
        """

        heading_prefix = f"嵌套序列深度{log_depth} · " if log_depth else ""

        def task_heading(task):
            """使用编辑器里的原始事项编号与别名，不受跳过或战斗合并影响。"""
            alias = " ".join(str(task.get("alias") or "").split())
            return heading_prefix + f"第{task['task_id']}项：{task['task_type']}" + (f"（{alias}）" if alias else "")

        def merge_continuous_battle_task(task_sequence: list):
            """将任务序列中, 连续的独立战斗事项完整合并"""
            task_list = []
            battle_dict = {
                "task_type": "战斗",
                "task_args": []
            }
            for task in task_sequence:
                if task["task_type"] == "战斗":
                    task["task_args"]["battle_id"] = task["task_id"]
                    # 普通战斗合并后仍保留原始事项标题；并行单人战斗由调度入口统一输出分组标题。
                    task["task_args"]["sequence_log_heading"] = task_heading(task)
                    battle_dict["task_args"].append(task["task_args"])
                else:
                    # 出现非战斗事项
                    if battle_dict["task_args"]:
                        task_list.append(battle_dict)
                        battle_dict = {
                            "task_type": "战斗",
                            "task_args": []
                        }
                    task_list.append(task)
            # 保存末位战斗
            if battle_dict["task_args"]:
                task_list.append(battle_dict)

            return task_list

        def normal_battle_task_to_d_thread(task_sequence):
            """
            将自定义任务序列中完成合并的 连续的 战斗任务, 智能拆分组合 为连续的多线程单人 或 单线程 战斗任务
            原则: 连续的一段, 有且仅有1p2p单独参与的任务, 将被智能分配到多线程单人. 且 无视12p之间的前后任务顺序!
            :param task_sequence:
            :return: example:
            {
                {
                    "task_type": 战斗.
                    "task_args": [stage_info: dict, ...]
                },{
                    "task_type": 战斗-多线程.
                    "task_args": {
                        "solo_quests_1": [stage_info: dict, ...],
                        "solo_quests_2": [stage_info: dict, ...]
                    }
                }
            }

            """

            def to_double_thread_args(quest_info_list):
                solo_quests_1 = []
                solo_quests_2 = []
                for quest_info_solo in quest_info_list:
                    if quest_info_solo["player"] == [1]:
                        solo_quests_1.append(quest_info_solo)
                    if quest_info_solo["player"] == [2]:
                        solo_quests_2.append(quest_info_solo)
                return {
                    "solo_quests_1": solo_quests_1,
                    "solo_quests_2": solo_quests_2
                }

            return_task_list = []
            for task in task_sequence:

                # 非战斗任务事项不变
                if task["task_type"] != "战斗":
                    return_task_list.append(task)
                    continue

                p1_active = False
                p2_active = False
                multi_player_task_list = []
                one_player_task_list = []
                unknown_task_list = []

                for quest_info in task["task_args"]:
                    # 有双人任务, 此前的单人任务完成添加
                    if len(quest_info["player"]) == 2:
                        if one_player_task_list:
                            return_task_list.append({
                                "task_type": "战斗-多线程",
                                "task_args": to_double_thread_args(quest_info_list=one_player_task_list)
                            })
                            one_player_task_list = []
                        if unknown_task_list:
                            multi_player_task_list += unknown_task_list
                            unknown_task_list = []
                        multi_player_task_list.append(quest_info)
                        p1_active = False
                        p2_active = False

                    elif len(quest_info["player"]) == 1:
                        if quest_info["player"] == [1]:
                            p1_active = True
                        if quest_info["player"] == [2]:
                            p2_active = True
                        if not (p1_active and p2_active):
                            unknown_task_list.append(quest_info)
                        else:
                            if multi_player_task_list:
                                return_task_list.append({
                                    "task_type": "战斗",
                                    "task_args": multi_player_task_list
                                })
                                multi_player_task_list = []
                            if unknown_task_list:
                                one_player_task_list += unknown_task_list
                                unknown_task_list = []
                            one_player_task_list.append(quest_info)

                # 收尾工作
                if unknown_task_list:
                    return_task_list.append({
                        "task_type": "战斗",
                        "task_args": multi_player_task_list + unknown_task_list
                    })
                else:
                    if multi_player_task_list:
                        return_task_list.append({
                            "task_type": "战斗",
                            "task_args": multi_player_task_list
                        })
                    if one_player_task_list:
                        return_task_list.append({
                            "task_type": "战斗-多线程",
                            "task_args": to_double_thread_args(quest_info_list=one_player_task_list)
                        })

            return return_task_list

        def read_json_to_task_sequence(uuid):
            # 通过UUID获取任务序列索引
            if self.task_sequence_uuid:
                # 获取任务序列列表和UUID映射
                task_sequence_list = get_task_sequence_list(with_extension=True)
                if hasattr(EXTRA, 'TASK_SEQUENCE_UUID_TO_PATH'):
                    uuid_list = list(EXTRA.TASK_SEQUENCE_UUID_TO_PATH.keys())
                    try:
                        # 通过UUID查找索引
                        task_sequence_index = uuid_list.index(uuid)
                    except ValueError:
                        # UUID未找到，使用默认索引0
                        task_sequence_index = 0
                else:
                    # 没有UUID映射，使用默认索引0
                    task_sequence_index = 0
            else:
                # 没有提供UUID，使用默认索引0
                task_sequence_index = 0

            task_sequence_list = get_task_sequence_list(with_extension=True)
            task_sequence_path = "{}\\{}".format(
                PATHS["task_sequence"],
                task_sequence_list[task_sequence_index]
            )

            with EXTRA.FILE_LOCK:
                with open(file=task_sequence_path, mode="r", encoding="UTF-8") as file:
                    data = json.load(file)

            return data

        # 读取json文件
        task_sequence = read_json_to_task_sequence(task_sequence_uuid) if tasks is None else copy.deepcopy(tasks)
        main_task_active = False
        active_singleton = False
        # 获取最大task_id
        max_tid = 1
        for quest in task_sequence:
            if "meta_data" in quest:
                continue
            max_tid = max(max_tid, quest["task_id"])

        if task_begin_id > max_tid:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 开始事项id > 该方案最高id! 将直接跳过!")
            return False, False, None

        # 由于任务id从1开始, 故需要减1
        # 去除序号小于stage_begin的任务
        task_sequence = [
            task for task in task_sequence
            if not task.get("meta_data", False) and task.get("enabled", True) and task["task_id"] >= task_begin_id
        ]
        active_tasks = []
        for task in task_sequence:
            args = task.get("task_args", {})
            if task["task_type"] in ("战斗", "自建房战斗"):
                players = args.get("player") if isinstance(args, dict) else None
                if not _valid_battle_players(players):
                    SIGNAL.PRINT_TO_UI.emit(
                        text=f"[{text_}] 事项 {task['task_id']} 玩家配置无效（{players!r}），跳过")
                    continue
            if 2 not in self.faa_dict and "player" in args and task["task_type"] != "强卡器":
                args["player"] = 1 if isinstance(args["player"], int) else [1]
            elif (task["task_type"] == "战斗" and len(args["player"]) == 1
                  and _requires_two_battle_players(args.get("stage_id"))
                  and _has_two_battle_players(self.faa_dict)):
                # 拆分线程前标记为组队，避免两个单人线程分别占用同一组账号。
                args["player"] = [1, 2]
            active_tasks.append(task)
        task_sequence = active_tasks

        # 根据战斗和其他事项拆分 让战斗事项的参数构成 n本 n次 为一组的汇总
        task_sequence = merge_continuous_battle_task(task_sequence=task_sequence)
        # 让战斗事项按 多线程单人 和 单线程常规 拆分
        task_sequence = normal_battle_task_to_d_thread(task_sequence=task_sequence)

        CUS_LOGGER.debug(f"自定义任务序列, 已完成 文件 -> 执行参数的全部转化, 结果: {task_sequence}")

        for task in task_sequence:
            if self._stop_after_enhancer or self._enhancer_stop_requested:
                break
            if task["task_type"] not in ("战斗", "战斗-多线程"):
                SIGNAL.PRINT_TO_UI.emit(task_heading(task), time=False, task_heading=True)
            match task["task_type"]:
                case "战斗":
                    if error_message := self.battle_1_n_n(
                        quest_list=task["task_args"],
                        extra_title=None
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False
                case "战斗-多线程":
                    # 并行执行时两条线程的日志会交错，启动前只显示一次原始事项范围。
                    battle_ids = [
                        quest["battle_id"]
                        for key in ("solo_quests_1", "solo_quests_2")
                        for quest in task["task_args"][key]
                    ]
                    route = RunLogRoute(getattr(self, "log_run_id", ""), uuid4().hex)
                    SIGNAL.PRINT_TO_UI.emit(
                        f"{heading_prefix}第{min(battle_ids)}-{max(battle_ids)}项：多角色单人战斗",
                        time=False, task_heading=True, log_route=route, parallel_event="begin")
                    self.signal_start_todo_2_battle.emit({
                        "quest_list": task["task_args"]["solo_quests_2"],
                        "extra_title": f"多线程单人",
                        "need_lock": True,
                        "log_route": route.for_player(2),
                    })
                    completed = False
                    try:
                        with use_log_route(route.for_player(1)):
                            error_message = self.battle_1_n_n(
                                quest_list=task["task_args"]["solo_quests_1"],
                                extra_title=f"多线程单人",
                                need_lock=True)
                        completed = error_message is None
                    finally:
                        SIGNAL.PRINT_TO_UI.emit("", time=False, log_route=route,
                                                parallel_event="end" if completed else "cancel")
                    if error_message:
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "双暴卡":
                    self.batch_use_items_double_card(
                        player=task["task_args"]["player"],
                        max_times=task["task_args"]["max_times"],
                        multiplier=task["task_args"].get("multiplier", 2),
                    )
                    main_task_active = True

                case "巅峰对决扫荡":
                    self.batch_world_boss_sweep(player=task["task_args"]["player"])
                    main_task_active = True
                    active_singleton = False

                case "刷新游戏":
                    if error_message := self.batch_reload_game(
                        player=task["task_args"]["player"],
                    ):
                        return main_task_active, active_singleton, error_message

                case "清背包":
                    if error_message := self.batch_delete_items(player=task["task_args"]["player"]):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "兑换暗晶":
                    if error_message := self.batch_dark_crystal(player=task["task_args"]["player"]):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "魔塔买次数":
                    if error_message := self.batch_buy_magic_tower_times(
                        player=task["task_args"]["player"],
                        buy_times=task["task_args"].get("buy_times", 1),
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case '分解宝石':
                    if error_message := self.batch_disenchant_gem(player=task["task_args"]["player"]):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "领取任务奖励":
                    all_quests = {
                        "normal": "普通任务",
                        "guild": "公会任务",
                        "spouse": "情侣任务",
                        "offer_reward": "悬赏任务",
                        "food_competition": "美食大赛",
                        "monopoly": "大富翁",
                        "camp": "营地任务",
                        "magic_tower": "魔塔",
                    }
                    self.batch_receive_all_quest_rewards(
                        player=task["task_args"]["player"],
                        quests=[v for k, v in all_quests.items() if task["task_args"].get(k, False)]
                    )
                    main_task_active = True
                    active_singleton = False

                case "签到":
                    # 领取温馨礼包(可选)
                    self.batch_get_warm_gift(player=task["task_args"]["player"])
                    # 日氪(可选)
                    if error_message := self.batch_top_up_money(player=task["task_args"]["player"]):
                        return main_task_active, active_singleton, error_message
                    # 常规日常签到
                    if error_message := self.batch_sign_in(player=task["task_args"]["player"]):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "浇水施肥摘果":
                    if error_message := self.batch_fed_and_watered(
                        player=task["task_args"]["player"]
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "公会任务":
                    if error_message := self.guild_or_spouse_quest(
                        text_="公会任务",
                        quest_mode="公会任务",
                        global_plan_active=task["task_args"]["global_plan_active"],
                        deck=task["task_args"]["deck"],
                        battle_plan_1p=task["task_args"]["battle_plan_1p"],
                        battle_plan_2p=task["task_args"]["battle_plan_2p"],
                        battle_plan_tweak=task["task_args"].get("battle_plan_tweak", None),
                        stage=task["task_args"]["cross_server"],
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "情侣任务":
                    if error_message := self.guild_or_spouse_quest(
                        text_="情侣任务",
                        quest_mode="情侣任务",
                        global_plan_active=task["task_args"]["global_plan_active"],
                        deck=task["task_args"]["deck"],
                        battle_plan_1p=task["task_args"]["battle_plan_1p"],
                        battle_plan_2p=task["task_args"]["battle_plan_2p"],
                        battle_plan_tweak=task["task_args"].get("battle_plan_tweak", None),
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "使用消耗品":
                    self.batch_use_bag_consumables(
                        player=task["task_args"]["player"],
                        open_thirteen_spice=task["task_args"].get("open_thirteen_spice") is True,
                    )
                    main_task_active = True
                    active_singleton = False

                case "强卡器":
                    from function.card_enhancer.runtime.run_control import RunControl
                    from function.card_enhancer.task import run_task

                    # 双人和旧任务沿用已启用窗口去重。单选 2P 不可在缺少窗口时改为消耗 1P 的卡。
                    players = self.enhancer_players
                    if players is None:
                        selected = task["task_args"].get("player", [1, 2])
                        if selected not in ([1, 2], [2, 1]):
                            players = tuple(selected) if selected in ([1], [2]) else ()
                    control = RunControl()
                    with self._enhancer_lock:
                        if self._enhancer_stop_requested or self._stop_after_enhancer:
                            break
                        self._enhancer_control = control
                    details_link = '<a href="faa:enhancement-details">FAA强卡 → 强化详情</a>'

                    SIGNAL.PRINT_TO_UI.emit(text="[强卡器] 开始运行。", color_level=1)
                    SIGNAL.PRINT_TO_UI.emit(text=f"请到 {details_link} 查看。", color_level=9)
                    try:
                        completed = run_task(
                            self.faa_dict, self.opt, task["task_args"].get("enhancement_plan_uuid"), control,
                            self.signal_card_enhancer_event.emit, player_selection=players,
                            save_images=self.enhancer_save_images, snapshot=self.enhancer_snapshot)
                        self._stop_after_enhancer = not completed
                    finally:
                        with self._enhancer_lock:
                            self._enhancer_control = None
                        SIGNAL.PRINT_TO_UI.emit(text="[强卡器] 结束运行。", color_level=1)
                    if not completed or self._enhancer_stop_requested:
                        return main_task_active, active_singleton, None
                    main_task_active = True
                    active_singleton = False

                case "扫描公会贡献":
                    self.batch_scan_guild_info(
                        player=task["task_args"]["player"],  # player = 1 or 2
                    )

                case "查漏补缺":
                    if error_message := self.checking_undo(player=task["task_args"]["player"], ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case '拓展脚本':
                    self.extension_addon(
                        script_path=task["task_args"]["script_path"],
                        loop_times=task["task_args"]["loop_times"],
                        player=task["task_args"]["player"]
                    )
                    main_task_active = True
                    active_singleton = False

                case "美食大赛":
                    if error_message := self.auto_food():
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "跨服刷威望":
                    if error_message := self.batch_loop_cross_server(
                        player=task["task_args"]["player"],
                        deck=1,
                        name="威望"):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "扫描任务列表":
                    all_quests = {
                        "scan": "扫描",
                        "battle": "刷关"
                    }
                    if error_message := self.batch_scan_all_task(
                        player=task["task_args"]["player"],
                        quests=[v for k, v in all_quests.items() if task["task_args"][k]]
                    ):
                        return main_task_active, active_singleton, error_message
                    main_task_active = True
                    active_singleton = False

                case "自建房战斗":
                    if error_message := self.easy_battle(
                        text_="自建房战斗",
                        stage_id=task["task_args"]["stage_id"],
                        player=task["task_args"]["player"],
                        max_times=int(task["task_args"]["max_times"]),
                        global_plan_active=task["task_args"]["global_plan_active"],
                        deck=task["task_args"]["deck"],
                        battle_plan_1p=task["task_args"]["battle_plan_1p"],
                        battle_plan_2p=task["task_args"]["battle_plan_2p"],
                        dict_exit={
                            "other_time_player_a": [],
                            "other_time_player_b": [],
                            "last_time_player_a": [],
                            "last_time_player_b": []
                        },
                        is_cu=True
                    ):
                        return main_task_active, active_singleton, error_message
                    active_singleton = True
                case "任务序列":
                    main_task_active, in_active_singleton, error_message = self.task_sequence(
                        text_="嵌套任务序列",
                        task_begin_id=task["task_args"]["sequence_integer"],
                        task_sequence_uuid=task["task_args"]["task_sequence_uuid"],
                        log_depth=log_depth + 1)
                    if error_message:
                        return main_task_active, active_singleton, error_message
                    if self._stop_after_enhancer or self._enhancer_stop_requested:
                        return main_task_active, active_singleton, None
                    active_singleton = active_singleton and in_active_singleton
                case _:
                    # 记录错误日志
                    error_msg = f"[任务序列执行] json中包含了未识别的任务类型: {task['task_type']}, 请注意"
                    SIGNAL.PRINT_TO_UI.emit(text=error_msg, color_level=3)
                    # 此操作不直接return 不影响其他执行

        # 只有主序列正常完成才进入收尾阶段，嵌套结束、手动停止和失败不显示完成标题。
        if log_depth == 0 and not (self._stop_after_enhancer or self._enhancer_stop_requested):
            SIGNAL.PRINT_TO_UI.emit("任务序列完成｜收尾工作", time=False, task_heading=True)
        self.model_end_print(text=text_)
        return main_task_active, active_singleton, None

    def checking_undo(self, player: list[int] | None = None) -> str | None:

        title_text = "查漏补缺"

        player = self.check_player(title=title_text, player=player)

        self.model_start_print(text=title_text)
        # 创建进程 -> 开始进程 -> 阻塞主进程
        if 1 in player:
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[1].check_not_doing,
                name="1P Thread - CheckingNotDoing",
                kwargs={})
            self.thread_1p.start()

        if (1 in player) and (2 in player):
            sleep(0.333)

        if 2 in player:
            self.thread_2p = ThreadWithException(
                target=self.faa_dict[2].check_not_doing,
                name="2P Thread - CheckingNotDoing",
                kwargs={})
            self.thread_2p.start()

        quest_list_1 = []
        quest_list_2 = []
        reputation_max_1 = False
        reputation_max_2 = False
        completed_fertilization_1 = False
        completed_fertilization_2 = False

        if 1 in player:
            quest_list_1, reputation_max_1, reputation_now_img_1, completed_fertilization_1 = self.thread_1p.get_return_value()
        if 2 in player:
            quest_list_2, reputation_max_2, reputation_now_img_2, completed_fertilization_2 = self.thread_2p.get_return_value()

        # 合并两个玩家查出的公会补刷任务, 去掉重复任务。
        quest_list = quest_list_1 + [i for i in quest_list_2 if i not in quest_list_1]

        # 再执行公会任务
        if quest_list:
            if error_message := self.battle_1_n_n(quest_list=quest_list):
                return error_message
            # 创建进程 -> 开始进程 -> 阻塞主进程
            if 1 in player:
                self.thread_1p = ThreadWithException(
                    target=self.faa_dict[1].check_task_of_guild,
                    name="1P Thread - CheckingUndo",
                    kwargs={})
                self.thread_1p.start()

            if 1 in player and 2 in player:
                sleep(0.333)

            if 2 in player:
                self.thread_2p = ThreadWithException(
                    target=self.faa_dict[2].check_task_of_guild,
                    name="2P Thread - CheckingUndo",
                    kwargs={})
                self.thread_2p.start()
            if 1 in player:
                quest_list_1, _ = self.thread_1p.get_return_value()
                if len(quest_list_1) > 0:
                    SIGNAL.DIALOG.emit(
                        title="查漏补缺报告",
                        text=f"1p仍然存在未完成刷关任务，可能为缺乏指定卡片/方案缺失/刷关失败，请检查\n")
                else:
                    CUS_LOGGER.warning(f"1p完成公会任务查漏补缺")
            if 2 in player:
                quest_list_2, _ = self.thread_2p.get_return_value()
                if len(quest_list_2) > 0:
                    SIGNAL.DIALOG.emit(
                        title="查漏补缺报告",
                        text=f"2p仍然存在未完成刷关任务，可能为缺乏指定卡片/方案缺失/刷关失败，请检查\n")
                else:
                    CUS_LOGGER.warning(f"2p完成公会任务查漏补缺")

        # 未完成施肥的则进行施肥

        if 1 in player and completed_fertilization_1:
            self.thread_1p = ThreadWithException(
                target=self.faa_dict[1].fed_and_watered,
                name=f"1P Thread - FedAndWatered",
                kwargs={})
            self.thread_1p.start()
            self.thread_1p.join()
        if 2 in player and completed_fertilization_2:
            self.thread_2p = ThreadWithException(
                target=self.faa_dict[2].fed_and_watered,
                name=f"2P Thread - FedAndWatered",
                kwargs={})
            self.thread_2p.start()
            self.thread_2p.join()

        if ((1 in player) and (not reputation_max_1)) or ((2 in player) and (not reputation_max_2)):
            def is_reputation_completed() -> bool:
                """
                检查本次需要查漏补缺的玩家是否已经刷满声望.

                注意:
                    这里的 player 表示本次任务指定检查的玩家.
                    实际战斗仍允许带上另一个账号协助作战, 例如 player=[2] 时 now_player=[2, 1].
                    因此声望完成判定不能把未指定检查的玩家也算进去, 否则单 1P 查漏时会被 2P 的默认状态拖住.

                Returns:
                    bool: 本次指定检查的玩家是否都已经刷满声望。
                """
                return ((1 not in player) or reputation_max_1) and ((2 not in player) or reputation_max_2)

            def build_bounty_quest(max_stage: int) -> list[dict]:
                """
                构建一次声望悬赏补刷任务.

                Args:
                    max_stage: 声望悬赏关卡, 对应 OR-0-1 ~ OR-0-4。

                Returns:
                    list[dict]: 可直接传给 battle_1_n_n 的单场补刷任务。
                """
                return [{
                    "player": now_player,
                    "need_key": True,
                    "global_plan_active": True,
                    "deck": 0,
                    "battle_plan_1p": "00000000-0000-0000-0000-000000000000",
                    "battle_plan_2p": "00000000-0000-0000-0000-000000000001",
                    "stage_id": "OR-0-" + str(max_stage),
                    "max_times": 1,
                    "dict_exit": {
                        "other_time_player_a": [],
                        "other_time_player_b": [],
                        "last_time_player_a": ["竞技岛"],
                        "last_time_player_b": ["竞技岛"]}
                }]

            def start_bounty_check_threads() -> None:
                """
                对仍未刷满声望的指定玩家启动悬赏状态复查线程.

                已刷满或未被本次查漏指定的玩家不会重复检查。
                """
                if 1 in player and (not reputation_max_1):
                    self.thread_1p = ThreadWithException(
                        target=self.faa_dict[1].check_task_of_bounty,
                        name="1P Thread - CheckingBounty",
                        kwargs={})
                    self.thread_1p.start()

                if 1 in player and 2 in player and (not reputation_max_1) and (not reputation_max_2):
                    sleep(0.333)

                if 2 in player and (not reputation_max_2):
                    self.thread_2p = ThreadWithException(
                        target=self.faa_dict[2].check_task_of_bounty,
                        name="2P Thread - CheckingBounty",
                        kwargs={})
                    self.thread_2p.start()

            def update_bounty_status(max_stage: int | None = None, compare_with_before: bool = False) -> bool:
                """
                回收悬赏状态复查线程结果, 并更新声望是否刷满.

                Args:
                    max_stage: 当前测试的声望悬赏关卡, 仅用于生成失败提示。
                    compare_with_before: 是否和本轮刷关前的声望截图对比。

                Returns:
                    bool: True 表示本轮刷关后声望没有变化, 需要尝试更低一级的声望悬赏关卡。
                """
                nonlocal reputation_max_1, reputation_max_2, reputation_now_img_1, reputation_now_img_2

                should_try_lower_stage = False

                if 1 in player and (not reputation_max_1):
                    new_reputation_max, new_reputation_now = self.thread_1p.get_return_value()
                    if new_reputation_max:  # 检查声望是否打满
                        reputation_max_1 = new_reputation_max
                    elif compare_with_before:
                        # 查找声望对比原来是否改变
                        status, _ = match_p_in_w(
                            template=new_reputation_now,
                            source_img=reputation_now_img_1,
                            match_tolerance=0.95,
                            test_show=False
                        )
                        if status == 2:  # 声望没有变化
                            SIGNAL.DIALOG.emit(
                                title="查漏补缺报告",
                                text=f"1p声望悬赏第{max_stage}关失败，请自行检查\n")
                            should_try_lower_stage = True
                        else:
                            reputation_now_img_1 = new_reputation_now
                    else:
                        reputation_now_img_1 = new_reputation_now

                if 2 in player and (not reputation_max_2):
                    new_reputation_max, new_reputation_now = self.thread_2p.get_return_value()
                    if new_reputation_max:
                        reputation_max_2 = new_reputation_max
                    elif compare_with_before:
                        status, _ = match_p_in_w(
                            template=new_reputation_now,
                            source_img=reputation_now_img_2,
                            match_tolerance=0.95,
                            test_show=False
                        )
                        if status == 2:
                            SIGNAL.DIALOG.emit(
                                title="查漏补缺报告",
                                text=f"2p声望悬赏第{max_stage}关失败，请自行检查\n")
                            should_try_lower_stage = True
                        else:
                            reputation_now_img_2 = new_reputation_now
                    else:
                        reputation_now_img_2 = new_reputation_now

                return should_try_lower_stage

            now_player = [2, 1] if 2 in player else [1]

            # 步骤1 从高到低测出最高声望可能关卡
            for max_stage in [4, 3, 2, 1]:
                if error_message := self.battle_1_n_n(quest_list=build_bounty_quest(max_stage=max_stage)):
                    return error_message
                start_bounty_check_threads()
                if update_bounty_status(max_stage=max_stage, compare_with_before=True):
                    continue
                break

            # 步骤2 多次刷关 直到打满
            count = 0
            MaxBountyTime = 11
            while (not is_reputation_completed()) and count < MaxBountyTime:
                if error_message := self.battle_1_n_n(quest_list=build_bounty_quest(max_stage=max_stage)):
                    return error_message
                count += 1
                # 打完一把检查是否声望满了
                start_bounty_check_threads()
                update_bounty_status()

            if not is_reputation_completed():
                # 有个不大不小的奇妙bug，当背包满了的时候，会导致无法领取奖励，进而使悬赏刷关无法跳转
                SIGNAL.DIALOG.emit(
                    title="查漏补缺报告",
                    text=f"声望刷取次数过多，请自行检查\n")
            else:
                CUS_LOGGER.warning(f"声望刷满任务完成")

        self.model_end_print(text=title_text)

    def auto_food(self) -> str | None:

        def a_round():
            """
            一轮美食大赛战斗
            :return: 是否还有大赛任务，以及登录失败原因；正常执行时原因为 None。
            """

            quest_list = []
            for player, faa in self.faa_dict.items():
                SIGNAL.PRINT_TO_UI.emit(text=f"[全自动大赛] [{player}P] 文字识别结果如下: ", color_level=2)
                quest_list.extend(faa.match_quests(mode="美食大赛-新"))

            if not quest_list:
                SIGNAL.PRINT_TO_UI.emit(text=f"[全自动大赛] 识别不到任何任务, 已完成")
                return False, None

            # 去重两边都一毛一样的双人任务
            unique_data = []
            for quest in quest_list:
                if quest not in unique_data:
                    unique_data.append(quest)
            quest_list = unique_data

            def is_team_quest(quest):
                """按大赛任务要求和关卡玩法判断是否需要组队。"""
                return len(quest["player"]) > 1 or _requires_two_battle_players(quest["stage_id"])

            # 无法组队的任务只用于展示，不进入候选或创建尝试计数。
            team_available = _has_two_battle_players(self.faa_dict)
            unavailable_tag = "需要双人组队，本次已跳过"

            # 初始化尝试次数记录
            quest_list_will_do = []
            for quest in quest_list:
                if not team_available and is_team_quest(quest):
                    quest["tag"] = unavailable_tag
                    continue
                quest_key = (str(quest["player"]), quest["quest_text"])
                if self.auto_food_try_count_dict.setdefault(quest_key, 0) < 3:
                    quest_list_will_do.append(quest)
                else:
                    quest["tag"] = "禁用, 尝试过多"

            CUS_LOGGER.info("[全自动大赛] 去除 **多次尝试禁用** 任务后, 列表如下:")
            for quest in quest_list_will_do:
                CUS_LOGGER.info(quest)

            # 全部单人任务
            solo_quests = [quest for quest in quest_list_will_do if not is_team_quest(quest)]
            # 全部双人任务
            multi_player_quests = [quest for quest in quest_list_will_do if is_team_quest(quest)]

            if solo_quests:
                quest_list_will_do = solo_quests
                for quest in multi_player_quests:
                    quest["tag"] = "暂时跳过, 先做单人任务"
            else:
                if multi_player_quests:
                    quest_list_will_do = multi_player_quests
                    # 找到 stage_id 最小的任务, 并只执行该关卡对应的双人任务, 以减少次数
                    min_stage_id = quest_list_will_do[0]["stage_id"]
                    quest_list_min_stage_id = [
                        quest for quest in quest_list_will_do if quest["stage_id"] == min_stage_id]
                    # 找到限制条件最多的任务, 以减少次数
                    quest_list_min_stage_id = [max(
                        quest_list_min_stage_id, key=lambda x: len(x["ban_card_list"]) if x["ban_card_list"] else 0)]
                    # 关卡id更大的任务打tag 先不做它
                    for quest in quest_list_will_do:
                        if quest not in quest_list_min_stage_id:
                            quest["tag"] = "暂时跳过, 先做关卡id小的任务"
                    quest_list_will_do = quest_list_min_stage_id
            # 记录 尝试次数
            for quest in quest_list_will_do:
                quest_key = (str(quest["player"]), quest["quest_text"])
                self.auto_food_try_count_dict[quest_key] += 1

            # 生成输出的文本
            texts_list = []
            for i in range(len(quest_list)):
                quest = quest_list[i]

                if is_team_quest(quest):
                    player_text = "组队"
                else:
                    player_text = f"单人{quest['player'][0]}P"

                text_parts = [
                    f"[全自动大赛] 事项{i + 1}",
                    f"{player_text}",
                    f"{quest['stage_id']}",
                    "用钥匙" if quest["need_key"] else "无钥匙",
                    f"{quest['max_times']}次",
                ]

                quest_card = quest.get("quest_card", None)
                if quest_card:
                    text_parts.append(f"带卡:{quest_card}")

                ban_card_list = quest.get("ban_card_list", None)
                if ban_card_list:
                    text_parts.append(f"禁卡:{ban_card_list}")

                max_card_num = quest.get("max_card_num", None)
                if max_card_num:
                    text_parts.append(f"限数:{max_card_num}")

                vase_num = quest.get("vase_player", None)
                if vase_num:
                    text_parts.append(f"设置为花瓶的玩家:{vase_num}p")

                quest_tag = quest.get("tag", "即将执行")
                if quest_tag != unavailable_tag and "暂时跳过" not in quest_tag:
                    # 输出尝试次数
                    quest_try_times = self.auto_food_try_count_dict[(str(quest["player"]), quest["quest_text"])]
                    text_parts.append(f"尝试次数:{quest_try_times}/3")
                text_parts.append(f"{quest_tag}")

                text = ",".join(text_parts)
                texts_list.append(text)

            # 输出识别结果
            SIGNAL.PRINT_TO_UI.emit(text="[全自动大赛] 步骤: 识别任务目标, 已完成, 结果如下:", color_level=2)
            for text in texts_list:
                SIGNAL.PRINT_TO_UI.emit(text=text, color_level=2)

            if not quest_list_will_do:
                SIGNAL.PRINT_TO_UI.emit(text="[全自动大赛] 无可执行任务，结束本次调度", color_level=1)
                return False, None

            # 双线程单人 or 单线程双人启动
            if solo_quests:

                solo_quests_1 = [quest for quest in quest_list_will_do if 1 in quest.get('player', [])]
                solo_quests_2 = [quest for quest in quest_list_will_do if 2 in quest.get('player', [])]

                if solo_quests_1 and solo_quests_2:
                    self.signal_start_todo_2_battle.emit({
                        "quest_list": solo_quests_2,
                        "extra_title": "多线程单人] [2P",
                        "need_lock": True
                    })
                    if error_message := self.battle_1_n_n(
                        quest_list=solo_quests_1,
                        extra_title="多线程单人] [1P",
                        need_lock=True):
                        return False, error_message
                else:
                    if error_message := self.battle_1_n_n(quest_list=quest_list_will_do):
                        return False, error_message

            else:
                if error_message := self.battle_1_n_n(quest_list=quest_list_will_do):
                    return False, error_message

            return True, None

        def auto_food_main():
            text_ = "全自动大赛"
            self.model_start_print(text=text_)

            # 先领一下已经完成的大赛任务
            for faa in self.faa_dict.values():
                faa.action_receive_quest_rewards(mode="美食大赛")

            # 重置美食大赛任务 ban dict
            # 用于防止缺乏钥匙/次数时无限重复某些关卡, key: (player: int, quest_text: str), value: int
            self.auto_food_try_count_dict = {}

            i = 0
            while True:
                i += 1
                SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 第{i}次循环，开始", color_level=1)

                round_result, error_message = a_round()
                if error_message:
                    return error_message

                SIGNAL.PRINT_TO_UI.emit(text=f"[{text_}] 第{i}次循环，结束", color_level=1)
                if not round_result:
                    break

            self.model_end_print(text=text_)

        return auto_food_main()

    """
    自定义脚本 - FAA自动化拓展插件
    """

    def extension_addon(self, script_path, loop_times, player):

        SIGNAL.PRINT_TO_UI.emit(
            text=rf"插件脚本: {script_path}, 角色: {player}, 次数: {loop_times}, 开始执行!", color_level=2)

        for p in player:
            g_name = self.opt['base_settings']['game_name']
            p_name = self.opt["base_settings"][f"name_{p}p"]
            window_name = f"{p_name} | {g_name}" if p_name else g_name
            if p == 1:
                self.thread_1p = ExecuteThread(window_name=window_name, configs_path=script_path, loop_times=loop_times)
                self.thread_1p.start()
                self.thread_1p.join()
            elif p == 2:
                self.thread_2p = ExecuteThread(window_name=window_name, configs_path=script_path, loop_times=loop_times)
                self.thread_2p.start()
                self.thread_2p.join()

        SIGNAL.PRINT_TO_UI.emit(
            text=f"插件脚本: {script_path}, 角色: {player}, 次数: {loop_times}, 完成执行!", color_level=2)

    """
    主要线程
    """

    def set_extra_opt_and_start(self, extra_opt):
        self.extra_opt = extra_opt
        self.start()

    def run(self):
        """线程执行主体"""

        # 判断是运行任务序列还是方案
        if self.todo_id == 1:
            # 运行任务序列
            # 尝试启动360游戏大厅和对应的小号
            self.start_360()
            SIGNAL.PRINT_TO_UI.emit("每一个大类的任务开始前均会重启游戏以防止bug...")

            self.remove_outdated_log_images()
            main_task_active, active_singleton, error_message = self.task_sequence(
                text_="主序列",
                task_begin_id=1,
                task_sequence_uuid=self.task_sequence_uuid, tasks=self.temporary_tasks)
            if self._enhancer_stop_requested:
                return
            if self._stop_after_enhancer:
                SIGNAL.END.emit()
                return
            if error_message:
                self.signal_task_failed.emit(error_message)
                return

            if main_task_active:
                if self.opt["login_settings"]["login_close_settings"]:
                    SIGNAL.PRINT_TO_UI.emit(
                        text="[开关游戏大厅] 任务全部完成, 关闭360游戏大厅对应窗口, 降低系统负载.",
                        color_level=1
                    )
                    self.close_360()
                else:
                    if self.opt["advanced_settings"]["end_exit_game"]:
                        SIGNAL.PRINT_TO_UI.emit(text="任务全部完成, 刷新返回登录界面, 降低系统负载.", color_level=1)
                        self.batch_click_final_refresh_btn()
                    else:
                        SIGNAL.PRINT_TO_UI.emit(
                            text="[推荐] 进阶功能中, 可设置完成所有任务后, 关闭360游戏大厅对应窗口 or 返回登录页, 降低系统负载.",
                            color_level=1)
            else:
                if active_singleton:
                    SIGNAL.PRINT_TO_UI.emit(
                        text="您启动了完成后操作, 但仅运行了自建房对战, 故不进行任何操作",
                        color_level=1)
                else:
                    SIGNAL.PRINT_TO_UI.emit(text="您启动了完成后操作, 但并未运行任务, 故不进行任何操作", color_level=1)

            # 全部完成了发个信号
            SIGNAL.END.emit()
        elif self.todo_id == 2:
            # 运行方案
            if error_message := self.run_thread_2():
                self.signal_task_failed.emit(error_message)

    def run_thread_2(self) -> str | None:
        """多线程作战时的第二线程, 负责2P"""

        with use_log_route(self.extra_opt.get("log_route")):
            error_message = self.battle_1_n_n(
                quest_list=self.extra_opt["quest_list"],
                extra_title=self.extra_opt["extra_title"],
                need_lock=self.extra_opt["need_lock"])
        self.extra_opt = None
        return error_message

    def start_360(self):

        handles = {
            player: faa_get_handle(channel=faa.channel, mode="360")
            for player, faa in self.faa_dict.items()
        }

        def start_one(pid, game_id, account_id, executable_path, wait_sleep_time):

            if not ((handles[pid] is None) or (handles[pid] == 0)):
                return

            if account_id == 0:
                return

            args = ["-action:opengame", f"-gid:{game_id}", f"-gaid:{account_id}"]
            if not start_software_with_args(executable_path, *args):
                SIGNAL.PRINT_TO_UI.emit(text=f"[控制游戏大厅] {pid}P 启动失败，请检查大厅路径及权限。", color_level=1)
                return
            self.sleep(wait_sleep_time)

            SIGNAL.PRINT_TO_UI.emit(text=f"[控制游戏大厅] 已请求启动 {pid}P 游戏大厅。", color_level=1)

        if not self.opt["login_settings"]["login_open_settings"]:
            return

        only_one_role = (
            2 not in handles or
            self.opt["login_settings"]["first_num"] == self.opt["login_settings"]["second_num"] or
            self.opt["base_settings"]["name_1p"] == self.opt["base_settings"]["name_2p"]
        )

        # 所有需要开启的窗口都已经开启
        if (handles[1] is not None) and (handles[1] != 0):
            if not only_one_role:
                if (handles[2] is not None) and (handles[2] != 0):
                    SIGNAL.PRINT_TO_UI.emit(
                        text="[控制游戏大厅] 已激活本功能, 但检测到所有窗口均已开启, 跳过步骤~",
                        color_level=1
                    )
                    return False

        SIGNAL.PRINT_TO_UI.emit(
            text="[控制游戏大厅] 已激活本功能, 且有若干小号窗口未开启, 开始执行...",
            color_level=1
        )

        start_one(
            pid=1,
            game_id=1,
            account_id=self.opt["login_settings"]["first_num"],
            executable_path=self.opt["login_settings"]["login_path"],
            wait_sleep_time=1
        )

        if only_one_role:
            # 只有一个小号
            return

        start_one(
            pid=2,
            game_id=1,
            account_id=self.opt["login_settings"]["second_num"],
            executable_path=self.opt["login_settings"]["login_path"],
            wait_sleep_time=5
        )

    def close_360(self):

        for faa in self.faa_dict.values():
            # 关闭所有小号窗口
            window_title = faa.channel
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{window_title}] 的窗口, 开始")
            close_software_by_title(window_title=window_title)
            time.sleep(1)
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{window_title}] 的窗口, 成功")

        _, sub_window_titles = get_path_and_sub_titles()

        if len(sub_window_titles) == 1 and sub_window_titles[0] == "360游戏大厅":
            # 只有一个360大厅主窗口, 鲨了它
            window_title = "360游戏大厅"
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{window_title}] 的窗口, 开始")
            close_software_by_title("360游戏大厅")
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{window_title}] 的窗口, 成功")
            # 等待悄悄打开的360后台 准备一网打尽
            time.sleep(2)

        if len(sub_window_titles) == 0:
            # 不再有窗口了, 可以直接根据软件名称把后台杀干净
            software_name = "360Game.exe"
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{software_name}] 的应用程序下的所有窗口, 开始")
            close_all_software_by_name(software_name=software_name)
            CUS_LOGGER.debug(f"[操作游戏大厅] 关闭名称为: [{software_name}] 的应用程序下的所有窗口, 成功")
