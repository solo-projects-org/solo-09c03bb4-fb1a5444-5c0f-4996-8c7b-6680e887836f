"""端到端自测：留存策略最少性、平衡校验、整表复原、勘误流程。"""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# 一天配平的完整抄表数（整立方米）
BALANCED = {
    "M01": 100, "M02": 80, "M03": 60, "M04": 40, "M05": 50,
    "M06": 60, "M07": 90, "M08": 100, "M09": 50, "M10": 30, "M11": 20,
}
# J1: 100 = 60+40  J2: 80+60 = 50+90  J3: 40+50 = 60+30  J4: 60+90 = 100+50

EXPECTED_DROPPED = {"M01", "M02", "M04", "M06"}   # 4 个内部节点 => 秩 4
EXPECTED_KEPT = {"M03", "M05", "M07", "M08", "M09", "M10", "M11"}


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def submit(client, readings, day="2026-11-29"):
    return client.post("/archives", json={"archive_date": day, "readings": readings})


# ---------- 管网与留存策略 ----------

def test_network_and_retention_policy(client):
    resp = client.get("/network")
    assert resp.status_code == 200
    body = resp.json()
    policy = body["retention_policy"]
    assert policy["total_meters"] == 11
    assert set(policy["dropped_meter_ids"]) == EXPECTED_DROPPED
    assert set(policy["kept_meter_ids"]) == EXPECTED_KEPT
    # 条数最少：|kept| = |E| - rank(内部节点关联矩阵) = 11 - 4 = 7
    assert policy["kept_count"] == 7
    # 审计必留表一只都不能丢
    assert {"M08", "M09"} <= set(policy["kept_meter_ids"])
    # 边界直达管段 M11 不进任何平衡方程，必须始终留存
    assert "M11" in policy["kept_meter_ids"]
    boundary = {n["node_id"] for n in body["nodes"] if n["is_boundary"]}
    assert boundary == {"SRC_A", "SRC_B", "DST_C", "DST_D"}
    assert body["internal_nodes"] == ["J1", "J2", "J3", "J4"]


# ---------- 入档校验 ----------

def test_submit_balanced_day(client):
    resp = submit(client, BALANCED)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["archive_id"] == 1
    assert body["kind"] == "original"
    assert body["kept_count"] == 7
    assert set(body["kept_readings"]) == EXPECTED_KEPT
    # 留存的必须是原始读数原值
    for mid, val in body["kept_readings"].items():
        assert val == BALANCED[mid]


def test_submit_unbalanced_day_rejected(client):
    bad = dict(BALANCED, M05=55)  # M05 是 J2->J3：J2 流出 +5、J3 流入 +5，两个节点都失衡
    resp = submit(client, bad)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["imbalances"] == [
        {"node": "J2", "inflow": 140, "outflow": 145, "deficit": -5},
        {"node": "J3", "inflow": 95, "outflow": 90, "deficit": 5},
    ]
    assert client.get("/archives").json() == []  # 整批退回，什么都没入档


def test_submit_incomplete_or_unknown_meters(client):
    missing = dict(BALANCED)
    del missing["M07"]
    resp = submit(client, missing)
    assert resp.status_code == 400
    assert resp.json()["detail"]["missing"] == ["M07"]

    extra = dict(BALANCED, M99=1)
    resp = submit(client, extra)
    assert resp.status_code == 400
    assert resp.json()["detail"]["unknown"] == ["M99"]


def test_submit_rejects_non_integer_or_negative(client):
    assert submit(client, dict(BALANCED, M03=60.5)).status_code == 422
    assert submit(client, dict(BALANCED, M03=-1)).status_code == 422
    assert submit(client, dict(BALANCED, M03="60")).status_code == 422


# ---------- 复原 ----------

def test_full_reconstruction_matches_original(client):
    submit(client, BALANCED)
    resp = client.get("/archives/1/full")
    assert resp.status_code == 200
    body = resp.json()
    assert body["full_readings"] == BALANCED  # 仅凭留存读数唯一复原整表
    assert body["balanced"] is True
    for mid, src in body["source"].items():
        assert src == ("stored" if mid in EXPECTED_KEPT else "reconstructed")


def test_archive_not_found(client):
    assert client.get("/archives/42").status_code == 404
    assert client.get("/archives/42/full").status_code == 404
    assert client.post("/archives/42/corrections", json={"readings": {"M03": 1}}).status_code == 404


# ---------- 勘误 ----------

def test_correction_unbalanced_rejected_atomically(client):
    submit(client, BALANCED)
    resp = client.post("/archives/1/corrections", json={"readings": {"M05": 55}})
    assert resp.status_code == 400
    assert resp.json()["detail"]["imbalances"]
    # 整批退回：没有新档号，原档照常可查
    assert [a["archive_id"] for a in client.get("/archives").json()] == [1]
    assert client.get("/archives/1/full").json()["full_readings"] == BALANCED


# 沿水流方向补偿的配平勘误：M01+5、M03+5、M05+5、M06+5、M08+5
# J1: 105 = 65+40  J2: 80+65 = 55+90  J3: 40+55 = 65+30  J4: 65+90 = 105+50
BALANCED_FIX = {"M01": 105, "M03": 65, "M05": 55, "M06": 65, "M08": 105}


def test_correction_balanced_issues_new_archive(client):
    submit(client, BALANCED)
    resp = client.post("/archives/1/corrections", json={"readings": BALANCED_FIX})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["archive_id"] == 2
    assert body["kind"] == "correction"
    assert body["parent_id"] == 1
    assert body["archive_date"] == "2026-11-29"  # 沿用原档日期

    full = client.get("/archives/2/full").json()["full_readings"]
    expected = dict(BALANCED, **BALANCED_FIX)
    assert full == expected  # 未列出的读数沿用原值
    # 新档同样只存 7 条；被改且被丢弃的 M01/M06 能由等式复原出新值
    stored = client.get("/archives/2").json()
    assert stored["kept_count"] == 7
    assert stored["kept_readings"]["M05"] == 55
    assert stored["kept_readings"]["M03"] == 65
    assert "M06" not in stored["kept_readings"]
    assert full["M06"] == 65 and full["M01"] == 105
    # 原档照常可查，且内容不变
    assert client.get("/archives/1/full").json()["full_readings"] == BALANCED


def test_correction_can_chain(client):
    submit(client, BALANCED)
    client.post("/archives/1/corrections", json={"readings": BALANCED_FIX})
    # 对勘误档再勘误：把 M11 从 20 改为 25（边界直达段，不影响平衡）
    resp = client.post("/archives/2/corrections", json={"readings": {"M11": 25}})
    assert resp.status_code == 201
    assert resp.json()["parent_id"] == 2
    full = client.get("/archives/3/full").json()["full_readings"]
    assert full == dict(BALANCED, **BALANCED_FIX, M11=25)


def test_correction_validation(client):
    submit(client, BALANCED)
    assert client.post("/archives/1/corrections", json={"readings": {}}).status_code == 400
    assert client.post("/archives/1/corrections", json={"readings": {"M99": 1}}).status_code == 400
    assert client.post("/archives/1/corrections", json={"readings": {"M03": -5}}).status_code == 422
    assert client.post("/archives/1/corrections", json={"readings": {"M03": 6.5}}).status_code == 422


# ---------- 复原唯一性/最少性的代数性质 ----------

def test_dropped_columns_are_independent_and_kept_is_minimal():
    """不经过 API，直接验证：丢弃列线性无关（复原唯一），
    且任何包含全部必留表的有效留存集都不比它小（条数最少）。"""
    from app import network, service

    nodes = {nid: kind for nid, kind in network.NODES}
    meters = [
        {"meter_id": mid, "from_node": s, "to_node": d, "audit_keep": k}
        for mid, s, d, k in network.METERS
    ]
    internal = service.internal_nodes(nodes)
    kept, dropped = service.compute_retention_policy(meters, internal)
    assert len(dropped) == len(internal)  # 秩 = 内部节点数 = 4
    assert len(kept) == len(meters) - len(dropped)
    # 必留表全数留存
    assert {m["meter_id"] for m in meters if m["audit_keep"]} <= set(kept)
    # 用另一组配平数据再验一次复原
    other = {mid: v * 3 for mid, v in BALANCED.items()}
    kept_readings = {mid: other[mid] for mid in kept}
    assert service.reconstruct_full(meters, internal, dropped, kept_readings) == other
