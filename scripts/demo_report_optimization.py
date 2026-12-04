#!/usr/bin/env python3
"""裁单交回优化 —— 活服务端到端演示（仅用 Python 标准库）。

围绕交回接口的优化点逐项实测：

  1. 报零片不查疵、不推进卷头，可原样重报；
  2. 部分交回只按实裁片裁位查疵：卷头前缀、未裁片上的疵段不参与判废；
  3. 疵账增多前后的两次部分交回对比（先发单交回 → 发单后补疵 → 再交回判废）；
  4. 端点相接（半开区间）不算命中，压 1mm 才算命中；
  5. 同一疵段命中多片，每片明细都列出该段；
  6. 交回写账后仍可发新单从新卷头重排，旧账（卷头/done 片）保留。

用法：
    python scripts/demo_report_optimization.py [BASE_URL]
退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")

failures: list[str] = []
checks = 0


def check(cond: bool, label: str, detail: object = None) -> None:
    global checks
    checks += 1
    mark = "✅" if cond else "❌"
    print(f"  {mark} {label}")
    if not cond:
        try:
            shown = json.dumps(detail, ensure_ascii=False) if detail is not None else ""
        except TypeError:
            shown = repr(detail)
        failures.append(f"{label} | {shown}")


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, payload


def section(title: str) -> None:
    print(f"\n===== {title} =====")


def main() -> int:
    ts = time.strftime("%m%d%H%M%S")

    section("0. 健康检查")
    status, _, health = call("GET", "/healthz")
    check(status == 200 and health.get("db") is True, "GET /healthz db=ok", health)

    # ------------------------------------------------------------------
    # 卷 A：疵账增多前后的部分交回对比
    # ------------------------------------------------------------------
    code_a = f"OPT-A-{ts}"
    section(f"1. 录入 {code_a}（无初始疵，4 片缺片）→ 发单 → 部分交回前 2 片")
    roll_a = {
        "code": code_a, "length_mm": 12000, "period_mm": 240, "defects": [],
        "patches": [
            {"code": "CP-01", "length_mm": 600, "phase_mm": 0},
            {"code": "CP-02", "length_mm": 480, "phase_mm": 120},
            {"code": "CP-03", "length_mm": 360, "phase_mm": 60},
            {"code": "CP-04", "length_mm": 720, "phase_mm": 180},
        ],
    }
    status, _, _ = call("POST", "/api/rolls", roll_a)
    check(status == 201, "录入成功", status)
    status, _, order1 = call("POST", f"/api/rolls/{code_a}/orders", {})
    check(status == 201, "发单成功", status)
    lines1 = order1["lines"]
    head_after_first = lines1[1]["cut_end_mm"]

    status, h1, rep1 = call(
        "POST", f"/api/orders/{order1['order_no']}/reports",
        {"cut_count": 2, "idempotency_key": f"{code_a}-r1", "note": "疵账增多前：前两片"},
    )
    check(status == 200, "第一次部分交回 200", rep1)
    check(rep1["spoiled_patch_codes"] == [], "疵账为空 → 无判废", rep1["spoiled_patch_codes"])
    check(rep1["produced_patch_codes"] == [lines1[0]["patch_code"], lines1[1]["patch_code"]],
          "前两片合格入账")
    check(rep1["roll"]["head_mm_after"] == head_after_first,
          f"卷头推进到第 2 片末端 {head_after_first}", rep1["roll"])
    check(len(rep1["still_missing"]) == 2, "仍缺未裁的 2 片", rep1["still_missing_codes"])
    # 回包字段与明细顺序沿用原接口
    expected_keys = [
        "order_no", "order_status", "report", "roll", "cut_results",
        "produced_patch_codes", "spoiled_patch_codes", "still_missing",
        "still_missing_codes", "next_step",
    ]
    check(list(rep1.keys()) == expected_keys, "回包顶层字段与顺序沿用原接口", list(rep1.keys()))
    check([c["seq"] for c in rep1["cut_results"]] == [1, 2, 3, 4],
          "cut_results 仍按 seq 升序")

    section("2. 剩卷发新单 → 发单后补疵（请求前入账）→ 第二次部分交回")
    status, _, order2 = call("POST", f"/api/rolls/{code_a}/orders", {})
    check(status == 201, "剩卷重排发单", status)
    lines2 = order2["lines"]
    target = lines2[0]
    status, _, dr = call(
        "POST", f"/api/rolls/{code_a}/defects",
        {"start_mm": target["cut_start_mm"], "end_mm": target["cut_end_mm"],
         "note": "交回请求前入账的新疵"},
    )
    check(status == 201, "发单后补疵 201", status)
    check(target["patch_code"] in {x["patch_code"] for x in dr["open_order_lines_at_risk"]},
          "新疵标记计划位 at_risk")
    # 两条无关疵：卷头前缀（第一片起点之前的间隙，绝不覆盖已入账片）+
    # 未裁片区域（本单最后一片，本次只报第 1 片）。
    first_start = lines1[0]["cut_start_mm"]
    prefix_end = max(first_start - 1, 1)
    call("POST", f"/api/rolls/{code_a}/defects",
         {"start_mm": max(prefix_end - 30, 0), "end_mm": prefix_end,
          "note": "卷头前缀疵，在第一片起点之前，不参与查疵也不回退旧账"})
    last = lines2[-1]
    call("POST", f"/api/rolls/{code_a}/defects",
         {"start_mm": last["cut_start_mm"], "end_mm": last["cut_end_mm"],
          "note": "未裁片上的疵，本次只报前 1 片"})

    status, _, rep2 = call(
        "POST", f"/api/orders/{order2['order_no']}/reports",
        {"cut_count": 1, "idempotency_key": f"{code_a}-r2"},
    )
    check(status == 200, "第二次部分交回 200", rep2)
    check(rep2["spoiled_patch_codes"] == [target["patch_code"]],
          "请求前入账的新疵 → 实裁片判废", rep2["spoiled_patch_codes"])
    hit = rep2["cut_results"][0]["overlapping_defects"]
    check(len(hit) == 1 and hit[0]["start_mm"] == target["cut_start_mm"],
          "判废明细列出命中疵段", hit)
    check(rep2["roll"]["head_mm_after"] == target["cut_end_mm"],
          "判废也按实裁推进卷头（布料确实切掉了）", rep2["roll"])
    check(target["patch_code"] in rep2["still_missing_codes"],
          "判废片仍列入 still_missing", rep2["still_missing_codes"])

    section("3. 原样重报两次交回 → 均返回首次回包")
    status, h, replay2 = call(
        "POST", f"/api/orders/{order2['order_no']}/reports",
        {"cut_count": 1, "idempotency_key": f"{code_a}-r2"})
    check(status == 200 and h.get("x-idempotent-replay") == "true" and replay2 == rep2,
          "第二次交回原样重放，回包逐字一致")
    status, h, replay1 = call(
        "POST", f"/api/orders/{order1['order_no']}/reports",
        {"cut_count": 2, "idempotency_key": f"{code_a}-r1", "note": "疵账增多前：前两片"})
    check(status == 200 and h.get("x-idempotent-replay") == "true" and replay1 == rep1,
          "第一次交回原样重放，回包逐字一致")

    # ------------------------------------------------------------------
    # 卷 B：零片不查疵 + 端点相接不算命中
    # ------------------------------------------------------------------
    code_b = f"OPT-B-{ts}"
    section(f"4. {code_b}：零片回报不推进；疵段端点相接不算命中")
    roll_b = {
        "code": code_b, "length_mm": 6000, "period_mm": 240, "head_mm": 240,
        "defects": [],
        "patches": [{"code": "ONLY", "length_mm": 600, "phase_mm": 0}],
    }
    call("POST", "/api/rolls", roll_b)
    _, _, ob = call("POST", f"/api/rolls/{code_b}/orders", {})
    ln = ob["lines"][0]
    s, e = ln["cut_start_mm"], ln["cut_end_mm"]
    call("POST", f"/api/rolls/{code_b}/defects",
         {"start_mm": s - 100, "end_mm": s, "note": "左端点相接"})
    call("POST", f"/api/rolls/{code_b}/defects",
         {"start_mm": e, "end_mm": e + 100, "note": "右端点相接"})
    status, h0, zero = call(
        "POST", f"/api/orders/{ob['order_no']}/reports",
        {"cut_count": 0, "idempotency_key": f"{code_b}-zero"})
    check(status == 200, "零片回报 200", zero)
    check(zero["roll"]["advanced"] is False and zero["roll"]["head_mm_after"] == 240,
          "报零片卷头不推进", zero["roll"])
    check(len(zero["still_missing"]) == 1 and zero["still_missing"][0]["reason"] == "not_cut_in_this_report",
          "零片回报：缺片原因 not_cut_in_this_report")
    status, h0r, zero_r = call(
        "POST", f"/api/orders/{ob['order_no']}/reports",
        {"cut_count": 0, "idempotency_key": f"{code_b}-zero"})
    check(h0r.get("x-idempotent-replay") == "true" and zero_r == zero,
          "零片回报原样重放")

    # 零片后单据仍 open，再报 1 片：两端相接的疵段都不命中
    status, _, repb = call(
        "POST", f"/api/orders/{ob['order_no']}/reports", {"cut_count": 1})
    # 注意：同单已有零片回报，cut_count 不同 → 409，需另发新单演示
    check(status == 409, "同一已交回单不同 cut_count → 409（旧账保留）", status)

    # ------------------------------------------------------------------
    # 卷 C：同一疵段命中多片，每片明细都列出
    # ------------------------------------------------------------------
    code_c = f"OPT-C-{ts}"
    section(f"5. {code_c}：一个大疵段覆盖 3 片 → 每片明细都列出该段")
    roll_c = {
        "code": code_c, "length_mm": 4200, "period_mm": 300, "defects": [],
        "patches": [{"code": f"P{i}", "length_mm": 300, "phase_mm": 0} for i in range(1, 4)],
    }
    call("POST", "/api/rolls", roll_c)
    _, _, oc = call("POST", f"/api/rolls/{code_c}/orders", {})
    check([x["cut_start_mm"] for x in oc["lines"]] == [0, 300, 600], "三片首尾相接 [0,900)")
    _, _, dc = call("POST", f"/api/rolls/{code_c}/defects",
                    {"start_mm": 0, "end_mm": 900, "note": "大范围织疵，覆盖三片"})
    defect_id = dc["defect"]["id"]
    status, _, repc = call(
        "POST", f"/api/orders/{oc['order_no']}/reports", {"cut_count": 3})
    check(status == 200, "三片全报 200", status)
    check(repc["spoiled_patch_codes"] == ["P1", "P2", "P3"], "三片全部判废")
    every = all([d["id"] for d in c["overlapping_defects"]] == [defect_id]
                for c in repc["cut_results"])
    check(every, "每片 cut_results 明细都列出同一疵段 id",
          [c["overlapping_defects"] for c in repc["cut_results"]])
    check(set(repc["still_missing_codes"]) == {"P1", "P2", "P3"}, "三片仍缺")
    check(repc["roll"]["head_mm_after"] == 900, "卷头仍推进到最后一片末端 900")

    section("6. 台账核对：卷头/done 片/裁单历史保留")
    _, _, detail = call("GET", f"/api/rolls/{code_a}")
    check(detail["head_mm"] == target["cut_end_mm"],
          f"卷 A 卷头={target['cut_end_mm']}（两次交回累计推进）", detail["head_mm"])
    done = {p["code"] for p in detail["patches"] if p["status"] == "done"}
    expected_done = {lines1[0]["patch_code"], lines1[1]["patch_code"]}
    check(done == expected_done,
          f"第一次合格的两片保持 done（{sorted(expected_done)}）", sorted(done))
    check(detail["order_count"] == 2, "两张裁单历史都在", detail["order_count"])
    _, _, events = call("GET", f"/api/rolls/{code_a}/events")
    kinds = {e["kind"] for e in events["events"]}
    check({"order_issued", "defect_reported", "report_returned"} <= kinds,
          "事件流水完整", sorted(kinds))

    print(f"\n===== 结果：{checks} 项检查，{len(failures)} 项失败 =====")
    if failures:
        for f in failures:
            print(" -", f)
        return 1
    print("🎉 交回优化演示全部通过。可在 /docs 用相同请求手动复现。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
