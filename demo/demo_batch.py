#!/usr/bin/env python3
"""批量更正端到端试跑：同批挪段、逐次留痕、临时结果不入历史、失败整批回滚。

只用 Python 标准库，可对 `docker compose up` 后的服务直接运行：
    python3 demo/demo_batch.py
    python3 demo/demo_batch.py --base-url http://127.0.0.1:8000

剧本（4 米孔）：
    SHIFT 初始 [0,100)  grade=2.0 -> 米1 v1
    FIX   初始 [300,400) grade=7.0 -> 米4 v1（对照，不应被重算）
    一批两条更正把 SHIFT 先挪到 [100,200) 再挪到 [200,300) 并改品位 5.5：
        => 只重算 米1/米3；米1 挪空 -> v2 abnormal；米3 -> v1 ok；
           批内临时停留的米2 没有任何版本。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

PASS = 0
FAIL = 0


def call(base: str, method: str, path: str, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return e.code, payload
    except urllib.error.URLError as e:
        print(f"!! 连不上服务 {base}：{e}")
        print("   请先 `docker compose up --build` 或启动 uvicorn。")
        sys.exit(2)


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def changes_map(resp_json):
    return {c["meter_no"]: c["version"]
            for c in (resp_json or {}).get("supply_changes", [])}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    print(f"=== B0. 重置演示数据（{base}）===")
    status, body = call(base, "POST", "/admin/reset")
    if status == 403:
        s2, arc = call(base, "GET", "/archive")
        if s2 == 200:
            print("重置接口关闭且已有档案数据；批量剧本需要干净的单例库，")
            print("请用 ALLOW_RESET=1 重启，或 `docker compose down -v` 后重新 up。")
            return 2
        print("  重置接口关闭，但库为空，继续。")
    else:
        check("重置成功", status == 200, f"status={status} {body}")

    print("\n=== B1. 建档 ZK-BATCH / Au / 4 米 ===")
    status, arc = call(base, "POST", "/archive", {
        "hole_code": "ZK-BATCH", "indicator_code": "Au", "total_depth_m": 4,
    })
    check("建档 201", status == 201, f"status={status} {arc}")

    print("\n=== B2. 准备两条化验：SHIFT 占米1，FIX 占米4（对照）===")
    status, body = call(base, "POST", "/assays", {
        "seg_no": "SHIFT", "start_cm": 0, "end_cm": 100,
        "grade": 2.0, "kind": "original",
    })
    check("SHIFT 新增 -> 米1 v1",
          status == 201 and changes_map(body) == {1: 1}, str(body))

    status, body = call(base, "POST", "/assays", {
        "seg_no": "FIX", "start_cm": 300, "end_cm": 400,
        "grade": 7.0, "kind": "original",
    })
    check("FIX 新增 -> 米4 v1",
          status == 201 and changes_map(body) == {4: 1}, str(body))

    print("\n=== B3. 关键：一批两条更正，SHIFT 同批挪段 米1→米2→米3 ===")
    payload = {"corrections": [
        {"seg_no": "SHIFT", "start_cm": 100, "end_cm": 200},
        {"seg_no": "SHIFT", "start_cm": 200, "end_cm": 300, "grade": 5.5},
    ]}
    status, body = call(base, "POST", "/assays/corrections/batch", payload)
    check("批量更正 200", status == 200, f"status={status} {body}")
    check("applied=2 且逐条带 revision_id",
          body.get("applied") == 2
          and [r["index"] for r in body.get("results", [])] == [0, 1]
          and all(r.get("revision_id") for r in body.get("results", [])),
          str(body))
    check("只重算批前∪批后覆盖的米 [1,3]（不含中间的米2）",
          body.get("meter_scope") == [1, 3], str(body.get("meter_scope")))
    check("只有 米1->v2(异常) 与 米3->v1 换版",
          changes_map(body) == {1: 2, 3: 1}, str(changes_map(body)))

    _, m2 = call(base, "GET", "/supply/meters/2")
    check("批内临时停留的米2 仍是隐式 v0、无版本历史",
          m2["version"] == 0 and m2["pending"] is False, str(m2))
    _, v2hist = call(base, "GET", "/supply/meters/2/versions")
    check("米2 版本历史为空", v2hist.get("versions") == [], str(v2hist))

    _, m3 = call(base, "GET", "/supply/meters/3")
    check("米3 最终采用 SHIFT / grade=5.5 / v1 待处理",
          m3["version"] == 1 and m3["grade"] == 5.5
          and m3["adopted"][0]["seg_no"] == "SHIFT"
          and m3["pending"] is True, str(m3))

    _, m1 = call(base, "GET", "/supply/meters/1")
    check("米1 被挪空 -> v2 abnormal / 整米缺测 / 提示撤旧",
          m1["version"] == 2 and m1["status"] == "abnormal"
          and [[x["start_cm"], x["end_cm"]] for x in m1["missing"]] == [[0, 100]]
          and m1["action"] == "withdraw_old_value", str(m1))

    print("\n=== B4. 逐次留痕：SHIFT 有 add + 两条 correct ===")
    status, revs = call(base, "GET", "/assays/SHIFT/revisions")
    ops = [i["op"] for i in revs.get("items", [])]
    check("留痕接口 200 且 op 顺序为 add/correct/correct",
          status == 200 and ops == ["add", "correct", "correct"], str(ops))
    grades = [i["snapshot"]["grade"] for i in revs["items"] if i["op"] == "correct"]
    check("两条留痕快照分别是中间态 grade=2.0 与最终态 grade=5.5",
          grades == [2.0, 5.5], str(grades))

    print("\n=== B5. 临时结果不入供数历史：5.5 -> 9.0 -> 5.5 不换版 ===")
    status, body = call(base, "POST", "/assays/corrections/batch", {
        "corrections": [
            {"seg_no": "SHIFT", "grade": 9.0},
            {"seg_no": "SHIFT", "grade": 5.5},
        ],
    })
    check("往返批 200 且 supply_changes=[]",
          status == 200 and body.get("supply_changes") == [], str(body))
    _, m3 = call(base, "GET", "/supply/meters/3")
    check("米3 仍是 v1 / grade=5.5（没有出现 9.0 的版本）",
          m3["version"] == 1 and m3["grade"] == 5.5, str(m3))
    _, hist3 = call(base, "GET", "/supply/meters/3/versions")
    check("米3 历史只有 v1", [v["version"] for v in hist3["versions"]] == [1],
          str([v["version"] for v in hist3["versions"]]))

    print("\n=== B6. 顺序校验：第二条与第一条的中间状态合并，非法则整批回滚 ===")
    status, err = call(base, "POST", "/assays/corrections/batch", {
        "corrections": [
            {"seg_no": "SHIFT", "end_cm": 250},   # 先把右端从 300 缩到 250
            {"seg_no": "SHIFT", "start_cm": 260},  # 再只改左端 -> 260>=250
        ],
    })
    check("返回 422 invalid_depth_range 且 index=1",
          status == 422
          and err["detail"]["code"] == "invalid_depth_range"
          and err["detail"]["index"] == 1, str(err))
    _, a = call(base, "GET", "/assays/SHIFT")
    check("回滚后 SHIFT 仍是 [200,300) / grade=5.5",
          [a["start_cm"], a["end_cm"], a["grade"]] == [200, 300, 5.5], str(a))

    print("\n=== B7. 任一条样段不存在：404 且化验/留痕/供数全部不动 ===")
    _, revs_before = call(base, "GET", "/assays/SHIFT/revisions")
    before_count = revs_before["count"]
    status, err = call(base, "POST", "/assays/corrections/batch", {
        "corrections": [
            {"seg_no": "SHIFT", "grade": 8.8},
            {"seg_no": "GHOST", "grade": 1.0},
        ],
    })
    check("返回 404 seg_no_not_found 且定位 index=1",
          status == 404
          and err["detail"]["code"] == "seg_no_not_found"
          and err["detail"]["index"] == 1
          and err["detail"]["seg_no"] == "GHOST", str(err))
    _, a = call(base, "GET", "/assays/SHIFT")
    check("SHIFT 品位未被第一条改成 8.8（仍 5.5）", a["grade"] == 5.5, str(a))
    _, revs = call(base, "GET", "/assays/SHIFT/revisions")
    check("失败批没有留下任何留痕（条数与失败前一致）",
          revs["count"] == before_count,
          f"before={before_count} after={revs.get('count')}")
    _, hist3 = call(base, "GET", "/supply/meters/3/versions")
    check("米3 供数历史仍只有 v1",
          [v["version"] for v in hist3["versions"]] == [1], str(hist3))

    print("\n=== B8. 等价入口与请求体形制 ===")
    status, body = call(base, "POST", "/assays/batch-correct", {
        "items": [{"seg_no": "FIX", "grade": 7.5}],
    })
    check("/assays/batch-correct + items 包装 -> FIX 更正，米4 换 v2",
          status == 200 and changes_map(body) == {4: 2}, str(body))

    status, body = call(base, "POST", "/assays/batch", [
        {"seg_no": "SHIFT", "grade": 5.5},
    ])
    check("POST /assays/batch 接受裸数组；同值更正不换版",
          status == 200 and body.get("supply_changes") == [], str(body))

    print("\n=== B9. 换出的新版照常进入待处理 / 可确认 ===")
    _, pending = call(base, "GET", "/supply/pending")
    check("待处理为 米1 v2(异常) / 米3 v1 / 米4 v2",
          [(i["meter_no"], i["version"]) for i in pending["items"]]
          == [(1, 2), (3, 1), (4, 2)],
          str([(i["meter_no"], i["version"]) for i in pending["items"]]))

    status, stale = call(base, "POST", "/supply/meters/3/confirm", {"version": 9})
    check("不存在的版号确认 -> 409，状态不变", status == 409, str(stale))
    status, ok = call(base, "POST", "/supply/meters/3/confirm", {"version": 1})
    check("确认米3 v1 -> confirmed",
          status == 200 and ok.get("status") == "confirmed", str(ok))
    _, pending = call(base, "GET", "/supply/pending")
    check("确认后待处理剩 米1 v2 / 米4 v2",
          [(i["meter_no"], i["version"]) for i in pending["items"]]
          == [(1, 2), (4, 2)],
          str([(i["meter_no"], i["version"]) for i in pending["items"]]))

    print(f"\n========== 批量剧本结果：{PASS} 通过，{FAIL} 失败 ==========")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
