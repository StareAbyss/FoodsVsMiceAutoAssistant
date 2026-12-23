"""只读取已有资源快照的副卡来源与品质；执行中不再次下载Excel或XML。"""

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from function.globals.get_paths import PATHS
from function.card_enhancer.runtime.models import RecognitionError
from function.card_enhancer.ui.card_pack_cards import PACK_ONLY_QUALITIES


@dataclass(frozen=True)
class CraftRule:
    """可用副卡的品质及制作来源；卡包专属没有配方，禁止制作。"""
    name: str
    recipe_name: str
    quality: str
    ingredient_names: tuple[str, ...] = ()

    @property
    def craftable(self) -> bool:
        """专属卡不能通过伪造配方名绕过制作限制。"""
        return self.name not in PACK_ONLY_QUALITIES and bool(self.recipe_name)


def load_local_rules():
    """读取启动阶段的本地快照；制作卡核验配方，专属卡只核验不转卡面。

    Returns:
        dict[str, CraftRule]: 按不转卡名索引；卡包专属的配方名为空，缺卡面不可供执行。

    Raises:
        RecognitionError: 没有本地配置、配置损坏或同卡面有歧义，禁止临时联网替换资源。
    """
    from function.card_enhancer.catalog_sources import read_card_and_crafting_item_names
    from function.common.resource_snapshots import latest_snapshot

    excel, compose = latest_snapshot("excel"), latest_snapshot("compose")
    if excel is None or compose is None:
        raise RecognitionError("[强卡测试] [资源] 缺少本地图像资源Excel或compose.xml")
    cards, items = read_card_and_crafting_item_names(excel)
    root = ET.parse(str(compose)).getroot()
    groups = root.find("Groups")
    if groups is None:
        raise RecognitionError("[强卡测试] [资源] compose.xml缺少品质分组")
    descriptions = {"高级卡片": "good", "中级卡片": "medium", "低级卡片": "bad"}
    qualities, defaults = {}, {}
    for group in groups.findall("Group"):
        quality = descriptions.get(group.get("desc"))
        if not quality:
            continue
        defaults[group.get("id")] = quality
        for item in group.findall("Item"):
            identity = item.get("id", "").lower()
            qualities[identity] = None if identity in qualities and qualities[identity] != quality else quality
    result = {}
    for element in root.findall("./Compose/Rule"):
        award, recipe = element.find("Award"), element.find("./Material/Expressions")
        if award is None or recipe is None:
            continue
        identity = award.get("id", "").lower()
        name = cards.get(identity)
        recipe_name = items.get(recipe.get("id", "").lower())
        quality = qualities.get(identity, defaults.get(groups.get("default")))
        if not name or not recipe_name or not quality or name in PACK_ONLY_QUALITIES:
            continue
        if not os.path.isfile(os.path.join(PATHS["image"]["card"], "准备房间", name + "-0.png")):
            continue
        if not os.path.isfile(os.path.join(PATHS["image"]["item"], "战利品", "卡片合成配方", recipe_name + ".png")):
            continue
        ingredient_names = tuple(items.get(item.get("id", "").lower(), "")
                                 for item in element.findall("./Material/Items/Item"))
        if any(not ingredient for ingredient in ingredient_names):
            continue
        rule = CraftRule(name, recipe_name, quality, ingredient_names)
        if name in result and result[name] != rule:
            raise RecognitionError(f"[强卡测试] [资源] {name}存在不同合成规则")
        result[name] = rule
    for name in cards.values():
        if name in PACK_ONLY_QUALITIES and os.path.isfile(os.path.join(PATHS["image"]["card"], "准备房间", name + "-0.png")):
            result[name] = CraftRule(name, "", PACK_ONLY_QUALITIES[name])
    return result
