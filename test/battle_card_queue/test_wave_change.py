"""真实波次生效、队列重建及定时注册的离线回归；不导入完整 FAA。"""
from pathlib import Path
import ast, copy, math, queue, traceback, threading, unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock
from threading import Lock
import numpy as np
root = Path(__file__).resolve().parents[2]
p = root / 'function/core_battle'

def extract(path, name, methods=None, base=None):
    c = next((n for n in ast.parse(path.read_bytes()).body if isinstance(n, ast.ClassDef) and n.name == name))
    if methods is not None:
        c.body = [n for n in c.body if isinstance(n, ast.FunctionDef) and n.name in methods]
    if base is not None:
        c.bases = [ast.Name(id=base, ctx=ast.Load())]
    exec(compile(ast.fix_missing_locations(ast.Module(body=[c], type_ignores=[])), str(path), 'exec'), globals())

class QThread:

    def __init__(self):
        pass

    def start(self):
        self.running = True

    def stop(self):
        self.running = False

    def quit(self):
        pass

    def wait(self):
        pass

    def exec(self):
        pass

class Timer:

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def is_alive(self):
        return False

class ThreadUseCardTimer(QThread):

    def __init__(self, card_queue, faa):
        self.card_queue = card_queue
        self.faa = faa
        self.timer = None

class Clock:

    @staticmethod
    def time():
        return 1000

    @staticmethod
    def sleep(_):
        pass
time = Clock()
CUS_LOGGER = Mock()
SIGNAL = NS(DIALOG=Mock())
EXTRA = NS(EXTRA_LOG_BATTLE=False, SMOOTHIE_LOCK_TIME=0, LOWEST_FPS=5, FULL_BAN_TIME=2)
T_ACTION_QUEUE_TIMER = NS(add_click_to_queue=Mock(), add_move_to_queue=Mock(), print_queue_statue=lambda: 0)
FAA = object
CardManager = object
ROLE_TIMER = 'timer'
ROLE_DRAGON_POT = 'dragon'
get_tweak_plan_random_interval = lambda p: (False, [0, 0])

def resolve_insert_use_card_events(events, cards, resolved_plan_ready):
    return [e for e in events if e['action']['type'] == 'insert_use_card']

def capture_image_png(**kwargs):
    img = np.zeros((596, 950, 4), np.uint8)
    img[552, 670, :3] = [174, 228, 255]
    return img
extract(root / 'function/core/faa/faa_battle.py', 'FAABattle', {'check_wave', 'match_wave', 'use_card_once'}, 'object')
extract(root / 'function/core_battle/card.py', 'Card', {'__init__', 'choice_card', 'put_card', 'use_card', 'record_full_ban', 'reset_full_ban_count'}, 'object')
Card.FULL_BAN_TIME_FACTORS = (1, 1.5, 2, 3)

def fresh(self, game_image=None):
    self.status_cd = False
    self.status_usable = True
    self.state_images['冷却'] = np.ones((1, 1))
Card.fresh_status = fresh
Card.destroy = lambda self: setattr(self, 'faa', None)
extract(root / 'function/core_battle/card_queue.py', 'CardQueue')
extract(p / 'card_manager.py', 'CardManager', {'init_from_battle_plan', 'change_card_plan', 'start_sub_threads', 'stop_sub_threads', 'create_insert_timer_and_start', '_insert_use_card'}, 'QThread')
extract(p / 'card_manager.py', 'ThreadCheckTimer', {'__init__', 'check', 'callback_timer', 'run', 'stop'}, 'QThread')
extract(p / 'card_manager.py', 'ThreadInsertUseCardTimer', {'__init__', 'run', 'stop', 'callback_timer', 'set_timer_for_wave'}, 'QThread')

def loop(w):
    return {'trigger': {'wave_id': w, 'type': 'wave_timer'}, 'action': {'type': 'loop_use_cards'}}

def timed(sec):
    return {'trigger': {'wave_id': 5, 'type': 'wave_timer', 'time': sec}, 'action': {'type': 'insert_use_card', 'slot_id': 1, 'before_shovel': False, 'after_shovel': False, 'location': '1-1'}}

def make_faa(pid, change):
    f = FAABattle()
    f.player = pid
    f.wave = 4
    f.is_main = pid == 1
    f.is_group = True
    f.is_auto_battle = True
    f.need_key = False
    f.handle = pid
    f.handle_360 = pid + 10
    f.battle_lock = Lock()
    f.click_sleep = 0
    f.battle_plan_tweak = {}
    f.kun_cards_info = []
    f.stage_info = {'mat_card_type': 'none'}
    f.banned_card_names = []
    f.fire_elemental_1000 = True
    f.bp_card = {1: [10, 10]}
    f.bp_cell = {'1-1': [pid * 100 + 10, pid * 100 + 10]}
    f.battle_plan = {'events': [loop(0)] + ([loop(5)] if change else []) + ([timed(0), timed(2)] if pid == 1 else [])}

    def plan(w):
        return [{'name': 'test', 'card_id': 1, 'slot_id': 1, 'coordinate_from': [10, 10], 'location': ['2-1' if w == 5 and change else '1-1'], 'coordinate_to': [[pid * 100 + (20 if w == 5 and change else 10)] * 2], 'ergodic': True, 'queue': False, 'kun': 0}]
    f.battle_plan_card = plan(4)
    f.init_battle_plan_card = lambda wave: setattr(f, 'battle_plan_card', plan(wave))
    f.init_battle_plan_shovel = Mock()
    f.use_shovel_all = Mock()
    f.check_end = lambda: False
    f.use_key = lambda: False
    f.update_fire_elemental_1000 = Mock()
    f.print_info = Mock()
    f.print_debug = Mock()
    f.print_warning = Mock()
    f.use_gem_skill = Mock()
    f.auto_pickup = Mock()
    return f

class ChangeCardPlanTest(unittest.TestCase):

    def test_both_players_and_timer_order(self):
        for host, guest in ((False, True), (True, False), (True, True), (False, False)):
            for timer_first in (False, True):
                with self.subTest(host_change=host, guest_change=guest, timer_first=timer_first):
                    a, b = (make_faa(1, host), make_faa(2, guest))
                    m = CardManager()
                    m.faa_dict = {1: a, 2: b}
                    m.pid_list = [1, 2]
                    m.is_group = True
                    m.solve_queue = None
                    m.check_interval = 1
                    m.start_time = 900
                    m.running = False
                    m._battle_stopped = False
                    m._wave_lock = Lock()
                    m.thread_dict = {}
                    m.card_list_dict = {}
                    m.special_card_list = {}
                    m.kun_cards_dict = {}
                    m.card_list_unique = {}
                    m.card_queue_dict = {}
                    m.insert_action_sub_timers = []
                    m.signal_stop = Mock()
                    m.signal_used_key = Mock()
                    pending = []
                    m.signal_change_card_plan = NS(emit=lambda wave, source: pending.append((wave, source)))
                    m.init_from_battle_plan()
                    m.start_sub_threads()
                    old_detector = m.thread_dict[2]
                    old_host_timer = m.thread_dict[5]
                    old_detector.check()
                    assert pending and pending[0][0] == 5
                    assert (a.wave, b.wave) == (4, 4) and (not b.use_shovel_all.called)
                    if timer_first:
                        old_host_timer.callback_timer()
                        assert not m.insert_action_sub_timers
                    m.change_card_plan(*pending.pop(0))
                    assert (a.wave, b.wave) == (5, 5)
                    assert a.use_shovel_all.call_count == int(host) and b.use_shovel_all.call_count == int(guest)
                    assert m.start_time == (1000 if host or guest else 900)
                    assert (m.thread_dict[2] is not old_detector) == (host or guest)
                    old_host_timer.callback_timer()
                    m.thread_dict[5].callback_timer()
                    m.thread_dict[5].callback_timer()
                    assert len(m.insert_action_sub_timers) == 2, (host, guest, timer_first, len(m.insert_action_sub_timers))
                    m.change_card_plan(5, old_detector)
                    m.change_card_plan(4, m.thread_dict[2])
                    assert len(m.insert_action_sub_timers) == 2 and (a.wave, b.wave) == (5, 5)
                    for pid, changed in [(1, host), (2, guest)]:
                        T_ACTION_QUEUE_TIMER.add_click_to_queue.reset_mock()
                        q = m.card_queue_dict[pid]
                        q.init_card_queue()
                        q.use_top_card()
                        xy = pid * 100 + (20 if changed else 10)
                        assert any((c.kwargs == {'handle': pid, 'x': xy, 'y': xy} for c in T_ACTION_QUEUE_TIMER.add_click_to_queue.call_args_list)), (pid, changed, T_ACTION_QUEUE_TIMER.add_click_to_queue.call_args_list)
                    detector = m.thread_dict[2]
                    timer = m.thread_dict[5]
                    with m._wave_lock:
                        m._battle_stopped = True
                        m.stop_sub_threads()
                    m.change_card_plan(6, detector)
                    timer.callback_timer()
                    detector.callback_timer()
                    assert len(m.insert_action_sub_timers) == 2 and (a.wave, b.wave) == (5, 5)
if __name__ == '__main__':
    unittest.main()
