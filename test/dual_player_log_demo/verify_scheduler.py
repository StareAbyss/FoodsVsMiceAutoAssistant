"""隔离执行真实任务分派，验证两层嵌套、双单人批次、失败、子线程归属。"""

if __name__ == "__main__":
    import ast,copy,threading,time,subprocess,sys
    from types import SimpleNamespace as NS
    from unittest.mock import Mock,mock_open
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from uuid import uuid4
    from function.common.run_log_context import RunLogRoute,current_log_route,use_log_route
    def classes(source, env):
     tree=ast.parse(source)
     src=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="ThreadTodo")
     src.bases=[]
     src.body=[n for n in src.body if isinstance(n,ast.FunctionDef) and n.name in ("task_sequence","battle_1_n_n","run_thread_2")]
     helpers=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("_valid_battle_players","_requires_two_battle_players","_has_two_battle_players")]
     exec(compile(ast.fix_missing_locations(ast.Module(body=helpers+[src],type_ignores=[])),"todo.py","exec"),env)
     return env["ThreadTodo"]
    def simple(id,typ,alias="",**args):return {"task_id":id,"task_type":typ,"alias":alias,"task_args":args}
    def battle(id,stage,player,alias=""):
     return simple(id,"战斗",alias,stage_id=stage,player=player,need_key=False,max_times=1,dict_exit={},global_plan_active=False,deck=1,battle_plan_1p="a",battle_plan_2p="b")
    def seq(id,uuid,alias=""):return simple(id,"任务序列",alias,sequence_integer=1,task_sequence_uuid=uuid)
    main=[seq(1,"nested","日常"),simple(9,"签到",player=[1])]
    child=[seq(2,"deep","刷图")]
    deep=[battle(2,"NO-1-1",[1,2],"组队"),battle(3,"NO-1-2",[1,2]),battle(4,"NO-1-3",[1]),battle(5,"NO-1-4",[2]),battle(6,"NO-1-5",[1]),battle(7,"NO-1-6",[2])]
    def run(source,fail=False):
     events=[]; calls={1:[],2:[]};dispatches=[];threads=[];lock=threading.Lock();ready1=threading.Event();ready2=threading.Event()
     def emit(text="",**kw):
      r=kw.get("log_route") or current_log_route()
      if r and kw.get("shared"):r=r.for_player(0)
      with lock:events.append((text,kw.get("task_heading",False),kw.get("parallel_event",""),r))
     signal=NS(PRINT_TO_UI=NS(emit=emit))
     extra=NS(FILE_LOCK=threading.Lock(),TASK_SEQUENCE_UUID_TO_PATH={"root":"root.json","nested":"nested.json","deep":"deep.json"})
     loader=NS(load=Mock(side_effect=[copy.deepcopy(child),copy.deepcopy(deep)]))
     env=dict(SIGNAL=signal,EXTRA=extra,CUS_LOGGER=Mock(),PATHS={"task_sequence":"fake"},copy=copy,
              json=loader,open=mock_open(read_data="[]"),get_task_sequence_list=lambda **kw:["root.json","nested.json","deep.json"],
              normalize_max_card_num=lambda x:x,sleep=lambda x:time.sleep(.005),
              RunLogRoute=RunLogRoute,current_log_route=current_log_route,use_log_route=use_log_route,uuid4=uuid4)
     T=classes(source,env)
     def fake(pid):
      t=T();t.todo_id=pid;t.log_run_id="run";t.task_sequence_uuid="root";t.faa_dict={1:NS(channel="a"),2:NS(channel="b")}
      t._stop_after_enhancer=False;t._enhancer_stop_requested=False;t.model_end_print=lambda text:emit("end "+text)
      t.batch_get_warm_gift=lambda **kw:None;t.batch_top_up_money=lambda **kw:None;t.batch_sign_in=lambda **kw:emit("sign")
      t.my_lock=False;t.extra_opt=None
      def body(**kw):
       calls[pid].append((kw["stage_id"],tuple(kw["player"]),kw["max_times"]))
       route=current_log_route()
       emit(f"play {pid} {kw['stage_id']}")
       if kw["stage_id"]=="NO-1-3":
        ready1.set();assert ready2.wait(3);time.sleep(.03)
        if fail:return "simulated failure"
       if kw["stage_id"]=="NO-1-4":
        ready2.set();assert ready1.wait(3);time.sleep(.005)
      t.battle_1_1_n=body
      return t
     root=fake(1);guest=fake(2)
     root.signal_todo_lock=NS(emit=lambda v:setattr(guest,"my_lock",v))
     guest.signal_todo_lock=NS(emit=lambda v:setattr(root,"my_lock",v))
     def start(kw):
      dispatches.append([q["battle_id"] for q in kw["quest_list"]])
      guest.extra_opt=kw
      worker=threading.Thread(target=guest.run_thread_2);threads.append(worker);worker.start();assert ready2.wait(3)
     root.signal_start_todo_2_battle=NS(emit=start)
     result=root.task_sequence("主序列",1,"root",tasks=copy.deepcopy(main))
     for t in threads:t.join(3);assert not t.is_alive()
     assert current_log_route() is None
     return result,calls,dispatches,events
    base_ref=sys.argv[1] if len(sys.argv)>1 else "HEAD"
    base=subprocess.check_output(["git","show",f"{base_ref}:function/core/todo.py"])
    candidate=Path("function/core/todo.py").read_bytes()
    a=run(base);b=run(candidate)
    assert a[:3]==b[:3],(a[:3],b[:3])
    heads=[s for s,h,e,r in b[3] if h]
    assert heads==["第1项：任务序列（日常）","嵌套序列深度1 · 第2项：任务序列（刷图）","嵌套序列深度2 · 第2项：战斗（组队）","嵌套序列深度2 · 第3项：战斗","嵌套序列深度2 · 第4-7项：多角色单人战斗","第9项：签到","任务序列完成｜收尾工作"],heads
    routes=[(s,r.player_id if r else None) for s,h,e,r in b[3] if s.startswith("play")]
    assert ("play 1 NO-1-3",1) in routes and ("play 2 NO-1-4",2) in routes
    assert any(e=="begin" for s,h,e,r in b[3]) and sum(e=="done" for s,h,e,r in b[3])==2 and sum(e=="end" for s,h,e,r in b[3])==1
    assert any(s=="sign" and r is None for s,h,e,r in b[3])
    assert not any(h and r and r.player_id for s,h,e,r in b[3])
    failed=run(candidate,True)
    assert failed[0][2]=="simulated failure"
    assert not any(s=="任务序列完成｜收尾工作" for s,h,e,r in failed[3])
    assert any(e=="cancel" for s,h,e,r in failed[3])
    print("PASS base/candidate scheduler calls/outcome identical; depth 2 serial+parallel, per-player context, sibling, failure")
    # Verify actual ThreadWithException implementation carries route to worker and restores it.
    import ctypes
    tree=ast.parse(Path("function/common/thread_with_exception.py").read_bytes())
    klass=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="ThreadWithException")
    env=dict(threading=threading,ctypes=ctypes,Mock=Mock,CUS_LOGGER=Mock(),SIGNAL=NS(PRINT_TO_UI=Mock()),
             error_by_merged_dialog=Mock(),current_log_route=current_log_route,use_log_route=use_log_route)
    exec(compile(ast.Module(body=[klass],type_ignores=[]),"thread_with_exception.py","exec"),env)
    seen=[]
    with use_log_route(RunLogRoute("run","batch",2)):
     t=env["ThreadWithException"](target=lambda:seen.append(current_log_route()),is_print=False)
    t.start();t.join()
    assert seen==[RunLogRoute("run","batch",2)] and current_log_route() is None
    print("PASS real child ThreadWithException inherits role from creator")
