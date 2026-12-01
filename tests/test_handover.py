"""面积交接留档测试：

* 纯函数 compute_handover：分组规则、同结论换单、未检侧、空明细、随机对拍；
* HTTP API：留档查询、重复撤单沿用首次明细、别名、未留档标记、错误码、
  故障注入回滚、后续操作/重启不影响已留档明细、查询期间照常报检撤单。
"""

from __future__ import annotations

import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import service
from app.accounting import (
    AccountingError,
    InspectionAreaInput,
    Rectangle,
    compute_handover,
)

PLATE = "P-HANDOVER"
L, W = 1200, 600
TOTAL = L * W


def order(seq: int, x1, y1, x2, y2, verdict: str) -> InspectionAreaInput:
    return InspectionAreaInput(
        seq=seq, rect=Rectangle(x1, y1, x2, y2), verdict=verdict
    )


def group_map(groups):
    """[(before_seq, after_seq)] -> {key: (area, before_verdict, after_verdict)}"""
    return {
        (g.before_seq, g.after_seq): (g.area_mm2, g.before_verdict, g.after_verdict)
        for g in groups
    }


# --------------------------------------------------------------------------- #
# 纯函数：compute_handover
# --------------------------------------------------------------------------- #

def test_handover_create_on_empty_plate_marks_uninspected_side():
    groups = compute_handover(100, 50, [], [order(1, 0, 0, 100, 50, "pass")])
    assert group_map(groups) == {
        (None, 1): (5000, "uninspected", "pass"),
    }


def test_handover_create_overlapping_splits_groups():
    before = [order(1, 0, 0, 1000, 500, "pass"),
              order(2, 100, 100, 400, 300, "repaint")]
    after = before + [order(3, 0, 0, 200, 200, "pass")]
    groups = compute_handover(1000, 500, before, after)
    assert group_map(groups) == {
        # 与 seq2 重叠的 100x100 由返涂改判合格
        (2, 3): (10_000, "repaint", "pass"),
        # 其余 300x200 区域来源从 seq1 换成 seq3（结论同为合格，照算）
        (1, 3): (30_000, "pass", "pass"),
    }
    # 面积降序：大组在前
    assert [g.area_mm2 for g in groups] == [30_000, 10_000]


def test_handover_same_verdict_source_change_still_counted():
    # 两班复检结论相同（都是合格），但支撑判定的单从 seq1 换成 seq2。
    before = [order(1, 0, 0, 100, 100, "pass")]
    after = before + [order(2, 0, 0, 100, 100, "pass")]
    groups = compute_handover(100, 100, before, after)
    assert group_map(groups) == {(1, 2): (10_000, "pass", "pass")}


def test_handover_fully_shadowed_create_returns_empty():
    # 迟到补录的低序号单（seq1）处处被 seq5 压住，判定来源没有任何变化。
    before = [order(5, 0, 0, 100, 100, "repaint")]
    after = before + [order(1, 0, 0, 100, 100, "pass")]
    assert compute_handover(100, 100, before, after) == []


def test_handover_cancel_restores_earlier_verdict():
    before = [order(1, 0, 0, 1000, 500, "pass"),
              order(2, 100, 100, 400, 300, "repaint"),
              order(3, 0, 0, 200, 200, "pass")]
    after = [o for o in before if o.seq != 3]  # 撤 seq3
    groups = compute_handover(1000, 500, before, after)
    assert group_map(groups) == {
        (3, 2): (10_000, "pass", "repaint"),   # 恢复 seq2 的返涂
        (3, 1): (30_000, "pass", "pass"),      # 恢复 seq1 的合格（同结论也算）
    }


def test_handover_cancel_non_winner_returns_empty():
    before = [order(1, 0, 0, 100, 100, "pass"),
              order(2, 0, 0, 100, 100, "repaint")]
    after = before[1:]  # 撤 seq1（处处被 seq2 压住，不是任何格的来源）
    assert compute_handover(100, 100, before, after) == []


def test_handover_cancel_last_order_marks_uninspected():
    before = [order(1, 0, 0, 60, 40, "repaint")]
    groups = compute_handover(60, 40, before, [])
    assert group_map(groups) == {(1, None): (2400, "repaint", "uninspected")}


def test_handover_partial_uninspected_side():
    # 新单只覆盖板的一半：交接面积 = 新单面积，其余区域来源不变（仍未检）。
    groups = compute_handover(100, 100, [], [order(7, 0, 0, 50, 100, "repaint")])
    assert group_map(groups) == {(None, 7): (5000, "uninspected", "repaint")}


def test_handover_invalid_inputs_raise():
    with pytest.raises(AccountingError):
        compute_handover(10, 10, [], [order(1, 0, 0, 11, 10, "pass")])  # 越界
    with pytest.raises(AccountingError):
        compute_handover(10, 10, [order(1, 0, 0, 5, 5, "maybe")], [])  # 未知结论
    with pytest.raises(AccountingError):
        compute_handover(0, 10, [], [])


def _winner_at(orders, x, y):
    winner = None
    for o in orders:
        r = o.rect
        if r.x1 <= x and x + 1 <= r.x2 and r.y1 <= y and y + 1 <= r.y2:
            if winner is None or o.seq > winner.seq:
                winner = o
    return winner


def brute_force_handover(length, width, before, after):
    """逐平方毫米格对比判定来源的独立预言机。"""
    groups: dict[tuple[int | None, int | None], int] = {}
    for x in range(length):
        for y in range(width):
            b = _winner_at(before, x, y)
            a = _winner_at(after, x, y)
            b_seq = b.seq if b is not None else None
            a_seq = a.seq if a is not None else None
            if b_seq == a_seq:
                continue
            groups[(b_seq, a_seq)] = groups.get((b_seq, a_seq), 0) + 1
    return groups


@pytest.mark.parametrize("seed", range(20))
def test_handover_random_matches_brute_force(seed):
    rnd = random.Random(10_000 + seed)
    length = rnd.randint(8, 40)
    width = rnd.randint(8, 40)

    def random_orders(n, seqs):
        orders = []
        for seq in seqs:
            x1 = rnd.randint(0, length - 2)
            y1 = rnd.randint(0, width - 2)
            x2 = rnd.randint(x1 + 1, length)
            y2 = rnd.randint(y1 + 1, width)
            orders.append(order(seq, x1, y1, x2, y2,
                                rnd.choice(["pass", "repaint"])))
        return orders

    n_before = rnd.randint(0, 8)
    seqs = rnd.sample(range(1, 30), n_before + rnd.randint(0, 4))
    before = random_orders(n_before, seqs[:n_before])
    after = list(before)
    # 随机撤掉一些、补录一些，模拟任意前后集合。
    after = [o for o in after if rnd.random() > 0.3]
    after += random_orders(len(seqs) - n_before, seqs[n_before:])
    rnd.shuffle(after)

    groups = compute_handover(length, width, before, after)
    got = {(g.before_seq, g.after_seq): g.area_mm2 for g in groups}
    assert got == brute_force_handover(length, width, before, after)
    # 每组的两侧结论与单据结论一致；None 侧为 uninspected。
    verdicts = {o.seq: o.verdict for o in list(before) + list(after)}
    for g in groups:
        assert g.before_verdict == (
            "uninspected" if g.before_seq is None else verdicts[g.before_seq])
        assert g.after_verdict == (
            "uninspected" if g.after_seq is None else verdicts[g.after_seq])
        assert g.area_mm2 > 0


# --------------------------------------------------------------------------- #
# HTTP API：留档、查询、幂等、别名、错误码
# --------------------------------------------------------------------------- #

def register(client, plate=PLATE, length=L, width=W):
    r = client.post("/plates", json={
        "plate_no": plate, "length_mm": length, "width_mm": width})
    assert r.status_code == 201, r.text
    return r


def add(client, seq, x1, y1, x2, y2, verdict, plate=PLATE):
    return client.post(f"/plates/{plate}/inspections", json={
        "seq": seq, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "verdict": verdict})


def handover_groups(resp_json):
    """响应 groups -> {(before_seq, after_seq): (area, before_verdict, after_verdict)}"""
    return {
        (g["before_seq"], g["after_seq"]):
            (g["area_mm2"], g["before_verdict"], g["after_verdict"])
        for g in resp_json["groups"]
    }


def test_handover_full_flow_same_verdict_switch_and_cancel(client):
    """两班复检同结论换单 + 撤单恢复，全流程核对留档明细。"""
    register(client)

    # seq1 整板合格：整板从未检交给 seq1。
    r = add(client, 1, 0, 0, L, W, "pass")
    assert r.status_code == 201, r.text
    h = r.json()["handover"]
    assert h["operation"] == "create" and h["archived"] is True
    assert h["changed"] is True and h["total_area_mm2"] == TOTAL
    assert handover_groups(h) == {(None, 1): (TOTAL, "uninspected", "pass")}

    # seq2 局部返涂：60000 从 seq1 交给 seq2。
    r = add(client, 2, 100, 100, 400, 300, "repaint")
    h = r.json()["handover"]
    assert handover_groups(h) == {(1, 2): (60_000, "pass", "repaint")}

    # seq3 迟到补录合格：与 seq2 重叠 10000 改判；其余 30000 来源 1->3，
    # 结论同为合格——换单照算（两班复检同结论场景）。
    r = add(client, 3, 0, 0, 200, 200, "pass")
    h = r.json()["handover"]
    assert handover_groups(h) == {
        (1, 3): (30_000, "pass", "pass"),
        (2, 3): (10_000, "repaint", "pass"),
    }
    assert h["total_area_mm2"] == 40_000

    # 查询接口：按板号 + 序号 + 操作类型。
    r = client.get(f"/plates/{PLATE}/inspections/3/handover?operation=create")
    assert r.status_code == 200
    body = r.json()
    assert body["archived"] is True and body["changed"] is True
    assert handover_groups(body) == {
        (1, 3): (30_000, "pass", "pass"),
        (2, 3): (10_000, "repaint", "pass"),
    }
    assert body["recorded_at"]
    # /api 前缀等价
    r2 = client.get(f"/api/plates/{PLATE}/inspections/3/handover?operation=create")
    assert r2.status_code == 200 and r2.json()["groups"] == body["groups"]

    # 撤 seq3：镜像交接，恢复 seq2 / seq1 的判定。
    r = client.post(f"/plates/{PLATE}/inspections/3/cancel")
    assert r.status_code == 200
    h = r.json()["handover"]
    assert h["operation"] == "cancel"
    assert handover_groups(h) == {
        (3, 2): (10_000, "pass", "repaint"),
        (3, 1): (30_000, "pass", "pass"),
    }

    # 查询撤单留档（中文别名“撤单”）。
    r = client.get(f"/plates/{PLATE}/inspections/3/handover?operation=撤单")
    assert r.status_code == 200
    cancel_groups = handover_groups(r.json())
    assert cancel_groups == {
        (3, 2): (10_000, "pass", "repaint"),
        (3, 1): (30_000, "pass", "pass"),
    }

    # 重复撤单幂等：响应与后续查询都沿用首次撤单的明细。
    r = client.post(f"/plates/{PLATE}/inspections/3/cancel")
    assert r.status_code == 200 and r.json()["changed"] is False
    assert handover_groups(r.json()["handover"]) == cancel_groups
    r = client.get(f"/plates/{PLATE}/inspections/3/handover?operation=cancel")
    assert handover_groups(r.json()) == cancel_groups

    # 撤 seq2（DELETE 别名）：60000 从 seq2 交回 seq1。
    r = client.delete(f"/plates/{PLATE}/inspections/2")
    assert handover_groups(r.json()["handover"]) == {(2, 1): (60_000, "repaint", "pass")}

    # 撤 seq1：整板回到未检。
    r = client.post(f"/plates/{PLATE}/inspections/1/cancel")
    h = r.json()["handover"]
    assert handover_groups(h) == {(1, None): (TOTAL, "pass", "uninspected")}
    assert h["groups"][0]["after_seq"] is None
    assert h["groups"][0]["after_verdict"] == "uninspected"


def test_handover_empty_details_when_source_unchanged(client):
    """判定来源没有任何变化时：留档为空明细（changed=false）。"""
    register(client)
    add(client, 5, 0, 0, L, W, "repaint")
    # 迟到补录低序号单：处处被 seq5 压住。
    r = add(client, 2, 0, 0, L, W, "pass")
    assert r.status_code == 201
    h = r.json()["handover"]
    assert h["changed"] is False and h["groups"] == []
    assert h["total_area_mm2"] == 0

    r = client.get(f"/plates/{PLATE}/inspections/2/handover?operation=create")
    body = r.json()
    assert body["archived"] is True and body["changed"] is False
    assert body["groups"] == [] and body["total_area_mm2"] == 0

    # 撤一张从未成为来源的单：同样是空明细。
    r = client.post(f"/plates/{PLATE}/inspections/2/cancel")
    h = r.json()["handover"]
    assert h["changed"] is False and h["groups"] == []


def test_handover_query_errors(client):
    register(client)
    add(client, 1, 0, 0, 10, 10, "pass")

    # 未知板 / 未知序号
    assert client.get("/plates/NOPE/inspections/1/handover?operation=create").status_code == 404
    assert client.get(f"/plates/{PLATE}/inspections/99/handover?operation=create").status_code == 404

    # 单仍有效时查撤单交接 -> 404 handover_not_found
    r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation=cancel")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "handover_not_found"

    # 操作类型缺失 / 无法识别 -> 422
    assert client.get(f"/plates/{PLATE}/inspections/1/handover").status_code == 422
    r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation=bogus")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_failed"

    # 操作类型别名
    for alias in ("create", "add", "补录", "新增"):
        r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation={alias}")
        assert r.status_code == 200, alias
        assert r.json()["operation"] == "create"


def test_handover_legacy_operations_marked_not_archived(client, db_path):
    """启用留档前的历史操作（库中无留档行）-> archived=false 未留档。"""
    register(client)
    add(client, 1, 0, 0, 100, 100, "repaint")
    client.post(f"/plates/{PLATE}/inspections/1/cancel")

    # 模拟既有库：删掉留档行，等价于这些操作发生在功能启用前。
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM area_handovers")
    conn.commit()
    conn.close()

    for op in ("create", "cancel"):
        r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation={op}")
        assert r.status_code == 200
        body = r.json()
        assert body["archived"] is False
        assert body["groups"] == []
        assert "未留档" in body["message"]

    # 历史撤单的重复撤单幂等响应同样标明未留档。
    r = client.post(f"/plates/{PLATE}/inspections/1/cancel")
    assert r.status_code == 200 and r.json()["changed"] is False
    assert r.json()["handover"]["archived"] is False


def test_handover_failure_rolls_back_everything(client):
    """交接核算失败：单据、面积、留档一起回滚，沿用原状态。"""
    from unittest.mock import patch

    from app import accounting

    register(client)
    add(client, 1, 0, 0, 100, 100, "pass")
    before_areas = client.get(f"/plates/{PLATE}/areas").json()

    def boom(*args, **kwargs):
        raise accounting.AccountingError("注入的交接核算故障")

    # 补录路径：交接核算抛错 -> 500，单与面积都不变，也没有留档行。
    with patch.object(accounting, "compute_handover", side_effect=boom):
        r = add(client, 2, 0, 0, 50, 50, "repaint")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "accounting_failed"
    assert client.get(f"/plates/{PLATE}/areas").json() == before_areas
    assert client.get(f"/plates/{PLATE}/inspections/2").status_code == 404

    # 撤单路径：同样整体回滚（单仍有效、面积不变）。
    with patch.object(accounting, "compute_handover", side_effect=boom):
        r = client.post(f"/plates/{PLATE}/inspections/1/cancel")
    assert r.status_code == 500
    assert client.get(f"/plates/{PLATE}/areas").json() == before_areas
    insp = client.get(f"/plates/{PLATE}/inspections/1").json()
    assert insp["status"] == "active"


def test_handover_record_frozen_against_later_operations(client):
    """留档只由那次操作写入：后续补录/撤单/重算后再查，明细不变。"""
    register(client)
    add(client, 1, 0, 0, L, W, "pass")
    r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation=create")
    first = r.json()

    # 后续一堆操作：补录、撤单、重算。
    add(client, 2, 0, 0, 600, 300, "repaint")
    add(client, 3, 0, 0, 300, 300, "pass")
    client.post(f"/plates/{PLATE}/inspections/2/cancel")
    client.post(f"/plates/{PLATE}/recalculate")

    r = client.get(f"/plates/{PLATE}/inspections/1/handover?operation=create")
    assert r.json() == first  # 原明细一字不差


def test_handover_survives_reconnect(db_path):
    """服务层每次调用都是新连接：留档落库后跨连接（等价重启）仍可查。"""
    plate = "P-HANDOVER-PERSIST"
    service.register_plate(plate, 100, 100, db_path=db_path)
    service.add_inspection(plate, {"seq": 1, "x1": 0, "y1": 0, "x2": 100,
                                   "y2": 100, "verdict": "pass"}, db_path=db_path)
    service.add_inspection(plate, {"seq": 2, "x1": 0, "y1": 0, "x2": 50,
                                   "y2": 50, "verdict": "repaint"}, db_path=db_path)
    before = service.get_handover(plate, 2, "create", db_path=db_path)
    assert before["total_area_mm2"] == 2500

    service.cancel_inspection(plate, 2, db_path=db_path)
    # 撤单后再查补录留档：仍是当时的明细。
    after = service.get_handover(plate, 2, "create", db_path=db_path)
    assert after == before
    cancel = service.get_handover(plate, 2, "cancel", db_path=db_path)
    assert {(g["before_seq"], g["after_seq"]): g["area_mm2"]
            for g in cancel["groups"]} == {(2, 1): 2500}


def test_handover_queries_do_not_block_writes(db_path):
    """查询留档期间，同板/跨板照常报检和撤单；查到的明细始终一致。"""
    plate_a, plate_b = "P-HO-QUERY-A", "P-HO-QUERY-B"
    service.register_plate(plate_a, 100, 100, db_path=db_path)
    service.register_plate(plate_b, 100, 100, db_path=db_path)
    service.add_inspection(plate_a, {"seq": 1, "x1": 0, "y1": 0, "x2": 100,
                                     "y2": 100, "verdict": "pass"}, db_path=db_path)
    expected = service.get_handover(plate_a, 1, "create", db_path=db_path)

    errors: list[str] = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                got = service.get_handover(plate_a, 1, "create", db_path=db_path)
                if got != expected:
                    errors.append("留档明细被后续操作改变")
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

    def writer(seq_base: int):
        for i in range(1, 9):
            seq = seq_base + i
            service.add_inspection(plate_b, {
                "seq": seq, "x1": 0, "y1": 0, "x2": 10 * i, "y2": 10 * i,
                "verdict": "repaint" if i % 2 else "pass",
            }, db_path=db_path)
            if i % 3 == 0:
                service.cancel_inspection(plate_b, seq, db_path=db_path)
            # 同板也继续操作，验证读不被写阻塞、写不被读阻塞。
            service.add_inspection(plate_a, {
                "seq": seq, "x1": 0, "y1": 0, "x2": 5 * i, "y2": 5 * i,
                "verdict": "pass",
            }, db_path=db_path)

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        # 两个写线程用不相交的序号段，交错提交。
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(writer, 100)
            f2 = pool.submit(writer, 200)
            f1.result(timeout=60)
            f2.result(timeout=60)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)

    assert not errors, errors[:3]
    # 交错写已全部完成：此后单线程撤一单，其留档必须与纯函数按当时
    # 有效单集合重算的结果一致（与提交交错顺序无关）。
    active_before = service.list_inspections(plate_b, include_cancelled=False,
                                             db_path=db_path)
    assert active_before
    target = max(o["seq"] for o in active_before)
    result = service.cancel_inspection(plate_b, target, db_path=db_path)
    active_after = service.list_inspections(plate_b, include_cancelled=False,
                                            db_path=db_path)

    def to_inputs(rows):
        return [InspectionAreaInput(o["seq"], Rectangle(o["x1"], o["y1"],
                                    o["x2"], o["y2"]), o["verdict"])
                for o in rows]

    expected = compute_handover(100, 100, to_inputs(active_before),
                                to_inputs(active_after))
    got = result["handover"]
    assert got["archived"] is True
    assert {(g["before_seq"], g["after_seq"]): g["area_mm2"]
            for g in got["groups"]} == {
        (g.before_seq, g.after_seq): g.area_mm2 for g in expected}
    # 落库后再查，与撤单响应中的留档一致。
    stored = service.get_handover(plate_b, target, "cancel", db_path=db_path)
    assert stored["groups"] == got["groups"]
