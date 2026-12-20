"""Unified CLI entry point for District.in ticket monitoring & reservation."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from src.config import load_config
from src.district_bot import run_booking_loop, run_login_flow
from src.logging_utils import setup_logging
from src.notifier import build_seat_locked_payload, close_shared_http_client, send_all_notifications, send_ntfy


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="district-ticket-bot",
        description="Low-latency District.in ticket monitoring & single-seat anti-parallelogram reservation tool.",
    )
    parser.add_argument(
        "--mode",
        choices=("prod", "demo"),
        default="demo",
        help="Execution mode: 'prod' (Dune 3 IMAX 2D Dec 27 @ 1:05 PM) or 'demo' (live Dec 14-20 show). Default: demo.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional explicit path to a JSON config file (overrides --mode default config).",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Open District.in in persistent Firefox profile (./ff_profile) for manual OTP login and persistence check.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover showtime and select the optimal seat visually, stopping BEFORE clicking Proceed/checkout.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll attempt instead of looping continuously.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Firefox in headless mode (not allowed with --login).",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Exit immediately after locking seat and sending ntfy notification instead of holding Firefox open.",
    )
    parser.add_argument(
        "--ntfy-topic",
        default=None,
        help="Override ntfy.sh topic name at runtime.",
    )
    parser.add_argument(
        "--test-ntfy",
        action="store_true",
        help="Send a sample urgent SEAT LOCKED ntfy.sh notification to verify Android MacroDroid alarm, then exit.",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Optional path to save detailed logs (defaults to ./logs/bot_<mode>.log).",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    headless_override = True if (args.headless and not args.login) else None
    cfg = load_config(
        args.config,
        mode=args.mode,
        headless_override=headless_override,
        ntfy_topic_override=args.ntfy_topic,
    )

    log_path = args.log_file or f"./logs/bot_{cfg.mode}.log"
    logger = setup_logging(cfg.resolve_path(log_path), level=logging.INFO)
    logger.info(
        "Initialized mode=%s | movie=%s | theatre_req=%s | format=%s | date=%s | time=%s",
        cfg.mode,
        cfg.target.movie_names[0],
        cfg.target.theatre_required_all,
        cfg.target.format_strict,
        cfg.target.target_date,
        cfg.target.preferred_time,
    )

    try:
        if args.test_ntfy:
            payload = build_seat_locked_payload(
                cfg.notifications,
                movie=cfg.target.movie_names[0],
                theatre="PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                showtime=cfg.target.preferred_time,
                seat_label="G15 (TEST ALARM)",
                tier_label="ELITE",
                date_label=f"{cfg.target.target_date} {cfg.target.target_month_hint or ''}".strip(),
                format_label=cfg.target.format_strict or "",
                checkout_url=cfg.target.direct_movie_url or cfg.browser.base_url,
            )
            results = await send_all_notifications(
                cfg.notifications,
                payload,
                alert_type="TEST_ALARM",
                ntfy_sender=send_ntfy,
            )
            ok = results.get("ntfy", False)
            print(f"Test ntfy alert {'delivered' if ok else 'FAILED'} -> {payload.url}")
            for ch, ch_ok in results.items():
                if ch != "ntfy":
                    print(f"  Backup channel {ch}: {'delivered' if ch_ok else 'FAILED'}")
            return 0 if ok else 1

        if args.login:
            ok = await run_login_flow(cfg)
            return 0 if ok else 1

        result = await run_booking_loop(
            cfg,
            dry_run=args.dry_run,
            once=args.once,
            wait_on_lock=not args.no_wait,
        )
        logger.info("Run finished: success=%s | reason=%s", result.success, result.reason)
        if result.success:
            print(
                f"\n[SUCCESS] {result.reason}\n"
                f"  Movie:    {result.movie} ({result.format_label})\n"
                f"  Theatre:  {result.theatre}\n"
                f"  Slot:     {result.date_label} {result.showtime}\n"
                f"  Seat:     {result.seat_label} [{result.tier_label or 'STANDARD'}]\n"
                f"  URL:      {result.checkout_url}\n"
                f"  Shot:     {result.screenshot_path}"
            )
            return 0

        print(f"\n[STOPPED] {result.reason}")
        return 1
    finally:
        await close_shared_http_client()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
