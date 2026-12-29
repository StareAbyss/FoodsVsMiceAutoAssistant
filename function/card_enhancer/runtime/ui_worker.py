"""Qt桥接独立强化执行器；两P分别发出日志/快照，不调用正式FAA的信息输出。"""

from copy import deepcopy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import time

from PyQt6.QtCore import QThread, pyqtSignal

from function.card_enhancer.paths import enhancer_data_dir
from function.card_enhancer.runtime.b_runner import BRunner
from function.card_enhancer.runtime.run_control import RunControl
from function.card_enhancer.runtime.execution_session import ExecutionSession


class BRunWorker(QThread):
    """游戏工作在后台，信号在UI主线程更新；每次运行独立快照及证据目录。"""

    message = pyqtSignal(str)
    outcome = pyqtSignal(str, bool)
    state_changed = pyqtSignal(object)

    def __init__(self, plan, channel, rules, parent=None, *, player=1, auto_unlock=False, settings=None, session=None,
                 save_process_images=False, faa=None, control=None):
        super().__init__(parent)
        self.plan, self.channel, self.rules = deepcopy(plan), channel, dict(rules)
        self.player, self.auto_unlock, self.settings = player, auto_unlock, deepcopy(settings)
        self.save_process_images = bool(save_process_images)
        self.faa = faa
        self.session = None if faa is not None else (session or ExecutionSession({player: channel}, {player: auto_unlock}))
        self.control = control if control is not None else RunControl()
        self.result = ("未完成强化", True)

    def request_stop(self):
        self.control.request_stop()

    def run(self):
        stream, runtime, feed, failed = None, None, None, False
        started_at = time.monotonic()

        def report(text):
            """UI信号与本次文本日志使用同一内容，写失败则停止执行。"""
            self.message.emit(text)
            if stream is not None:
                stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%H:%M:%S")
                stream.write(f"[{stamp}] {text}\n")
                stream.flush()

        try:
            from function.card_enhancer.runtime.runtime import FAAWindowTransport
            from function.card_enhancer.runtime.state_feed import LiveStateFeed, ObservedSynthesisRuntime
            from function.card_enhancer.ui.enhancement_statistics import EnhancementStatsRecorder
            from function.card_enhancer.runtime.statistics_upload import RunUploads, start_uploads
            self.control.check()
            if not self.auto_unlock:
                raise ValueError(f"{self.player}P 未开启 FAA 自动二级密码，无法开始强卡。")
            feed = LiveStateFeed(self.plan, self.channel, self.rules, self.state_changed.emit, self.message.emit)
            feed.update(phase="准备执行", run_active=True, run_elapsed_seconds=time.monotonic() - started_at)
            faa = self.faa
            if faa is None:
                root, handle = self.session.acquire(self.player, self.control)
                faa = SimpleNamespace(handle=handle, handle_360=root, channel=self.channel, player=self.player,
                                      print_warning=report, auto_unlock=self.auto_unlock,
                                      execution_player=self.player, execution_settings=self.settings,
                                      execution_players=tuple(self.session.channels))
            stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S_%f")
            run_name = f"b_run_{stamp}_p{self.player}"
            output = enhancer_data_dir() / "runs" / run_name
            output.mkdir(parents=True, exist_ok=False)
            stream = output.joinpath("run.log").open("x", encoding="utf-8")
            with output.joinpath("plan.json").open("x", encoding="utf-8") as file:
                json.dump(self.plan, file, ensure_ascii=False, indent=2)
            transport = (FAAWindowTransport(faa, shared_faa=True, auto_unlock=self.auto_unlock)
                         if self.faa is not None else FAAWindowTransport(faa))
            if self.faa is not None:
                transport.refresh_handles()
            feed.update(phase="刷新并验证二级密码")
            report(f"[强卡器] [启动] {self.player}P 先刷新游戏并验证二级密码，再进入合成屋。")
            # 登录/解锁前不构建保存画面证据的运行器，失败不会把密码页面保存到截图。
            transport.recover_game(self.control, report)
            self.control.check()
            feed.update(phase="读取库存")
            runtime = ObservedSynthesisRuntime(transport, notify=report, evidence_dir=str(output),
                                               run_control=self.control, state_feed=feed,
                                               save_process_images=self.save_process_images)
            report(f"{self.player}P窗口：{self.channel}；证据目录：{output}")
            with RunUploads(start_uploads()) as uploads, EnhancementStatsRecorder(self.plan) as recorder:
                report(f"本次强化CSV：{recorder.path}")
                reason = BRunner(runtime, self.plan, self.rules, self.control, report, recorder, feed,
                                 run_started_at=started_at, uploads=uploads).run()
            # 正常返回时关闭合成屋，让同一任务序列接下来的事项从游戏主页开始。
            if self.faa is not None and not self.control.requested.is_set():
                runtime.leave_house(policy=self.plan["binding_policy"])
            feed.update(phase=reason, current_craft=None)
            self.result = (reason, False)
            self.outcome.emit(reason, False)
        except Exception as error:
            failed = True
            if feed is not None:
                feed.update(phase=f"已停止：{error}", current_craft=None)
            separator = "" if str(error).endswith(("。", "！", "？")) else "。"
            message = f"已停止：{error}{separator}未确认的操作不会自动重试，请查看现场与证据。"
            self.message.emit(message)
            if stream is not None:
                try:
                    stream.write(message + "\n")
                    stream.flush()
                except OSError as log_error:
                    self.message.emit(f"停止原因的日志写入失败：{log_error}")
            self.result = (str(error), True)
            self.outcome.emit(*self.result)
        finally:
            if feed is not None:
                feed.update(run_active=False, run_elapsed_seconds=time.monotonic() - started_at)
            if runtime is not None and not runtime.recovery_in_progress and (self.save_process_images or failed):
                try:
                    runtime.save_workbench_evidence("run_final", runtime.transport.capture(), force=failed)
                except Exception as error:
                    self.message.emit(f"最终画面保存失败：{error}")
            try:
                if self.session is not None:
                    self.session.finish(self.player)
            except Exception as error:
                self.message.emit(f"动作队列收尾失败：{error}")
            finally:
                if stream is not None:
                    stream.close()
