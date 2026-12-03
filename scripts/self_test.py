#!/usr/bin/env python3
"""PFC 单出口演练 —— 核心状态机自测（仅依赖标准库）。

直接运行：
    python scripts/self_test.py
或在容器中：
    docker compose --profile selftest run --rm selftest

重点覆盖任务要求的两个必测场景：
  1. 暂停续期（续延）沿用已等待拍数，不重新计时；
  2. 恢复观察期内再次暂停，恢复时间重新计算。
并覆盖：每拍一帧 / 管理优先 / 同级 FIFO、触发隔离条件、隔离拒收、
丢弃腾位、管理帧保护路径、两级容量硬上限、隔离前不丢帧、全链路记录。
"""

from __future__ import annotations

import os
import sys
from typing import Any, List

# 允许从仓库任意位置运行：把仓库根目录加入 sys.path。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.sim import (  # noqa: E402
    Config,
    DuplicateFrameError,
    InvalidOperationError,
    IsolationState,
    Simulation,
)
from app.xoff import (  # noqa: E402
    ISSUE_BASIS_NEVER,
    ISSUE_BASIS_START,
    XoffTrialParams,
    run_xoff_trial,
)

CHECKS = 0
FAILURES: List[str] = []


def check(condition: bool, message: str) -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"  [PASS] {message}")
    else:
        FAILURES.append(message)
        print(f"  [FAIL] {message}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def assert_capacity_invariant(sim: Simulation, tag: str) -> None:
    occ = sim.occupancy()
    check(
        occ["total"] == occ["storage"] + occ["management"],
        f"[{tag}] 两级占用合计自洽 ({occ['storage']}+{occ['management']}={occ['total']})",
    )
    check(
        occ["total"] <= occ["capacity"],
        f"[{tag}] 合计占用 {occ['total']} <= 总缓存 {occ['capacity']}",
    )
    check(
        len(sim.storage_q) == occ["storage"] and len(sim.management_q) == occ["management"],
        f"[{tag}] 队列长度与占用计数一致",
    )


def sent_numbers(reports: List[Any]) -> List[int]:
    return [r.sent["number"] for r in reports if r.sent]


# ---------------------------------------------------------------------------
def test_scheduling_priority_and_fifo() -> None:
    section("场景 1：每拍最多一帧、管理帧严格优先、同级按入队顺序 FIFO")
    sim = Simulation(Config(buffer_capacity=10, trigger_ticks=3, recovery_ticks=3))
    # 编号故意不按提交顺序，证明排序依据是入队顺序而非编号大小。
    sim.submit_frame(5, "storage")
    sim.submit_frame(2, "storage")
    sim.submit_frame(101, "management")
    sim.submit_frame(9, "storage")
    sim.submit_frame(102, "management")

    reports = [sim.advance_tick() for _ in range(5)]
    order = sent_numbers(reports)
    check(order == [101, 102, 5, 2, 9], f"实际发送顺序 {order}，期望 [101, 102, 5, 2, 9]")
    check(all(r.sent is not None for r in reports), "前 5 拍每拍恰好发送一帧")
    check(sim.occupancy()["total"] == 0, "5 帧全部发完后两级占用为 0")
    for number, tick in [(101, 1), (102, 2), (5, 3), (2, 4), (9, 5)]:
        record = sim.frames[number]
        check(record.status == "sent" and record.resolved_tick == tick,
              f"帧 #{number} 记录为 sent，发送拍号 {tick}（实际 {record.resolved_tick}）")
    assert_capacity_invariant(sim, "sched")


def test_pause_renewal_carries_wait_ticks() -> None:
    section("场景 2（必测）：暂停续期沿用已等拍数")
    # 2a：短时暂停用尽 -> 等待 2 拍 -> 续延 -> 第 3 拍触发。
    sim = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    for number in (1, 2, 3, 4):
        sim.submit_frame(number, "storage")
    sim.set_pause(2)

    r1 = sim.advance_tick()
    r2 = sim.advance_tick()
    check(r1.trigger_progress == 1 and r2.trigger_progress == 2,
          f"前两拍触发等待进度 {r1.trigger_progress}->{r2.trigger_progress}（期望 1->2）")
    check(sim.isolation is IsolationState.NORMAL, "暂停 2 拍期间（需满 3 拍）尚未隔离")
    check(sim.pause_status()["active"] is False, "第 2 拍末限时暂停用尽")

    status = sim.set_pause(5)  # 续延：剩余 0 + 5
    check(status["remaining_ticks"] == 5, f"续延后剩余 {status['remaining_ticks']} 拍（期望 5）")
    r3 = sim.advance_tick()
    check(sim.isolation is IsolationState.ISOLATED and r3.isolation_after == "isolated",
          f"续延后第 3 个满足条件的拍（总第 3 拍）触发隔离，实际状态 {sim.isolation.value}")
    check(sim.isolated_since_tick == 3, f"隔离起始拍号 {sim.isolated_since_tick}（期望 3）")
    check(any(e.type == "isolation_triggered" for e in sim.events), "事件流包含 isolation_triggered")

    # 2b：暂停仍有效时续延（剩余累加），进度连续累计到阈值。
    sim2 = Simulation(Config(buffer_capacity=16, trigger_ticks=4, recovery_ticks=3))
    for number in range(1, 6):
        sim2.submit_frame(number, "storage")
    sim2.set_pause(3)
    sim2.advance_tick()  # 进度 1，剩余 2
    sim2.advance_tick()  # 进度 2，剩余 1
    status2 = sim2.set_pause(2)  # 续延累加：1 + 2 = 3
    check(status2["remaining_ticks"] == 3,
          f"有效暂停中续延 2 拍后剩余 {status2['remaining_ticks']}（期望 3，累加而非重置）")
    sim2.advance_tick()  # 进度 3
    r4 = sim2.advance_tick()  # 进度 4 -> 隔离
    check(sim2.isolation is IsolationState.ISOLATED and sim2.tick == 4,
          "若续期重置等待计数则第 4 拍不会隔离；实际第 4 拍如期隔离，证明已等拍数沿用")
    assert_capacity_invariant(sim2, "renew-active")

    # 2c：暂停真正解除（非续延）会打断连续性，进度清零且存储帧恢复发送。
    sim3 = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    sim3.submit_frame(1, "storage")
    sim3.submit_frame(2, "storage")
    sim3.set_pause(2)
    sim3.advance_tick()
    sim3.advance_tick()  # 进度 2，暂停用尽
    r3 = sim3.advance_tick()  # 本拍无暂停：发送 #1，触发进度清零
    check(r3.sent is not None and r3.sent["number"] == 1, "暂停解除后存储帧恢复发送（#1）")
    check(sim3.trigger_progress == 0 and sim3.isolation is IsolationState.NORMAL,
          "暂停连续性中断后触发等待计数清零，不触发隔离")
    check(sim3.frames[1].status == "sent" and sim3.frames[2].status == "queued",
          "帧记录状态符合预期（#1 sent，#2 queued）")


def test_isolation_reject_discard_and_management_protection() -> None:
    section("场景 3：触发隔离 -> 拒收新存储帧 -> 丢弃积压腾位 -> 管理帧准入优先")
    sim = Simulation(Config(buffer_capacity=6, trigger_ticks=2, recovery_ticks=3))
    for number in range(1, 7):  # 6 个存储帧恰好占满总缓存
        sim.submit_frame(number, "storage")
    assert_capacity_invariant(sim, "fill")
    check(sim.occupancy()["free"] == 0, "6 帧占满容量 6")

    sim.set_pause(10)
    r1 = sim.advance_tick()
    r2 = sim.advance_tick()
    check(r1.trigger_progress == 1 and r1.sent is None, "第 1 拍：暂停+积压，进度 1，存储帧不发送")
    check(sim.isolation is IsolationState.ISOLATED and r2.isolation_after == "isolated",
          "连续满 2 拍后第 2 拍末进入隔离")

    dropped_before = [f for f in sim.frames.values() if f.status == "dropped"]
    check(dropped_before == [], "隔离触发前没有丢弃任何已接收帧")
    assert_capacity_invariant(sim, "isolated-entry")

    # 隔离时新存储帧一律拒收。
    rejected = sim.submit_frame(7, "storage")
    check(rejected.status == "rejected" and rejected.reason == "isolated",
          f"隔离中提交存储帧 #7 被拒收（status={rejected.status}, reason={rejected.reason}）")
    check(sim.occupancy()["total"] == 6, "被拒收帧不占缓存，合计仍为 6")
    check(sim.frames[7].resolved_tick == 2, "拒收记录带处置拍号")

    # 丢弃最老 1 帧腾位。
    discarded = sim.discard_storage(count=1)
    check(discarded == [1], f"按 FIFO 丢弃最老积压 #1，实际 {discarded}")
    check(sim.frames[1].status == "dropped" and sim.frames[1].reason == "isolated_backlog_reclaim",
          "#1 留下 dropped + 原因记录")
    occ = sim.occupancy()
    check(occ["storage"] == 5 and occ["management"] == 0 and occ["total"] == 5 and occ["free"] == 1,
          f"丢弃后两级占用 {occ}")

    # 存储仍占 5/6 时提交管理帧：必须被接纳（不能因存储占位被拒收）。
    mgmt = sim.submit_frame(100, "management")
    check(mgmt.status == "queued", f"管理帧 #100 成功入队（status={mgmt.status}）")
    check(sim.occupancy()["total"] == 6, "管理帧入队后合计回到容量上限 6，未超限")

    # 下一拍管理帧严格优先发送（存储仍在暂停中）。
    r3 = sim.advance_tick()
    check(r3.sent is not None and r3.sent["number"] == 100 and r3.sent_kind == "management",
          "第 3 拍优先发送管理帧 #100")

    # 按编号丢弃 + 丢弃全部剩余。
    d2 = sim.discard_storage(numbers=[2, 3])
    check(d2 == [2, 3], f"按编号丢弃 #2,#3，实际 {d2}")
    d3 = sim.discard_storage()
    check(sorted(d3) == [4, 5, 6], f"默认丢弃全部剩余存储积压，实际 {sorted(d3)}")
    check(sim.occupancy()["storage"] == 0, "存储积压已清空")
    assert_capacity_invariant(sim, "after-discard")

    # 非隔离态禁止丢弃。
    normal = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    normal.submit_frame(1, "storage")
    raised = False
    try:
        normal.discard_storage()
    except InvalidOperationError:
        raised = True
    check(raised, "正常态调用丢弃接口返回 InvalidOperationError（隔离前不丢帧）")

    # 容量满时新存储帧按 buffer_full 拒收并留痕。
    full = Simulation(Config(buffer_capacity=2, trigger_ticks=3, recovery_ticks=3))
    full.submit_frame(1, "storage")
    full.submit_frame(2, "storage")
    r = full.submit_frame(3, "storage")
    check(r.status == "rejected" and r.reason == "buffer_full",
          f"容量满时存储帧 #3 被记为 buffer_full 拒收（{r.status}/{r.reason}）")

    # 编号唯一约束。
    dup_raised = False
    try:
        full.submit_frame(1, "storage")
    except DuplicateFrameError:
        dup_raised = True
    check(dup_raised, "重复帧编号抛出 DuplicateFrameError")


def test_recovery_window_and_repause_reset() -> None:
    section("场景 4（必测）：连续无暂停满恢复拍数才恢复；恢复中再次暂停重新计算")
    sim = Simulation(Config(buffer_capacity=8, trigger_ticks=2, recovery_ticks=3))
    for number in (1, 2, 3):
        sim.submit_frame(number, "storage")
    sim.set_pause(10)
    sim.advance_tick()  # t1 进度 1
    sim.advance_tick()  # t2 进度 2 -> 隔离
    check(sim.isolation is IsolationState.ISOLATED and sim.tick == 2, "第 2 拍进入隔离")

    sim.resume_pause()  # 值班员解除 PFC 暂停，开始恢复观察
    r3 = sim.advance_tick()  # t3 无暂停：恢复进度 1；隔离期存储帧仍不发送
    check(r3.recovery_progress == 1 and r3.sent is None,
          "恢复观察第 1 拍：recovery_progress=1，隔离态存储帧仍被扣留不发送")
    check(sim.frames[1].status == "queued", "恢复窗口内积压存储帧保持 queued")

    r4 = sim.advance_tick()  # t4 恢复进度 2（未满 3）
    check(r4.recovery_progress == 2 and sim.isolation is IsolationState.ISOLATED,
          "仅连续 2 拍无暂停（< 恢复所需 3 拍），仍处于隔离")

    sim.set_pause(5)  # 恢复中途再次暂停
    check(sim.pause_status()["active"] is True, "恢复中重新设定暂停成功")
    r5 = sim.advance_tick()  # t5 暂停生效 -> 恢复计数清零
    check(r5.recovery_progress == 0 and r5.isolation_after == "isolated",
          "恢复观察期内再次暂停：recovery_progress 归零，状态保持隔离")
    check(any(e.type == "recovery_progress_reset" for e in sim.events),
          "事件流记录 recovery_progress_reset")

    sim.resume_pause()
    r6 = sim.advance_tick()  # t6 -> 1
    r7 = sim.advance_tick()  # t7 -> 2
    r8 = sim.advance_tick()  # t8 -> 3 -> 恢复
    check(r6.recovery_progress == 1 and r7.recovery_progress == 2, "重新连续无暂停后进度 1->2")
    check(sim.isolation is IsolationState.NORMAL and r8.isolation_after == "normal",
          "重新连续无暂停满 3 拍后第 8 拍末解除隔离")
    check(any(e.type == "isolation_recovered" and e.tick == 8 for e in sim.events),
          "isolation_recovered 事件记录在第 8 拍")

    r9 = sim.advance_tick()  # t9 恢复后下一拍：存储收发恢复
    check(r9.sent is not None and r9.sent["number"] == 1,
          "恢复后的下一拍发送积压最老存储帧 #1，收发恢复")
    check(sim.frames[1].status == "sent" and sim.frames[1].resolved_tick == 9,
          "#1 发送拍号为 9")
    assert_capacity_invariant(sim, "recovery")


def test_queries_and_records() -> None:
    section("场景 5：状态快照 / 帧记录过滤 / 事件时间线")
    sim = Simulation(Config(buffer_capacity=4, trigger_ticks=1, recovery_ticks=1))
    sim.submit_frame(1, "storage")
    sim.submit_frame(2, "management")
    sim.set_pause(1)
    sim.advance_tick()  # t1: 管理 #2 优先发送；暂停+存储积压 -> 触发隔离（trigger=1）
    snap = sim.snapshot()
    check(set(["tick", "config", "isolation", "pause", "occupancy", "queues",
               "counters", "last_tick", "events_total"]).issubset(snap.keys()),
          "快照包含全部要求的查询字段")
    check(snap["isolation"]["state"] == "isolated", "快照隔离状态为 isolated")
    check(snap["occupancy"]["storage"] == 1 and snap["occupancy"]["management"] == 0,
          "两级占用：storage=1（#1 积压），management=0（#2 已发）")
    check(snap["queues"]["storage"] == [1] and snap["queues"]["management"] == [],
          "队列编号顺序正确")

    sent = sim.frame_records(status="sent")
    check([f["number"] for f in sent] == [2], f"按状态过滤 sent 记录：{[f['number'] for f in sent]}")
    storage_records = sim.frame_records(kind="storage")
    check([f["number"] for f in storage_records] == [1], "按级别过滤 storage 记录")
    check(sim.get_frame(2).resolved_tick == 1, "单帧查询 #2 的发送拍号为 1")
    events = sim.events_tail(50)
    types = [e["type"] for e in events]
    check("frame_sent" in types and "isolation_triggered" in types and "pause_set" in types,
          f"事件时间线包含 pause_set/frame_sent/isolation_triggered：{types}")


def _trace_by_tick(result: dict) -> dict:
    return {entry["tick"]: entry for entry in result["trace"]}


def _expect_invalid(params_factory, tag: str) -> None:
    """直接调用引擎时越界参数必须抛 InvalidOperationError。"""
    sim = Simulation(Config(buffer_capacity=8, trigger_ticks=3, recovery_ticks=3))
    raised = False
    try:
        run_xoff_trial(sim, params_factory())
    except InvalidOperationError:
        raised = True
    check(raised, f"[{tag}] 越界/超容量参数抛出 InvalidOperationError")


def test_xoff_signal_cross_ticks() -> None:
    section("场景 6（必测）：XOFF 信号跨拍 —— 拍末首次达水位发出，在途发帧计数")
    # X1：C=10，起点已有 4 个存储帧；无限暂停使出口本场景不发存储帧；
    # W=6；上游 N=10 每拍一帧；数据 D=1；信号 S=3。
    # 手算时序（绝对拍号，T0=0）：
    #   T1 发 u1(s1->a2)；T2 收 u1 占用5、发 u2(s2->a3)；
    #   T3 收 u2 占用6 -> 拍末首次达 W，发 XOFF：issue=3，effective=3+3=6；
    #   T4 收 u3(占7) 发 u4(s4)；T5 收 u4(占8) 发 u5(s5)；
    #   T6 收 u5(占9)，XOFF 到达生效当拍停发（无 u6）；u5 照常到达。
    sim = Simulation(Config(buffer_capacity=10, trigger_ticks=100_000, recovery_ticks=3))
    for number in (1, 2, 3, 4):
        sim.submit_frame(number, "storage")
    sim.set_pause(None)  # 无限暂停：试算内出口不发送存储帧，占用只随到达增长

    result = run_xoff_trial(sim, XoffTrialParams(
        pending_frames=10, watermark=6,
        data_propagation_ticks=1, signal_propagation_ticks=3,
    ))
    by_tick = _trace_by_tick(result)

    check(result["start_tick"] == 0, f"起点拍号为接单时 tick=0（实际 {result['start_tick']}）")
    check(result["xoff_issued"] is True, "水位被触及，XOFF 已发出")
    check(result["xoff_issue_tick"] == 3,
          f"XOFF 在第 3 拍拍末首次达水位时发出（实际 {result['xoff_issue_tick']}）")
    check(result["xoff_effective_tick"] == 6,
          f"信号传播 3 拍后第 6 拍生效（实际 {result['xoff_effective_tick']}）")
    check(result["xoff"]["issue_basis"] == "first_cross_at_tick_end",
          f"发出依据为拍末首次跨越（实际 {result['xoff']['issue_basis']}）")
    check(result["xoff"]["issue_offset_from_start"] == 3
          and result["xoff"]["effective_offset_from_start"] == 6,
          "相对起点偏移同为 3/6")
    check(result["frames_sent_during_signal_transit"] == 2,
          f"信号在途（拍 4、5）上游发了 u4/u5 共 2 帧（实际 "
          f"{result['frames_sent_during_signal_transit']}）")
    check(result["upstream"]["sent_frames"] == 5,
          f"上游实际发出 5 帧后在生效拍停发（实际 {result['upstream']['sent_frames']}）")
    check(result["upstream"]["finish_reason"] == "xoff_received_stopped"
          and result["upstream"]["stop_tick"] == 6,
          f"终止原因为 XOFF 到达停发，停发拍=6（实际 {result['upstream']['finish_reason']}/"
          f"{result['upstream']['stop_tick']}）")
    send_ticks = [(item["upstream_seq"], item["send_tick"], item["arrival_tick"])
                  for item in result["upstream"]["send_ledger"]]
    check(send_ticks == [(1, 1, 2), (2, 2, 3), (3, 3, 4), (4, 4, 5), (5, 5, 6)],
          f"发送/到达台账逐帧正确：{send_ticks}")
    # 用台账独立复算在途计数（开区间 issue < send < effective）。
    recomputed = [it["upstream_seq"] for it in result["upstream"]["send_ledger"]
                  if 3 < it["send_tick"] < 6]
    check(recomputed == [4, 5], f"台账复算在途帧序号为 [4,5]（实际 {recomputed}）")
    check(by_tick[3]["xoff"]["event"] == "issued_at_tick_end", "第 3 拍 trace 记录 XOFF 拍末发出")
    check(by_tick[6]["xoff"]["event"] == "effective_arrived_at_upstream",
          "第 6 拍 trace 记录 XOFF 生效")
    check(by_tick[6]["upstream_stop"] is not None
          and by_tick[6]["upstream_stop"]["reason"] == "xoff_arrived",
          "生效拍当拍上游停发（trace 有 upstream_stop）")
    u5_arrival = [a for a in by_tick[6]["arrivals"] if a["upstream_seq"] == 5]
    check(len(u5_arrival) == 1 and u5_arrival[0]["status"] == "queued",
          "生效拍之前已发的 u5 照常到达并准入（已发帧照常到达）")
    check(result["buffer_full_rejected_count"] == 0
          and result["isolated_rejected_count"] == 0,
          "本场景无任何拒收（最高占用 9/10）")
    max_occ = max(e["occupancy_after"] for e in result["trace"])
    check(max_occ == 9 and all(e["occupancy_after"] <= 10 for e in result["trace"]),
          f"全程占用不超过容量，峰值 {max_occ}")
    check(result["completed_tick"] == 6 and result["ticks_simulated"] == 6,
          "全部到达与信号处理完后于第 6 拍结束试算")

    # 原会话必须纹丝不动（试算在深拷贝上）。
    check(sim.tick == 0 and sim.isolation is IsolationState.NORMAL,
          "试算后原演练拍号仍为 0、状态 normal")
    check(sim.occupancy()["total"] == 4 and [f.number for f in sim.storage_q] == [1, 2, 3, 4],
          "原演练队列与占用不变（仍是 #1..#4）")
    check(sim.pause_remaining is None, "原演练无限暂停状态不变")
    check(len(sim.frames) == 4, "原演练帧记录数仍为 4（合成试算帧不写入原会话）")

    # 6b：起点已达水位 -> 起点即发；S=2/D=2 时在途 1 帧，且终点要等晚到数据。
    sim_b = Simulation(Config(buffer_capacity=10, trigger_ticks=100_000, recovery_ticks=3))
    for number in range(1, 7):
        sim_b.submit_frame(number, "storage")  # O0=6 >= W=6
    sim_b.set_pause(None)
    rb = run_xoff_trial(sim_b, XoffTrialParams(
        pending_frames=5, watermark=6,
        data_propagation_ticks=2, signal_propagation_ticks=2,
    ))
    check(rb["xoff_issue_tick"] == 0 and rb["xoff_effective_tick"] == 2
          and rb["xoff"]["issue_basis"] == ISSUE_BASIS_START,
          f"起点已达水位：issue=0/eff=2/依据 start（实际 {rb['xoff_issue_tick']}/"
          f"{rb['xoff_effective_tick']}/{rb['xoff']['issue_basis']}）")
    check(rb["frames_sent_during_signal_transit"] == 1
          and [i["upstream_seq"] for i in rb["upstream"]["send_ledger"]] == [1],
          "S=2 时仅 T1 的 u1 落在在途窗口，T2 生效停发，共发出 1 帧、在途计 1")
    check(rb["completed_tick"] == 3,
          "XOFF 虽在 T2 生效，u1 经 D=2 于 T3 才到达，试算须等到 T3（已发帧都到达）")
    check(rb["arrivals"]["arrival_ledger"][0]["arrival_tick"] == 3
          and rb["arrivals"]["arrival_ledger"][0]["status"] == "queued",
          "u1 到达拍为 send(1)+D(2)=3 且被接纳")


def test_xoff_buffer_full_rejection() -> None:
    section("场景 7（必测）：满缓存拒收 —— 首个被拒帧的上游序号与到达拍；隔离拒收另计")
    # 7a：起点即满（C=4，O0=4，W=4），D=1/S=2，N=6。
    #   起点发 XOFF(issue=0,eff=2)；T1 发 u1->T2 到；T2 接收时 4/4 满 ->
    #   首个满缓存拒收 = 上游序号 1、到达拍 2；同拍 XOFF 生效停发。
    sim = Simulation(Config(buffer_capacity=4, trigger_ticks=100_000, recovery_ticks=3))
    for number in (1, 2, 3, 4):
        sim.submit_frame(number, "storage")
    sim.set_pause(None)
    r = run_xoff_trial(sim, XoffTrialParams(
        pending_frames=6, watermark=4,
        data_propagation_ticks=1, signal_propagation_ticks=2,
    ))
    check(r["first_buffer_full_rejection"] == {"upstream_seq": 1, "arrival_tick": 2},
          f"首个满缓存拒收为 u1@第2拍（实际 {r['first_buffer_full_rejection']}）")
    check(r["buffer_full_rejected_count"] == 1, "满缓存拒收共 1 帧")
    check(r["isolated_rejected_count"] == 0, "正常态无隔离拒收（两类分开计数）")
    first = r["arrivals"]["buffer_full_rejections"][0]
    check(first["upstream_seq"] == 1 and first["arrival_tick"] == 2
          and first["occupancy_at_arrival"] == 4 and first["capacity"] == 4,
          f"拒收明细带到达时占用 4/4：{first}")
    check(r["xoff_issue_tick"] == 0 and r["xoff_effective_tick"] == 2
          and r["frames_sent_during_signal_transit"] == 1,
          "该序列 XOFF 时序与在途计数正确（0->2，K=1）")
    check(sim.occupancy()["total"] == 4 and len(sim.frames) == 4,
          "拒收发生在深拷贝试算中，原会话仍为 4 帧、无试算记录")

    # 7b：拍末跨越水位后才出现满缓存拒收（C=6，O0=4，W=5，D=2，S=2，N=10）。
    #   T3 收 u1 占5 -> 拍末发 XOFF(issue=3,eff=5)；
    #   T4 收 u2 占6；T5 收 u3 时 6/6 满 -> 首拒 u3@5；T5 生效停发前 T4 已发 u4->T6；
    #   T6 收 u4 同样满 -> 第二拒 u4@6。在途窗口 (3,5) 内仅 T4 发的 u4 -> K=1。
    sim_b = Simulation(Config(buffer_capacity=6, trigger_ticks=100_000, recovery_ticks=3))
    for number in (1, 2, 3, 4):
        sim_b.submit_frame(number, "storage")
    sim_b.set_pause(None)
    rb = run_xoff_trial(sim_b, XoffTrialParams(
        pending_frames=10, watermark=5,
        data_propagation_ticks=2, signal_propagation_ticks=2,
    ))
    check(rb["xoff_issue_tick"] == 3 and rb["xoff_effective_tick"] == 5,
          f"跨越路径 issue=3/eff=5（实际 {rb['xoff_issue_tick']}/{rb['xoff_effective_tick']}）")
    check(rb["first_buffer_full_rejection"] == {"upstream_seq": 3, "arrival_tick": 5},
          f"首个满缓存拒收为 u3@第5拍（实际 {rb['first_buffer_full_rejection']}）")
    check([(x["upstream_seq"], x["arrival_tick"])
           for x in rb["arrivals"]["buffer_full_rejections"]] == [(3, 5), (4, 6)],
          "两帧满缓存拒收按到达顺序列出 u3@5、u4@6")
    check(rb["arrivals"]["admitted"] == 2, "u1/u2 在满之前准入，共接纳 2 个到达帧")
    check(rb["frames_sent_during_signal_transit"] == 1
          and [i["upstream_seq"] for i in rb["upstream"]["send_ledger"]] == [1, 2, 3, 4],
          "在途仅 u4（T4 发送）；上游共发出 u1..u4")
    for entry in rb["trace"]:
        for arr in entry["arrivals"]:
            if arr["reason"] == "buffer_full":
                check(arr["occupancy_after"] == 6,
                      f"T{entry['tick']} 拒收时占用恰为容量 6")
    check(rb["isolated_rejected_count"] == 0, "7b 全程 normal，隔离拒收为 0")

    # 7c：出口按原规则每拍发一帧排空，即使起点达水位也不发生满缓存拒收，
    #     且混合队列严格 FIFO（原有 #1/#2/#3 先于试算到达帧发送）。
    sim_c = Simulation(Config(buffer_capacity=3, trigger_ticks=100_000, recovery_ticks=3))
    for number in (1, 2, 3):
        sim_c.submit_frame(number, "storage")  # O0=3=W -> 起点 XOFF(0->3, S=3)
    rc = run_xoff_trial(sim_c, XoffTrialParams(
        pending_frames=3, watermark=3,
        data_propagation_ticks=1, signal_propagation_ticks=3,
    ))
    by_c = _trace_by_tick(rc)
    check(rc["buffer_full_rejected_count"] == 0 and rc["isolated_rejected_count"] == 0,
          "出口逐拍排空，无拒收")
    check([by_c[t]["egress"]["sent_number"] for t in (1, 2, 3)] == [1, 2, 3],
          "试算出口仍按原 FIFO 规则逐拍发送原有最老帧 #1/#2/#3")
    check(rc["trial_final_state"]["occupancy"]["total"] == 2,
          "试算终点积压为后到达的 u1/u2 两帧（它们在 #3 之后入队）")


def test_xoff_isolated_separate_and_state_continuation() -> None:
    section("场景 8：接单状态接续 —— 隔离拒收另计、暂停计时接续、原演练不受影响")
    # 8a：接单时已处于隔离（真实演练流程跑到 T0=2），6 帧占满 C=6，暂停剩余 8 拍。
    sim = Simulation(Config(buffer_capacity=6, trigger_ticks=2, recovery_ticks=3))
    for number in range(1, 7):
        sim.submit_frame(number, "storage")
    sim.set_pause(10)
    sim.advance_tick()  # T1：进度 1
    sim.advance_tick()  # T2：进度 2 -> 拍末隔离
    check(sim.tick == 2 and sim.isolation is IsolationState.ISOLATED, "前置：原演练第 2 拍进入隔离")

    r = run_xoff_trial(sim, XoffTrialParams(
        pending_frames=5, watermark=6,
        data_propagation_ticks=1, signal_propagation_ticks=2,
    ))
    check(r["start_tick"] == 2, f"起点拍号接续为 2（实际 {r['start_tick']}）")
    check(r["xoff_issue_tick"] == 2 and r["xoff_effective_tick"] == 4,
          f"起点占用 6>=W6 即在第 2 拍（起点）发 XOFF，第 4 拍生效（实际 "
          f"{r['xoff_issue_tick']}/{r['xoff_effective_tick']}）")
    check(r["isolated_rejected_count"] == 1
          and r["arrivals"]["isolated_rejections"] == [{"upstream_seq": 1, "arrival_tick": 4}],
          f"隔离态到达的 u1@4 记为隔离拒收且单独列出：{r['arrivals']['isolated_rejections']}")
    check(r["buffer_full_rejected_count"] == 0 and r["first_buffer_full_rejection"] is None,
          "隔离拒收不计入满缓存拒收，首个满缓存拒收为 null")
    t4 = _trace_by_tick(r)[4]
    check(t4["arrivals"][0]["reason"] == "isolated"
          and t4["egress"]["isolation_after"] == "isolated",
          "第 4 拍 trace 中到达帧 reason=isolated，试算状态机保持隔离")
    check(r["trial_final_state"]["isolation"]["state"] == "isolated"
          and r["trial_final_state"]["isolation"]["isolated_since_tick"] == 2,
          "试算拷贝从接单时点接续隔离状态（isolated_since_tick 仍为 2）")

    # 原演练完全不受试算影响，且随后可照常推进。
    check(sim.tick == 2 and sim.isolation is IsolationState.ISOLATED,
          "试算后原会话拍号仍为 2、仍隔离")
    check(sim.pause_status()["remaining_ticks"] == 8,
          "原会话限时暂停剩余仍为 8 拍（试算内的倒计时发生在深拷贝上）")
    check([f.number for f in sim.storage_q] == list(range(1, 7)),
          "原会话 6 个积压存储帧编号与顺序不变")
    check(len(sim.frames) == 6, "原会话帧记录仍只有 #1..#6")
    nxt = sim.advance_tick()  # 原演练照常推进第 3 拍
    check(nxt.tick == 3 and sim.tick == 3 and nxt.paused is True
          and sim.pause_status()["remaining_ticks"] == 7,
          "试算后原演练 /tick 照常从第 3 拍接续，暂停倒计时 8->7")

    # 8b：接单时有限暂停仅剩 1 拍 —— 试算内第 1 拍仍暂停（管理帧优先发送），
    #     拍末暂停用尽；第 2 拍起暂停解除、存储帧恢复发送；原会话剩余仍为 1。
    sim_b = Simulation(Config(buffer_capacity=20, trigger_ticks=2, recovery_ticks=3))
    for number in (1, 2, 3):
        sim_b.submit_frame(number, "storage")
    sim_b.submit_frame(100, "management")
    sim_b.set_pause(1)  # 尚未推进：remaining=1
    rb = run_xoff_trial(sim_b, XoffTrialParams(
        pending_frames=3, watermark=1,
        data_propagation_ticks=5, signal_propagation_ticks=2,
    ))
    bt = _trace_by_tick(rb)
    check(bt[1]["egress"]["paused"] is True
          and bt[1]["egress"]["sent_number"] == 100
          and bt[1]["egress"]["sent_kind"] == "management"
          and bt[1]["egress"]["pause_remaining_after"] == 0,
          "接续时点的第 1 试算拍：暂停仍生效，管理帧 #100 严格优先发送，拍末暂停用尽")
    check(bt[2]["egress"]["paused"] is False
          and bt[2]["egress"]["sent_number"] == 1,
          "第 2 试算拍暂停已解除，恢复发送最老存储帧 #1")
    check(sim_b.tick == 0 and sim_b.pause_status()["remaining_ticks"] == 1
          and sim_b.occupancy()["total"] == 4,
          "原会话停在接单时点 tick=0、暂停剩余 1、占用 4，未被试算推进")

    # 8c：上游在 XOFF 生效前就发完全部 N，且全程未达水位 -> 不发 XOFF 的终止路径。
    sim_c = Simulation(Config(buffer_capacity=10, trigger_ticks=3, recovery_ticks=3))
    rc = run_xoff_trial(sim_c, XoffTrialParams(
        pending_frames=2, watermark=8,
        data_propagation_ticks=1, signal_propagation_ticks=3,
    ))
    check(rc["xoff_issued"] is False and rc["xoff_issue_tick"] is None
          and rc["xoff_effective_tick"] is None
          and rc["xoff"]["issue_basis"] == ISSUE_BASIS_NEVER,
          "占用始终未达 W=8：不发 XOFF，发出/生效拍号为 null，依据 never_reached")
    check(rc["upstream"]["sent_frames"] == 2
          and rc["upstream"]["finish_reason"] == "all_pending_sent"
          and rc["frames_sent_during_signal_transit"] == 0,
          "2 帧全部发完（all_pending_sent），无信号在途计数")
    check(rc["completed_tick"] == 3 and rc["first_buffer_full_rejection"] is None,
          "等到最后一帧到达（u2: 2+1=3）后结束，无拒收")

    # 8d：入参边界与动态水位校验。
    _expect_invalid(lambda: XoffTrialParams(0, 1, 1, 1), "N=0 越界")
    _expect_invalid(lambda: XoffTrialParams(2001, 1, 1, 1), "N=2001 越界")
    _expect_invalid(lambda: XoffTrialParams(1, 1, 0, 1), "D=0 越界")
    _expect_invalid(lambda: XoffTrialParams(1, 1, 1001, 1), "D=1001 越界")
    _expect_invalid(lambda: XoffTrialParams(1, 1, 1, 1001), "S=1001 越界")
    _expect_invalid(lambda: XoffTrialParams(1, 9, 1, 1), "W>当前容量 8 拒绝")
    # 合法边界值不抛错（C=1 且已有 1 帧 -> O0=W=1 起点即发；D=S=1000 拉长跨拍）。
    edge_sim = Simulation(Config(buffer_capacity=1, trigger_ticks=1, recovery_ticks=1))
    edge_sim.submit_frame(1, "storage")
    edge = run_xoff_trial(edge_sim, XoffTrialParams(1, 1, 1000, 1000))
    check(edge["params"]["pending_frames"] == 1 and edge["xoff_issue_tick"] == 0
          and edge["xoff_effective_tick"] == 1000,
          "边界值 N=1/W=1(=容量)/D=S=1000 可正常试算（起点即发，信号第 1000 拍生效）")


def main() -> int:
    print("PFC 单出口演练核心自测（纯标准库）")
    print(f"仓库根目录：{ROOT}")
    test_scheduling_priority_and_fifo()
    test_pause_renewal_carries_wait_ticks()
    test_isolation_reject_discard_and_management_protection()
    test_recovery_window_and_repause_reset()
    test_queries_and_records()
    test_xoff_signal_cross_ticks()
    test_xoff_buffer_full_rejection()
    test_xoff_isolated_separate_and_state_continuation()

    print("\n" + "=" * 60)
    print(f"断言 {CHECKS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        print("失败项：")
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print("全部自测通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
