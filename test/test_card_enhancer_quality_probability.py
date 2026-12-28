"""强卡副卡品质概率预测回归，只操作离线数据。"""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from function.card_enhancer.runtime.batch_planner import BatchBPlanner
from function.card_enhancer.runtime.b_planner import CraftAction
from function.card_enhancer.runtime.models import CardInfo, CellKind, InventoryRow, ItemInfo
from function.card_enhancer.runtime.policy import CLOVER_NAMES
from function.card_enhancer.runtime.rules import CraftRule
from function.card_enhancer.runtime.vision import SPICE_LEVELS
from function.card_enhancer.ui.enhancement_reference import success_probability


class QualityProbabilityTests(unittest.TestCase):
    def test_single_side_quality_factors(self):
        for quality, factor in (("good", 1.0), ("medium", .9), ("bad", .8)):
            with self.subTest(quality=quality):
                self.assertAlmostEqual(
                    success_probability(2, (0, None, None), 0, 0, 0,
                                        qualities=(quality, None, None)),
                    .608 * factor,
                )

    def test_mixed_qualities_before_slot_weights_and_bonuses(self):
        stars = (6, 5, 4)
        self.assertAlmostEqual(
            success_probability(6, stars, 2, .16, .09, qualities=("bad", "medium", "good")),
            (.319 * .8 + .264 * .9 / 3 + .132 / 3) * 1.25 * 1.4,
        )
        self.assertAlmostEqual(
            success_probability(6, stars, 2, .16, .09),
            (.319 + .264 / 3 + .132 / 3) * 1.25 * 1.4,
        )
        self.assertIsNone(success_probability(6, stars, 2, .16, .09,
                                              qualities=("good", None, "bad")))
        self.assertIsNone(success_probability(6, (3, None, None), 0, 0, 0,
                                              qualities=("bad", None, None)))

    def test_batch_planner_can_forecast_non_good_material(self):
        plan_path = Path(__file__).resolve().parents[1] / "resource/card_enhancer/!默认.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan.update(use_cards=["瓜皮护罩", "老鼠夹子", "冰冻小笼包"],
                    enhancement_limit=3, max_result_count=3,
                    use_card_packs=False, allow_non_good_0_9=True,
                    probability_settings=dict(guild_house_level=5, vip_level=8))
        rules = {name: CraftRule(name, name + "配方", quality) for name, quality in
                 (("瓜皮护罩", "good"), ("老鼠夹子", "bad"), ("冰冻小笼包", "medium"))}
        planner = BatchBPlanner(plan, rules)
        def side(name):
            return (SimpleNamespace(card=CardInfo(CellKind.CARD, name + "-0", 0, True)),)
        good = planner.probability(2, side("瓜皮护罩"))
        self.assertAlmostEqual(planner.probability(2, side("老鼠夹子")), good * .8)
        self.assertAlmostEqual(planner.probability(2, side("冰冻小笼包")), good * .9)
        self.assertEqual(planner.probability(1, side("老鼠夹子")), 1.0)
        rows = tuple(InventoryRow(i, (CardInfo(CellKind.EMPTY),) * 7, "离线")
                     for i in range(14))
        recipes = (InventoryRow(0, tuple(ItemInfo(rule.recipe_name, 1000, False)
                                         for rule in rules.values()), "离线"),)
        spices = tuple(ItemInfo(name, 1000, True) for name in SPICE_LEVELS)
        clovers = tuple(ItemInfo(name, 1000, True) for name in CLOVER_NAMES.values())
        self.assertIsInstance(planner.next_action(rows, recipes, spices, clovers), CraftAction)
        self.assertIsNotNone(planner.last_batch)
        self.assertFalse(planner.last_batch.probability_unknown)


if __name__ == "__main__":
    unittest.main()
