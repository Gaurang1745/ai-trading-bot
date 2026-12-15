"""
Standalone Market Data Sync Service CLI entry point.

Usage:
    python market_data_sync.py                 # Run continuous sync daemon
    python market_data_sync.py --once          # Run one bulk quote+index sync and exit
    python market_data_sync.py --eod-cache     # Refresh EOD daily parquet cache and exit
"""

import argparse
import signal
import sys

from src.data.market_data_sync import MarketDataSyncService


def main() -> None:
    parser = argparse.ArgumentParser(description="Shared Market Data Sync Service (Dhan -> SQLite WAL)")
    parser.add_argument(
        "--config",
        default="config/config.yaml",
        help="Path to base config YAML (default: config/config.yaml)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=20.0,
        help="Quote poll interval in seconds during NSE market hours (default: 20)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8770,
        help="Localhost HTTP backfill & health port (default: 8770)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single bulk quote sync and exit",
    )
    parser.add_argument(
        "--eod-cache",
        action="store_true",
        help="Refresh EOD daily parquet cache + prune old 1m bars and exit",
    )
    args = parser.parse_args()

    svc = MarketDataSyncService(
        config_path=args.config,
        poll_interval_sec=args.interval,
        http_port=args.port,
    )

    def _shutdown(sig, frame):
        svc.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    svc.boot()

    if args.eod_cache:
        svc.refresh_eod_daily_cache()
        svc.stop()
        return

    if args.once:
        svc.stop()
        return

    try:
        svc.run_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        svc.stop()


if __name__ == "__main__":
    main()
