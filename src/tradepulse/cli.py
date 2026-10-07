"""Command line interface. Offline diagnostics only."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tradepulse.config.loader import config_hash, load_app_config
from tradepulse.config.unresolved import (
    URPImpact,
    raise_on_architecture_blockers,
    summary,
    unresolved,
)
from tradepulse.data.providers.kotak_neo import CAPABILITIES


def cmd_config(args: argparse.Namespace) -> int:
    cfg = load_app_config(Path(args.config_dir))
    print(
        json.dumps(
            {
                "config_hash": config_hash(cfg),
                "tradeable_underlyings": [u.value for u in cfg.strategy.tradeable_underlyings()],
                "all_underlyings": {
                    u.underlying.value: u.enabled.value for u in cfg.strategy.underlyings
                },
                "ema": [cfg.strategy.indicators.ema_fast, cfg.strategy.indicators.ema_slow],
                "atr_period": cfg.strategy.indicators.atr_period.value,
                "arm_window_sec": cfg.strategy.signal.arm_window_sec,
                "sl_buffer_ticks": cfg.strategy.stops.sl_buffer_ticks,
                "wide_candle_threshold": cfg.strategy.trailing.wide_candle_threshold.value,
                "trailing_unit": cfg.strategy.trailing.unit,
                "target_variants": list(cfg.strategy.targets.variants),
                "forced_exit_settled": cfg.strategy.forced_exit.is_settled(),
                "costs_configured": cfg.costs.is_configured(),
                "live_enabled": cfg.data_sources.live_enabled,
            },
            indent=2,
        )
    )
    return 0


def cmd_unresolved(args: argparse.Namespace) -> int:
    entries = unresolved()
    if args.impact:
        entries = tuple(p for p in entries if p.impact.value == args.impact)
    for p in entries:
        marker = "BLOCKER" if p.impact is URPImpact.ARCHITECTURE_BLOCKER else p.impact.value
        struct = " [affects structure]" if p.affects_structure else ""
        print(f"{p.urp_id:<14} {p.name:<42} {marker:<26}{struct}")
        print(f"{'':14} {p.description}")
    print()
    print(f"unresolved: {len(entries)}   registry: {summary()}")
    return 0


def cmd_capabilities(_args: argparse.Namespace) -> int:
    caps_list = [CAPABILITIES]
    for caps in caps_list:
        ok, reason = caps.supports_strategy()
        print(f"provider: {caps.name}")
        print(f"  best resolution        : {caps.best_resolution}")
        print(f"  expired contracts      : {caps.supports_expired_contracts}")
        print(f"  bid/ask                : {caps.supports_bid_ask}")
        print(f"  option chain history   : {caps.supports_option_chain_history}")
        print(f"  max range (days)       : {caps.max_range_days}")
        print(f"  can feed strategy      : {ok}")
        print(f"  reason                 : {reason}")
    return 0


def cmd_blockers(_args: argparse.Namespace) -> int:
    try:
        raise_on_architecture_blockers()
    except RuntimeError as exc:
        print(str(exc))
        return 1
    print("no architecture blockers")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    try:
        cfg = load_app_config(Path(args.config_dir))
        checks.append(("config loads", True, config_hash(cfg)))
        checks.append(
            (
                "optimisation disabled",
                cfg.strategy.optimise is False,
                "meta.optimise=false",
            )
        )
        checks.append(
            (
                "no live connections",
                not cfg.data_sources.live_enabled,
                f"live_enabled={cfg.data_sources.live_enabled}",
            )
        )
        checks.append(
            (
                "costs unconfigured (gross of costs)",
                not cfg.costs.is_configured(),
                "all rates null, URP-15",
            )
        )
    except Exception as exc:
        checks.append(("config loads", False, str(exc)))

    from tradepulse.data.providers.kotak_neo import KotakNeoHistoricalProvider

    try:
        KotakNeoHistoricalProvider().bars("X", "5s", None, None)  # type: ignore[arg-type]
        checks.append(("kotak stub raises", False, "did not raise"))
    except NotImplementedError:
        checks.append(("kotak stub raises", True, "offline by construction"))
    except Exception as exc:
        checks.append(("kotak stub raises", False, repr(exc)))

    ok, reason = CAPABILITIES.supports_strategy()
    checks.append(("kotak can feed strategy", ok, reason))

    width = max(len(c[0]) for c in checks)
    for name, passed, note in checks:
        mark = "PASS" if passed else "NOTE"
        print(f"[{mark}] {name:<{width}}  {note}")
    return 0


def cmd_recorder_schema(_args: argparse.Namespace) -> int:
    from tradepulse.recorder.feed_kotak import MAX_SUBSCRIPTIONS
    from tradepulse.recorder.models import GapKind, TimestampQuality
    from tradepulse.recorder.store import SCHEMA
    from tradepulse.resample.buckets import INTERVAL_SECONDS

    print("raw tick columns (Parquet, source of truth):")
    for name, kind in SCHEMA.items():
        print(f"  {name:<26} {kind}")
    print()
    print("derived intervals:", ", ".join(INTERVAL_SECONDS))
    print("timestamp qualities:", ", ".join(q.value for q in TimestampQuality))
    print("gap kinds:", ", ".join(k.value for k in GapKind))
    print("documented subscription cap:", MAX_SUBSCRIPTIONS)
    return 0


def cmd_verify_data(args: argparse.Namespace) -> int:
    """Audit a recorded trading date: coverage, gaps, and what is missing."""
    import sys as _sys

    from tradepulse.recorder.catalog import RecorderCatalog
    from tradepulse.recorder.store import ParquetTickStore, read_ticks
    from tradepulse.resample.buckets import completeness_ratio, coverage_summary, resample

    db = Path(args.db)
    raw = Path(args.raw)
    date_str = args.date
    if not db.exists() or not raw.exists():
        print(f"nothing to audit: {db} / {raw}", file=_sys.stderr)
        return 1

    catalog = RecorderCatalog.open(db)
    store = ParquetTickStore(raw)
    ticks = read_ticks(raw, date_str)
    if not ticks:
        print(f"no raw ticks recorded for {date_str}")
        catalog.close()
        return 1

    instruments = sorted({t.instrument_key for t in ticks})
    gaps = catalog.conn.execute(
        "SELECT * FROM recorder_gaps WHERE start_ts LIKE ? ORDER BY start_ts", (f"{date_str}%",)
    ).fetchall()

    print(f"trading date     : {date_str}")
    print(f"raw ticks        : {len(ticks)}")
    print(f"instruments      : {len(instruments)}")
    print(f"gaps recorded    : {len(gaps)}")
    for g in gaps:
        dur = g["duration_ms"]
        span = f"{dur / 1000:.1f}s" if dur is not None else "open"
        scope = g["instrument_key"] or "session"
        print(f"  - {g['kind']:<24} {span:>10}  {scope}")
    print()
    for key in instruments:
        per = [t for t in ticks if t.instrument_key == key]
        bars = resample(per, "5s")
        summary = coverage_summary(bars)
        print(
            f"  {key:<44} ticks={len(per):>6}  5s_bars={len(bars):>5}  "
            f"complete={summary['COMPLETE']:>5}  partial={summary['PARTIAL']:>4}  "
            f"ratio={completeness_ratio(bars):.3f}"
        )
    print()
    print("NOTE: gaps are never filled. A low completeness ratio means the")
    print("      recorded day is missing data and cannot be treated as a full session.")
    del store
    catalog.close()
    return 0


def cmd_record_smoke(args: argparse.Namespace) -> int:
    from tradepulse.recorder.smoke_runner import config_from_args, run_sync

    try:
        config = config_from_args(args)
    except (ValueError, RuntimeError) as exc:
        print(f"refusing to run: {exc}")
        return 2
    try:
        report = run_sync(config)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except Exception as exc:  # surface the reason, do not hide it
        print(f"smoke test failed: {type(exc).__name__}: {exc}")
        return 1
    return 0 if report.verified else 3


def cmd_recover(args: argparse.Namespace) -> int:
    from datetime import date as _date

    from tradepulse.recorder.recovery import RecoveryInspector

    inspector = RecoveryInspector(Path(args.db), Path(args.raw))
    try:
        report = inspector.inspect(
            session_id=args.session_id,
            trading_date=_date.fromisoformat(args.date) if args.date else None,
        )
        print(report.render())
        return 0 if report.resume_safe else 4
    finally:
        inspector.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tradepulse", description="Trading research engine")
    parser.add_argument(
        "--config-dir", default="config", help="directory holding the yaml config files"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("config", help="print effective configuration").set_defaults(func=cmd_config)

    p_ur = sub.add_parser("unresolved", help="list unresolved research parameters")
    p_ur.add_argument("--impact", choices=[i.value for i in URPImpact], default=None)
    p_ur.set_defaults(func=cmd_unresolved)

    sub.add_parser("capabilities", help="print provider capabilities").set_defaults(
        func=cmd_capabilities
    )
    sub.add_parser("blockers", help="list unresolved architecture blockers").set_defaults(
        func=cmd_blockers
    )
    sub.add_parser("doctor", help="run offline environment checks").set_defaults(func=cmd_doctor)

    sub.add_parser("recorder-schema", help="print the raw capture schema").set_defaults(
        func=cmd_recorder_schema
    )

    p_smoke = sub.add_parser(
        "record-smoke",
        help="controlled live market-data smoke test (no orders)",
    )
    p_smoke.add_argument(
        "--duration",
        type=int,
        default=300,
        help="seconds to record (default 300)",
    )
    p_smoke.add_argument(
        "--underlying",
        dest="underlyings",
        action="append",
        default=None,
        help="repeatable; default NIFTY and BANKNIFTY index feeds only",
    )
    p_smoke.add_argument(
        "--include-options",
        action="store_true",
        help="also subscribe options; requires --option-underlying, --expiry and --strike",
    )
    p_smoke.add_argument("--option-underlying", action="append", default=[])
    p_smoke.add_argument("--expiry", action="append", default=[], help="YYYY-MM-DD, repeatable")
    p_smoke.add_argument("--strike", action="append", default=[], help="numeric, repeatable")
    p_smoke.add_argument("--db", default="data/recorder.db")
    p_smoke.add_argument("--raw", default="data/raw")
    p_smoke.add_argument("--date", default=None, help="trading date, YYYY-MM-DD")
    p_smoke.add_argument("--session-id", default=None)
    p_smoke.add_argument("--flush-every", type=int, default=200)
    p_smoke.add_argument(
        "--confirm-live-connection",
        action="store_true",
        help="required; acknowledges that this opens a live market-data connection",
    )
    p_smoke.set_defaults(func=cmd_record_smoke)

    p_recov = sub.add_parser("recover", help="inspect recorder state after an abnormal termination")
    p_recov.add_argument("--db", default="data/recorder.db")
    p_recov.add_argument("--raw", default="data/raw")
    p_recov.add_argument("--session-id", default=None)
    p_recov.add_argument("--date", default=None)
    p_recov.set_defaults(func=cmd_recover)

    p_verify = sub.add_parser("verify-data", help="audit a recorded trading date")
    p_verify.add_argument("--db", default="data/recorder.db")
    p_verify.add_argument("--raw", default="data/raw")
    p_verify.add_argument("--date", required=True)
    p_verify.set_defaults(func=cmd_verify_data)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
