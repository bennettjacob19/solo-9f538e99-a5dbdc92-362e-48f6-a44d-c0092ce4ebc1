# 交付说明：PFC 单出口暂停 / 隔离 / 恢复演练 + XOFF 缓冲余量试算（v1.1）

## 一、本次（v1.1）需求与交付概览

在既有「暂停 / 隔离 / 恢复」单出口演练（v1.0，已交付并全绿）之上，按值班员场景
新增 **XOFF 缓冲余量试算**：

> 上游收到 XOFF 前还会发帧。值班员从 /docs 用**当前出口状态**试算缓冲余量，填写
> 待发存储帧数（1～2000）、触发 XOFF 的总占用水位（1 到总容量）、数据与信号各自的
> 传播拍数（1～1000）。起点已达水位就发 XOFF，否则在拍末首次达到水位时发。每拍先
> 接收到达帧，再按原规则推进出口。上游每拍发一帧，XOFF 到达当拍即停发，已发帧照常
> 到达。等上游发完或停发、且已发出的帧和信号都到达后，报告起点拍号、XOFF 发出和
> 生效拍号、信号在途期间上游发了几帧；若有满缓存拒收，列出首个被拒帧的上游序号和
> 到达拍，隔离拒收另计。按接单时的队列、配置、暂停和隔离状态单独试算，相关计时从
> 该时点接续，原演练照常收帧和推进。用 Docker Compose 启动；自测信号跨拍和满缓存
> 拒收；说明实现、实测和待补项。

新增/改动文件（均在 `/workspace`）：

| 文件 | 本次改动 |
| --- | --- |
| `app/xoff.py` | **新增**（434 行，纯标准库）：`XoffTrialParams` 入参校验、`run_xoff_trial()` 深拷贝快照 + 离散拍时序引擎（到达调度、原规则推进、上游发送、XOFF 发出/生效、在途计数、两类拒收汇总、逐拍 trace、JSON 报告） |
| `app/sim.py` | 新增 `Simulation.admit_upstream_arrival()`：试算到达帧专用准入，复用与 `submit_frame` 完全相同的 isolated / buffer_full / 入队规则，拍号由试算循环显式给定 |
| `app/models.py` | 新增 `XoffTrialIn`（四要素 + 范围校验 + 大量字段别名，含中文键） |
| `app/main.py` | 新增 `POST /xoff/trial`（body）与 `GET /xoff/trial`（query）两个路由、`XOFF 缓冲试算` 标签；版本升 `1.1.0`；**修复 v1.0 遗留**：`tags_metadata=`（被 FastAPI `**extra` 吞掉、标签描述不进 OpenAPI）改为正确的 `openapi_tags=` |
| `tests/test_xoff_trial.py` | **新增** 9 个 TestClient 用例：信号跨拍 canonical、起点满缓存首拒、跨越后两拒、隔离另计+原会话接续、别名+不变性、GET、边界/409、未达水位、OpenAPI |
| `scripts/self_test.py` | 新增场景 6/7/8（XOFF 信号跨拍、满缓存拒收、隔离另计与状态接续/不变性/边界），断言 77 → **145** |
| `scripts/api_smoke.py` | 新增 XOFF 冒烟段（跨拍、满缓存+别名、隔离接续、GET、422/409），断言 54 → **102** |
| `docker-compose.yml` | 镜像标签 `1.0.0` → `1.1.0`；selftest 注释更新为 8 场景 145 断言（命令不变，自动跑新场景） |
| `requirements.txt` | 实测组合注释中的断言数更新（依赖组合未变） |
| `README.md` | 新增「第 6 节 XOFF 缓冲余量试算」（时序约定、手算表、curl 示例）；API 表加两行；别名与测试计数更新；目录结构更新 |
| `DELIVERY.md` | 本文件重写为 v1.1 交付记录 |

v1.0 的全部既有能力（原有 12 个 OpenAPI 路径、77 项核心断言、9 个接口测试、
54 项冒烟、Dockerfile/compose/非 root/healthcheck）保持不变并继续通过；本次新增
第 13 个 OpenAPI 路径 `/xoff/trial`（POST + GET 两个操作）。

## 二、实现对照（需求逐条）

1. **从 /docs 用当前出口状态试算**：`POST /xoff/trial` 挂在 Swagger 新标签
   「XOFF 缓冲试算」，请求体 Schema 带中文描述、范围与示例，可直接 Try it out；
   另提供等价 `GET /xoff/trial` 便于 curl/脚本。引擎在全局锁内读取全局 `sim`，
   第一件事就是 `copy.deepcopy(live)`，所有推演只作用于副本。
2. **四个填写参数与取值域**：
   - `pending_frames` 待发存储帧数：Pydantic `ge=1 le=2000`（422），引擎再校验；
   - `watermark` 总占用水位：`ge=1`，静态上限 100000，**动态上限=当前
     `buffer_capacity`**，超出抛 `InvalidOperationError` → HTTP 409 且中文提示
     「水位取值范围为 1～容量」；
   - `data_propagation_ticks` / `signal_propagation_ticks`：各 `ge=1 le=1000`；
   - 字段名宽松兼容（`pending_storage_frames/upstream_frames/...`、
     `xoff_watermark/threshold/...`、`data_delay_ticks/data_delay/...`、
     `signal_delay_ticks/xoff_propagation_ticks/...` 以及中文键「待发存储帧数/水位/
     数据传播拍数/信号传播拍数」），pytest 与冒烟均有别名实测。
3. **起点已达水位就发；否则拍末首次达到才发**：接单边界 `T0=sim.tick` 取快照占用
   `O0`；`O0 >= W` 立即记 `xoff_issue_tick=T0`、依据
   `start_reached_watermark`；否则每拍在「接收→推进出口→上游发送」之后的**拍末**
   检查副本 `occupancy()["total"]`，首个 `>= W` 的拍 `X` 记发出、依据
   `first_cross_at_tick_end`；始终不触及则 `xoff_issued=false`、拍号 `null`、
   依据 `never_reached_watermark`（有测试覆盖）。
4. **每拍先接收到达帧，再按原规则推进出口**：循环阶段①用
   `admit_upstream_arrival(arrival_tick=T)` 处理本拍到期数据帧（准入规则与
   `Simulation.submit_frame` 同一套：隔离→`isolated` 拒收；`total>=capacity`→
   `buffer_full` 拒收；否则入 `storage_q`）；阶段②直接调用**原方法**
   `trial.advance_tick()`——每拍一帧、管理优先、FIFO、暂停生效判定与倒计时、
   触发/恢复状态机拍末迁移全部原样复用，没有另写一套调度。
5. **上游每拍一帧；XOFF 到达当拍停发；已发帧照常到达**：上游序号 `u=1..N`，
   实际发送帧 `send_tick` 连续；数据到达拍 `a=send_tick+D` 进调度表；XOFF 生效拍
   `A=X+S`，循环在阶段③用 `T >= A` 判定，生效拍不产生发送（trace 记
   `upstream_stop.reason=xoff_arrived`）；早于生效拍发出的帧仍按调度在后续拍接收，
   自测断言「u5 在 T6（=生效拍）接收并准入」。
6. **结束条件与四项报告**：循环终止要求 `上游发完 N 或已停发` 且
   `max(已发帧 arrival_tick) <= 当前拍`（无未处理到达）且 `XOFF 已生效或未发出`。
   报告顶层直接给出 `start_tick`、`xoff_issue_tick`、`xoff_effective_tick`、
   `frames_sent_during_signal_transit`、`first_buffer_full_rejection`，并附
   相对偏移拍号（`issue_offset_from_start` 等）与 `completed_tick/ticks_simulated`。
7. **信号在途期间上游发了几帧**：由发送台账严格计数
   `issue_tick < send_tick < effective_tick`（定义写入响应
   `upstream.count_definition` 与 README 6.1）；同时返回
   `frames_sent_on_xoff_issue_tick`、`frames_sent_after_xoff_issue` 与完整
   `send_ledger`，任何边界口径都可由台账复算；自测用台账独立复算并断言 `[4,5]`。
8. **满缓存拒收列首个上游序号与到达拍；隔离拒收另计**：两类拒收分别累积
   `buffer_full_rejections`（含 `occupancy_at_arrival/capacity`）与
   `isolated_rejections`；顶层 `first_buffer_full_rejection` 取首个；
   `buffer_full_rejected_count` 与 `isolated_rejected_count` 独立。测试覆盖
   「起点即满首拒 u1@2」「跨越后 u3@5 首拒、u4@6 次拒」「接单已隔离时 u1@4
   记 isolated、buffer_full=0」「试算中途触发隔离后 9 帧 isolated」。
9. **按接单时状态单独试算、计时接续、原演练照常**：深拷贝携带 `tick`、
   `config`、双队列记录、`pause_remaining`（None/有限值）、`trigger_progress`、
   `recovery_progress`、`isolation`、`isolated_since_tick`。实测：接单时有限暂停
   剩 1 拍，试算 T1 仍暂停且管理帧 #100 优先发送、拍末用尽，T2 恢复发 #1（原会话
   剩余仍为 1、tick 仍 0）；接单已隔离（T2）的算例试算后原会话仍 T2/隔离/剩余 8，
   随后真实 `POST /tick` 到 T3、剩余 7。HTTP 层断言试算前后 `/state`、`/frames`
   完全一致，响应 `live_session.unchanged=true`。
10. **Docker Compose 启动**：`docker-compose.yml` 仍为 `pfc-drill`（8000、健康检查、
    `restart`）+ `selftest` profile；`Dockerfile` 无需改（`COPY app ./app` 自动带上
    新模块 `app/xoff.py`，selftest 命令跑扩充后的 `scripts/self_test.py`）；
    镜像标签同步 1.1.0。
11. **交付前核对 + 自测两个必测场景 + 说明实现/实测/待补**：见第三、四、五节。

### 关键时序约定（消除自然语言的一格歧义）

离散拍仿真中「传播拍数」与拍内相位需要唯一口径，本实现采用并在
`app/xoff.py` 模块 docstring、README 第 6 节、响应 `*_definition` 中写明：

- 数据/信号延迟均按 **到达拍 = 发送/发出拍 + 传播拍数** 编号；
- 试算首拍为接单边界 `T0` 之后的 `T0+1`，上游首帧在该拍发送；
- XOFF 跨越路径在**拍末**（接收+出口推进+上游发送之后）判定发出，故发出当拍的
  上游发送不计入「信号在途」；生效拍（`issue+S`）的接收阶段送达 XOFF，当拍上游停发；
- 因此在「XOFF 停发且 N 充足」的典型序列里，在途计数恰为 `S-1`（如 S=3 → 2 帧），
  N 较小或上游先发完时按台账截断（如 N=1、S=1000 且起点即发时，唯一帧在 T1 发出、
  信号 T1000 生效，K=1）。

所有结论数字都有手算表（README 6.2）与断言级测试锁定；若对接方采用相差一格的
相位约定，只需调整 `app/xoff.py` 的发送/生效边界，场景 6/7 的期望可同步修订。

## 三、已验证（本环境实际执行，可复跑）

> 执行环境是任务沙箱容器（`uid=node`）：**没有 docker 二进制与守护进程、无 root、
> 用户命名空间被禁**（`docker: command not found`、`unshare -U` Operation not
> permitted、无 `/var/run/docker.sock`），因此与 v1.0 交付时一样无法在沙箱内真正
> `docker compose build/up`。为保证质量，已用 `requirements.txt` 锁定组合（经
> get-pip 引导 pip 后 `pip install --target /tmp/pylibs`）在本机以**与 Dockerfile
> CMD 完全相同的入口** `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`
> 真实启动并完成全部测试与 HTTP 冒烟；Compose 文件用 PyYAML 解析并逐项核对引用。

| 验证项 | 命令 | 结果 |
| --- | --- | --- |
| 核心自测（含 XOFF 场景 6/7/8） | `python3 scripts/self_test.py` | **145 项断言全部通过，exit 0**（v1.0 的 77 项 + 新增 68 项；8 个场景） |
| FastAPI 接口测试 | `PYTHONPATH=/tmp/pylibs:/workspace python3 -m pytest tests/ -q` | **18 passed**（原 9 + 新增 `tests/test_xoff_trial.py` 9），仅 1 条 anyio/TestClient 弃用告警 |
| 真实服务 HTTP 端到端冒烟 | 启动 uvicorn 后 `python3 scripts/api_smoke.py http://127.0.0.1:8000` | **102 项断言全部通过，exit 0**（原 54 + XOFF 段 48） |
| XOFF 手算序列引擎级核对 | 临时脚本调用 `run_xoff_trial` 跑 X1/X2a/X2b/X3/X4/Y1/Y2 | 与手算逐一相符：跨拍 `issue=3/eff=6/K=2`；起点满拒 `u1@2`；跨越两拒 `u3@5,u4@6`；隔离 `u1@4 isolated`；未达水位 `never`；暂停接续与管理优先正确 |
| Swagger / OpenAPI | `curl /docs`、`curl /openapi.json` | `/docs` 200 且标题正确；`/openapi.json` 200，**13 个路径**，`/xoff/trial` 同时有 post/get；`XoffTrialIn` 四个字段 minimum/maximum 正确；顶层 `tags` 含 7 个标签及 XOFF 描述（修复 `openapi_tags` 后生效） |
| 中文/别名字段 | `POST /xoff/trial` 带 `待发存储帧数/水位/数据传播拍数/信号传播拍数` 与英文别名 | 均 200 且参数正确解析（中文算例因 trigger=3 中途隔离，产生 11 条 isolated 拒收，符合状态机接续预期） |
| 入参边界 | pytest + 冒烟 + 引擎直调 | N=0/2001、D/S=0/1001、W=0 → 422；W>当前容量 → 409 `InvalidOperationError`；合法边界 N=1/W=1/D=S=1000 → 200 |
| 原会话不变性 | pytest `test_xoff_isolated...` / `test_xoff_does_not_mutate...` + 冒烟 | 试算前后 `/state`（tick/占用/队列/暂停剩余）与 `/frames` 一致；试算后真实 `/tick` 从原拍号接续 |
| Compose / Dockerfile 一致性 | PyYAML 解析 `docker-compose.yml`；核对 COPY 源与文件存在 | 2 服务、镜像 `pfc-egress-drill:1.1.0`、端口/健康检查/selftest 命令正确；`app/xoff.py`、`scripts/self_test.py` 均在构建上下文且被 `COPY app`/`COPY scripts` 覆盖 |
| 容器健康检查命令 | 直接执行 Dockerfile HEALTHCHECK 的 urllib 一行访问 `/health` | exit 0 |
| 语法编译 | `python3 -m compileall app scripts tests` | 通过 |

复跑方式（在具备依赖或 Docker 的机器上）：

```bash
cd /workspace
docker compose up --build -d                 # 交付机上启动；http://localhost:8000/docs
docker compose --profile selftest run --rm selftest   # 容器内 145 项核心断言
python3 scripts/self_test.py                 # 无 Docker 时，仅需标准库
PYTHONPATH=/tmp/pylibs:/workspace python3 -m pytest tests/ -q
python3 scripts/api_smoke.py http://127.0.0.1:8000
```

## 四、待补 / 已知边界

1. **Docker Compose 实际构建/启动仍未在本沙箱执行**（无 Docker 引擎与权限）。
   编排与 Dockerfile 按标准编写并通过 YAML/引用/入口/健康检查等价验证；在交付机
   执行 `docker compose up --build -d` 即可。若构建网络需镜像源，可在 daemon 配置
   PyPI/基础镜像加速。
2. **拍内相位的一格口径**（见第二节末）已显式定义并用测试锁定；若后续对接真实
   上游实现或更细的事件级仿真，可把 `app/xoff.py` 的发送/到达/生效边界参数化
   （例如支持「传播拍数含发出拍」的 `arrival=send+D-1` 口径），trace 台账已足以
   支撑两种口径的对账。
3. **试算为一次性只读计算，不持久化、不多会话**：每次 `POST /xoff/trial` 立即
   返回完整报告与 trace，不保存试算历史；全局仍是 v1.0 的单会话内存态。如需
   「试算方案列表/参数对比/导出」，可再加 `xoff_trials` 存储与会话 ID。
4. **试算成本有界但响应含完整 trace**：入参上限下推演拍数 ≤ N + D + S ≈ 4000
   （另有 XOFF 生效等待），单次同步请求毫秒级；`trace` 为逐拍精简条目，最大约
   数千条。若未来放开 N/延迟上限，建议加分页或 `trace=false` 开关。
5. **试算忠实运行隔离/恢复状态机**：接单配置下试算副本可能在推演中触发隔离或
   恢复（计时接续），此时到达帧按 `isolated` 拒收且占用不再增长，XOFF 可能因此
   永不触发——这是需求要求的「按接单时状态单独试算」的直接结果，不是缺陷；报告
   同时给出 `trial_final_state` 供值班员核对状态迁移。
6. v1.0 记录的**管理帧绝对准入对抗边角**（正常态存储占满全部缓存且隔离未触发时
   到达管理帧）维持原处理：按总容量硬上限 `buffer_full` 留痕；XOFF 试算不改变
   该不变量。如需任意序列下管理帧无条件准入，建议加 `management_reserved` 预留
   配额。
7. 暂停/XOFF 计时均为离散拍，未映射真实墙钟。
8. 本次未执行 git commit（用户未要求）；全部改动在 `/workspace` 工作树。
   （注：当前仓库索引保留平台归档提交 `f0ad537` 的删除暂存状态、工作树文件为
   未跟踪形态，属沙箱归档方式所致；文件内容即为本次交付的完整源码。）

## 五、交付前核对记录

- 已逐项核对任务原话 11 个要点与实现/测试/文档的对应（见第二节）；
- 改动后重跑全部三套验证：核心自测 **145/145**、pytest **18/18**、HTTP 冒烟
  **102/102**，`compileall` 通过；
- 真实 Uvicorn（容器同一 CMD、锁定依赖版本）上验证 `/docs`、`/openapi.json`、
  新端点 POST/GET、中文/别名入参、422/409、健康检查；
- 核对 `docker-compose.yml` 与 `Dockerfile` 引用一致，新模块 `app/xoff.py` 会被
  镜像 `COPY app` 包含，selftest profile 自动执行扩充后的自测；
- 已修复发现的真实小缺陷：`FastAPI(tags_metadata=...)` 在 0.115 下被
  `**extra` 吞掉导致标签描述不进 OpenAPI，改为 `openapi_tags=` 并经
  `/openapi.json` 验证 7 个标签与 XOFF 描述生效；
- 已清理本轮产生的 `__pycache__`/`.pytest_cache` 由 `.gitignore`/`.dockerignore`
  覆盖；验证用依赖装在 `/tmp/pylibs`、临时服务日志在 `/tmp`，均不污染工作树；
- 未做 git commit / push（用户未要求）。
