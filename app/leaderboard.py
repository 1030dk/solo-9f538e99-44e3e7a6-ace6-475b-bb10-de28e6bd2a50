"""地区日结 Top-K 查榜编排。

需求语义（与任务逐条对应）：

1. 先并发读取两片维表；**两片都成功才开扫**，任一片失败 -> 502 且不发起任何明细扫描。
2. 扫描候选 = 维表中该地区的门店；不读其他地区的明细。
3. ``k`` 必须在 1..该地区入选门店数之间；每个候选门店都必须有调用方给出的销售额上限
   （取自日结清单，调用方保证不低于实额）。
4. 单店销售额 = 原明细逐行 amount 求和；排序按销售额降序，同额时门店编号小的在前。
5. 剪枝：某店即使按“上限”也进不了前 K（已有 K 家已成功扫描的店确定排在它前面），
   就跳过它尚未发起的扫描。候选按上限从高到低发起，尽量让剪枝尽早生效。
6. 明细读取失败不中止查榜：继续扫描其他仍可能上榜的店；已成功的结果保留。
7. 收尾判定：
   - 所有读取失败的门店，若其上限也确定进不了前 K，则可定榜，返回前 K 家及实额；
   - 否则不能定榜，不出正式榜单，只列出“读取失败且按上限仍可能上榜”的门店（需要补读）。
8. 两种查榜结果都列出**实际发起过的全部扫描**（含失败）。
"""
from __future__ import annotations

import asyncio
import math
import time
import uuid
from dataclasses import dataclass

from . import dim as dim_mod
from . import sales as sales_mod
from .config import SHARD_IDS
from .faults import FaultRegistry
from .models import (
    LeaderboardEntry,
    LeaderboardErrorResponse,
    LeaderboardRequest,
    LeaderboardResponse,
    LeaderboardScanInfo,
    UnresolvedStore,
)


def _cents(value: float) -> int:
    """金额按“分”比较：实额由 2 位小数逐行累加并 round(2)，上限也按分对齐。"""
    return int(round(value * 100))


@dataclass
class ScanRecord:
    store_id: str
    upper_bound: float
    started_offset_ms: float
    duration_ms: float
    ok: bool
    sales_amount: float | None = None
    order_count: int | None = None
    error: str | None = None

    def to_model(self) -> LeaderboardScanInfo:
        return LeaderboardScanInfo(
            store_id=self.store_id,
            upper_bound=self.upper_bound,
            started_offset_ms=round(self.started_offset_ms, 2),
            duration_ms=round(self.duration_ms, 2),
            ok=self.ok,
            sales_amount=self.sales_amount,
            order_count=self.order_count,
            error=self.error,
        )


class LeaderboardFailed(Exception):
    """查榜前置条件失败（维表 502 / 参数 422）；此时不会发起任何明细扫描。"""

    def __init__(self, status_code: int, body: LeaderboardErrorResponse):
        super().__init__(body.error)
        self.status_code = status_code
        self.body = body


class LeaderboardOrchestrator:
    def __init__(self, req: LeaderboardRequest, registry: FaultRegistry):
        self.query_id = uuid.uuid4().hex[:12]
        self.region = req.region.strip()
        self.k = req.k
        self.limit = req.max_concurrent_scans
        self.registry = registry

        # 上限按门店编号归一化；非候选门店的额外键会被忽略，不影响结果。
        self.upper_bounds: dict[str, float] = {
            str(sid).strip(): float(bound) for sid, bound in req.upper_bounds.items()
        }

        self._t0 = time.perf_counter()
        self.dim_barrier_ms = 0.0
        self.region_store_ids: list[str] = []
        self.candidate_count = 0

        self.scans: dict[str, ScanRecord] = {}
        self.skipped: list[str] = []
        self._dim_attempts: list[dict] = []
        self._dim_meta: dict[str, dict[str, str]] = {}

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000.0

    # ---------------------------------------------------------------- 维表
    async def _load_shard(self, shard_id: int) -> list[dict[str, str]]:
        start_offset = self._elapsed_ms()
        start_perf = time.perf_counter()
        try:
            rows = await dim_mod.load_dim_shard(shard_id, self.registry)
        except Exception as exc:
            self._dim_attempts.append({
                "shard_id": shard_id,
                "ok": False,
                "start_offset_ms": round(start_offset, 2),
                "duration_ms": round((time.perf_counter() - start_perf) * 1000.0, 2),
                "error": f"{type(exc).__name__}: {exc}",
            })
            raise
        self._dim_attempts.append({
            "shard_id": shard_id,
            "ok": True,
            "start_offset_ms": round(start_offset, 2),
            "duration_ms": round((time.perf_counter() - start_perf) * 1000.0, 2),
            "error": None,
        })
        return rows

    async def _load_dims(self) -> list[dict[str, str]]:
        """两片维表并发读取；全部成功后才返回，期间不扫描任何明细。"""
        results = await asyncio.gather(
            *(self._load_shard(shard_id) for shard_id in SHARD_IDS),
            return_exceptions=True,
        )
        self.dim_barrier_ms = self._elapsed_ms()
        errors = [r for r in results if isinstance(r, Exception)]
        if errors:
            failed_targets = [
                str(a["shard_id"]) for a in self._dim_attempts if not a["ok"]
            ]
            body = self._error_body(
                status_code=502,
                message="维表分片读取失败，两片维表都成功才允许开扫，本次未发起任何明细扫描："
                        + "；".join(str(e) for e in errors),
                failed_targets=failed_targets or ["dim_shard"],
            )
            raise LeaderboardFailed(502, body)

        rows: list[dict[str, str]] = []
        for result in results:
            rows.extend(result)  # type: ignore[arg-type]
        return rows

    def _collect_candidates(self, rows: list[dict[str, str]]) -> None:
        """只保留该地区门店，按门店编号去重；其他地区一律不进入扫描候选。"""
        seen: dict[str, dict[str, str]] = {}
        for row in rows:
            sid = (row.get("store_id") or "").strip()
            if not sid:
                continue
            if (row.get("region") or "").strip() != self.region:
                continue
            seen.setdefault(sid, row)
        self.region_store_ids = sorted(seen)
        self.candidate_count = len(self.region_store_ids)
        self._dim_meta = seen

    # ---------------------------------------------------------------- 参数校验
    def _validate(self) -> None:
        problems: list[str] = []
        if not (1 <= self.k <= self.candidate_count):
            problems.append(
                f"K 必须在 1 到该地区入选门店数之间（当前 K={self.k}，"
                f"地区 {self.region!r} 入选门店数={self.candidate_count}）"
            )

        missing = [sid for sid in self.region_store_ids if sid not in self.upper_bounds]
        if missing:
            problems.append(f"缺少销售额上限的门店：{', '.join(missing)}")

        bad_values = [
            sid for sid in self.region_store_ids
            if sid in self.upper_bounds
            and (not math.isfinite(self.upper_bounds[sid]) or self.upper_bounds[sid] < 0)
        ]
        if bad_values:
            problems.append(f"销售额上限必须是非负有限数：{', '.join(bad_values)}")

        if problems:
            body = self._error_body(
                status_code=422,
                message="；".join(problems),
                failed_targets=[],
            )
            raise LeaderboardFailed(422, body)

    # ---------------------------------------------------------------- 剪枝/扫描
    def _successes_ahead(self, store_id: str, bound: float) -> int:
        """已成功扫描、且确定排在该店（即使达到上限）前面的门店数。"""
        bound_c = _cents(bound)
        count = 0
        for other_id, rec in self.scans.items():
            if not rec.ok or rec.sales_amount is None:
                continue
            amount_c = _cents(rec.sales_amount)
            if amount_c > bound_c or (amount_c == bound_c and other_id < store_id):
                count += 1
        return count

    def _can_make_top_k(self, store_id: str) -> bool:
        return self._successes_ahead(store_id, self.upper_bounds[store_id]) < self.k

    def _order_candidates(self) -> list[str]:
        # 先按上限从高到低，尽量让高分店尽早出结果、尽早剪掉不可能上榜的店；同上限按编号。
        return sorted(self.region_store_ids,
                      key=lambda sid: (-_cents(self.upper_bounds[sid]), sid))

    async def _scan(self, store_id: str, started_offset_ms: float) -> ScanRecord:
        start_perf = time.perf_counter()
        try:
            agg = await sales_mod.read_sales_detail(store_id, self.registry)
            record = ScanRecord(
                store_id=store_id,
                upper_bound=self.upper_bounds[store_id],
                started_offset_ms=started_offset_ms,
                duration_ms=(time.perf_counter() - start_perf) * 1000.0,
                ok=True,
                sales_amount=agg.sales_amount,
                order_count=agg.order_count,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record = ScanRecord(
                store_id=store_id,
                upper_bound=self.upper_bounds[store_id],
                started_offset_ms=started_offset_ms,
                duration_ms=(time.perf_counter() - start_perf) * 1000.0,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
            )
        return record

    async def _run_scans(self) -> None:
        pending = self._order_candidates()
        inflight: dict[asyncio.Task, str] = {}

        while pending or inflight:
            # 在返回结果前，先按当前已知的成功实额做剪枝；被剪掉的门店绝不发起扫描。
            while pending and len(inflight) < self.limit:
                sid = pending.pop(0)
                if not self._can_make_top_k(sid):
                    self.skipped.append(sid)
                    continue
                started = self._elapsed_ms()
                task = asyncio.create_task(self._scan(sid, started))
                inflight[task] = sid

            if not inflight:
                return
            done, _ = await asyncio.wait(
                list(inflight), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                sid = inflight.pop(task)
                self.scans[sid] = task.result()

            # 之前已完成的（一次 wait 可能返回多个）都已收进 self.scans，
            # 下一轮剪枝即可使用它们；失败的结果同样保留在 scans 中供审计。

    # ---------------------------------------------------------------- 判定
    def _unresolved(self) -> list[UnresolvedStore]:
        """读取失败、且按上限仍可能进入前 K 的门店 —— 这些明细需要补读。"""
        unresolved: list[UnresolvedStore] = []
        for sid in sorted(self.scans):
            rec = self.scans[sid]
            if rec.ok:
                continue
            if self._successes_ahead(sid, rec.upper_bound) < self.k:
                meta = self._dim_meta.get(sid, {})
                unresolved.append(UnresolvedStore(
                    store_id=sid,
                    store_name=meta.get("store_name", sid),
                    upper_bound=rec.upper_bound,
                    error=rec.error or "明细读取失败",
                ))
        return unresolved

    def _leaderboard(self) -> list[LeaderboardEntry]:
        ranked = sorted(
            ((sid, rec) for sid, rec in self.scans.items()
             if rec.ok and rec.sales_amount is not None),
            key=lambda item: (-_cents(item[1].sales_amount or 0.0), item[0]),
        )
        entries: list[LeaderboardEntry] = []
        for rank, (sid, rec) in enumerate(ranked[:self.k], start=1):
            meta = self._dim_meta.get(sid, {})
            entries.append(LeaderboardEntry(
                rank=rank,
                store_id=sid,
                store_name=meta.get("store_name", sid),
                sales_amount=rec.sales_amount or 0.0,
                order_count=rec.order_count or 0,
            ))
        return entries

    def _scan_models(self) -> list[LeaderboardScanInfo]:
        ordered = sorted(self.scans.values(),
                         key=lambda r: (r.started_offset_ms, r.store_id))
        return [r.to_model() for r in ordered]

    def _error_body(self, status_code: int, message: str,
                    failed_targets: list[str]) -> LeaderboardErrorResponse:
        return LeaderboardErrorResponse(
            query_id=self.query_id,
            region=self.region,
            k=self.k,
            elapsed_ms=round(self._elapsed_ms(), 2),
            error=message,
            failed_targets=failed_targets,
            candidate_count=self.candidate_count,
            region_store_ids=list(self.region_store_ids),
            scans=self._scan_models(),
        )

    # ---------------------------------------------------------------- 主流程
    async def run(self) -> LeaderboardResponse:
        rows = await self._load_dims()
        self._collect_candidates(rows)
        self._validate()
        await self._run_scans()

        unresolved = self._unresolved()
        if unresolved:
            names = ", ".join(u.store_id for u in unresolved)
            message = (
                "无法定榜：以下门店明细读取失败，且按上限仍可能进入前 K，"
                f"需要补读这些明细后再定榜：{names}；本次不输出正式榜单。"
            )
            return LeaderboardResponse(
                query_id=self.query_id,
                region=self.region,
                k=self.k,
                max_concurrent_scans=self.limit,
                finalized=False,
                message=message,
                candidate_count=self.candidate_count,
                region_store_ids=list(self.region_store_ids),
                elapsed_ms=round(self._elapsed_ms(), 2),
                dim_barrier_ms=round(self.dim_barrier_ms, 2),
                scans=self._scan_models(),
                skipped_store_ids=sorted(self.skipped),
                leaderboard=[],
                unresolved_stores=unresolved,
            )

        entries = self._leaderboard()
        skipped_note = (
            f"另有 {len(self.skipped)} 家门店按上限也进不了前 K，已跳过其尚未发起的扫描。"
            if self.skipped else "所有候选门店均已扫描，无需跳过。"
        )
        return LeaderboardResponse(
            query_id=self.query_id,
            region=self.region,
            k=self.k,
            max_concurrent_scans=self.limit,
            finalized=True,
            message=f"已定榜：前 {len(entries)} 家门店销售额由原明细汇总。{skipped_note}",
            candidate_count=self.candidate_count,
            region_store_ids=list(self.region_store_ids),
            elapsed_ms=round(self._elapsed_ms(), 2),
            dim_barrier_ms=round(self.dim_barrier_ms, 2),
            scans=self._scan_models(),
            skipped_store_ids=sorted(self.skipped),
            leaderboard=entries,
        )
