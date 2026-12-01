"""抽查接口 GET /archives/{id}/full?meter_ids=... 的端到端自测。

覆盖：
- 不传表号时按原方式回读整表（向后兼容）；
- 所选留存表直取（stored）、所选丢弃表推算（reconstructed），整数读数；
- 只读取当档直接选中的留存值与确实影响推算的留存值，共用值只取一次；
- 无关留存值缺失照常出数；所需留存值缺失列出缺失表号、整次不出数；
- 勘误档同样可抽查；未知表号 400；档号不存在 404；
- 森林索引的常驻空间只随节点数与管段数之和线性增长。
"""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

BALANCED = {
    "M01": 100, "M02": 80, "M03": 60, "M04": 40, "M05": 50,
    "M06": 60, "M07": 90, "M08": 100, "M09": 50, "M10": 30, "M11": 20,
}
# 留存 7 只：M03/M05/M07/M08/M09/M10/M11；丢弃 4 只：M01/M02/M04/M06
KEPT = {"M03", "M05", "M07", "M08", "M09", "M10", "M11"}
DROPPED = {"M01", "M02", "M04", "M06"}
BALANCED_FIX = {"M01": 105, "M03": 65, "M05": 55, "M06": 65, "M08": 105}


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path)
    with TestClient(app) as c:
        c.post("/archives", json={"archive_date": "2026-11-29", "readings": BALANCED})
        c.post(
            "/archives/1/corrections",
            json={"readings": BALANCED_FIX},
        )
        c.db_path = db_path
        yield c


# ---------- 向后兼容：不传表号回读整表 ----------

def test_no_meter_ids_returns_full_table_original_shape(client):
    resp = client.get("/archives/1/full")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"archive_id", "full_readings", "balanced", "source"}
    assert body["full_readings"] == BALANCED
    assert body["balanced"] is True
    for mid, src in body["source"].items():
        assert src == ("stored" if mid in KEPT else "reconstructed")


def test_empty_meter_ids_falls_back_to_full_table(client):
    resp = client.get("/archives/1/full?meter_ids=")
    assert resp.status_code == 200
    assert "full_readings" in resp.json()


def test_delimiter_only_meter_ids_returns_empty_spot_check(client):
    # 只含逗号/空白时进入抽查模式但无有效表号：不报错，返回空结果
    resp = client.get("/archives/1/full?meter_ids=,,")
    assert resp.status_code == 200
    body = resp.json()
    assert body["meter_ids"] == []
    assert body["readings"] == {}
    assert body["source"] == {}


# ---------- 抽查单表 / 多表 ----------

def test_spot_check_single_dropped_meter_is_reconstructed(client):
    resp = client.get("/archives/1/full", params={"meter_ids": "M01"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["archive_id"] == 1
    assert body["kind"] == "original"
    assert body["meter_ids"] == ["M01"]
    assert body["readings"] == {"M01": 100}            # 整数读数
    assert body["source"] == {"M01": "reconstructed"}  # 推算标记


def test_spot_check_single_kept_meter_is_stored(client):
    resp = client.get("/archives/1/full", params={"meter_ids": "M08"})
    body = resp.json()
    assert body["readings"] == {"M08": 100}
    assert body["source"] == {"M08": "stored"}
    # 只选留存表时，所需留存值就是它自己
    assert body["required_retained_meter_ids"] == ["M08"]


def test_spot_check_mixed_selection_and_dedup(client):
    # 逗号分隔（含重复表号）与重复查询参数两种写法，都应去重后合并
    resp = client.get("/archives/1/full?meter_ids=M01,M08,M01&meter_ids=M06")
    assert resp.status_code == 200
    body = resp.json()
    assert body["meter_ids"] == ["M01", "M06", "M08"]
    assert body["readings"] == {"M01": 100, "M06": 60, "M08": 100}
    assert body["source"] == {
        "M01": "reconstructed", "M06": "reconstructed", "M08": "stored",
    }

    resp2 = client.get(
        "/archives/1/full",
        params=[("meter_ids", "M01"), ("meter_ids", "M06"), ("meter_ids", "M01")],
    )
    assert resp2.json()["meter_ids"] == ["M01", "M06"]


def test_spot_check_every_meter_matches_full_table(client):
    full = client.get("/archives/1/full").json()["full_readings"]
    for mid in sorted(KEPT | DROPPED):
        body = client.get("/archives/1/full", params={"meter_ids": mid}).json()
        assert body["readings"] == {mid: full[mid]}
        assert body["source"][mid] == ("stored" if mid in KEPT else "reconstructed")


def test_spot_check_on_correction_archive(client):
    expected = dict(BALANCED, **BALANCED_FIX)
    resp = client.get("/archives/2/full", params={"meter_ids": "M01,M03,M06"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "correction"
    assert body["readings"] == {"M01": 105, "M03": 65, "M06": 65}
    assert body["source"] == {
        "M01": "reconstructed", "M03": "stored", "M06": "reconstructed",
    }
    # 原档抽查结果不变
    orig = client.get("/archives/1/full", params={"meter_ids": "M01"}).json()
    assert orig["readings"] == {"M01": BALANCED["M01"]}
    assert expected["M01"] == 105


# ---------- 最小读取：只取影响推算的留存值，共用只取一次 ----------

def test_required_retained_set_is_minimal(client):
    # M06 子树 T(J4) 只跨 M07/M08/M09 三条留存边
    body = client.get("/archives/1/full", params={"meter_ids": "M06"}).json()
    assert body["required_retained_meter_ids"] == ["M07", "M08", "M09"]
    # M02 子树 T(J2) 跨 M03/M05/M07
    body = client.get("/archives/1/full", params={"meter_ids": "M02"}).json()
    assert body["required_retained_meter_ids"] == ["M03", "M05", "M07"]


def test_shared_retained_value_read_once(client):
    # M04 与 M06 都依赖 M07/M08/M09；并集后这些共用值仍只列一次
    body = client.get("/archives/1/full", params={"meter_ids": "M04,M06"}).json()
    req = body["required_retained_meter_ids"]
    assert len(req) == len(set(req))
    assert set(req) == {"M05", "M07", "M08", "M09", "M10"}


# ---------- 缺失读数规则 ----------

def _delete_reading(db_path, meter_id):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "DELETE FROM archive_readings WHERE archive_id=1 AND meter_id=?",
        (meter_id,),
    )
    conn.commit()
    conn.close()


def test_irrelevant_missing_reading_still_produces_results(client):
    # M11 是边界直达留存段，不参与任何丢弃表的推算
    _delete_reading(client.db_path, "M11")
    resp = client.get("/archives/1/full", params={"meter_ids": "M01"})
    assert resp.status_code == 200
    assert resp.json()["readings"] == {"M01": 100}


def test_required_missing_reading_lists_meters_and_aborts(client):
    _delete_reading(client.db_path, "M05")
    _delete_reading(client.db_path, "M08")
    resp = client.get("/archives/1/full", params={"meter_ids": "M01"})
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert detail["missing_meter_ids"] == ["M05", "M08"]
    assert "readings" not in resp.json()  # 整次抽查不出数


def test_selected_kept_meter_missing_aborts(client):
    _delete_reading(client.db_path, "M05")
    resp = client.get("/archives/1/full", params={"meter_ids": "M05"})
    assert resp.status_code == 404
    assert resp.json()["detail"]["missing_meter_ids"] == ["M05"]


def test_unaffected_kept_meter_survives_other_missing(client):
    _delete_reading(client.db_path, "M05")
    resp = client.get("/archives/1/full", params={"meter_ids": "M03"})
    assert resp.status_code == 200
    assert resp.json()["readings"] == {"M03": 60}


# ---------- 入参校验 ----------

def test_unknown_meter_id_rejected(client):
    resp = client.get("/archives/1/full", params={"meter_ids": "M01,M99"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["unknown"] == ["M99"]


def test_spot_check_archive_not_found(client):
    assert client.get("/archives/42/full", params={"meter_ids": "M01"}).status_code == 404


# ---------- 森林索引常驻空间线性 ----------

def test_forest_index_resident_space_is_linear():
    from app import service

    def chain(k):
        nodes = {"S": "source", "D": "sink"}
        nodes.update({f"J{i}": "internal" for i in range(k)})
        meters = [{"meter_id": "E0", "from_node": "S", "to_node": "J0",
                   "audit_keep": False}]
        for i in range(k - 1):
            meters.append({"meter_id": f"E{i+1}", "from_node": f"J{i}",
                           "to_node": f"J{i+1}", "audit_keep": False})
        meters.append({"meter_id": f"E{k}", "from_node": f"J{k-1}",
                       "to_node": "D", "audit_keep": True})
        return nodes, meters, service.internal_nodes(nodes)

    ratios = []
    for k in (100, 200, 400):
        nodes, meters, internal = chain(k)
        _kept, dropped = service.compute_retention_policy(meters, internal)
        forest = service.build_dropped_forest(meters, internal, dropped)
        entries = (
            len(forest.parent)
            + len(forest.postorder)
            + len(forest.roots)
            + sum(len(v) for v in forest.adjacency.values())
            + sum(len(v) for v in forest.children.values())
        )
        ve = len(nodes) + len(meters)
        ratios.append(entries / ve)
        # 每条管段至多在邻接表/子节点表各出现一次，加上每节点常数项 => 线性
        assert entries <= 4 * ve
    # 比例近似常数（线性而非超线性）
    assert max(ratios) - min(ratios) < 0.2
