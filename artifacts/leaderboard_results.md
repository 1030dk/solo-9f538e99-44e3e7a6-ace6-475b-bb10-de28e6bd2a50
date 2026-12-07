# 地区日结 Top-K 查榜演练结果（脚本自动生成）

- 时间：2026-12-07T00:33:39.252006+00:00
- 服务地址：`http://127.0.0.1:8000`；地区：`华东`；数据：8 店固定数据

## 语义核对

| 检查项 | 结果 | 详情 |
|---|---|---|
| 能定榜：前 3 家实额与原明细一致，低上限门店被跳过 | ✅ PASS | http=200, leaderboard=['S005', 'S001', 'S003'], skipped=['S008'], elapsed=17.52ms |
| 读失败但失败店按上限进不了前 K：仍能定榜 | ✅ PASS | http=200, finalized=True, S008_ok=False, scans=4 |
| 读失败且失败店仍可能上榜：不能定榜、不出正式榜单、指出需补读门店，且继续扫其他店 | ✅ PASS | http=200, finalized=False, unresolved=['S008'], scans=['S008', 'S005', 'S001'] |
| 维表分片失败：502 且未发起任何明细扫描 | ✅ PASS | http=502, failed_targets=['1'], scans=[] |
| K 超出 1..入选门店数：422 且未发起任何扫描 | ✅ PASS | http=422, error=K 必须在 1 到该地区入选门店数之间（当前 K=5，地区 '华东' 入选门店数=4） |

## 原始证据

- `case_leaderboard_finalized.json`：能定榜（含跳过的门店与实际扫描）
- `case_leaderboard_failed_but_finalized.json`：读失败但仍能定榜
- `case_leaderboard_unresolved.json`：读失败不能定榜（列出需补读门店）
- `case_leaderboard_shard_fail.json`：维表失败未开扫
- `case_leaderboard_k_out_of_range.json`：K 越界 422 未开扫
- `leaderboard_summary.json`：全部结构化结果
