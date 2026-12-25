"""副卡目录：核验可合成资源，并加入已确认的卡包专属卡面。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import xml.etree.ElementTree as ET

from function.globals.get_paths import PATHS
from function.card_enhancer.catalog_sources import read_card_and_crafting_item_names
from function.common.resource_snapshots import latest_snapshot
from function.card_enhancer.ui.compose_rule_snapshot import RULE_ID_PAIRS
from function.card_enhancer.ui.card_pack_cards import PACK_CARD_NAMES, PACK_ONLY_QUALITIES


@dataclass(frozen=True)
class CatalogCard:
    name: str
    quality: str
    categories: tuple[str, ...]
    card_id: str
    recipe_id: str
    recipe_name: str
    ingredient_ids: tuple[str, ...] = ()

    @property
    def craftable(self) -> bool:
        """卡包专属卡没有制作权限，空配方不代表数量耗尽。"""
        return self.name not in PACK_ONLY_QUALITIES and bool(self.recipe_name)


@dataclass(frozen=True)
class ComposeRule:
    card_id: str
    recipe_id: str
    ingredient_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class QualityGroups:
    by_card_id: dict[str, str | None]
    default_quality: str | None


QUALITY_FROM_PREFIX = {"A": "good", "B": "medium", "C": "bad"}
QUALITY_FROM_GROUP_DESC = {"低级卡片": "bad", "中级卡片": "medium", "高级卡片": "good"}


# 仅作为本地 XML 完全缺失时的原型品质兜底。
# 正常运行的品质来自 compose.xml 的 Groups，不依赖此表。
_TRACK_CARD_NAMES = """
A0菠萝爆炸面包
A0瓜皮护罩
A0开水壶炸弹
A0雷电长棍面包
A0猫猫箱
A0巧克力面包
A0热狗大炮
A0三线酒架
A0三向冰冻小笼包
A0双层冰冻小笼包
A0双层小笼包
A0樱桃反弹布丁
A0煮蛋器投手
A1冰块冷萃机
A1灯影花糕
A1肥牛火锅
A1浮生茶
A1国王小笼包
A1耗油双菇
A1红柳烤串机
A1加速榨汁机
A1咖喱龙虾炮
A1烤蜥蜴投手
A1辣椒粉
A1麻辣香锅
A1莓果点心
A1梦幻多拿滋
A1迷你披萨炉
A1泡椒春笋
A1桥头米线
A1全能糖球投手
A1三向国王小笼包
A1生煎锅
A1炭烧海星
A1糖葫芦炮弹
A1威士忌炸弹
A1微波炉爆弹
A1仙人掌刺身
A1香辣年糕蟹
A1新疆炒面
A1炙烤灯笼鱼
B0冰冻小笼包
B0冰激凌
B0臭豆腐投手
B0关东煮喷锅
B0汉堡包
B0换气扇
B0火盆
B0酒瓶炸弹
B0麻辣串炸弹
B0猫猫盒
B0巧克力投手
B0三向小笼包
B0色拉投手
B0双向水管
B0香肠
B0鱼刺
B1怪味鱿鱼
B1海盐粉
B1扑克牌护罩
B1雪糕投手
B1元宝饺子鼎
C0冰桶炸弹
C0钢丝球
C0咖啡喷壶
C0老鼠夹子
C0棉花糖
C0面粉袋
C0木塞子
C0油灯
C1防风草沙拉
C1金箔甜筒
C1老虎蟹面包
C1麦芽糖
C1苏打气泡
C1炸炸菇
C1棕榈吹风机
""".strip().splitlines()


# 用户确认的美味岛与火山岛品质清单。两处名称与 FAA 卡面资源不同：
# “咖啡壶”对应资源“咖啡喷壶”；“冰热狗大炮”尚无精确资源，暂按“热狗大炮”展示。
ISLAND_CARD_NAMES = frozenset({
    "巧克力面包", "煮蛋器投手", "双层小笼包", "瓜皮护罩", "三线酒架", "开水壶炸弹",
    "火盆", "鱼刺", "冰冻小笼包", "香肠", "双向水管", "换气扇", "汉堡包",
    "酒瓶炸弹", "巧克力投手", "猫猫盒", "色拉投手", "冰桶炸弹", "老鼠夹子",
    "咖啡喷壶", "木塞子", "油灯", "钢丝球", "面粉袋",
    "菠萝爆炸面包", "双层冰冻小笼包", "雷电长棍面包", "猫猫箱",
    "热狗大炮", "三向冰冻小笼包", "樱桃反弹布丁", "冰激凌",
    "三向小笼包", "臭豆腐投手", "关东煮喷锅", "棉花糖", "麻辣串炸弹",
})


def _categories_for(name: str) -> tuple[str, ...]:
    categories: list[str] = []
    if name in PACK_CARD_NAMES:
        categories.append("卡包可开出")
    if name in ISLAND_CARD_NAMES:
        categories.append("美味岛+火山岛")
    # “更多”是整个合格目录中不属于前两类的补集，不维护额外白名单。
    if not categories:
        categories.append("更多卡片")
    return tuple(categories)


LEGACY_QUALITY_BY_NAME = {line[2:]: QUALITY_FROM_PREFIX[line[0]] for line in _TRACK_CARD_NAMES}


def parse_compose_rules(xml_bytes: bytes) -> tuple[ComposeRule, ...]:
    """只提取真正的合成规则，不把进化 / 强化 / 融合关系误认为配方。"""
    root = ET.fromstring(xml_bytes)
    rules: list[ComposeRule] = []
    for element in root.findall("./Compose/Rule"):
        award = element.find("Award")
        recipe = element.find("./Material/Expressions")
        if award is None or recipe is None:
            continue
        card_id = (award.get("id") or "").strip().lower()
        recipe_id = (recipe.get("id") or "").strip().lower()
        if not card_id or not recipe_id:
            continue
        ingredients = tuple(
            item_id
            for item in element.findall("./Material/Items/Item")
            if (item_id := (item.get("id") or "").strip().lower())
        )
        rules.append(ComposeRule(card_id, recipe_id, ingredients))
    return tuple(rules)


def parse_quality_groups(xml_bytes: bytes) -> QualityGroups:
    """从游戏原始 Groups 按卡片 ID 取品质；跨品质重复 ID 留待确认。"""
    root = ET.fromstring(xml_bytes)
    groups = root.find("./Groups")
    if groups is None:
        return QualityGroups({}, None)
    group_quality = {
        group_id: quality
        for group in groups.findall("Group")
        if (group_id := group.get("id")) is not None
        if (quality := QUALITY_FROM_GROUP_DESC.get((group.get("desc") or "").strip())) is not None
    }
    assignments: dict[str, str | None] = {}
    for group in groups.findall("Group"):
        quality = group_quality.get(group.get("id"))
        if quality is None:
            continue
        for item in group.findall("Item"):
            card_id = (item.get("id") or "").strip().lower()
            if not card_id:
                continue
            if card_id in assignments and assignments[card_id] != quality:
                assignments[card_id] = None
            elif card_id not in assignments:
                assignments[card_id] = quality
    return QualityGroups(assignments, group_quality.get(groups.get("default")))


@lru_cache(maxsize=1)
def load_compose_data() -> tuple[tuple[ComposeRule, ...], QualityGroups, str]:
    """只读取本地资源快照；没有可读 XML 时，编辑器使用内置规则显示。"""
    path = latest_snapshot("compose")
    try:
        xml_bytes = path.read_bytes() if path else b""
        rules = parse_compose_rules(xml_bytes) if xml_bytes else ()
        if rules:
            return rules, parse_quality_groups(xml_bytes), f"resource/db/{path.name}"
    except (OSError, TimeoutError, ET.ParseError):
        pass
    return tuple(ComposeRule(card_id, recipe_id) for card_id, recipe_id in RULE_ID_PAIRS), QualityGroups({}, None), "离线规则快照"


def build_catalog_from_rules(
    rules: tuple[ComposeRule, ...],
    card_names_by_id: dict[str, str],
    recipe_names_by_id: dict[str, str],
    card_image_root: Path,
    recipe_image_root: Path,
    quality_by_name: dict[str, str] | None = None,
    quality_groups: QualityGroups | None = None,
) -> tuple[CatalogCard, ...]:
    """ID 是唯一关联键；XML 名称不参与资源匹配。"""
    legacy_qualities = quality_by_name or {}
    result: list[CatalogCard] = []
    seen_card_ids: set[str] = set()
    for rule in rules:
        if rule.card_id in seen_card_ids:
            continue
        card_name = card_names_by_id.get(rule.card_id)
        recipe_name = recipe_names_by_id.get(rule.recipe_id)
        if not card_name or not recipe_name or card_name in PACK_ONLY_QUALITIES:
            continue
        if not (card_image_root / f"{card_name}-0.png").is_file():
            continue
        if not (recipe_image_root / f"{recipe_name}.png").is_file():
            continue
        seen_card_ids.add(rule.card_id)
        if quality_groups is not None:
            quality = quality_groups.by_card_id.get(rule.card_id, quality_groups.default_quality)
        else:
            quality = legacy_qualities.get(card_name)
        result.append(CatalogCard(
            name=card_name,
            quality=quality or "unknown",
            categories=_categories_for(card_name),
            card_id=rule.card_id,
            recipe_id=rule.recipe_id,
            recipe_name=recipe_name,
            ingredient_ids=rule.ingredient_ids,
        ))
    # 卡包专属仅要求 Excel 的不转卡 ID 和真实卡面；不伪造配方或制造材料。
    for card_id, name in card_names_by_id.items():
        if name in PACK_ONLY_QUALITIES and (card_image_root / f"{name}-0.png").is_file():
            result.append(CatalogCard(name, PACK_ONLY_QUALITIES[name], _categories_for(name), card_id, "", ""))
    return tuple(result)


def _load_catalog() -> tuple[tuple[CatalogCard, ...], str]:
    workbook = latest_snapshot("excel")
    if workbook is None:
        return (), "缺少图像资源 Excel"
    rules, quality_groups, source = load_compose_data()
    cards_by_id, craft_items_by_id = read_card_and_crafting_item_names(workbook)
    recipes_by_id = {identity: name for identity, name in craft_items_by_id.items() if identity.startswith("0x1242")}
    cards = build_catalog_from_rules(
        rules, cards_by_id, recipes_by_id,
        Path(PATHS["image"]["card"]) / "准备房间",
        Path(PATHS["image"]["item"]) / "战利品" / "卡片合成配方",
        quality_by_name=LEGACY_QUALITY_BY_NAME if source == "离线规则快照" else None,
        quality_groups=quality_groups if source != "离线规则快照" else None,
    )
    return cards, source


CARD_CATALOG, CATALOG_SOURCE = _load_catalog()
UNCLASSIFIED_CARDS = tuple(card for card in CARD_CATALOG if card.quality == "unknown")

CATEGORY_ORDER = ("卡包可开出", "美味岛+火山岛", "更多卡片")


@lru_cache(maxsize=1)
def card_id_order() -> tuple[dict[str, int], str | None]:
    """返回合法副卡目录中由资源 Excel 核验的不转卡 ID，专属也按此排序。"""
    workbook = latest_snapshot("excel")
    if workbook is None:
        return {}, None
    return {card.name: int(card.card_id, 16) for card in CARD_CATALOG}, workbook.name


def cards_for_quality(quality: str) -> tuple[CatalogCard, ...]:
    ids, _ = card_id_order()
    cards = [card for card in CARD_CATALOG if card.quality == quality]
    return tuple(sorted(cards, key=lambda card: (card.name not in ids, ids.get(card.name, 0))))
