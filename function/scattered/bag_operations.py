"""背包操作集合：装备栏整理、空格识别及消耗品使用。"""

from dataclasses import dataclass, replace
from pathlib import Path
import time

import numpy as np

from function.scattered.bag_consumable_outcomes import (
    BagConsumableOutcomes, MULTIPLE_REWARDS, NO_REWARD, SINGLE_REWARD, icon_digest,
)


_REWARD_REGIONS = {
    SINGLE_REWARD: (432, 178, 466, 208),
    MULTIPLE_REWARDS: (680, 188, 714, 218),
}
_USE_BUTTON_REGION = [466, 86, 950, 500]
_EQUIPMENT_CLOSE_REGION = [896, 39, 938, 82]
_RATE_CARDS = {"物品-双暴卡.png", "物品-三暴卡.png"}
_THIRTEEN_SPICE_PACK_PREFIX = "卡包识别/"
_THIRTEEN_SPICE_GIFT_NAME = "十三香礼包/任意通用包裹.png"
_THIRTEEN_SPICE_GIFT_RESOURCE = ("未激活_可使用道具", "任意通用包裹.png")


def _wait_bag_evidence(probe, control=None):
    """先等 200 ms 再查证据，最多等 2 秒；命中后留出 50 ms 让游戏界面稳定。"""
    deadline = time.monotonic() + 2
    for _ in range(10):
        if control is not None:
            control.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(.2, remaining))
        if control is not None:
            control.check()
        evidence = probe()
        if evidence is not None:
            time.sleep(.05)
            return evidence
    return None


def _capture_bag(faa):
    """在同一帧核对两种弹窗、菜单和道具格，避免跨帧把状态拼错。"""
    from function.common.bg_img_screenshot import capture_image_png

    return capture_image_png(handle=faa.handle, root_handle=faa.handle_360, raw_range=[0, 0, 950, 600])


def _find_bag_use_button(image):
    """兼容使用菜单按钮的普通和悬停状态。"""
    from function.common.bg_img_match import match_p_in_w
    from function.globals import g_resources

    for name in ("物品-背包-使用.png", "物品-背包-使用-被选中.png"):
        status, point = match_p_in_w(source_img=image, source_range=_USE_BUTTON_REGION,
                                     template=g_resources.RESOURCE_P["item"][name], match_tolerance=.98)
        if status == 0:
            raise RuntimeError("使用菜单识别出错，已停止操作")
        if status == 2:
            return point[0] + _USE_BUTTON_REGION[0], point[1] + _USE_BUTTON_REGION[1]
    return None


def equipment_row_tops(image):
    """由装备栏49像素格线定位完整行，支持滚动后顶部不足一行的画面。"""
    if image is None or image.ndim != 3 or image.shape[0] < 431 or image.shape[1] < 910:
        return ()
    starts = []
    for y in range(90, 429):
        filled = sum(np.all(image[y, x:x + 5, :3] == [61, 38, 20]) and
                     np.all(image[y + 1, x:x + 5, :3] == [74, 52, 27])
                     for x in (485, 534, 583, 632, 681, 730, 779, 828))
        empty = sum(np.all(image[y, x:x + 5, :3] == [65, 31, 0]) and
                    np.all(image[y + 1, x:x + 5, :3] == [99, 66, 26])
                    for x in (485, 534, 583, 632, 681, 730, 779, 828))
        if filled >= 2:
            starts.append(y)
        if empty >= 2:
            starts.append(y - 2)
    starts = sorted(set(starts))
    starts = [y for y in starts if y + 49 in starts or y - 49 in starts]
    if not starts:
        return ()
    phase = starts[0]
    while phase >= 137:
        phase -= 49
    return tuple(y for y in range(phase - 49, 431, 49) if y + 2 >= 88 and y + 45 <= 431)


def equipment_cell_empty(image, left, top, *, include_unopened=False):
    """核对完整23×23空图案；扫描可接受未开放尾格，使用耗尽核对只接受真空格。"""
    if image is None or image.ndim != 3 or top < 0 or left < 0:
        return False
    sample = image[top + 10:top + 33, left + 10:left + 33, :3]
    if sample.shape != (23, 23, 3):
        return False
    return bool(np.all(sample == [99, 66, 26]) or
                include_unopened and np.all(sample == [81, 44, 0]))


def equipment_page_has_empty(image):
    """整理后的页面是否含真实空格；必须在使用任何道具前读取，避免新空洞截断尾部。"""
    states = [equipment_cell_empty(image, 466 + column * 49, top, include_unopened=True)
              for top in equipment_row_tops(image) for column in range(9)]
    # 相邻页可能重合，重合部分已用完的旧空洞后若仍有道具，不能终止后续页。
    return bool(states and any(states) and all(states[states.index(True):]))


def find_bag_reward_close(image, *, expected=None):
    """优先检查已知奖励位置，兼容两处普通或悬停红叉。"""
    from function.common.bg_img_match import match_p_in_w
    from function.globals import g_resources

    # 范围按普通、悬停及关闭动画的实测位置收紧，保留数像素位移余量，不搜索整个弹窗。
    regions = list(_REWARD_REGIONS.values())
    if expected == MULTIPLE_REWARDS:
        regions.reverse()
    for rect in regions:
        for name in ("退出.png", "退出_被选中.png"):
            status, position = match_p_in_w(source_img=image, source_range=list(rect),
                                           template=g_resources.RESOURCE_P["common"][name],
                                           match_tolerance=.95)
            if status == 0:
                raise RuntimeError("奖励窗识别失败；不继续使用消耗品")
            if status == 2:
                return rect, (position[0] + rect[0], position[1] + rect[1])
    return None


def close_bag_reward_windows(faa, control=None, *, reward=None):
    """关闭已确认的奖励窗并复核消失；整理前调用也可验证背包已无遮挡。"""
    from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER

    def closed():
        """奖励红叉及使用菜单均消失才允许读背包。"""
        image = _capture_bag(faa)
        if find_bag_reward_close(image) is None and _find_bag_use_button(image) is None:
            return True
        return None

    if reward is None:
        image = _capture_bag(faa)
        reward = find_bag_reward_close(image)
        if reward is None and _find_bag_use_button(image) is None:
            return
    if reward is not None:
        if control is not None:
            control.check()
        _region, point = reward
        T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa.handle, x=point[0], y=point[1])
    if _wait_bag_evidence(closed, control) is None:
        raise RuntimeError("奖励窗或使用菜单2秒内未关闭，不继续读取背包或使用物品")


def sort_equipment_inventory(faa, control=None):
    """沿用FAA整理坐标及等待，整理使位置记忆失效，随后必须重建库存再使用。"""
    from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER

    if control is not None:
        control.check()
    close_bag_reward_windows(faa, control)
    T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa.handle, x=905, y=475)
    # 整理会重新排序全部装备，不能在队列入队后立刻按旧格位点击。
    time.sleep(2)
    if control is not None:
        control.check()


@dataclass(frozen=True)
class BagItem:
    """一个实际装备格；未知图标保留占用，不当作空格或数量0。"""
    name: str | None
    count: int | None
    bound: bool | None
    empty: bool = False


@dataclass(frozen=True)
class ConsumableReport:
    """定向背包结果。卡包按已关闭的奖励窗更新库存，提交数包含未确认的使用。"""
    before: tuple
    after: tuple
    submitted: int
    completed: int | None = None
    blocked: bool = False
    visited_names: tuple = ()


class _MissingUseButton(RuntimeError):
    """菜单没有出现，尚未提交这一次使用。"""


class _MissingReward(RuntimeError):
    """使用已经提交，本次奖励未能确认。"""


def _use_selected_bag_consumable(faa, targets, point, *, control=None, use_ready=None, outcomes=(), preferred=None):
    """提交一次使用，按图案记录等待对应结果，并返回实际观察到的弹窗类别。"""
    from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER

    def click(x, y, consume=False):
        """消费点击与中止共用锁，其他点击仅进入 FAA 动作队列。"""
        if control is not None:
            control.check()
        action = lambda: T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=faa.handle, x=int(x), y=int(y))
        if consume and control is not None:
            control.commit_click(action)
        else:
            action()

    def find_use_button():
        """在同一帧确认使用按钮和旧奖励窗，保证后续奖励归属于本次提交。"""
        image = _capture_bag(faa)
        if find_bag_reward_close(image) is not None:
            raise RuntimeError(f"{targets[0]} 使用前仍有奖励窗，未提交消耗品")
        return _find_bag_use_button(image)

    selected_point = tuple(point)
    click(*selected_point)
    button = _wait_bag_evidence(find_use_button, control)
    if button is None:
        raise _MissingUseButton(f"{targets[0]} 使用按钮2秒内未出现，没有提交消耗品")
    click(*button, consume=True)

    if use_ready is not None:
        # 定向调用可提供自己的完成依据，例如卡包扫描器核对奖励窗口。
        if _wait_bag_evidence(lambda: True if use_ready(faa, targets, selected_point) else None, control) is None:
            raise _MissingReward("单次道具使用2秒内未收到完成画面，未重试")
        reward = find_bag_reward_close(_capture_bag(faa))
        if reward is None:
            reward = _wait_bag_evidence(lambda: find_bag_reward_close(_capture_bag(faa)), control)
        if reward is None:
            raise _MissingReward("已见奖励标题，未确认本次奖励窗红叉")
        close_bag_reward_windows(faa, control, reward=reward)
        return None
    if preferred == NO_REWARD or outcomes == {NO_REWARD}:
        return NO_REWARD

    # 扣减可能早于窗口出现。未知图案在完整观察窗口内检查两处红叉，不用读数提前结束。
    if preferred is None and MULTIPLE_REWARDS in outcomes and SINGLE_REWARD not in outcomes:
        preferred = MULTIPLE_REWARDS
    reward = _wait_bag_evidence(lambda: find_bag_reward_close(_capture_bag(faa), expected=preferred), control)
    if reward is None:
        return NO_REWARD
    return _close_observed_bag_reward(faa, reward, control)


def _close_observed_bag_reward(faa, reward, control):
    """按实际命中的位置关闭奖励窗并返回结果类型。"""
    close_bag_reward_windows(faa, control, reward=reward)
    return next(kind for kind, region in _REWARD_REGIONS.items() if region == reward[0])


def read_bag_item_count(image, point):
    """读取指定装备格的数量；真实空格返回0，数字残缺返回None。

    Args:
        image: 完整游戏BGR/BGRA截图。
        point: 九列49px网格的格心，等于格子左上角加(24, 24)。

    Returns:
        int | None: 实际数量；没有数字描边的已知物品记1，不猜测残缺数字。
    """
    from function.globals import g_resources

    left, top = int(point[0]) - 24, int(point[1]) - 24
    if image is None or top < 0 or left < 0 or image.shape[0] < top + 44 or image.shape[1] < left + 47:
        return None
    if equipment_cell_empty(image, left, top):
        return 0
    # 装备栏相对合成屋数字右移2px、下移1px；两处共用8×6白字模板。
    block = image[top + 1:top + 50, left + 2:left + 51, :3]
    region = block[33:43, 9:45]
    outline = np.all(region == [72, 35, 13], axis=2) | np.all(region == [0, 0, 255], axis=2)
    if not outline.any():
        return 1
    left_edge = int(np.where(outline)[1].min()) + 9
    digits = []
    for place in range(5):
        x = 38 - place * 7
        if x + 6 <= left_edge:
            break
        white = np.all(block[34:42, x:x + 6] >= 250, axis=2)
        if white.shape != (8, 6) or not white.any():
            return None
        matches = []
        for digit in range(10):
            template = g_resources.RESOURCE_P["number"][f"{digit}.png"]
            mask = np.all(template[:, :, :3] >= 250, axis=2)
            if np.all(white[mask]):
                matches.append(digit)
        if not matches:
            return None
        digits.append(max(matches))
    return sum(digit * 10 ** place for place, digit in enumerate(digits)) if digits else 1


def _wait_bag_count(faa, point, control=None, previous=None, *, templates=None, name=None, accept_reward=False):
    """核对原格身份和数量；允许补查时把实际出现的奖励窗交给本次使用处理。"""
    left, top = int(point[0]) - 24, int(point[1]) - 24
    replaced = None
    last_count = None

    def read():
        """同帧核对遮挡、身份及数字，未知状态不记作耗尽或未减少。"""
        nonlocal replaced, last_count
        image = _capture_bag(faa)
        last_count = None
        if previous is not None:
            reward = find_bag_reward_close(image)
            if reward is not None or _find_bag_use_button(image) is not None:
                replaced = None
                return reward if accept_reward else None
        if templates is not None and not equipment_cell_empty(image, left, top):
            block = image[top:top + 49, left:left + 49]
            if not templates.matches(block, name):
                if previous == 1:
                    # 只有可识别的新图标能证明旧物品消失，问号等未知图案可能只是加载中。
                    signature = block[:, :, :3].tobytes()
                    if signature == replaced and any(other != name and templates.matches(block, other)
                                                     for other in templates.entries):
                        return 0
                    replaced = signature
                return None
        replaced = None
        last_count = read_bag_item_count(image, point)
        if last_count is None or previous is None or last_count == previous - 1:
            return last_count
        if last_count != previous:
            raise RuntimeError("单次物品数量变化不是减少1个，已停止使用")
        return None

    if previous is None:
        if control is not None:
            control.check()
        count = read()
        if count is not None:
            return count
    count = _wait_bag_evidence(read, control)
    if count is not None:
        return count
    if previous is not None and last_count == previous:
        return last_count
    raise RuntimeError("物品图标、数量或背包遮挡2秒内无法确认，已停止使用")


class _BagQuantityUnchanged(RuntimeError):
    """道具数量未变，且本次调用已停止使用。"""

    def __init__(self, name, reason):
        super().__init__(f"{name} {reason}")
        self.name = name


class _BagUseSession:
    """每种物品独立计量；成功扣减清除失败计数，连续三次未减少停止整次调用。"""

    def __init__(self, faa, items, control=None, use_checker=None, use_ready=None, *, templates=None, digests=None):
        self.faa, self.items, self.control = faa, items, control
        self.use_checker, self.use_ready = use_checker, use_ready
        self.templates = templates
        self.digests = digests or {}
        self.outcomes = BagConsumableOutcomes() if self.digests else None
        self.stack_outcome = None
        self.used = dict.fromkeys(items, 0)
        self.failures = dict.fromkeys(items, 0)
        self.attempts = dict.fromkeys(items, 0)
        self.submitted, self.blocked = 0, False

    def begin_stack(self):
        """换到另一个核准格位时清除优先结果，同图案也可能对应不同道具。"""
        self.stack_outcome = None

    def pending(self, name):
        """数量指确认消耗量；三次失败退出保证尝试总数不超过需求量的三倍。"""
        return not self.blocked and self.used[name] < self.items[name] and self.attempts[name] < self.items[name] * 3

    def use(self, name, point):
        """确认消耗后记账，返回原堆剩余量。原堆耗尽时，同格的新物品交给下一轮。"""
        identity = {"templates": self.templates, "name": name} if self.templates is not None else {}
        previous = _wait_bag_count(self.faa, point, self.control, **identity)
        if previous == 0:
            return 0
        digest = self.digests.get(name)
        outcomes = self.outcomes.get(digest) if digest is not None else ()
        observed = _use_selected_bag_consumable(
            self.faa, (name,), point, control=self.control, use_ready=self.use_ready,
            outcomes=outcomes, preferred=self.stack_outcome)
        self.submitted += 1
        self.attempts[name] += 1
        last_item = self.templates is not None and previous == 1
        # 奖励可能占回旧格，末件已有新奖励窗确认时，读到的是新物品的数量。
        current = 0
        if not (last_item and observed in _REWARD_REGIONS):
            count_options = {"accept_reward": True} if digest is not None and observed == NO_REWARD else {}
            current = _wait_bag_count(self.faa, point, self.control, previous, **identity, **count_options)
            if isinstance(current, tuple):
                observed = _close_observed_bag_reward(self.faa, current, self.control)
                current = 0 if last_item else _wait_bag_count(self.faa, point, self.control, previous, **identity)
        if current == previous:
            self.stack_outcome = None
            if last_item:
                raise _BagQuantityUnchanged(name, "数量未减少，无法确认末件使用结果")
            if observed == NO_REWARD and outcomes and NO_REWARD not in outcomes:
                raise _BagQuantityUnchanged(name, "未确认奖励窗或数量扣减")
            self.failures[name] += 1
            if self.failures[name] == 3:
                if self.templates is not None:
                    raise _BagQuantityUnchanged(name, "连续3次使用后数量未减少")
                from function.globals import SIGNAL
                from function.globals.log import CUS_LOGGER

                self.blocked = True
                message = (f"{getattr(self.faa, 'player', '')}P连续3次使用物品后数量未减少，道具栏可能已满。"
                           "已放弃本次所有物品的使用，请清理道具栏后重试。")
                CUS_LOGGER.warning(f"[背包] [使用停止] {name}：{message}")
                if SIGNAL.DIALOG is not None:
                    SIGNAL.DIALOG.emit(title="物品使用已停止", text=message)
            return current
        if current != previous - 1:
            raise RuntimeError("单次物品扣减不是1个，已停止使用")
        if self.use_checker is not None:
            for _ in range(75):
                if self.control is not None:
                    self.control.check()
                time.sleep(.04)
                if self.use_checker(self.faa, (name,), tuple(point)):
                    if self.use_ready is not None:
                        time.sleep(.02)
                    break
            else:
                raise RuntimeError("道具扣减后的记账3秒未确认，已停止使用")
        if digest is not None and observed is not None:
            if observed not in outcomes:
                self.outcomes.learn(digest, observed)
            self.stack_outcome = observed if current else None
        self.used[name] += 1
        self.failures[name] = 0
        return current


def _validate_bag_items(items, scan_only):
    """所有入口使用同一种物品数量字典，扫描只能传0，布尔值不作为次数。"""
    if (type(scan_only) is not bool or not isinstance(items, dict) or not items or
            any(not isinstance(name, str) or not name.strip() or type(count) is not int or count < 0
                for name, count in items.items()) or scan_only and any(items.values())):
        raise ValueError("物品白名单必须为非空的名称→非负数量字典；仅扫描时所有数量必须为0")


def use_targeted_consumables(faa, items, *, scan_only=False, inventory_reader=None,
                             item_locator=None, use_checker=None, control=None, inventory_sorter=None,
                             use_ready=None):
    """按各物品独立数量执行库存回调模式，最多三轮整理、扫描及使用，共享额度。

    Args:
        faa: 提供背包入口、退出及窗口句柄的FAA对象。
        items: 物品名称到使用数量的字典；仅扫描时每项为0。
        scan_only: 只整理并扫描，不选择物品。
        inventory_reader: 接受FAA对象的完整库存扫描回调。
        item_locator: 接受FAA对象及当前物品单元素白名单，返回49px格心或None。
        use_checker: 根据已确认的消费更新调用方的格位记忆；卡包在新奖励窗关闭后调用。
        control: 可选中止对象，已提交的单次使用仍完成核准。
        inventory_sorter: 可选整理及位置记忆失效回调。
        use_ready: 可选奖励完成判定，最多等待2秒。

    Returns:
        ConsumableReport: 批前库存、批末库存、提交及确认次数。卡包的批末库存按奖励计数推算。

    Raises:
        ValueError: 字典或必要回调不完整，未打开背包。
        RuntimeError: 导航、数量、奖励或记账无法确认，不继续提交。
    """
    _validate_bag_items(items, scan_only)
    if (not callable(inventory_reader) or not scan_only and (
            not callable(item_locator) or not callable(use_checker)) or
            inventory_sorter is not None and not callable(inventory_sorter) or
            use_ready is not None and not callable(use_ready)):
        raise ValueError("定向消耗品需要完整库存扫描、定位及记账接口")
    def check():
        """导航和批末实扫前响应中止。"""
        if control is not None:
            control.check()

    check()
    if not faa.action_bottom_menu("背包"):
        raise RuntimeError("FAA背包入口未成功，未使用消耗品")
    session = _BagUseSession(faa, items, control, use_checker, use_ready)
    before = after = ()
    for round_index in range(1 if scan_only else 3):
        check()
        (inventory_sorter or sort_equipment_inventory)(faa, control)
        stock = tuple(inventory_reader(faa))
        if any(item.name in items and (type(item.count) is not int or item.count < 0) for item in stock):
            raise RuntimeError("指定物品数量未知，不能将它当作不存在或0")
        if round_index == 0:
            before = stock
        after = stock
        if scan_only:
            break
        if use_ready is not None:
            # 卡包的奖励窗逐个确认；界面上的堆叠数字可能一直不刷新。
            confirmed = dict.fromkeys(items, 0)
            visited = []
            submitted = 0
            short_batch = False
            try:
                for name, limit in items.items():
                    if limit:
                        visited.append(name)
                    for _ in range(limit):
                        check()
                        point = item_locator(faa, (name,))
                        if point is None:
                            break
                        _use_selected_bag_consumable(faa, (name,), point, control=control, use_ready=use_ready)
                        submitted += 1
                        confirmed[name] += 1
                        if _wait_bag_evidence(lambda: True if use_checker(faa, (name,), tuple(point)) else None,
                                              control) is None:
                            raise RuntimeError("奖励窗已关闭，卡包位置记账失败")
            except (_MissingReward, _MissingUseButton) as error:
                short_batch = True
                submitted += int(isinstance(error, _MissingReward))
                # 点击没有生效时，使用菜单可能一直留在原处。只关闭实际出现的
                # 奖励，再定位装备窗自身的叉退出，避免等待这个菜单自行消失。
                reward = find_bag_reward_close(_capture_bag(faa))
                if reward is not None:
                    close_bag_reward_windows(faa, control, reward=reward)
                    if isinstance(error, _MissingReward):
                        confirmed[name] += 1
            # 只更新已确认使用的绑定堆；下次开包会重新整理、定位。
            remaining = confirmed.copy()
            inventory = []
            for item in stock:
                consumed = min(item.count, remaining[item.name]) if item.bound and item.name in remaining else 0
                if consumed:
                    remaining[item.name] -= consumed
                if not consumed or item.count > consumed:
                    inventory.append(replace(item, count=item.count - consumed) if consumed else item)
            if any(remaining.values()):
                raise RuntimeError("已确认的卡包用量超过本轮开始库存")
            if short_batch:
                faa.action_exit("普通红叉", raw_range=_EQUIPMENT_CLOSE_REGION)
            else:
                faa.action_exit("普通红叉")
            return ConsumableReport(before, tuple(inventory), submitted, sum(confirmed.values()), visited_names=tuple(visited))
        available = {item.name for item in stock if item.name in items and
                     type(item.count) is int and item.count > 0 and session.pending(item.name)}
        if not available:
            break
        for name in items:
            if name not in available:
                continue
            while session.pending(name):
                if control is not None and control.requested.is_set():
                    break
                check()
                point = item_locator(faa, (name,))
                if point is None or session.use(name, point) == 0:
                    break
            if session.blocked or control is not None and control.requested.is_set():
                break
        if session.blocked or control is not None and control.requested.is_set() or not any(
                session.pending(name) for name in items):
            after = tuple(inventory_reader(faa))
            break
        if round_index == 2:
            after = tuple(inventory_reader(faa))
    check()
    faa.action_exit("普通红叉")
    return ConsumableReport(before, after, session.submitted, sum(session.used.values()), session.blocked)


@dataclass(frozen=True)
class _BagRow:
    top: int
    cells: tuple
    signature: bytes


@dataclass(frozen=True)
class _BagPage:
    phase: int
    top: int
    bottom: int
    rows: tuple


class _BagTemplates:
    """格内模板定位：常规比较使用与模板等大的区域，首次命中后记住裁剪位置。

    位置缓存只表示图标在49px格内的偏移，不表示物品已找全；每一格仍检查所有模板。
    """

    def __init__(self, images):
        from function.globals import g_resources

        self.entries, self.origins, self.calibrated = {}, {}, set()
        bag_mask = None
        if any(template.shape[:2] == (44, 44) for template in images.values()):
            item_resources = g_resources.RESOURCE_P["item"]
            bag_mask = item_resources["物品-掩模-不绑定.png"].copy()
            binding = item_resources["物品-绑定角标-背包.png"]
            # 背包图标可带绑定角标。屏蔽角标及其半透明边缘，让原图同时匹配两种状态。
            bag_mask[binding[:, :, 3] > 0] = (0, 0, 0, 255)
        for name, template in images.items():
            mask = bag_mask if template.shape[:2] == (44, 44) else None
            self.entries[name] = (template, mask)
            height, width = template.shape[:2]
            self.origins[name] = (1, 1) if (height, width) == (44, 44) else (
                (49 - width) // 2, (49 - height) // 2)

    def matches(self, block, name):
        """逐格核对模板；小尺寸特征首次允许在一格内定位，不能在整页任意匹配。"""
        from function.common.bg_img_match import match_p_in_w

        template, mask = self.entries[name]
        height, width = template.shape[:2]
        x, y = self.origins[name]
        region = block[y:y + height, x:x + width]
        if region.shape[:2] != (height, width):
            return False
        status, _point = match_p_in_w(
            source_img=region, template=template, mask=mask, return_center=False,
            match_tolerance=.99 if mask is not None else .98)
        if status == 0:
            raise RuntimeError("物品模板匹配失败")
        if status == 2:
            self.calibrated.add(name)
            return True
        if name in self.calibrated or block.shape[:2] == template.shape[:2]:
            return False
        status, point = match_p_in_w(
            source_img=block, template=template, mask=mask, return_center=False,
            match_tolerance=.99 if mask is not None else .98)
        if status == 0:
            raise RuntimeError("物品模板匹配失败")
        if status == 2:
            self.origins[name] = tuple(point)
            self.calibrated.add(name)
            return True
        return False


class _BagPages:
    """按格线、滑块和重合行遍历装备栏；扫描不会把重合页的同一堆计两次。"""

    def __init__(self, faa, templates, control=None, *, recognize_items=True):
        self.faa, self.control = faa, control
        self.templates = templates if isinstance(templates, _BagTemplates) else _BagTemplates(templates)
        self.recognize_items = recognize_items
        self.rows, self.offset, self.first_phase = {}, 0, None

    def check(self):
        if self.control is not None:
            self.control.check()

    def capture(self):
        """复用FAA截图；模板只比较道具图案，数字和绑定分别读取。"""
        from function.common.bg_img_screenshot import capture_image_png

        self.check()
        image = capture_image_png(handle=self.faa.handle, root_handle=self.faa.handle_360,
                                  raw_range=[0, 0, 950, 600])
        tops = equipment_row_tops(image)
        if not tops:
            raise RuntimeError("装备栏格线未确认")
        strip = image[108:413, 918, :3]
        indices = np.flatnonzero(np.max(np.abs(strip.astype(int) - [113, 73, 5]), axis=1) > 3)
        if not len(indices) or len(indices) != indices[-1] - indices[0] + 1:
            raise RuntimeError("装备栏滑块未确认")
        rows = []
        for top in tops:
            cells = []
            for column in range(9):
                left = 466 + 49 * column
                if equipment_cell_empty(image, left, top, include_unopened=True):
                    cells.append(BagItem(None, 0, None, True))
                    continue
                block = image[top:top + 49, left:left + 49]
                if not self.recognize_items:
                    cells.append(BagItem(None, None, None))
                    continue
                found = [name for name in self.templates.entries if self.templates.matches(block, name)]
                if len(found) > 1:
                    raise RuntimeError("同一格命中多个物品模板，未选择物品")
                count = read_bag_item_count(image, (left + 24, top + 24)) if found else None
                if found and count is None:
                    raise RuntimeError("指定物品数量未确认")
                binding = block[34:36, 4:6, :3]
                pink = np.all(binding == [156, 43, 255], axis=2)
                bound = True if pink.all() else None if pink.any() else False
                cells.append(BagItem(found[0] if found else None, count, bound))
            # 未知图标也参加重合校验，已知数字变化则由cells体现；不以未识别作为空格。
            signature = image[top + 10:top + 33, 466:907, :3].tobytes()
            rows.append(_BagRow(top, tuple(cells), signature))
        return _BagPage(tops[0], 108 + int(indices[0]), 109 + int(indices[-1]), tuple(rows))

    def wait(self, predicate=lambda _page: True):
        """画面连续两次一致且通过判定才继续，过渡帧最多重查3秒，不重发翻页。"""
        stable = None
        deadline = time.monotonic() + 3
        for _ in range(75):
            self.check()
            time.sleep(.04)
            try:
                page = self.capture()
                if page == stable and predicate(page):
                    return page
                stable = page
            except RuntimeError:
                stable = None
            if time.monotonic() >= deadline:
                break
        raise RuntimeError("装备栏3秒内无法确认完整视图，已停止操作")

    def merge(self, page, replace_current=False):
        """同一绝对行只保留一份；消费后的原页可更新，翻页重合处必须完全一致。"""
        for row in page.rows:
            index, remainder = divmod(self.offset + row.top - self.first_phase, 49)
            if remainder or index < 0:
                raise RuntimeError("装备行坐标不连续")
            old = self.rows.get(index)
            if old is not None and not replace_current and (old.cells, old.signature) != (row.cells, row.signature):
                raise RuntimeError("装备重合行内容变化，不能返回重复计数的库存")
            self.rows[index] = row

    def advance(self, old, page):
        """滑块位移只用于筛选，实际前进量必须与格线相位和整行重合共同吻合。"""
        bar_delta = page.top - old.top
        if bar_delta <= 0 or abs((page.bottom - page.top) - (old.bottom - old.top)) > 1:
            return False
        candidates = []
        for delta in range((old.phase - page.phase) % 49, 6 * 49 + 1, 49):
            if not delta or abs((old.bottom - old.top) * delta / (7 * 49) - bar_delta) > 2:
                continue
            overlaps, valid = 0, True
            for row in page.rows:
                index, remainder = divmod(self.offset + delta + row.top - self.first_phase, 49)
                previous = self.rows.get(index)
                if remainder or index < 0:
                    valid = False
                    break
                if previous is not None:
                    overlaps += 1
                    if (previous.cells, previous.signature) != (row.cells, row.signature):
                        valid = False
                        break
            if valid and overlaps:
                candidates.append(delta)
        if len(candidates) != 1:
            return False
        return candidates[0]

    def iterate(self, scan_only):
        """从顶端遍历；仅无消费的扫描可按整理后的连续空尾提前结束。"""
        from function.globals.thread_action_queue import T_ACTION_QUEUE_TIMER

        page = self.wait()
        for _ in range(3):
            if page.top == 108:
                break
            T_ACTION_QUEUE_TIMER.add_click_to_queue(
                handle=self.faa.handle, x=918, y=98 if page.top <= 110 else 109)
            page = self.wait()
        if page.top != 108:
            raise RuntimeError("未确认装备栏顶部，不能建立背包总视图")
        self.first_phase = page.phase
        self.merge(page)
        for _ in range(100):
            yield page
            cells = [item for row in page.rows for item in row.cells]
            if (scan_only and any(item.empty for item in cells) and
                    all(item.empty for item in cells[next(i for i, item in enumerate(cells) if item.empty):])):
                if sorted(self.rows) != list(range(len(self.rows))):
                    raise RuntimeError("装备扫描存在缺行，未返回部分库存")
                return
            if page.bottom == 413:
                if sorted(self.rows) != list(range(len(self.rows))):
                    raise RuntimeError("装备扫描存在缺行，未返回部分库存")
                return
            # 消费只改内容，不改滚动位置；将本页的真实扣减合入重合校验基线。
            updated = page if scan_only else self.wait(
                lambda view: (view.top, view.bottom, view.phase) == (page.top, page.bottom, page.phase))
            if not scan_only:
                self.merge(updated, replace_current=True)
            T_ACTION_QUEUE_TIMER.add_click_to_queue(handle=self.faa.handle, x=918, y=min(page.bottom + 2, 412))
            next_page = self.wait(lambda view: bool(self.advance(updated, view)))
            self.offset += self.advance(updated, next_page)
            self.merge(next_page)
            page = next_page
        raise RuntimeError("装备栏翻页超过100次，未返回不完整库存")


    def scan(self):
        """整理后只扫描一次，返回按绝对行排列的九列内存视图，保留未知格和全部堆叠。"""
        for _page in self.iterate(True):
            pass
        result = tuple(self.rows[index] for index in range(len(self.rows)))
        cells = [item for row in result for item in row.cells]
        if any(item.empty for item in cells) and not all(
                item.empty for item in cells[next(index for index, item in enumerate(cells) if item.empty):]):
            raise RuntimeError("整理后的空格后仍有物品，未返回不完整库存")
        return result

    def verify(self, name, point, *, require_bound=False):
        """核对当前格图案，必要时也核对绑定角标；不沿用快照中的绑定状态。"""
        from function.common.bg_img_screenshot import capture_image_png

        deadline = time.monotonic() + 3
        for _ in range(75):
            self.check()
            time.sleep(.04)
            image = capture_image_png(handle=self.faa.handle, root_handle=self.faa.handle_360,
                                      raw_range=[0, 0, 950, 600])
            left, top = point[0] - 24, point[1] - 24
            block = image[top:top + 49, left:left + 49]
            if self.templates.matches(block, name):
                if not require_bound or np.all(block[34:36, 4:6, :3] == [156, 43, 255]):
                    return
            if time.monotonic() >= deadline:
                break
        raise RuntimeError("待使用格子的图标与本轮背包快照不符，已停止使用")


def _load_thirteen_spice_templates():
    """加载强卡器的九种卡包图像及通用礼包图案。

    卡包模板直接复用强卡器识别使用的资源，名称只在本模块内用来标记星数。
    通用礼包仍从默认未激活目录读取，不能改放消耗品白名单，否则会被无条件使用。
    """
    from function.card_enhancer.runtime.card_packs import PACK_NAMES
    from function.card_enhancer.runtime.vision import read_image
    from function.globals import g_resources
    from function.globals.get_paths import PATHS

    resources = Path(PATHS["card_enhancer_resources"])
    pack_templates = {
        f"{_THIRTEEN_SPICE_PACK_PREFIX}{star}": read_image(str(resources / f"pack_{star}.png"))
        for star in PACK_NAMES
    }
    folder, file = _THIRTEEN_SPICE_GIFT_RESOURCE
    gift = g_resources.RESOURCE_CP.get(folder, {}).get(file)
    if not isinstance(gift, np.ndarray):
        raise ValueError("尝试开启十三香礼包缺少通用包裹模板：config/cus_images/未激活_可使用道具/任意通用包裹.png")
    return pack_templates, gift


def _thirteen_spice_gift_positions(snapshot, high_names, low_names):
    """返回排序位置可能对应十三香礼包的绑定通用礼包坐标。

    整理后的顺序是3至9星卡包、十三香礼包、1至2星卡包。只有同时看到两侧卡包，
    并位于最后一张高星卡包与第一张低星卡包之间，且绑定状态明确的通用礼包才会被选中。
    缺少任一侧边界时不猜测，避免误开其他同样使用通用图标的礼包。
    """
    high, low = [], []
    for index, row in enumerate(snapshot):
        for column, item in enumerate(row.cells):
            position = (index, column)
            if item.name in high_names:
                high.append(position)
            elif item.name in low_names:
                low.append(position)
    if not high or not low:
        return set()
    lower, upper = max(high), min(low)
    if lower >= upper:
        return set()
    between = {(index, column): item for index, row in enumerate(snapshot)
               for column, item in enumerate(row.cells) if lower < (index, column) < upper}
    # 夹层出现其他道具或未识别格说明排序依据不完整，不能再按通用图案猜测。
    if any(item.name != _THIRTEEN_SPICE_GIFT_NAME for item in between.values()):
        return set()
    return {position for position, item in between.items() if item.bound is True}


def _use_named_bag_consumables(faa, items, scan_only=False, control=None, bound_only=False,
                               open_thirteen_spice=False):
    """每轮先整理、扫描完整占用前缀再使用，最多三轮共享同一份物品额度。"""
    from function.globals import SIGNAL, g_resources

    images = {}
    seen = set()
    for name in items:
        image = g_resources.RESOURCE_P.get("item", {}).get(name)
        if image is None:
            image = g_resources.RESOURCE_CP.get("背包_装备_需使用的", {}).get(name)
        if image is None or isinstance(image, dict):
            raise ValueError(f"缺少指定消耗品模板：{name}")
        if bound_only or (not scan_only and items[name] == 999 and name not in _RATE_CARDS):
            digest = icon_digest(image)
            if digest in seen:
                continue
            seen.add(digest)
        images[name] = image
    if not scan_only and not open_thirteen_spice and not any(items.values()):
        return dict.fromkeys(items, 0)
    template_images = dict(images)
    high_names, low_names = set(), set()
    if open_thirteen_spice:
        pack_templates, gift_image = _load_thirteen_spice_templates()
        if icon_digest(gift_image) in seen:
            raise ValueError("通用礼包图案与默认绑定消耗品相同，无法只按位置识别十三香礼包")
        images[_THIRTEEN_SPICE_GIFT_NAME] = gift_image
        template_images.update(pack_templates)
        template_images[_THIRTEEN_SPICE_GIFT_NAME] = gift_image
        high_names = {f"{_THIRTEEN_SPICE_PACK_PREFIX}{star}" for star in range(3, 10)}
        low_names = {f"{_THIRTEEN_SPICE_PACK_PREFIX}{star}" for star in range(1, 3)}
        items = {**items, _THIRTEEN_SPICE_GIFT_NAME: 999}
    templates = _BagTemplates(template_images)
    if control is not None:
        control.check()
    digests = None if scan_only else {name: icon_digest(image) for name, image in images.items()}
    session = _BagUseSession(faa, items, control, templates=templates, digests=digests)
    finished = set()

    def tell(message):
        if SIGNAL.PRINT_TO_UI is not None:
            SIGNAL.PRINT_TO_UI.emit(text=f"[{faa.player}P] {message}")

    def reopen():
        """刷新后原格位失效，等装备栏重新加载，再由调用处扫描。"""
        if control is not None:
            control.check()
        success, reason = faa.reload_game()
        if not success:
            raise RuntimeError(f"刷新失败：{reason}")
        if not faa.action_bottom_menu(mode="背包"):
            raise RuntimeError("刷新后无法打开背包")
        time.sleep(10)

    def visit(planned):
        """按本轮快照的绝对格位访问；两格即使图标相同也各自返回。"""
        viewer = _BagPages(faa, templates, control, recognize_items=False)
        for page in viewer.iterate(False):
            for row in page.rows:
                index, remainder = divmod(viewer.offset + row.top - viewer.first_phase, 49)
                if remainder:
                    raise RuntimeError("消费视图与背包行号无法对齐，未点击物品")
                for column in range(len(row.cells)):
                    if stopping() or not planned:
                        return
                    item = planned.pop((index, column), None)
                    if item is not None and session.pending(item.name):
                        point = (490 + 49 * column, row.top + 24)
                        if item.name == _THIRTEEN_SPICE_GIFT_NAME:
                            viewer.verify(item.name, point, require_bound=True)
                        else:
                            viewer.verify(item.name, point)
                        yield item, point
            if not planned:
                return

    def stock(name):
        snapshot = _BagPages(faa, templates, control).scan()
        return {(index, col): item for index, row in enumerate(snapshot)
                for col, item in enumerate(row.cells) if item.name == name}

    def use_limited(name, limit):
        """一次性分配各堆的提交次数。批末刷新和复读仅用于报告，不能追加消费。"""
        def scan():
            sort_equipment_inventory(faa, control)
            return stock(name)

        stacks = scan()
        initial = sum(item.count for item in stacks.values())
        submitted = 0
        if initial < limit:
            tell(f"{name} 计划使用{limit}个，实际使用0个，库存仅有{initial}个。")
            return
        for item, point in visit(stacks):
            for _ in range(min(item.count, limit - submitted)):
                if stopping():
                    return
                try:
                    _use_selected_bag_consumable(faa, (name,), point, control=control,
                                                 outcomes={NO_REWARD} if name in _RATE_CARDS else session.outcomes.get(digests[name]))
                except _MissingUseButton:
                    break
                submitted += 1
            if submitted == limit:
                break
        def used():
            return initial - sum(item.count for item in scan().values())

        try:
            actual = used()
            reason = ""
            if submitted and not actual:
                tell(f"{name} 已提交{submitted}次，游戏数量未刷新，刷新一次核对用量。")
                reopen()
                actual = used()
                reason = "，游戏数量显示延迟" if actual else "，刷新后仍无扣减，可能未生效"
            elif actual != limit:
                # 背包的画面过渡复核同样使用3秒预算，迟到的服务端扣减可能集中显示。
                time.sleep(3)
                actual = used()
            if actual < 0:
                raise RuntimeError("库存反而增加")
            session.used[name] = actual
            if actual != limit and not reason:
                reason = "，游戏响应延迟或部分使用未生效" if actual < limit else "，实际扣减超过计划"
            tell(f"{name} 计划使用{limit}个，已提交{submitted}次，确认扣减{actual}个{reason}。")
        except RuntimeError as error:
            if stopping():
                raise
            tell(f"{name} 计划使用{limit}个，已提交{submitted}次，实际用量无法确认：{error}")
            raise

    def stopping():
        """在途物品核准后退出，不继续翻页、整理或选择下一物品。"""
        return control is not None and control.requested.is_set()

    def fresh_snapshot():
        sort_equipment_inventory(faa, control)
        return _BagPages(faa, templates, control).scan()

    def open_sorted_gifts(snapshot):
        """一次只开启一个按当前位置识别的礼包，奖品入包后必须重新排序定位。"""
        name = _THIRTEEN_SPICE_GIFT_NAME
        while session.pending(name) and not stopping():
            positions = _thirteen_spice_gift_positions(snapshot, high_names, low_names)
            if not positions:
                break
            index, column = min(positions)
            before = session.used[name]
            for item, point in visit({(index, column): snapshot[index].cells[column]}):
                session.begin_stack()
                try:
                    session.use(item.name, point)
                except _BagQuantityUnchanged as error:
                    # 通用包裹不能凭图案区分：未确认开启结果时不能刷新后再次点击。
                    raise RuntimeError("十三香礼包开启结果未确认，已停止本次使用") from error
                break
            if session.used[name] != before + 1:
                raise RuntimeError("十三香礼包开启结果未确认，已停止本次使用")
            snapshot = fresh_snapshot()
        return snapshot

    def run_rounds():
        """背包打开后执行扫描或使用，返回实测库存或已确认消耗量。"""
        if not scan_only and not bound_only:
            for name, limit in items.items():
                if name in finished or not limit or name not in images:
                    continue
                outcomes = session.outcomes.get(digests[name])
                if name in _RATE_CARDS or (limit != 999 and (not outcomes or NO_REWARD in outcomes)):
                    finished.add(name)
                    use_limited(name, limit)
            if all(name in finished or not limit for name, limit in items.items()):
                return session.used
        for _round in range(1 if scan_only else 3):
            if stopping():
                break
            snapshot = fresh_snapshot()
            if scan_only:
                result = dict.fromkeys(items, 0)
                for row in snapshot:
                    for item in row.cells:
                        if item.name in items and (not bound_only or item.bound is True):
                            result[item.name] += item.count
                return result
            if open_thirteen_spice:
                snapshot = open_sorted_gifts(snapshot)
            planned = {(index, column): item for index, row in enumerate(snapshot)
                       for column, item in enumerate(row.cells)
                       if item.name in items and item.name not in finished and session.pending(item.name) and
                       (not bound_only or item.bound is True) and item.name != _THIRTEEN_SPICE_GIFT_NAME}
            if not planned:
                break
            # 消费阶段只读格线、滑块和当前图案用于位移核验；使用对象来自本轮完整快照。
            for item, point in visit(planned):
                session.begin_stack()
                while session.pending(item.name) and not stopping():
                    if session.use(item.name, point) == 0:
                        break
            if stopping() or not any(session.pending(name) for name in images if name not in finished):
                break
            # 新物品可能填到已用完的前方格子；下一轮重新整理并扫描，不能把当前快照当最终库存。
        return session.used

    opened = False
    try:
        opened = faa.action_bottom_menu(mode="背包")
        if not opened:
            raise RuntimeError("FAA背包入口未成功，未使用指定消耗品")
        # 装备图标进入背包后异步加载，每次打开只等一次。
        time.sleep(10)
        try:
            result = run_rounds()
        except _BagQuantityUnchanged as error:
            if not bound_only and items[error.name] != 999:
                raise
            tell("背包满了，或触发了使用道具后数量不刷新的 BUG。正在刷新游戏，重试一次。")
            reopen()
            session.failures = dict.fromkeys(items, 0)
            result = run_rounds()
        if control is not None:
            control.check()
        faa.action_exit(mode="普通红叉")
        return result
    except Exception as error:
        if stopping():
            raise
        from function.globals import SIGNAL
        from function.globals.log import CUS_LOGGER

        player = f"[{faa.player}P]"
        if opened:
            try:
                close_bag_reward_windows(faa, control)
            except Exception:
                CUS_LOGGER.warning(f"[背包] [使用清理] {player} 奖励窗口关闭失败，继续尝试关闭背包", exc_info=True)
            try:
                faa.action_exit(mode="普通红叉", raw_range=_EQUIPMENT_CLOSE_REGION)
            except Exception:
                CUS_LOGGER.warning(f"[背包] [使用清理] {player} 背包关闭失败", exc_info=True)
        if scan_only:
            raise

        message = ("背包满了，不再重试。" if isinstance(error, _BagQuantityUnchanged) and (bound_only or items[error.name] == 999)
                   else f"使用消耗品出现错误，已停止本次使用。{error}")
        CUS_LOGGER.error(f"[背包] [使用停止] {player} {message} {error}", exc_info=True)
        if SIGNAL.PRINT_TO_UI is not None:
            SIGNAL.PRINT_TO_UI.emit(text=f"{player} {message}", color_level=3)
        if SIGNAL.DIALOG is not None:
            SIGNAL.DIALOG.emit(title=f"{player} 物品使用已停止", text=message)
        return session.used


def use_bag_consumables(faa, items=None, *, scan_only=False,
                        inventory_reader=None, item_locator=None, use_checker=None, control=None,
                        inventory_sorter=None, use_ready=None, open_thirteen_spice=False):
    """按数量字典使用或扫描背包，最多三轮共享额度；默认使用配置中的绑定物品，每种最多999个。

    Args:
        faa: 提供FAA导航、窗口句柄及日志的对象。
        items: 物品名称到使用数量的字典，例如{"A.png": 3, "B.png": 6}。
            数量是确认消耗量；999只是有限上限，不表示无限。省略时使用配置白名单。
        scan_only: 为True时每项数量必须为0，只返回扫描结果。
        inventory_reader: 专用调用可复用已有完整库存扫描回调。
        item_locator: 专用定位回调，返回49px格心坐标。
        use_checker: 本次使用得到确认后更新格位记忆的回调。
        control: 可选中止对象。
        inventory_sorter: 专用整理及位置记忆失效回调。
        use_ready: 专用奖励完成判定，最多2秒。
        open_thirteen_spice: 默认关闭；仅用于默认绑定消耗品批量使用。
            开启后复用卡包行列快照，在3至9星卡包与1至2星卡包之间尝试开启绑定的十三香礼包。

    Returns:
        dict | ConsumableReport: 普通使用返回确认消耗量字典，普通扫描返回实际库存字典；
            带库存回调时返回库存及提交、确认数量；卡包使用奖励窗更新批末库存。
            普通使用失败时尝试关闭奖励窗及背包，提示后返回已确认的消耗量。

    Raises:
        ValueError: 非法字典、扫描数量不为0、模板缺失或专用回调不完整。
        RuntimeError: 普通扫描或专用调用无法确认识图、库存或使用结果。
    """
    from function.globals import g_resources

    if type(open_thirteen_spice) is not bool:
        raise ValueError("十三香礼包开关必须为布尔值")
    targeted_callbacks = (inventory_reader, item_locator, use_checker, inventory_sorter, use_ready)
    batch_callbacks = (control, *targeted_callbacks)
    if open_thirteen_spice and (items is not None or scan_only or any(
            callback is not None for callback in batch_callbacks)):
        raise ValueError("尝试开启十三香礼包仅支持默认的绑定消耗品批量使用")
    bound_only = items is None
    if items is None:
        if scan_only or any(callback is not None for callback in batch_callbacks):
            raise ValueError("定向消耗品参数缺少物品白名单字典")
        items = {name: 999 for name in g_resources.RESOURCE_CP.get("背包_装备_需使用的", {})}
        if not items and not open_thirteen_spice:
            return {}
    if items or not open_thirteen_spice:
        _validate_bag_items(items, scan_only)
    if any(callback is not None for callback in targeted_callbacks):
        return use_targeted_consumables(
            faa, items, scan_only=scan_only, inventory_reader=inventory_reader, item_locator=item_locator,
            use_checker=use_checker, control=control, inventory_sorter=inventory_sorter, use_ready=use_ready)
    return _use_named_bag_consumables(
        faa, items, scan_only, control, bound_only, open_thirteen_spice=open_thirteen_spice)
