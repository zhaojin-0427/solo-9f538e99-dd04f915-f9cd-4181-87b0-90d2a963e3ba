"""启动时写入一份可直接在 /docs 演练的示范布卷（仅当库中没有任何布卷时）。"""

from __future__ import annotations

import sqlite3

from app.db import connect
from app.schemas import DefectIn, PatchIn, RollCreate
from app import service

DEMO_ROLL_CODE = "DEMO-STRIPE-01"


def demo_roll_payload() -> RollCreate:
    return RollCreate(
        code=DEMO_ROLL_CODE,
        length_mm=12000,          # 12 m 卷
        period_mm=240,            # 条纹周期 240 mm
        head_mm=0,
        defects=[
            DefectIn(start_mm=2400, end_mm=3000, note="横向脏污段 600mm"),
            DefectIn(start_mm=7200, end_mm=7680, note="织疵/断纬 480mm"),
        ],
        patches=[
            PatchIn(code="CP-01", length_mm=600, phase_mm=0),    # 起边对齐周期起点
            PatchIn(code="CP-02", length_mm=480, phase_mm=120),  # 对齐半周期条纹
            PatchIn(code="CP-03", length_mm=360, phase_mm=60),
            PatchIn(code="CP-04", length_mm=720, phase_mm=180),
            PatchIn(code="CP-05", length_mm=240, phase_mm=30),
            PatchIn(code="CP-06", length_mm=420, phase_mm=150),
        ],
    )


def ensure_seed(conn: sqlite3.Connection | None = None) -> bool:
    """确保示范卷存在。返回是否本次写入。"""
    own_conn = conn is None
    if own_conn:
        conn = connect()
    try:
        exists = conn.execute("SELECT 1 FROM roll WHERE code = ?", (DEMO_ROLL_CODE,)).fetchone()
        if exists:
            return False
        service.create_roll(conn, demo_roll_payload())
        if own_conn:
            conn.commit()
        return True
    finally:
        if own_conn:
            conn.close()
