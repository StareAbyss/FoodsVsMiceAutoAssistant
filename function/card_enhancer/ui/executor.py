"""独立强化执行器页面：已保存方案、双P后台执行及隔离的日志/可视化监控。"""

from datetime import datetime, timedelta, timezone

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)

from function.card_enhancer.runtime.execution_session import ExecutionSession, load_execution_settings
from function.card_enhancer.ui.live_status import LiveStatusPage
from function.card_enhancer.ui.plan_store import BINDING_POLICY_LABELS, DEFAULT_PLAN_UUID, save_risk_messages, validate_plan


class EnhancementExecutor(QWidget):
    """每P拥有独立方案快照、线程、日志和库存；切换监控不影响正在运行的任务。"""

    running_changed = pyqtSignal(bool)

    def __init__(self, plan_store, card_ids=None, parent=None, *, start_in_faa=None, stop_in_faa=None):
        super().__init__(parent)
        self.plan_store = plan_store
        self.start_in_faa, self.stop_in_faa = start_in_faa, stop_in_faa
        self.faa_running = False
        # 普通序列可能在强卡前后执行其他事项，整个序列结束前都不能单独启动或中止。
        self.sequence_running = False
        self._pending_plans = None
        self.workers, self.plan_paths, self.plan_modes = {}, {}, {}
        self.player_status, self.player_reasons = {}, {}
        self.session_players = ()
        self.monitor_started = False
        self.monitor_player, self.monitor_mode = 1, "log"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        choices = QHBoxLayout()
        mode_column = QVBoxLayout()
        mode_column.addWidget(QLabel("执行模式", self))
        self.mode_combo = QComboBox(self)
        dual_text = "1P+2P（依次运行）" if start_in_faa else "1P+2P 可能抢占鼠标"
        for text, players in (("1P", (1,)), ("2P", (2,)), (dual_text, (1, 2))):
            self.mode_combo.addItem(text, players)
        self.mode_combo.setFixedWidth(190)
        mode_column.addWidget(self.mode_combo)
        choices.addLayout(mode_column)
        self.plan_columns, self.plan_combos = {}, {}
        for player in (1, 2):
            column = QWidget(self)
            column_layout = QVBoxLayout(column)
            column_layout.setContentsMargins(0, 0, 0, 0)
            column_layout.addWidget(QLabel("强化方案" if start_in_faa else f"{player}P执行方案", column))
            combo = QComboBox(column)
            combo.setMinimumWidth(130)
            combo.setToolTip("使用所选的已保存方案；编辑器中的未保存修改不参与执行。")
            column_layout.addWidget(combo)
            self.plan_columns[player], self.plan_combos[player] = column, combo
            choices.addWidget(column, 1)
            combo.currentIndexChanged.connect(self.refresh_controls)
        layout.addLayout(choices)
        if start_in_faa:
            hint = QLabel("可在 FAA 的任务序列中添加「强卡器」事项。", self)
            hint.setObjectName("helperText")
            layout.addWidget(hint)
        options = QHBoxLayout()
        self.save_images_check = QCheckBox("保存过程图像供复盘,会略微降速", self)
        self.save_images_check.setToolTip("保存制作、强化的过程截图。关闭时仍保留运行日志、强化CSV和异常现场图像。")
        options.addWidget(self.save_images_check)
        options.addStretch(1)
        layout.addLayout(options)
        controls = QHBoxLayout()
        self.start_button = QPushButton("开始执行", self)
        self.stop_button = QPushButton("中止强卡", self)
        self.start_button.setFixedWidth(80)
        self.stop_button.setFixedWidth(80)
        self.status_label = QLabel("未运行", self)
        self.status_label.setObjectName("helperText")
        self.status_label.setMinimumWidth(60)
        self.status_label.setWordWrap(True)
        controls.addWidget(self.start_button)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.status_label, 1)
        self.monitor_label = QLabel("当前正在监控1P", self)
        self.view_button = QPushButton("可视化监控", self)
        self.player_button = QPushButton("切换2P", self)
        self.view_button.setFixedWidth(96)
        self.player_button.setFixedWidth(68)
        controls.addWidget(self.monitor_label)
        controls.addWidget(self.view_button)
        controls.addWidget(self.player_button)
        layout.addLayout(controls)
        self.monitor_stack = QStackedWidget(self)
        self.log_pages, self.run_logs, self.live_pages = {}, {}, {}
        for player in (1, 2):
            log_page = QWidget(self.monitor_stack)
            log_layout = QVBoxLayout(log_page)
            log_layout.setContentsMargins(0, 0, 0, 0)
            log = QPlainTextEdit(log_page)
            log.setReadOnly(True)
            log.setMaximumBlockCount(5000)
            log.setPlaceholderText("等待开始。这里显示制作、强化及停止原因。")
            log_layout.addWidget(log, 1)
            clear = QPushButton("清空显示", log_page)
            clear.clicked.connect(log.clear)
            row = QHBoxLayout()
            row.addWidget(clear)
            row.addStretch(1)
            log_layout.addLayout(row)
            live_page = LiveStatusPage(card_ids, self.monitor_stack)
            self.log_pages[player], self.run_logs[player], self.live_pages[player] = log_page, log, live_page
            self.monitor_stack.addWidget(log_page)
            self.monitor_stack.addWidget(live_page)
        layout.addWidget(self.monitor_stack, 1)
        self.mode_combo.currentIndexChanged.connect(self.refresh_controls)
        self.start_button.clicked.connect(self.start_execution)
        self.stop_button.clicked.connect(self.stop_execution)
        self.view_button.clicked.connect(self.toggle_view)
        self.player_button.clicked.connect(self.toggle_player)
        self.refresh_controls()

    def refresh_plans(self, entries):
        """方案增删/重命名后按UUID保留两P选择；运行时不替换已启动的方案快照。"""
        if self.faa_running:
            # 编辑器允许删除正在执行的方案，详情仍应显示启动时的名称。
            self._pending_plans = entries
            return
        self.plan_paths = {plan["meta_data"]["uuid"]: path for path, plan in entries}
        self.plan_modes = {plan["meta_data"]["uuid"]: plan["mode"] for _path, plan in entries}
        for combo in self.plan_combos.values():
            selected = combo.currentData() or DEFAULT_PLAN_UUID
            combo.blockSignals(True)
            try:
                combo.clear()
                for path, plan in entries:
                    combo.addItem(path.stem, plan["meta_data"]["uuid"])
                index = combo.findData(selected)
                combo.setCurrentIndex(index if index >= 0 else combo.findData(DEFAULT_PLAN_UUID))
            finally:
                combo.blockSignals(False)
        self.refresh_controls()

    def set_sequence_running(self, running):
        """同步普通或定时序列的占用状态，单例临时序列由强卡事件单独管理。"""
        self.sequence_running = running
        self._refresh_status()
        self.refresh_controls()

    def refresh_controls(self):
        """仅显示选中玩家的方案框；监控按钮在首次启动前不可交互。"""
        players = self.mode_combo.currentData()
        running = bool(self.workers) or self.faa_running or self.sequence_running
        plan_players = players[:1] if self.start_in_faa else players
        self.mode_combo.setEnabled(not running)
        self.save_images_check.setEnabled(not running)
        for player, column in self.plan_columns.items():
            column.setVisible(player in plan_players)
            self.plan_combos[player].setEnabled(not running)
        supported = all(self.plan_modes.get(self.plan_combos[player].currentData()) in ("material_rotation", "target_card_interrupt")
                        for player in plan_players)
        self.start_button.setEnabled(not running and supported)
        self.start_button.setToolTip("" if supported else "请选择已保存的强化方案。")
        self.stop_button.setEnabled(running and not self.sequence_running)
        self.view_button.setEnabled(self.monitor_started)
        self.player_button.setEnabled(self.monitor_started and len(self.session_players) == 2)
        if not self.monitor_started:
            self.select_monitor(2 if players == (2,) else 1, "log")

    def select_monitor(self, player, mode):
        """仅切换显示的P和视图；库存、滚动位置、统计及文字日志各自保留。"""
        self.monitor_player, self.monitor_mode = player, mode
        self.monitor_stack.setCurrentWidget(self.live_pages[player] if mode == "visual" else self.log_pages[player])
        self.monitor_label.setText(f"当前正在监控{player}P")
        self.view_button.setText("日志监控" if mode == "visual" else "可视化监控")
        self.player_button.setText(f"切换{3 - player}P")

    def toggle_view(self):
        if self.monitor_started:
            self.select_monitor(self.monitor_player, "log" if self.monitor_mode == "visual" else "visual")

    def toggle_player(self):
        if self.player_button.isEnabled():
            self.select_monitor(3 - self.monitor_player, self.monitor_mode)

    def append_log(self, message, player=None):
        """日志送入对应玩家，不因正在监控另一P丢失；用户阅读旧行时不强行滚底。"""
        player = self.monitor_player if player is None else player
        log = self.run_logs[player]
        bar = log.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%H:%M:%S")
        log.appendPlainText(f"[{stamp}] [{player}P] {message}")
        if follow:
            bar.setValue(bar.maximum())

    def start_execution(self):
        """确认所选已保存方案后启动独立线程；未确认或校验失败不能刷新/点击游戏。"""
        if self.workers or self.faa_running or self.sequence_running:
            return
        if self.start_in_faa:
            players = self.mode_combo.currentData()
            self.start_in_faa(self.plan_combos[players[0]].currentData(), players, self.save_images_check.isChecked())
            return
        created, started, session = {}, set(), None
        try:
            from function.card_enhancer.runtime.b_planner import validate_execution_plan
            from function.card_enhancer.runtime.rules import load_local_rules
            from function.card_enhancer.runtime.ui_worker import BRunWorker

            players = self.mode_combo.currentData()
            settings = load_execution_settings()
            channels = {player: settings.channels[player - 1] for player in players}
            unlock = {player: settings.auto_unlock[player - 1] for player in players}
            for player in players:
                if not unlock[player]:
                    raise ValueError(f"请在 FAA「进阶功能 → 二级功能」中启用 {player}P 并填写二级密码。")
            session = ExecutionSession(channels, unlock)
            rules, plans, summaries = load_local_rules(), {}, []
            for player in players:
                identity = self.plan_combos[player].currentData()
                path = self.plan_paths.get(identity)
                if path is None:
                    raise ValueError(f"请选择{player}P执行方案")
                plan = self.plan_store.load(path)
                if plan["meta_data"]["uuid"] != identity:
                    raise ValueError(f"{player}P所选方案已变更，请重新选择")
                try:
                    validate_plan(plan, require_pack_coverage=True)
                    validate_execution_plan(plan, rules)
                except ValueError as error:
                    raise ValueError(f"{player}P方案不可执行：{error}") from error
                plans[player] = plan
                packs = (f"\n优先开1～{min(9, plan['enhancement_limit'] - 1)}星彩色随机卡包补充；开包后核对实际库存。"
                         if plan["use_card_packs"] and plan["enhancement_limit"] > 1 else "")
                risks = "\n".join(save_risk_messages(plan))
                goal = (f"A模式：培养唯一绑定目标【{plan['target_card']}】至{plan['enhancement_limit']}星；根据实际星级准备副卡。"
                        if plan["mode"] == "target_card_interrupt" else
                        f"绑定符合策略的所选素材好卡，恰为{plan['enhancement_limit']}星的库存达到{plan['max_result_count']}张时停止；"
                        "已有计入，超星不计；启动扫描已达标则不制作、不强化。")
                summaries.append(f"{player}P：{channels[player]} · 方案【{path.stem}】\n{goal}\n"
                                 f"绑定策略：{BINDING_POLICY_LABELS[plan['binding_policy']]}{packs}\n{risks}")
            prompt = ("请先手动停止FAA任务，避免两个程序同时操作游戏。\n\n"
                      "启动和超时恢复时会刷新游戏并自动输入二级密码。\n"
                      "请先取回原工作台槽内物品；若已在合成屋，会关闭后重新进入。\n\n" +
                      "\n\n".join(summaries) + ("\n\n1P+2P同时执行可能抢占鼠标。" if len(players) == 2 else "") +
                      "\n\n现在开始实际制作与强化吗？")
            if QMessageBox.question(self, "开始强卡确认", prompt,
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            for player in players:
                worker = BRunWorker(plans[player], channels[player], rules, self, player=player,
                                    auto_unlock=unlock[player], settings=settings.settings, session=session,
                                    save_process_images=self.save_images_check.isChecked())
                created[player] = worker
                worker.message.connect(lambda text, p=player: self.append_log(text, p))
                worker.state_changed.connect(self.live_pages[player].apply_state)
                worker.outcome.connect(lambda reason, failed, p=player: self.worker_outcome(p, reason, failed))
                worker.finished.connect(lambda p=player: self.worker_finished(p))
            self.workers = dict(created)
            self.session_players, self.monitor_started = players, True
            self.player_status = {player: "运行中" for player in players}
            self.player_reasons.clear()
            for player in players:
                self.live_pages[player].begin_run()
                self.run_logs[player].clear()
                self.append_log("已确认启动，使用所选已保存方案；运行中不替换方案。", player)
            self.select_monitor(2 if 2 in players else 1, "visual")
            self.refresh_controls()
            self._refresh_status()
            self.running_changed.emit(True)  # 主窗在启动线程前切到执行器，立即显示对应P的可视化状态。
            for player, worker in created.items():
                worker.start()
                started.add(player)
        except (ValueError, OSError, RuntimeError) as error:
            # 启动一半失败也必须协作中止已启动的P；未启动的P释放会话份额，不能遗留独占队列。
            for player, worker in created.items():
                if player in started:
                    worker.request_stop()
                else:
                    self.workers.pop(player, None)
                    session.finish(player)
                    worker.deleteLater()
            if not self.workers:
                self.refresh_controls()
                self.running_changed.emit(False)
            QMessageBox.warning(self, "无法开始强卡", str(error))

    def stop_execution(self):
        """中止本次所有P，各自核验在途消费并安全收尾，不强杀线程或提前停队列。"""
        if self.sequence_running:
            return
        if self.faa_running:
            self.stop_in_faa()
        for player, worker in self.workers.items():
            worker.request_stop()
            self.append_log("收到中止请求：不再提交新消费；已提交的操作核验后收尾。", player)
            self.player_status[player] = "正在中止"
        self.stop_button.setEnabled(False)
        self._refresh_status()

    def on_faa_event(self, event):
        """在 Qt 主线程显示 FAA 序列发来的强化信息。"""
        kind, *args = event
        if kind == "begin":
            players, plan_uuid = args
            self.session_players = tuple(players) or (1,)
            if self.sequence_running:
                # 序列共用一个方案，按实际启用并去重后的账号显示执行模式。
                mode = self.mode_combo
                for index in range(mode.count()):
                    if mode.itemData(index) == self.session_players:
                        mode.setCurrentIndex(index)
                        break
                if plan_uuid not in self.plan_paths:
                    self.refresh_plans(self.plan_store.scan()[0])
                combo = self.plan_combos[self.session_players[0]]
                combo.setCurrentIndex(combo.findData(plan_uuid))
            self.faa_running = self.monitor_started = True
            self.player_status = {player: "等待运行" for player in self.session_players}
            self.player_reasons.clear()
            for player in self.session_players:
                self.live_pages[player].begin_run()
                self.run_logs[player].clear()
            self.select_monitor(self.session_players[0], "visual")
            self.running_changed.emit(True)
        elif kind == "active":
            self.player_status[args[0]] = "运行中"
        elif kind == "message":
            player, message = args
            self.append_log(message, player)
        elif kind == "state":
            player, state = args
            self.live_pages[player].apply_state(state)
        elif kind == "outcome":
            self.worker_outcome(*args)
        elif kind == "end":
            self.faa_running = False
            if self._pending_plans is not None:
                self.refresh_plans(self._pending_plans)
                self._pending_plans = None
            for player, status in self.player_status.items():
                if status == "等待运行":
                    self.player_status[player] = "未运行"
                elif status == "运行中":
                    # 从 FAA 主窗口停止整个序列时，线程可能来不及发出各玩家的结束事件。
                    self.player_status[player] = "已中止"
            self.running_changed.emit(False)
        if kind in ("begin", "active", "end"):
            self._refresh_status()
            self.refresh_controls()

    def worker_outcome(self, player, reason, failed):
        self.player_status[player] = "异常停止" if failed else "已结束"
        self.player_reasons[player] = reason
        self._refresh_status()

    def _refresh_status(self):
        status = "；".join(f"{player}P{text}" for player, text in sorted(self.player_status.items()))
        if self.sequence_running:
            hint = "FAA任务序列运行中，暂时禁用强卡器单例运行。"
            status = f"{status}\n{hint}" if self.faa_running and status else hint
        self.status_label.setText(status or "未运行")
        self.status_label.setToolTip("\n".join(f"{player}P：{reason}" for player, reason in sorted(self.player_reasons.items())))

    def worker_finished(self, player):
        """一P结束仍保留另一P执行；全部结束后才恢复执行选择、允许关闭主窗。"""
        worker = self.workers.pop(player, None)
        if worker is not None:
            worker.deleteLater()
        if not self.workers:
            self.refresh_controls()
            self.running_changed.emit(False)
