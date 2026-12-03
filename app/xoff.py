"""XOFF 缓冲余量试算引擎（纯标准库，复用 :class:`app.sim.Simulation` 原规则）。

值班员在 /docs 填写四个参数，引擎**按接单时点的会话状态深拷贝出一个试算会话**
独立推演，不修改、不影响原演练（原会话仍可照常收帧与 /tick 推进）；暂停剩余
拍数、触发/恢复进度、隔离状态、队列与配置全部从接单拍号 ``T0 = live.tick``
的拍末边界接续。

离散拍语义（所有拍号都与原演练同一条会话拍号坐标）：

* 起点拍号 ``start_tick = T0``（接单时已完成的拍数，即 ``GET /state`` 的 ``tick``）。
  试算第 k 个推进拍对应绝对拍号 ``T = T0 + k``。
* 上游待发 ``pending_frames=N`` 个存储帧，按上游发送顺序编号
  ``upstream_seq = 1..N``；上游每拍发一帧，第 u 帧（实际发出时）的发送拍为
  ``send_tick = T0 + u``（首帧在起点后的第一个试算拍发出）。
* 数据传播拍数 ``D``：发送拍 ``s`` 的数据帧在到达拍 ``a = s + D`` 的
  **接收阶段**到达出口（``D >= 1``，故必跨拍）。
* XOFF 水位 ``W``（1..当前总容量）判定只用两级总占用
  ``storage_queued + management_queued``：

  - 起点占用 ``O0 >= W``：起点即发 XOFF，``xoff_issue_tick = T0``，
    依据 ``start_reached_watermark``；
  - 否则每拍按「① 接收到达帧 → ② 按原规则推进出口
    （``Simulation.advance_tick``：调度发送/暂停倒计时/触发-恢复状态机）
    → ③ 上游本拍发送 → ④ 拍末水位判定」执行，首个拍末占用 ``>= W`` 的拍
    即发出 XOFF，``xoff_issue_tick = T``，依据 ``first_cross_at_tick_end``；
  - 若上游发完且所有到达处理完仍未触及水位，则不发 XOFF，相关拍号为 ``null``，
    依据 ``never_reached_watermark``。

* 信号传播拍数 ``S``：XOFF 在拍末/起点边界发出，``xoff_effective_tick =
  X + S`` 为信号到达上游的生效拍（该拍接收阶段送达）。**生效拍当拍上游即停发**
  （该拍不产生发送）；此前已发出的数据帧照常按 ``send_tick + D`` 到达。
* 「信号在途期间上游发了几帧」``frames_sent_during_signal_transit`` 按发送
  台账严格计数：``xoff_issue_tick < send_tick < xoff_effective_tick`` 的实际
  发送帧（发出当拍的上游发送发生在拍末 XOFF 判定之前，不计；生效拍当拍停发，
  台账中不存在）。
* 终止条件：上游已发完 N 帧或已被 XOFF 停发，**且**所有已发数据帧均已到达
  处理，**且**XOFF 信号（若发出）已生效。
* 到达帧准入与真实提交完全同规则：隔离态存储帧记 ``rejected/isolated``
  （``isolated_rejected_count`` 另计）；否则两级合计达容量记
  ``rejected/buffer_full``，并报告**首个**满缓存拒收帧的上游序号与到达拍。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.sim import (
    REASON_BUFFER_FULL,
    REASON_ISOLATED,
    DrillError,
    InvalidOperationError,
    Simulation,
)

#: 入参边界（与 API 模型校验一致；引擎内再校验一次，便于核心自测直接调用）。
MIN_PENDING_FRAMES = 1
MAX_PENDING_FRAMES = 2000
MIN_PROPAGATION_TICKS = 1
MAX_PROPAGATION_TICKS = 1000
MAX_WATERMARK_HARD = 100_000

#: 试算合成帧编号基址：远高于 API 允许的真实帧编号区间 [-10**12, 10**12]，
#: 保证深拷贝中的真实帧编号与试算到达帧编号绝不冲突。
SYNTH_FRAME_NUMBER_BASE = 10**15

#: 循环安全上限（正常入参下最多约 N + D + S <= 4000 拍）。
MAX_TRIAL_TICKS = 200_000

ISSUE_BASIS_START = "start_reached_watermark"
ISSUE_BASIS_CROSS = "first_cross_at_tick_end"
ISSUE_BASIS_NEVER = "never_reached_watermark"

STOP_REASON_ALL_SENT = "all_pending_sent"
STOP_REASON_XOFF = "xoff_received_stopped"
STOP_REASON_RUNNING = "not_finished"


@dataclass(frozen=True)
class XoffTrialParams:
    """XOFF 试算四要素。"""

    pending_frames: int
    watermark: int
    data_propagation_ticks: int
    signal_propagation_ticks: int

    def validate(self, capacity: int) -> None:
        if not (MIN_PENDING_FRAMES <= self.pending_frames <= MAX_PENDING_FRAMES):
            raise InvalidOperationError(
                f"待发存储帧数必须在 {MIN_PENDING_FRAMES}～{MAX_PENDING_FRAMES} 之间，"
                f"收到 {self.pending_frames}"
            )
        if not (MIN_PROPAGATION_TICKS <= self.data_propagation_ticks <= MAX_PROPAGATION_TICKS):
            raise InvalidOperationError(
                f"数据传播拍数必须在 {MIN_PROPAGATION_TICKS}～{MAX_PROPAGATION_TICKS} 之间，"
                f"收到 {self.data_propagation_ticks}"
            )
        if not (MIN_PROPAGATION_TICKS <= self.signal_propagation_ticks <= MAX_PROPAGATION_TICKS):
            raise InvalidOperationError(
                f"信号传播拍数必须在 {MIN_PROPAGATION_TICKS}～{MAX_PROPAGATION_TICKS} 之间，"
                f"收到 {self.signal_propagation_ticks}"
            )
        if not (MIN_PROPAGATION_TICKS <= self.watermark <= MAX_WATERMARK_HARD):
            raise InvalidOperationError(
                f"XOFF 水位必须在 1～{MAX_WATERMARK_HARD} 之间，收到 {self.watermark}"
            )
        if self.watermark > capacity:
            raise InvalidOperationError(
                f"触发 XOFF 的总占用水位 {self.watermark} 超过当前总缓存容量 {capacity}；"
                f"水位取值范围为 1～{capacity}（可先 PUT /config 调大容量或在当前容量内选水位）"
            )


def _compact_snapshot(sim: Simulation) -> Dict[str, Any]:
    return {
        "tick": sim.tick,
        "config": {
            "buffer_capacity": sim.config.buffer_capacity,
            "trigger_ticks": sim.config.trigger_ticks,
            "recovery_ticks": sim.config.recovery_ticks,
        },
        "isolation": {
            "state": sim.isolation.value,
            "isolated_since_tick": sim.isolated_since_tick,
            "trigger_progress": sim.trigger_progress,
            "recovery_progress": sim.recovery_progress,
        },
        "pause": sim.pause_status(),
        "occupancy": sim.occupancy(),
        "queues": {
            "storage": [f.number for f in sim.storage_q],
            "management": [f.number for f in sim.management_q],
        },
    }


def run_xoff_trial(live: Simulation, params: XoffTrialParams) -> Dict[str, Any]:
    """基于 ``live`` 当前状态独立试算一次 XOFF 时序，返回可 JSON 序列化的报告。

    全程只读取 ``live``；所有推演在 :func:`copy.deepcopy` 出的试算会话上进行。
    """
    params.validate(live.config.buffer_capacity)

    # 1) 接单时点快照：深拷贝，原会话保持不变。
    trial = copy.deepcopy(live)
    start_tick = live.tick
    capacity = trial.config.buffer_capacity
    snap0 = _compact_snapshot(trial)
    occupancy0 = snap0["occupancy"]["total"]

    # 2) 起点水位判定。
    xoff_issue_tick: Optional[int] = None
    xoff_effective_tick: Optional[int] = None
    issue_basis = ISSUE_BASIS_NEVER
    if occupancy0 >= params.watermark:
        xoff_issue_tick = start_tick
        xoff_effective_tick = start_tick + params.signal_propagation_ticks
        issue_basis = ISSUE_BASIS_START

    # 到达调度表：arrival_tick -> 该拍接收阶段到达的上游序号列表（按到达顺序）。
    arrivals_by_tick: Dict[int, List[int]] = {}
    send_ledger: List[Dict[str, Any]] = []
    arrival_ledger: List[Dict[str, Any]] = []
    trace: List[Dict[str, Any]] = []

    buffer_full_rejections: List[Dict[str, Any]] = []
    isolated_rejections: List[Dict[str, Any]] = []
    queued_arrivals = 0
    sent_count = 0
    next_upstream_seq = 1
    stop_reason = STOP_REASON_RUNNING
    stop_tick: Optional[int] = None
    occupancy_at_issue: Optional[int] = occupancy0 if issue_basis == ISSUE_BASIS_START else None
    occupancy_at_effective: Optional[int] = None

    tick = start_tick
    ticks_run = 0
    while ticks_run < MAX_TRIAL_TICKS:
        tick += 1
        ticks_run += 1
        entry: Dict[str, Any] = {
            "tick": tick,
            "arrivals": [],
            "egress": None,
            "upstream_send": None,
            "xoff": None,
            "occupancy_after": None,
        }

        # ---- 阶段 ①：先接收本拍到达帧（数据传播到达）----
        due_seqs = arrivals_by_tick.pop(tick, [])
        for upstream_seq in due_seqs:
            synth_number = SYNTH_FRAME_NUMBER_BASE + upstream_seq
            record = trial.admit_upstream_arrival(
                number=synth_number,
                upstream_seq=upstream_seq,
                arrival_tick=tick,
            )
            occ_after_admit = trial.occupancy()["total"]
            outcome = {
                "upstream_seq": upstream_seq,
                "arrival_tick": tick,
                "session_frame_number": synth_number,
                "status": record.status,
                "reason": record.reason,
                "occupancy_at_arrival": trial.occupancy()["total"],
                "capacity": capacity,
            }
            arrival_ledger.append(outcome)
            entry["arrivals"].append(
                {
                    "upstream_seq": upstream_seq,
                    "status": record.status,
                    "reason": record.reason,
                    "occupancy_after": occ_after_admit,
                }
            )
            if record.status == "rejected" and record.reason == REASON_BUFFER_FULL:
                buffer_full_rejections.append(
                    {
                        "upstream_seq": upstream_seq,
                        "arrival_tick": tick,
                        "occupancy_at_arrival": outcome["occupancy_at_arrival"],
                        "capacity": capacity,
                    }
                )
            elif record.status == "rejected" and record.reason == REASON_ISOLATED:
                isolated_rejections.append(
                    {"upstream_seq": upstream_seq, "arrival_tick": tick}
                )
            else:
                queued_arrivals += 1

        # ---- 阶段 ②：再按原规则推进出口（与 POST /tick 完全同一方法）----
        report = trial.advance_tick()
        occ_after_tick = trial.occupancy()["total"]
        entry["egress"] = {
            "paused": report.paused,
            "isolation_before": report.isolation_before,
            "isolation_after": report.isolation_after,
            "sent_number": report.sent["number"] if report.sent else None,
            "sent_kind": report.sent_kind,
            "storage_backlog": report.storage_backlog,
            "management_backlog": report.management_backlog,
            "trigger_progress": report.trigger_progress,
            "recovery_progress": report.recovery_progress,
            "pause_remaining_after": report.pause_remaining_after,
        }
        entry["occupancy_after"] = occ_after_tick

        # ---- 阶段 ③：上游每拍发一帧；XOFF 到达当拍即停发 ----
        if xoff_effective_tick is not None and tick >= xoff_effective_tick:
            # XOFF 在本拍接收阶段已送达上游：本拍不再发送。
            if stop_reason == STOP_REASON_RUNNING and sent_count < params.pending_frames:
                stop_reason = STOP_REASON_XOFF
                stop_tick = tick
            entry["upstream_stop"] = {
                "reason": "xoff_arrived",
                "xoff_effective_tick": xoff_effective_tick,
            }
        elif sent_count < params.pending_frames:
            upstream_seq = next_upstream_seq
            next_upstream_seq += 1
            sent_count += 1
            arrival_tick = tick + params.data_propagation_ticks
            ledger_item = {
                "upstream_seq": upstream_seq,
                "send_tick": tick,
                "arrival_tick": arrival_tick,
            }
            send_ledger.append(ledger_item)
            arrivals_by_tick.setdefault(arrival_tick, []).append(upstream_seq)
            entry["upstream_send"] = ledger_item

        # ---- 阶段 ④：拍末首次达到水位 -> 发 XOFF ----
        if xoff_issue_tick is None and occ_after_tick >= params.watermark:
            xoff_issue_tick = tick
            xoff_effective_tick = tick + params.signal_propagation_ticks
            issue_basis = ISSUE_BASIS_CROSS
            occupancy_at_issue = occ_after_tick
            entry["xoff"] = {
                "event": "issued_at_tick_end",
                "issue_tick": xoff_issue_tick,
                "effective_tick": xoff_effective_tick,
                "occupancy_at_issue": occ_after_tick,
            }
        elif xoff_issue_tick is not None and tick == xoff_effective_tick:
            occupancy_at_effective = occ_after_tick
            entry["xoff"] = {
                "event": "effective_arrived_at_upstream",
                "issue_tick": xoff_issue_tick,
                "effective_tick": xoff_effective_tick,
                "occupancy_at_effective": occ_after_tick,
            }
        elif xoff_issue_tick is not None:
            entry["xoff"] = {
                "event": "signal_in_transit",
                "issue_tick": xoff_issue_tick,
                "effective_tick": xoff_effective_tick,
            }

        trace.append(entry)

        # ---- 终止判定：上游发完或停发；已发帧与信号均到达 ----
        upstream_done = sent_count >= params.pending_frames or stop_reason == STOP_REASON_XOFF
        max_scheduled_arrival = max(
            (item["arrival_tick"] for item in send_ledger), default=start_tick
        )
        all_data_arrived = max_scheduled_arrival <= tick and not arrivals_by_tick
        signal_delivered = xoff_issue_tick is None or tick >= (
            xoff_effective_tick if xoff_effective_tick is not None else tick
        )
        if upstream_done and all_data_arrived and signal_delivered:
            if stop_reason == STOP_REASON_RUNNING and sent_count >= params.pending_frames:
                stop_reason = STOP_REASON_ALL_SENT
            break
    else:  # pragma: no cover - 仅在参数/逻辑严重失配时触发
        raise DrillError(
            f"XOFF 试算超过安全拍数上限 {MAX_TRIAL_TICKS}（起点 {start_tick}），请检查参数"
        )

    # 3) 汇总「信号在途期间上游发了几帧」（严格开区间计数，台账可复算）。
    frames_in_transit = 0
    frames_on_issue_tick = 0
    frames_after_issue = 0
    if xoff_issue_tick is not None and xoff_effective_tick is not None:
        for item in send_ledger:
            st = item["send_tick"]
            if xoff_issue_tick < st < xoff_effective_tick:
                frames_in_transit += 1
            if st == xoff_issue_tick:
                frames_on_issue_tick += 1
            if st > xoff_issue_tick:
                frames_after_issue += 1

    first_buffer_full = buffer_full_rejections[0] if buffer_full_rejections else None
    final_snapshot = _compact_snapshot(trial)

    result: Dict[str, Any] = {
        # —— 任务要求的四个报告量（会话拍号绝对坐标，置顶便于直接读取）——
        "start_tick": start_tick,
        "xoff_issued": xoff_issue_tick is not None,
        "xoff_issue_tick": xoff_issue_tick,
        "xoff_effective_tick": xoff_effective_tick,
        "frames_sent_during_signal_transit": frames_in_transit,
        "first_buffer_full_rejection": (
            {
                "upstream_seq": first_buffer_full["upstream_seq"],
                "arrival_tick": first_buffer_full["arrival_tick"],
            }
            if first_buffer_full
            else None
        ),
        "buffer_full_rejected_count": len(buffer_full_rejections),
        "isolated_rejected_count": len(isolated_rejections),
        "completed_tick": tick,
        "ticks_simulated": ticks_run,
        # —— 请求参数 ——
        "params": {
            "pending_frames": params.pending_frames,
            "watermark": params.watermark,
            "data_propagation_ticks": params.data_propagation_ticks,
            "signal_propagation_ticks": params.signal_propagation_ticks,
            "upstream_seq_start": 1,
            "tick_coordinate": "session_tick（与 GET /state 的 tick 同坐标）",
        },
        # —— 接单时点（当前出口状态）快照 ——
        "snapshot_at_order": {
            **snap0,
            "watermark": params.watermark,
            "buffer_margin_frames": capacity - occupancy0,
            "margin_to_watermark": params.watermark - occupancy0,
            "already_at_watermark": occupancy0 >= params.watermark,
        },
        # —— XOFF 时序 ——
        "xoff": {
            "issued": xoff_issue_tick is not None,
            "issue_basis": issue_basis,
            "issue_tick": xoff_issue_tick,
            "effective_tick": xoff_effective_tick,
            "issue_offset_from_start": (
                xoff_issue_tick - start_tick if xoff_issue_tick is not None else None
            ),
            "effective_offset_from_start": (
                xoff_effective_tick - start_tick if xoff_effective_tick is not None else None
            ),
            "signal_propagation_ticks": params.signal_propagation_ticks,
            "occupancy_at_issue_tick": occupancy_at_issue,
            "occupancy_at_effective_tick": occupancy_at_effective,
            "definition": (
                "issue_tick=XOFF 发出拍（起点边界或拍末首次达水位）；"
                "effective_tick=XOFF 经信号传播到达上游的生效拍=issue+signal_propagation_ticks；"
                "生效拍当拍上游停发"
            ),
        },
        # —— 上游发送台账与在途计数 ——
        "upstream": {
            "pending_frames": params.pending_frames,
            "sent_frames": sent_count,
            "finish_reason": stop_reason,
            "stop_tick": stop_tick,
            "frames_sent_during_signal_transit": frames_in_transit,
            "frames_sent_on_xoff_issue_tick": frames_on_issue_tick,
            "frames_sent_after_xoff_issue": frames_after_issue,
            "send_ledger": send_ledger,
            "count_definition": (
                "信号在途期间发帧数 = 发送拍满足 issue_tick < send_tick < effective_tick "
                "的实际发送帧；发出当拍的发送在拍末判定之前不计，生效拍当拍停发"
            ),
        },
        # —— 到达与拒收 ——
        "arrivals": {
            "sent_frames": sent_count,
            "admitted": queued_arrivals,
            "buffer_full_rejected": len(buffer_full_rejections),
            "isolated_rejected": len(isolated_rejections),
            "first_buffer_full": first_buffer_full,
            "buffer_full_rejections": buffer_full_rejections,
            "isolated_rejections": isolated_rejections,
            "arrival_ledger": arrival_ledger,
        },
        # —— 逐拍 trace（值班员可在 /docs 响应中核对每一步）——
        "trace": trace,
        # —— 试算会话推演到终点的状态（证明暂停/隔离计时从接单时点接续）——
        "trial_final_state": final_snapshot,
        # —— 原会话未被改动的证据（路由层还会再比对 live.tick）——
        "live_session": {
            "tick_at_request": start_tick,
            "note": "试算在深拷贝上进行；原演练的队列、配置、暂停、隔离与拍号均不改变",
        },
    }
    return result
