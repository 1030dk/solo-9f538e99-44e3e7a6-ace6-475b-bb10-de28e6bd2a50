"""地区日结 Top-K 查榜的端到端语义测试。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parent.parent
HUADONG = ["S001", "S003", "S005", "S008"]


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as c:
        c.post("/control/reset")
        yield c
        c.post("/control/reset")


def expected(region: str = "华东") -> dict[str, float]:
    data = json.loads((ROOT / "data" / "expected_totals.json").read_text(encoding="utf-8"))
    return data[region]


def bounds(region: str = "华东", extra: float = 1000.0,
           override: dict[str, float] | None = None) -> dict[str, float]:
    values = {sid: amount + extra for sid, amount in expected(region).items()}
    if override:
        values.update(override)
    return values


def post_lb(client: TestClient, **payload) -> tuple[int, dict]:
    body = {"region": "华东", "k": 1, "max_concurrent_scans": 1,
            "upper_bounds": bounds()}
    body.update(payload)
    r = client.post("/api/leaderboard", json=body)
    return r.status_code, r.json()


def test_docs_openapi_exposes_leaderboard_fields(client: TestClient) -> None:
    r = client.get("/docs")
    assert r.status_code == 200 and "Swagger" in r.text
    schema = client.get("/openapi.json").json()
    assert "/api/leaderboard" in schema["paths"]
    text = json.dumps(schema)
    for field in ("upper_bounds", "max_concurrent_scans", "k", "region"):
        assert field in text


def test_finalize_topk_with_actual_amounts_and_tie_order(client: TestClient) -> None:
    # 无故障：华东实额由高到低为 S005 197125.14 / S001 196103.04 / S003 190792.81 / S008 186915.29
    status, body = post_lb(client, k=3, max_concurrent_scans=1)
    assert status == 200, body
    assert body["finalized"] is True
    assert [e["store_id"] for e in body["leaderboard"]] == ["S005", "S001", "S003"]
    truth = expected()
    for entry in body["leaderboard"]:
        assert entry["sales_amount"] == truth[entry["store_id"]]
    # K=3 时 S008 上限低于前三家实额，按上限已不可能上榜 -> 未发起扫描
    assert body["skipped_store_ids"] == ["S008"]
    assert sorted(s["store_id"] for s in body["scans"]) == ["S001", "S003", "S005"]
    assert body["unresolved_stores"] == []


def test_skip_store_that_cannot_reach_top_k(client: TestClient) -> None:
    # K=2、串行扫描：S005/S001 成功后，S003 与 S008 的上限均低于这两家实额 -> 跳过
    status, body = post_lb(
        client, k=2, max_concurrent_scans=1,
        upper_bounds={"S001": 196500.0, "S003": 191200.0,
                      "S005": 197500.0, "S008": 187000.0},
    )
    assert status == 200, body
    assert body["finalized"] is True
    assert [e["store_id"] for e in body["leaderboard"]] == ["S005", "S001"]
    assert [s["store_id"] for s in body["scans"]] == ["S005", "S001"]
    assert body["skipped_store_ids"] == ["S003", "S008"]


def test_read_failure_still_finalized_when_failed_store_cannot_be_top_k(
    client: TestClient,
) -> None:
    # S008（实额最低）读取失败，但四家并发扫描后其他三家成功，证明 S008 按上限也进不了前 2
    client.put("/control/details/S008", json={"fail": True})
    status, body = post_lb(
        client, k=2, max_concurrent_scans=4,
        upper_bounds=bounds(extra=500.0),
    )
    assert status == 200, body
    assert body["finalized"] is True
    assert [e["store_id"] for e in body["leaderboard"]] == ["S005", "S001"]
    assert body["unresolved_stores"] == []
    s008 = next(s for s in body["scans"] if s["store_id"] == "S008")
    assert s008["ok"] is False and s008["sales_amount"] is None
    assert len(body["scans"]) == 4  # 失败后继续扫完了其他可能上榜的门店


def test_read_failure_blocks_finalization_and_points_to_missing_detail(
    client: TestClient,
) -> None:
    # S008 读取失败且上限很高（可能进前 2）-> 不能定榜，不出正式榜单，指出需补读的店
    client.put("/control/details/S008", json={"fail": True})
    status, body = post_lb(
        client, k=2, max_concurrent_scans=1,
        upper_bounds={"S001": 196500.0, "S003": 191200.0,
                      "S005": 197500.0, "S008": 199000.0},
    )
    assert status == 200, body
    assert body["finalized"] is False
    assert body["leaderboard"] == []
    assert [u["store_id"] for u in body["unresolved_stores"]] == ["S008"]
    assert "补读" in body["message"]
    # 失败后仍继续扫描了其他可能上榜的店；实际发起的扫描全部列出
    assert [s["store_id"] for s in body["scans"]] == ["S008", "S005", "S001"]


def test_dim_shard_failure_starts_no_scan(client: TestClient) -> None:
    client.put("/control/shards/1", json={"fail": True, "delay_ms": 10})
    status, body = post_lb(client, k=2, max_concurrent_scans=2)
    assert status == 502, body
    assert body["ok"] is False
    assert "1" in body["failed_targets"]
    assert body["scans"] == []  # 两片维表都成功才开扫


def test_k_must_be_within_selected_store_count(client: TestClient) -> None:
    status, body = post_lb(client, region="华北", k=3, upper_bounds=bounds("华北"))
    assert status == 422, body
    assert body["ok"] is False and body["scans"] == []
    # 合法边界：华北 2 家，K=2 可定榜
    status2, body2 = post_lb(client, region="华北", k=2, max_concurrent_scans=1,
                             upper_bounds=bounds("华北"))
    assert status2 == 200 and body2["finalized"] is True
    assert [e["store_id"] for e in body2["leaderboard"]] == ["S002", "S006"]


def test_missing_or_invalid_upper_bound_is_422_before_scanning(client: TestClient) -> None:
    status, body = post_lb(client, k=1, upper_bounds={"S001": 200000.0})
    assert status == 422, body
    assert body["ok"] is False and body["scans"] == []
    assert any("上限" in msg for msg in [body["error"]])
    status2, body2 = post_lb(client, k=1, upper_bounds={**bounds(), "S003": -1})
    assert status2 == 422 and body2["scans"] == []


def test_only_region_stores_are_scanned_and_tie_break_by_store_id(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合成数据：华东 S001/S002 实额相同（100.00），华北 S003 有明细但必须不被扫描。"""
    shard0 = tmp_path / "dim_store_shard_0.csv"
    shard1 = tmp_path / "dim_store_shard_1.csv"
    fields = ["store_id", "store_name", "region", "shard", "status"]
    with shard0.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerow({"store_id": "S001", "store_name": "华东一店", "region": "华东",
                         "shard": "0", "status": "active"})
        writer.writerow({"store_id": "S003", "store_name": "华北三店", "region": "华北",
                         "shard": "0", "status": "active"})
    with shard1.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerow({"store_id": "S002", "store_name": "华东二店", "region": "华东",
                         "shard": "1", "status": "active"})

    sales_dir = tmp_path / "sales"
    sales_dir.mkdir()
    for store_id in ("S001", "S002", "S003"):
        with (sales_dir / f"{store_id}.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["order_id", "store_id", "order_date", "product",
                             "quantity", "amount"])
            amounts = (["25.00", "25.00", "25.00", "25.00"]
                       if store_id != "S003" else ["5000.00"])
            for i, amount in enumerate(amounts):
                writer.writerow([f"{store_id}-{i}", store_id, "2026-11-30",
                                 "拿铁", 1, amount])

    monkeypatch.setattr("app.dim.DIM_SHARDS", {0: shard0, 1: shard1})
    monkeypatch.setattr("app.sales.SALES_DIR", sales_dir)

    status, body = post_lb(
        client, k=1, max_concurrent_scans=2,
        upper_bounds={"S001": 100.0, "S002": 100.0},
    )
    assert status == 200, body
    assert body["finalized"] is True
    # 同额 100.00：门店编号小的 S001 排前
    assert body["leaderboard"][0]["store_id"] == "S001"
    assert body["leaderboard"][0]["sales_amount"] == 100.0
    assert {s["store_id"] for s in body["scans"]} == {"S001", "S002"}
    assert "S003" not in {s["store_id"] for s in body["scans"]}


def test_max_concurrent_scans_caps_inflight_reads(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用假的明细读取统计在途峰值：并发上限必须被遵守，且所有候选最终都被扫到。"""
    import asyncio

    from app import leaderboard as lb
    from app.sales import SalesAggregate

    state = {"inflight": 0, "peak": 0, "reads": []}

    async def fake_read(store_id: str, registry) -> SalesAggregate:
        state["inflight"] += 1
        state["peak"] = max(state["peak"], state["inflight"])
        state["reads"].append(store_id)
        try:
            await asyncio.sleep(0.05)
        finally:
            state["inflight"] -= 1
        amount = expected()["S005" if store_id == "S005" else "S001"]
        return SalesAggregate(store_id=store_id, file_name=f"{store_id}.csv",
                              path=f"/{store_id}.csv", sales_amount=amount,
                              order_count=2000)

    monkeypatch.setattr(lb.sales_mod, "read_sales_detail", fake_read)
    status, body = post_lb(client, k=4, max_concurrent_scans=2,
                           upper_bounds=bounds(extra=500.0))
    assert status == 200, body
    assert body["finalized"] is True and len(body["scans"]) == 4
    assert state["peak"] <= 2
    assert sorted(state["reads"]) == HUADONG
