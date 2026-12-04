"""端到端 API 流程测试（TestClient + 临时 SQLite）。"""

from __future__ import annotations

import copy

import pytest


def make_roll_payload(code="T-ROLL-1", **over):
    payload = {
        "code": code,
        "length_mm": 12000,
        "period_mm": 240,
        "head_mm": 0,
        "defects": [
            {"start_mm": 2400, "end_mm": 3000, "note": "脏污"},
            {"start_mm": 7200, "end_mm": 7680, "note": "织疵"},
        ],
        "patches": [
            {"code": "CP-01", "length_mm": 600, "phase_mm": 0},
            {"code": "CP-02", "length_mm": 480, "phase_mm": 120},
            {"code": "CP-03", "length_mm": 360, "phase_mm": 60},
            {"code": "CP-04", "length_mm": 720, "phase_mm": 180},
        ],
    }
    payload.update(over)
    return payload


def assert_order_lines_valid(order: dict, payload: dict, head_mm: int = 0):
    period = payload["period_mm"]
    length = payload["length_mm"]
    defects = [(d["start_mm"], d["end_mm"]) for d in payload["defects"]]
    phase_by_code = {p["code"]: p["phase_mm"] for p in payload["patches"]}
    length_by_code = {p["code"]: p["length_mm"] for p in payload["patches"]}
    lines = order["lines"]
    seqs = [ln["seq"] for ln in lines]
    assert seqs == list(range(1, len(lines) + 1))
    starts = [ln["cut_start_mm"] for ln in lines]
    assert starts == sorted(starts)
    for ln in lines:
        assert ln["cut_end_mm"] - ln["cut_start_mm"] == ln["length_mm"]
        assert ln["length_mm"] == length_by_code[ln["patch_code"]]
        assert ln["phase_mm"] == phase_by_code[ln["patch_code"]]
        assert ln["cut_start_mm"] % period == ln["phase_mm"]
        assert ln["cut_start_mm"] >= head_mm
        assert ln["cut_end_mm"] <= length
        for ds, de in defects:
            assert not (ln["cut_start_mm"] < de and ds < ln["cut_end_mm"]), (
                ln["patch_code"], (ln["cut_start_mm"], ln["cut_end_mm"]), (ds, de)
            )
    for i, a in enumerate(lines):
        for b in lines[i + 1 :]:
            assert a["cut_end_mm"] <= b["cut_start_mm"] or b["cut_end_mm"] <= a["cut_start_mm"]


# ---------------------------------------------------------------------------
# 基础与校验
# ---------------------------------------------------------------------------

def test_health_docs_and_openapi(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["db"] is True
    assert client.get("/docs").status_code == 200
    assert client.get("/").status_code == 200 and "补裁" in client.get("/").text
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for p in [
        "/api/rolls",
        "/api/rolls/{roll_ref}",
        "/api/rolls/{roll_ref}/defects",
        "/api/rolls/{roll_ref}/orders",
        "/api/orders/{order_no}",
        "/api/orders/{order_no}/reports",
    ]:
        assert p in paths


def test_create_roll_happy_and_list(client):
    r = client.post("/api/rolls", json=make_roll_payload())
    assert r.status_code == 201, r.text
    detail = r.json()
    assert detail["code"] == "T-ROLL-1"
    assert detail["patch_total"] == 4 and detail["patch_pending"] == 4
    assert detail["defect_count"] == 2
    assert detail["open_order"] is None
    lst = client.get("/api/rolls").json()
    codes = {x["code"] for x in lst["rolls"]}
    assert "T-ROLL-1" in codes and "DEMO-STRIPE-01" in codes  # 启动种子


@pytest.mark.parametrize("mutate,expected_field", [
    ({"period_mm": 240, "patches": [{"code": "X", "length_mm": 100, "phase_mm": 240}]}, "phase"),
    ({"length_mm": 1000, "defects": [{"start_mm": 900, "end_mm": 1200}]}, "defect"),
    ({"patches": [{"code": f"P{i}", "length_mm": 100, "phase_mm": 0} for i in range(11)]}, "max"),
])
def test_create_roll_validation_errors(client, mutate, expected_field):
    payload = make_roll_payload(code="T-BAD")
    payload.update(mutate)
    r = client.post("/api/rolls", json=payload)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "validation_error"


def test_strict_integer_mm_rejects_float_and_string(client):
    payload = make_roll_payload(code="T-STRICT")
    payload["length_mm"] = 12000.5
    assert client.post("/api/rolls", json=payload).status_code == 422
    payload = make_roll_payload(code="T-STRICT2")
    payload["period_mm"] = "240"
    assert client.post("/api/rolls", json=payload).status_code == 422


def test_duplicate_roll_code_conflicts(client):
    assert client.post("/api/rolls", json=make_roll_payload(code="DUP")).status_code == 201
    r = client.post("/api/rolls", json=make_roll_payload(code="DUP"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "roll_code_exists"


def test_unknown_roll_and_order_404(client):
    assert client.get("/api/rolls/NOPE").status_code == 404
    assert client.get("/api/orders/CD-NOPE").status_code == 404
    assert client.post("/api/rolls/NOPE/orders", json={}).status_code == 404


# ---------------------------------------------------------------------------
# 发单 / 唯一未交回单
# ---------------------------------------------------------------------------

def test_issue_order_layout_and_single_open_rule(client):
    client.post("/api/rolls", json=make_roll_payload())
    r = client.post("/api/rolls/T-ROLL-1/orders", json={})
    assert r.status_code == 201, r.text
    order = r.json()
    assert order["status"] == "open" and order["line_count"] == 4
    assert_order_lines_valid(order, make_roll_payload())
    order_no = order["order_no"]

    # 同卷第二张未交回单 → 409，并带回当前单
    r2 = client.post("/api/rolls/T-ROLL-1/orders", json={})
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "open_order_exists"
    assert r2.json()["error"]["details"]["open_order_no"] == order_no

    got = client.get(f"/api/orders/{order_no}").json()
    assert got["order_no"] == order_no and len(got["lines"]) == 4
    detail = client.get("/api/rolls/T-ROLL-1").json()
    assert detail["open_order"]["order_no"] == order_no


def test_order_subset_selection(client):
    client.post("/api/rolls", json=make_roll_payload(code="T-SUB"))
    r = client.post("/api/rolls/T-SUB/orders", json={"patch_codes": ["CP-02"]})
    assert r.status_code == 201, r.text
    order = r.json()
    assert [ln["patch_code"] for ln in order["lines"]] == ["CP-02"]
    # 未交回时不能再发
    assert client.post("/api/rolls/T-SUB/orders", json={"patch_codes": ["CP-01"]}).status_code == 409
    # 交回该单并报裁下唯一一片 → CP-02 完成，卷头推进到该片末端
    rep = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 1})
    assert rep.status_code == 200
    assert rep.json()["produced_patch_codes"] == ["CP-02"]
    # 再发单只排剩余三片
    r2 = client.post("/api/rolls/T-SUB/orders", json={})
    assert r2.status_code == 201, r2.text
    codes = {ln["patch_code"] for ln in r2.json()["lines"]}
    assert codes == {"CP-01", "CP-03", "CP-04"}


def test_issue_when_no_pending(client):
    payload = make_roll_payload(code="T-EMPTY")
    payload["patches"] = []
    client.post("/api/rolls", json=payload)
    r = client.post("/api/rolls/T-EMPTY/orders", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_pending_patches"


# ---------------------------------------------------------------------------
# 回报：部分裁切、卷头推进、幂等
# ---------------------------------------------------------------------------

def test_partial_report_advances_head_and_idempotent_replay(client):
    payload = make_roll_payload(code="T-REP")
    client.post("/api/rolls", json=payload)
    order = client.post("/api/rolls/T-REP/orders", json={}).json()
    lines = order["lines"]
    k = 2
    body = {"cut_count": k, "note": "上午裁了前两片"}
    r = client.post(f"/api/orders/{order['order_no']}/reports", json=body)
    assert r.status_code == 200, r.text
    res = r.json()

    assert res["order_status"] == "returned"
    assert res["roll"]["head_mm_before"] == 0
    assert res["roll"]["head_mm_after"] == lines[k - 1]["cut_end_mm"]
    assert res["roll"]["advanced"] is True
    assert res["roll"]["advance_mm"] == lines[k - 1]["cut_end_mm"]
    assert res["produced_patch_codes"] == [lines[0]["patch_code"], lines[1]["patch_code"]]
    assert set(res["still_missing_codes"]) == {ln["patch_code"] for ln in lines[k:]}
    assert len(res["still_missing"]) == len(lines) - k
    # 前 k 片 cut_ok，其余 not_reported
    statuses = {c["seq"]: c["cut_status"] for c in res["cut_results"]}
    assert statuses[1] == "cut_ok" and statuses[k] == "cut_ok"
    assert statuses[k + 1] == "not_reported"

    roll = client.get("/api/rolls/T-REP").json()
    assert roll["head_mm"] == lines[k - 1]["cut_end_mm"]
    done_codes = {p["code"] for p in roll["patches"] if p["status"] == "done"}
    assert done_codes == {lines[0]["patch_code"], lines[1]["patch_code"]}

    # 原样重报（无幂等键）→ 原结果 + 重放头
    r2 = client.post(f"/api/orders/{order['order_no']}/reports", json=body)
    assert r2.status_code == 200
    assert r2.headers.get("x-idempotent-replay") == "true"
    assert r2.json() == res

    # 不同内容 → 409
    r3 = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 3})
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "order_already_returned"

    # 幂等键重放
    order2 = client.post("/api/rolls/T-REP/orders", json={}).json()
    key_body = {"cut_count": 1, "idempotency_key": "key-abc-1"}
    rr1 = client.post(f"/api/orders/{order2['order_no']}/reports", json=key_body)
    assert rr1.status_code == 200
    rr2 = client.post(f"/api/orders/{order2['order_no']}/reports", json=key_body)
    assert rr2.status_code == 200
    assert rr2.headers.get("x-idempotent-replay") == "true"
    assert rr2.json() == rr1.json()


def test_zero_cut_report_does_not_advance_head(client):
    payload = make_roll_payload(code="T-ZERO")
    client.post("/api/rolls", json=payload)
    order = client.post("/api/rolls/T-ZERO/orders", json={}).json()
    r = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 0})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["roll"]["head_mm_after"] == 0
    assert res["roll"]["advanced"] is False and res["roll"]["advance_mm"] == 0
    assert len(res["still_missing"]) == 4
    assert all(m["reason"] == "not_cut_in_this_report" for m in res["still_missing"])
    assert client.get("/api/rolls/T-ZERO").json()["head_mm"] == 0


def test_report_cut_count_exceeds_lines(client):
    client.post("/api/rolls", json=make_roll_payload(code="T-BADCNT"))
    order = client.post("/api/rolls/T-BADCNT/orders", json={}).json()
    r = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 99})
    assert r.status_code == 422 and r.json()["error"]["code"] == "cut_count_exceeds_lines"
    # 单仍未交回
    assert client.get(f"/api/orders/{order['order_no']}").json()["status"] == "open"


# ---------------------------------------------------------------------------
# 发单后报疵 → 命中已裁片算缺片 → 剩卷重排
# ---------------------------------------------------------------------------

def test_defect_after_issue_spoils_cut_piece_and_reruns(client):
    payload = make_roll_payload(code="T-SPOIL")
    client.post("/api/rolls", json=payload)
    order = client.post("/api/rolls/T-SPOIL/orders", json={}).json()
    lines = order["lines"]
    target = lines[1]  # 第二片

    # 发单后补报一个正好覆盖第二片计划位的新疵段
    dr = client.post(
        "/api/rolls/T-SPOIL/defects",
        json={"start_mm": target["cut_start_mm"], "end_mm": target["cut_end_mm"],
              "note": "裁到后发现的新疵"},
    )
    assert dr.status_code == 201, dr.text
    risk_codes = {x["patch_code"] for x in dr.json()["open_order_lines_at_risk"]}
    assert target["patch_code"] in risk_codes

    # 全部裁回：第二片判废，其余合格；回报仍缺第二片和... 实际 4 片全报
    r = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 4})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["spoiled_patch_codes"] == [target["patch_code"]]
    assert target["patch_code"] in res["still_missing_codes"]
    missing = {m["code"]: m for m in res["still_missing"]}
    assert missing[target["patch_code"]]["reason"] == "cut_but_hit_defect"
    # 卷头仍推进到最后一片末端（第 4 片）
    assert res["roll"]["head_mm_after"] == lines[-1]["cut_end_mm"]

    # 从剩卷重新排单：只排被废的那一片，起点 >= 新卷头且避开新疵段
    r2 = client.post("/api/rolls/T-SPOIL/orders", json={})
    assert r2.status_code == 201, r2.text
    order2 = r2.json()
    assert [ln["patch_code"] for ln in order2["lines"]] == [target["patch_code"]]
    ln = order2["lines"][0]
    assert ln["cut_start_mm"] >= lines[-1]["cut_end_mm"]
    assert ln["cut_start_mm"] % payload["period_mm"] == target["phase_mm"]
    assert not (
        ln["cut_start_mm"] < target["cut_end_mm"]
        and target["cut_start_mm"] < ln["cut_end_mm"]
    )


def test_defect_added_after_return_reverts_done_patch(client):
    payload = make_roll_payload(code="T-LATE")
    payload["patches"] = [{"code": "ONLY", "length_mm": 500, "phase_mm": 100}]
    client.post("/api/rolls", json=payload)
    order = client.post("/api/rolls/T-LATE/orders", json={}).json()
    ln = order["lines"][0]
    rep = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 1})
    assert rep.status_code == 200
    assert client.get("/api/rolls/T-LATE").json()["patches"][0]["status"] == "done"

    # 交回之后才报疵，覆盖已裁片 → 回退为缺片
    dr = client.post(
        "/api/rolls/T-LATE/defects",
        json={"start_mm": ln["cut_start_mm"], "end_mm": ln["cut_end_mm"], "note": "事后发现"},
    )
    assert dr.status_code == 201
    reverted = dr.json()["reverted_patches"]
    assert len(reverted) == 1 and reverted[0]["patch_code"] == "ONLY"
    assert dr.json()["overlaps_accounted_prefix"] is True

    detail = client.get("/api/rolls/T-LATE").json()
    assert detail["patches"][0]["status"] == "pending"
    # 下次从新卷头（=旧片末端）之后再排
    order2 = client.post("/api/rolls/T-LATE/orders", json={})
    assert order2.status_code == 201, order2.text
    new_ln = order2.json()["lines"][0]
    assert new_ln["cut_start_mm"] >= ln["cut_end_mm"]
    assert new_ln["cut_start_mm"] % 240 == 100


def test_layout_failure_keeps_cut_progress(client):
    payload = {
        "code": "T-STUCK",
        "length_mm": 10000,
        "period_mm": 1000,
        "defects": [],
        "patches": [
            {"code": "A", "length_mm": 1000, "phase_mm": 0},
            {"code": "B", "length_mm": 1000, "phase_mm": 0},
        ],
    }
    client.post("/api/rolls", json=payload)
    order = client.post("/api/rolls/T-STUCK/orders", json={}).json()
    lines = order["lines"]
    assert [ln["patch_code"] for ln in lines] == ["A", "B"]
    # 只裁前 1 片 → 卷头到 A 末端 1000
    rep = client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 1})
    assert rep.status_code == 200 and rep.json()["roll"]["head_mm_after"] == 1000

    # 把卷头之后的剩卷全部报成疵段 → B 无处可排
    dr = client.post("/api/rolls/T-STUCK/defects",
                     json={"start_mm": 1000, "end_mm": 10000, "note": "剩卷全疵"})
    assert dr.status_code == 201

    r = client.post("/api/rolls/T-STUCK/orders", json={})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "layout_unalignable"
    assert r.json()["error"]["details"]["diagnostics"]["standalone_blocked"]

    detail = client.get("/api/rolls/T-STUCK").json()
    assert detail["head_mm"] == 1000            # 卷头进度保留
    statuses = {p["code"]: p["status"] for p in detail["patches"]}
    assert statuses == {"A": "done", "B": "pending"}  # 已裁进度保留
    assert detail["order_count"] == 1           # 未产生失败的新单

    # 排不齐的审计事件在回滚后仍保留
    kinds = {e["kind"] for e in client.get("/api/rolls/T-STUCK/events").json()["events"]}
    assert "order_layout_failed" in kinds


def test_defect_out_of_roll_rejected(client):
    client.post("/api/rolls", json=make_roll_payload(code="T-DEF"))
    r = client.post("/api/rolls/T-DEF/defects", json={"start_mm": 11900, "end_mm": 13000})
    assert r.status_code == 422
    r2 = client.post("/api/rolls/T-DEF/defects", json={"start_mm": 100, "end_mm": 100})
    assert r2.status_code == 422


def test_events_stream_records_lifecycle(client):
    client.post("/api/rolls", json=make_roll_payload(code="T-EVT"))
    order = client.post("/api/rolls/T-EVT/orders", json={}).json()
    client.post("/api/rolls/T-EVT/defects", json={"start_mm": 10, "end_mm": 20})
    client.post(f"/api/orders/{order['order_no']}/reports", json={"cut_count": 0})
    ev = client.get("/api/rolls/T-EVT/events").json()
    kinds = [e["kind"] for e in ev["events"]]
    assert "roll_created" in kinds
    assert "order_issued" in kinds
    assert "defect_reported" in kinds
    assert "report_returned" in kinds


# ---------------------------------------------------------------------------
# 重启持久化
# ---------------------------------------------------------------------------

def test_state_survives_restart_and_report_replays(db_path):
    from fastapi.testclient import TestClient

    from app.main import app

    payload = make_roll_payload(code="T-RESTART")

    with TestClient(app) as c1:
        assert c1.get("/healthz").status_code == 200
        assert c1.post("/api/rolls", json=payload).status_code == 201
        order = c1.post("/api/rolls/T-RESTART/orders", json={}).json()
        body = {"cut_count": 2, "idempotency_key": "restart-key-1"}
        first = c1.post(f"/api/orders/{order['order_no']}/reports", json=body)
        assert first.status_code == 200
        first_json = first.json()
        order_no = order["order_no"]

    # 模拟进程/容器重启：新的 TestClient（新连接、同一 SQLite 文件）
    with TestClient(app) as c2:
        detail = c2.get("/api/rolls/T-RESTART").json()
        assert detail["head_mm"] == first_json["roll"]["head_mm_after"]
        got = c2.get(f"/api/orders/{order_no}").json()
        assert got["status"] == "returned"
        # 重启后原样重报 → 原结果
        replay = c2.post(f"/api/orders/{order_no}/reports", json=body)
        assert replay.status_code == 200
        assert replay.headers.get("x-idempotent-replay") == "true"
        assert replay.json() == first_json

    # 重启时仍有未交回单也能继续交回
    with TestClient(app) as c3:
        order2 = c3.post("/api/rolls/T-RESTART/orders", json={}).json()
        assert order2["status"] == "open"
    with TestClient(app) as c4:
        r = c4.post(f"/api/orders/{order2['order_no']}/reports", json={"cut_count": 0})
        assert r.status_code == 200 and r.json()["roll"]["head_mm_after"] == first_json["roll"]["head_mm_after"]
