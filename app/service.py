"""业务服务层：布卷录入、排单发单、补报疵段、交回回报与状态对账。

所有写操作在调用方传入的同一个 sqlite3 连接/事务内完成；
FastAPI 的 ``get_conn`` 依赖在请求成功后 commit、异常时 rollback。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any

from app.layout import (
    Placement,
    intervals_overlap,
    layout_with_period,
)
from app.schemas import DefectCreate, ReportIn, RollCreate


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def add_event(conn: sqlite3.Connection, roll_id: int, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO event (roll_id, kind, detail_json) VALUES (?, ?, ?)",
        (roll_id, kind, json.dumps(detail, ensure_ascii=False)),
    )


def fingerprint_report(body: ReportIn) -> str:
    """原样重报指纹：规范化后的请求体哈希（含幂等键与备注）。"""
    canonical = json.dumps(
        body.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def get_roll_row(conn: sqlite3.Connection, roll_ref: str | int) -> sqlite3.Row:
    """按整数 id 或布卷编号定位布卷。"""
    if isinstance(roll_ref, int) or (isinstance(roll_ref, str) and roll_ref.isdigit()):
        row = conn.execute("SELECT * FROM roll WHERE id = ?", (int(roll_ref),)).fetchone()
        if row is not None:
            return row
    row = conn.execute("SELECT * FROM roll WHERE code = ?", (str(roll_ref),)).fetchone()
    if row is None:
        raise ApiError(404, "roll_not_found", f"找不到布卷：{roll_ref}")
    return row


def get_order_row(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cutting_order WHERE order_no = ?", (order_no,)).fetchone()
    if row is None:
        raise ApiError(404, "order_not_found", f"找不到裁单：{order_no}")
    return row


def defects_of(conn: sqlite3.Connection, roll_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM defect WHERE roll_id = ? ORDER BY start_mm, id", (roll_id,)
    ).fetchall()


def defects_overlapping_span(
    conn: sqlite3.Connection, roll_id: int, span_start: int, span_end: int
) -> list[sqlite3.Row]:
    """只取与实裁跨度 ``[span_start, span_end)`` 半开相交的疵段。

    交回报“裁下了前 k 片”时，只需按这 k 片的裁位查疵：

    * 卷头前已入账前缀里的疵段（``end_mm <= span_start``）不扫描；
    * 未裁片与卷尾方向的疵段（``start_mm >= span_end``）不扫描；
    * 两侧严格不等号即半开区间语义，端点相接（``end == span_start`` 或
      ``start == span_end``）不算命中。

    命中走 ``idx_defect_roll_span`` 索引，不把整卷疵账搬进 Python。
    返回顺序与 :func:`defects_of` 一致（``start_mm, id``），保证回包
    ``overlapping_defects`` 的明细顺序不变。
    """
    return conn.execute(
        "SELECT * FROM defect "
        "WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
        "ORDER BY start_mm, id",
        (roll_id, span_end, span_start),
    ).fetchall()


def defect_intervals(rows: list[sqlite3.Row]) -> list[tuple[int, int]]:
    return [(d["start_mm"], d["end_mm"]) for d in rows]


def patches_of(conn: sqlite3.Connection, roll_id: int, status: str | None = None) -> list[sqlite3.Row]:
    if status:
        return conn.execute(
            "SELECT * FROM patch WHERE roll_id = ? AND status = ? ORDER BY input_seq, id",
            (roll_id, status),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM patch WHERE roll_id = ? ORDER BY input_seq, id", (roll_id,)
    ).fetchall()


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def defect_dict(d: sqlite3.Row) -> dict:
    return {
        "id": d["id"],
        "roll_id": d["roll_id"],
        "start_mm": d["start_mm"],
        "end_mm": d["end_mm"],
        "length_mm": d["end_mm"] - d["start_mm"],
        "note": d["note"],
        "created_at": d["created_at"],
    }


def patch_dict(p: sqlite3.Row) -> dict:
    return {
        "id": p["id"],
        "roll_id": p["roll_id"],
        "code": p["code"],
        "input_seq": p["input_seq"],
        "length_mm": p["length_mm"],
        "phase_mm": p["phase_mm"],
        "status": p["status"],  # pending=仍缺片；done=已成功裁回且未被新疵段判废
        "done_line_id": p["done_line_id"],
        "done_at": p["done_at"],
    }


def line_dict(line: sqlite3.Row) -> dict:
    return {
        "id": line["id"],
        "seq": line["seq"],
        "patch_id": line["patch_id"],
        "patch_code": line["patch_code"],
        "length_mm": line["length_mm"],
        "phase_mm": line["phase_mm"],
        "cut_start_mm": line["cut_start_mm"],
        "cut_end_mm": line["cut_end_mm"],
        "cut_position": f"{line['cut_start_mm']}..{line['cut_end_mm']}",
        "reported": bool(line["reported"]),
        "cut_status": line["cut_status"],
        "spoil_defect_id": line["spoil_defect_id"],
    }


def order_dict(conn: sqlite3.Connection, o: sqlite3.Row, *, with_lines: bool = True) -> dict:
    roll = conn.execute("SELECT code FROM roll WHERE id = ?", (o["roll_id"],)).fetchone()
    data: dict[str, Any] = {
        "id": o["id"],
        "order_no": o["order_no"],
        "roll_id": o["roll_id"],
        "roll_code": roll["code"] if roll else None,
        "status": o["status"],  # open=未交回；returned=已交回
        "plan_head_mm": o["plan_head_mm"],
        "created_at": o["created_at"],
        "returned_at": o["returned_at"],
        "last_report_id": o["last_report_id"],
    }
    if with_lines:
        lines = conn.execute(
            "SELECT * FROM order_line WHERE order_id = ? ORDER BY seq", (o["id"],)
        ).fetchall()
        data["line_count"] = len(lines)
        data["lines"] = [line_dict(x) for x in lines]
    return data


def roll_summary(conn: sqlite3.Connection, r: sqlite3.Row) -> dict:
    open_order = conn.execute(
        "SELECT order_no FROM cutting_order WHERE roll_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
        (r["id"],),
    ).fetchone()
    pending = conn.execute(
        "SELECT COUNT(*) AS c FROM patch WHERE roll_id = ? AND status = 'pending'", (r["id"],)
    ).fetchone()["c"]
    done = conn.execute(
        "SELECT COUNT(*) AS c FROM patch WHERE roll_id = ? AND status = 'done'", (r["id"],)
    ).fetchone()["c"]
    defect_count = conn.execute(
        "SELECT COUNT(*) AS c FROM defect WHERE roll_id = ?", (r["id"],)
    ).fetchone()["c"]
    order_count = conn.execute(
        "SELECT COUNT(*) AS c FROM cutting_order WHERE roll_id = ?", (r["id"],)
    ).fetchone()["c"]
    return {
        "id": r["id"],
        "code": r["code"],
        "length_mm": r["length_mm"],
        "period_mm": r["period_mm"],
        "head_mm": r["head_mm"],
        "remaining_length_mm": r["length_mm"] - r["head_mm"],
        "defect_count": defect_count,
        "patch_total": pending + done,
        "patch_pending": pending,
        "patch_done": done,
        "order_count": order_count,
        "open_order_no": open_order["order_no"] if open_order else None,
        "created_at": r["created_at"],
    }


def roll_detail(conn: sqlite3.Connection, roll_ref: str | int) -> dict:
    r = get_roll_row(conn, roll_ref)
    defects = [defect_dict(d) for d in defects_of(conn, r["id"])]
    patches = [patch_dict(p) for p in patches_of(conn, r["id"])]
    orders = [
        order_dict(conn, o, with_lines=False)
        for o in conn.execute(
            "SELECT * FROM cutting_order WHERE roll_id = ? ORDER BY id", (r["id"],)
        ).fetchall()
    ]
    open_row = conn.execute(
        "SELECT * FROM cutting_order WHERE roll_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
        (r["id"],),
    ).fetchone()
    return {
        **roll_summary(conn, r),
        "defects": defects,
        "patches": patches,
        "orders": orders,
        "open_order": order_dict(conn, open_row) if open_row else None,
        "geometry_convention": (
            "坐标为距卷头的整数毫米，区间半开 [start,end)；"
            "裁切起点满足 cut_start_mm mod period_mm == phase_mm；"
            "新排单仅使用 head_mm 之后的布段。"
        ),
    }


# ---------------------------------------------------------------------------
# 录入布卷
# ---------------------------------------------------------------------------

def create_roll(conn: sqlite3.Connection, body: RollCreate) -> dict:
    code = body.code
    if code is None:
        code = "ROLL-" + datetime.now().strftime("%m%d") + "-" + _short_uid()
    exists = conn.execute("SELECT 1 FROM roll WHERE code = ?", (code,)).fetchone()
    if exists:
        raise ApiError(409, "roll_code_exists", f"布卷编号已存在：{code}")

    cur = conn.execute(
        "INSERT INTO roll (code, length_mm, period_mm, head_mm) VALUES (?, ?, ?, ?)",
        (code, body.length_mm, body.period_mm, body.head_mm),
    )
    roll_id = cur.lastrowid

    for d in body.defects:
        conn.execute(
            "INSERT INTO defect (roll_id, start_mm, end_mm, note) VALUES (?, ?, ?, ?)",
            (roll_id, d.start_mm, d.end_mm, d.note),
        )
    for seq, p in enumerate(body.patches):
        conn.execute(
            "INSERT INTO patch (roll_id, code, input_seq, length_mm, phase_mm) "
            "VALUES (?, ?, ?, ?, ?)",
            (roll_id, p.code, seq, p.length_mm, p.phase_mm),
        )

    add_event(
        conn,
        roll_id,
        "roll_created",
        {
            "code": code,
            "length_mm": body.length_mm,
            "period_mm": body.period_mm,
            "head_mm": body.head_mm,
            "defect_count": len(body.defects),
            "patch_count": len(body.patches),
        },
    )
    return roll_detail(conn, roll_id)


def _short_uid() -> str:
    import uuid

    return uuid.uuid4().hex[:8].upper()


# ---------------------------------------------------------------------------
# 补报疵段 + 对账
# ---------------------------------------------------------------------------

def add_defect(conn: sqlite3.Connection, roll_ref: str | int, body: DefectCreate) -> dict:
    r = get_roll_row(conn, roll_ref)
    if body.end_mm > r["length_mm"]:
        raise ApiError(
            422,
            "defect_out_of_roll",
            f"疵段 [{body.start_mm},{body.end_mm}) 超出布卷长度 {r['length_mm']}",
        )

    cur = conn.execute(
        "INSERT INTO defect (roll_id, start_mm, end_mm, note) VALUES (?, ?, ?, ?)",
        (r["id"], body.start_mm, body.end_mm, body.note),
    )
    defect_id = cur.lastrowid
    new_interval = (body.start_mm, body.end_mm)

    # 对账 1：新疵段若覆盖“已交回且当时判合格”的裁片，该已裁片仍算缺片，
    # 把对应缺片状态回退为 pending（保留裁片/裁单历史与已推进的卷头）。
    reverted: list[dict] = []
    cut_ok_lines = conn.execute(
        """
        SELECT ol.*, p.code AS patch_code, p.status AS patch_status, o.order_no
        FROM order_line ol
        JOIN cutting_order o ON o.id = ol.order_id
        JOIN patch p ON p.id = ol.patch_id
        WHERE o.roll_id = ? AND ol.cut_status = 'cut_ok'
        """,
        (r["id"],),
    ).fetchall()
    for line in cut_ok_lines:
        if intervals_overlap((line["cut_start_mm"], line["cut_end_mm"]), new_interval):
            conn.execute(
                "UPDATE order_line SET cut_status = 'spoiled', spoil_defect_id = ? WHERE id = ?",
                (defect_id, line["id"]),
            )
            conn.execute(
                "UPDATE patch SET status = 'pending', done_line_id = NULL, done_at = NULL WHERE id = ?",
                (line["patch_id"],),
            )
            reverted.append(
                {
                    "patch_code": line["patch_code"],
                    "order_no": line["order_no"],
                    "line_seq": line["seq"],
                    "cut_start_mm": line["cut_start_mm"],
                    "cut_end_mm": line["cut_end_mm"],
                    "reason": "new_defect_overlaps_returned_cut_piece",
                }
            )

    # 对账 2：当前未交回单的计划裁片若被新疵段覆盖，给出风险提示
    # （裁工离线裁完交回时会按最新疵段判定）。
    at_risk: list[dict] = []
    open_lines = conn.execute(
        """
        SELECT ol.*, o.order_no
        FROM order_line ol
        JOIN cutting_order o ON o.id = ol.order_id
        WHERE o.roll_id = ? AND o.status = 'open'
        """,
        (r["id"],),
    ).fetchall()
    for line in open_lines:
        if intervals_overlap((line["cut_start_mm"], line["cut_end_mm"]), new_interval):
            at_risk.append(
                {
                    "order_no": line["order_no"],
                    "line_seq": line["seq"],
                    "patch_code": line["patch_code"],
                    "cut_start_mm": line["cut_start_mm"],
                    "cut_end_mm": line["cut_end_mm"],
                }
            )

    accounted_prefix_end = r["head_mm"]
    overlaps_accounted = new_interval[0] < accounted_prefix_end and new_interval[1] > 0

    add_event(
        conn,
        r["id"],
        "defect_reported",
        {
            "defect_id": defect_id,
            "start_mm": body.start_mm,
            "end_mm": body.end_mm,
            "reverted_patches": [x["patch_code"] for x in reverted],
            "open_lines_at_risk": [x["patch_code"] for x in at_risk],
        },
    )

    return {
        "defect": defect_dict(conn.execute("SELECT * FROM defect WHERE id = ?", (defect_id,)).fetchone()),
        "roll_code": r["code"],
        "head_mm": r["head_mm"],
        "overlaps_accounted_prefix": overlaps_accounted,
        "accounted_prefix_mm": [0, r["head_mm"]],
        "reverted_patches": reverted,
        "open_order_lines_at_risk": at_risk,
        "message": (
            "疵段已登记。覆盖已交回裁片的，对应缺片已重新计为待补；"
            "覆盖未交回单计划位的，将在交回回报时按疵段判废。"
        ),
    }


# ---------------------------------------------------------------------------
# 排单 / 发单
# ---------------------------------------------------------------------------

def issue_order(conn: sqlite3.Connection, roll_ref: str | int, patch_codes: list[str] | None) -> dict:
    r = get_roll_row(conn, roll_ref)

    open_order = conn.execute(
        "SELECT * FROM cutting_order WHERE roll_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
        (r["id"],),
    ).fetchone()
    if open_order is not None:
        raise ApiError(
            409,
            "open_order_exists",
            "同卷只允许保留一张未交回的裁单，请先凭单号交回或查看该单",
            details={"open_order_no": open_order["order_no"], "order": order_dict(conn, open_order)},
        )

    if patch_codes is not None:
        wanted = list(dict.fromkeys(patch_codes))  # 去重保序
        if not wanted:
            raise ApiError(422, "empty_patch_selection", "patch_codes 不能为空")
        placeholders = ",".join("?" for _ in wanted)
        rows = conn.execute(
            f"SELECT * FROM patch WHERE roll_id = ? AND code IN ({placeholders})",
            (r["id"], *wanted),
        ).fetchall()
        by_code = {p["code"]: p for p in rows}
        missing = [c for c in wanted if c not in by_code]
        if missing:
            raise ApiError(404, "patch_not_found", f"缺片编号不存在：{missing}")
        not_pending = [c for c in wanted if by_code[c]["status"] != "pending"]
        if not_pending:
            raise ApiError(
                409,
                "patch_not_pending",
                f"以下缺片已完成，无需补裁：{not_pending}",
                details={"patches": [patch_dict(by_code[c]) for c in not_pending]},
            )
        target_patches = [by_code[c] for c in wanted]
    else:
        target_patches = patches_of(conn, r["id"], status="pending")
        if not target_patches:
            raise ApiError(400, "no_pending_patches", "该卷没有待补缺片，无需发单")

    defects = defect_intervals(defects_of(conn, r["id"]))
    patch_inputs = [
        {"id": p["id"], "code": p["code"], "length_mm": p["length_mm"], "phase_mm": p["phase_mm"]}
        for p in target_patches
    ]

    placements, diag = layout_with_period(
        patch_inputs,
        period_mm=r["period_mm"],
        defects=defects,
        roll_length_mm=r["length_mm"],
        head_mm=r["head_mm"],
    )
    if placements is None:
        add_event(
            conn,
            r["id"],
            "order_layout_failed",
            {"patch_codes": [p["code"] for p in target_patches], "diagnostics": diag},
        )
        # 失败审计需要在异常回滚之外保留：此时本请求尚无其他写操作，
        # 先提交事件，再抛 422（依赖的 rollback 对已提交事务为空操作）。
        conn.commit()
        raise ApiError(
            422,
            "layout_unalignable",
            "按相位对齐、互不重叠并避开疵段的约束无法排齐，未发单；已有裁片进度保留",
            details={"diagnostics": diag, "roll": roll_summary(conn, r)},
        )

    order_seq = conn.execute(
        "SELECT COUNT(*) AS c FROM cutting_order WHERE roll_id = ?", (r["id"],)
    ).fetchone()["c"]
    order_no = f"CD-{datetime.now().strftime('%Y%m%d')}-R{r['id']:03d}-{order_seq + 1:02d}"
    cur = conn.execute(
        "INSERT INTO cutting_order (order_no, roll_id, status, plan_head_mm) VALUES (?, ?, 'open', ?)",
        (order_no, r["id"], r["head_mm"]),
    )
    order_id = cur.lastrowid

    for seq, pl in enumerate(placements, start=1):
        conn.execute(
            """
            INSERT INTO order_line
                (order_id, seq, patch_id, patch_code, length_mm, phase_mm,
                 cut_start_mm, cut_end_mm)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                seq,
                pl.patch_id,
                pl.patch_code,
                pl.length_mm,
                pl.phase_mm,
                pl.start_mm,
                pl.end_mm,
            ),
        )

    add_event(
        conn,
        r["id"],
        "order_issued",
        {
            "order_no": order_no,
            "plan_head_mm": r["head_mm"],
            "lines": [
                {"seq": seq, "patch_code": pl.patch_code,
                 "cut_start_mm": pl.start_mm, "cut_end_mm": pl.end_mm}
                for seq, pl in enumerate(placements, start=1)
            ],
        },
    )

    order = get_order_row(conn, order_no)
    result = order_dict(conn, order)
    result["message"] = (
        "排齐成功并已发单：裁工可凭 order_no 一次领取全部片，"
        "按 lines[].seq 从卷头方向依序到 cut_start_mm 处通幅下刀。"
    )
    return result


# ---------------------------------------------------------------------------
# 交回回报
# ---------------------------------------------------------------------------

def _still_missing(conn: sqlite3.Connection, roll_id: int) -> list[dict]:
    out: list[dict] = []
    for p in patches_of(conn, roll_id, status="pending"):
        out.append(patch_dict(p))
    return out


def submit_report(
    conn: sqlite3.Connection, order_no: str, body: ReportIn
) -> tuple[dict, bool]:
    """处理交回回报。返回 (响应体, 是否为重放)。

    幂等：
      * 带 idempotency_key 且该键已有回报 → 直接返回首次响应快照；
      * 不带键（或键未命中）但该单已有回报且请求指纹一致 → 原样重放；
      * 同一单已有不同回报 → 409。
    """
    order = get_order_row(conn, order_no)
    order_id = order["id"]
    fp = fingerprint_report(body)

    if body.idempotency_key:
        by_key = conn.execute(
            "SELECT * FROM cut_report WHERE idempotency_key = ?", (body.idempotency_key,)
        ).fetchone()
        if by_key is not None:
            if by_key["order_id"] != order_id:
                raise ApiError(
                    409,
                    "idempotency_key_conflict",
                    "该 idempotency_key 已用于其他裁单的回报",
                )
            return json.loads(by_key["response_json"]), True

    existing = conn.execute(
        "SELECT * FROM cut_report WHERE order_id = ?", (order_id,)
    ).fetchone()
    if existing is not None:
        if existing["payload_fingerprint"] == fp:
            return json.loads(existing["response_json"]), True
        raise ApiError(
            409,
            "order_already_returned",
            "该裁单已交回；相同内容重报返回原结果，不同的裁片数量请发新单",
            details={"original_response": json.loads(existing["response_json"])},
        )

    lines = conn.execute(
        "SELECT * FROM order_line WHERE order_id = ? ORDER BY seq", (order_id,)
    ).fetchall()
    n = len(lines)
    k = body.cut_count
    if k > n:
        raise ApiError(
            422,
            "cut_count_exceeds_lines",
            f"cut_count={k} 超过本单片数 {n}（只能报裁下了前几片）",
            details={"line_count": n},
        )

    roll = get_roll_row(conn, order["roll_id"])
    head_before = roll["head_mm"]
    # 只按实裁片的裁位查疵：
    #   k=0（报零片）完全不查疵；
    #   k>0 时仅取与前 k 片整体跨度 [第一片起点, 第 k 片末端) 半开相交的疵段。
    # 卷头前缀、未裁片与卷尾上的无关疵段不会被扫描；发单后、本请求发出前
    # 已入账的新疵同样在该范围内参与判废。
    if k > 0:
        span_start = lines[0]["cut_start_mm"]
        span_end = lines[k - 1]["cut_end_mm"]
        defects = defects_overlapping_span(conn, roll["id"], span_start, span_end)
    else:
        defects = []

    cut_results: list[dict] = []
    spoiled_codes: list[str] = []
    produced_codes: list[str] = []

    for line in lines:
        if line["seq"] > k:
            cut_results.append(
                {
                    "seq": line["seq"],
                    "patch_code": line["patch_code"],
                    "cut_start_mm": line["cut_start_mm"],
                    "cut_end_mm": line["cut_end_mm"],
                    "reported_cut": False,
                    "cut_status": "not_reported",
                    "overlapping_defects": [],
                }
            )
            continue

        overlaps = [
            defect_dict(d)
            for d in defects
            if intervals_overlap(
                (line["cut_start_mm"], line["cut_end_mm"]), (d["start_mm"], d["end_mm"])
            )
        ]
        if overlaps:
            # 裁了，但命中（含发单后新报的）疵段 → 已裁片仍算缺片
            conn.execute(
                "UPDATE order_line SET reported = 1, cut_status = 'spoiled', "
                "spoil_defect_id = ? WHERE id = ?",
                (overlaps[0]["id"], line["id"]),
            )
            conn.execute(
                "UPDATE patch SET status = 'pending' WHERE id = ?", (line["patch_id"],)
            )
            spoiled_codes.append(line["patch_code"])
            cut_results.append(
                {
                    "seq": line["seq"],
                    "patch_code": line["patch_code"],
                    "cut_start_mm": line["cut_start_mm"],
                    "cut_end_mm": line["cut_end_mm"],
                    "reported_cut": True,
                    "cut_status": "spoiled",
                    "overlapping_defects": overlaps,
                }
            )
        else:
            conn.execute(
                "UPDATE order_line SET reported = 1, cut_status = 'cut_ok' WHERE id = ?",
                (line["id"],),
            )
            conn.execute(
                "UPDATE patch SET status = 'done', done_line_id = ?, done_at = ? WHERE id = ?",
                (line["id"], now_str(), line["patch_id"]),
            )
            produced_codes.append(line["patch_code"])
            cut_results.append(
                {
                    "seq": line["seq"],
                    "patch_code": line["patch_code"],
                    "cut_start_mm": line["cut_start_mm"],
                    "cut_end_mm": line["cut_end_mm"],
                    "reported_cut": True,
                    "cut_status": "cut_ok",
                    "overlapping_defects": [],
                }
            )

    # 卷头推进到最后一片（本次所报前 k 片的最后一片，即 seq=k）的末端；
    # k=0 不推进。
    head_after = head_before
    advanced_mm = 0
    advanced_to_seq: int | None = None
    if k > 0:
        last_cut_line = lines[k - 1]
        head_after = last_cut_line["cut_end_mm"]
        advanced_mm = head_after - head_before
        advanced_to_seq = k
        conn.execute("UPDATE roll SET head_mm = ? WHERE id = ?", (head_after, roll["id"]))

    conn.execute(
        "UPDATE cutting_order SET status = 'returned', returned_at = ? WHERE id = ?",
        (now_str(), order_id),
    )

    missing_patches = _still_missing(conn, roll["id"])
    # 给每个仍缺片标注原因（行对象是更新前快照，状态以本次处理结果为准）
    status_by_code = {c["patch_code"]: c["cut_status"] for c in cut_results}
    seq_by_code = {c["patch_code"]: c["seq"] for c in cut_results}
    line_by_patch = {ln["patch_id"]: ln for ln in lines}
    missing_view: list[dict] = []
    for p in missing_patches:
        reason = "pending"
        related = None
        ln = line_by_patch.get(p["id"])
        if ln is not None:
            related = {
                "order_no": order_no,
                "seq": ln["seq"],
                "cut_start_mm": ln["cut_start_mm"],
                "cut_end_mm": ln["cut_end_mm"],
                "line_cut_status": status_by_code.get(p["code"], ln["cut_status"]),
            }
            if status_by_code.get(p["code"]) == "spoiled":
                reason = "cut_but_hit_defect"
            elif seq_by_code.get(p["code"], 0) > k:
                reason = "not_cut_in_this_report"
        missing_view.append({**p, "reason": reason, "related_line": related})

    response = {
        "order_no": order_no,
        "order_status": "returned",
        "report": {
            "cut_count": k,
            "note": body.note,
            "received_at": now_str(),
        },
        "roll": {
            "roll_id": roll["id"],
            "roll_code": roll["code"],
            "length_mm": roll["length_mm"],
            "period_mm": roll["period_mm"],
            "head_mm_before": head_before,
            "head_mm_after": head_after,
            "advanced": k > 0 and advanced_mm > 0,
            "advance_mm": advanced_mm,
            "advanced_to_line_seq": advanced_to_seq,
        },
        "cut_results": cut_results,
        "produced_patch_codes": produced_codes,
        "spoiled_patch_codes": spoiled_codes,
        "still_missing": missing_view,
        "still_missing_codes": [p["code"] for p in missing_view],
        "next_step": (
            "本单已交回。同卷已无未交回单，可对 still_missing 中的片调用 "
            "POST /api/rolls/{roll_ref}/orders 从新卷头之后重新排单；"
            "若排不齐，已完成裁片与卷头进度仍保留。"
        ),
    }

    cur = conn.execute(
        """
        INSERT INTO cut_report (order_id, idempotency_key, cut_count,
                                 payload_fingerprint, response_json, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            body.idempotency_key,
            k,
            fp,
            json.dumps(response, ensure_ascii=False),
            body.note,
        ),
    )
    report_id = cur.lastrowid
    conn.execute("UPDATE cutting_order SET last_report_id = ? WHERE id = ?", (report_id, order_id))

    add_event(
        conn,
        roll["id"],
        "report_returned",
        {
            "order_no": order_no,
            "report_id": report_id,
            "cut_count": k,
            "head_before": head_before,
            "head_after": head_after,
            "produced": produced_codes,
            "spoiled": spoiled_codes,
            "still_missing": [p["code"] for p in missing_view],
            "idempotency_key": body.idempotency_key,
        },
    )
    return response, False


# ---------------------------------------------------------------------------
# 事件流
# ---------------------------------------------------------------------------

def list_events(conn: sqlite3.Connection, roll_ref: str | int, limit: int = 100) -> dict:
    r = get_roll_row(conn, roll_ref)
    rows = conn.execute(
        "SELECT * FROM event WHERE roll_id = ? ORDER BY id DESC LIMIT ?", (r["id"], limit)
    ).fetchall()
    events = []
    for e in rows:
        try:
            detail = json.loads(e["detail_json"])
        except json.JSONDecodeError:
            detail = {"raw": e["detail_json"]}
        events.append(
            {"id": e["id"], "kind": e["kind"], "detail": detail, "created_at": e["created_at"]}
        )
    return {"roll_code": r["code"], "events": events}
