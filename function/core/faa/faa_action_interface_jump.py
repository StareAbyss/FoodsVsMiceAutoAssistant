import random
import time
from typing import TYPE_CHECKING

import numpy as np

from function.common.bg_img_match import loop_match_p_in_w, match_p_in_w
from function.common.bg_img_screenshot import capture_image_png
from function.globals import g_resources, SIGNAL
from function.globals.g_resources import RESOURCE_P
from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER
from function.scattered.match_ocr_text.get_stage_name_by_ocr import screen_get_stage_name

if TYPE_CHECKING:
    from function.core.faa.faa_mix import FAA


# 龙渊入口的识图范围为实测模板位置四周各扩 10 像素。
LONGYUAN_STAGE_ENTRY_RANGES = {
    "1": [332, 95, 404, 160],
    "2": [314, 167, 388, 233],
    "3": [176, 186, 266, 268],
    "4": [131, 297, 204, 363],
    "5": [208, 345, 281, 411],
    "6": [255, 274, 349, 358],
    "7": [380, 335, 452, 401],
    "8": [423, 263, 495, 327],
    "9": [499, 206, 573, 271],
    "10": [572, 246, 644, 312],
    "11": [672, 172, 762, 253],
}
# 不同关卡的完整气泡共用外框和角标，需提高阈值以排除仅外观相近的入口。
LONGYUAN_STAGE_ENTRY_TOLERANCE = 0.97


def _exit_world_boss_if_offseason(faa: "FAA") -> bool:
    """识别当前角色的巅峰对决「查看」按钮，命中后尝试关闭展示页并返回 True。"""
    status, _ = match_p_in_w(
        source_handle=faa.handle,
        source_root_handle=faa.handle_360,
        source_range=[722, 484, 804, 532],
        template=RESOURCE_P["world_boss"]["offseason_view.png"],
        match_tolerance=0.985,
    )
    if status != 2:
        return False

    if not loop_match_p_in_w(
        source_handle=faa.handle,
        source_root_handle=faa.handle_360,
        source_range=[906, 0, 950, 43],
        template=RESOURCE_P["world_boss"]["sweep"]["close_home.png"],
        match_tolerance=0.985,
        match_failed_check=2,
        click=True,
    ):
        faa.print_warning("[巅峰对决] 未能关闭休赛季页面")
    return True


class FAAActionInterfaceJump:

    def action_exit(self: "FAA", mode: str = "None", raw_range=None) -> None:
        """
        游戏中的各种退出操作
        "普通红叉"
        "回到上一级"
        "竞技岛"
        "关闭悬赏窗口"
        "美食大赛领取"
        "游戏内退出"
        """
        handle = self.handle
        handle_360 = self.handle_360
        print_error = self.print_error
        receive_quest_rewards = self.action_receive_quest_rewards

        if raw_range is None:
            raw_range = [0, 0, 950, 600]

        if mode == "回到上一级":
            self.action_bottom_menu(mode="后退")

        if mode == "普通红叉":
            find = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=raw_range,
                template=RESOURCE_P["common"]["退出.png"],
                match_failed_check=5,
                after_sleep=1.5,
                click=True)
            if not find:
                find = loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=raw_range,
                    template=RESOURCE_P["common"]["退出_被选中.png"],
                    match_failed_check=5,
                    after_sleep=1.5,
                    click=True)
                if not find:
                    print_error(text="未能成功找到右上红叉以退出!前面的步骤有致命错误!")

        if mode == "竞技岛":
            self.action_bottom_menu(mode="跳转_竞技场")

        if mode == "关闭悬赏窗口":
            # 有被选中和未选中两种图标
            result = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=raw_range,
                template=RESOURCE_P["common"]["悬赏任务_退出_未选中.png"],
                match_tolerance=0.99,
                match_failed_check=3,
                after_sleep=1.5,
                click=True)
            if not result:
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=raw_range,
                    template=RESOURCE_P["common"]["悬赏任务_退出_被选中.png"],
                    match_tolerance=0.99,
                    match_failed_check=3,
                    after_sleep=1.5,
                    click=True)

        if mode == "美食大赛领取":
            # 领取奖励
            receive_quest_rewards(mode="美食大赛")

        if mode == "游戏内退出":
            # 游戏内退出
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=925, y=580)
            time.sleep(0.1)

            # 确定游戏内退出
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=455, y=385)
            time.sleep(0.1)

        # 安全时延
        time.sleep(0.25)

    def action_top_menu(self: "FAA", mode: str) -> bool:
        """
        点击上方菜单栏, 包含:
        VIP签到|X年活动|塔罗寻宝|大地图|大富翁|欢乐假期|每日签到|美食大赛|美食活动|萌宠神殿|跨服远征|月卡福利|龙渊除厄
        其中跨服会跳转到二区
        :return bool 是否进入成功
        """

        handle = self.handle
        handle_360 = self.handle_360
        print_debug = self.print_debug
        print_warning = self.print_warning

        failed_time = 0
        tar_menu_page = 1
        while True:

            self.action_change_activity_list(serial_num=tar_menu_page)

            find = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[250, 0, 880, 110],
                template=RESOURCE_P["common"]["顶部菜单"]["{}.png".format(mode)],
                match_failed_check=3,
                after_sleep=0.2,
                click=True)
            if find:
                print_debug(text="[顶部菜单] [{}] 3s内跳转成功".format(mode))
                break
            else:
                tar_menu_page = 1 if tar_menu_page == 2 else 2
                failed_time += 1

            if failed_time == 5:
                print_warning(text="[顶部菜单] [{}] 3s内跳转失败".format(mode))
                break

        if mode == "跨服远征":

            # 确认已经跨服进房间
            find = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[0, 0, 950, 200],
                template=RESOURCE_P["common"]["跨服副本_ui.png"],
                match_failed_check=10,
                after_sleep=0.2,
                click=False,
            )

            if find:
                # 选2区人少
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=785, y=30)
                time.sleep(0.5)

                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=785, y=85)
                time.sleep(0.5)

        return find

    def action_bottom_menu(self: "FAA", mode: str) -> bool:
        """
        点击下方菜单栏, 包含:任务/后退/背包/跳转_公会任务/跳转_公会副本/跳转_情侣任务/跳转_竞技场/跳转_缘分树
        动作完成后休息 1s
        """

        handle = self.handle
        handle_360 = self.handle_360
        print_warning = self.print_warning

        find = False

        if (
                mode == "任务" or
                mode == "后退" or
                mode == "背包" or
                mode == "公会" or
                mode == '合成屋'
        ):
            find = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[520, 570, 950, 600],
                template=RESOURCE_P["common"]["底部菜单"]["{}.png".format(mode)],
                match_tolerance=0.99,
                match_failed_check=3,
                after_sleep=1,
                click=True)

        if (
                mode == "跳转_公会任务" or
                mode == "跳转_公会副本" or
                mode == "跳转_情侣任务" or
                mode == "跳转_竞技场" or
                mode == "跳转_缘分树"
        ):
            loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[520, 530, 950, 600],
                template=RESOURCE_P["common"]["底部菜单"]["跳转.png"],
                match_failed_check=3,
                after_sleep=0.5,
                click=True)
            find = loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[520, 170, 950, 600],
                template=RESOURCE_P["common"]["底部菜单"]["{}.png".format(mode)],
                match_failed_check=3,
                after_sleep=1,
                click=True)

        if not find:
            print_warning(text="[底部菜单] [{}] 3s内跳转失败".format(mode))

        return find

    def _get_activity_list_page(self: "FAA") -> int | None:
        """从同一帧识别活动清单页。世界地图图标可见时，才能确认第三页为空。"""
        image = capture_image_png(handle=self.handle, root_handle=self.handle_360, raw_range=[0, 0, 950, 110])
        templates = RESOURCE_P["common"]["顶部菜单"]
        for page, markers in ((1, ("每日签到.png", "VIP签到.png")), (2, ("举报.png", "萌宠神殿.png"))):
            for marker in markers:
                status, _ = match_p_in_w(
                    source_img=image, source_range=[250, 0, 800, 110], template=templates[marker])
                if status == 2:
                    return page
                if status == 0:
                    return None
        status, _ = match_p_in_w(
            source_img=image, source_range=[795, 0, 880, 110], template=templates["大地图.png"])
        return 3 if status == 2 else None

    def action_change_activity_list(self: "FAA", serial_num: int) -> bool:
        """切换顶部活动清单到指定页。第三页收起活动图标，适合在地图上选关。"""
        if serial_num not in (1, 2, 3):
            self.print_warning(text=f"[顶部菜单] 不支持的活动清单页码: {serial_num}")
            return False

        def wait_for_page(expected_page=None):
            """等待动作队列和画面刷新，忽略不符合下一页顺序的过渡画面。"""
            for attempt in range(5):
                page = self._get_activity_list_page()
                if page is not None and (expected_page is None or page == expected_page):
                    return page
                if attempt < 4:
                    time.sleep(0.2)
            return None

        page = wait_for_page()
        for _ in range(2):
            if page is None or page == serial_num:
                break
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=self.handle, x=785, y=30)
            page = wait_for_page(expected_page=page % 3 + 1)
        if page != serial_num:
            self.print_warning(text=f"[顶部菜单] 未能切换到活动清单第 {serial_num} 页")
        return page == serial_num

    def action_goto_map(self: "FAA", map_id) -> bool:
        """
        用于前往各地图, 0.美味阵, 1.美味岛, 2.火山岛, 3.火山遗迹, 4.浮空岛, 5.海底, 6.太空, 10.营地
        """
        handle = self.handle
        handle_360 = self.handle_360

        # 点击世界地图
        self.action_top_menu(mode="大地图")

        # 点击对应的地图
        find = loop_match_p_in_w(
            source_handle=handle,
            source_root_handle=handle_360,
            source_range=[0, 0, 950, 600],
            template=RESOURCE_P["map"]["{}.png".format(map_id)],
            match_tolerance=0.99,
            match_failed_check=5,
            after_sleep=0.2,
            click=True
        )
        if not find:
            self.print_warning(text=f"[地图跳转] 世界地图中未找到地图 {map_id}")
        return find

    def action_world_boss_sweep(self: "FAA") -> int | None:
        """使用当前角色的扫荡券，填写游戏允许的最大次数并提交一次。

        Returns:
            游戏确认的扫荡次数。无可用次数时为 0，休赛季跳过时为 -1，识图或结算未确认时为 None。
        """
        templates = RESOURCE_P["world_boss"]["sweep"]
        regions = {
            "open": [807, 541, 881, 592],
            "title": [409, 59, 557, 111],
            "plus": [721, 296, 767, 341],
            "zero": [588, 377, 697, 424],
            "start": [589, 415, 703, 464],
            "result": [289, 119, 373, 160],
            "close_panel": [746, 74, 795, 122],
            "close_home": [906, 0, 950, 43],
        }

        def find(name, *, click=False, timeout=0):
            """在世界 BOSS 对应区域内识别控件，点击交给动作队列。"""
            return loop_match_p_in_w(
                source_handle=self.handle,
                source_root_handle=self.handle_360,
                source_range=regions[name],
                template=templates[f"{name}.png"],
                # 计数只差一个字形，常规阈值会将部分非零次数误认成 0。
                match_tolerance=0.998 if name == "zero" else 0.985,
                match_failed_check=timeout,
                click=click,
            )

        def selected_count_image():
            """截取已选次数中的数字，避开随背包券数变化的分母。"""
            return capture_image_png(
                handle=self.handle,
                root_handle=self.handle_360,
                raw_range=[599, 388, 689, 412],
            )[:, :, :3]

        # 扫荡与挑战共用巅峰对决入口。直接打开首页，避免进入战斗房间。
        if _exit_world_boss_if_offseason(self):
            return -1
        if not find("title") and not find("open") and not self.action_top_menu(mode="巅峰对决"):
            self.print_warning("[巅峰对决扫荡] 未找到巅峰对决入口")
            return None

        offseason = False
        try:
            if find("title"):
                # 重新打开面板，让可能由人工设置的次数回到 0。
                find("close_panel", click=True)

            # 首页加载完成后才知道赛季状态，休赛季不会出现扫荡入口。
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                offseason = _exit_world_boss_if_offseason(self)
                if offseason:
                    return -1
                if find("open", click=True):
                    break
            else:
                self.print_warning("[巅峰对决扫荡] 未找到扫荡入口")
                return None

            if not find("title", timeout=5):
                self.print_warning("[巅峰对决扫荡] 未能打开扫荡面板")
                return None
            if not find("zero"):
                self.print_warning("[巅峰对决扫荡] 未能确认扫荡次数已归零")
                return None

            selected = 0
            number_image = selected_count_image()
            selection_deadline = time.monotonic() + 45
            while time.monotonic() < selection_deadline:
                if not find("plus", click=True, timeout=0.8):
                    if selected == 0 and find("title") and find("zero"):
                        return 0
                    self.print_warning("[巅峰对决扫荡] 选择次数时未能确认加号")
                    return None

                # 到达额度或券数上限时加号依然可点，只有扫荡次数是否增加能区分。
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    time.sleep(0.2)
                    updated = selected_count_image()
                    if not np.array_equal(updated, number_image):
                        if not find("title") or not find("start"):
                            self.print_warning("[巅峰对决扫荡] 选择次数时扫荡面板状态发生变化")
                            return None
                        selected += 1
                        number_image = updated
                        break
                else:
                    break
            else:
                self.print_warning("[巅峰对决扫荡] 未能确认已选到最大扫荡次数")
                return None

            if selected == 0:
                if find("title") and find("zero"):
                    return 0
                self.print_warning("[巅峰对决扫荡] 未能确认扫荡面板状态")
                return None

            if not find("title") or find("zero") or not find("start", click=True):
                self.print_warning("[巅峰对决扫荡] 未能确认可提交的扫荡面板")
                return None
            if not find("result", timeout=90):
                # 提交后只有结算能确认结果。超时时不能再次提交，以免重复扣券。
                self.print_warning("[巅峰对决扫荡] 已点击开始，但未确认结算结果")
                return None
            return selected
        finally:
            if not offseason:
                if find("title"):
                    find("close_panel", click=True, timeout=2)
                if find("open", timeout=2) and not find("close_home", click=True, timeout=2):
                    self.print_warning("[巅峰对决扫荡] 未能关闭巅峰对决首页")

    def action_goto_single_magic_tower(self: "FAA") -> bool:
        """进入单人魔塔选层界面，但不选择层数或创建房间。"""
        return self.action_goto_magic_tower(mode="1")

    def action_goto_magic_tower(self: "FAA", mode: str) -> bool:
        """打开魔塔选层界面，模式 1、2、3 分别对应单人、双人、密室。"""

        handle = self.handle

        # 魔塔入口位于海底地图。
        if not self.action_goto_map(map_id=5):
            self.print_warning(text="[魔塔] 前往海底地图失败")
            return False

        # 与常规魔塔跳转保持一致，随机选择一个海底分区。
        random.seed(self.random_seed)
        region_id = random.randint(1, 2)
        time.sleep(5)
        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=803, y=84)
        time.sleep(1)
        T_ACTION_QUEUE_TIMER.add_click_to_queue(
            handle=handle,
            x=779,
            y={1: 85, 2: 110}[region_id],
        )
        time.sleep(5)

        # 进入魔塔总界面
        # 2026-08-18 根据反馈 少数用户表示此处会卡住, 现已添加时延 0.2 -> 1
        find = loop_match_p_in_w(
            source_handle=handle,
            source_root_handle=self.handle_360,
            source_range=[0, 0, 950, 600],
            template=RESOURCE_P["stage"]["MT.png"],
            match_failed_check=5,
            after_sleep=1,
            click=True,
        )
        if not find:
            self.print_warning(text="[魔塔] 未找到魔塔入口")
            return False

        # 2026-08-18 根据反馈 少数用户表示此处会卡住, 现已添加时延 0.5 -> 1
        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x={"1": 46, "2": 115, "3": 188}[mode], y=66)
        time.sleep(1)
        return True

    def action_goto_stage(self: "FAA", mt_wb_first_time: bool = False) -> bool | None:
        """
        只要右上能看到地球 就可以到目标关卡
        :param mt_wb_first_time: 魔塔关卡世界boss, 是否是第一次打. 魔塔第一次塔需要进塔, 第二次只需要选关卡序号; 世界boss第一次需要进入界面, 第二次只需要创建房间.
        :return: 已确认跳转失败时返回 False；其余流程沿用 None。
        """

        handle = self.handle
        handle_360 = self.handle_360

        # 拆成数组["关卡类型","地图id","关卡id"]
        stage_list = self.stage_info["id"].split("-")
        stage_0 = stage_list[0]  # type
        stage_1 = stage_list[1]  # map
        stage_2 = stage_list[2]  # stage

        def click_set_password():
            """设置进队密码"""
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=491, y=453)
            time.sleep(0.5)
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=600, y=453)
            time.sleep(0.5)
            T_ACTION_QUEUE_TIMER.add_keyboard_up_down_to_queue(handle=handle, key="backspace")
            time.sleep(0.5)
            T_ACTION_QUEUE_TIMER.add_keyboard_up_down_to_queue(handle=handle, key="1")
            time.sleep(1)

        def change_to_region(region_list):
            random.seed(self.random_seed)
            region_id = random.randint(region_list[0], region_list[1])

            time.sleep(5.0)

            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=803, y=84)
            time.sleep(1.0)

            my_list = [85, 110, 135, 160, 185, 210, 235, 260, 285, 310, 335]
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=779, y=my_list[region_id - 1])

            time.sleep(5.0)

        def main_no():
            # 进入对应地图
            self.action_goto_map(map_id=stage_1)

            # 切区
            my_dict = {"1": [3, 11], "2": [1, 2], "3": [1, 1], "4": [1, 2], "5": [1, 2], "6": [1, 2]}
            change_to_region(region_list=my_dict[stage_1])

            # 仅限主角色创建关卡
            if self.is_main:
                # 防止被活动列表遮住
                self.action_change_activity_list(serial_num=3)

                # 选择关卡
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["stage"]["{}.png".format(self.stage_info["id"])],
                    match_tolerance=0.995,
                    after_sleep=0.2,
                    click=True)

                # 设置密码
                click_set_password()

                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    after_sleep=0.2,
                    click=True)

        def main_mt():

            if mt_wb_first_time:
                if self.is_main:
                    if not self.action_goto_magic_tower(mode=stage_1):
                        return
                else:
                    self.action_goto_map(map_id=5)
                    change_to_region(region_list=[1, 2])

            # 不是房主, 不进行关卡选择和创建房间
            if not self.is_main:
                return None

            # 选择了密室 直接识图找关卡
            if stage_1 == "3":
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["stage"]["{}.png".format(self.stage_info["id"])],
                    after_sleep=0.5,
                    click=True)

            # 单双人爬塔 等于0则为自动爬塔模式 即选择最高层 从下到上遍历所有层数
            # 2026-08-18 根据反馈 少数用户表示此处会卡住, 每次翻页时延 0.1 -> 0.2

            if stage_1 != "3" and stage_2 == "0":
                # 到魔塔最低一层
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=47, y=579)
                time.sleep(0.3)

                # 此处翻页11就够了, 预留12给未来
                for i in range(12):
                    # 翻页
                    T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=152, y=577)
                    time.sleep(0.3)

                    for j in range(15):
                        # 遍历本页所有层数
                        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=110, y=542 - 30.8 * j)
                        time.sleep(0.2)

            # 单双人爬塔 指定层数
            if stage_1 != "3" and stage_2 != "0":
                # 到魔塔最低一层
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=47, y=579)
                time.sleep(0.3)

                # 向右翻页到对应位置
                my_left = int((int(stage_2) - 1) / 15)
                for i in range(my_left):
                    T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=152, y=577)
                    time.sleep(0.3)

                # 点击对应层数
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=110,
                    y=542 - (30.8 * (int(stage_2) - my_left * 15 - 1)))
                time.sleep(0.3)

            # 创建房间
            loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[0, 0, 950, 600],
                template=RESOURCE_P["common"]["战斗"]["战斗前_魔塔_创建房间.png"],
                after_sleep=0.2,
                click=True)

            if stage_2 == "0":
                stage_name = screen_get_stage_name(self.handle, self.handle_360)
                stage_id_extra = self._get_stage_info_from_battle_name(stage_name=stage_name)
                return stage_id_extra

            return None

        def main_cs():

            # 进入跨服远征界面
            self.action_top_menu(mode="跨服远征")

            if self.is_main:
                # 创建房间
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=853, y=553)
                time.sleep(1.0)

                # 选择地图
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=int(stage_1) * 101 - 36, y=70)
                time.sleep(1.0)

                # 选择关卡
                my_dict = {
                    "1": [124, 248], "2": [349, 248], "3": [576, 248], "4": [803, 248],
                    "5": [124, 469], "6": [349, 469], "7": [576, 469], "8": [803, 469]}
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=my_dict[stage_2][0],
                    y=my_dict[stage_2][1])
                time.sleep(1.0)

                # 选择密码输入框
                my_dict = {
                    "1": [194, 248], "2": [419, 248], "3": [646, 248], "4": [873, 248],
                    "5": [194, 467], "6": [419, 467], "7": [646, 467], "8": [873, 467]}
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=my_dict[stage_2][0],
                    y=my_dict[stage_2][1])
                time.sleep(1.0)

                # 输入密码
                T_ACTION_QUEUE_TIMER.add_keyboard_up_down_to_queue(handle=handle, key="1")
                time.sleep(1.0)

                # 创建关卡
                my_dict = {  # X+225 Y+221
                    "1": [176, 286], "2": [401, 286], "3": [629, 286], "4": [855, 286],
                    "5": [176, 507], "6": [401, 507], "7": [629, 507], "8": [855, 507]}
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=my_dict[stage_2][0],
                    y=my_dict[stage_2][1])
                time.sleep(1.0)
            else:
                # 刷新
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=895, y=80)
                time.sleep(3.0)

                # 复位
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=602, y=490)
                time.sleep(1.0)

                for i in range(20):
                    find = loop_match_p_in_w(
                        source_handle=handle,
                        source_root_handle=handle_360,
                        source_range=[385, 95, 935, 390],
                        template=g_resources.RESOURCE_CP["用户自截"]["跨服远征_1p.png"],
                        click=True,
                        after_sleep=1.0,
                        match_failed_check=2.0)
                    if find:
                        break
                    else:
                        # 下一页
                        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=700, y=490)

                # 点击密码框 输入密码 确定进入
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=490, y=300)
                time.sleep(1.0)

                T_ACTION_QUEUE_TIMER.add_keyboard_up_down_to_queue(handle=handle, key="1")
                time.sleep(1.0)

                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=490, y=360)
                time.sleep(1.0)

        def main_or():

            # 进入X年活动界面
            self.action_top_menu(mode="X年活动")

            # 选择关卡
            loop_match_p_in_w(
                source_handle=handle,
                source_root_handle=handle_360,
                source_range=[0, 0, 950, 600],
                template=RESOURCE_P["stage"]["{}.png".format(self.stage_info["id"])],
                match_tolerance=0.95,
                after_sleep=0.2,
                click=True)

            # 切区
            my_dict = {"1": [3, 11], "2": [1, 2], "3": [1, 2], "4": [1, 2]}
            change_to_region(region_list=my_dict[stage_2])

            # 仅限创房间的人
            if self.is_main:
                # 设置密码
                click_set_password()
                # 创建队伍
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=583, y=500)
                time.sleep(0.5)

        def main_ex():
            if stage_1 == "6":
                # 龙渊除厄从顶部活动菜单直接进入，不经过旧番外地图和船只。
                self.action_top_menu(mode="龙渊除厄")
            else:
                # 旧番外关卡仍从探险营地地图进入。
                self.action_goto_map(map_id=10)
                self.action_change_activity_list(serial_num=3)

                # 探险营地以外的旧番外地图需要先乘船。
                if stage_1 != "1":
                    loop_match_p_in_w(
                        source_handle=handle,
                        source_root_handle=handle_360,
                        source_range=[0, 0, 950, 600],
                        template=RESOURCE_P["stage"]["EX-Ship.png"],
                        after_sleep=0.2,
                        click=True)

                    # 地图图标点击后会放大，因此准备两种模板依次识别。
                    if not loop_match_p_in_w(
                            source_handle=handle,
                            source_root_handle=handle_360,
                            source_range=[0, 0, 950, 600],
                            template=RESOURCE_P["stage"]["EX-{}.png".format(stage_1)],
                            after_sleep=0.2,
                            click=True):
                        loop_match_p_in_w(
                            source_handle=handle,
                            source_root_handle=handle_360,
                            source_range=[0, 0, 950, 600],
                            template=RESOURCE_P["stage"]["EX-{}_1.png".format(stage_1)],
                            after_sleep=0.2,
                            click=True)

            # 切区
            change_to_region(region_list=[1, 2])

            # 仅限主角色创建关卡
            if self.is_main:
                # 选择关卡
                stage_template = RESOURCE_P["stage"][f'{self.stage_info["id"]}.png']
                template_mask = None
                if stage_1 == "6" and stage_template.shape[2] == 4:
                    # 气泡和角标以外的透明像素是地图背景，必须显式传掩模才能跳过。
                    template_mask = np.repeat(stage_template[:, :, 3:4], 3, axis=2)

                found = loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=LONGYUAN_STAGE_ENTRY_RANGES[stage_2] if stage_1 == "6" else [0, 0, 950, 600],
                    template=stage_template,
                    template_mask=template_mask,
                    match_tolerance=LONGYUAN_STAGE_ENTRY_TOLERANCE if stage_1 == "6" else 0.95,
                    after_sleep=0.2,
                    click=True)
                if stage_1 == "6" and not found:
                    # 入口未打开时，房间密码坐标仍落在龙渊地图上。
                    return False

                # 设置密码
                click_set_password()

                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    after_sleep=0.2,
                    click=True)

        def main_pt():

            # 进入海底旋涡
            self.action_goto_map(map_id=5)

            # 仅限主角色创建关卡
            if self.is_main:

                # 点击进入萌宠神殿
                self.action_top_menu(mode="萌宠神殿")

                # 到最低一层
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=192, y=579)
                time.sleep(0.3)

                # 向右到对应位置
                my_left = int((int(stage_2) - 1) / 15)
                for i in range(my_left):
                    T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=297, y=577)
                    time.sleep(0.3)

                # 点击对应层数
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=225,
                    y=int(542 - (30.8 * (int(stage_2) - my_left * 15 - 1))))
                time.sleep(0.3)

                # 创建房间
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_魔塔_创建房间.png"],
                    after_sleep=0.2,
                    click=True)

        def main_gd():
            # 进入公会副本页
            self.action_bottom_menu(mode="跳转_公会副本")

            # 给一点加载时间
            time.sleep(2)

            # 选关卡 1 2 3
            T_ACTION_QUEUE_TIMER.add_click_to_queue(
                handle=handle,
                x={"1": 155, "2": 360, "3": 580}[stage_2],
                y=417)
            time.sleep(2)

            change_to_region(region_list=[3, 11])

            # 仅限主角色创建关卡
            if self.is_main:
                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[515, 477, 658, 513],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    after_sleep=0.05,
                    click=True)
            else:
                # 识图，寻找需要邀请目标的位置
                _, result = match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["房间图标_男.png"],
                    match_tolerance=0.95)
                if not result:
                    _, result = match_p_in_w(
                        source_handle=handle,
                        source_root_handle=handle_360,
                        source_range=[0, 0, 950, 600],
                        template=RESOURCE_P["common"]["战斗"]["房间图标_女.png"],
                        match_tolerance=0.95)
                if result:
                    # 直接进入
                    T_ACTION_QUEUE_TIMER.add_click_to_queue(
                        handle=handle,
                        x=result[0], y=result[1])

                    time.sleep(0.5)

        def main_hh():

            # 进入美味岛并切区
            self.action_goto_map(map_id=1)
            change_to_region(region_list=[1, 11])

            # 仅限主角色创建关卡
            if self.is_main:
                # 进入欢乐假期页面
                self.action_top_menu(mode="欢乐假期")

                # 给一点加载时间
                time.sleep(2)

                # 创建队伍 - 该按钮可能需要修正位置
                T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=660, y=200)

        def main_wb() -> str | None:
            """返回巅峰对决的实际关卡编号，休赛季关闭首页并返回 None。"""
            if mt_wb_first_time:
                if _exit_world_boss_if_offseason(self):
                    return None
                # 进入美味岛并切区
                self.action_goto_map(map_id=1)
                change_to_region(region_list=[1, 11])

                self.action_top_menu(mode="巅峰对决")

                # 等待巅峰对决首页加载后再识别赛季状态和首领。
                time.sleep(5)

            if _exit_world_boss_if_offseason(self):
                return None

            boss_name = "WB-1"
            boss_buff_name = "WB-1-0"

            boss_img_names_list = [img_name for img_name in RESOURCE_P["world_boss"].keys() if img_name.count('-') == 1]
            for boss_img_name in boss_img_names_list:
                result = loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[680, 20, 850, 65],
                    template=RESOURCE_P["world_boss"][boss_img_name],
                    match_tolerance=0.975,
                    match_interval=0.2,
                    match_failed_check=1,
                    after_sleep=0,
                    click=False,
                )
                if result:
                    boss_name = boss_img_name.split('.')[0]
                    break

            buff_img_names_list = [
                img_name for img_name in RESOURCE_P["world_boss"].keys() if img_name.startswith(boss_name + "-")]
            for buff_img_name in buff_img_names_list:
                result = loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[830, 270, 910, 350],
                    template=RESOURCE_P["world_boss"][buff_img_name],
                    match_tolerance=0.975,
                    match_interval=0.2,
                    match_failed_check=1,
                    after_sleep=0,
                    click=False,
                )
                if result:
                    boss_buff_name = buff_img_name.split('.')[0]
                    break

            # 首页加载较慢时，「查看」可能在遍历首领和词条期间才出现。
            if boss_buff_name == "WB-1-0" and _exit_world_boss_if_offseason(self):
                return None
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=770, y=560)

            return boss_buff_name

        def main_wa():

            # 进入对应地图
            self.action_goto_map(map_id="2")

            # 切区
            change_to_region(region_list=[1, 2])

            # 仅限主角色创建关卡
            if self.is_main:

                # 选择勇士关卡列表
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[155, 385, 225, 450],
                    template=RESOURCE_P["stage"]["WA-0-0.png"],
                    match_tolerance=0.995,
                    after_sleep=0.2,
                    click=True)

                # 遍历所有关卡图像 查看目前属于哪个
                img = capture_image_png(handle=handle, raw_range=[205, 385, 242, 405], root_handle=handle_360)

                for i in range(1, 24):
                    _, find = match_p_in_w(
                        source_img=img,
                        template=RESOURCE_P["stage"][f"WA-0-{i}.png"],
                        match_tolerance=0.995,
                    )
                    if find:
                        current_stage = i
                        break
                else:
                    # 没有匹配到任何关卡?!
                    self.print_warning("[界面跳转] 进入勇士本流程出现严重错误! 请联系开发者!")
                    return

                # 根据id 向左 155 175 向右 500 175
                add_index = int(stage_2) - current_stage
                if add_index > 0:
                    for i in range(add_index):
                        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=500, y=175)
                        time.sleep(1.5)
                elif add_index < 0:
                    for i in range(abs(add_index)):
                        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=handle, x=155, y=175)
                        time.sleep(1.5)

                # 设置密码 这个模式无法设置

                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[370, 505, 530, 550],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    match_tolerance=0.99,
                    after_sleep=0.2,
                    click=True)

        def main_cz():

            # 进入对应地图
            my_dict = {"1": "1", "2": "2", "3": "4", "4": "6"}
            self.action_goto_map(map_id=my_dict[stage_2])

            # 切区 三岛+星际
            my_dict = {"1": [3, 11], "2": [1, 2], "3": [1, 2], "4": [1, 2]}
            change_to_region(region_list=my_dict[stage_2])

            # 仅限主角色创建关卡
            if self.is_main:
                # 防止被活动列表遮住
                self.action_change_activity_list(serial_num=3)

                # 选择关卡
                my_dict = {
                    "1": [226, 299],
                    "2": [175, 269],
                    "3": [116, 288],
                    "4": [164, 375]}
                T_ACTION_QUEUE_TIMER.add_click_to_queue(
                    handle=handle,
                    x=my_dict[stage_2][0],
                    y=my_dict[stage_2][1]
                )
                time.sleep(1)

                # 设置密码
                click_set_password()

                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    after_sleep=0.2,
                    click=True)

        def main_mu():
            # 进入对应地图
            self.action_goto_map(map_id=stage_1)

            # 切区
            my_dict = {"1": [3, 11], "2": [1, 2], "3": [1, 1], "4": [1, 2], "5": [1, 2], "6": [1, 2]}
            change_to_region(region_list=my_dict[stage_1])

            # 仅限主角色创建关卡
            if self.is_main:
                # 防止被活动列表遮住
                self.action_change_activity_list(serial_num=3)
                exchange_dict = {
                    "MU-1-1": "NO-1-7", "MU-1-2": "NO-1-14",
                    "MU-2-1": "NO-2-5", "MU-2-2": "NO-2-10", "MU-2-3": "NO-2-15",
                    "MU-4-1": "NO-4-5", "MU-4-2": "NO-4-10", "MU-4-3": "NO-4-15"}
                # 选择关卡
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["stage"]["{}.png".format(exchange_dict[self.stage_info["id"]])],
                    match_tolerance=0.995,
                    after_sleep=0.2,
                    click=True)
                # 选择关卡
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[90, 200, 130, 300],
                    template=RESOURCE_P["stage"]["MU-1.png"],
                    match_tolerance=0.95,
                    after_sleep=0.2,
                    click=True)
                # 设置密码
                time.sleep(0.5)
                click_set_password()

                # 创建队伍
                loop_match_p_in_w(
                    source_handle=handle,
                    source_root_handle=handle_360,
                    source_range=[0, 0, 950, 600],
                    template=RESOURCE_P["common"]["战斗"]["战斗前_创建房间.png"],
                    after_sleep=0.2,
                    click=True)

        def main():
            stage_id_extra = None
            if stage_0 == "NO":
                main_no()
            elif stage_0 == "MT":
                stage_id_extra = main_mt()
            elif stage_0 == "CS":
                main_cs()
            elif stage_0 == "OR":
                main_or()
            elif stage_0 == "EX":
                return main_ex()
            elif stage_0 == "PT":
                main_pt()
            elif stage_0 == "GD":
                main_gd()
            elif stage_0 == "HH":
                main_hh()
            elif stage_0 == "WA":
                main_wa()
            elif stage_0 == "CZ":
                main_cz()
            elif stage_0 == "MU":
                main_mu()
            elif stage_0 == "WB":
                stage_id_extra = main_wb()
                if stage_id_extra is None:
                    return False
            else:
                SIGNAL.PRINT_TO_UI.emit(text="跳转关卡失败，请检查关卡代号是否正确", color_level=1)
                SIGNAL.DIALOG.emit("ERROR", "跳转关卡失败! 请检查关卡代号是否正确")
                SIGNAL.END.emit()

            if stage_id_extra:
                # 检测可能的关卡名变种，如果符合特定关卡，则修改当前战斗的关卡信息
                # 根据新的关卡id 作为战斗id覆盖 模式id不变
                self._change_stage_bid(new_stage_id=stage_id_extra)

        return main()
