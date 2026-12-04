"""条纹幕布补裁的一维排程核心。

坐标约定（全部为整数毫米，沿布卷从卷头 0 向卷尾递增）：

* 花纹周期 ``period_mm = P``，卷头坐标 0 处花纹相位为 0，因此坐标 ``x`` 处的
  花纹相位为 ``x mod P``。
* 一片缺片要求“起边在花纹周期内的位置”为 ``phase_mm = s``（``0 <= s < P``），
  即裁切起点必须满足 ``cut_start_mm mod P == s``，这样补片缝回后条纹与原花纹对齐。
* 布段区间统一采用半开区间 ``[start, end)``：长度 = ``end - start``；
  两个区间在端点相接不算重叠。疵段、裁片均用同一约定。
* 卷头位置 ``head_mm`` 是已交回报推进到的裁切前沿；新排单只使用 ``[head_mm, L)``。

排程约束：

1. 每片裁片起点落在自身相位的等差序列上；
2. 裁片完全位于 ``[head_mm, length_mm]`` 内；
3. 裁片区间与任何疵段不相交；
4. 各裁片两两不重叠。

求解思路：按裁切位置从左到右放置。对任意给定的放置顺序（置换），每片都取
“满足相位/避疵/边界的最早起点”是占优的——起点越早，末端越早，留给后续片的
空间越大。因此只需在“下一片放谁”的置换树上做带回溯的 DFS，并对失败状态
``(剩余片集合, 当前游标)`` 做记忆化。缺片最多 10 片，搜索空间足够。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

# 区间类型：(start_mm, end_mm)，半开
Interval = tuple[int, int]


@dataclass(frozen=True)
class PatchReq:
    """一片待补缺片的排程输入。"""

    id: int | str
    code: str
    length_mm: int
    phase_mm: int


@dataclass(frozen=True)
class Placement:
    """排好的一片裁切位置。"""

    patch_id: int | str
    patch_code: str
    length_mm: int
    phase_mm: int
    start_mm: int
    end_mm: int

    @property
    def interval(self) -> Interval:
        return (self.start_mm, self.end_mm)


def intervals_overlap(a: Interval, b: Interval) -> bool:
    """半开区间是否相交（端点相接返回 False）。"""
    return a[0] < b[1] and b[0] < a[1]


def merge_overlapping(intervals: Iterable[Interval]) -> list[Interval]:
    """合并真正相交的区间；端点相接的区间保持分开（半开语义）。"""
    ordered = sorted((int(s), int(e)) for s, e in intervals if e > s)
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start >= merged[-1][1]:
            # start == cur_end 只是端点相接，不合并
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(s, e) for s, e in merged]


def first_phase_at_or_after(phase: int, period: int, cursor: int) -> int:
    """返回 >= cursor 的最小整数 x，使 x mod period == phase。

    约定 0 <= phase < period。
    """
    # ceil((cursor - phase) / period)，整数运算
    k = (cursor - phase + period - 1) // period
    if k < 0:
        k = 0
    return phase + k * period


def earliest_feasible_start(
    length_mm: int,
    phase_mm: int,
    period_mm: int,
    cursor: int,
    defects: Sequence[Interval],
    roll_length_mm: int,
) -> int | None:
    """在 cursor 之后找该片最早的、相位对齐且不碰疵段/边界的裁切起点。

    用“跳疵”代替逐相位枚举：若当前候选 x 被疵段 [d0, d1) 挡住，则所有位于
    ``(x, first_phase_at_or_after(phase, P, d1))`` 之间的同相位候选都与该疵段
    相交，可直接跳到 ``>= d1`` 的第一个相位点。
    """
    x = first_phase_at_or_after(phase_mm, period_mm, cursor)
    while x + length_mm <= roll_length_mm:
        blocking: Interval | None = None
        for defect in defects:
            if intervals_overlap((x, x + length_mm), defect):
                blocking = defect
                break
        if blocking is None:
            return x
        # 跳到该疵段末端之后的第一个相位候选
        x = first_phase_at_or_after(phase_mm, period_mm, blocking[1])
    return None


def _patch_from_any(p: PatchReq | dict) -> PatchReq:
    if isinstance(p, PatchReq):
        return p
    return PatchReq(
        id=p["id"],
        code=p.get("code", str(p["id"])),
        length_mm=int(p["length_mm"]),
        phase_mm=int(p["phase_mm"]),
    )


def layout_with_period(
    patches: Sequence[PatchReq | dict],
    period_mm: int,
    defects: Sequence[Interval],
    roll_length_mm: int,
    head_mm: int = 0,
) -> tuple[list[Placement] | None, dict]:
    """同 :func:`layout`，但显式传入花纹周期。"""
    reqs = [_patch_from_any(p) for p in patches]
    clean_defects = merge_overlapping(defects)
    diag: dict = {
        "roll_length_mm": roll_length_mm,
        "head_mm": head_mm,
        "period_mm": period_mm,
        "patch_count": len(reqs),
        "defect_count": len(clean_defects),
        "standalone_blocked": [],
    }

    if roll_length_mm <= 0 or period_mm <= 0:
        diag["reason"] = "布卷长度与花纹周期必须为正整数毫米"
        return None, diag
    if head_mm < 0 or head_mm > roll_length_mm:
        diag["reason"] = "卷头位置超出布卷范围"
        return None, diag
    for p in reqs:
        if p.length_mm <= 0:
            diag["reason"] = f"缺片 {p.code} 长度必须为正整数毫米"
            return None, diag
        if not (0 <= p.phase_mm < period_mm):
            diag["reason"] = f"缺片 {p.code} 起边相位必须在 [0, {period_mm - 1}] 内"
            return None, diag
        if head_mm + p.length_mm > roll_length_mm:
            # 从卷头前沿起，连一片都放不下（长度方向）
            diag["standalone_blocked"].append(
                {"patch_code": p.code, "reason": "从当前卷头起剩余长度不足整片"}
            )
        elif earliest_feasible_start(
            p.length_mm, p.phase_mm, period_mm, head_mm, clean_defects, roll_length_mm
        ) is None:
            diag["standalone_blocked"].append(
                {
                    "patch_code": p.code,
                    "reason": "在当前卷头之后找不到同时满足相位对齐且避开疵段的位置",
                }
            )

    if diag["standalone_blocked"]:
        diag["reason"] = "存在单片即无法排下的缺片，整体无法排齐"
        return None, diag

    n = len(reqs)
    full_mask = (1 << n) - 1
    failed: set[tuple[int, int]] = set()
    chosen: list[Placement] = []
    nodes = 0

    def dfs(remaining_mask: int, cursor: int) -> bool:
        nonlocal nodes
        nodes += 1
        if remaining_mask == 0:
            return True
        state_key = (remaining_mask, cursor)
        if state_key in failed:
            return False

        options: list[tuple[int, PatchReq, int]] = []
        for i, p in enumerate(reqs):
            if not (remaining_mask >> i) & 1:
                continue
            x = earliest_feasible_start(
                p.length_mm, p.phase_mm, period_mm, cursor, clean_defects, roll_length_mm
            )
            if x is None:
                failed.add(state_key)
                return False
            options.append((i, p, x))

        # 启发式：优先试“最早末端”的片（紧凑排法），同末端时先放长片。
        options.sort(key=lambda t: (t[2] + t[1].length_mm, -t[1].length_mm, t[1].code))

        for i, p, x in options:
            placement = Placement(
                patch_id=p.id,
                patch_code=p.code,
                length_mm=p.length_mm,
                phase_mm=p.phase_mm,
                start_mm=x,
                end_mm=x + p.length_mm,
            )
            chosen.append(placement)
            if dfs(remaining_mask ^ (1 << i), placement.end_mm):
                return True
            chosen.pop()

        failed.add(state_key)
        return False

    if dfs(full_mask, head_mm):
        placements = sorted(chosen, key=lambda pl: (pl.start_mm, pl.end_mm))
        diag["search_nodes"] = nodes
        return placements, diag

    diag["reason"] = (
        "所有缺片虽各自有相位对齐位，但互不重叠并避开疵段的组合不存在，无法排齐"
    )
    diag["search_nodes"] = nodes
    diag["failed_states"] = len(failed)
    return None, diag


def validate_placement(
    placement: Placement,
    period_mm: int,
    defects: Sequence[Interval],
    roll_length_mm: int,
    head_mm: int = 0,
    other_placements: Sequence[Placement] = (),
) -> list[str]:
    """供测试/自检使用：逐条校验一个排法是否满足全部约束，返回错误列表。"""
    errors: list[str] = []
    if placement.start_mm < head_mm:
        errors.append(f"{placement.patch_code}: 起点 {placement.start_mm} < 卷头 {head_mm}")
    if placement.end_mm > roll_length_mm:
        errors.append(f"{placement.patch_code}: 末端 {placement.end_mm} 超出卷长 {roll_length_mm}")
    if placement.start_mm % period_mm != placement.phase_mm:
        errors.append(
            f"{placement.patch_code}: 起点相位 {placement.start_mm % period_mm} "
            f"!= 要求 {placement.phase_mm}"
        )
    if placement.end_mm - placement.start_mm != placement.length_mm:
        errors.append(f"{placement.patch_code}: 长度不一致")
    for d in defects:
        if intervals_overlap(placement.interval, d):
            errors.append(
                f"{placement.patch_code}: 裁切区间 {placement.interval} 与疵段 {d} 相交"
            )
    for other in other_placements:
        if other.patch_id == placement.patch_id:
            continue
        if intervals_overlap(placement.interval, other.interval):
            errors.append(
                f"{placement.patch_code}: 与 {other.patch_code} 的区间 {other.interval} 重叠"
            )
    return errors
