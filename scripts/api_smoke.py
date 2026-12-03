#!/usr/bin/env python3
"""对运行中的 PFC 演练服务做端到端 HTTP 冒烟（仅标准库 urllib）。

用法：
    python scripts/api_smoke.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

典型用法（Docker Compose 启动后）：
    docker compose up --build -d
    python scripts/api_smoke.py http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")
BASE = BASE.rstrip("/")

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        FAILURES.append(msg)


def call(method: str, path: str, body: Optional[dict] = None, expect_status: int = 200) -> Any:
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    parsed = json.loads(raw) if raw else None
    check(status == expect_status, f"{method} {path} -> HTTP {status}（期望 {expect_status}）")
    if status != expect_status:
        print(f"        响应: {raw[:400]}")
    return parsed


def post_tick() -> dict:
    return call("POST", "/tick")["reports"][0]


def main() -> int:
    print(f"PFC 演练 HTTP 冒烟，目标 {BASE}")

    health = call("GET", "/health")
    check(health and health.get("status") == "ok", "GET /health 返回 ok")

    call("POST", "/reset", {"config": {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}})
    call("PUT", "/config", {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3})

    # 提交 4 个存储帧
    for n in (1, 2, 3, 4):
        rec = call("POST", "/frames", {"number": n, "kind": "storage"})
        check(rec["status"] == "queued", f"存储帧 #{n} 入队")

    # 设定 2 拍暂停，推进 2 拍（进度 1->2，暂停用尽）
    pause = call("POST", "/storage/pause", {"duration_ticks": 2})
    check(pause["pause"]["remaining_ticks"] == 2, "设定暂停 2 拍")
    t1 = post_tick()
    t2 = post_tick()
    check(t1["trigger_progress"] == 1 and t2["trigger_progress"] == 2, "前两拍触发进度 1->2")

    # 续延 5 拍（沿用已等拍数）-> 第 3 个条件拍隔离
    call("POST", "/storage/pause", {"duration_ticks": 5})
    t3 = post_tick()
    state = call("GET", "/state")
    check(t3["isolation_after"] == "isolated" and state["isolation"]["state"] == "isolated",
          "续延后第 3 拍触发隔离")

    # 隔离拒收新存储帧
    rej = call("POST", "/frames", {"number": 5, "kind": "storage"})
    check(rej["status"] == "rejected" and rej["reason"] == "isolated", "隔离中存储帧 #5 被拒收留痕")

    # 重复编号 -> 409
    call("POST", "/frames", {"number": 1, "kind": "storage"}, expect_status=409)

    # 丢弃最老积压 #1，提交管理帧 #100
    disc = call("POST", "/isolation/discard-storage", {"count": 1})
    check(disc["discarded_numbers"] == [1], "丢弃最老存储积压 #1")
    mgmt = call("POST", "/frames", {"number": 100, "kind": "management"})
    check(mgmt["status"] == "queued", "存储占位下管理帧 #100 仍被接纳")

    t4 = post_tick()
    check(t4["sent"] is not None and t4["sent"]["number"] == 100, "管理帧 #100 严格优先发送")

    # 恢复窗口中再次暂停 -> 重新计算
    call("POST", "/storage/resume")
    t5 = post_tick()
    t6 = post_tick()
    check(t5["recovery_progress"] == 1 and t6["recovery_progress"] == 2, "恢复观察连续 2 拍")
    call("POST", "/storage/pause", {"duration_ticks": 3})
    t7 = post_tick()
    check(t7["recovery_progress"] == 0 and t7["isolation_after"] == "isolated",
          "恢复中再次暂停，恢复计数清零")
    call("POST", "/storage/resume")
    post_tick()
    post_tick()
    t10 = post_tick()
    check(t10["isolation_after"] == "normal", "重新连续无暂停满 3 拍后恢复")
    t11 = post_tick()
    check(t11["sent"] is not None and t11["sent"]["number"] == 2, "恢复后发送最老剩余存储帧 #2")

    # 查询三类记录
    dropped = call("GET", "/frames?status=dropped")["frames"]
    check([f["number"] for f in dropped] == [1], "丢弃记录包含 #1")
    rejected = call("GET", "/frames?status=rejected")["frames"]
    check([f["number"] for f in rejected] == [5], "拒收记录包含 #5")
    sent = call("GET", "/frames?status=sent")["frames"]
    check({f["number"] for f in sent} == {100, 2}, f"发送记录为 #100/#2，实际 {[f['number'] for f in sent]}")

    events = call("GET", "/events?limit=500")["events"]
    etypes = {e["type"] for e in events}
    check({"isolation_triggered", "recovery_progress_reset", "isolation_recovered"} <= etypes,
          "事件时间线含隔离触发/恢复重算/隔离恢复")

    final_state = call("GET", "/state")
    occ = final_state["occupancy"]
    check(occ["total"] <= occ["capacity"] and occ["storage"] + occ["management"] == occ["total"],
          f"最终两级占用不变量成立：{occ}")

    # ============================================================ XOFF 试算
    print("\n-- XOFF 缓冲余量试算 --")
    # 场景 A（信号跨拍）：C=10、4 个存储积压、无限暂停；W=6,N=10,D=1,S=3
    call("POST", "/reset", {"config": {"buffer_capacity": 10, "trigger_ticks": 100000, "recovery_ticks": 3}})
    for n in (1, 2, 3, 4):
        call("POST", "/frames", {"number": n, "kind": "storage"})
    call("POST", "/storage/pause", {"duration_ticks": None})
    trial = call("POST", "/xoff/trial", {
        "pending_frames": 10, "watermark": 6,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 3,
    })
    check(trial is not None and trial["start_tick"] == 0, "XOFF 试算起点拍号=0")
    check(trial["xoff_issue_tick"] == 3 and trial["xoff_effective_tick"] == 6,
          f"信号跨拍：XOFF 发出拍=3、生效拍=6（实际 {trial['xoff_issue_tick']}/"
          f"{trial['xoff_effective_tick']}）")
    check(trial["xoff"]["issue_basis"] == "first_cross_at_tick_end", "未达起点水位 -> 拍末首次跨越发出")
    check(trial["frames_sent_during_signal_transit"] == 2,
          f"信号在途期间上游发 2 帧（实际 {trial['frames_sent_during_signal_transit']}）")
    check(trial["upstream"]["sent_frames"] == 5
          and trial["upstream"]["finish_reason"] == "xoff_received_stopped",
          "上游发 5 帧后在生效拍停发")
    check(trial["buffer_full_rejected_count"] == 0
          and trial["isolated_rejected_count"] == 0, "跨拍场景无拒收")
    check(trial["live_session"]["unchanged"] is True
          and trial["live_session"]["tick_after_trial"] == 0, "试算不改动原会话拍号")
    live_state = call("GET", "/state")
    check(live_state["tick"] == 0 and live_state["occupancy"]["total"] == 4
          and live_state["isolation"]["state"] == "normal",
          "试算后 GET /state 原演练仍是 tick=0/占用4/normal")

    # 场景 B（满缓存拒收 + 别名兼容）：C=4 占满、W=4 起点即发；别名入参
    call("POST", "/reset", {"config": {"buffer_capacity": 4, "trigger_ticks": 100000, "recovery_ticks": 3}})
    for n in (1, 2, 3, 4):
        call("POST", "/frames", {"number": n, "kind": "storage"})
    call("POST", "/storage/pause", {"duration_ticks": None})
    trial2 = call("POST", "/xoff/trial", {
        "pending_storage_frames": 6, "xoff_watermark": 4,
        "data_delay_ticks": 1, "signal_delay_ticks": 2,
    })
    check(trial2["xoff_issue_tick"] == 0 and trial2["xoff_effective_tick"] == 2
          and trial2["xoff"]["issue_basis"] == "start_reached_watermark",
          "起点已达水位 -> 起点即发 XOFF（0->2）")
    check(trial2["first_buffer_full_rejection"] == {"upstream_seq": 1, "arrival_tick": 2},
          f"首个满缓存拒收=上游序号1@到达拍2（实际 {trial2['first_buffer_full_rejection']}）")
    check(trial2["buffer_full_rejected_count"] == 1 and trial2["isolated_rejected_count"] == 0,
          "满缓存拒收 1 帧、隔离拒收 0 帧（分开计数）")

    # 场景 C（隔离拒收另计）：真实流程跑到隔离后再试算
    call("POST", "/reset", {"config": {"buffer_capacity": 6, "trigger_ticks": 2, "recovery_ticks": 3}})
    for n in range(1, 7):
        call("POST", "/frames", {"number": n, "kind": "storage"})
    call("POST", "/storage/pause", {"duration_ticks": 10})
    call("POST", "/tick")
    call("POST", "/tick")  # T2 末隔离
    trial3 = call("POST", "/xoff/trial", {
        "pending_frames": 5, "watermark": 6,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 2,
    })
    check(trial3["start_tick"] == 2 and trial3["xoff_issue_tick"] == 2,
          "隔离接单时点起点拍号接续为 2")
    check(trial3["isolated_rejected_count"] == 1
          and trial3["arrivals"]["isolated_rejections"] == [{"upstream_seq": 1, "arrival_tick": 4}],
          "隔离态到达帧按 isolated 单独计数（u1@4）")
    check(trial3["buffer_full_rejected_count"] == 0
          and trial3["first_buffer_full_rejection"] is None,
          "隔离拒收不计入满缓存拒收")
    # 原演练仍可推进
    t3 = post_tick()
    check(t3["tick"] == 3 and t3["isolation_after"] == "isolated", "试算后原演练第 3 拍照常推进")

    # GET 版本 + 参数校验（先回到 C=10 空会话，W=8 合法且全程不达水位）
    call("POST", "/reset", {"config": {"buffer_capacity": 10, "trigger_ticks": 3, "recovery_ticks": 3}})
    got = call("GET", "/xoff/trial?pending_frames=2&watermark=8&data_propagation_ticks=1"
                     "&signal_propagation_ticks=3")
    check(got is not None and got.get("xoff_issued") is False
          and got.get("xoff", {}).get("issue_basis") == "never_reached_watermark",
          "GET /xoff/trial 可用且覆盖未达水位路径")
    call("POST", "/xoff/trial", {"pending_frames": 0, "watermark": 1,
                                 "data_propagation_ticks": 1, "signal_propagation_ticks": 1},
         expect_status=422)
    call("POST", "/xoff/trial", {"pending_frames": 1, "watermark": 99,
                                 "data_propagation_ticks": 1, "signal_propagation_ticks": 1},
         expect_status=409)
    call("GET", "/xoff/trial?pending_frames=2001&watermark=1&data_propagation_ticks=1&signal_propagation_ticks=1",
         expect_status=422)

    print(f"\nHTTP 冒烟断言 {CHECKS} 项，失败 {len(FAILURES)} 项")
    if FAILURES:
        for msg in FAILURES:
            print(f"  - {msg}")
        return 1
    print("HTTP 端到端冒烟全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
