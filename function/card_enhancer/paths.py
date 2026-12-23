"""强卡器的正式资源与本机数据目录。"""

from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory

from function.globals.get_paths import PATHS


def enhancer_data_dir() -> Path:
    """体验版已把日志目录指向本机强卡目录；FAA 使用同一位置。"""
    logs = Path(PATHS['logs'])
    return logs if 'enhancer_faa_config' in PATHS else logs / 'card_enhancer'


def enhancer_plan_dir() -> Path:
    """返回当前程序的方案目录；本体首次使用时接收同一安装目录中的体验版方案。"""
    legacy = enhancer_data_dir() / "plans"
    if "enhancer_faa_config" in PATHS:
        return legacy
    target = Path(PATHS["card_enhancer_plan"])
    if target.is_dir():
        return target
    if legacy.is_dir():
        # 完整复制后才发布目录。复制中断可重来；用户以后删掉单个方案不会从旧版复活。
        with TemporaryDirectory(dir=target.parent) as temp:
            ready = Path(temp) / "plans"
            ready.mkdir()
            for source in legacy.glob("*.json"):
                if source.is_file():
                    copy2(source, ready / source.name)
            try:
                ready.rename(target)
            except FileExistsError:
                if not target.is_dir():
                    raise
    else:
        target.mkdir(exist_ok=True)
    return target
