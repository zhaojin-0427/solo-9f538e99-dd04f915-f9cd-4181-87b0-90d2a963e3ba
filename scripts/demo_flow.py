#!/usr/bin/env python3
"""条纹幕布补裁 —— 端到端演示/自测脚本（仅用 Python 标准库）。

对一个已启动的服务（默认 http://127.0.0.1:8000）走完整业务链路：

  健康检查 → 录入布卷 → 排齐发单 → 重复发单被拒 → 发单后补报疵段
  → 回报前 3 片（含命中新疵的 1 片 + 未裁的第 4 片）→ 原样重放幂等
  → 从卷头新位置对剩余 2 片重排 → 零片回报不推进 → 覆盖剩卷疵段后排不齐
  → 核对卷头与已裁进度保留。

用法：
    python scripts/demo_flow.py [BASE_URL]
例如：
    python scripts/demo_flow.py http://localhost:8000

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE_URL", "http://127.0.0.1:8000"
).rstrip("/")

failures: list[str] = []
checks = 0


def check(cond: bool, label: str, detail: object = None) -> None:
    global checks
    checks += 1
    mark = "✅" if cond else "❌"
    print(f"  {mark} {label}")
    if not cond:
        failures.append(f"{label} | {json.dumps(detail, ensure_ascii=False) if detail is not None else ''}")


def call(method: str, path: str, body: dict | None = None):
    url = f"{BASE_URL}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            payload = json.loads(raw) if raw else None
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, payload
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
    roll_code = f"FLOW-{ts}"

    section("0. 健康检查 / /docs")
    status, _, health = call("GET", "/healthz")
    check(status == 200 and health.get("db") is True, "GET /healthz db=ok", health)
    with urllib.request.urlopen(f"{BASE_URL}/docs", timeout=10) as resp:
        docs_html = resp.read().decode("utf-8", errors="replace")
    check(resp.status == 200 and "swagger" in docs_html.lower(), "GET /docs 返回 Swagger UI")

    section(f"1. 录入一卷布 {roll_code}（12000mm / 周期240 / 2疵段 / 4缺片）")
    roll_payload = {
        "code": roll_code,
        "length_mm": 12000,
        "period_mm": 240,
        "defects": [
            {"start_mm": 2400, "end_mm": 3000, "note": "横向脏污段"},
            {"start_mm": 7200, "end_mm": 7680, "note": "织疵"},
        ],
        "patches": [
            {"code": "CP-01", "length_mm": 600, "phase_mm": 0},
            {"code": "CP-02", "length_mm": 480, "phase_mm": 120},
            {"code": "CP-03", "length_mm": 360, "phase_mm": 60},
            {"code": "CP-04", "length_mm": 720, "phase_mm": 180},
        ],
    }
    status, _, roll = call("POST", "/api/rolls", roll_payload)
    check(status == 201, "录入成功 201", roll)
    check(roll.get("patch_pending") == 4 and roll.get("defect_count") == 2,
          "台账：4 片待补、2 个疵段", roll)

    section("2. 排齐并发单")
    status, _, order = call("POST", f"/api/rolls/{roll_code}/orders", {})
    check(status == 201, "排齐成功发单 201", order)
    order_no = order.get("order_no")
    lines = order.get("lines", [])
    print(f"  裁单号 {order_no}，裁切序列：")
    for ln in lines:
        print(f"    seq={ln['seq']} {ln['patch_code']} "
              f"[{ln['cut_start_mm']}, {ln['cut_end_mm']}) "
              f"phase={ln['phase_mm']} (start mod 240 = {ln['cut_start_mm'] % 240})")
    check(len(lines) == 4, "本单 4 片", order)
    period = roll_payload["period_mm"]
    defects = [(d["start_mm"], d["end_mm"]) for d in roll_payload["defects"]]
    valid = True
    for ln in lines:
        if ln["cut_start_mm"] % period != ln["phase_mm"]:
            valid = False
        if ln["cut_end_mm"] > 12000:
            valid = False
        for ds, de in defects:
            if ln["cut_start_mm"] < de and ds < ln["cut_end_mm"]:
                valid = False
    for i, a in enumerate(lines):
        for b in lines[i + 1:]:
            if not (a["cut_end_mm"] <= b["cut_start_mm"] or b["cut_end_mm"] <= a["cut_start_mm"]):
                valid = False
    check(valid, "各片相位对齐、在卷内、避疵、互不重叠")
    check([ln["seq"] for ln in lines] == [1, 2, 3, 4], "seq 按裁切位置升序")

    section("3. 同卷第二张单必须被拒（一卷一张未交回单）")
    status, _, conflict = call("POST", f"/api/rolls/{roll_code}/orders", {})
    check(status == 409 and conflict["error"]["code"] == "open_order_exists",
          "重复发单返回 409 open_order_exists", conflict)
    check(conflict.get("error", {}).get("details", {}).get("open_order_no") == order_no,
          "409 带回当前未交回单号")

    section("4. 发单后补报疵段：覆盖第 2 片计划裁切位")
    target = lines[1]  # seq=2
    new_defect = {"start_mm": target["cut_start_mm"], "end_mm": target["cut_end_mm"],
                  "note": "裁布时新发现的疵段"}
    status, _, dr = call("POST", f"/api/rolls/{roll_code}/defects", new_defect)
    check(status == 201, "疵段登记 201", dr)
    risk = {x["patch_code"] for x in dr.get("open_order_lines_at_risk", [])}
    check(target["patch_code"] in risk, "未交回单中对应计划片被标记 at_risk", dr)

    section("5. 凭单号回报：裁下前 3 片（第 2 片命中新疵 → 仍算缺片；第 4 片未裁）")
    report_body = {"cut_count": 3, "note": "离线裁完前三片，第二片带疵"}
    status, headers, rep = call("POST", f"/api/orders/{order_no}/reports", report_body)
    check(status == 200, "回报受理 200", rep)
    check(rep.get("spoiled_patch_codes") == [target["patch_code"]],
          "第 2 片判废 spoiled", rep.get("spoiled_patch_codes"))
    check(rep.get("produced_patch_codes") == [lines[0]["patch_code"], lines[2]["patch_code"]],
          "第 1、3 片合格入账", rep.get("produced_patch_codes"))
    missing = set(rep.get("still_missing_codes", []))
    check(missing == {target["patch_code"], lines[3]["patch_code"]},
          "回报列出仍缺：被判废的第2片 + 未裁的第4片", rep.get("still_missing_codes"))
    missing_reason = {m["code"]: m["reason"] for m in rep.get("still_missing", [])}
    check(missing_reason.get(target["patch_code"]) == "cut_but_hit_defect",
          "废片原因 cut_but_hit_defect", missing_reason)
    head_after_first = lines[2]["cut_end_mm"]
    check(rep["roll"]["head_mm_after"] == head_after_first,
          f"卷头推进到第 3 片末端 {head_after_first}mm", rep["roll"])

    section("6. 原样重报 → 返回原结果（幂等）")
    status, headers2, replay = call("POST", f"/api/orders/{order_no}/reports", report_body)
    check(status == 200, "重报仍 200", replay)
    check(headers2.get("x-idempotent-replay") == "true", "响应头标记 X-Idempotent-Replay")
    check(replay == rep, "重报响应与首次完全一致（卷头未重复推进）")
    status, _, different = call("POST", f"/api/orders/{order_no}/reports", {"cut_count": 4})
    check(status == 409 and different["error"]["code"] == "order_already_returned",
          "不同内容重报已交回单 → 409", different)

    section("7. 对剩余 2 片从新卷头之后重新排单")
    status, _, order2 = call("POST", f"/api/rolls/{roll_code}/orders", {})
    check(status == 201, "剩卷重排发单 201", order2)
    lines2 = order2.get("lines", [])
    print("  新单裁切位置：")
    for ln in lines2:
        print(f"    seq={ln['seq']} {ln['patch_code']} [{ln['cut_start_mm']}, {ln['cut_end_mm']})")
    check({ln["patch_code"] for ln in lines2} == {target["patch_code"], lines[3]["patch_code"]},
          "新单只含仍缺的 2 片", lines2)
    ok2 = all(
        ln["cut_start_mm"] >= head_after_first
        and ln["cut_start_mm"] % period == ln["phase_mm"]
        and ln["cut_end_mm"] <= 12000
        and not (ln["cut_start_mm"] < target["cut_end_mm"]
                 and target["cut_start_mm"] < ln["cut_end_mm"])
        for ln in lines2
    )
    check(ok2, "新片起点均 >= 新卷头、相位对齐且避开新疵段")

    section("8. 零片回报：卷头不推进；带幂等键重放")
    zero_body = {"cut_count": 0, "idempotency_key": f"zero-{roll_code}", "note": "一片没裁"}
    status, _, zero = call("POST", f"/api/orders/{order2['order_no']}/reports", zero_body)
    check(status == 200, "零片回报 200", zero)
    check(zero["roll"]["head_mm_after"] == head_after_first
          and zero["roll"]["advanced"] is False,
          f"卷头保持 {head_after_first} 不推进", zero["roll"])
    status, hz, zero_replay = call(
        "POST", f"/api/orders/{order2['order_no']}/reports", zero_body
    )
    check(status == 200 and hz.get("x-idempotent-replay") == "true"
          and zero_replay == zero, "幂等键重放返回原结果")

    section("9. 覆盖卷头之后的全部剩卷报疵 → 排不齐也保留已裁进度")
    status, _, big_defect = call(
        "POST", f"/api/rolls/{roll_code}/defects",
        {"start_mm": head_after_first, "end_mm": 12000, "note": "剩卷发现大范围疵段"},
    )
    check(status == 201, "大范围疵段登记 201", big_defect)
    status, _, failed = call("POST", f"/api/rolls/{roll_code}/orders", {})
    check(status == 422 and failed["error"]["code"] == "layout_unalignable",
          "无法排齐 → 422 layout_unalignable，不发单", failed.get("error"))
    status, _, detail = call("GET", f"/api/rolls/{roll_code}")
    check(detail["head_mm"] == head_after_first, "卷头位置仍保留", detail["head_mm"])
    statuses = {p["code"]: p["status"] for p in detail["patches"]}
    check(statuses.get(lines[0]["patch_code"]) == "done"
          and statuses.get(lines[2]["patch_code"]) == "done",
          "前次合格裁片仍为 done（进度保留）", statuses)
    check(detail["order_count"] == 2, "失败的排单没有产生新裁单", detail["order_count"])

    section("10. 事件流水与种子卷")
    status, _, events = call("GET", f"/api/rolls/{roll_code}/events")
    kinds = {e["kind"] for e in events.get("events", [])}
    check({"roll_created", "order_issued", "defect_reported",
           "report_returned", "order_layout_failed"} <= kinds,
          "事件流水覆盖全部关键动作", sorted(kinds))
    status, _, seed = call("GET", "/api/rolls/DEMO-STRIPE-01")
    check(status == 200 and seed.get("patch_total") == 6,
          "示范卷 DEMO-STRIPE-01 可用（6 片缺片）", seed.get("code"))

    print(f"\n===== 结果：{checks} 项检查，{len(failures)} 项失败 =====")
    if failures:
        print("失败项：")
        for f in failures:
            print(" -", f)
        return 1
    print("🎉 端到端演示全部通过。可打开", f"{BASE_URL}/docs 手动复现。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
