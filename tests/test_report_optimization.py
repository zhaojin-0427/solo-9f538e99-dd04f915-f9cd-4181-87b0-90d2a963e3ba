"""裁单交回接口优化的专项测试。

覆盖要点：
* 报零片完全不查疵；部分交回只按实裁片裁位的跨度查疵
  （卷头前缀、未裁片/卷尾上的疵段不扫描）；
* 半开区间：端点相接不算命中；
* 同一疵段让多片判废时，每片明细都列出该段；
* 发单后、交回请求发出前入账的新疵参与判废；疵账增多前后的部分交回对比；
* 交回写入失败整体回滚、保留旧账，可凭原单再报；
* 用升级前建表的 SQLite 数据卷启动，老单可直接交回。
"""

from __future__ import annotations

import sqlite3

import pytest


def _roll_payload(code: str, *, length=12000, period=240, defects=None, patches=None):
    if patches is None:
        patches = [
            {"code": "CP-01", "length_mm": 600, "phase_mm": 0},
            {"code": "CP-02", "length_mm": 480, "phase_mm": 120},
            {"code": "CP-03", "length_mm": 360, "phase_mm": 60},
            {"code": "CP-04", "length_mm": 720, "phase_mm": 180},
        ]
    return {
        "code": code,
        "length_mm": length,
        "period_mm": period,
        "head_mm": 0,
        "defects": defects or [],
        "patches": patches,
    }


def _issue(client, code):
    r = client.post(f"/api/rolls/{code}/orders", json={})
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 查疵范围：只扫实裁片裁位
# ---------------------------------------------------------------------------

def test_zero_cut_report_never_queries_defect_table(client, monkeypatch):
    client.post("/api/rolls", json=_roll_payload("T-Q0"))
    order = _issue(client, "T-Q0")
    # 放几条卷头前/未裁片区域的疵段，证明零片回报根本不碰疵账
    client.post("/api/rolls/T-Q0/defects", json={"start_mm": 10, "end_mm": 20})
    client.post("/api/rolls/T-Q0/defects", json={"start_mm": 5000, "end_mm": 5100})

    from app import db as db_mod

    real_connect = db_mod.connect
    traced: list[str] = []

    def traced_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)
        c.set_trace_callback(lambda sql: traced.append(sql))
        return c

    monkeypatch.setattr(db_mod, "connect", traced_connect)

    r = client.post(
        f"/api/orders/{order['order_no']}/reports", json={"cut_count": 0}
    )
    assert r.status_code == 200, r.text
    # 只统计真正访问 defect 表的语句（排除 cutting_order 等名称子串干扰）
    defect_queries = [s for s in traced if " from defect" in s or "update defect" in s]
    assert defect_queries == [], traced
    # 零片回报：全部仍缺、卷头不动
    body = r.json()
    assert body["roll"]["head_mm_after"] == 0
    assert len(body["still_missing"]) == 4


def test_partial_report_queries_only_cut_span(client, monkeypatch):
    client.post("/api/rolls", json=_roll_payload("T-QSPAN"))
    order = _issue(client, "T-QSPAN")
    lines = order["lines"]
    k = 2
    span_start, span_end = lines[0]["cut_start_mm"], lines[k - 1]["cut_end_mm"]

    # ① 卷头前缀疵（end <= 第一片起点）与 ② 未裁片/卷尾疵（start >= 第 k 片末端）
    client.post("/api/rolls/T-QSPAN/defects",
                json={"start_mm": 0, "end_mm": span_start, "note": "卷头前已入账"})
    client.post("/api/rolls/T-QSPAN/defects",
                json={"start_mm": span_end, "end_mm": span_end + 100, "note": "未裁片区域"})

    from app import db as db_mod

    real_connect = db_mod.connect
    span_sql: list[str] = []

    def traced_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)

        def grab(sql):
            low = " ".join(sql.lower().split())
            if " from defect" in low:
                span_sql.append(low)

        c.set_trace_callback(grab)
        return c

    monkeypatch.setattr(db_mod, "connect", traced_connect)

    r = client.post(
        f"/api/orders/{order['order_no']}/reports", json={"cut_count": k}
    )
    assert r.status_code == 200, r.text

    # 交回对疵账只有一条带跨度谓词的查询，且不含全表扫描式无条件查询
    defect_sql = [s for s in span_sql if "select" in s]
    assert len(defect_sql) == 1, defect_sql
    assert "start_mm <" in defect_sql[0] and "end_mm >" in defect_sql[0]

    # 两个无关疵段都不命中：前两片全部合格
    body = r.json()
    assert body["produced_patch_codes"] == [lines[0]["patch_code"], lines[1]["patch_code"]]
    assert body["spoiled_patch_codes"] == []
    assert all(c["overlapping_defects"] == [] for c in body["cut_results"][:k])


def test_endpoint_touching_defects_are_not_hits(client):
    # 初始卷头 240 → 计划位 [240,840)；疵段与它在两端点相接（半开不算命中）
    payload = {
        "code": "T-TOUCH",
        "length_mm": 3000,
        "period_mm": 240,
        "head_mm": 240,
        "defects": [],
        "patches": [{"code": "ONLY", "length_mm": 600, "phase_mm": 0}],
    }
    client.post("/api/rolls", json=payload)
    order = _issue(client, "T-TOUCH")
    ln = order["lines"][0]
    s, e = ln["cut_start_mm"], ln["cut_end_mm"]
    assert (s, e) == (240, 840)

    # 左相接 [.., s)、右相接 [e, ..)：均不得判废
    client.post("/api/rolls/T-TOUCH/defects",
                json={"start_mm": s - 100, "end_mm": s, "note": "左端点相接"})
    client.post("/api/rolls/T-TOUCH/defects",
                json={"start_mm": e, "end_mm": e + 100, "note": "右端点相接"})
    r = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["produced_patch_codes"] == ["ONLY"]
    assert body["spoiled_patch_codes"] == []

    # 真正重叠（哪怕 1mm）必须判废 —— 用两片子重排，第一片合格、第二片压疵
    payload2 = _roll_payload(
        "T-TOUCH",
        length=3000,
        patches=[
            {"code": "A", "length_mm": 240, "phase_mm": 0},
            {"code": "B", "length_mm": 240, "phase_mm": 0},
        ],
    )
    payload2["head_mm"] = 240
    # 直接新建一卷更简单：原卷已无待补片
    payload2["code"] = "T-TOUCH2"
    client.post("/api/rolls", json=payload2)
    order2 = _issue(client, "T-TOUCH2")
    ln2 = order2["lines"][1]  # 第二片
    client.post(
        "/api/rolls/T-TOUCH2/defects",
        json={"start_mm": ln2["cut_end_mm"] - 1, "end_mm": ln2["cut_end_mm"] + 1,
              "note": "压第二片末端 1mm"},
    )
    r2 = client.post(f"/api/orders/{order2['order_no']}/reports", json={"cut_count": 2})
    assert r2.status_code == 200
    assert r2.json()["spoiled_patch_codes"] == ["B"]
    detail = r2.json()["cut_results"][1]["overlapping_defects"]
    assert len(detail) == 1 and detail[0]["end_mm"] - detail[0]["start_mm"] == 2


# ---------------------------------------------------------------------------
# 同一疵段命中多片：每片明细都列出
# ---------------------------------------------------------------------------

def test_same_defect_spoils_multiple_pieces_and_listed_each_time(client):
    # 三片相位相同、长度相同，排出来首尾相接；一个大疵段全覆盖
    patches = [
        {"code": f"P{i}", "length_mm": 300, "phase_mm": 0} for i in range(1, 4)
    ]
    client.post("/api/rolls", json=_roll_payload(
        "T-MULTI", length=4200, period=300, patches=patches))
    order = _issue(client, "T-MULTI")
    lines = order["lines"]
    assert [ln["cut_start_mm"] for ln in lines] == [0, 300, 600]

    # 发单后补报，覆盖全部三片
    dr = client.post("/api/rolls/T-MULTI/defects",
                     json={"start_mm": 0, "end_mm": 900, "note": "大范围织疵"})
    assert dr.status_code == 201
    defect_id = dr.json()["defect"]["id"]

    r = client.post(f"/api/orders/{order['order_no']}/reports",
                    json={"cut_count": 3})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["spoiled_patch_codes"] == ["P1", "P2", "P3"]
    # 每一片的明细都列出同一疵段
    for cut in body["cut_results"]:
        ids = [d["id"] for d in cut["overlapping_defects"]]
        assert ids == [defect_id], cut
        assert cut["cut_status"] == "spoiled"
    # 三片全部仍缺，卷头照常推进到最后一片末端
    assert set(body["still_missing_codes"]) == {"P1", "P2", "P3"}
    assert body["roll"]["head_mm_after"] == 900


def test_two_overlapping_defects_both_listed_on_same_piece(client):
    payload = _roll_payload(
        "T-TWO",
        patches=[{"code": "ONLY", "length_mm": 600, "phase_mm": 0}],
    )
    client.post("/api/rolls", json=payload)
    order = _issue(client, "T-TWO")
    ln = order["lines"][0]
    # 两个相交于同一片的疵段
    client.post("/api/rolls/T-TWO/defects",
                json={"start_mm": ln["cut_start_mm"], "end_mm": ln["cut_start_mm"] + 200})
    client.post("/api/rolls/T-TWO/defects",
                json={"start_mm": ln["cut_end_mm"] - 100, "end_mm": ln["cut_end_mm"]})
    r = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 1})
    assert r.status_code == 200
    detail = r.json()["cut_results"][0]["overlapping_defects"]
    assert len(detail) == 2  # 两个疵段都要列出，不只记第一个
    assert [d["start_mm"] for d in detail] == sorted(d["start_mm"] for d in detail)


# ---------------------------------------------------------------------------
# 发单后补疵：请求前入账的新疵参与判废；疵账增多前后的部分交回对比
# ---------------------------------------------------------------------------

def test_partial_reports_before_and_after_defect_ledger_grows(client):
    client.post("/api/rolls", json=_roll_payload("T-GROW"))
    order = _issue(client, "T-GROW")
    lines = order["lines"]

    # —— 第一次部分交回（前 2 片），疵账为空：全部合格 ——
    r1 = client.post(f"/api/orders/{order['order_no']}/reports",
                     json={"cut_count": 2, "idempotency_key": "grow-1"})
    assert r1.status_code == 200, r1.text
    first = r1.json()
    assert first["spoiled_patch_codes"] == []
    head_after_1 = lines[1]["cut_end_mm"]
    assert first["roll"]["head_mm_after"] == head_after_1

    # 对剩卷发新单；发单后、交回前补一条正好命中新单第一片的疵段
    order2 = _issue(client, "T-GROW")
    lines2 = order2["lines"]
    target = lines2[0]
    dr = client.post(
        "/api/rolls/T-GROW/defects",
        json={"start_mm": target["cut_start_mm"], "end_mm": target["cut_end_mm"],
              "note": "交回请求前入账的新疵"},
    )
    assert dr.status_code == 201

    # 再放两条无关疵：卷头前缀 + 未裁片区域，验证它们不影响判废
    client.post("/api/rolls/T-GROW/defects",
                json={"start_mm": 0, "end_mm": head_after_1, "note": "卷头前旧账"})
    if len(lines2) > 1:
        client.post(
            "/api/rolls/T-GROW/defects",
            json={"start_mm": lines2[-1]["cut_start_mm"],
                  "end_mm": lines2[-1]["cut_end_mm"],
                  "note": "未裁片上的疵（本次只报前 1 片）"},
        )

    r2 = client.post(f"/api/orders/{order2['order_no']}/reports",
                     json={"cut_count": 1, "idempotency_key": "grow-2"})
    assert r2.status_code == 200, r2.text
    second = r2.json()
    assert second["spoiled_patch_codes"] == [target["patch_code"]]
    assert target["patch_code"] in second["still_missing_codes"]
    # 卷头按实裁推进（即便该片判废，布料确实已切掉）
    assert second["roll"]["head_mm_after"] == target["cut_end_mm"]
    hit = second["cut_results"][0]["overlapping_defects"]
    assert len(hit) == 1 and hit[0]["start_mm"] == target["cut_start_mm"]


# ---------------------------------------------------------------------------
# 写入失败保留旧账：可凭原单再报
# ---------------------------------------------------------------------------

def test_report_write_failure_rolls_back_and_order_remains_open(client, monkeypatch):
    client.post("/api/rolls", json=_roll_payload("T-FAIL"))
    order = _issue(client, "T-FAIL")
    order_no = order["order_no"]

    from app import db as db_mod

    real_connect = db_mod.connect
    calls = {"n": 0}
    # TestClient 默认把服务端异常透传（生产中由 ASGI 兜底为 500），
    # 这里直接断言异常与回滚后的旧账即可

    def flaky_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)

        def flaky_now(*_args, **_kwargs):
            calls["n"] += 1
            raise sqlite3.OperationalError("injected clock failure")

        # 交回写账依赖 datetime('now','localtime')：让其在请求事务内必失败，
        # 由 get_conn 的异常分支整体回滚（保留旧账）
        c.create_function("datetime", -1, flaky_now)
        return c

    monkeypatch.setattr(db_mod, "connect", flaky_connect)

    with pytest.raises(sqlite3.OperationalError):
        client.post(f"/api/orders/{order_no}/reports", json={"cut_count": 2})
    assert calls["n"] > 0

    # 恢复正常连接：旧账完整保留，原单仍可凭原请求再报
    monkeypatch.setattr(db_mod, "connect", real_connect)
    got = client.get(f"/api/orders/{order_no}").json()
    assert got["status"] == "open"
    assert all(not ln["reported"] for ln in got["lines"])
    assert client.get("/api/rolls/T-FAIL").json()["head_mm"] == 0

    retry = client.post(f"/api/orders/{order_no}/reports",
                        json={"cut_count": 2, "idempotency_key": "retry-1"})
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("x-idempotent-replay") is None
    body = retry.json()
    assert len(body["produced_patch_codes"]) == 2
    assert client.get(f"/api/orders/{order_no}").json()["status"] == "returned"


# ---------------------------------------------------------------------------
# 老数据卷升级：升级前建表、领的单，升级后可直接交回
# ---------------------------------------------------------------------------

def test_legacy_volume_open_order_can_be_returned_after_upgrade(tmp_path, monkeypatch):
    legacy_db = tmp_path / "legacy.db"
    # 1) 用“升级前”的 schema（无 idx_defect_roll_span）直接建库并写一张 open 单
    legacy_schema = """
    CREATE TABLE roll (
        id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
        length_mm INTEGER NOT NULL, period_mm INTEGER NOT NULL,
        head_mm INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT 'x');
    CREATE TABLE defect (
        id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id INTEGER NOT NULL,
        start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL, note TEXT,
        created_at TEXT NOT NULL DEFAULT 'x');
    CREATE INDEX idx_defect_roll ON defect(roll_id);
    CREATE TABLE patch (
        id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id INTEGER NOT NULL, code TEXT NOT NULL,
        input_seq INTEGER NOT NULL, length_mm INTEGER NOT NULL, phase_mm INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', done_line_id INTEGER, done_at TEXT,
        created_at TEXT NOT NULL DEFAULT 'x', UNIQUE (roll_id, code));
    CREATE TABLE cutting_order (
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE,
        roll_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
        plan_head_mm INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT 'x',
        returned_at TEXT, last_report_id INTEGER);
    CREATE TABLE order_line (
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        patch_id INTEGER NOT NULL, patch_code TEXT NOT NULL, length_mm INTEGER NOT NULL,
        phase_mm INTEGER NOT NULL, cut_start_mm INTEGER NOT NULL, cut_end_mm INTEGER NOT NULL,
        reported INTEGER NOT NULL DEFAULT 0, cut_status TEXT NOT NULL DEFAULT 'planned',
        spoil_defect_id INTEGER, UNIQUE (order_id, seq), UNIQUE (order_id, patch_id));
    CREATE TABLE cut_report (
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL UNIQUE,
        idempotency_key TEXT UNIQUE, cut_count INTEGER NOT NULL,
        payload_fingerprint TEXT NOT NULL, response_json TEXT NOT NULL, note TEXT,
        created_at TEXT NOT NULL DEFAULT 'x');
    CREATE TABLE event (
        id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id INTEGER NOT NULL, kind TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT 'x');
    """
    raw = sqlite3.connect(str(legacy_db))
    raw.executescript(legacy_schema)
    raw.execute(
        "INSERT INTO roll (id, code, length_mm, period_mm, head_mm) "
        "VALUES (1, 'LEGACY-01', 6000, 240, 0)")
    raw.execute(
        "INSERT INTO patch (id, roll_id, code, input_seq, length_mm, phase_mm, status) "
        "VALUES (1, 1, 'L1', 0, 240, 0, 'pending'), (2, 1, 'L2', 1, 240, 0, 'pending')")
    raw.execute(
        "INSERT INTO cutting_order (id, order_no, roll_id, status, plan_head_mm) "
        "VALUES (1, 'CD-LEGACY-01', 1, 'open', 0)")
    raw.execute(
        "INSERT INTO order_line (order_id, seq, patch_id, patch_code, length_mm, phase_mm, "
        "cut_start_mm, cut_end_mm) VALUES "
        "(1, 1, 1, 'L1', 240, 0, 0, 240), (1, 2, 2, 'L2', 240, 0, 240, 480)")
    # 升级前已入账一条命中第 2 片的疵段
    raw.execute("INSERT INTO defect (roll_id, start_mm, end_mm, note) "
                "VALUES (1, 300, 400, '老账疵段')")
    raw.commit()
    raw.close()

    # 2) 新版本指向同一数据卷启动：init_db 幂等补索引/补缺，不破坏既有数据
    monkeypatch.setenv("CUTTING_DB", str(legacy_db))
    from app.db import connect, init_db

    init_db(str(legacy_db))
    check = sqlite3.connect(str(legacy_db))
    indexes = {r[1] for r in check.execute("PRAGMA index_list(defect)")}
    assert "idx_defect_roll_span" in indexes
    assert check.execute("SELECT code FROM roll").fetchall() == [("LEGACY-01",)]
    assert check.execute("SELECT status FROM cutting_order").fetchone() == ("open",)
    check.close()

    # 3) 升级前领的单直接交回：老账疵段命中第 2 片 → 判废，卷头照常推进
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        r = c.post("/api/orders/CD-LEGACY-01/reports", json={"cut_count": 2})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["spoiled_patch_codes"] == ["L2"]
        assert body["produced_patch_codes"] == ["L1"]
        assert body["roll"]["head_mm_after"] == 480
        assert set(body["still_missing_codes"]) == {"L2"}
        hit = body["cut_results"][1]["overlapping_defects"]
        assert len(hit) == 1 and (hit[0]["start_mm"], hit[0]["end_mm"]) == (300, 400)

        # 老单原样重报仍返回首次回包
        replay = c.post("/api/orders/CD-LEGACY-01/reports", json={"cut_count": 2})
        assert replay.status_code == 200
        assert replay.headers.get("x-idempotent-replay") == "true"
        assert replay.json() == body
