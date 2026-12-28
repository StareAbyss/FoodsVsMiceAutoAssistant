"""连续制作—开包—强化执行器；实际获取后扫描、强化后按已确认结果记账。"""

import time

from function.card_enhancer.runtime.b_planner import CraftAction, EnhanceAction, StopAction
from function.card_enhancer.runtime.batch_planner import BatchBPlanner
from function.card_enhancer.runtime.pack_planner import PackBPlanner
from function.card_enhancer.runtime.a_planner import APlanner
from function.card_enhancer.runtime.card_packs import PackAction
from function.card_enhancer.runtime.models import CellKind, InventoryLayoutChanged, PageKind, RecognitionError, RuntimeStopped, SubmissionUnconfirmed, RecoveryFailed
from function.card_enhancer.runtime.policy import backpack_space, validate_run
from function.card_enhancer.runtime.reconciliation import compare_card_inventory
from function.card_enhancer.ui.enhancement_statistics import CardSnapshot, EnhancementRecord


GAME_REFRESH_INTERVAL = 2000
_REFRESH_DUE = object()


class BRunner:
    """初始化建账、制卡后全扫，强化后按已确认结果更新；异常不重复提交。"""

    def __init__(self, runtime, plan, rules, control, log=lambda text: None, recorder=None, state_feed=None,
                 planner_type=None, run_started_at=None, uploads=None):
        self.runtime, self.plan, self.rules = runtime, plan, rules
        self.control, self.log, self.recorder = control, log, recorder
        # 默认接批量调度；旧单缺口调度保留为离线对照，不增加实际方案config字段。
        planner_type = planner_type or (APlanner if plan["mode"] == "target_card_interrupt" else
                                        PackBPlanner if plan["use_card_packs"] else BatchBPlanner)
        self.planner = planner_type(plan, rules, log)
        self.planner.check_control = control.check
        self.crafted = 0
        self.attempts = 0
        self.house_attempts = 0
        self.game_attempts = 0
        self.runtime.run_control = control
        # 仅发布已作出的决策，不让展示层参与选卡、配方轮换或中止判断。
        self.state_feed = state_feed
        self.uploads = uploads
        self._recovery_craft_before = None
        self._after_recovery = False
        self._active_craft_actions = ()
        self._run_started_at = run_started_at

    def _publish_run_statistics(self, active):
        """只发布确认次数及整轮耗时；包括制作、等待与恢复，不为统计追加游戏扫描。"""
        if self.state_feed is not None:
            self.state_feed.update(enhancement_count=self.attempts, run_active=active,
                                   run_elapsed_seconds=max(0.0, time.monotonic() - self._run_started_at))

    def _snapshot(self, card):
        rule = self.rules.get(card.precise_name.rsplit("-", 1)[0])
        return CardSnapshot(card.precise_name, card.star, card.bound, rule.quality if rule else None)

    def _record(self, action, result=None, note=""):
        if self.recorder is None:
            return
        # 概率来自本次提交前的同一张核准截图；未知留空，不用计算值补造游戏读数。
        rates = getattr(self.runtime, "_last_enhancement_rates", None)
        check = getattr(self.runtime, "_last_enhancement_check", None)
        clover = check.clover if check is not None else None
        subs = tuple(self._snapshot(value.card) for value in action.selected[1:])
        event = EnhancementRecord(
            main=self._snapshot(action.selected[0].card), subs=subs + (None,) * (3 - len(subs)),
            timestamp=getattr(self.runtime, "_enhancement_submit_time", time.time()), main_role=action.main_role,
            result=None if result is None else result.success,
            clover_name=None if clover is None or clover.empty else clover.name,
            clover_bound=None if clover is None or clover.empty else clover.bound,
            original_success_rate=None if rates is None else rates.original,
            extra_success_rate=None if rates is None else rates.extra,
            main_after=None if result is None else self._snapshot(result.after_main),
            note=note,
        )
        self.recorder.record(event)
        if self.uploads is not None and result is not None:
            self.uploads.append(event, getattr(self.runtime, "_enhancement_confirmed_ms", None))

    def run(self):
        """消费未确认时只允许刷新、解锁和重新建账，不在旧会话重发结果未知的操作。

        连续三次恢复仍无已确认进展后停止；普通识别错误、未知弹窗不套用此恢复流程。
        用户在超时或恢复阶段中止时不清未知卡槽，也不继续密码/进屋/消费阶段。
        正常强化累计达到周期阈值时，先结束已核对的合成屋会话，再刷新重建库存。
        """
        runtime = self.runtime
        previous = getattr(runtime, "auto_recover_timeouts", False)
        runtime.auto_recover_timeouts = True
        recoveries, progress = 0, (self.crafted, self.attempts)
        if self._run_started_at is None:
            self._run_started_at = time.monotonic()

        def refresh_and_replan(refresh, cancellation_reason):
            """两类刷新均作废旧库存规划，保留本次总统计和已确认的材料不足标记。"""
            if self.state_feed is not None:
                self.state_feed.update(cards=None, picture=None, recipes=None, spices=None, clovers=None,
                                       packs=None, current_craft=None, required_clover=None,
                                       phase="刷新游戏并重新核对库存")
            try:
                self.control.check()
                refresh()
                self.control.check()
            except RecoveryFailed:
                # FAA密码失败会发END；这是明确故障，不是用户点击中止。
                raise
            except RuntimeStopped:
                if not self.control.requested.is_set():
                    raise
                self.log(cancellation_reason)
                return cancellation_reason
            self.game_attempts = 0
            if hasattr(self.planner, "pending"):
                self.planner.pending.clear()
            if hasattr(self.planner, "observe_enhancement"):
                self.planner.observe_enhancement()
            return None

        try:
            self._publish_run_statistics(True)
            while True:
                try:
                    result = self._run_session()
                except SubmissionUnconfirmed as error:
                    if self.control.requested.is_set():
                        reason = f"已按用户请求中止；{error}。未刷新、未清槽、未重发。"
                        self.log(reason)
                        return reason
                    current = self.crafted, self.attempts
                    recoveries = recoveries + 1 if current == progress else 1
                    progress = current
                    if recoveries > 3:
                        runtime.stop_event.set()
                        hint = "请检查网络和卡顿情况。"
                        if error.operation == "强化":
                            hint += "请将所用卡片的永久版本放入储藏室。"
                        raise RuntimeStopped(f"[强卡测试] [恢复] 连续三次刷新后仍无已确认进展，已停止。{hint}") from error
                    recover = getattr(runtime, "recover_after_timeout", None)
                    if not callable(recover):
                        runtime.stop_event.set()
                        raise RuntimeStopped("[强卡测试] [恢复] 当前运行器不支持FAA刷新，结果未知，已停止") from error
                    cache = getattr(runtime, "inventory_cache", None)
                    baseline = cache.cards if cache is not None and error.operation == "制作" else None
                    self.log(f"{error}；启动第{recoveries}/3次恢复，不重发原操作。")
                    reason = refresh_and_replan(lambda: recover(error, self.log),
                                                "已按用户请求中止超时恢复；不继续进入合成屋或提交消费操作。")
                    if reason is not None:
                        return reason
                    # 已确认的材料不足仍保留；主卡按重扫后的全体好卡重新选择。
                    self._recovery_craft_before = baseline
                    self._after_recovery = True
                    self.log("[强卡测试] [恢复] 刷新及二级密码验证完成；重新进屋、完整扫描库存后重新规划。")
                else:
                    if result is not _REFRESH_DUE:
                        return result
                    self.log(f"[强卡测试] [周期刷新] 本次刷新后已确认强化{self.game_attempts}次；开始刷新游戏。")
                    reason = refresh_and_replan(lambda: runtime.refresh_after_settlement(self.log),
                                                "已按用户请求中止周期刷新；不继续进入合成屋或提交消费操作。")
                    if reason is not None:
                        return reason
                    self.log("[强卡测试] [周期刷新] 刷新及二级密码验证完成；重新进屋、完整扫描库存后重新规划。")
        finally:
            runtime.auto_recover_timeouts = previous
            self._publish_run_statistics(False)

    def _run_session(self):
        """返回停止原因或周期刷新请求；未知结果不清槽、不重新提交。"""
        runtime = self.runtime
        safe_to_return = False
        previous_retention = getattr(runtime, "retain_main_for_run", False)
        try:
            self.control.check()
            mode = "A" if self.plan["mode"] == "target_card_interrupt" else "B"
            self.log(f"开始{mode}模式；先核对页面、卡槽和完整库存。二级密码由FAA提前输入。")
            reopened = runtime.prepare_house_for_run()
            self.house_attempts = 0
            self.log("已关闭旧合成屋并重新进入；清除旧位置，开始重新扫描。" if reopened else
                     "已从屋外进入合成屋；开始初始化扫描。")
            if any(card.kind != CellKind.EMPTY for card in runtime.read_slots()):
                raise RecognitionError("启动前卡槽须为空，请先手动取回原有卡片")
            safe_to_return = True
            rows = runtime.scan_cards(progress=self.log)
            validate_run(self.plan, rows, self.rules)
            if self._recovery_craft_before is not None:
                difference = compare_card_inventory(self._recovery_craft_before, rows)
                allowed = {(action.name + "-0", action.star) for action in self._active_craft_actions}
                if difference.removed or any((value.precise_name, value.star) not in allowed for value in difference.added):
                    raise RecognitionError("[强卡测试] [恢复复核] 刷新前后的制卡库存变化不符合本轮需求，停止")
                actual = sum(value.count for value in difference.added)
                self.crafted += actual
                self._recovery_craft_before = None
                self.log(f"[强卡测试] [恢复复核] 中断制作轮实际新增{actual}张；资源以重扫实物为准，不按未知点击扣账。")
            stop = self.planner.check_target_inventory(rows)
            capacity, free = backpack_space(rows)
            self.log(f"背包扫描完成：已开放{capacity}格，空位{free}格；{self.planner.progress_text()}。")
            if stop is not None and not self._after_recovery:
                if self.state_feed is not None:
                    self.state_feed.action(self.planner, stop)
                self.log(stop.reason)
                return stop.reason
            runtime.select_clover(0, self.plan["binding_policy"])
            runtime.clear_production_slots()
            recipes = runtime.scan_recipes(progress=self.log)
            spices = runtime.scan_spices()
            clovers = runtime.scan_clovers()
            if self.plan["use_card_packs"]:
                self.log("初始化卡包库存；只识别彩色随机卡包，不使用其他消耗品。")
                packs, rows = runtime.scan_packs(self.plan["binding_policy"])
                validate_run(self.plan, rows, self.rules)
                self.planner.packs = packs
                if self.state_feed is not None:
                    self.state_feed.update(packs=packs)
                stop = stop or self.planner.check_pack_inventory()
            if hasattr(runtime, "initialize_inventory_cache"):
                runtime.initialize_inventory_cache(rows, recipes, spices, clovers)
            self._after_recovery = False
            if stop is not None:
                if self.state_feed is not None:
                    self.state_feed.action(self.planner, stop)
                self.log(stop.reason)
                return stop.reason
            if hasattr(runtime, "retain_main_for_run"):
                runtime.retain_main_for_run = True
            layout_retries = 0
            while True:
                self.control.check()
                action = stop or self.planner.next_action(rows, recipes, spices, clovers)
                # 停止优先；否则在下一次消费前退出会话，已规划的旧坐标不得带入刷新后的库存。
                if self.game_attempts >= GAME_REFRESH_INTERVAL and not isinstance(action, StopAction):
                    if hasattr(runtime, "release_retained_main"):
                        with self.control.cleanup():
                            runtime.release_retained_main()
                    return _REFRESH_DUE
                # 达到100次不打断现成路径；只在下一步要制卡时重进，随后执行原需求。
                # 不重新初始化/规划、不重扫道具；制卡结束已有的扫描会更新重排后的卡片位置。
                if isinstance(action, CraftAction) and self.house_attempts >= 100:
                    self.log(f"[强卡测试] [周期重进] 本次进屋已强化{self.house_attempts}次；制卡前关闭重进，随后继续原制卡需求。")
                    if self.state_feed is not None:
                        # 保留上次已确认快照，供制卡后首空截止扫描补齐未开放尾格；
                        # 运行器会单独禁止沿用其中的卡片位置，显示快照不参与取卡。
                        self.state_feed.update(phase="重新进入合成屋")
                    runtime.reopen_house_before_crafting(self.plan["binding_policy"])
                    self.house_attempts = 0
                if self.state_feed is not None:
                    self.state_feed.action(self.planner, action)
                if isinstance(action, StopAction):
                    if hasattr(runtime, "release_retained_main"):
                        with self.control.cleanup():
                            runtime.release_retained_main()
                    self.log(action.reason)
                    return action.reason
                if isinstance(action, PackAction):
                    actions = (self.planner.take_pack_round(action) if hasattr(runtime, "open_pack_round") and
                               hasattr(self.planner, "take_pack_round") else (action,))
                    detail = "、".join(f"{value.star}星×{value.count}包" for value in actions)
                    self.log(f"批量开卡包：{detail}，合计最多{sum(value.count for value in actions)}包；批末实扫核对产出。")
                    with self.control.operation():
                        opened = (runtime.open_pack_round(actions, self.plan["binding_policy"])
                                  if hasattr(runtime, "open_pack_round") else
                                  runtime.open_pack_batch(action, self.plan["binding_policy"]))
                    before, rows, self.planner.packs = rows, opened.inventory_after, opened.packs_after
                    self.house_attempts = 0  # 开包本身已经关闭并重新进入合成屋。
                    validate_run(self.plan, rows, self.rules)
                    if self.state_feed is not None:
                        self.state_feed.update(packs=opened.packs_after)
                    stop = self.planner.check_pack_inventory()
                    self.planner.observe_pack_round(actions, before, rows, opened.actual)
                    if not opened.actual:
                        self.planner.empty_pack_stars.update(opened.unavailable_stars or (value.star for value in actions))
                    rewards = opened.actual if opened.rewards is None else opened.rewards
                    self.log(f"开包完成：计划{sum(value.count for value in actions)}包，确认奖励{rewards}次，实扫新增{opened.actual}张。")
                    continue
                if isinstance(action, CraftAction):
                    rule = self.rules[action.name]
                    if getattr(runtime, "inventory_cache", None) is None and not runtime.probe_crafting(
                            rule, action.star, self.plan["binding_policy"], recipes):
                        self.planner.blocked_recipes.add(action.name)
                        if hasattr(self.planner, "pending"):
                            self.planner.pending.clear()
                        if self.state_feed is not None:
                            self.state_feed.update(blocked_recipes=frozenset(self.planner.blocked_recipes))
                        self.log(f"{action.name}配方身份及材料图案已确认，但制作按钮持续不可点；本轮改用其他配方。")
                        continue
                    actions = (self.planner.take_craft_round(action) if hasattr(runtime, "craft_round") and
                               getattr(runtime, "inventory_cache", None) is not None and
                               hasattr(self.planner, "take_craft_round") else (action,))
                    self._active_craft_actions = actions

                    def start_segment(segment):
                        """仅记录正在执行的配方并展示，不锁定后续强化卡面或计作实际产量。"""
                        self.planner.note_craft(segment.name)
                        if self.state_feed is not None:
                            self.state_feed.action(self.planner, segment)
                        self.log(f"批量制作：{segment.name}，{segment.star}星，需求{segment.count}张")

                    with self.control.operation():
                        if len(actions) > 1:
                            self.log(f"[强卡测试] [一轮制作] 合并{len(actions)}档需求，结束后统一扫描一次卡片背包。")
                            round_result = runtime.craft_round(actions, self.plan["binding_policy"], self.plan,
                                                               self.rules, on_segment=start_segment)
                            results = round_result.results
                            rows, recipes, spices = (round_result.inventory_after, round_result.recipes_after,
                                                     round_result.spices_after)
                        else:
                            start_segment(action)
                            result = runtime.craft_batch(rule, action.star, action.count, self.plan["binding_policy"], self.plan, self.rules)
                            results = (result,)
                            rows, recipes, spices = result.inventory_after, result.recipes_after, result.spices_after
                    if len(results) < len(actions):
                        self.planner.pending.clear()
                    for segment, result in zip(actions, results):
                        if hasattr(self.planner, "observe_acquisition"):
                            self.planner.observe_acquisition(result.actual)
                        if hasattr(self.planner, "observe_craft"):
                            self.planner.observe_craft(segment, result)
                        self.crafted += result.actual
                        self.log(f"制作完成：{segment.name} {segment.star}星，尝试{result.attempted}张，实际新增{result.actual}张；"
                                 "卡片背包已核对，配方和香料按实际新增数量扣减。")
                        if getattr(result, "material_shortage", False):
                            self.planner.blocked_recipes.add(segment.name)
                            if self.state_feed is not None:
                                self.state_feed.update(blocked_recipes=frozenset(self.planner.blocked_recipes))
                            self.log(f"{segment.name}配方及香料仍足够，但制作按钮稳定不可点；标记素材不足并改用其他配方。")
                        if result.warnings:
                            raise RuntimeStopped("实际物品扣减需要人工复核：" + "；".join(result.warnings))
                    self.planner.check_target_inventory(rows)
                    # 尚未执行任何档位的中止交给外层安全收尾，不能继续读取未定义的单档result。
                    continue
                elif isinstance(action, EnhanceAction):
                    main = action.selected[0].card
                    sides = "、".join(f"{value.card.precise_name} {value.card.star}星" for value in action.selected[1:])
                    self.log(f"强化：{main.precise_name} {main.star}→{main.star + 1}；副卡：{sides}")
                    runtime._enhancement_submitted = False
                    try:
                        with self.control.operation():
                            result = runtime.enhance_once(self.plan, action.selected, self.rules, main.precise_name)
                    except InventoryLayoutChanged:
                        if (getattr(runtime, "inventory_cache", None) is None or
                                getattr(runtime, "_enhancement_submitted", False) or layout_retries >= 1):
                            raise
                        # 取卡前的局部校验不符才触发一次完整重扫；已提交或连续不符绝不重复强化。
                        runtime.take_back_cards()
                        runtime.select_clover(0, self.plan["binding_policy"])
                        rows = runtime.scan_cards(stop_at_empty=False, progress=self.log)
                        runtime.inventory_cache.cards = rows
                        layout_retries += 1
                        self.log("卡片位置与账本不同；尚未提交强化，取回并完整重扫一次后重新选卡。")
                        continue
                    except Exception as error:
                        if getattr(runtime, "_enhancement_submitted", False):
                            self._record(action, note=f"已提交但完整结果未核验：{error}")
                        raise
                    self._record(action, result, "；".join(result.warnings))
                    layout_retries = 0
                    self.attempts += 1
                    self.house_attempts += 1
                    self.game_attempts += 1
                    self._publish_run_statistics(True)
                    rows, clovers = result.inventory_after, result.clovers_after
                    if hasattr(self.planner, "observe_enhancement"):
                        self.planner.observe_enhancement()
                    self.planner.check_target_inventory(rows)
                    outcome = "成功" if result.success else "失败"
                    self.log(f"强化{outcome}：现为{result.after_main.star}星，{'绑定' if result.after_main.bound else '不绑'}；"
                             f"{self.planner.progress_text()}。")
                if result.warnings:
                    raise RuntimeStopped("实际物品扣减需要人工复核：" + "；".join(result.warnings))
        except SubmissionUnconfirmed:
            # 即使同时收到中止，也不能把消费超时当作可安全清槽的未提交操作。
            raise
        except RuntimeStopped:
            if self.control.requested.is_set() and not runtime.stop_event.is_set():
                # 请求中止发生在未提交的准备/扫描，或已完整核验的收尾；只取回，不消耗。
                if safe_to_return and not getattr(runtime, "_pack_outside_house", False):
                    with self.control.cleanup():
                        runtime.goto_page(PageKind.ENHANCE)
                        if hasattr(runtime, "release_retained_main"):
                            runtime.release_retained_main()
                        runtime.take_back_cards()
                        runtime.select_clover(0, self.plan["binding_policy"])
                        runtime.clear_production_slots()
                        runtime.goto_page(PageKind.ENHANCE)
                reason = (f"已按用户请求中止；实际制作{self.crafted}张、强化{self.attempts}次；"
                          f"{self.planner.progress_text()}。")
                self.log(reason)
                return reason
            raise
        finally:
            if hasattr(runtime, "retain_main_for_run"):
                runtime.retain_main_for_run = previous_retention
