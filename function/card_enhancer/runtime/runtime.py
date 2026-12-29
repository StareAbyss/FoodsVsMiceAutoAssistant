"""可单独验证的合成屋操作模块；不包含自动选路径或循环强化策略。"""

import math
import os
import threading
import time

import cv2

from function.card_enhancer.runtime.models import (
    ButtonKind, CardInfo, CellKind, InventoryLayoutChanged, PageKind, PopupKind, RecognitionError, RuntimeStopped,
    SUBMISSION_TIMEOUT, SubmissionTimedOut, SubmissionUnconfirmed, RecoveryFailed,
)
from function.card_enhancer.runtime.navigation import GridNavigationMixin
from function.card_enhancer.runtime.pagination import GridPosition, RowAccumulator
from function.card_enhancer.runtime.vision import SLOT_ORIGINS, SynthesisVision
from function.card_enhancer.runtime.workbench import WorkbenchRuntimeMixin
from function.card_enhancer.runtime.pack_runtime import PackRuntimeMixin
from function.card_enhancer.runtime import frame_quality
from function.card_enhancer.runtime.success_rates import UNKNOWN_RATES, read_success_rates
from function.card_enhancer.runtime.enhancement_timing import (
    POLL_INTERVAL, PLACEMENT_TIMEOUT, CARD_PLACEMENT_TIMEOUT, PROMPT_CHECKS, PROCESSING_CHECKS,
    RESULT_CHECKS, RESULT_SETTLE_DELAY, VIEW_TIMEOUT, PAGE_TIMEOUT,
)
from function.card_enhancer.runtime.visual_wait import VisualWaitTimedOut, wait_visual


PERMANENT_WARNING = "过于卡顿或放置了永久副卡，已停止强卡。请将所用卡片的永久版本放入储藏室后再运行。"


def notify_stop(message):
    """通过FAA已有日志和主线程弹窗信号通知；独立命令行没有主窗时保留日志。"""
    from function.globals import SIGNAL
    from function.globals.log import CUS_LOGGER

    CUS_LOGGER.warning(f"[强卡测试] [停止] {message}")
    if SIGNAL.DIALOG is not None:
        SIGNAL.DIALOG.emit(title="强卡已停止", text=message)


class FAAWindowTransport:
    """复用FAA截图和动作队列，只操作调用方提供的那个账号窗口。"""

    def __init__(self, faa, *, shared_faa=False, auto_unlock=None):
        """保留FAA对象，不创建另一套全局窗口或前台鼠标操作。"""
        self.faa = faa
        self.shared_faa = shared_faa
        self.auto_unlock = auto_unlock

    def refresh_handles(self):
        """FAA 可能刚打开账号窗口；按原频道重取句柄，不触发刷新或登录。"""
        from function.scattered.gat_handle import faa_get_handle

        faa = self.faa
        faa.handle = faa_get_handle(faa.channel, "flash")
        faa.handle_browser = faa_get_handle(faa.channel, "browser")
        faa.handle_360 = faa_get_handle(faa.channel, "360")

    def _check_window(self):
        """截图和点击都核对账号归属；点击不为此重复截一张未使用的图。"""
        import win32gui
        from function.scattered.gat_handle import faa_get_handle

        faa = self.faa
        if (faa_get_handle(faa.channel, "flash") != faa.handle or
                faa_get_handle(faa.channel, "360") != faa.handle_360 or not faa.handle):
            raise RecognitionError(f"[强卡测试] [窗口] 账号{faa.channel}句柄已经变化")
        if not win32gui.IsChild(faa.handle_360, faa.handle):
            raise RecognitionError("[强卡测试] [窗口] 游戏子窗口不属于指定账号")

    def capture(self):
        """通过FAA获取新画面，使用全像素等价快速标准差检查近乎纯色的异常截图。"""
        from function.common.bg_img_screenshot import capture_image_png

        self._check_window()
        faa = self.faa
        image = capture_image_png(faa.handle, [0, 0, 950, 600], faa.handle_360)
        if image.shape[1] != 950 or not 590 <= image.shape[0] <= 600 or frame_quality.bgr_global_std(image) < 1:
            raise RecognitionError(f"[强卡测试] [截图] 客户区不符合950×600基准: {image.shape}")
        return image

    def click(self, x, y):
        """经FAA队列发送一个点击；禁止脱离截图基准向窗口外点击。"""
        from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER

        self._check_window()
        if not 0 <= x < 950 or not 0 <= y < 590:
            raise ValueError("点击不在游戏客户区内")
        # 识图坐标不缩放；FAA 动作队列投递鼠标消息时统一应用系统倍率。
        zoom_rate = T_ACTION_QUEUE_TIMER.zoom_rate
        if not T_ACTION_QUEUE_TIMER.isRunning() or zoom_rate is None or not math.isfinite(zoom_rate) or zoom_rate <= 0:
            raise RecognitionError("[强卡测试] [动作队列] 未启动或缩放倍率无效，禁止点击")
        T_ACTION_QUEUE_TIMER.add_click_to_queue(self.faa.handle, int(x), int(y))

    def enter_house(self):
        """直接调用FAA已有合成屋入口，不重写导航坐标。"""
        from function.core.faa.faa_action_interface_jump import FAAActionInterfaceJump

        self.capture()
        return FAAActionInterfaceJump.action_bottom_menu(self.faa, "合成屋")

    def recover_game(self, control, report):
        """复用FAA刷新与二级密码解锁；仅针对本账号，不清槽或重发未知消费。

        Args:
            control: 本次运行中止控制，刷新各阶段之间禁止进入下一阶段。
            report: TEST运行日志回调；密码不输出到日志或截图。

        Raises:
            RuntimeStopped: 凭据缺失、刷新失败或二级密码未验证，禁止重进合成屋继续消费。
        """
        from function.card_enhancer.runtime.recovery import build_recovery_faa, faa_log_bridge

        def report_recovery(text):
            control.check()
            report(text)

        def reload_and_unlock():
            """在提示信号的串行保护内创建对应玩家对象；不保存登录或密码画面。"""
            if not callable(getattr(self.faa, "reload_game", None)):
                context = self.faa
                recovered = build_recovery_faa(context.channel, report, control,
                                               player=getattr(context, "execution_player", None),
                                               settings=getattr(context, "execution_settings", None))
                # 独立版在后台解密凭据，复用解密结果检查双账号，避免在界面线程重复读取。
                if getattr(context, "execution_players", None):
                    from function.card_enhancer.runtime.execution_session import check_player_passwords

                    try:
                        check_player_passwords(context.execution_players, recovered.opt)
                    except ValueError as error:
                        raise RecoveryFailed(str(error)) from error
                recovered.auto_unlock = getattr(context, "auto_unlock", None)
                self.faa = recovered
            faa = self.faa
            try:
                password = faa.opt["login_credentials"]["level_2"][f"{faa.player}p"]["password"]
                if not isinstance(password, str) or not password.strip():
                    raise KeyError("二级密码缺失")
            except (KeyError, TypeError, AttributeError):
                raise RecoveryFailed("[强卡测试] [恢复] FAA中未配置此玩家的二级密码，未刷新游戏，请补齐设置") from None
            try:
                report("[强卡测试] [恢复] 调用FAA刷新游戏；登录及密码画面不保存为证据。")
                log_options = {"report": report_recovery} if self.shared_faa else {}
                success, error_message = faa.reload_game(**log_options)
                if not success:
                    raise RecoveryFailed(f"[强卡测试] [恢复] {error_message}")
                control.check()
                self.refresh_handles()
                self.capture()
                report("[强卡测试] [恢复] 句柄已重新获取，调用FAA重新输入二级密码。")
                if not faa.input_level_2_password(password=password, **log_options):
                    raise RecoveryFailed("[强卡测试] [恢复] FAA二级密码未验证成功，停止")
                control.check()
            finally:
                del password

        control.check()
        if self.auto_unlock is False or getattr(self.faa, "auto_unlock", None) is False:
            raise RecoveryFailed("[强卡器] [恢复] 未开启FAA自动二级密码，已停止。请启用并填写二级密码后重新开始。")
        if self.shared_faa:
            reload_and_unlock()
        else:
            # 独立进程没有FAA主窗口，旧接口的全局提示由体验版日志接管。
            with faa_log_bridge(report, control):
                reload_and_unlock()


class SynthesisRuntime(GridNavigationMixin, WorkbenchRuntimeMixin, PackRuntimeMixin):
    """提供页面、背包、道具、卡槽、按钮、弹窗和一次提交的独立接口。"""

    def __init__(self, transport, vision=None, stop_event=None, notify=None, evidence_dir=None, run_control=None,
                 save_process_images=True):
        """允许注入虚拟窗口测试；中止使用事件和异常，不强杀Python线程。"""
        self.transport = transport
        self.vision = vision or SynthesisVision()
        self.stop_event = stop_event or threading.Event()
        self.notify = notify if notify is not None else notify_stop
        self.evidence_dir = evidence_dir
        self.save_process_images = bool(save_process_images)
        self._last_observation = None
        self._placement_slots = None
        self._production_observation = None
        self._last_enhancement_result_image = None
        self.last_inventory = None
        self._prepared_inventory = None
        self._grid_positions = {}
        self._card_scan_layout = None
        self._cards_need_rescan = False
        self.last_card_scan_shortened = False
        self.run_control = run_control
        self.inventory_cache = None
        self.retain_main_for_run = False
        self._retained_main = None
        self._craft_resource_cache = None
        self.auto_recover_timeouts = False
        self.recovery_in_progress = False

    def recover_after_timeout(self, error, report):
        """刷新前丢弃旧会话，再交给FAA恢复；调用方随后必须重新进屋、完整扫描建账。

        Args:
            error: 当前消费提交未确认，不接受普通识别异常作为自动恢复依据。
            report: TEST日志回调；调用方负责记录超时及重扫结果。

        Raises:
            ValueError: 不属于可恢复的消费提交异常。
            RuntimeStopped: 适配器不支持、用户中止或FAA恢复失败，不能继续消费。
        """
        if not isinstance(error, SubmissionUnconfirmed):
            raise ValueError("只有消费提交未确认时可以刷新恢复")
        self._refresh_game_session(report, "[恢复] 当前窗口适配器不支持FAA刷新，结果未知，已停止")

    def refresh_after_settlement(self, report):
        """已确认的周期刷新入口；调用方须先安全取回留槽主卡，再完整重扫库存。"""
        self._refresh_game_session(report, "[周期刷新] 当前窗口适配器不支持FAA刷新，已停止")

    def _refresh_game_session(self, report, unsupported_message):
        """刷新及解锁前统一作废会话库存、选中对象和识图坐标；不提交消费。"""
        self._check_running()
        recover = getattr(self.transport, "recover_game", None)
        if not callable(recover):
            raise RuntimeStopped(f"[强卡测试] {unsupported_message}")
        self.inventory_cache = None
        self.last_inventory = self._prepared_inventory = None
        self._pack_scanner = None
        self._retained_main = self._craft_resource_cache = None
        self._grid_positions.clear()
        self._card_scan_layout = None
        self.last_card_scan_shortened = False
        self._cards_need_rescan = False
        self._selected_recipe = self._selected_bar_item = None
        self._recipe_confirmed = 0
        self._last_enhancement_check = None
        self._enhancement_submitted = False
        self._last_enhancement_result_image = None
        self._last_observation = self._placement_slots = self._production_observation = None
        # 失败时保留此标记，UI最终截图也不能保存登录/密码画面。
        self.recovery_in_progress = True
        recover(self.run_control, report)
        self.recovery_in_progress = False

    def _check_running(self):
        """中止后禁止发送后续点击，避免永久副卡导致反复提交。"""
        if self.stop_event.is_set():
            raise RuntimeStopped("[强卡测试] [线程] 本次操作已停止")
        if self.run_control is not None:
            self.run_control.check()

    def _commit_click(self, x, y):
        """只供消耗物品的按钮；中止与提交串行，已提交结果仍会核对。"""
        self._check_running()
        if self.run_control is None:
            self._click(x, y)
        else:
            self.run_control.commit_click(lambda: self._click(x, y))

    def _capture(self):
        """取得新观察；按猫爪模板等待大赛遮挡消失，最多5秒，不操作遮罩背后。

        新画面在下一点击前可被同一准备流程复用；识图不认识的卡不会被这里当作空格。
        """
        self._check_running()
        image = self.transport.capture()
        detector = getattr(self.vision, "detect_contest_overlay", None)
        if detector is not None and detector(image) is True:
            deadline = time.monotonic() + 5.0
            while detector(image) is True:
                if time.monotonic() >= deadline:
                    raise RecognitionError("[强卡测试] [大赛遮挡] 美食大赛完成提示超过5秒未消失，已停止")
                self._check_running()
                time.sleep(.04)
                image = self.transport.capture()
            time.sleep(RESULT_SETTLE_DELAY)
        self._last_observation = image
        return image

    def _observation(self, page):
        """复用本流程最后的实拍图，点击后凭据失效；仍核对页面及未知弹窗。"""
        self._check_running()
        image = self._last_observation
        if image is not None and self.vision.detect_popup(image) == PopupKind.NONE and self.vision.detect_page(image) == page:
            return image
        return self._wait_visual(lambda image: image, page=page, message=f"[强卡测试] [页面] 未确认{page}")

    def _wait_visual(self, observe, *, page=None, timeout=VIEW_TIMEOUT, message, evidence="visual_timeout", on_unready=None):
        """统一重拍入口；过渡页/请求只等待，非预期确认弹窗仍立即拒绝。

        识别器的业务/布局异常不吞掉；网格等可重试识别由各自观察函数明确返回None。
        异常图使用真正失败帧，不再截图把已恢复的画面误当成事发画面。
        """
        last = [None]

        def capture():
            last[0] = self._capture()
            return last[0]

        def observe_frame(image):
            last[0] = image
            popup = self.vision.detect_popup(image)
            if popup not in (PopupKind.NONE, PopupKind.PROCESSING):
                self._require_page(image, page)
            if page is not None and (popup == PopupKind.PROCESSING or self.vision.detect_page(image) != page):
                if on_unready is not None:
                    on_unready()
                return None
            return observe(image)

        try:
            return wait_visual(capture, observe_frame, self._check_running, timeout=timeout, message=message)
        except RecognitionError:
            if last[0] is not None:
                self.save_workbench_evidence(evidence, last[0], force=True)
            raise

    def _click(self, x, y):
        """所有模块共用的单步点击，中止检查紧邻发送操作。"""
        self._check_running()
        self._last_observation = None
        self._production_observation = None
        self._placement_slots = None
        self.transport.click(x, y)

    def _require_page(self, image, page):
        """避免页面切换失败后把强化坐标点到制作页或其他窗口上。"""
        if self.vision.detect_popup(image) != PopupKind.NONE:
            raise RecognitionError("[强卡测试] [弹窗] 当前有提示框，禁止操作背后的页面")
        actual = self.vision.detect_page(image)
        if actual != page:
            raise RecognitionError(f"[强卡测试] [页面] 需要{page}，实际为{actual}")

    def _wait_startup_state(self, ready, message, timeout):
        """等待明确的屋外入口/页标记持续可见；不是任意下一帧，也不证明服务器空闲。"""
        stable_since = None

        def observe(image):
            nonlocal stable_since
            popup = self.vision.detect_popup(image)
            if popup not in (PopupKind.NONE, PopupKind.PROCESSING):
                raise RecognitionError("[强卡测试] [启动] 出现未知或待确认弹窗，不自动处理")
            if popup == PopupKind.NONE and ready(image):
                stable_since = time.monotonic() if stable_since is None else stable_since
                if time.monotonic() - stable_since >= 0.25:
                    return image
            else:
                stable_since = None
            return None

        return self._wait_visual(observe, timeout=timeout, message=f"[强卡测试] [启动] {message}；不重复点击")

    def prepare_house_for_run(self, timeout=5.0, target_page=PageKind.ENHANCE, *, preserve_card_layout=False):
        """每次连续运行先重进已打开的合成屋，再由调用方重新扫描建账。

        长时间开屋会卡顿、吞操作；重进只是缓解，不能用画面变化替代业务结果等待。
        原卡槽、草槽、配方及香料槽须为空，不替用户提交或丢弃未完成的操作。
        Args:
            timeout: 每次等待的上限（秒）。进出合成屋只点一次，切页确认仍在原页且无弹窗时可补点一次。
            target_page: 重进后的工作台；周期重进接着制卡时保留制作页，避免多余切换。
            preserve_card_layout: 同次运行开包回屋时保留容量与轨道几何；不保留卡片内容或取卡凭据。
        Returns:
            bool: True表示关闭旧合成屋后重新进入，False表示从屋外直接进入。
        """
        if target_page not in (PageKind.PRODUCE, PageKind.ENHANCE):
            raise ValueError("重进后只支持卡片制作或强化页")
        position = self._grid_positions.get("card") if preserve_card_layout else None
        layout = self._card_scan_layout if preserve_card_layout else None
        image = self._wait_visual(lambda image: image if self.vision.detect_popup(image) == PopupKind.NONE else None,
                                  timeout=timeout, message="[强卡测试] [启动] 当前请求未结束，请先处理后再启动")
        in_house = self.vision.detect_house(image)
        # 退出/重进会重排卡片；即使准备失败，也不允许继续沿用上一会话的账本和坐标。
        self.inventory_cache = None
        self._retained_main = None
        self.last_inventory = self._prepared_inventory = None
        self._grid_positions.clear()
        self._card_scan_layout = None
        self._cards_need_rescan = True
        self.last_card_scan_shortened = False
        self._selected_recipe = self._selected_bar_item = None
        self._recipe_confirmed = 0
        if in_house:
            actual = self.vision.detect_page(image)
            if actual not in (PageKind.PRODUCE, PageKind.ENHANCE):
                raise RecognitionError("[强卡测试] [启动] 请先切到卡片制作或强化页，不关闭未核对的其他工作台")
            # 两个页面都有独立槽位；仅查看当前页会漏掉另一页尚未完成的操作。
            pages = (actual, PageKind.ENHANCE if actual == PageKind.PRODUCE else PageKind.PRODUCE)
            for page in pages:
                self.goto_page(page, timeout)
                self._wait_startup_state(lambda frame: self.vision.detect_page(frame) == page,
                                         "原合成屋页面未稳定", timeout)
                if page == PageKind.ENHANCE:
                    if (any(card.kind != CellKind.EMPTY for card in self.read_slots()) or
                            not self.read_clover().empty):
                        raise RecognitionError("[强卡测试] [启动] 卡槽或四叶草槽须为空，请先手动取回原有物品")
                else:
                    state = self.read_production()
                    if not state.recipe.empty or not state.spice.empty:
                        raise RecognitionError("[强卡测试] [启动] 配方或香料槽须为空，请先手动取回原有物品")
            before_close = self._wait_visual(lambda image: image, page=pages[-1], timeout=timeout,
                                             message="[强卡测试] [启动] 关闭前页面未确认，不重复关闭")
            self.save_workbench_evidence("startup_house_before_close", before_close)
            self._click(913, 40)  # 合成屋右上角关闭，不是微端窗口关闭；只发一次。
            closed_image = self._wait_startup_state(
                lambda frame: not self.vision.detect_house(frame) and self.vision.house_entry_visible(frame),
                "未确认合成屋关闭及屋外入口", timeout)
            self.save_workbench_evidence("startup_house_closed", closed_image)
        else:
            self._wait_startup_state(
                lambda frame: not self.vision.detect_house(frame) and self.vision.house_entry_visible(frame),
                "未确认屋外合成屋入口", timeout)
        self._check_running()
        if not self.transport.enter_house():
            raise RecognitionError("[强卡测试] [启动] FAA现有合成屋入口未成功，不重复进入")
        entered_image = self._wait_startup_state(
            lambda frame: self.vision.detect_page(frame) in (PageKind.PRODUCE, PageKind.ENHANCE),
            "重新进入后卡片页面未就绪", timeout)
        self.save_workbench_evidence("startup_house_entered", entered_image)
        self.goto_page(target_page, timeout)
        ready_image = self._wait_startup_state(lambda frame: self.vision.detect_page(frame) == target_page,
                                              "重新进入后目标页面未就绪", timeout)
        self.save_workbench_evidence("startup_house_ready", ready_image)
        # 开包会重排内容，但同次运行的容量不变；只在回屋已确认后恢复扫描几何。
        # 首空扫描仍核对滑块和网格，旧卡片位置须等本次实扫完成才能用于取卡。
        if position is not None and layout is not None:
            self._grid_positions["card"] = position
            self._card_scan_layout = layout
        return in_house

    def reopen_house_before_crafting(self, policy, timeout=5.0):
        """周期重进后沿用已规划制卡需求；保留数量账本，制卡后才重扫卡片。

        重进本身不消耗物品，因此数量/容量仍有效，但卡片已重排，旧格号严禁用于取卡。
        轨道几何只供配方定位和制卡后扫描校准，实际槽位/格内物品仍从新截图核对。
        关闭或重进未确认时不恢复旧账本、不继续消费；未知提交不应进入此接口。

        Args:
            policy: 当前方案的绑定策略；清空四叶草时不改变该策略。
            timeout: 每个关闭/入口/切页等待的上限（秒）。

        Returns:
            None: 完成后停在制作页，数量账本保留，卡片位置等制卡后扫描更新。

        Raises:
            RecognitionError: 数量账本缺失、制作未结算、槽位非空或重进未确认。
            RuntimeStopped: 用户中止或运行器已停止，不继续进入/消费。
        """
        self._check_running()
        cache = self.inventory_cache
        if cache is None or self._craft_resource_cache is not None:
            raise RecognitionError("[强卡测试] [重进] 缺少已确认库存或制作尚未结算，禁止周期重进")
        positions, layout = dict(self._grid_positions), self._card_scan_layout
        self.release_retained_main()
        self.select_clover(0, policy)
        self.clear_production_slots()
        self.prepare_house_for_run(timeout, target_page=PageKind.PRODUCE)
        self.inventory_cache = cache
        self._grid_positions = positions
        self._card_scan_layout = layout
        self._cards_need_rescan = True

    def goto_page(self, target, timeout=5.0):
        """进入制作/强化页；已有合成屋入口复用FAA，切页后等待新页面标记。"""
        if target not in (PageKind.PRODUCE, PageKind.ENHANCE):
            raise ValueError("只支持卡片制作和卡片强化")
        image = self._last_observation
        if image is None or self.vision.detect_popup(image) != PopupKind.NONE:
            image = self._wait_visual(lambda image: image if self.vision.detect_popup(image) == PopupKind.NONE else None,
                                      timeout=timeout, message="[强卡测试] [跳转] 请求未结束，不切页")
        actual = self.vision.detect_page(image)
        if actual == PageKind.UNKNOWN and self.inventory_cache is not None:
            # 屋内过渡帧不能立刻注销账本；没有确认页面前也不点击任何旧坐标。
            image = self._wait_visual(
                lambda image: image if self.vision.detect_page(image) in (PageKind.PRODUCE, PageKind.ENHANCE) else None,
                timeout=timeout, message="[强卡测试] [跳转] 页面持续未知，未切页或使用旧坐标")
            actual = self.vision.detect_page(image)
        if actual == target:
            return actual
        self._prepared_inventory = None
        if actual == PageKind.UNKNOWN:
            self._grid_positions.clear()
            self._card_scan_layout = None
            if self.inventory_cache is not None:
                self.inventory_cache = None
                raise RecognitionError("[强卡测试] [库存] 已离开合成屋或页面身份变化；旧账本失效，需重新启动初始化")
            if not self.transport.enter_house():
                raise RecognitionError("[强卡测试] [跳转] FAA现有合成屋入口未成功")
            image = self._wait_visual(
                lambda image: image if self.vision.detect_page(image) in (PageKind.PRODUCE, PageKind.ENHANCE) else None,
                timeout=timeout, message="[强卡测试] [跳转] 进入后页面未就绪，不提前点击页签")
            actual = self.vision.detect_page(image)
        for attempt in range(2):
            if actual != target:
                self._click(108, 260 if target == PageKind.PRODUCE else 325)
            try:
                self._wait_visual(lambda image: image, page=target, timeout=timeout,
                                  message=f"[强卡测试] [跳转] 超时未进入{target}")
                break
            except VisualWaitTimedOut:
                # 两个页签的坐标固定。超时后只有仍明确停在原页时，才允许再选一次目标页签。
                if attempt or actual == target:
                    raise
                fresh = self._capture()
                if self.vision.detect_popup(fresh) != PopupKind.NONE:
                    raise
                page = self.vision.detect_page(fresh)
                if page == target:
                    break
                if page != actual:
                    raise
        self.last_inventory = None
        return target

    def _stable_grid(self, mode, timeout=VIEW_TIMEOUT, recipe_prefix=False, changed_from=None):
        """等待两次连续观察一致，避免动画中间帧进入背包拼接。"""
        previous = None
        last_error = None

        def observe(image):
            nonlocal previous, last_error
            try:
                frame = (self.vision.grid_frame(image, mode, recipe_prefix=True) if recipe_prefix else
                         self.vision.grid_frame(image, mode))
            except RecognitionError as error:
                last_error = error
                previous = None
                return None
            key = (frame.phase, frame.scroll, frame.recipe_end, tuple(row.signature for row in frame.rows))
            if key == previous and (changed_from is None or frame.scroll != changed_from):
                return frame, image
            previous = key
            return None

        def reset_stability():
            nonlocal previous
            previous = None

        try:
            return self._wait_visual(observe, page=PageKind.ENHANCE if mode == "card" else PageKind.PRODUCE,
                                     timeout=timeout, message="[强卡测试] [网格] 画面未稳定或滑块未变化",
                                     on_unready=reset_stability)
        except RecognitionError as error:
            if last_error is not None:
                raise RecognitionError(f"{error}: {last_error}") from error
            raise

    def scan_grid(self, mode="card", max_steps=2000, progress=None, on_frame=None, recipe_prefix=False,
                  stop_at_empty=False):
        """以轨道跳转扫描；首次背包校验到底，同次运行可按首空结束，配方按前缀结束。

        Args:
            mode: card为卡片背包，recipe为配方栏。
            max_steps: 向下翻动允许的最大次数，不在达到上限时返回半份背包。
            progress: 可选的文字进度回调。
            on_frame: 可选的证据回调，参数为已确认的frame、新截图、累计像素位移、首帧网格起点。
                首帧及每次成功合并后调用；回调不能对游戏发送操作。
            recipe_prefix: 配方段专用截止；False保留全物品栏诊断扫描。
            stop_at_empty: 卡片专用；仅已校准容量且四槽为空时启用，不把未知占用当空格。

        Returns:
            tuple[InventoryRow, ...]: 从第0行到末行的完整逻辑库存；首空截止时空尾明确标记推定。
        """
        if mode not in ("card", "recipe"):
            raise ValueError("mode必须为card或recipe")
        if recipe_prefix and mode != "recipe":
            raise ValueError("仅配方允许前缀截止")
        if stop_at_empty and mode != "card":
            raise ValueError("仅卡片允许首空截止")
        if mode == "card":
            self.last_card_scan_shortened = False
        # 切页可能重进合成屋；只在确认仍为本次会话后取出旧几何。
        self.goto_page(PageKind.ENHANCE if mode == "card" else PageKind.PRODUCE)
        previous_position = self._grid_positions.pop(mode, None)
        frame, image = self._top_grid(mode, recipe_prefix=recipe_prefix)
        rows_per_page = 8 if mode == "card" else 4
        accumulator = RowAccumulator(frame, rows_per_page)
        prefix_position = None
        if stop_at_empty and previous_position is not None and self._card_scan_layout is not None:
            try:
                located = previous_position.rows_in(frame)
                same_track = (frame.scroll.bottom - frame.scroll.top ==
                              previous_position.scroll.bottom - previous_position.scroll.top)
                slots = self.vision.recognize_slots(image)
                if (same_track and previous_position.maximum_offset is not None and
                        frame.phase == previous_position.first_phase and
                        sorted(located) == sorted(accumulator.rows) and
                        len(slots) == 4 and all(card.kind == CellKind.EMPTY for card in slots)):
                    prefix_position = previous_position
            except RecognitionError:
                # 初始几何变化时完整校准，不通过旧容量制造空位；本分支未提交消耗操作。
                self._card_scan_layout = None
        if on_frame:
            on_frame(frame, image, accumulator.offset, accumulator.first_phase)
        for step in range(max_steps):
            if recipe_prefix and frame.recipe_end is not None:
                rows = accumulator.finish_recipes()
                self._grid_positions[mode] = GridPosition.from_scan(accumulator)
                if progress:
                    progress(f"配方段结束：{sum(len(row.cells) for row in rows)}个堆叠，不扫描后续材料")
                return rows
            if prefix_position is not None and not frame.scroll.at_bottom:
                located = prefix_position.rows_in(frame)
                current_indices = {(accumulator.offset + row.top - accumulator.first_phase) // frame.row_height
                                   for row in frame.rows}
                if set(located) != current_indices:
                    raise RecognitionError("[强卡识别] [空格截止] 本次行号与初始几何不一致")
                boundary = accumulator.first_card_empty()
                if boundary is not None:
                    rows = accumulator.finish_cards_at_empty(self._card_scan_layout)
                    self._grid_positions[mode] = prefix_position
                    self.last_inventory = rows
                    self.last_card_scan_shortened = True
                    if progress:
                        progress(f"卡片扫描：第{boundary[0] + 1}行第{boundary[1] + 1}格为空，"
                                 "按本次初始化容量结束，不再翻阅空白尾部")
                    return rows
            if frame.scroll.at_bottom:
                if progress:
                    progress(f"{mode}: 到底，累计位移{accumulator.offset}像素，首尾相位{accumulator.first_phase}/{frame.phase}，已记录{len(accumulator.rows)}行")
                rows = accumulator.finish()
                self._grid_positions[mode] = GridPosition.from_scan(accumulator, len(rows))
                if mode == "card":
                    self.last_inventory = rows
                    self._card_scan_layout = rows
                return rows
            frame, image = self._forward_grid(mode, frame, recipe_prefix)
            accumulator.advance(frame)
            if on_frame:
                on_frame(frame, image, accumulator.offset, accumulator.first_phase)
            if progress and step % 20 == 0:
                progress(f"{mode}: 已确认{len(accumulator.rows)}行，滚动位置{frame.scroll.top}")
        raise RecognitionError("[强卡测试] [翻页] 超过步骤上限，未返回不完整结果")

    def scan_recipes(self, **kwargs):
        """返回连续配方段；遇首个非配方格就结束，末行保留实际列数。"""
        return self.scan_grid("recipe", recipe_prefix=True, **kwargs)

    def scan_cards(self, **kwargs):
        """首次完整校准；容量不变时首空截止。诊断传stop_at_empty=False保留逐页实扫。"""
        kwargs.setdefault("stop_at_empty", True)
        rows = self.scan_grid("card", **kwargs)
        self._cards_need_rescan = False
        return rows

    def scan_spices(self, max_steps=100):
        """遍历香料栏所有位置，先回开头，后续只记新增的末格。

        Args:
            max_steps: 回到开头和向右翻动各自允许的最大次数。

        Returns:
            tuple[ItemInfo, ...]: 每个占用位置的物品，不合并同名堆叠。
                非香料或未知物品也保留位置，name为None，不计入已知香料。

        Raises:
            RecognitionError: 画面不稳定、无法确认单格移动或尚未翻到底。
        """
        return self.scan_item_bar("spice", max_steps)

    def read_slots(self, required_indices=(0, 1, 2, 3)):
        """读取四个卡槽，顺序为主卡、副卡1、副卡2、副卡3。"""
        def observe(image):
            slots = self.vision.recognize_slots(image)
            if all(card.kind == CellKind.EMPTY or card.kind == CellKind.CARD and card.precise_name and
                   card.star is not None and type(card.bound) is bool for card in (slots[index] for index in required_indices)):
                return slots
            return None

        return self._wait_visual(observe, page=PageKind.ENHANCE, timeout=PLACEMENT_TIMEOUT,
                                 message="[强卡测试] [卡槽] 卡槽占用未知或未知页面/请求未恢复，禁止按遮挡画面点击")

    def place_card(self, row_index, column, slot_index, expected: CardInfo, following_rows=()):
        """翻到绝对行取卡，放入指定顺序的卡槽，并逐张核对结果。"""
        if self._cards_need_rescan:
            raise RecognitionError("[强卡测试] [放卡] 重进后卡片已重排，须先完成制卡后背包扫描")
        if not 0 <= column < 7 or not 0 <= slot_index < 4 or row_index < 0:
            raise ValueError("行列或卡槽号无效")
        if expected.kind != CellKind.CARD or expected.star is None or expected.bound is None:
            raise RecognitionError("[强卡测试] [放卡] 未识别完整的卡片禁止使用")
        slots = self._placement_slots if self._placement_slots is not None else self.read_slots()
        if slots[slot_index].kind != CellKind.EMPTY or any(slot.kind != CellKind.CARD for slot in slots[:slot_index]):
            raise RecognitionError("[强卡测试] [放卡] 游戏按主卡、副卡1～3顺序填槽，不能跳过空槽")
        row, image = self._locate_grid_row("card", row_index, following_rows)
        row, image = self._confirm_grid_cell("card", row_index, column, expected, row, image)
        self._prepared_inventory = None
        self._click(559 + column * 49 + 24, row.top + 28)
        def observe(image):
            observed_slots = self.vision.recognize_slots(image)
            placed = observed_slots[slot_index]
            if (placed.kind, placed.precise_name, placed.star, placed.bound) == (expected.kind, expected.precise_name, expected.star, expected.bound):
                self._placement_slots = observed_slots
                self.last_inventory = None
                return placed
            return None

        return self._wait_visual(observe, page=PageKind.ENHANCE, timeout=CARD_PLACEMENT_TIMEOUT,
                                 message=f"[强卡测试] [放卡] 卡槽{slot_index + 1}未放入正确卡片")

    def take_back_cards(self, confirmed_result=None):
        """按副卡到主卡取回；已确认强化完成时只取回主卡，不提交强化。

        Args:
            confirmed_result: 本次提交已确认稳定的四槽结果，默认None逐槽检查。
                必须是完整主卡加三个空副卡槽；不能将未知占用当作已消耗副卡。

        Raises:
            RecognitionError: 结果未确认副卡消失、主卡已改变、未知占用或取回未生效。
        """
        if confirmed_result is not None:
            if (len(confirmed_result) != 4 or confirmed_result[0].kind != CellKind.CARD or
                    not confirmed_result[0].precise_name or confirmed_result[0].star is None or
                    type(confirmed_result[0].bound) is not bool or
                    any(card.kind != CellKind.EMPTY for card in confirmed_result[1:])):
                raise RecognitionError("[强卡测试] [取回] 未确认完整主卡及所有副卡消失，禁止仅取主卡")
            # 副卡消失已在强化结果阶段确认；详情窗可能随后遮住空槽，不能因此误点副卡位置。
            indices = (0,)
        else:
            indices = (3, 2, 1, 0)
        for index in indices:
            if confirmed_result is not None:
                fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)

                def matching_main(image):
                    slots = self.vision.recognize_slots(image)
                    return slots if fields(slots[0]) == fields(confirmed_result[0]) else None

                slots = self._wait_visual(matching_main, page=PageKind.ENHANCE, timeout=PLACEMENT_TIMEOUT,
                                          message="[强卡测试] [取回] 主卡与已确认强化结果不一致，禁止点击")
            else:
                slots = self.read_slots()
            if slots[index].kind == CellKind.EMPTY:
                continue
            if slots[index].kind != CellKind.CARD:
                raise RecognitionError("[强卡测试] [取回] 卡槽占用未知，禁止按遮挡画面点击")
            x, y = SLOT_ORIGINS[index]
            self._prepared_inventory = None
            self._click(x + 24, y + 28)
            self._wait_visual(lambda image: True if self.vision.recognize_slots(image)[index].kind == CellKind.EMPTY else None,
                              page=PageKind.ENHANCE, timeout=VIEW_TIMEOUT,
                              message="[强卡测试] [取回] 卡槽无法清空")
        self.last_inventory = None

        # 直接取回也会使留槽凭据失效，例如提交前位置不符后的安全重扫。
        self._retained_main = None

    def _wait_enhancement_button(self, image, expected_slots, check, timeout=PLACEMENT_TIMEOUT):
        """卡槽先刷新、按钮稍后变亮时只轮询，不重复放卡，不用固定大delay。

        每个新帧仍核对全部卡槽和草槽；身份改变、未知弹窗或换页都不能点强化。
        """
        fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)

        def observe(image):
            unchecked = self.vision.insurance_unchecked(image)
            if unchecked is False:
                raise RecognitionError("[强卡器] [提交] 保险金已勾选，已停止。请取消勾选后再运行。")
            if unchecked is not True:
                return None
            slots = self.vision.recognize_slots(image)
            if any(card.kind == CellKind.UNKNOWN for card in slots):
                return None
            if check is not None:
                clover = self.vision.recognize_item_slot(image, "clover")
                if not clover.empty and (not clover.name or type(clover.bound) is not bool):
                    return None
            if (tuple(map(fields, slots)) != tuple(map(fields, expected_slots)) or
                    (check is not None and self.vision.recognize_item_slot(image, "clover") != check.clover)):
                return None
            if self.vision.detect_button(image, PageKind.ENHANCE) == ButtonKind.READY:
                return image
            return None

        return self._wait_visual(observe, page=PageKind.ENHANCE, timeout=timeout,
                                 message="[强卡器] [提交] 等待按钮时卡槽或四叶草未核准、保险金未确认关闭，或强化按钮不可点击；禁止提交",
                                 evidence="enhancement_button_rejected")

    def submit_enhancement_once(self, timeout=SUBMISSION_TIMEOUT, confirm_binding=False, check=None):
        """只提交一次；先等40ms再截图，最多10次结果复查，合法后等20ms继续。

        Args:
            timeout: 等待一次结果的秒数，必须大于0且最多10秒；较短值仅供独立诊断。
            confirm_binding: 是否允许确认一次已知的绑定提示，默认不确认。
            check: 方案核验得到的绑定预测；正式方案提交只用submit_checked_enhancement入口。

        Returns:
            tuple[CardInfo, ...]: 结果画面的四槽，主卡保留在槽内。
                建账的执行器按已选物理位置更新库存；未建账的独立诊断再全扫验收。

        Raises:
            RecognitionError: 页面、卡片、按钮或绑定确认权限无法确认。
            SubmissionUnconfirmed: 连续运行发生可恢复的提交异常，交由运行器刷新并重新建账。
            RuntimeStopped: 未知弹窗或独立诊断超时，原地中止。
        """
        self._last_enhancement_rates = UNKNOWN_RATES
        if timeout <= 0:
            raise ValueError("等待时间必须大于0")
        timeout = min(timeout, SUBMISSION_TIMEOUT)
        before = self.read_slots() if check is None else None
        before_image = self._observation(PageKind.ENHANCE)
        self._require_page(before_image, PageKind.ENHANCE)
        if before is None:
            before = self.vision.recognize_slots(before_image)
        def identities(slots):
            """只比较卡片身份和空槽状态，匹配分值不代表卡片变化。"""
            return tuple((card.kind, card.precise_name, card.star, card.bound) for card in slots)

        initial_slots = identities(before)
        if check is not None:
            if (initial_slots != identities(check.slots) or
                    self.vision.recognize_item_slot(before_image, "clover") != check.clover):
                raise RecognitionError("[强卡测试] [提交] 方案核验后卡槽或四叶草发生变化，禁止点击")
        if before[0].kind != CellKind.CARD or before[0].star is None:
            raise RecognitionError("[强卡测试] [提交] 主卡身份或星级未知")
        used = [card for card in before[1:] if card.kind != CellKind.EMPTY]
        if not used or any(card.kind != CellKind.CARD or card.star is None for card in used):
            raise RecognitionError("[强卡测试] [提交] 副卡不完整或含未知卡")
        before_image = self._wait_enhancement_button(before_image, before, check)
        # 复用亮按钮和四槽均已核准的同一帧，概率只记录事实，不参与是否提交的判断。
        self._last_enhancement_rates = read_success_rates(before_image)
        self._prepared_inventory = None
        self._last_enhancement_check = check
        self._enhancement_confirmed_ms = None
        self._enhancement_submitted = False
        # 一旦准备提交下一次强化，上一结果不能再作为留槽取回凭据；超时后绝不按旧结果清槽。
        self._retained_main = None
        self._commit_click(285, 436)
        self._enhancement_submitted = True
        self._enhancement_submit_time = time.time()
        submitted_at = time.monotonic()
        deadline = submitted_at + timeout
        binding_confirmed = False
        last_image = before_image
        result_checks = 0
        slots_unchanged = True
        processing_seen = False
        waiting_for_page = False
        binding_checks, binding_visible_checks = 0, 0
        request_seek_checks, processing_checks = 0, 0
        needs_binding = check is not None and check.expected_popup != PopupKind.NONE

        def reject_prompt(message, *, recoverable=False):
            """只有预期提示超时允许刷新，提示类型或顺序异常仍须停下核查。"""
            self.save_workbench_evidence("enhancement_prompt_rejected", last_image, force=True)
            if recoverable and self.auto_recover_timeouts:
                raise SubmissionUnconfirmed("强化", message)
            self.stop_event.set()
            self.notify(message)
            raise RuntimeStopped(message)

        while time.monotonic() < deadline:
            # 点击由FAA异步发送；首帧和后续帧均先等待，避免立即读到提交前画面。
            # 绑定和寻找请求各最多13轮，已捕获请求最多重查133轮；均不消耗结果配额。
            # 无弹窗图直接用于四槽校验，不因延长请求配额而增加固定等待。
            time.sleep(POLL_INTERVAL)
            if time.monotonic() >= deadline:
                break
            last_image = self._capture()
            if time.monotonic() >= deadline:
                break
            popup = self.vision.detect_popup(last_image)
            if popup in (PopupKind.BIND_CARD, PopupKind.BIND_CLOVER, PopupKind.BIND_BOTH):
                if check is not None and popup != check.expected_popup:
                    self.stop_event.set()
                    raise RuntimeStopped("[强卡测试] [提交] 实际绑定弹窗与组合预测不同，不确认")
                if not confirm_binding:
                    raise RecognitionError("[强卡测试] [提交] 出现绑定提示，调用方未允许确认")
                binding_visible_checks += 1
                if not binding_confirmed:
                    time.sleep(RESULT_SETTLE_DELAY)
                    self._check_running()
                    self._click(425, 353)
                    binding_confirmed = True
                elif binding_visible_checks >= PROMPT_CHECKS:
                    reject_prompt("[强卡测试] [提交] 绑定提示确认后仍未关闭，13轮检查已用完，不重复确认",
                                  recoverable=True)
                continue
            if popup == PopupKind.UNKNOWN:
                self.stop_event.set()
                self.notify("出现未知弹窗，已停止强卡，请检查游戏画面。")
                raise RuntimeStopped("[强卡测试] [提交] 未知弹窗")
            if popup == PopupKind.PROCESSING:
                if needs_binding and not binding_confirmed:
                    reject_prompt("[强卡测试] [提交] 未完成预期绑定确认便出现请求提交框，不继续强化")
                if processing_seen:
                    processing_checks += 1
                    if processing_checks >= PROCESSING_CHECKS:
                        reject_prompt(f"[强卡测试] [提交] 请求提交框{PROCESSING_CHECKS}轮检查后仍未消失，结果未确认",
                                      recoverable=True)
                processing_seen = True
                waiting_for_page = False
                continue
            actual_page = self.vision.detect_page(last_image)
            if actual_page == PageKind.UNKNOWN:
                # 10星成功可触发任务完成黑屏：页面/卡槽像素同时变暗，不能按这些像素记账。
                # 仅已提交的结果等待阶段容忍暂时不可见；不点遮罩、不重发强化，也不放宽识别阈值。
                waiting_for_page = True
                continue
            waiting_for_page = False
            if actual_page != PageKind.ENHANCE:
                raise RecognitionError(f"[强卡测试] [页面] 需要卡片强化，实际为{actual_page}")
            if needs_binding and not binding_confirmed:
                binding_checks += 1
                if binding_checks >= PROMPT_CHECKS:
                    unchanged = identities(self.vision.recognize_slots(last_image)) == initial_slots
                    reject_prompt("[强卡测试] [提交] 13轮检查未找到预期绑定提示，结果未确认",
                                  recoverable=unchanged)
                continue
            after = self.vision.recognize_slots(last_image)
            if all(card.kind == CellKind.EMPTY for card in after[1:]):
                main = after[0]
                if main.kind == CellKind.CARD and main.precise_name == before[0].precise_name:
                    allowed = {before[0].star + 1, before[0].star if before[0].star < 6 else before[0].star - 1}
                    if main.star in allowed:
                        if check is not None and (main.bound != check.expected_bound or
                                                 (check.expected_popup != PopupKind.NONE and not binding_confirmed)):
                            self.stop_event.set()
                            raise RuntimeStopped("[强卡测试] [提交] 主卡绑定变化或确认流程与预测不同")
                        # 低星失败可能不变星；须全部副卡为空、主卡合法且绑定符合预测，而非任意画面变化。
                        self._enhancement_confirmed_ms = time.time_ns() // 1_000_000
                        time.sleep(RESULT_SETTLE_DELAY)
                        self._check_running()
                        self._last_enhancement_result_image = last_image.copy()
                        self.last_inventory = None
                        return after
            # 只把原组合一直未动视为可能吞点击。出现错卡、未知格或非法结果时保留现场。
            if slots_unchanged:
                slots_unchanged = identities(after) == initial_slots
            # 未见请求时最多13轮寻找，无效槽不计结果配额；完整合法结果可提前返回。
            if not processing_seen and request_seek_checks < PROMPT_CHECKS:
                request_seek_checks += 1
                continue
            result_checks += 1
            if result_checks >= RESULT_CHECKS:
                self.save_workbench_evidence("enhancement_rejected", last_image, force=True)
                if self.auto_recover_timeouts and slots_unchanged:
                    raise SubmissionUnconfirmed("强化", "[强卡测试] [强化] 提交后四槽始终未变化，可能卡顿或有永久副卡")
                self.stop_event.set()
                self.notify(PERMANENT_WARNING)
                raise RuntimeStopped(PERMANENT_WARNING)
        # 无法从“没动静”证明一定是永久卡；B循环可刷新重建会话，但绝不直接再点原组合。
        if self.evidence_dir:
            os.makedirs(self.evidence_dir, exist_ok=True)
            stamp = time.time_ns()
            for label, image in (("before", before_image), ("timeout", last_image)):
                cv2.imencode(".png", image)[1].tofile(os.path.join(self.evidence_dir, f"{stamp}_{label}.png"))
        if self.auto_recover_timeouts:
            raise SubmissionTimedOut("强化", timeout)
        self.stop_event.set()
        message = ("[强卡测试] [页面] 强化已提交，但页面被遮挡或持续不可识别，等待恢复超时，已停止。"
                   "结果尚未确认，不会重复强化或扣减账本，请查看现场。" if waiting_for_page else PERMANENT_WARNING)
        self.notify(message)
        raise RuntimeStopped(message)


class SynthesisWorker(threading.Thread):
    """单步工作线程：收到中止异常后退出，不继续后续制作或强化操作。"""

    def __init__(self, runtime, operation):
        """operation接收runtime；结果或异常保留供调用方查看。"""
        super().__init__(daemon=True)
        self.runtime = runtime
        self.operation = operation
        self.result = None
        self.error = None

    def run(self):
        """异常结束当前工作；普通错误也中止，不能悄悄吞掉后继续点击。"""
        try:
            self.result = self.operation(self.runtime)
        except RuntimeStopped as error:
            self.error = error
            self.runtime.stop_event.set()
        except RecognitionError as error:
            self.error = error
            self.runtime.stop_event.set()
            self.runtime.notify(f"强卡识别未能确认，已停止：{error}")
        except Exception as error:
            self.error = error
            self.runtime.stop_event.set()
            self.runtime.notify(f"强卡模块异常，已停止: {error}")
