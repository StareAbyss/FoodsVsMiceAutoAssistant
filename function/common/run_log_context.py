"""运行框并行批次的显示归属，与战斗逻辑及 Qt 对象解耦。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class RunLogRoute:
    run_id: str
    batch_id: str
    player_id: int = 0

    def for_player(self, player_id: int):
        return replace(self, player_id=player_id)


_current_route = ContextVar("run_log_route", default=None)


def current_log_route() -> RunLogRoute | None:
    return _current_route.get()


@contextmanager
def use_log_route(route: RunLogRoute | None):
    """只在调用范围内绑定归属，异常和正常返回后都恢复原上下文。"""
    token = _current_route.set(route)
    try:
        yield
    finally:
        _current_route.reset(token)
