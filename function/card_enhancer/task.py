"""FAA 任务序列与强卡运行器之间的边界。"""

from function.card_enhancer.ui.plan_store import DEFAULT_PLAN_UUID, local_plan_store, validate_plan


TASK_TYPE = "强卡器"
TEMPORARY_SEQUENCE_NAME = "单例强卡临时序列"


def temporary_sequence(plan_uuid):
    """使用普通任务事项结构；不改写当前序列或在磁盘登记临时文件。"""
    return [{"task_id": 1, "enabled": True, "task_type": TASK_TYPE,
             "task_args": {"enhancement_plan_uuid": plan_uuid}}]


def resolve_plan(plan_uuid):
    """只运行明确选择的已保存方案；无效或缺失时不替换为默认方案。"""
    from function.card_enhancer.runtime.b_planner import validate_execution_plan
    from function.card_enhancer.runtime.rules import load_local_rules

    store = local_plan_store()
    if plan_uuid == DEFAULT_PLAN_UUID:
        store.restore_default()
    path = store.find_by_uuid(plan_uuid)
    if path is None:
        raise ValueError("找不到所选强化方案，请在任务事项里重新选择。")
    plan = store.load(path)
    if plan["meta_data"]["uuid"] != plan_uuid:
        raise ValueError("所选强化方案的 UUID 已变化，请重新选择。")
    validate_plan(plan, require_pack_coverage=True)
    rules = load_local_rules()
    validate_execution_plan(plan, rules)
    return path.stem, plan, rules


def run_task(faa_dict, opt, plan_uuid, control, emit, *, player_selection=None, save_images=False, snapshot=None):
    """在 FAA 当前序列线程内依次执行，复用既有账号对象和动作队列。"""
    from function.card_enhancer.runtime.execution_session import check_player_passwords
    from function.card_enhancer.runtime.ui_worker import BRunWorker

    if player_selection is None:
        players_by_channel = {}
        for player, faa in sorted(faa_dict.items()):
            players_by_channel.setdefault(faa.channel, player)
        players = tuple(players_by_channel.values())
    else:
        players = tuple(player_selection)
    emit(("begin", players, plan_uuid))
    try:
        if not players or any(player not in faa_dict for player in players):
            raise ValueError("所选玩家未在 FAA 当前执行模式中启用。")
        check_player_passwords(players, opt)
        # 单例确认后可能还要启动窗口，期间编辑方案不能改变本次已确认的风险。
        name, plan, rules = resolve_plan(plan_uuid) if snapshot is None else snapshot
        for player in players:
            if control.requested.is_set():
                return False
            faa = faa_dict[player]
            emit(("active", player))
            emit(("message", player, f"本次使用强化方案【{name}】。"))
            # 直接调用 run；不另启 QThread 或独占动作队列。
            worker = BRunWorker(plan, faa.channel, rules, player=player, auto_unlock=True,
                                save_process_images=save_images, faa=faa, control=control)
            worker.message.connect(lambda text, p=player: emit(("message", p, text)))
            worker.state_changed.connect(lambda state, p=player: emit(("state", p, state)))
            worker.run()
            reason, failed = worker.result
            emit(("outcome", player, reason, failed))
            if failed or control.requested.is_set():
                # 现场尚未核验时，下一事项也不能贸然继续点击。
                return False
        return True
    except Exception as error:
        for player in players or (1,):
            emit(("message", player, f"强化未继续：{error}"))
            emit(("outcome", player, str(error), True))
        return False
    finally:
        emit(("end",))
