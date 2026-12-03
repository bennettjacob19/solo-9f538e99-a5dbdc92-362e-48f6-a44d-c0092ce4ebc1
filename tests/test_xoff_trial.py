"""XOFF 缓冲余量试算接口测试（FastAPI TestClient）。

覆盖任务新增需求：
- POST /xoff/trial 用当前出口状态独立试算，原会话不被修改；
- 信号跨拍：起点未达水位 -> 拍末首次达水位发 XOFF，issue/effective 拍号与
  信号在途期间上游发帧数；
- 满缓存拒收：首个被拒帧的上游序号与到达拍；隔离拒收另计；
- 接单时的队列/配置/暂停/隔离状态接续，原演练随后可照常 /tick；
- GET 版本、宽松字段别名、422 边界与水位超容量 409、OpenAPI 暴露。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app, sim

DEFAULT_CONFIG = {"buffer_capacity": 8, "trigger_ticks": 3, "recovery_ticks": 3}


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        c.post("/reset", json={"config": DEFAULT_CONFIG})
        yield c
    sim.reset()


def _setup_paused_backlog(
    client: TestClient, capacity: int, frames: int, *, pause_ticks: "int | None" = None
) -> None:
    """重置为大触发阈值配置，预载 frames 个存储帧；默认设定无限存储暂停。

    pause_ticks=None（默认）= 无限暂停；传正整数 = 限时暂停该拍数。
    """
    client.post("/reset", json={
        "config": {"buffer_capacity": capacity, "trigger_ticks": 100000, "recovery_ticks": 3}
    })
    for n in range(1, frames + 1):
        r = client.post("/frames", json={"number": n, "kind": "storage"})
        assert r.status_code == 200 and r.json()["status"] == "queued"
    # duration_ticks=null（或缺省）在本应用中即无限暂停。
    client.post("/storage/pause", json={"duration_ticks": pause_ticks})


def test_xoff_signal_cross_ticks_canonical(client: TestClient) -> None:
    """C=10/O0=4/无限暂停；W=6,N=10,D=1,S=3 -> issue=3, effective=6, K=2。"""
    _setup_paused_backlog(client, capacity=10, frames=4)
    r = client.post("/xoff/trial", json={
        "pending_frames": 10,
        "watermark": 6,
        "data_propagation_ticks": 1,
        "signal_propagation_ticks": 3,
    })
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["start_tick"] == 0
    assert b["xoff_issued"] is True
    assert b["xoff_issue_tick"] == 3
    assert b["xoff_effective_tick"] == 6
    assert b["xoff"]["issue_basis"] == "first_cross_at_tick_end"
    assert b["frames_sent_during_signal_transit"] == 2
    assert b["upstream"]["sent_frames"] == 5
    assert b["upstream"]["finish_reason"] == "xoff_received_stopped"
    assert b["buffer_full_rejected_count"] == 0
    assert b["isolated_rejected_count"] == 0
    assert b["first_buffer_full_rejection"] is None
    # 台账与逐拍 trace 可复算
    assert [(x["upstream_seq"], x["send_tick"], x["arrival_tick"])
            for x in b["upstream"]["send_ledger"]] == [
        (1, 1, 2), (2, 2, 3), (3, 3, 4), (4, 4, 5), (5, 5, 6)
    ]
    assert len(b["trace"]) == 6
    assert b["live_session"]["unchanged"] is True
    assert b["live_session"]["tick_after_trial"] == 0


def test_xoff_start_watermark_first_buffer_full(client: TestClient) -> None:
    """起点已满 C=4/O0=4/W=4,D=1,S=2,N=6 -> 起点发 XOFF；u1@2 首个满缓存拒收。"""
    _setup_paused_backlog(client, capacity=4, frames=4)
    r = client.post("/xoff/trial", json={
        "pending_frames": 6, "watermark": 4,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 2,
    })
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["xoff_issue_tick"] == 0 and b["xoff_effective_tick"] == 2
    assert b["xoff"]["issue_basis"] == "start_reached_watermark"
    assert b["frames_sent_during_signal_transit"] == 1
    assert b["buffer_full_rejected_count"] == 1
    assert b["isolated_rejected_count"] == 0
    assert b["first_buffer_full_rejection"] == {"upstream_seq": 1, "arrival_tick": 2}
    assert b["arrivals"]["buffer_full_rejections"][0]["occupancy_at_arrival"] == 4


def test_xoff_cross_then_two_buffer_full_rejections(client: TestClient) -> None:
    """C=6/O0=4/W=5,D=2,S=2,N=10 -> 首拒 u3@5，次拒 u4@6。"""
    _setup_paused_backlog(client, capacity=6, frames=4)
    r = client.post("/xoff/trial", json={
        "pending_frames": 10, "watermark": 5,
        "data_propagation_ticks": 2, "signal_propagation_ticks": 2,
    })
    b = r.json()
    assert b["xoff_issue_tick"] == 3 and b["xoff_effective_tick"] == 5
    assert b["first_buffer_full_rejection"] == {"upstream_seq": 3, "arrival_tick": 5}
    assert [(x["upstream_seq"], x["arrival_tick"])
            for x in b["arrivals"]["buffer_full_rejections"]] == [(3, 5), (4, 6)]
    assert b["frames_sent_during_signal_transit"] == 1


def test_xoff_isolated_rejections_counted_separately_and_live_continues(client: TestClient) -> None:
    """接单时已隔离（真实演练跑到 T2）；试算中到达帧记 isolated，原会话不变且可继续 /tick。"""
    client.post("/reset", json={"config": {
        "buffer_capacity": 6, "trigger_ticks": 2, "recovery_ticks": 3}})
    for n in range(1, 7):
        client.post("/frames", json={"number": n, "kind": "storage"})
    client.post("/storage/pause", json={"duration_ticks": 10})
    client.post("/tick")
    t2 = client.post("/tick").json()["reports"][0]
    assert t2["isolation_after"] == "isolated"
    state_before = client.get("/state").json()
    assert state_before["tick"] == 2 and state_before["isolation"]["state"] == "isolated"

    r = client.post("/xoff/trial", json={
        "pending_frames": 5, "watermark": 6,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 2,
    })
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["start_tick"] == 2
    assert b["xoff_issue_tick"] == 2 and b["xoff_effective_tick"] == 4
    assert b["isolated_rejected_count"] == 1
    assert b["arrivals"]["isolated_rejections"] == [{"upstream_seq": 1, "arrival_tick": 4}]
    assert b["buffer_full_rejected_count"] == 0
    assert b["first_buffer_full_rejection"] is None

    # 原演练快照逐字段不变
    state_after_trial = client.get("/state").json()
    assert state_after_trial["tick"] == 2
    assert state_after_trial["isolation"]["state"] == "isolated"
    assert state_after_trial["occupancy"] == state_before["occupancy"]
    assert state_after_trial["queues"] == state_before["queues"]
    assert state_after_trial["pause"]["remaining_ticks"] == 8
    frames = client.get("/frames").json()["frames"]
    assert sorted(f["number"] for f in frames) == [1, 2, 3, 4, 5, 6]

    # 原演练照常推进第 3 拍（暂停倒计时 8->7，隔离中存储不发送）
    t3 = client.post("/tick").json()["reports"][0]
    assert t3["tick"] == 3 and t3["paused"] is True and t3["sent"] is None
    assert client.get("/state").json()["pause"]["remaining_ticks"] == 7


def test_xoff_does_not_mutate_session_even_with_alias_payload(client: TestClient) -> None:
    """宽松别名字段（pending_storage_frames/xoff_watermark/data_delay_ticks/...）可用；
    且试算前后 /state 与 /frames 完全一致。"""
    _setup_paused_backlog(client, capacity=8, frames=3, pause_ticks=5)
    before_state = client.get("/state").json()
    before_frames = client.get("/frames").json()
    r = client.post("/xoff/trial", json={
        "pending_storage_frames": 20,
        "xoff_watermark": 8,
        "data_delay_ticks": 4,
        "signal_delay_ticks": 2,
        "备注": "中文/别名混写应被忽略 extra 或识别",
    })
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["params"]["pending_frames"] == 20
    assert b["params"]["watermark"] == 8
    assert b["params"]["data_propagation_ticks"] == 4
    assert b["params"]["signal_propagation_ticks"] == 2
    after_state = client.get("/state").json()
    after_frames = client.get("/frames").json()
    assert after_state["tick"] == before_state["tick"]
    assert after_state["occupancy"] == before_state["occupancy"]
    assert after_frames["count"] == before_frames["count"]
    assert [f["number"] for f in after_frames["frames"]] == [1, 2, 3]


def test_xoff_get_endpoint_matches_post(client: TestClient) -> None:
    _setup_paused_backlog(client, capacity=4, frames=4)
    params = {
        "pending_frames": 6, "watermark": 4,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 2,
    }
    rg = client.get("/xoff/trial", params=params)
    assert rg.status_code == 200, rg.text
    bg = rg.json()
    assert bg["first_buffer_full_rejection"] == {"upstream_seq": 1, "arrival_tick": 2}
    assert bg["xoff_issue_tick"] == 0 and bg["xoff_effective_tick"] == 2
    # GET 越界 -> 422
    bad = client.get("/xoff/trial", params={**params, "pending_frames": 0})
    assert bad.status_code == 422
    bad2 = client.get("/xoff/trial", params={**params, "signal_propagation_ticks": 1001})
    assert bad2.status_code == 422


def test_xoff_validation_ranges_and_dynamic_watermark(client: TestClient) -> None:
    client.put("/config", json=DEFAULT_CONFIG)  # capacity=8
    base = {
        "pending_frames": 10, "watermark": 5,
        "data_propagation_ticks": 2, "signal_propagation_ticks": 2,
    }
    assert client.post("/xoff/trial", json={**base, "pending_frames": 1}).status_code == 200
    assert client.post("/xoff/trial", json={**base, "pending_frames": 2000}).status_code == 200
    assert client.post("/xoff/trial", json={**base, "pending_frames": 0}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "pending_frames": 2001}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "data_propagation_ticks": 0}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "data_propagation_ticks": 1001}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "signal_propagation_ticks": 0}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "signal_propagation_ticks": 1001}).status_code == 422
    assert client.post("/xoff/trial", json={**base, "watermark": 0}).status_code == 422
    # 水位超过当前总容量（动态上限）-> 409 业务错误
    r = client.post("/xoff/trial", json={**base, "watermark": 9})
    assert r.status_code == 409
    assert r.json()["code"] == "InvalidOperationError"
    # 水位恰等于容量 -> 200
    assert client.post("/xoff/trial", json={**base, "watermark": 8}).status_code == 200


def test_xoff_never_reaches_watermark(client: TestClient) -> None:
    """空会话、无暂停、少量上游帧被出口逐拍发完，水位始终不达 W -> 不发 XOFF。"""
    client.post("/reset", json={"config": DEFAULT_CONFIG})
    r = client.post("/xoff/trial", json={
        "pending_frames": 2, "watermark": 8,
        "data_propagation_ticks": 1, "signal_propagation_ticks": 3,
    })
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["xoff_issued"] is False
    assert b["xoff_issue_tick"] is None and b["xoff_effective_tick"] is None
    assert b["xoff"]["issue_basis"] == "never_reached_watermark"
    assert b["upstream"]["finish_reason"] == "all_pending_sent"
    assert b["frames_sent_during_signal_transit"] == 0
    assert b["first_buffer_full_rejection"] is None
    assert b["completed_tick"] == 3  # u2 send T2 + D1 = T3 到达并被出口发送


def test_xoff_openapi_exposed_in_docs(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    assert "/xoff/trial" in spec["paths"]
    methods = spec["paths"]["/xoff/trial"]
    assert {"get", "post"} <= set(methods)
    schema_name = methods["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
    assert schema_name == "XoffTrialIn"
    schema = spec["components"]["schemas"]["XoffTrialIn"]
    props = schema["properties"]
    for key in ("pending_frames", "watermark", "data_propagation_ticks", "signal_propagation_ticks"):
        assert key in props
    # /docs 页面仍可打开
    assert client.get("/docs").status_code == 200
