"""FastAPI 入口：条纹幕布补裁接口。

启动（容器内）：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
交互式演示：打开 ``http://localhost:8000/docs``（Swagger UI）。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app import seed, service
from app.db import connect, get_conn, init_db
from app.schemas import DefectCreate, OrderCreate, ReportIn, RollCreate

APP_TITLE = "条纹幕布补裁接口（FastAPI + SQLite）"
APP_DESCRIPTION = """
## 业务背景

条纹幕布需要补片，补片起边必须对上原花纹周期相位。本服务把一卷布的
**长度、花纹周期、疵段、最多 10 片缺片（长度 + 起边在周期内位置，均为整数毫米）**
录入 SQLite，自动完成通幅一维排程：

* 裁切起点满足 `cut_start_mm mod period_mm == phase_mm`（相位对齐，花纹才能接上）；
* 各片互不重叠，且避开全部疵段；
* 全部排得齐才发裁单，单内逐片列明裁切位置与依序裁切序号；
* 同一卷同时只允许一张**未交回**的裁单；
* 裁工可一次领多片，离线从卷头方向依序裁；回来凭单号报“裁下了前几片”；
* 回报幂等：相同请求原样重报返回首次结果；服务/容器重启后单据仍可交回；
* 发单后仍可补报疵段；命中新疵段的已裁片仍算缺片；
* 回报列出仍缺哪些片，卷头推进到本次最后一片的末端；报 0 片不推进且不查疵；
* 交回只按实裁片的裁位查疵（卷头前缀、未裁片上的无关疵段不扫描），
  请求发出前已入账的新疵参与判废，同一疵段命中多片则每片明细都列出；
* 下次从新卷头之后的剩卷重排；即使排不齐，已裁进度与卷头位置保留。

## 几何约定

坐标为距布卷卷头的整数毫米；区间一律半开 `[start_mm, end_mm)`，端点相接不算重叠。
卷头坐标 0 处花纹相位为 0。

## 快速演示

服务启动时已写入示范卷 `DEMO-STRIPE-01`（12000mm / 周期 240mm / 2 个疵段 / 6 片缺片）。
在 `/docs` 中依次调用：

1. `GET /api/rolls/DEMO-STRIPE-01` 查看录入；
2. `POST /api/rolls/DEMO-STRIPE-01/orders` 排齐发单；
3. `POST /api/rolls/DEMO-STRIPE-01/defects` 给发单后的布段补报疵；
4. `POST /api/orders/{order_no}/reports` 凭单号回报前几片；
5. 重复第 4 步验证幂等；再发新单验证从剩卷重排。

完整命令行演练见仓库 `scripts/demo_flow.py` 与 `README.md`。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # 种子失败不应阻止启动（例如只读文件系统时至少健康检查可用）
    conn = connect()
    try:
        seed.ensure_seed(conn)
        conn.commit()
    except Exception as exc:  # pragma: no cover - 启动兜底
        print(f"[startup] seed skipped: {exc}")
    finally:
        conn.close()
    yield


app = FastAPI(
    title=APP_TITLE,
    description=APP_DESCRIPTION,
    version="1.0.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "rolls", "description": "布卷录入与查询"},
        {"name": "defects", "description": "疵段登记（含发单后补报与对账）"},
        {"name": "orders", "description": "补裁排单发单与裁单查询"},
        {"name": "reports", "description": "裁工交回回报（幂等）"},
        {"name": "meta", "description": "健康检查与事件流"},
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# 统一错误响应
# ---------------------------------------------------------------------------

@app.exception_handler(service.ApiError)
async def api_error_handler(request: Request, exc: service.ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    details = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", []) if x != "body")
        details.append(
            {
                "field": loc or "body",
                "type": err.get("type"),
                "message": err.get("msg"),
            }
        )
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "请求参数校验失败：长度/周期/位置/数量均须为整数毫米且满足约束",
                "details": details,
            }
        },
    )


# ---------------------------------------------------------------------------
# 页面与健康检查
# ---------------------------------------------------------------------------

_INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>条纹幕布补裁接口</title>
<style>
  :root { color-scheme: light; }
  body { font-family: -apple-system, "Segoe UI", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
         margin: 0; background: #f6f7f9; color: #1f2430; line-height: 1.7; }
  .wrap { max-width: 920px; margin: 0 auto; padding: 48px 24px 72px; }
  h1 { font-size: 28px; margin: 0 0 8px; }
  .sub { color: #5b6472; margin: 0 0 28px; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }
  .card { background: #fff; border: 1px solid #e3e7ee; border-radius: 12px; padding: 20px;
          text-decoration: none; color: inherit; display: block; transition: box-shadow .15s, transform .15s; }
  .card:hover { box-shadow: 0 8px 24px rgba(31,36,48,.10); transform: translateY(-2px); }
  .card h2 { font-size: 17px; margin: 0 0 6px; color: #234; }
  .card p { margin: 0; font-size: 14px; color: #5b6472; }
  ol.flow { background: #fff; border: 1px solid #e3e7ee; border-radius: 12px; padding: 20px 28px; margin-top: 28px; }
  code { background: #eef1f6; padding: 2px 6px; border-radius: 6px; font-size: 13px; }
  .tag { display: inline-block; background: #e8f0fe; color: #1a56db; border-radius: 999px;
         padding: 1px 10px; font-size: 12px; margin-left: 8px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>条纹幕布补裁接口 <span class="tag">FastAPI · SQLite · Docker Compose</span></h1>
  <p class="sub">相位对齐排程 · 避疵/不重叠校验 · 一单一未交回 · 幂等交回 · 重启持久化</p>
  <div class="cards">
    <a class="card" href="/docs"><h2>📘 /docs 交互式演示</h2><p>Swagger UI：可直接填写参数调用全部接口（推荐）</p></a>
    <a class="card" href="/redoc"><h2>📄 /redoc 接口文档</h2><p>只读的 ReDoc 排版文档</p></a>
    <a class="card" href="/openapi.json"><h2>🔧 /openapi.json</h2><p>OpenAPI 3 描述，可供脚本/测试生成客户端</p></a>
    <a class="card" href="/healthz"><h2>❤️ /healthz</h2><p>服务与数据库健康检查</p></a>
  </div>
  <ol class="flow">
    <li><code>POST /api/rolls</code> 录入布卷：长度、花纹周期、疵段、≤10 片缺片（长度 + 起边相位，整数毫米）。</li>
    <li><code>POST /api/rolls/{code}/orders</code> 排齐才发单，返回各片 <code>cut_start_mm / cut_end_mm</code> 与裁切序号。</li>
    <li>裁工领单离线依序裁切；<code>POST /api/orders/{order_no}/reports</code> 报“前几片已裁”，只按实裁片裁位查疵（报零片不查疵）。</li>
    <li>回报返回仍缺片清单，卷头推进到最后一片末端；重复报同一请求返回原结果。</li>
    <li>发单后可 <code>POST /api/rolls/{code}/defects</code> 补报疵段；命中已裁片则该片刻为缺片，下次从剩卷重排。</li>
  </ol>
  <p class="sub" style="margin-top:20px">启动时已播种示范卷 <code>DEMO-STRIPE-01</code>。命令行全流程自测：<code>python scripts/demo_flow.py</code>。</p>
</div>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> HTMLResponse:
    return HTMLResponse(_INDEX_HTML)


@app.get("/healthz", tags=["meta"], summary="健康检查")
def healthz(conn=Depends(get_conn)) -> dict:
    try:
        conn.execute("SELECT 1").fetchone()
        db_ok = True
    except Exception as exc:  # pragma: no cover
        db_ok = False
        return JSONResponse(status_code=503, content={"status": "degraded", "db": False, "error": str(exc)})
    return {"status": "ok", "db": db_ok, "service": "stripe-patch-cutting", "version": app.version}


# ---------------------------------------------------------------------------
# 布卷
# ---------------------------------------------------------------------------

api = APIRouter(prefix="/api")


@api.post("/rolls", tags=["rolls"], status_code=201, summary="录入一卷布（含疵段与最多10片缺片）")
def create_roll(body: RollCreate, conn=Depends(get_conn)) -> dict:
    """录入整数毫米数据；跨字段校验相位范围、疵段边界、缺片编号唯一等。

    示例请求体见 /docs 右侧 “Try it out”。
    """
    return service.create_roll(conn, body)


@api.get("/rolls", tags=["rolls"], summary="列出全部布卷及进度摘要")
def list_rolls(conn=Depends(get_conn)) -> dict:
    rows = conn.execute("SELECT * FROM roll ORDER BY id").fetchall()
    return {"count": len(rows), "rolls": [service.roll_summary(conn, r) for r in rows]}


@api.get("/rolls/{roll_ref}", tags=["rolls"], summary="查询布卷完整台账（疵段/缺片/裁单）")
def get_roll(roll_ref: str, conn=Depends(get_conn)) -> dict:
    """roll_ref 可以是数据库数字 id，也可以是布卷编号 code（如 DEMO-STRIPE-01）。"""
    return service.roll_detail(conn, roll_ref)


@api.post(
    "/rolls/{roll_ref}/defects",
    tags=["defects"],
    status_code=201,
    summary="给布卷补报疵段（发单后也可报）",
)
def add_defect(roll_ref: str, body: DefectCreate, conn=Depends(get_conn)) -> dict:
    """登记新疵段后自动对账：

    - 覆盖“已交回且合格”的裁片 → 对应缺片回退为 pending（新疵段的已裁片仍算缺片）；
    - 覆盖当前未交回单的计划位 → 在 ``open_order_lines_at_risk`` 提示，交回时判废；
    - 若疵段与已入账前缀 ``[0, head_mm)`` 相交，``overlaps_accounted_prefix=true``。
    """
    return service.add_defect(conn, roll_ref, body)


@api.post(
    "/rolls/{roll_ref}/orders",
    tags=["orders"],
    status_code=201,
    summary="排齐并发放补裁单（同卷至多一张未交回单）",
)
def issue_order(
    roll_ref: str,
    body: OrderCreate = Body(default_factory=OrderCreate),
    conn=Depends(get_conn),
) -> dict:
    """对全部待补片（或 body.patch_codes 指定子集）做相位对齐排程。

    排齐 → 201 返回裁单与各片裁切位置；排不齐 → 422
    ``layout_unalignable`` 并附诊断，且不产生裁单、不动任何进度；
    已有未交回单 → 409。
    """
    return service.issue_order(conn, roll_ref, body.patch_codes)


@api.get("/rolls/{roll_ref}/events", tags=["meta"], summary="布卷事件流水（发单/回报/报疵等）")
def roll_events(roll_ref: str, limit: int = 100, conn=Depends(get_conn)) -> dict:
    return service.list_events(conn, roll_ref, min(max(limit, 1), 500))


@api.get("/orders", tags=["orders"], summary="列出裁单（可按 roll_code 过滤）")
def list_orders(roll_code: str | None = None, conn=Depends(get_conn)) -> dict:
    if roll_code is not None:
        r = service.get_roll_row(conn, roll_code)
        rows = conn.execute(
            "SELECT * FROM cutting_order WHERE roll_id = ? ORDER BY id", (r["id"],)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM cutting_order ORDER BY id DESC").fetchall()
    return {"count": len(rows), "orders": [service.order_dict(conn, o, with_lines=False) for o in rows]}


@api.get("/orders/{order_no}", tags=["orders"], summary="查询裁单及各片裁切位置/状态")
def get_order(order_no: str, conn=Depends(get_conn)) -> dict:
    return service.order_dict(conn, service.get_order_row(conn, order_no))


@api.post(
    "/orders/{order_no}/reports",
    tags=["reports"],
    summary="凭单号交回：报裁下了前 cut_count 片（幂等）",
)
def report_order(
    order_no: str,
    body: ReportIn,
    response: Response,
    conn=Depends(get_conn),
) -> dict:
    """处理交回回报：

    * 按裁单 ``seq`` 认定前 ``cut_count`` 片已裁；**只按这几片的裁位查疵**——
      卷头已入账前缀与未裁片/卷尾上的疵段不参与扫描，``cut_count=0`` 时完全不查疵；
    * 发单后、本请求发出前已入账的新疵段同样在查疵范围内，命中即判 spoiled，
      仍列入 ``still_missing``；同一疵段命中多片时，每片明细都列出该段，
      端点相接（半开区间）不算命中；
    * 其余已裁片标记 done；``cut_count=0`` 时卷头不推进；
    * ``cut_count>0`` 时卷头推进到第 cut_count 片的 ``cut_end_mm``；
    * 全部写入在同一事务内，写库失败整体回滚、保留旧账，可凭原单原样再报；
    * 相同 ``idempotency_key`` 或完全相同的请求体重报 → 返回首次响应快照，
      响应头带 ``X-Idempotent-Replay: true``，不重复推进/记账。
    """
    data, replayed = service.submit_report(conn, order_no, body)
    if replayed:
        response.headers["X-Idempotent-Replay"] = "true"
    return data


app.include_router(api)


# 便于 `python -m app.main` 或测试以文件路径定位
if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
