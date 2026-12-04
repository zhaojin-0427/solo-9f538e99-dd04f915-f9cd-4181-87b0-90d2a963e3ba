"""排程求解器单元测试 + 小规模随机实例与暴力枚举对拍。"""

from __future__ import annotations

import itertools
import random

import pytest

from app.layout import (
    Placement,
    intervals_overlap,
    layout_with_period,
    validate_placement,
)


def P(code, length, phase, pid=None):
    return {"id": pid if pid is not None else code, "code": code,
            "length_mm": length, "phase_mm": phase}


def check_solution(placements, patches, period, defects, length, head):
    by_code = {p["code"]: p for p in patches}
    assert placements is not None
    all_errors = []
    for pl in placements:
        errs = validate_placement(
            pl, period, defects, length, head,
            other_placements=[q for q in placements if q.patch_id != pl.patch_id],
        )
        # 相位要求来自输入
        assert pl.phase_mm == by_code[pl.patch_code]["phase_mm"]
        assert pl.length_mm == by_code[pl.patch_code]["length_mm"]
        all_errors.extend(errs)
    assert all_errors == [], all_errors
    # 输出顺序按起点升序且序号隐含
    starts = [pl.start_mm for pl in placements]
    assert starts == sorted(starts)
    assert len({pl.patch_code for pl in placements}) == len(patches)


def brute_feasible(patches, period, defects, length, head=0):
    """枚举每片所有合法相位候选，判断是否存在互不重叠组合（小规模精确解）。"""
    candidate_lists = []
    for p in patches:
        cands = []
        x = p["phase_mm"]
        while x + p["length_mm"] <= length:
            if x >= head and not any(
                intervals_overlap((x, x + p["length_mm"]), d) for d in defects
            ):
                cands.append(x)
            x += period
        candidate_lists.append(cands)
    if any(not c for c in candidate_lists):
        return False
    for combo in itertools.product(*candidate_lists):
        intervals = [(x, x + p["length_mm"]) for x, p in zip(combo, patches)]
        ok = True
        for i in range(len(intervals)):
            for j in range(i + 1, len(intervals)):
                if intervals_overlap(intervals[i], intervals[j]):
                    ok = False
                    break
            if not ok:
                break
        if ok:
            return True
    return False


def test_phase_alignment_picks_required_phase():
    placements, diag = layout_with_period([P("A", 480, 120)], 240, [], 12000, 0)
    assert placements is not None
    assert placements[0].start_mm == 120
    assert placements[0].end_mm == 600
    check_solution(placements, [P("A", 480, 120)], 240, [], 12000, 0)


def test_touching_endpoint_is_not_overlap_and_half_open():
    # 裁片 [0,100) 与疵段 [100,200) 端点相接，允许
    placements, _ = layout_with_period([P("A", 100, 0)], 100, [(100, 200)], 1000, 0)
    assert placements is not None
    assert placements[0].start_mm == 0


def test_defect_forces_jump_to_next_phase_after_defect_end():
    # x=0 的 [0,100) 被疵段 [50,150) 挡住；跳到 >=150 的相位点 200
    placements, _ = layout_with_period([P("A", 100, 0)], 100, [(50, 150)], 1000, 0)
    assert placements is not None
    assert placements[0].start_mm == 200
    check_solution(placements, [P("A", 100, 0)], 100, [(50, 150)], 1000, 0)


def test_two_same_phase_pieces_pack_end_to_start():
    patches = [P("A", 150, 0), P("B", 100, 0)]
    placements, _ = layout_with_period(patches, 100, [], 1000, 0)
    assert placements is not None
    check_solution(placements, patches, 100, [], 1000, 0)
    by = {pl.patch_code: pl for pl in placements}
    # 短的 B 排在 [0,100)，长的 A 排在 [100,250)
    assert by["B"].start_mm == 0
    assert by["A"].start_mm == 100


def test_head_cursor_restricts_layout():
    # 卷头前沿 500；相位 s=0,P=100 的片最早起点应为 500
    placements, _ = layout_with_period([P("A", 100, 0)], 100, [], 1000, 500)
    assert placements is not None
    assert placements[0].start_mm == 500


def test_full_cover_defect_is_unalignable():
    placements, diag = layout_with_period([P("A", 100, 0)], 100, [(0, 1000)], 1000, 0)
    assert placements is None
    assert diag["standalone_blocked"]


def test_remaining_too_short_after_head_is_unalignable():
    placements, diag = layout_with_period([P("A", 100, 0)], 100, [], 1000, 950)
    assert placements is None
    assert any(b["patch_code"] == "A" for b in diag["standalone_blocked"])


@pytest.mark.parametrize("seed", range(120))
def test_random_small_instances_match_brute_force(seed):
    rng = random.Random(seed)
    period = rng.choice([8, 10, 12, 20])
    length = rng.choice([60, 90, 120, 150])
    head = rng.choice([0, 0, 0, rng.randint(0, 20)])
    n = rng.randint(1, 3)
    patches = []
    used_codes = set()
    for i in range(n):
        code = f"P{i}"
        used_codes.add(code)
        patches.append(
            P(code, rng.randint(5, 40), rng.randint(0, period - 1))
        )
    defects = []
    for _ in range(rng.randint(0, 3)):
        s = rng.randint(0, length - 1)
        e = min(length, s + rng.randint(1, 40))
        if e > s:
            defects.append((s, e))
    # 避免 head 本身超过 length
    head = min(head, length)

    placements, diag = layout_with_period(patches, period, defects, length, head)
    brute = brute_feasible(patches, period, defects, length, head)

    if brute:
        assert placements is not None, f"seed={seed} 求解器漏解: {diag}"
        check_solution(placements, patches, period, defects, length, head)
    else:
        assert placements is None, f"seed={seed} 求解器给出了不存在的排法: {placements}"


def test_ten_patches_performance_and_validity():
    # 上限 10 片、较大卷长，验证求解快速且合法
    patches = [P(f"CP-{i:02d}", 120 + i * 37, (i * 53) % 240) for i in range(10)]
    defects = [(1500, 1800), (6000, 6400), (9000, 9050)]
    placements, diag = layout_with_period(patches, 240, defects, 20000, 0)
    assert placements is not None, diag
    check_solution(placements, patches, 240, defects, 20000, 0)
    assert diag.get("search_nodes", 0) < 100000
