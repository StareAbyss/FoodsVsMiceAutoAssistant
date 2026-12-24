"""从真实背包逐层分配制备任务；只记录实物和培养终点，不假定强化成功。"""

from dataclasses import dataclass

from function.card_enhancer.runtime.policy import SelectedCard, side_qualities


@dataclass(frozen=True)
class PreparationTask:
    """一张已选好卡的临时主卡，只培养到父任务所需星级；owned包含其子任务实物。"""
    main: SelectedCard
    target_star: int
    selected: tuple[SelectedCard, ...] | None
    owned: frozenset[tuple[int, int]]


@dataclass(frozen=True)
class PreparationReservations:
    """任务按先制备后使用排列；每次真实结果后重新生成，不能跨制作重排复用坐标。"""
    tasks: tuple[PreparationTask, ...] = ()
    protected: frozenset[tuple[int, int]] = frozenset()
    missing_stars: frozenset[int] = frozenset()
    closed_stars: frozenset[int] = frozenset()
    unassigned: tuple[tuple[int, tuple[str, ...]], ...] = ()


def reserve_preparations(planner, main, *, defer_later_sides=False):
    """递归预留最高星路径及补缺所用的临时主卡，避免6星被截走做7星。

    Args:
        planner: 已载入本次真实卡片和资源的B调度器；所有已选好卡均可承担制备。
        main: 当前最高星的合规主卡。
        defer_later_sides: 常规预留确实无法推进时，优先给前置制备分配实物，
            而不是锁死稍后才用的副卡；只允许执行明确补缺且无需制卡的步骤。

    Returns:
        PreparationReservations: 已分配实物、依赖顺序、培养终点及尚缺星级。
            未找到实物主卡的缺口留给有界制卡规划，不创建虚拟卡片位置。
    """
    occupied, tasks, missing, required, unassigned = set(), [], set(), set(), []

    def visit(value, target):
        """先留本层副卡，再给缺口分配更低星主卡；同一实物只归一个任务。"""
        planner.check_control()
        position = value.row, value.column
        before = occupied.copy()
        occupied.add(position)
        required.add(value.card.star)
        subs = [star for star in planner.stage_subs(value.card.star, occupied) if star is not None]
        selected = [value]
        complete = True

        def supply(star):
            """从全部已选好卡挑临时主卡，不培养中差卡，且不能超过缺口星级。"""
            missing.add(star)
            qualities = side_qualities(planner.plan, value.card.star, star)
            if not star or "good" not in qualities:
                unassigned.append((star, tuple(qualities)))
                return
            candidates = [card for card in planner._mains(reserved=frozenset(occupied)) if card.card.star < star]
            if candidates:
                visit(candidates[0], star)
            else:
                unassigned.append((star, tuple(qualities)))

        if defer_later_sides:
            # 例如8、7、6、6满仓：缺第二张8，可让7先用一张6做8，释放一格再补6。
            # 不会把已凑齐的两张8继续扩张；改变的是分配次序，不是放宽用卡规则。
            for star in subs:
                required.add(star)
                side = planner._side(star, side_qualities(planner.plan, value.card.star, star), occupied)
                if side is None:
                    complete = False
                    supply(star)
                else:
                    selected.append(side)
                    occupied.add((side.row, side.column))
        else:
            absent = []
            for star in subs:
                required.add(star)
                side = planner._side(star, side_qualities(planner.plan, value.card.star, star), occupied)
                if side is None:
                    absent.append(star)
                    complete = False
                else:
                    selected.append(side)
                    occupied.add((side.row, side.column))
            for star in absent:
                supply(star)
        tasks.append(PreparationTask(value, target, tuple(selected) if complete else None,
                                     frozenset(occupied - before)))

    visit(main, main.card.star + 1)
    return PreparationReservations(tuple(tasks), frozenset(occupied), frozenset(missing),
                                   frozenset(required - missing), tuple(unassigned))
