"""从已有强化截图读取两项成功率；移植天知的字色过滤、去空列和数字模板方案。

参考：天知 module/ocr/SuccessRateOcr.py、items/ocr/success_rate_num，原项目为 AGPL-3.0。
不导入参考工程、不截图、不写识别错误图片，也不将识别值用于强化调度。
"""

from dataclasses import dataclass
from functools import lru_cache
import math
import os
import re

import cv2
import numpy as np

from function.globals.get_paths import PATHS


SUCCESS_RATE_RECT = (358, 464, 419, 474)
TEXT_BGR = (137, 211, 245)


@dataclass(frozen=True)
class SuccessRates:
    """游戏显示的百分数数值；无法完整识别时两项均未知，不默认零。"""
    original: float | None = None
    extra: float | None = None


UNKNOWN_RATES = SuccessRates()


class SuccessRateReader:
    """按天知的变宽数字模板精确识别；任何未匹配像素都不能被跳过。"""

    def __init__(self, templates):
        """保存二值字形；templates为字符到10px高灰度图的映射。"""
        self.templates = tuple(sorted(((char, image == 0) for char, image in templates.items()),
                                      key=lambda value: value[1].shape[1]))

    def read(self, image):
        """读取传入的BGR/BGRA全窗图，不访问窗口或添加等待。

        Args:
            image: 当前已确认强化页、四槽及按钮的截图。

        Returns:
            SuccessRates: 基础、额外两项百分数；空白、残缺、遮挡或格式异常均未知。
        """
        left, top, right, bottom = SUCCESS_RATE_RECT
        if (not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] < 3 or
                image.shape[0] < bottom or image.shape[1] < right):
            return UNKNOWN_RATES
        words = np.all(image[top:bottom, left:right, :3] == TEXT_BGR, axis=2)
        columns = np.any(words, axis=0)
        if not columns.any():
            return UNKNOWN_RATES
        # 与天知相同：去掉全部空白列，保留模板的10px高度，背景颜色不参与匹配。
        words = words[:, columns]
        answers = set()

        def match(position, text):
            """只接受完整分词；固定区域右边可能裁去末位数字的一列及最后百分号。"""
            if position == words.shape[1]:
                # 游戏会省略小数末尾的0；末尾%被固定区域裁掉时只接受完整两位小数。
                if re.fullmatch(r"\d{1,3}%(?:\+(?:\d{1,3}(?:\.\d{1,2})?%|\d{1,3}\.\d{2}))?", text):
                    parts = text.replace("%", "").split("+")
                    original = float(parts[0])
                    extra = float(parts[1]) if len(parts) == 2 else 0.0
                    if 0 <= original <= 100 and 0 <= extra <= 100:
                        answers.add((original, extra))
                return
            for char, template in self.templates:
                width = template.shape[1]
                if np.array_equal(words[:, position:position + width], template):
                    match(position + width, text + char)
                elif char != "." and columns[-1]:
                    for trim in (1, 2):
                        if (words.shape[1] - position == width - trim and
                                np.array_equal(words[:, position:], template[:, :-trim])):
                            match(words.shape[1], text + char)

        match(0, "")
        return SuccessRates(*next(iter(answers))) if len(answers) == 1 else UNKNOWN_RATES


@lru_cache(maxsize=1)
def _default_reader():
    """只加载本模块随附的天知数字模板，不依赖参考工程或在线资源。"""
    directory = os.path.join(PATHS["card_enhancer_resources"], "success_rate_num")
    templates = {}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".png"):
            continue
        image = cv2.imdecode(np.fromfile(os.path.join(directory, name), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        char = os.path.splitext(name)[0][1:]
        if image is None or image.shape != (10, int(name[0])) or char not in "0123456789%+.":
            raise ValueError("成功率数字模板损坏")
        templates[char] = image
    if set(templates) != set("0123456789%+."):
        raise ValueError("成功率数字模板缺失")
    return SuccessRateReader(templates)


def read_success_rates(image):
    """仅统计字段使用；资源损坏时留空，不让统计识别阻断合法的强化流程。"""
    try:
        return _default_reader().read(image)
    except (OSError, ValueError, cv2.error):
        return UNKNOWN_RATES


@dataclass(frozen=True)
class BonusCandidate:
    """总加成可能对应多个VIP/公会组合，不冒充已经识别出真实等级。"""
    vip_level: int
    guild_level: int
    vip_bonus: float
    guild_bonus: float


@dataclass(frozen=True)
class BonusInference:
    """内部预留的合计加成和候选分拆；不进入方案、CSV、UI或运行决策。"""
    total_percent: int
    candidates: tuple[BonusCandidate, ...]


def infer_bonus_from_local_table(rates, main_star, sides, clover_level):
    """反推合计加成，当前本地好卡表之外的组合不猜测。

    Args:
        rates: 读到的游戏成功率。
        main_star: 主卡星级。
        sides: 三副卡槽的星级；空槽为None，仅适用于本地好卡概率表。
        clover_level: 实际四叶草档位。

    Returns:
        BonusInference | None: 内部预留数据。不能唯一拆分时保留全部候选；缺表或读数则未知。
    """
    from function.card_enhancer.ui.enhancement_reference import GUILD_BONUSES, VIP_BONUSES, success_probability

    basic = success_probability(main_star, sides, clover_level, 0.0, 0.0)
    if rates.extra is None or basic is None or basic <= 0:
        return None
    total = int(rates.extra / basic + .5)
    candidates = tuple(BonusCandidate(vip, guild, vip_bonus, guild_bonus)
                       for vip, vip_bonus in enumerate(VIP_BONUSES)
                       for guild, guild_bonus in enumerate(GUILD_BONUSES)
                       if math.isclose((vip_bonus + guild_bonus) * 100, total, abs_tol=1e-8))
    return BonusInference(total, candidates)
