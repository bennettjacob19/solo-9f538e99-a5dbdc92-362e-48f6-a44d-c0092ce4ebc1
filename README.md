# PFC 单出口：暂停 / 隔离 / 恢复演练 + XOFF 缓冲余量试算（FastAPI + Docker Compose）

面向值班员的单出口离散拍演练：当存储流量被 PFC 长时间暂停时，用可操作的 API 模拟
「**持续暂停 + 存储积压满设定拍数 → 隔离该优先级 → 拒收新存储帧 / 丢弃积压腾位 →
连续无暂停满恢复拍数 → 恢复收发**」的完整决策闭环。所有帧的拒收、丢弃、发送都有编号级记录。

v1.1 新增 **XOFF 缓冲余量试算**：值班员在 <http://localhost:8000/docs> 用**当前出口状态**
填写待发存储帧数（1～2000）、触发 XOFF 的总占用水位（1～当前总容量）与数据/信号传播拍数
（各 1～1000），即可独立试算「上游在收到 XOFF 前还会发多少帧、水位何时触及、XOFF 何时
发出与生效、信号在途期间上游发了几帧、是否出现满缓存拒收」，详见[第 6 节](#6-xoff-缓冲余量试算信号跨拍--满缓存拒收)。

启动后打开 **<http://localhost:8000/docs>** 即可在 Swagger UI 中设置参数、提交帧、推进拍数，
以及在「XOFF 缓冲试算」分组里直接 Try it out。

---

## 1. 模型与规则

- **单出口、逐拍推进**：每拍最多发送一帧。
- **两级帧**：
  - `storage` 存储帧：受存储级 PFC 暂停与隔离状态约束；
  - `management` 管理帧：严格优先，不受 PFC 暂停影响。
- **调度顺序**：每拍先取管理队列队首；管理队列为空时，若处于正常态且存储级未暂停，
  才取存储队列队首。同级严格按入队顺序 FIFO（与帧编号大小无关）。
- **共享总缓存**：`buffer_capacity` 是两级占用合计的硬上限，任何时刻
  `storage_queued + management_queued <= buffer_capacity`。
- **触发隔离**：正常态下，某一拍同时满足「存储级暂停生效」且「存储队列有积压」时，
  触发等待拍数 `trigger_progress += 1`；任一条件不满足则清零。累计满 `trigger_ticks`
  拍即在**拍末**进入 `isolated`。
  - **暂停续延 / 续期不打断连续性**：在暂停未中断时再次调用暂停接口是「续延」，
    剩余拍数累加，已等待的触发拍数沿用。
  - 显式恢复或限时暂停用尽会打断连续性，等待计数清零。
- **隔离处置**：
  - 隔离态提交的新存储帧一律拒收（记录 `rejected / isolated`，HTTP 200，帧记录可查）；
  - 仅隔离态允许调用丢弃接口，按 FIFO 丢弃最老 N 帧或按编号丢弃积压存储帧，
    记录 `dropped / isolated_backlog_reclaim`，释放缓存；
  - **隔离前绝不丢弃已接收帧**（丢弃接口在正常态返回 409）。
- **恢复**：隔离态下逐拍观察，某拍存储级无暂停则 `recovery_progress += 1`，
  暂停生效则立即清零；连续满 `recovery_ticks` 拍后拍末回到 `normal`，
  下一拍起恢复存储帧收发。**恢复观察期内再次暂停，恢复时间重新计算。**
- **拍内顺序**（离散事件约定）：① 拍号 +1、判定本拍暂停是否生效 →
  ② 调度发送至多一帧 → ③ 限时暂停倒计时 → ④ 触发/恢复状态机迁移。
  因此状态在拍末切换，恢复完成后的下一拍才发送存储帧。

> 说明：帧提交接口对「策略拒收」返回 HTTP 200 且帧记录 `status="rejected"`，
> 保证演练流程不中断、拒收可查询；帧编号重复等调用错误返回 409。

## 2. 用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录（含 docker-compose.yml）
docker compose up --build -d

# 查看日志 / 健康状态
docker compose logs -f pfc-drill
docker compose ps

# 打开 Swagger 文档
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
#   http://localhost:8000/health

# 停止
docker compose down
```

镜像基于 `python:3.11-slim-bookworm`，依赖见 `requirements.txt`（已锁定实测版本），
容器以非 root 用户运行并带 `HEALTHCHECK`。

在容器内运行核心自测（含「暂停续期沿用拍数」「恢复中再次暂停」两个必测场景，
以及「XOFF 信号跨拍」「满缓存拒收 / 隔离拒收另计」「接单状态接续且原会话不变」
共 8 个场景、**145 项断言**）：

```bash
docker compose --profile selftest run --rm selftest
```

## 3. 本地开发与测试（无 Docker 时）

需要 Python 3.11+，安装依赖：

```bash
python3 -m pip install -r requirements.txt          # 运行服务
python3 -m pip install -r requirements-dev.txt     # 可选：pytest / httpx / pyyaml
```

启动服务：

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
# 或：python3 -m uvicorn app.main:app --port 8000
```

自测：

```bash
python3 scripts/self_test.py            # 核心状态机 + XOFF 试算 145 项断言，仅用标准库
python3 -m pytest tests/ -q             # FastAPI 接口层 18 项测试（含 9 项 XOFF，需 requirements-dev）
python3 scripts/api_smoke.py http://127.0.0.1:8000   # 对运行中的服务做 102 项 HTTP 冒烟（含 XOFF 全时序）
```

## 4. API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 重定向到 `/docs` |
| GET | `/health` | 健康检查 |
| GET | `/config` | 读取当前参数 |
| PUT | `/config` | 设置 `buffer_capacity` / `trigger_ticks` / `recovery_ticks`（返回完整快照） |
| POST | `/reset` | 重置会话（可在 body 带 `config` 同时写入参数） |
| POST | `/frames` | 提交单帧 `{number, kind}`，`kind` 为 `storage` / `management` |
| POST | `/frames/batch` | 批量提交 `{frames: [...]}` |
| GET | `/frames` | 帧记录，可按 `kind` / `status` / `number` 过滤 |
| GET | `/frames/{number}` | 单帧完整记录 |
| POST | `/storage/pause` | 设定/续延存储级暂停 `{duration_ticks?: n}`；省略/null = 无限暂停 |
| POST | `/storage/resume` | 显式解除存储级暂停 |
| POST | `/tick?count=1` | 推进拍（默认 1 拍，可连推最多 1000 拍），返回每拍报告与快照 |
| POST | `/isolation/discard-storage` | 隔离态丢弃积压：`{count?: n}`（最老 N）或 `{numbers: [...]}`；都省略 = 全部 |
| **POST** | **`/xoff/trial`** | **XOFF 缓冲余量试算（body）**：`{pending_frames(1~2000), watermark(1~当前容量), data_propagation_ticks(1~1000), signal_propagation_ticks(1~1000)}`；按当前状态深拷贝独立推演，返回起点/XOFF 发出/生效拍号、在途发帧数、首个满缓存拒收与逐拍 trace |
| **GET** | **`/xoff/trial`** | 同上，参数走 query string（`?pending_frames=&watermark=&data_propagation_ticks=&signal_propagation_ticks=`），便于 curl / 冒烟 |
| GET | `/state` | 隔离状态、暂停状态、两级占用、队列编号、计时进度、计数、上一拍报告 |
| GET | `/events?limit=200` | 事件时间线（暂停、发送、拒收、丢弃、触发、恢复、重置等） |

帧记录字段：`number, kind, submit_seq, status(queued|sent|rejected|dropped),
submitted_tick, resolved_tick, reason, detail`。
拒收原因：`isolated`（隔离中拒收存储帧）、`buffer_full`（总缓存满）；
丢弃原因：`isolated_backlog_reclaim`。

入参字段名做了兼容：帧编号接受 `number|id|frame_number|frame_id|frame_no`；
帧级别接受 `kind|type|class|traffic_class|priority|level`，值支持
`storage/存储`、`management/管理/mgmt/control` 等写法。

XOFF 试算入参同样做了宽松别名：待发帧数接受
`pending_frames|pending_storage_frames|pending|frames_to_send|upstream_frames|frame_count|待发存储帧数`；
水位接受 `watermark|xoff_watermark|xoff_threshold|threshold|occupancy_watermark|水位`；
数据传播接受 `data_propagation_ticks|data_delay_ticks|data_delay|data_prop_ticks|数据传播拍数`；
信号传播接受 `signal_propagation_ticks|signal_delay_ticks|signal_delay|xoff_propagation_ticks|信号传播拍数`。

## 5. 演练操作手册（curl 全流程）

```bash
BASE=http://localhost:8000

# 0) 干净开局：总缓存 8 帧，触发需 3 拍，恢复需 3 拍
curl -s -X POST "$BASE/reset" -H 'Content-Type: application/json' \
  -d '{"config":{"buffer_capacity":8,"trigger_ticks":3,"recovery_ticks":3}}' >/dev/null

# 1) 提交带编号的存储帧与管理帧
for n in 1 2 3 4; do
  curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
    -d "{\"number\":$n,\"kind\":\"storage\"}" >/dev/null
done
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
  -d '{"number":100,"kind":"management"}'

# 2) 设定存储级暂停 2 拍，逐拍推进（前 2 拍等待进度 1->2，暂停在第 2 拍末用尽）
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":2}'
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.trigger_progress = 1
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.trigger_progress = 2

# 3) 续延暂停 5 拍 —— 已等的 2 拍沿用；第 3 个条件拍（总第 3 拍）触发隔离
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":5}'
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # isolation_after = isolated
curl -s "$BASE/state" | python3 -m json.tool

# 4) 隔离中：新存储帧被拒收；丢弃最老积压 #1 腾位
curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
  -d '{"number":5,"kind":"storage"}'                  # status=rejected, reason=isolated
curl -s -X POST "$BASE/isolation/discard-storage" -H 'Content-Type: application/json' \
  -d '{"count":1}'                                    # discarded_numbers=[1]

# 5) 管理帧不受存储占位影响：下一拍严格优先发送 #100
curl -s -X POST "$BASE/tick" | python3 -m json.tool   # report.sent.number = 100

# 6) 恢复观察：解除暂停，连续 2 拍无暂停（进度 1->2，未满 3）
curl -s -X POST "$BASE/storage/resume"
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; print(json.load(sys.stdin)["reports"][0]["recovery_progress"])'

# 7) 恢复中再次暂停 -> 恢复计数清零；重新解除后连续 3 拍才恢复
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":3}'
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; r=json.load(sys.stdin)["reports"][0]; print(r["recovery_progress"], r["isolation_after"])'
curl -s -X POST "$BASE/storage/resume" >/dev/null
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" >/dev/null
curl -s -X POST "$BASE/tick" | python3 -c 'import sys,json; r=json.load(sys.stdin)["reports"][0]; print(r["recovery_progress"], r["isolation_after"])'  # 3 isolated->normal

# 8) 恢复后下一拍发送剩余最老存储帧 #2
curl -s -X POST "$BASE/tick" | python3 -m json.tool

# 9) 查记录：拒收 / 丢弃 / 发送
curl -s "$BASE/frames?status=rejected" | python3 -m json.tool
curl -s "$BASE/frames?status=dropped"  | python3 -m json.tool
curl -s "$BASE/frames?status=sent"     | python3 -m json.tool
curl -s "$BASE/events?limit=500"       | python3 -m json.tool
```

## 6. XOFF 缓冲余量试算（信号跨拍 / 满缓存拒收）

值班员需要回答的问题：**「上游在收到 XOFF 之前还会发帧，按当前出口状态和两条传播
拍数，缓冲会不会满、XOFF 第几拍发出/生效、在途还要灌进来几帧、有没有帧被满缓存
拒收？」** `POST /xoff/trial` 用接单瞬间的真实会话状态做一次**只读读算**：引擎先
`deepcopy` 当前 `Simulation`（队列、配置、暂停剩余、触发/恢复进度、隔离状态、拍号
全部快照），在副本上跑完整时序；全局 `sim` 与原演练不受任何影响，试算后仍可照常
`POST /frames` 与 `POST /tick`（接口响应 `live_session.unchanged=true` 可核对）。

### 6.1 离散时序约定（与代码、自测、冒烟完全一致）

- **拍号坐标**：与 `GET /state` 的 `tick` 同坐标。接单时原会话已完成 `T0 = state.tick`
  拍，报告 `start_tick = T0`；试算第 k 拍对应绝对拍号 `T = T0 + k`，副本经同一个
  `Simulation.advance_tick()` 推进，暂停倒计时与隔离/恢复状态机**从该时点接续**。
- **上游发送**：待发 `N` 个存储帧，上游序号 `u=1..N` 按发送顺序编号；上游每拍发
  一帧，首帧在起点后的第一拍（`T0+1`）发出，实际发出帧的发送拍为连续的
  `send_tick = T0 + u`。
- **数据传播**：数据拍数 `D`（1～1000），发送拍 `s` 的帧在到达拍 `a = s + D` 的
  **接收阶段**到达出口（`D≥1` 必跨拍）。
- **每拍顺序**（严格按需求）：① 接收本拍到达帧并按**原准入规则**入队/拒收
  （隔离态 storage → `rejected/isolated`；否则两级合计 ≥ 容量 → `rejected/buffer_full`；
  其余入存储队列）→ ② 调用原 `advance_tick()` 推进出口（每拍至多一帧、管理优先、
  FIFO、暂停倒计时、触发/恢复拍末迁移）→ ③ 上游本拍发送一帧（若未停且仍有待发）
  → ④ 拍末按两级总占用判定水位。
- **XOFF 发出**：起点总占用 `O0 ≥ W`（水位 `W`，1～当前容量）→ 起点边界即发，
  `xoff_issue_tick = T0`，`issue_basis="start_reached_watermark"`；否则首个
  「拍末占用 ≥ W」的拍 `X` 在拍末发出，`xoff_issue_tick = X`，
  `issue_basis="first_cross_at_tick_end"`；若上游发完且到达清空仍未触及水位，
  则不发 XOFF（两个拍号为 `null`，`issue_basis="never_reached_watermark"`）。
- **信号传播与停发**：信号拍数 `S`（1～1000），`xoff_effective_tick = X + S` 为
  XOFF 到达上游的生效拍；**生效拍当拍上游即停发**（该拍不产生发送），此前已发的数据
  帧仍按 `send_tick + D` 照常到达、照常准入/拒收。
- **在途发帧计数**：`frames_sent_during_signal_transit` 按发送台账严格计
  `issue_tick < send_tick < effective_tick` 的实际发送帧。发出当拍的上游发送发生在
  拍末水位判定之前，不计入；生效拍当拍停发，台账中不存在该拍发送。
- **结束条件**：上游发完 N 帧**或**已被 XOFF 停发，并且所有已发数据帧都已到达处理、
  XOFF 信号（若发出）已生效；报告 `completed_tick`。
- **拒收报告**：满缓存拒收列出 `first_buffer_full_rejection = {upstream_seq, arrival_tick}`
  （首个）及完整 `buffer_full_rejections` 列表；隔离拒收在
  `isolated_rejected_count` / `arrivals.isolated_rejections` **另计**，不混入满缓存。

响应还包含 `params`、`snapshot_at_order`（含 `buffer_margin_frames = 容量-O0`、
`margin_to_watermark = W-O0`）、`xoff`（含偏移拍号、发出/生效时占用）、
`upstream.send_ledger`（每帧发送拍/到达拍）、`arrivals.arrival_ledger` 与
`trace`（逐拍：到达处置、出口发送/暂停/隔离/进度、上游发送、XOFF 事件、拍末占用），
可在 /docs 响应里逐步核对。

### 6.2 curl 示例与一组手算可复现的数字

```bash
BASE=http://localhost:8000

# 干净开局：总缓存 10；把触发隔离拍数调到 100000，避免短试算内状态机迁移干扰本算例
curl -s -X POST "$BASE/reset" -H 'Content-Type: application/json' \
  -d '{"config":{"buffer_capacity":10,"trigger_ticks":100000,"recovery_ticks":3}}' >/dev/null

# 当前出口已有 4 个存储帧，并设定无限存储暂停（出口不发存储帧，占用只随到达增长）
for n in 1 2 3 4; do
  curl -s -X POST "$BASE/frames" -H 'Content-Type: application/json' \
    -d "{\"number\":$n,\"kind\":\"storage\"}" >/dev/null
done
curl -s -X POST "$BASE/storage/pause" -H 'Content-Type: application/json' -d '{"duration_ticks":null}' >/dev/null

# 待发 10 帧、水位 6、数据传播 1 拍、信号传播 3 拍
curl -s -X POST "$BASE/xoff/trial" -H 'Content-Type: application/json' \
  -d '{"pending_frames":10,"watermark":6,
       "data_propagation_ticks":1,"signal_propagation_ticks":3}' \
  | python3 -m json.tool

# GET 版本（等价）
curl -s "$BASE/xoff/trial?pending_frames=10&watermark=6&data_propagation_ticks=1&signal_propagation_ticks=3" \
  | python3 -m json.tool
```

该算例的手算时序（`T0=0`）与接口/自测/冒烟一致：

| 拍 T | 接收到达 | 出口推进（暂停） | 上游发送 | 拍末占用 | XOFF |
| --- | --- | --- | --- | --- | --- |
| 1 | — | 不发 | u1（→T2 到） | 4 | — |
| 2 | u1 准入 | 不发 | u2（→T3 到） | 5 | — |
| 3 | u2 准入 | 不发 | u3（→T4 到） | **6** | **拍末发出，issue=3，effective=6** |
| 4 | u3 准入 | 不发 | u4（→T5 到） | 7 | 信号在途 |
| 5 | u4 准入 | 不发 | u5（→T6 到） | 8 | 信号在途 |
| 6 | u5 准入（已发帧照常到达） | 不发 | **XOFF 到达当拍停发（无 u6）** | 9 | **生效=6** |

结论字段：`start_tick=0`、`xoff_issue_tick=3`、`xoff_effective_tick=6`、
`frames_sent_during_signal_transit=2`（u4、u5）、上游实发 5 帧、
`first_buffer_full_rejection=null`（峰值 9/10，无拒收）、`completed_tick=6`；
试算后 `GET /state` 仍是 tick=0、占用 4、normal（原演练未被改动）。

满缓存拒收的最小算例：容量 4、起点 4 帧占满、`W=4,D=1,S=2,N=6` → 起点即发 XOFF
（issue=0/effective=2）；u1 在 T2 到达时 `4/4` 满，**首个被拒帧
`{upstream_seq:1, arrival_tick:2}`**，同拍 XOFF 生效停发。隔离接单算例见
`scripts/self_test.py` 场景 8 与 `tests/test_xoff_trial.py`
`test_xoff_isolated_rejections_counted_separately_and_live_continues`。

> 说明：试算会忠实跑接单配置下的隔离/恢复状态机。例如接单时 `trigger_ticks=3`
> 且无限暂停、积压持续，试算可能在第 3 拍末进入隔离，此后到达的上游存储帧按
> `isolated` 拒收并单独计数（占用不再增长，水位可能因此始终不达）——这正是
> 「按接单时的配置、暂停和隔离状态单独试算，计时从该时点接续」的预期行为。

## 7. 目录结构

```
.
├── Dockerfile                # python:3.11-slim + 锁定依赖 + 非 root + healthcheck
├── docker-compose.yml        # pfc-drill 服务 + 可选 selftest profile（镜像 1.1.0）
├── requirements.txt          # 运行时依赖（锁定并实测）
├── requirements-dev.txt      # 测试依赖
├── .dockerignore / .gitignore
├── app/
│   ├── sim.py                # 纯标准库核心：状态机、队列、准入、记录、事件、试算到达准入
│   ├── xoff.py               # XOFF 缓冲余量试算引擎：深拷贝快照、传播时序、XOFF/拒收汇总、trace
│   ├── models.py             # Pydantic 请求模型与入参归一化（含 XoffTrialIn 宽松别名）
│   └── main.py               # FastAPI 路由（13 个路径）、异常映射、线程锁
├── scripts/
│   ├── self_test.py          # 核心自测 + XOFF 场景（145 项断言，8 个场景，仅标准库）
│   └── api_smoke.py          # 对运行中服务的 HTTP 端到端冒烟（102 项断言，含 XOFF）
├── tests/
│   ├── test_api.py           # TestClient 接口测试（9 项）
│   └── test_xoff_trial.py    # XOFF 试算接口测试（9 项）
├── README.md
└── DELIVERY.md               # 交付核对：已实现 / 已验证 / 待补事项
```

## 8. 设计边界

- 本演练为**单会话内存态**，面向单机单出口的教学/值班推演；`/reset` 或重启即清空，
  不做持久化、多租户与鉴权（本地演练工具）。
- 暂停时长以「拍」为单位（离散仿真），不映射真实墙钟；每拍语义见第 1 节。
- 关于「管理帧绝不因存储占位被拒收」与「总缓存硬上限」「隔离前不丢帧」三条约束，
  在标准演练流程（暂停满拍触发隔离 → 隔离态丢弃回收 → 管理帧收发）中完全成立；
  唯一数学上不可同时满足的对抗序列是「正常态下存储帧把共享缓存 100% 占满、
  且隔离尚未触发时立即到达一个管理帧」。当前实现对该边角按总容量硬上限记
  `buffer_full` 拒收并留痕；彻底消除可加 `management_reserved` 预留配额，
  详见 `DELIVERY.md` 的待补事项。
