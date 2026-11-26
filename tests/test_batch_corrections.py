"""批量更正自测：顺序校验/逐次留痕、同批挪段、每米只换一版、整批原子回滚。"""
from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from app.config import settings


def archive(client, depth=3):
    r = client.post(
        "/archive",
        json={"hole_code": "ZK-B", "indicator_code": "Au",
              "total_depth_m": depth},
    )
    assert r.status_code == 201, r.text
    return r.json()


def add(client, seg_no, s, e, grade, kind="original"):
    return client.post("/assays", json={
        "seg_no": seg_no, "start_cm": s, "end_cm": e,
        "grade": grade, "kind": kind,
    })


def batch(client, corrections, path="/assays/corrections/batch", method="post"):
    return getattr(client, method)(path, json={"corrections": corrections})


def rev_rows(seg_no):
    conn = sqlite3.connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT rev_id, op, snapshot_json FROM assay_revision "
            "WHERE seg_no = ? ORDER BY rev_id",
            (seg_no,),
        ).fetchall()
    finally:
        conn.close()


def test_batch_corrects_two_segments_and_lists_versions(client):
    archive(client, 2)
    add(client, "S1", 0, 100, 2.0)
    add(client, "S2", 100, 200, 6.0)

    r = batch(client, [
        {"seg_no": "S1", "grade": 3.0},
        {"seg_no": "S2", "grade": 8.0},
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["batch_size"] == 2 and body["applied"] == 2
    assert [x["index"] for x in body["results"]] == [0, 1]
    assert all(x["revision_id"] for x in body["results"])

    # 响应列出本批换版的米段与版号：两条更正各影响一米，分别 v2。
    assert {c["meter_no"]: c["version"] for c in body["supply_changes"]} == {
        1: 2, 2: 2,
    }
    assert {c["meter_no"]: c["version"] for c in body["changed_meters"]} == {
        1: 2, 2: 2,
    }
    assert body["meter_versions"] == {"1": 2, "2": 2}

    assert client.get("/supply/meters/1").json()["grade"] == 3.0
    assert client.get("/supply/meters/2").json()["grade"] == 8.0

    # 每条更正各留一条 correct 痕迹。
    assert [op for _, op, _ in rev_rows("S1")] == ["add", "correct"]
    assert [op for _, op, _ in rev_rows("S2")] == ["add", "correct"]


def test_same_segment_repeated_is_sequential_and_single_supply_version(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)

    r = batch(client, [
        {"seg_no": "S1", "grade": 2.0},
        {"seg_no": "S1", "grade": 3.0},
    ])
    assert r.status_code == 200, r.text
    body = r.json()

    # 逐次留痕：批内两条 correct，响应里也有顺序结果。
    assert [op for _, op, _ in rev_rows("S1")] == ["add", "correct", "correct"]
    grades = [x["assay"]["grade"] for x in body["results"]]
    assert grades == [2.0, 3.0]

    # 供数只按最终状态算一次：米1 从 v1 直接到 v2，没有 v3。
    assert body["supply_changes"] == [
        {"meter_no": 1, "version": 2, "status": "ok", "action": "export_grade"}
    ]
    versions = client.get("/supply/meters/1/versions").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    m1 = client.get("/supply/meters/1").json()
    assert m1["version"] == 2 and m1["grade"] == 3.0 and m1["pending"] is True


def test_batch_move_segment_across_meters_in_one_batch(client):
    """同批挪段：MOVE 在批内 米1 -> 米2 -> 米3，最终落在米3。

    只应重算批前覆盖的米1 与批后覆盖的米3；中间停留的米2 不重算、
    不产生任何供数版本。
    """
    archive(client, 3)
    add(client, "MOVE", 0, 100, 1.0)

    r = batch(client, [
        {"seg_no": "MOVE", "start_cm": 100, "end_cm": 200},
        {"seg_no": "MOVE", "start_cm": 200, "end_cm": 300, "grade": 2.5},
    ])
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["meter_scope"] == [1, 3]
    assert body["recomputed_meters"] == [1, 3]
    by_meter = {c["meter_no"]: c for c in body["supply_changes"]}
    assert set(by_meter) == {1, 3}
    assert by_meter[1]["version"] == 2
    assert by_meter[1]["status"] == "abnormal"      # 挪走后米1 整米缺测
    assert by_meter[3]["version"] == 1
    assert by_meter[3]["status"] == "ok"

    # 中间位置米2 从未进过供数历史，仍是隐式 v0 基线。
    m2 = client.get("/supply/meters/2").json()
    assert m2["version"] == 0 and m2["status"] == "abnormal"

    m3 = client.get("/supply/meters/3").json()
    assert m3["version"] == 1 and m3["grade"] == 2.5
    assert m3["adopted"][0]["seg_no"] == "MOVE"

    # 两次更正都留了痕。
    assert [op for _, op, _ in rev_rows("MOVE")] == [
        "add", "correct", "correct",
    ]


def test_temporary_batch_values_never_enter_supply_history(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)

    # 1 -> 9 -> 1：批内出现过 9.0 的临时结果，但最终内容与批前完全一致，
    # 因此不换版；两条更正留痕仍在。
    r = batch(client, [
        {"seg_no": "S1", "grade": 9.0},
        {"seg_no": "S1", "grade": 1.0},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["supply_changes"] == []
    m1 = client.get("/supply/meters/1").json()
    assert m1["version"] == 1 and m1["grade"] == 1.0
    versions = client.get("/supply/meters/1/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1]
    assert len(rev_rows("S1")) == 3  # add + 2 correct

    # 1 -> 9 -> 2：最终相对批前有变，只换一版 v2，内容是最终的 2.0。
    r = batch(client, [
        {"seg_no": "S1", "grade": 9.0},
        {"seg_no": "S1", "grade": 2.0},
    ])
    assert [c["version"] for c in r.json()["supply_changes"]] == [2]
    versions = client.get("/supply/meters/1/versions").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    assert versions[0]["grade"] == 2.0


def test_batch_failure_unknown_seg_rolls_back_everything(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)

    r = batch(client, [
        {"seg_no": "S1", "grade": 9.0},
        {"seg_no": "GHOST", "grade": 1.0},
    ])
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["code"] == "seg_no_not_found"
    assert detail["index"] == 1 and detail["seg_no"] == "GHOST"

    # 第一条的更正也回滚：化验、留痕、供数全部保持批前状态。
    assert client.get("/assays/S1").json()["grade"] == 1.0
    assert [op for _, op, _ in rev_rows("S1")] == ["add"]
    m1 = client.get("/supply/meters/1").json()
    assert m1["version"] == 1 and m1["grade"] == 1.0


def test_batch_sequential_validation_uses_intermediate_state_and_rolls_back(client):
    archive(client, 2)
    add(client, "S1", 0, 100, 1.0)

    # 第一条先把 end 改成 70；第二条只给 start=80，
    # 与“第一条之后”的 end=70 合并 -> start>=end -> 422，且指出第 2 条。
    r = batch(client, [
        {"seg_no": "S1", "end_cm": 70},
        {"seg_no": "S1", "start_cm": 80},
    ])
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "invalid_depth_range"
    assert detail["index"] == 1

    a = client.get("/assays/S1").json()
    assert [a["start_cm"], a["end_cm"], a["grade"]] == [0, 100, 1.0]
    assert [op for _, op, _ in rev_rows("S1")] == ["add"]

    # 反过来，顺序合法的链式局部更正在同一批里成功。
    r = batch(client, [
        {"seg_no": "S1", "end_cm": 80},
        {"seg_no": "S1", "start_cm": 20, "grade": 5.0},
    ])
    assert r.status_code == 200, r.text
    a = client.get("/assays/S1").json()
    assert [a["start_cm"], a["end_cm"], a["grade"]] == [20, 80, 5.0]
    assert [op for _, op, _ in rev_rows("S1")] == [
        "add", "correct", "correct",
    ]


def test_batch_failure_on_canceled_and_validation_error_is_atomic(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)
    add(client, "S2", 0, 100, 2.0)
    client.post("/assays/S2/cancel")

    # 已撤销样段不能更正 -> 409，整批回滚。
    r = batch(client, [
        {"seg_no": "S1", "grade": 9.0},
        {"seg_no": "S2", "grade": 1.0},
    ])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "seg_no_canceled"
    assert client.get("/assays/S1").json()["grade"] == 1.0
    assert len(rev_rows("S1")) == 1

    # 请求体结构校验失败（厘米传小数）-> FastAPI 422，同样没有任何写入。
    r = batch(client, [{"seg_no": "S1", "start_cm": 12.5}])
    assert r.status_code == 422
    assert client.get("/assays/S1").json()["start_cm"] == 0
    assert len(rev_rows("S1")) == 1

    # 空批 -> 422。
    assert batch(client, []).status_code == 422


def test_batch_rolls_back_when_supply_write_fails(client, monkeypatch):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)

    import app.service as svc

    def boom(*_a, **_k):
        raise RuntimeError("injected batch supply failure")

    with monkeypatch.context() as m:
        m.setattr(svc, "recompute_meters", boom)
        with TestClient(client.app, raise_server_exceptions=False) as bad:
            r = batch(bad, [{"seg_no": "S1", "grade": 9.0}])
            assert r.status_code == 500

    assert client.get("/assays/S1").json()["grade"] == 1.0
    assert [op for _, op, _ in rev_rows("S1")] == ["add"]
    conn = sqlite3.connect(settings.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM supply_version").fetchone()[0] == 1
    finally:
        conn.close()


def test_batch_version_integrates_with_pending_confirm(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)  # v1 pending

    r = batch(client, [{"seg_no": "S1", "grade": 2.0}])
    assert r.status_code == 200
    assert r.json()["supply_changes"][0]["version"] == 2

    # 旧版确认仍被拒，新版确认成功。
    assert client.post("/supply/meters/1/confirm",
                       json={"version": 1}).status_code == 409
    ok = client.post("/supply/meters/1/confirm", json={"version": 2}).json()
    assert ok["status"] == "confirmed"
    assert client.get("/supply/pending").json()["count"] == 0


def test_batch_only_touches_scoped_meters(client):
    archive(client, 3)
    add(client, "S1", 0, 100, 1.0)    # 米1 v1
    add(client, "S3", 200, 300, 4.0)  # 米3 v1

    r = batch(client, [{"seg_no": "S1", "grade": 2.0}])
    body = r.json()
    assert body["meter_scope"] == [1]
    assert [c["meter_no"] for c in body["supply_changes"]] == [1]

    # 米3 的待处理状态与版本原封不动。
    m3 = client.get("/supply/meters/3").json()
    assert m3["version"] == 1 and m3["pending_version"] == 1


def test_batch_without_archive_and_depth_bounds_use_single_rules(client):
    # 未建档：与单条更正相同的 409
    r = batch(client, [{"seg_no": "S1", "grade": 1.0}])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "archive_required"

    archive(client, 2)
    add(client, "S1", 0, 100, 1.0)

    # 批中更正越界 -> 422 depth_out_of_hole，并定位条目，整批回滚
    r = batch(client, [
        {"seg_no": "S1", "grade": 2.0},
        {"seg_no": "S1", "end_cm": 250},
    ])
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "depth_out_of_hole" and detail["index"] == 1
    assert client.get("/assays/S1").json()["grade"] == 1.0


def test_revisions_endpoint_lists_batch_traces(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)
    batch(client, [
        {"seg_no": "S1", "grade": 2.0},
        {"seg_no": "S1", "grade": 3.0},
    ])

    r = client.get("/assays/S1/revisions")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 3
    assert [i["op"] for i in body["items"]] == ["add", "correct", "correct"]
    assert [i["snapshot"]["grade"] for i in body["items"]] == [1.0, 2.0, 3.0]
    assert all(i["rev_id"] for i in body["items"])

    assert client.get("/assays/GHOST/revisions").status_code == 404


def test_batch_endpoint_aliases_and_body_shapes(client):
    archive(client, 1)
    add(client, "S1", 0, 100, 1.0)

    # 别名路径 + items 包装键
    r = client.post("/assays/batch-correct",
                    json={"items": [{"seg_no": "S1", "grade": 2.0}]})
    assert r.status_code == 200, r.text
    assert client.get("/supply/meters/1").json()["grade"] == 2.0

    # /assays/batch 接受裸数组，也接受 PUT
    r = client.post("/assays/batch",
                    json=[{"seg_no": "S1", "grade": 3.0}])
    assert r.status_code == 200, r.text
    assert client.get("/supply/meters/1").json()["grade"] == 3.0

    r = client.put("/assays/batch",
                   json={"corrections": [{"seg_no": "S1", "grade": 4.0}]})
    assert r.status_code == 200, r.text
    assert client.get("/supply/meters/1").json()["grade"] == 4.0

    # 单个更正对象直接 POST 到 /assays/corrections 也能识别为一批一条
    r = client.post("/assays/corrections",
                    json={"seg_no": "S1", "grade": 5.0})
    assert r.status_code == 200, r.text
    assert r.json()["batch_size"] == 1
    assert client.get("/supply/meters/1").json()["grade"] == 5.0
