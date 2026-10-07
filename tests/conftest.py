"""Shared test fixtures. Entirely offline: no SDK, no network, no credentials."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from tradepulse.config.loader import load_default
from tradepulse.config.schema import AppConfig, RegimeConfig
from tradepulse.data.providers.synthetic import make_bar
from tradepulse.domain.candles import Bar
from tradepulse.domain.clock import MARKET_TZ, market_open_ts
from tradepulse.domain.enums import ExpiryKind, Interval, OptionType, Underlying
from tradepulse.recorder.atm import ChainSnapshot, OptionChainEntry
from tradepulse.recorder.catalog import RecorderCatalog
from tradepulse.recorder.identity import index_identity, option_identity
from tradepulse.recorder.models import DepthRow, FeedLevel, FeedMessage
from tradepulse.recorder.recorder import Recorder
from tradepulse.recorder.store import ParquetTickStore

UTC = UTC
TRADING_DATE = date(2026, 1, 5)
EXPIRY_0DTE = TRADING_DATE
EXPIRY_1DTE = TRADING_DATE + timedelta(days=1)
SESSION = "sess-test"

NIFTY_TOKEN_IDX = "idx-nifty"
BN_TOKEN_IDX = "idx-banknifty"


def ist(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=MARKET_TZ).astimezone(UTC)


def t0(offset_seconds: float = 0.0) -> datetime:
    return ist(2026, 1, 5, 9, 15, 0) + timedelta(seconds=offset_seconds)


# --------------------------------------------------------------------------
# Strategy / indicator fixtures (Checkpoint 1)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def engine_t0() -> datetime:
    return market_open_ts("2026-01-05")


@pytest.fixture(scope="session")
def app_config() -> AppConfig:
    return load_default()


@pytest.fixture(scope="session")
def config(app_config: AppConfig) -> AppConfig:
    return app_config


@pytest.fixture
def trending_regime_config() -> RegimeConfig:
    """Thresholds settled, so the classifier can actually return TRENDING/CHOPPY."""
    from tradepulse.config.schema import Param

    return RegimeConfig(
        min_separation=Param.configurable(0.5, "URP-03"),
        min_abs_slope=Param.configurable(0.1, "URP-04"),
        max_crosses=Param.configurable(6, "URP-05"),
        chop_window_bars=Param.configurable(20, "URP-06"),
        gate="hard",
    )


def ts_at(t: datetime, index: int, step_seconds: int = 5) -> datetime:
    return t + timedelta(seconds=step_seconds * index)


def bar(
    t: datetime,
    index: int,
    *,
    underlying: Underlying = Underlying.BANKNIFTY,
    open_: float,
    high: float,
    low: float,
    close: float,
    interval: Interval = Interval.SECONDS_5,
    instrument: str | None = None,
    step_seconds: int | None = None,
) -> Bar:
    step = (
        step_seconds if step_seconds is not None else (5 if interval is Interval.SECONDS_5 else 300)
    )
    return make_bar(
        ts=ts_at(t, index, step),
        underlying=underlying,
        interval=interval,
        instrument=instrument,
        open_=open_,
        high=high,
        low=low,
        close=close,
    )


# --------------------------------------------------------------------------
# Recorder fixtures (Checkpoint 2)
# --------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "recorder.db"


@pytest.fixture
def catalog(db_path: Path) -> Iterator[RecorderCatalog]:
    c = RecorderCatalog.open(db_path)
    yield c
    c.close()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ParquetTickStore]:
    s = ParquetTickStore(tmp_path / "raw", flush_every=10)
    yield s
    s.close()


@pytest.fixture
def recorder(catalog: RecorderCatalog, store: ParquetTickStore, tmp_path: Path) -> Recorder:
    catalog.start_session(
        SESSION, TRADING_DATE, t0(), ["NIFTY", "BANKNIFTY"], "{}", str(tmp_path / "raw")
    )
    return Recorder(
        session_id=SESSION,
        trading_date=TRADING_DATE,
        catalog=catalog,
        store=store,
        store_root=str(tmp_path / "raw"),
    )


@pytest.fixture
def nifty_index():
    return index_identity(Underlying.NIFTY, "nse_cm", NIFTY_TOKEN_IDX, "NIFTY 50")


@pytest.fixture
def banknifty_index():
    return index_identity(Underlying.BANKNIFTY, "nse_cm", BN_TOKEN_IDX, "NIFTY BANK")


def make_option(
    strike: float,
    otype: OptionType,
    expiry: date = EXPIRY_0DTE,
    underlying: Underlying = Underlying.BANKNIFTY,
    expiry_kind: ExpiryKind = ExpiryKind.WEEKLY,
):
    return option_identity(
        underlying=underlying,
        exchange_segment="nse_fo",
        instrument_token=f"bn-{expiry:%Y%m%d}-{strike:.0f}-{otype.value}",
        trading_symbol=f"BANKNIFTY{strike:.0f}{otype.value}",
        strike=strike,
        option_type=otype,
        expiry=expiry,
        expiry_kind=expiry_kind,
        tick_size=0.05,
        lot_size=15,
        precision=2,
    )


def depth_tick_msg(
    receive: datetime,
    segment: str,
    token: str,
    ltp: float,
    *,
    bid: float | None = None,
    ask: float | None = None,
    exchange_ts: datetime | None = None,
    volume: float | None = None,
    symbol: str | None = None,
    raw: dict | None = None,
) -> FeedMessage:
    rows: list[DepthRow] = []
    if bid is not None:
        rows.append(DepthRow(price=bid, quantity=100.0, orders=3, side="buy"))
    if ask is not None:
        rows.append(DepthRow(price=ask, quantity=80.0, orders=2, side="sell"))
    return FeedMessage(
        message_type="SFeedScrip",
        level=FeedLevel.DEPTH,
        receive_ts=receive,
        exchange_segment=segment,
        instrument_token=token,
        trading_symbol=symbol,
        last_traded_price=ltp,
        last_trade_time=exchange_ts,
        volume_traded_today=volume,
        depth_rows=tuple(rows),
        raw_payload=raw,
    )


def index_tick_msg(
    receive: datetime,
    token: str,
    ltp: float,
    *,
    exchange_ts: datetime | None = None,
    symbol: str | None = "NIFTY 50",
) -> FeedMessage:
    return FeedMessage(
        message_type="SFeedIndex",
        level=FeedLevel.INDEX,
        receive_ts=receive,
        exchange_segment="nse_cm",
        instrument_token=token,
        trading_symbol=symbol,
        last_traded_price=ltp,
        last_trade_time=exchange_ts,
        raw_payload={"name": "Nifty 50", "last_traded_price": ltp},
    )


def status_msg(receive: datetime, code: int, text: str = "Market open") -> FeedMessage:
    return FeedMessage(
        message_type="SFeedMarketStatus",
        level=FeedLevel.STATUS,
        receive_ts=receive,
        exchange_segment="nse_cm",
        status_code=code,
        raw_payload={"status_code": code, "status": text},
    )


def chain(
    atm: float,
    *,
    expiry: date = EXPIRY_0DTE,
    taken_at: datetime | None = None,
    step: float = 100.0,
    count: int = 5,
    moneyness: str | None = None,
) -> ChainSnapshot:
    entries: list[OptionChainEntry] = []
    for i in range(-count, count + 1):
        strike = atm + i * step
        label = (
            moneyness
            if moneyness is not None
            else ("ATM" if i == 0 else ("ITM" if i < 0 else "OTM"))
        )
        for otype in (OptionType.CE, OptionType.PE):
            entries.append(
                OptionChainEntry(
                    exchange_segment="nse_fo",
                    instrument_token=f"bn-{expiry:%Y%m%d}-{strike:.0f}-{otype.value}",
                    trading_symbol=f"BANKNIFTY{strike:.0f}{otype.value}",
                    strike=strike,
                    option_type=otype,
                    moneyness=label,
                    last_traded_price=100.0 + abs(i) * 5,
                )
            )
    return ChainSnapshot(
        underlying=Underlying.BANKNIFTY,
        expiry=expiry,
        taken_at=taken_at or t0(30),
        entries=tuple(entries),
    )
