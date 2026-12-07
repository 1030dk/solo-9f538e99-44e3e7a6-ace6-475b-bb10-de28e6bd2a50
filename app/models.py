"""API 请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class QueryRequest(BaseModel):
    region: str = Field(
        ..., min_length=1, max_length=32,
        description="要筛选的地区，例如 华东 / 华北 / 华南（与维表 region 列精确匹配）",
        examples=["华东"],
    )
    preload_quota: int = Field(
        default=0, ge=0, le=100,
        description="预读额度：维表未齐时，最多主动尝试打开多少份“尚未确认是否入选”的明细；"
                    "每发起一次尝试扣 1，打开失败也扣。维表确认后的入选读取不占用额度。",
        examples=[3],
    )


# ---------------------------------------------------------------- 地区日结 Top-K 定榜
class LeaderboardRequest(BaseModel):
    region: str = Field(
        ..., min_length=1, max_length=32,
        description="要查榜的地区，与维表 region 列精确匹配，例如 华东 / 华北 / 华南",
        examples=["华东"],
    )
    k: int = Field(
        ..., ge=1,
        description="要定的前 K 家门店。运行时会再校验 K 必须在 1 到该地区入选门店数之间。",
        examples=[3],
    )
    max_concurrent_scans: int = Field(
        default=1, ge=1,
        description="最多同时扫描几份销售明细（在途读取数上限）",
        examples=[2],
    )
    upper_bounds: dict[str, float] = Field(
        ...,
        description="该地区各店的销售额上限（键为门店编号）。上限取自日结清单，"
                    "调用方保证每个上限都不低于该店实额；未发起扫描的店可据此提前排除。",
        examples=[{"S001": 200000.0, "S003": 195000.0, "S005": 200000.0, "S008": 190000.0}],
    )


class LeaderboardScanInfo(BaseModel):
    """一次实际发起过的明细扫描（每店最多一次；失败也会出现在这里）。"""
    store_id: str
    upper_bound: float = Field(description="该店销售额上限（调用方提供）")
    started_offset_ms: float = Field(description="相对查榜开始的扫描发起时刻")
    duration_ms: float
    ok: bool
    sales_amount: float | None = Field(default=None, description="成功时为原明细实额汇总")
    order_count: int | None = None
    error: str | None = None


class LeaderboardEntry(BaseModel):
    rank: int
    store_id: str
    store_name: str
    sales_amount: float = Field(description="按原明细逐行汇总得到的实额")
    order_count: int


class UnresolvedStore(BaseModel):
    """读取失败、且按上限仍可能进入前 K 的门店（需要补读明细）。"""
    store_id: str
    store_name: str
    upper_bound: float
    error: str


class LeaderboardResponse(BaseModel):
    ok: bool = True
    query_id: str
    region: str
    k: int
    max_concurrent_scans: int
    finalized: bool = Field(description="是否能定榜：true 时 leaderboard 为正式前 K；"
                                        "false 时不出正式榜单，只看 unresolved_stores")
    message: str
    candidate_count: int = Field(description="该地区入选门店数")
    region_store_ids: list[str] = Field(description="该地区全部入选门店（扫描候选全集）")
    elapsed_ms: float
    dim_barrier_ms: float = Field(description="两片维表都读取成功的时刻；此前不会发起任何明细扫描")
    scans: list[LeaderboardScanInfo] = Field(description="本次实际发起过的全部明细扫描（含失败）")
    skipped_store_ids: list[str] = Field(description="尚未发起扫描、但按上限已确定进不了前 K 而跳过的门店")
    leaderboard: list[LeaderboardEntry] = Field(default_factory=list,
                                                description="能定榜时的前 K 家及实额；否则为空")
    unresolved_stores: list[UnresolvedStore] = Field(
        default_factory=list,
        description="不能定榜时，读取失败且仍可能上榜的门店；这些明细需要补读",
    )


class LeaderboardErrorResponse(BaseModel):
    """查榜前置条件失败（维表分片失败 502 / K 或上限校验失败 422），此时未发起任何扫描。"""
    ok: bool = False
    query_id: str
    region: str
    k: int
    elapsed_ms: float
    error: str
    failed_targets: list[str] = Field(default_factory=list)
    candidate_count: int = 0
    region_store_ids: list[str] = Field(default_factory=list)
    scans: list[LeaderboardScanInfo] = Field(default_factory=list)


class ShardFaultUpdate(BaseModel):
    delay_ms: float | None = Field(default=None, ge=0, le=120_000,
                                   description="该维表分片每次读取额外注入的延迟毫秒数")
    fail: bool | None = Field(default=None, description="为 true 时该分片读取直接失败")


class DetailFaultUpdate(BaseModel):
    delay_ms: float | None = Field(default=None, ge=0, le=120_000,
                                   description="该门店明细每次读取额外注入的扫描延迟毫秒数")
    fail: bool | None = Field(default=None, description="为 true 时该明细读取直接失败")


class DefaultDetailDelayUpdate(BaseModel):
    delay_ms: float = Field(ge=0, le=120_000, description="所有未单独配置的明细文件的默认扫描延迟")


class StoreSales(BaseModel):
    store_id: str
    store_name: str
    region: str
    sales_amount: float = Field(description="该店销售明细 amount 合计（元，保留两位）")
    order_count: int
    detail_file: str = Field(description="实际读取的明细文件绝对路径")
    file_name: str
    read_phase: Literal["preload", "confirmed"] = Field(
        description="该店唯一一次读取是在维表确认前的预读阶段发起，还是维表确认入选后发起"
    )
    quota_charged: bool = Field(description="这次读取发起时是否扣减了预读额度")
    read_duration_ms: float
    cache_hit: bool = Field(description="入选结果是否直接复用了预读成功的结果（无需二次读取）")


class DetailReadInfo(BaseModel):
    """一次明细读取的审计记录（每店最多一条，因为每店只读一次、只汇总一次）。"""
    store_id: str
    file_name: str
    detail_file: str
    phase: Literal["preload", "confirmed"]
    quota_charged: bool
    ok: bool
    selected_after_dim: bool = Field(description="两片维表齐后该店是否被判定为入选")
    duration_ms: float
    error: str | None = None


class AttemptEvent(BaseModel):
    seq: int
    target_type: Literal["dim_shard", "detail"]
    target: str
    phase: Literal["dim", "preload", "confirmed"]
    quota_charged: bool
    ok: bool
    start_offset_ms: float = Field(description="相对查询开始的发起时刻")
    duration_ms: float
    error: str | None = None


class PreloadSummary(BaseModel):
    quota_limit: int
    quota_used: int = Field(description="实际扣减的预读额度（含失败尝试）")
    preload_attempts: int
    preload_ok: int
    preload_failed: int
    useful_preloads: int = Field(description="预读成功且最终入选、被直接复用的门店数")
    wasted_attempts: int = Field(description="预读发起后该店最终未入选（含读取失败）的次数")
    quota_remaining: int


class QueryResponse(BaseModel):
    ok: bool = True
    query_id: str
    region: str
    preload_quota: int
    elapsed_ms: float = Field(description="整次查询端到端耗时")
    dim_barrier_ms: float = Field(description="两片维表都加载完成的时刻（相对查询开始）")
    preload_wall_ms: float = Field(description="预读循环自身运行时长")
    selected_count: int
    total_sales_amount: float
    stores: list[StoreSales]
    read_files: list[str] = Field(description="本次查询实际发起过读取的全部明细文件名（含未入选/失败）")
    detail_reads: list[DetailReadInfo]
    attempts: list[AttemptEvent]
    preload_summary: PreloadSummary


class QueryErrorResponse(BaseModel):
    ok: bool = False
    query_id: str
    region: str
    preload_quota: int
    elapsed_ms: float
    error: str
    failed_targets: list[str]
    attempts: list[AttemptEvent]
    detail_reads: list[DetailReadInfo]
    quota_used: int
