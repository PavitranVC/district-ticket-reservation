"""CLI entry point for the District.in IMAX Release Pattern Tracker & Predictor."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import logging
import sys

from src.config import load_config
from src.logging_utils import setup_logging
from src.pattern_tracker import (
    IST,
    analyze_booking_velocity,
    format_pattern_summary_markdown,
    load_jsonl_records,
    load_release_events,
    predict_release_window,
    recommend_bot_settings,
    resolve_target_iso_date,
    run_pattern_tracker,
)
from src.seat_timeline import (
    DEFAULT_SEAT_DB,
    DEFAULT_SEAT_REPORT,
    RELAY_DEFAULT_INTERVAL_SECONDS,
    SeatTimelineStore,
    format_seat_timeline_summary,
    generate_timeline_html,
    run_palazzo_seat_sweep,
)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the release pattern tracker."""
    parser = argparse.ArgumentParser(
        prog="track-pattern",
        description="Stealthy PVR Palazzo IMAX 2D release pattern logger and Dec 27 drop-window predictor.",
    )
    parser.add_argument(
        "--config",
        default="config.prod.json",
        help="Path to JSON config file (default: config.prod.json).",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=300.0,
        help="Minimum polling interval in seconds (default: 300 = 5 min).",
    )
    parser.add_argument(
        "--max-interval",
        type=float,
        default=420.0,
        help="Maximum polling interval in seconds (default: 420 = 7 min).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Capture a single snapshot, update logs & summary, and exit.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Firefox in headless mode.",
    )
    parser.add_argument(
        "--notify-on-drop",
        action="store_true",
        help="Send a gentle ntfy notification when a new date or PVR Palazzo IMAX 2D opens.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print current logs/release_pattern_summary.md and Dec 27 prediction without opening Firefox.",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Direct District movie URL override (overrides config target.direct_movie_url).",
    )
    parser.add_argument(
        "--target-date",
        default=None,
        help="Override prediction target date (YYYY-MM-DD, default resolved from config target_date).",
    )
    parser.add_argument(
        "--ntfy-topic",
        default=None,
        help="Override ntfy.sh topic name at runtime.",
    )
    parser.add_argument(
        "--logs-dir",
        default="./logs",
        help="Directory for release_pattern.jsonl, release_events.jsonl, and release_pattern_summary.md.",
    )
    parser.add_argument(
        "--profile-dir",
        default=None,
        help="Optional Firefox persistent profile directory override.",
    )
    parser.add_argument(
        "--log-file",
        default="./logs/pattern_tracker.log",
        help="Log file path (default: ./logs/pattern_tracker.log).",
    )
    parser.add_argument(
        "--track-seats",
        action="store_true",
        help="Enable cold-path read-only Palazzo seat sweeping into SQLite WAL (max 18 fetches/hour).",
    )
    parser.add_argument(
        "--seat-db",
        default=DEFAULT_SEAT_DB,
        help="SQLite WAL path for Palazzo seat timeline storage (default: logs/seat_timeline.db).",
    )
    parser.add_argument(
        "--seat-report",
        nargs="?",
        const=DEFAULT_SEAT_REPORT,
        default=None,
        help="Generate offline interactive HTML timeline report from --seat-db (default: logs/seat_timeline_report.html).",
    )
    parser.add_argument(
        "--seat-alerts",
        action="store_true",
        help="Opt-in silent default-priority encrypted v2 ntfy alert when Palazzo rows H/F/I reopen (30m cooldown/show).",
    )
    parser.add_argument(
        "--alert-date",
        default=None,
        help="Restrict seat/prime-reopen alerts strictly to this show date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--alert-time",
        default=None,
        help="Restrict seat/prime-reopen alerts strictly to this show time (HH:MM or 12h AM/PM, e.g. 13:05).",
    )
    parser.add_argument(
        "--phone-relay",
        action="store_true",
        help="Relay compact E2E-encrypted v2 SEAT_TIMELINE_UPDATE payloads to the paired Android app.",
    )
    parser.add_argument(
        "--relay-interval-seconds",
        type=float,
        default=RELAY_DEFAULT_INTERVAL_SECONDS,
        help="Minimum interval between routine phone timeline relays in seconds (default: 30; min gap floor: 15s).",
    )
    return parser


def _print_summary_only(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, ntfy_topic_override=args.ntfy_topic)
    resolved_logs = cfg.resolve_path(args.logs_dir)
    pattern_log_path = resolved_logs / "release_pattern.jsonl"
    events_log_path = resolved_logs / "release_events.jsonl"
    summary_md_path = resolved_logs / "release_pattern_summary.md"

    target_iso = args.target_date or resolve_target_iso_date(cfg.target, datetime.now(IST).date())
    snapshots = load_jsonl_records(pattern_log_path)
    latest_snap = snapshots[-1] if snapshots else None
    events = load_release_events(events_log_path)
    prediction = predict_release_window(events, target_date=target_iso)
    velocity_stats = analyze_booking_velocity(snapshots)
    recommendations = recommend_bot_settings(prediction, velocity_stats)

    if summary_md_path.exists():
        print(summary_md_path.read_text(encoding="utf-8").rstrip())
        norm_cfg = recommendations["normal_hours"]
        drop_cfg = recommendations["drop_window"]
        print(
            f"\nPrediction ({target_iso}): {prediction['message']}\n"
            f"Demand Tier: {velocity_stats['demand_tier']} | "
            f"Palazzo IMAX: {velocity_stats['latest_palazzo_available']}/{velocity_stats['latest_palazzo_total']} | "
            f"Chennai IMAX: {velocity_stats['latest_imax_available']}/{velocity_stats['latest_imax_total']}\n"
            f"Recommended Settings: normal jitterMin={norm_cfg['jitterMin']}s/jitterMax={norm_cfg['jitterMax']}s | "
            f"drop window ({drop_cfg['window_ist']}) jitterMin={drop_cfg['jitterMin']}s/jitterMax={drop_cfg['jitterMax']}s | "
            f"timeWindowMinutes={recommendations['timeWindowMinutes']} | "
            f"autoRebookOnExpire={str(recommendations['autoRebookOnExpire']).lower()}"
        )
    else:
        rendered = format_pattern_summary_markdown(
            latest_snap,
            events,
            prediction,
            velocity_stats=velocity_stats,
            recommendations=recommendations,
        )
        print(rendered.rstrip())
    return 0


def _generate_seat_report_only(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, ntfy_topic_override=args.ntfy_topic)
    db_path = cfg.resolve_path(args.seat_db)
    report_path = cfg.resolve_path(args.seat_report)
    out = generate_timeline_html(db_path, report_path)
    with SeatTimelineStore(db_path) as store:
        summary = format_seat_timeline_summary(store)
    print(f"{summary}\n\n[OK] Offline seat timeline report written to: {out}")
    return 0


async def _async_main(args: argparse.Namespace) -> int:
    if args.summary:
        return _print_summary_only(args)

    if args.seat_report is not None and not args.track_seats:
        return _generate_seat_report_only(args)

    if args.min_interval <= 0 or args.max_interval < args.min_interval:
        raise ValueError("Intervals must satisfy 0 < --min-interval <= --max-interval.")
    if args.relay_interval_seconds <= 0:
        raise ValueError("--relay-interval-seconds must be > 0.")

    headless_override = True if args.headless else None
    cfg = load_config(
        args.config,
        headless_override=headless_override,
        ntfy_topic_override=args.ntfy_topic,
    )
    if args.url is not None:
        cleaned_url = args.url.strip()
        if not cleaned_url:
            raise ValueError("--url cannot be empty.")
        cfg.target.direct_movie_url = cleaned_url

    setup_logging(cfg.resolve_path(args.log_file), level=logging.INFO)

    if args.track_seats:
        seat_res = await run_palazzo_seat_sweep(
            cfg,
            db_path=args.seat_db,
            report_path=args.seat_report,
            once=args.once,
            seat_alerts=args.seat_alerts,
            phone_relay=args.phone_relay,
            alert_show_date=args.alert_date,
            alert_show_time=args.alert_time,
            relay_interval_seconds=args.relay_interval_seconds,
            profile_dir_override=args.profile_dir,
        )
        if seat_res.success:
            print(
                f"\n[OK] {seat_res.reason}\n"
                f"  Status:          {seat_res.status}\n"
                f"  Shows Scanned:   {seat_res.shows_scanned}/{seat_res.shows_discovered}\n"
                f"  Seat Fetches:    {seat_res.fetch_count}\n"
                f"  Alerts Sent:     {seat_res.alerts_sent}\n"
                f"  Relays Sent:     {seat_res.relays_sent}\n"
                f"  Seat DB:         {seat_res.db_path}"
                + (f"\n  HTML Report:     {seat_res.report_path}" if seat_res.report_path else "")
            )
            return 0
        print(f"\n[STOPPED] {seat_res.reason}")
        return 1

    result = await run_pattern_tracker(
        cfg,
        min_interval_seconds=args.min_interval,
        max_interval_seconds=args.max_interval,
        once=args.once,
        notify_on_drop=args.notify_on_drop,
        target_date=args.target_date,
        logs_dir=args.logs_dir,
        profile_dir_override=args.profile_dir,
    )

    if result.success and result.latest_snapshot:
        snap = result.latest_snapshot
        pred_msg = (result.prediction or {}).get("message", "")
        vel = result.velocity_stats or {}
        recs = result.recommendations or {}
        norm_cfg = recs.get("normal_hours") or {}
        drop_cfg = recs.get("drop_window") or {}
        print(
            f"\n[OK] {result.reason}\n"
            f"  Movie:           {snap.get('movie_title')}\n"
            f"  URL:             {snap.get('movie_url')}\n"
            f"  Observed (IST):  {snap.get('local_date')} {snap.get('local_time_hhmm')}\n"
            f"  Open Dates ({len(snap.get('open_dates') or [])}): {', '.join(snap.get('open_dates') or [])}\n"
            f"  Total Theatres:  {snap.get('total_theatres')}\n"
            f"  IMAX 2D Open:    {snap.get('imax_2d_open')} ({snap.get('imax_available_count')}/{snap.get('imax_total_count')} slots | {', '.join(snap.get('imax_2d_theatres') or []) or 'None'})\n"
            f"  Palazzo IMAX 2D: {snap.get('palazzo_imax_open')} ({snap.get('palazzo_available_count')}/{snap.get('palazzo_total_count')} slots)\n"
            f"  Demand Tier:     {vel.get('demand_tier', 'LOW')}\n"
            f"  New Events:      {result.events_detected}\n"
            f"  Prediction:      {pred_msg}\n"
            f"  Recommended:     normal jitter={norm_cfg.get('jitterMin')}-{norm_cfg.get('jitterMax')}s | "
            f"drop jitter={drop_cfg.get('jitterMin')}-{drop_cfg.get('jitterMax')}s | "
            f"timeWindowMinutes={recs.get('timeWindowMinutes')} | autoRebookOnExpire={recs.get('autoRebookOnExpire')}\n"
            f"  Summary Report:  {result.summary_path}"
        )
        return 0

    print(f"\n[STOPPED] {result.reason}")
    return 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        print("\nPattern tracker interrupted by user.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
