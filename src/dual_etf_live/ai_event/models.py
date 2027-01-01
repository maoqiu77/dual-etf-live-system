"""Clocks and records shared by ingestion, decision and replay."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json


def utcstamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timestamp must include timezone')
    return value.astimezone(timezone.utc)


class Record:
    def to_dict(self):
        return json.loads(json.dumps(asdict(self), default=lambda v: utcstamp(v).isoformat(), allow_nan=False))


@dataclass(frozen=True)
class RawEvent(Record):
    source: str
    origin: str
    tier: str
    external_id: str
    title: str
    url: str
    published_at: datetime | None
    received_at: datetime
    excerpt: str = ''
    symbols: tuple[str, ...] = ()
    updated_at: datetime | None = None
    version: str = ''
    ingest_kind: str = ''


@dataclass(frozen=True)
class EventCluster(Record):
    id: str
    first_seen: datetime
    headline: str
    kind: str
    subjects: tuple[str, ...]
    score: int
    state: str
    evidence: tuple[RawEvent, ...]
    revision_key: str = ''
    parent_id: str | None = None
    first_published_at: datetime | None = None
    version: int = 0


@dataclass(frozen=True)
class LatencyMetrics(Record):
    ingest_ms: int | None = None
    verification_ms: int | None = None
    analysis_ms: int | None = None
    end_to_end_ms: int | None = None
    backlog: bool = False


@dataclass(frozen=True)
class VerificationBundle(Record):
    evidence: tuple[dict, ...]
    confidence: float
    verified: bool
    reason: str


@dataclass(frozen=True)
class ImpactPath(Record):
    chain: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class AssetOpportunity(Record):
    underlying: str
    direction: str
    strength: float
    confidence: float
    hold_days: int
    rationale: str


@dataclass(frozen=True)
class EventAnalysis(Record):
    summary: str
    stance: str
    confidence: float
    paths: tuple[ImpactPath, ...]
    assets: tuple[AssetOpportunity, ...]
    risks: tuple[str, ...]
    model: str
    pricing_hypothesis: str = ''


@dataclass(frozen=True)
class PricedInAssessment(Record):
    status: str
    score: float | None = None
    divergence: bool = False
    move_pct: float | None = None
    move_atr: float | None = None
    delay_minutes: float | None = None


@dataclass(frozen=True)
class MacroFilterResult(Record):
    regime: str
    directions: tuple[str, ...] = ()
    penalty: float = 0.
    max_days: int = 1


@dataclass(frozen=True)
class TechnicalSnapshot(Record):
    vwap: float
    ema9: float
    ema21: float
    rsi2: float
    rsi14: float
    atr14: float
    atr14_pct: float
    rvol: float | None
    vwap_distance_pct: float
    support: float
    resistance: float
    spread_bps: float
    timing: str


@dataclass(frozen=True)
class LeveragedEtfSpec(Record):
    underlying: str
    reference: str
    ticker: str
    leverage: int


@dataclass(frozen=True)
class TradePlan(Record):
    event_id: str
    created_at: datetime
    action: str = 'WATCH'
    reason: str = ''
    underlying: str = ''
    ticker: str = ''
    direction: str = 'WATCH'
    leverage: int = 0
    qty: int = 0
    entry: float = 0.
    target: float = 0.
    stop: float = 0.
    stop_limit: float = 0.
    rr: float = 0.
    entry_deadline: datetime | None = None
    exit_deadline: datetime | None = None
    priced_in: PricedInAssessment | None = None
    entry_timing: str = ''
    underlying_entry: float = 0.
    underlying_target: float = 0.
    underlying_stop: float = 0.
    etf_tp_pct: float = 0.
    etf_sl_pct: float = 0.
    stop_order_type: str = 'STOP_LIMIT'
    rr_minimum: float | None = None
    rr_spread_bps: float | None = None
    rr_buffer_pct: float | None = None


@dataclass(frozen=True)
class PositionRecord(Record):
    event_id: str
    mode: str
    ticker: str
    underlying: str
    state: str
    qty: int
    entry: float
    opened_at: datetime
    exit_deadline: datetime
    target: float
    stop: float
    stop_limit: float
    closed_at: datetime | None = None
    pnl: float | None = None


@dataclass(frozen=True)
class OrderRecord(Record):
    event_id: str
    role: str
    status: str
    at: datetime
    quantity: int


@dataclass(frozen=True)
class TradeReviewRecord(Record):
    event_id: str
    mode: str
    ticker: str
    exit_reason: str
    closed_at: datetime
    pnl: float
    exit_price: float
    hold_hours: float


@dataclass(frozen=True)
class BacktestSummary(Record):
    dataset: str
    results: tuple[dict, ...]
    ablation: tuple[dict, ...]
