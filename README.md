# 条纹幕布补裁接口（FastAPI + SQLite + Docker Compose）

条纹幕布补片必须对上原花纹：录入一卷布的**长度、花纹周期、疵段、最多 10 片缺片**
（每片长度与“起边在花纹周期内的位置”，全部整数毫米），系统按
**相位对齐 + 各片互不重叠 + 避开疵段**自动排程，排得齐才发裁单并逐片列明裁切位置；
裁工离线依序裁切后凭单号回报“裁下了前几片”，系统列仍缺片、推进卷头、幂等记账，
并支持发单后补报疵段与跨重启续交。

- 交互演示：服务启动后打开 **http://localhost:8000/docs**（Swagger UI，已内置中文说明与示例）
- 导航页：http://localhost:8000/ ；健康检查：http://localhost:8000/healthz
- 端到端脚本：`python scripts/demo_flow.py http://localhost:8000`（纯标准库，35 项断言）；
  交回优化专项：`python scripts/demo_report_optimization.py http://localhost:8000`（35 项断言）

---

## 1. 需求与实现对照

| 需求（原话要点） | 实现 |
| --- | --- |
| FastAPI 补裁接口，裁单和卷头位置存 SQLite | `app/main.py` 路由；`app/db.py` SQLite schema（`cutting_order`/`order_line`/`cut_report`/`roll.head_mm`/`defect`/`patch`/`event`），容器内落 `/data/cutting.db`（命名卷 `cutting-data`） |
| 录入卷长、花纹周期、疵段、≤10 片缺片的长度与起边相位，均整数毫米 | `POST /api/rolls`；`app/schemas.py` 全部毫米字段用 Pydantic `StrictInt`（拒绝 `120.0`/`"120"`），列表 `max_length=10`，跨字段校验 `0 ≤ phase < period`、疵段不越界、缺片编号唯一 |
| 对得上花纹 | 几何约定：卷头坐标 0 处相位为 0，裁切起点必须满足 `cut_start_mm mod period_mm == phase_mm`（`app/layout.py:first_phase_at_or_after`） |
| 通幅裁剪 | 只建一维长度坐标（通幅下刀，幅宽不参与排程） |
| 各片互不重叠并避开疵段 | 半开区间 `[start,end)`；求解器候选与 DFS 中逐对/逐疵段校验；测试含暴力枚举对拍 |
| 能排齐才发单，列明各片裁切位置 | `POST /api/rolls/{ref}/orders`：全部约束满足才建单（201），`lines[]` 含 `seq`、`patch_code`、`cut_start_mm`、`cut_end_mm`、`phase_mm`；排不齐返回 422 `layout_unalignable` + 诊断，不建单、不动进度 |
| 裁工一次领多片，离线从卷头依序裁 | 一张单含全部待补片（或 `patch_codes` 子集）；`seq` 即按裁切位置升序的依序裁序号，位置绝对坐标可直接照单下刀 |
| 凭单号报裁下了前几片 | `POST /api/orders/{order_no}/reports`，体 `{"cut_count": k}`（0≤k≤片数）；按 `seq≤k` 认定前 k 片 |
| **交回只按实裁片裁位查疵** | `service.defects_overlapping_span`：一条带跨度谓词的索引 SQL（`start_mm < 第k片末端 AND end_mm > 第1片起点`）只取回与实裁跨度半开相交的疵段；卷头已入账前缀、未裁片/卷尾的无关疵段不扫描；`cut_count=0` 完全不查疵（`tests` 中用 SQLite trace 断言零缺陷查询） |
| **请求前已入账的新疵参与判废** | 查疵在交回事务内即时执行，发单后至请求前任何时刻补报的疵段只要与实裁片相交即判废；端点相接（半开）不算命中 |
| **同一疵段命中多片，每片明细都列出** | 逐片独立做半开相交判断，`cut_results[].overlapping_defects` 对每个判废片列出全部命中疵段（不去重、不只记首个），顺序按 `start_mm, id` |
| 同卷只留一张未交回的单 | 发单前查 `status='open'` 的单，存在即 409 `open_order_exists` 并带回该单 |
| 重启后仍可交回 | 全部状态在 SQLite 文件；容器卷持久化；pytest 与真实 uvicorn 杀进程重启均验证（见第 6 节） |
| 原样重报返回原结果 | 双保险幂等：`idempotency_key` 唯一键 + 请求体指纹；重放返回首次响应快照与响应头 `X-Idempotent-Replay: true`，不重复推进/记账；不同内容重报已交回单 → 409 |
| 发单后仍可给尚未入账的布段报疵 | `POST /api/rolls/{ref}/defects` 随时登记；响应给出与已入账前缀 `[0, head_mm)` 的相交标志、当前未交回单中受风险的计划位 |
| 回报列出还缺哪些片 | 响应 `still_missing[]`（含 `reason`: `not_cut_in_this_report` / `cut_but_hit_defect` / `pending`）与 `still_missing_codes`；回包字段与 `cut_results` 明细顺序（按 `seq` 升序）与原接口完全一致 |
| 交回写入失败保留旧账，可凭原单再报 | 交回的全部 UPDATE/INSERT 在 `get_conn` 同一事务内，异常整体 rollback：单据保持 `open`、卷头与 patch 状态不变、不写 `cut_report`；客户端用原请求体重试即可（有专项测试注入 `datetime()` 故障验证） |
| 老 SQLite 数据卷平滑升级 | 新索引 `idx_defect_roll_span` 用 `CREATE INDEX IF NOT EXISTS` 幂等补建，不改表结构；升级前领的 open 单重启后可直接交回（TestClient 与真实 uvicorn+老库文件两种方式均实测，见第 6 节） |
| 卷头推进到最后一片的末端，零片不推进 | `k>0` 时 `head_mm = lines[k-1].cut_end_mm`；`k=0` 保持不变；响应含 `head_mm_before/after/advance_mm` |
| 遇到新疵段的已裁片仍算缺片 | 两条路径都覆盖：① 交回时按**最新**疵段判定，命中的已裁片 `cut_status=spoiled`、patch 回 `pending`；② 交回后才补报的疵段由对账逻辑把命中的 `cut_ok` 行改判 spoiled 并回退 patch |
| 下次从剩卷再排，排不齐也保留已裁进度 | 新单以 `head_mm` 为游标只排 `[head, L)`；422 失败不写单；已 done 片与 head 保留（有专门测试 `test_layout_failure_keeps_cut_progress`） |
| Docker Compose 启动，在 /docs 演示 | `Dockerfile` + `docker-compose.yml`（端口 8000、命名卷、healthcheck）；启动自动播种示范卷 `DEMO-STRIPE-01`（12000mm / 周期 240 / 2 疵段 / 6 缺片） |

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 应用、路由、统一错误、/ 导航页、lifespan 播种
│   ├── db.py          # SQLite 连接、schema、请求级事务依赖
│   ├── schemas.py     # Pydantic v2 严格整数请求模型与校验
│   ├── layout.py      # 相位对齐排程求解器（跳疵候选 + 置换 DFS + 记忆化）
│   ├── service.py     # 业务事务：建卷/排单/报疵对账/回报幂等/事件
│   └── seed.py        # 启动示范卷 DEMO-STRIPE-01
├── tests/
│   ├── conftest.py
│   ├── test_layout.py     # 求解器单测 + 120 组随机小例与暴力枚举对拍
│   ├── test_api_flow.py   # 全流程 API/幂等/重启/故障保留测试
│   └── test_report_optimization.py # 交回查疵范围/端点相接/同疵多片/写失败回滚/老卷升级
├── scripts/
│   ├── demo_flow.py    # 对活服务的 35 项端到端断言（纯标准库）
│   └── demo_report_optimization.py # 交回优化专项 35 项活服务断言
├── Dockerfile
├── docker-compose.yml
├── requirements.txt       # 运行依赖（锁定版本）
├── requirements-dev.txt   # 额外 pytest/httpx
├── .dockerignore / .gitignore
└── README.md
```

---

## 3. Docker Compose 启动（推荐交付方式）

```bash
docker compose up --build
# 或后台运行：docker compose up -d --build
```

启动后：

- 接口文档：<http://localhost:8000/docs>
- 导航页：<http://localhost:8000/>
- 健康检查：<http://localhost:8000/healthz>

数据库在命名卷 `cutting-data` 内的 `/data/cutting.db`；`docker compose restart` /
`docker compose up --force-recreate` / 重启主机后数据都在。彻底重置演示数据：

```bash
docker compose down -v     # 删除命名卷，下次启动重新播种 DEMO-STRIPE-01
```

> 端口可在 `docker-compose.yml` 的 `ports` 修改；服务监听容器内 8000。

### 在 /docs 里的演示路径

1. `GET /api/rolls/DEMO-STRIPE-01` —— 看播种的一卷布（6 片缺片、2 疵段）。
2. `POST /api/rolls/DEMO-STRIPE-01/orders`，body 选 `{}` —— 排齐发单，复制返回的 `order_no` 与各线位置。
3. `POST /api/rolls/DEMO-STRIPE-01/defects` —— 发单后补一个疵段（可填某条 line 的
   `cut_start_mm/cut_end_mm` 制造“新疵命中计划片”）。
4. `POST /api/orders/{order_no}/reports`，body 如 `{"cut_count": 3}` —— 看 `still_missing`
   与 `roll.head_mm_after`；服务只按这 3 片的裁位查疵（可先在卷头前缀或未裁片区域
   补疵，观察它们不出现在 `overlapping_defects` 中）。试一次 `{"cut_count": 0}`，
   卷头不推进且不产生查疵。
5. 再发一次同样的回报 —— 看到响应头 `X-Idempotent-Replay: true` 且 body 与首次一致。
6. `POST /api/rolls/DEMO-STRIPE-01/orders` —— 从新卷头对仍缺片重排。

---

## 4. 命令行全流程示例

```bash
BASE=http://localhost:8000

# 1) 录入一卷布
curl -s -X POST "$BASE/api/rolls" -H 'Content-Type: application/json' -d '{
  "code": "ROLL-001", "length_mm": 12000, "period_mm": 240,
  "defects": [{"start_mm": 2400, "end_mm": 3000, "note": "脏污"}],
  "patches": [
    {"code": "CP-01", "length_mm": 600, "phase_mm": 0},
    {"code": "CP-02", "length_mm": 480, "phase_mm": 120}
  ]
}'

# 2) 排齐发单
ORDER=$(curl -s -X POST "$BASE/api/rolls/ROLL-001/orders" -H 'Content-Type: application/json' -d '{}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_no"])')
echo "order=$ORDER"

# 3) 发单后补报疵段（坐标可取自上一步某条 lines 的裁切区间）
curl -s -X POST "$BASE/api/rolls/ROLL-001/defects" -H 'Content-Type: application/json' \
  -d '{"start_mm": 480, "end_mm": 960, "note": "新疵"}'

# 4) 凭单号报前 1 片已裁（可带幂等键）
curl -s -D - -X POST "$BASE/api/orders/$ORDER/reports" -H 'Content-Type: application/json' \
  -d '{"cut_count": 1, "idempotency_key": "worker-20261204-001"}'

# 5) 原样重报 → 原结果 + X-Idempotent-Replay: true
curl -s -D - -X POST "$BASE/api/orders/$ORDER/reports" -H 'Content-Type: application/json' \
  -d '{"cut_count": 1, "idempotency_key": "worker-20261204-001"}'

# 6) 查看台账/事件
curl -s "$BASE/api/rolls/ROLL-001"
curl -s "$BASE/api/rolls/ROLL-001/events"
```

或直接跑自带脚本（会自建 `FLOW-<时间戳>` 卷并断言 35 项）：

```bash
python3 scripts/demo_flow.py http://localhost:8000
```

---

## 5. 排程算法与状态模型

### 几何

- 所有坐标为距卷头的整数毫米；区间半开 `[start, end)`，端点相接不算重叠
  （例如裁片 `[0,100)` 与疵段 `[100,200)` 相容）。
- 相位：`x mod P == s`。候选起点为 `s + kP` 中满足游标/边界的点。
- 卷头 `head_mm` 是交回报推进的裁切前沿；新单只使用 `[head_mm, L)`。

### 求解（`app/layout.py`）

对每个候选起点做疵段相交检查；找“最早可行起点”时用**跳疵**：当前候选被疵段
`[d0,d1)` 挡住后，直接跳到 `>= d1` 的第一个同相位点（中间的同相位候选必然都
与该疵段相交），避免大卷长/小周期下逐毫米枚举。

放置采用“从左到右 + 置换 DFS”：对任一给定的放片顺序，每片取最早可行起点是占优的
（起点越早末端越早）；DFS 枚举“下一片放谁”的全部置换，并用
`(剩余片集合, 当前游标)` 记忆化失败状态。缺片 ≤10，且首轮启发式（最早末端优先）
在常见数据上一次命中。求解器正确性由 `tests/test_layout.py` 中 120 组随机小例
与 `itertools` 暴力枚举对拍保证（有解必找到、无解必判失败、找到的排法逐条校验）。

### 状态

- `roll.head_mm`：卷头位置（随非零回报前进，单调不减）。
- `patch.status`：`pending`（仍缺）/ `done`（已合格裁回且未被新疵判废）。
- `cutting_order.status`：`open`（未交回，同卷唯一）/ `returned`（已交回）。
- `order_line.cut_status`：`planned` / `cut_ok` / `spoiled`。
- `cut_report`：每单至多一条回报，存幂等键、请求指纹与**首次响应快照 JSON**；
  重放直接返回快照。
- `defect` 索引：`idx_defect_roll(roll_id)` 与 `idx_defect_roll_span(roll_id, start_mm)`；
  后者服务交回的跨度查疵（`IF NOT EXISTS` 幂等，老卷重启自动补建，无需手工迁移）。
- 交回查疵范围：只取与“前 k 片整体跨度 `[lines[0].cut_start_mm, lines[k-1].cut_end_mm)`”
  半开相交的疵段（`k=0` 不查），再逐片做半开相交判定；半开语义保证端点相接不命中。

### 错误码

| HTTP | code | 含义 |
| --- | --- | --- |
| 404 | `roll_not_found` / `order_not_found` / `patch_not_found` | 引用不存在 |
| 409 | `roll_code_exists` | 布卷编号重复 |
| 409 | `open_order_exists` | 同卷已有未交回单（details 带该单） |
| 409 | `order_already_returned` | 已交回单收到不同内容的回报 |
| 409 | `idempotency_key_conflict` / `patch_not_pending` | 幂等键跨单复用 / 选了已完成片 |
| 400 | `no_pending_patches` / `empty_patch_selection` | 没有待补片等 |
| 422 | `validation_error` | 整数/范围/跨字段校验失败（details 逐字段） |
| 422 | `layout_unalignable` | 排不齐（details.diagnostics 含单片阻塞原因/搜索统计） |
| 422 | `cut_count_exceeds_lines` / `defect_out_of_roll` | 回报数量越界 / 疵段越界 |

---

## 6. 自测与实测结果（交付前核对）

### 自动化测试

使用项目自带 venv（Python 3.11.2）安装 `requirements-dev.txt` 后：

```bash
.venv/bin/python -m pytest -q
# 结果：156 passed（约 2s）
```

覆盖：

- 排程：相位对齐、半开端点、跳疵、双片首尾相接、卷头游标、全覆盖疵段/余长不足
  判失败、**120 组随机实例与暴力枚举对拍**、10 片性能与合法性；
- API：录入校验（严格整数、≤10 片、相位/疵段边界）、种子与 /docs/openapi、
  发单位置不变量、同卷唯一未交回单、子集发单、部分回报+卷头推进+无键/有键幂等重放、
  零片不推进、超量回报、发单后报疵判废并重排、交回后报疵回退 done 片、
  排不齐保留进度与审计事件、事件流水、**SQLite 文件级“重启”后状态与重放**；
- 交回优化专项（`test_report_optimization.py`，8 个用例）：
  报零片不产生任何 defect 查询（SQLite trace 断言）、部分交回只有一条带跨度谓词的
  查疵 SQL、卷头前缀/未裁片疵段不命中、端点相接不算命中（压 1mm 才算）、
  同一疵段覆盖多片时每片明细都列出、一片命中两疵两段都列出、
  疵账增多前后两次部分交回对比、注入写故障验证整单回滚且原单可再报、
  用升级前 schema 的老数据卷启动后老 open 单直接交回且索引自动补建。

### 活服务端到端脚本

```bash
CUTTING_DB=./data/local.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
/usr/bin/python3 scripts/demo_flow.py http://127.0.0.1:8000
# 结果：===== 结果：35 项检查，0 项失败 ===== 🎉
.venv/bin/python scripts/demo_report_optimization.py http://127.0.0.1:8000
# 结果：===== 结果：35 项检查，0 项失败 ===== 🎉
```

`demo_report_optimization.py` 实测的交回优化链路（三个独立卷）：

1. **疵账增多前后的部分交回对比**：卷 A 无疵发单 → 报前 2 片全部合格、卷头推进；
   剩卷发第二单 → **发单后补疵**（覆盖第二单第 1 片）并再放两条无关疵
   （第一片起点之前的卷头前缀疵、未裁片上的疵）→ 报前 1 片仅新疵命中判废、
   无关疵零命中，卷头按实裁推进、判废片列入 `still_missing`；两次交回原样重报均逐字返回首次回包。
2. **报零片不查疵**：卷 B 零片回报卷头不动、缺片原因 `not_cut_in_this_report`、
   可幂等重放；与裁片两端点相接的疵段不判废（同单不同 `cut_count` 重报按 409 旧账保留）。
3. **同一疵段命中多片**：卷 C 一个 `[0,900)` 疵段覆盖首尾相接的 3 片，
   三片全部判废且每片 `overlapping_defects` 都列出同一疵段 id，卷头仍推进到 900。
4. 台账核对：合格片保持 `done`、卷头累计推进、两张裁单历史与事件流水完整。

脚本实测跑出的排位示例（FLOW 卷，P=240，疵段 `[2400,3000)`、`[7200,7680)`，
发单后又对 seq=2 的 CP-01 区间补了疵）：

```
seq=1 CP-03 [60, 420)    phase=60   start mod 240 = 60
seq=2 CP-01 [480, 1080)  phase=0    start mod 240 = 0   ← 发单后新疵覆盖，回报判 spoiled
seq=3 CP-02 [1080,1560) phase=120  start mod 240 = 120
seq=4 CP-04 [1620,2340)  phase=180  start mod 240 = 180
```

报前 3 片后：卷头 `0 → 1560`（第 3 片末端）；仍缺 `CP-01`(cut_but_hit_defect) 与
`CP-04`(not_cut_in_this_report)。重排 2 片得到
`CP-01 [1680,2280)`、`CP-04 [3060,3780)`（后者在 `[2400,3000)` 疵段后自动跳到 3060）；
零片回报卷头保持 1560；再报 `[1560,12000)` 全覆盖疵段后发单返回 422，
台账中卷头仍是 1560、CP-03/CP-02 仍 done、裁单数不增加。

### 真实进程重启验证（非 TestClient）

1. 建 `RESTART-LIVE` 卷→发单→带 `idempotency_key=live-restart-key-001` 报 1 片
   （head 300，剩 R2）；`kill` uvicorn 进程后用**同一 SQLite 文件**启动新进程；
   重放同一回报：HTTP 200、响应头 `x-idempotent-replay: true`、响应体与首次
   **逐字节相同**，台账 head=300、R1=done/R2=pending。
2. 建 `RESTART-OPEN` 卷并发单（保持 open）；杀掉服务进程再启动；对重启前的
   未交回单 `CD-20261204-R004-01` 报 `cut_count=1`：200，卷头 `0 → 225`，
   O2 合格、O1 仍缺 —— “重启后仍可交回”成立。
3. **老数据卷升级实测（本次优化新增）**：用“升级前”建表语句手工构造
   `/tmp/legacyvol/cutting.db`（只有旧索引 `idx_defect_roll`、无
   `idx_defect_roll_span`），内置 open 单 `CD-LEGACY-LIVE`（L1 `[0,240)`、
   L2 `[240,480)`）与老账疵段 `[300,400)`；用新版本 uvicorn 指向该文件启动：
   启动后 `PRAGMA index_list(defect)` 显示新索引已幂等补建、既有数据无损；
   直接对老单报 `cut_count=2` → 200，L1 合格、L2 被老账疵段判废、卷头
   `0 → 480`；原样重报带 `X-Idempotent-Replay: true` 且回包逐字一致；
   台账 L1=done / L2=pending。即“升级前领的单可直接交回”在真实进程下成立。

### 交付前改动核对

- 全部为新增文件（`git status` 仅显示 `.dockerignore/.gitignore/Dockerfile/
  docker-compose.yml/requirements*.txt/app/ tests/ scripts/ README.md`）；
  `.venv/`、`data/`、`__pycache__/`、`.pytest_cache/` 均已被 `.gitignore` 忽略。
- 自测中发现并修复的问题：①  lifespan 误用 yield 依赖生成器导致连接被提前关闭、
  种子未写入（改为独立连接）；② 事件明细误用不存在的 `Placement.seq`；
  ③ 回报原因分类使用了 UPDATE 前的行快照（改为以本次处理结果映射）；
  ④ 排不齐审计事件随请求异常回滚（提交审计后再抛 422）。修复后 148 测试 + 35 脚本检查全绿。

---

## 7. 本地开发（无 Docker 时）

```bash
python3 -m venv .venv
# 若系统 Python 缺 ensurepip（如 Debian 拆包），可用 get-pip.py 引导：
#   .venv/bin/python /tmp/get-pip.py
.venv/bin/pip install -r requirements-dev.txt
CUTTING_DB=./data/dev.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
.venv/bin/python -m pytest -q
```

---

## 8. 待补项 / 已知限制

1. **Docker 构建未在本沙箱实跑**：该环境没有 `docker`/`dockerd`/`podman` 等容器
   运行时，也无 root 安装；已用与 `Dockerfile` 相同的启动命令
   （`uvicorn app.main:app --host 0.0.0.0 --port 8000`）、`requirements.txt`
   锁定的同一批依赖在 Python 3.11 虚拟环境完成全部功能与重启实测，
   `docker-compose.yml` 已通过 YAML 解析与字段核对。在具备 Docker 的交付环境执行
   `docker compose up --build` 即可（基础镜像 `python:3.11-slim`，依赖均有
   cp311/cp312 manylinux wheel）。
2. 未加认证/授权与多用户审计人字段；当前定位为车间内网工具，接口完全开放，
   事件流记录动作但不记录操作人。如需可在 `main.py` 加 API Key/OAuth 中间件与
   `operator` 字段。
3. 相位基准固定为“卷头坐标 0 = 花纹周期相位 0”。若现场卷头与花纹起点存在固定
   偏移，需要在录入时增加 `phase_origin_mm` 并把判据改为
   `(cut_start - origin) mod P == phase`（当前需求字段未包含该偏移）。
4. 疵段区间采用半开整数毫米；若现场工单用闭区间 `[a,b]` 描述，录入时应把 `end_mm`
   传为“最后一个被覆盖的毫米坐标 + 1”。
5. 排程为确定性精确回溯（≤10 片），随机对拍规模较小；若未来允许更多缺片或
   百万毫米级卷长，可改用 CP-SAT/OR-Tools 或带候选剪枝的 CSP。
6. 未做前端页面（需求指定在 `/docs` 演示）；`/` 仅为导航页。如需车间触屏界面，
   可在现有 API 上加静态 SPA。
7. 交回查疵的跨度谓词以“前 k 片整体外包跨度”为 SQL 过滤条件，跨度内间隙
   （片与片之间）的疵段会被取回再由逐片半开判定排除；由于 lines 按位置升序且
   片数 ≤10，取回行数仍只与实裁邻域疵段数相关，不触碰卷头前缀与未裁片区域。
8. 写故障回滚测试通过覆盖 SQLite `datetime()` 函数模拟；磁盘满/IO 错误等真实
   故障路径依赖同一事务机制（`get_conn` 异常即 rollback），未做物理注入实测。
