"""合成屋纯识别模块；仅处理截图，不发送点击，也不联网更新资源。"""

import hashlib
import os

import cv2
import numpy as np

from function.globals.get_paths import PATHS
from function.card_enhancer.runtime.models import (
    ButtonKind, CardInfo, CellKind, GridFrame, GridRow, ItemInfo, PageKind,
    PopupKind, ProductionState, RecognitionError, ScrollInfo,
)
from function.card_enhancer.runtime.policy import CLOVER_NAMES


SLOT_ORIGINS = ((264, 320), (264, 249), (208, 320), (320, 320))
SLOT_EMPTY_KEYS = ("main_card_slot", "sub_card_1_slot", "sub_card_2_slot", "sub_card_3_slot")
CARD_NAME_RECT = (12, 21, 37, 36)
# FAA准备房间图相对标准49×57卡格偏移(4,3)，参考图裁剪必须随截图取样一起移动。
CARD_NAME_REFERENCE_RECT = (8, 18, 33, 33)
CARD_STAR_RECT = (9, 8, 15, 16)
CARD_BINDING_RECT = (5, 41, 7, 43)
INSURANCE_RECT = (381, 422, 403, 444)
ITEM_BINDING_RECT = (2, 33, 4, 35)
BINDING_BGR = (156, 43, 255)
BINDING_TEMPLATE = np.full((2, 2, 3), BINDING_BGR, dtype=np.uint8)
BUTTON_RANGES = {PageKind.PRODUCE: [234, 396, 335, 457],
                 PageKind.ENHANCE: [234, 404, 336, 467]}
SPICE_LEVELS = {"天然香料": 1, "上等香料": 2, "秘制香料": 3, "极品香料": 4,
                "皇室香料": 5, "魔幻香料": 6, "精灵香料": 7, "天使香料": 8,
                "圣灵香料": 9}
RECIPE_ORIGIN = (265, 340)
SPICE_ORIGIN = (158, 372)
CLOVER_ORIGIN = (159, 370)
MATERIAL_ORIGINS = ((159, 273), (264, 273), (369, 273))
ENHANCE_TAB_RECT = (92, 325, 112, 345)
PRODUCE_TAB_RECT = (93, 261, 113, 281)
HOUSE_RECT = (49, 272, 69, 292)


def read_image(path):
    """兼容中文路径读取模板，损坏文件明确报错。"""
    image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), -1)
    if image is None:
        raise RecognitionError(f"[强卡识别] [资源] 无法读取: {path}")
    return image


def pixel_similarity(source, template):
    """比较相同大小的像素；仅使用模板中不透明的区域。"""
    if source.shape[:2] != template.shape[:2]:
        return 0.0
    mask = template[:, :, 3] == 255 if template.shape[2] == 4 else np.ones(template.shape[:2], bool)
    if not mask.any():
        return 0.0
    delta = np.abs(source[:, :, :3].astype(np.int16) - template[:, :, :3].astype(np.int16))
    return float(np.mean(np.max(delta, axis=2)[mask] <= 3))


def recognize_binding(image, rect, origin=(0, 0)):
    """将绑定角标内的2×2图像与参考数组精确比较。

    Args:
        image: BGR或BGRA截图。
        rect: 相对卡格/道具格的四点区域，右下边界排他。
        origin: 卡格/道具格在截图中的左上角。

    Returns:
        bool: 四个像素的 BGR 全相等为绑定，任一不同为不绑。

    Raises:
        RecognitionError: 绑定区域未完整落在截图中，不能确认状态。
    """
    x, y = origin
    left, top, right, bottom = rect
    region = image[y + top:y + bottom, x + left:x + right, :3]
    if region.shape != (2, 2, 3):
        raise RecognitionError("[强卡识别] [绑定] 需要完整2×2像素区域")
    return np.array_equal(region, BINDING_TEMPLATE)


def row_signature(image, top, mode="card", columns=7, *, cells=None):
    """用实际参与识别的图案、星级/数量和绑定区域核对翻页重合行。

    Args:
        image: 标准游戏截图，BGR或BGRA。
        top: 该行卡格在截图中的上边位置。
        mode: card读取卡片背包，recipe读取配方背包。
        columns: 配方边界行仅记录已识别的前缀及边界格，不读取后续材料。
        cells: 卡片行已识别的格子；仅对确认未开放的格子使用状态标记。

    Returns:
        str: 七格识别区域的SHA-256摘要，不包含鼠标高亮外框。
    """
    rects = ((CARD_NAME_RECT, CARD_STAR_RECT, CARD_BINDING_RECT) if mode == "card" else
             ((5, 5, 41, 33), (10, 34, 44, 42), ITEM_BINDING_RECT))
    parts = []
    for column in range(columns):
        if mode == "card":
            # 滑到末页时未开放格可能露出固定底边的少量像素；状态不变就不是库存变化。
            # 独立标记保留格位和开闭状态，开放格（含未知占用和空格）仍逐像素核对。
            if cells is not None and cells[column].kind == CellKind.VOID:
                parts.append(b"\x01")
                continue
            parts.append(b"\x00")
        x = 559 + column * 49
        for left, upper, right, lower in rects:
            parts.append(image[top + upper:top + lower, x + left:x + right, :3].tobytes())
    return hashlib.sha256(b"".join(parts)).hexdigest()


class SynthesisVision:
    """读取FAA卡面和物品图像，识别合成屋页面、卡格、卡槽和弹窗。"""

    def __init__(self, templates=None, card_images=None, item_images=None):
        """允许测试注入小资源表，正常使用时只加载本地已有图像。"""
        if templates is None:
            path = os.path.join(PATHS["card_enhancer_resources"], "templates.npz")
            with np.load(path) as file:
                templates = {key: file[key] for key in file.files}
        self.templates = templates
        # 使用左侧猫爪的变暗图案识别大赛遮挡，不能靠任意未知页面猜测。
        contest_path = os.path.join(PATHS["card_enhancer_resources"], "house_contest.png")
        if "合成屋_大赛" not in self.templates and os.path.isfile(contest_path):
            self.templates = dict(self.templates, **{"合成屋_大赛": read_image(contest_path)})
        if card_images is None:
            directory = os.path.join(PATHS["image"]["card"], "准备房间")
            card_images = {os.path.splitext(name)[0]: read_image(os.path.join(directory, name))
                           for name in sorted(os.listdir(directory)) if name.endswith(".png")}
        self.card_names = list(card_images)
        self.zero_markers = {name: image[:15, :15].copy() for name, image in card_images.items()}
        # 25×15取样区与49×57卡格同中心；资源侧减去(4,3)偏移，不包含星标和绑定角标。
        left, top, right, bottom = CARD_NAME_REFERENCE_RECT
        self.card_cores = np.array([image[top:bottom, left:right, :3] for image in card_images.values()], dtype=np.int16)
        self.card_exact = {}
        for name, core in zip(self.card_names, self.card_cores):
            self.card_exact.setdefault(core.astype(np.uint8).tobytes(), []).append(name)
        if item_images is None:
            item_images = {}
            for kind in ("卡片合成配方", "强化道具", "卡片合成道具"):
                directory = os.path.join(PATHS["image"]["item"], "战利品", kind)
                for name in sorted(os.listdir(directory)):
                    if name.endswith(".png"):
                        item_images[os.path.splitext(name)[0]] = read_image(os.path.join(directory, name))
        self.item_images = item_images
        self.item_names = list(item_images)
        self.item_cores = np.array([image[4:32, 4:40, :3] for image in item_images.values()], dtype=np.int16)
        self.item_exact = {}
        for name, core in zip(self.item_names, self.item_cores):
            self.item_exact.setdefault(core.astype(np.uint8).tobytes(), []).append(name)
        self.item_modes = {"recipe": {name for name in self.item_names if name.endswith("配方")},
                           "spice": set(SPICE_LEVELS), "clover": set(CLOVER_NAMES.values())}
        self.item_modes["material"] = set(self.item_names) - set.union(*self.item_modes.values())

    def detect_page(self, image):
        """左侧猫爪标记加选中工作台判页；右上说明易被详情遮挡，不再参与。

        使用已核对的固定20×20取样而非扩大找图，仍要求屋内标记与唯一选中页签同时成立。
        弹窗、任务遮罩和四槽结果由各执行步骤独立核对，判页成功不代表可以提交消费。
        """
        if not self.detect_house(image):
            return PageKind.UNKNOWN
        matches = []
        for page, rect, key in ((PageKind.PRODUCE, PRODUCE_TAB_RECT, "卡片制作_选中"),
                                (PageKind.ENHANCE, ENHANCE_TAB_RECT, "卡片强化_选中")):
            left, top, right, bottom = rect
            if pixel_similarity(image[top:bottom, left:right], self.templates[key]) >= .98:
                matches.append(page)
        return matches[0] if len(matches) == 1 else PageKind.UNKNOWN

    def detect_house(self, image):
        """用左侧固定屋内图像识别；包括宝石页，不把未知工作台误当成屋外。"""
        left, top, right, bottom = HOUSE_RECT
        return pixel_similarity(image[top:bottom, left:right], self.templates["合成屋_左侧"]) >= .98

    def detect_contest_overlay(self, image):
        """在(49,272)猫爪区域识别大赛完成遮罩，不读取被遮暗的卡片。

        没有专用模板时不猜测遮罩；未知页面仍按原错误/等待分支处理。
        """
        template = self.templates.get("合成屋_大赛")
        if template is None:
            return False
        x, y = HOUSE_RECT[:2]
        height, width = template.shape[:2]
        return pixel_similarity(image[y:y + height, x:x + width], template) >= .98

    def house_entry_visible(self, image):
        """确认屋外底部的合成屋入口，不能只凭页面未知或画面变化认定关闭成功。"""
        from function.common.bg_img_match import match_p_in_w

        if not hasattr(self, "_house_entry_template"):
            self._house_entry_template = read_image(os.path.join(
                PATHS["image"]["common"], "底部菜单", "合成屋.png"))
        status, _ = match_p_in_w(template=self._house_entry_template, source_img=image,
                                 source_range=[520, 570, 950, 600], match_tolerance=0.99)
        return status == 2

    def detect_popup(self, image):
        """区分请求提交及三种绑定提示；未知提示不自动点击确认。"""
        region = image[263:338, 373:573]
        results = [(pixel_similarity(region, self.templates[kind.value]), kind)
                   for kind in (PopupKind.PROCESSING, PopupKind.BIND_CARD,
                                PopupKind.BIND_CLOVER, PopupKind.BIND_BOTH)]
        score, kind = max(results, key=lambda entry: entry[0])
        if score >= 0.96:
            return kind
        # 蓝色系统提示的标题条/边框出现，但文字不属于已知提示时，保留未知状态。
        blue = image[190:340, 330:625, :3]
        mask = (blue[:, :, 0] > 110) & (blue[:, :, 0] > blue[:, :, 2] * 1.6) & (blue[:, :, 1] > 80)
        if mask.mean() > 0.35:
            return PopupKind.UNKNOWN
        return PopupKind.NONE

    def insurance_unchecked(self, image):
        """核对强化页的保险金空框，只有完整匹配才允许提交。

        Args:
            image: 核对四槽和强化按钮的同一帧。

        Returns:
            bool | None: 空框返回 True，勾选返回 False，其他画面返回 None 等待重拍。
        """
        left, top, right, bottom = INSURANCE_RECT
        region = image[top:bottom, left:right, :3]
        if region.shape != (22, 22, 3):
            return None
        if np.array_equal(region, self.templates["保险金_未勾选"]):
            return True
        if np.array_equal(region, self.templates["保险金_已勾选"]):
            return False
        return None

    def detect_button(self, image, page):
        """在固定窄区域查找按钮；区分可点击、禁用及未能确认。"""
        from function.common.bg_img_match import match_p_in_w

        if page not in (PageKind.PRODUCE, PageKind.ENHANCE):
            return ButtonKind.UNKNOWN
        prefix = "制作按钮" if page == PageKind.PRODUCE else "强化按钮"
        # 制作按钮实际244,406,325,447；强化两种已验证外观横坐标相差1px，取并集再外扩10px。
        rect = BUTTON_RANGES[page]
        matches = []
        for suffix in ("", "_亮", "_禁用"):
            key = prefix + suffix
            status, _ = match_p_in_w(template=self.templates[key], source_img=image,
                                     source_range=rect, match_tolerance=0.985)
            if status == 2:
                matches.append(ButtonKind.DISABLED if suffix == "_禁用" else ButtonKind.READY)
        return matches[0] if matches and len(set(matches)) == 1 else ButtonKind.UNKNOWN

    def recognize_card(self, image, origin, empty_template=None):
        """从标准卡格原点识别卡面、0～16星和绑定；占用未知卡也保留位置。"""
        x, y = origin
        if x < 0 or x + 49 > image.shape[1] or y < 0 or y + 47 > image.shape[0]:
            raise RecognitionError("[强卡识别] [卡格] 星级或绑定区域不完整")
        if empty_template is not None:
            empty_region = image[y + 4:y + 54, x + 3:x + 43]
            if pixel_similarity(empty_region, empty_template) >= 0.98:
                return CardInfo(CellKind.EMPTY)
        left, top, right, bottom = CARD_NAME_RECT
        core = image[y + top:y + bottom, x + left:x + right, :3]
        if np.all(core == [99, 66, 26], axis=2).sum() >= 100:
            return CardInfo(CellKind.EMPTY)
        if np.all(core == [81, 45, 0], axis=2).sum() >= 100:
            return CardInfo(CellKind.VOID)
        candidates = self.card_exact.get(core.tobytes())
        if candidates:
            name = candidates[0] if len(candidates) == 1 else None
            score = 1.0
        else:
            # 同像素卡走字节表，不在每次滚动时对数百种卡面做全量数组比较；轻微色差才走容错匹配。
            scores = (np.mean(np.max(np.abs(self.card_cores - core.astype(np.int16)), axis=3) <= 3, axis=(1, 2))
                      if self.card_names else np.array([]))
            matches = np.flatnonzero(scores >= 0.98)
            name = self.card_names[int(matches[0])] if len(matches) == 1 else None
            score = float(scores.max()) if len(scores) else 0.0
        left, top, right, bottom = CARD_STAR_RECT
        star_region = image[y + top:y + bottom, x + left:x + right, :3]
        # 沿用天知的整块精确比较思路；不再按相同像素数量挑一个最像的星级。
        star = next((level for level in range(1, 17)
                     if np.array_equal(star_region, self.templates[f"star_{level}"][:, :, :3])), None)
        if star is None:
            # 没有数字不总是0星；异常彩色星标留未知，只有正常无星标画面才认0星。
            marker = image[y + 3:y + 18, x + 3:x + 19, :3]
            hsv = cv2.cvtColor(marker, cv2.COLOR_BGR2HSV)
            has_badge = ((hsv[:, :, 1] > 140) & (hsv[:, :, 2] > 150) &
                         ((hsv[:, :, 0] < 35) | (hsv[:, :, 0] > 140))).sum() >= 25
            # 菠萝面包等橙色图案会进入左上角，颜色像星标；先核对该卡本地原始无星标图案。
            zero_region = image[y + 3:y + 18, x + 4:x + 19]
            confirmed_zero = name is not None and pixel_similarity(zero_region, self.zero_markers[name]) >= 0.98
            star = 0 if confirmed_zero or not has_badge else None
        bound = recognize_binding(image, CARD_BINDING_RECT, (x, y))
        identified = name is not None and type(star) is int and type(bound) is bool
        return CardInfo(CellKind.CARD if identified else CellKind.UNKNOWN, name, star, bound, score)

    def recognize_slots(self, image):
        """分别返回主卡、副卡1、2、3；不把未知占用误认成空槽。"""
        return tuple(self.recognize_card(image, origin, self.templates[key])
                     for origin, key in zip(SLOT_ORIGINS, SLOT_EMPTY_KEYS))

    def recognize_count(self, block):
        """按右对齐白字模板读取数量，兼容普通棕描边及大堆叠的红描边。

        没有数字描边才按单个物品记1；存在描边但数字残缺时返回None。
        红描边仍读取实际显示值，不假定库存无限或以1份替代无法识别的数量。
        """
        region = block[33:43, 9:45, :3]
        # 1P天然香料32767使用白字红描边；仅检查普通描边会整串跳过，误记为1。
        outline = np.all(region == [72, 35, 13], axis=2) | np.all(region == [0, 0, 255], axis=2)
        if not outline.any():
            return 1
        left_edge = int(np.where(outline)[1].min()) + 9
        digits = []
        for place in range(5):
            x = 38 - place * 7
            # 数量左侧可能有白色卡面，不能把它当成另一个数字；按数字描边确定结束位置。
            if x + 6 <= left_edge:
                break
            region = block[34:42, x:x + 6, :3]
            white = np.all(region >= 250, axis=2)
            if not white.any():
                return None
            matches = []
            for digit in range(10):
                mask = np.all(self.templates[f"digit_{digit}"][:, :, :3] >= 250, axis=2)
                if np.all(white[mask]):
                    matches.append(digit)
            if not matches:
                return None
            digits.append(max(matches))
        return sum(digit * 10 ** place for place, digit in enumerate(digits)) if digits else 1

    def recognize_item(self, image, origin, mode):
        """识别配方或香料的名字、绑定和堆叠数量；不能识别的物品保留。"""
        x, y = origin
        block = image[y:y + 49, x:x + 49]
        if block.shape[:2] != (49, 49):
            raise RecognitionError("[强卡识别] [道具] 数量区域不完整")
        core = block[5:33, 5:41, :3]
        if max(np.all(core == color, axis=2).sum() for color in ([99, 66, 26], [81, 45, 0])) >= 400:
            return ItemInfo(None, None, None, True)
        names = self.item_modes[mode]
        # FAA44×44物品图对应49×49格子的左1、上1；只比较中央图案，避开数量、角标与背景。
        found = [name for name in self.item_exact.get(core.tobytes(), ()) if name in names]
        if not found:
            indices = [index for index, name in enumerate(self.item_names) if name in names]
            scores = (np.mean(np.max(np.abs(self.item_cores[indices] - core.astype(np.int16)), axis=3) <= 3, axis=(1, 2))
                      if indices else np.array([]))
            found = [self.item_names[index] for index, score in zip(indices, scores) if score >= .98]
        # 高级香料/四叶草没有战利品图时，使用本测试内的49×49参考；不运行下载或访问旧目录。
        for name in names:
            template = self.templates.get("item_" + name)
            if template is not None and pixel_similarity(core, template[5:33, 5:41]) >= .98 and name not in found:
                found.append(name)
        bound = recognize_binding(block, ITEM_BINDING_RECT)
        return ItemInfo(found[0] if len(found) == 1 else None, self.recognize_count(block), bound)

    def recognize_item_slot(self, image, mode):
        """核对制作配方槽、香料槽或强化草槽，不将未知占用当成不使用。"""
        origin = {"recipe": RECIPE_ORIGIN, "spice": SPICE_ORIGIN, "clover": CLOVER_ORIGIN}[mode]
        x, y = origin
        block = image[y:y + 49, x:x + 49]
        template = self.templates.get("empty_" + mode)
        if template is not None and pixel_similarity(block, template) >= .98:
            return ItemInfo(None, None, None, True)
        item = self.recognize_item(image, origin, mode)
        # 工作台不显示堆叠数量，不能沿用背包“没数字就是1”的约定冒充库存余量。
        return ItemInfo(item.name, None, item.bound, item.empty)

    def production_state(self, image):
        """读取制作台所选配方、香料、三个材料格及按钮，不点击。"""
        materials = []
        for index, origin in enumerate(MATERIAL_ORIGINS):
            x, y = origin
            templates = [self.templates.get(f"empty_material_{index}"),
                         self.templates.get(f"empty_material_{index}_selected")]
            block = image[y:y + 49, x:x + 49]
            if any(template is not None and pixel_similarity(block, template) >= .98 for template in templates):
                materials.append(ItemInfo(None, None, None, True))
            else:
                item = self.recognize_item(image, origin, "material")
                materials.append(ItemInfo(item.name, None, None, item.empty))
        return ProductionState(self.recognize_item_slot(image, "recipe"),
                               self.recognize_item_slot(image, "spice"),
                               tuple(materials),
                               self.detect_button(image, PageKind.PRODUCE))

    def scroll_info(self, image, mode):
        """读取滚动条真实起止位置，忽略背景，不用截图次数推算页号。"""
        top, bottom = (108, 530) if mode == "card" else (108, 269)
        strip = image[top:bottom, 910, :3]
        indices = np.flatnonzero(np.max(np.abs(strip.astype(int) - [113, 73, 5]), axis=1) > 3)
        if not len(indices):
            raise RecognitionError("[强卡识别] [翻页] 滚动条未出现或尚未加载")
        # 滑块应连续；零星异色像素不能作为完整滚动条。
        if len(indices) != indices[-1] - indices[0] + 1:
            raise RecognitionError("[强卡识别] [翻页] 滚动条像素不连续")
        return ScrollInfo(top + int(indices[0]), top + int(indices[-1]) + 1, top, bottom)

    def grid_frame(self, image, mode="card", recipe_prefix=False):
        """找真实格线并识别格子；配方段模式在首个确定的非配方格立即终止。

        recipe_prefix只用于配方统计，边界行可以少于七格；未知图案不是非配方，
        避免新配方资源缺失或未加载时返回一份错误的完整配方统计。
        """
        is_card = mode == "card"
        height, pane_top, pane_bottom = (57, 91, 546) if is_card else (49, 90, 286)
        starts = []
        if is_card:
            for y in range(pane_top, pane_top + height):
                if np.all(image[y, 569, :3] == [65, 31, 0]) and np.all(image[y + 1, 569, :3] == [99, 66, 26]):
                    starts.append(y)
        else:
            for y in range(pane_top + 1, pane_bottom - 1):
                strip = image[y, 575:589, :3]
                if np.max(np.abs(strip.astype(int) - [65, 31, 0])) <= 8 or np.all(strip == [61, 38, 20]):
                    starts.append(y + 1)
            # 视口顶部90像素处有不会随滚动移动的边框，不能把它当成卡格起点。
            # 至少两条相隔49像素的真实格线才接受；首行可能从视口上方开始。
            starts = [top for top in starts if top + height in starts or top - height in starts]
        if not starts:
            raise RecognitionError("[强卡识别] [网格] 无法找到第一行，拒绝套用旧坐标")
        phase = starts[0]
        while phase >= pane_top + height:
            phase -= height
        rows = []
        for top in range(phase - height, pane_bottom, height):
            if top + (8 if is_card else 5) < pane_top + (0 if is_card else 1) or top + (47 if is_card else 49) > pane_bottom:
                continue
            cells = []
            for column in range(7):
                origin = (559 + column * 49, top)
                item = self.recognize_card(image, origin) if is_card else self.recognize_item(image, origin, "recipe")
                if recipe_prefix and not is_card:
                    if item.empty or item.name is None:
                        if not item.empty and self.recognize_item(image, origin, "material").name is None:
                            raise RecognitionError(f"[强卡识别] [配方] 行顶{top}列{column + 1}图像未知，不能判为配方结束")
                        rows.append(GridRow(top, tuple(cells), row_signature(image, top, mode, column + 1)))
                        return GridFrame(phase, height, self.scroll_info(image, mode), tuple(rows), (top, column))
                    if type(item.count) is not int or item.count < 1 or type(item.bound) is not bool:
                        raise RecognitionError("[强卡识别] [配方] 数量或绑定未知，不能返回完整配方统计")
                cells.append(item)
            cells = tuple(cells)
            rows.append(GridRow(top, cells, row_signature(image, top, mode, cells=cells if is_card else None)))
        if not rows:
            raise RecognitionError("[强卡识别] [网格] 没有完整可读取的行")
        return GridFrame(phase, height, self.scroll_info(image, mode), tuple(rows))
