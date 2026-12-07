#!/usr/bin/env python3
"""地区日结 Top-K 查榜演练（仅依赖 Python 标准库）。

对运行中的服务执行并核对：
  1. 能定榜：按上限剪枝跳过明显进不了前 K 的店，返回前 K 家实额；
  2. 读失败但仍能定榜：失败店按上限确定进不了前 K；
  3. 读失败不能定榜：失败店仍可能上榜，指出需补读的门店且不出正式榜单；
  4. 维表分片失败：两片维表都成功才开扫，本次不发起任何扫描（502）；
  5. K 越界：422，且不发起扫描。

产物写入 --out：case_leaderboard_*.json 与 leaderboard_summary.json / leaderboard_results.md。

用法：
  python3 scripts/leaderboard_drill.py [BASE_URL] [--out artifacts]
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HUADONG = ["S001", "S003", "S005", "S008"]


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        import urllib.error
        import urllib.request

        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}

    def wait_health(self, retries: int = 60, interval: float = 1.0) -> bool:
        for _ in range(retries):
            try:
                status, body = self.call("GET", "/health")
                if status == 200 and body.get("status") == "ok":
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False


def save_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def load_expected() -> dict[str, dict[str, float]]:
    path = ROOT / "data" / "expected_totals.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def main() -> int:
    parser = argparse.ArgumentParser(description="地区日结 Top-K 查榜演练")
    parser.add_argument("base_url", nargs="?", default="http://127.0.0.1:8000")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    client = ApiClient(args.base_url)

    print(f"[lb-drill] 等待服务 {args.base_url} ...")
    if not client.wait_health():
        print("[lb-drill] 服务健康检查失败，请先启动 API")
        return 2

    expected = load_expected().get("华东", {})
    # 上限取自“日结清单”的模拟值：均不低于实额。
    bounds_low = {"S001": 197000.0, "S003": 192000.0,
                  "S005": 198000.0, "S008": 187500.0}
    bounds_s008_high = {**bounds_low, "S008": 199000.0}

    checks: list[dict] = []
    artifacts: dict = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "base_url": args.base_url,
        "region": "华东",
        "cases": {},
    }

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[check] {'PASS' if ok else 'FAIL'} - {name}: {detail}")

    def call(payload: dict) -> tuple[int, dict]:
        return client.call("POST", "/api/leaderboard", payload)

    # ---------------------------------------------------------- 1. 能定榜 + 剪枝
    client.call("POST", "/control/reset")
    status, body = call({"region": "华东", "k": 3, "max_concurrent_scans": 1,
                         "upper_bounds": bounds_low})
    save_json(args.out / "case_leaderboard_finalized.json", body)
    top_ids = [e["store_id"] for e in body.get("leaderboard", [])]
    amounts_ok = all(
        abs(e["sales_amount"] - expected.get(e["store_id"], -1)) < 0.01
        for e in body.get("leaderboard", [])
    )
    check("能定榜：前 3 家实额与原明细一致，低上限门店被跳过",
          status == 200 and body.get("finalized") is True
          and top_ids == ["S005", "S001", "S003"] and amounts_ok
          and body.get("skipped_store_ids") == ["S008"]
          and sorted(s["store_id"] for s in body.get("scans", [])) == ["S001", "S003", "S005"],
          f"http={status}, leaderboard={top_ids}, skipped={body.get('skipped_store_ids')}, "
          f"elapsed={body.get('elapsed_ms')}ms")
    artifacts["cases"]["finalized"] = {"status": status, "body": body}

    # ---------------------------------------------------------- 2. 读失败仍能定榜
    client.call("POST", "/control/reset")
    client.call("PUT", "/control/default-detail-delay", {"delay_ms": 60})
    client.call("PUT", "/control/details/S008", {"fail": True})
    status, body = call({"region": "华东", "k": 3, "max_concurrent_scans": 4,
                         "upper_bounds": bounds_low})
    save_json(args.out / "case_leaderboard_failed_but_finalized.json", body)
    s008 = next((s for s in body.get("scans", []) if s["store_id"] == "S008"), None)
    check("读失败但失败店按上限进不了前 K：仍能定榜",
          status == 200 and body.get("finalized") is True
          and [e["store_id"] for e in body.get("leaderboard", [])] == ["S005", "S001", "S003"]
          and body.get("unresolved_stores") == []
          and s008 is not None and s008["ok"] is False,
          f"http={status}, finalized={body.get('finalized')}, "
          f"S008_ok={s008.get('ok') if s008 else None}, scans={len(body.get('scans', []))}")
    artifacts["cases"]["failed_but_finalized"] = {"status": status, "body": body}

    # ---------------------------------------------------------- 3. 读失败不能定榜
    client.call("POST", "/control/reset")
    client.call("PUT", "/control/default-detail-delay", {"delay_ms": 60})
    client.call("PUT", "/control/details/S008", {"fail": True})
    status, body = call({"region": "华东", "k": 2, "max_concurrent_scans": 1,
                         "upper_bounds": bounds_s008_high})
    save_json(args.out / "case_leaderboard_unresolved.json", body)
    unresolved = [u["store_id"] for u in body.get("unresolved_stores", [])]
    check("读失败且失败店仍可能上榜：不能定榜、不出正式榜单、指出需补读门店，且继续扫其他店",
          status == 200 and body.get("finalized") is False
          and body.get("leaderboard") == [] and unresolved == ["S008"]
          and [s["store_id"] for s in body.get("scans", [])] == ["S008", "S005", "S001"]
          and "补读" in body.get("message", ""),
          f"http={status}, finalized={body.get('finalized')}, unresolved={unresolved}, "
          f"scans={[s['store_id'] for s in body.get('scans', [])]}")
    artifacts["cases"]["unresolved"] = {"status": status, "body": body}

    # ---------------------------------------------------------- 4. 维表失败不开扫
    client.call("POST", "/control/reset")
    client.call("POST", "/control/scenarios/shard_fail")
    status, body = call({"region": "华东", "k": 2, "max_concurrent_scans": 2,
                         "upper_bounds": bounds_low})
    save_json(args.out / "case_leaderboard_shard_fail.json", body)
    check("维表分片失败：502 且未发起任何明细扫描",
          status == 502 and body.get("scans") == [] and "1" in body.get("failed_targets", []),
          f"http={status}, failed_targets={body.get('failed_targets')}, scans={body.get('scans')}")
    artifacts["cases"]["shard_fail"] = {"status": status, "body": body}

    # ---------------------------------------------------------- 5. K 越界
    client.call("POST", "/control/reset")
    status, body = call({"region": "华东", "k": len(HUADONG) + 1,
                         "max_concurrent_scans": 1, "upper_bounds": bounds_low})
    save_json(args.out / "case_leaderboard_k_out_of_range.json", body)
    check("K 超出 1..入选门店数：422 且未发起任何扫描",
          status == 422 and body.get("scans") == [],
          f"http={status}, error={body.get('error')}")
    artifacts["cases"]["k_out_of_range"] = {"status": status, "body": body}

    client.call("POST", "/control/reset")

    artifacts["checks"] = checks
    artifacts["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json(args.out / "leaderboard_summary.json", artifacts)

    lines = [
        "# 地区日结 Top-K 查榜演练结果（脚本自动生成）\n",
        f"- 时间：{datetime.now(timezone.utc).isoformat()}",
        f"- 服务地址：`{args.base_url}`；地区：`华东`；数据：8 店固定数据\n",
        "## 语义核对\n",
        "| 检查项 | 结果 | 详情 |",
        "|---|---|---|",
    ]
    for c in checks:
        lines.append(f"| {c['name']} | {'✅ PASS' if c['ok'] else '❌ FAIL'} | {c['detail']} |")
    lines += [
        "",
        "## 原始证据\n",
        "- `case_leaderboard_finalized.json`：能定榜（含跳过的门店与实际扫描）",
        "- `case_leaderboard_failed_but_finalized.json`：读失败但仍能定榜",
        "- `case_leaderboard_unresolved.json`：读失败不能定榜（列出需补读门店）",
        "- `case_leaderboard_shard_fail.json`：维表失败未开扫",
        "- `case_leaderboard_k_out_of_range.json`：K 越界 422 未开扫",
        "- `leaderboard_summary.json`：全部结构化结果\n",
    ]
    (args.out / "leaderboard_results.md").write_text("\n".join(lines), encoding="utf-8")

    failed = [c for c in checks if not c["ok"]]
    print(f"[lb-drill] 检查 {len(checks) - len(failed)}/{len(checks)} 通过；"
          f"报告: {args.out / 'leaderboard_results.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
