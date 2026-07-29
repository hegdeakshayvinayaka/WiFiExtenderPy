"""
main.py
=======

Application entry point for the WiFi Extender.

Responsibilities:

* Configure logging as early as possible so every module logs consistently.
* Load persisted configuration / profiles.
* Print a short capability banner to the console (useful when run headless or
  when the GUI cannot start).
* Launch the PyQt6 GUI event loop.
* Provide a ``--no-gui`` / ``--report`` CLI mode that prints the system
  capability report and exits (handy on servers or for troubleshooting).

Run with::

    python main.py            # launch the GUI
    python main.py --report   # print detection report and exit
"""

from __future__ import annotations

import argparse
import logging
import sys

from config import ConfigManager
from network import NetworkManager
from utils import configure_logging, current_platform, get_logger, is_admin


def _print_report() -> int:
    """Print the read-only system capability report to stdout and return 0."""
    nm = NetworkManager()
    report = nm.build_report()
    print("=" * 66)
    print(f" WiFi Extender — system report ({report.platform})")
    print("=" * 66)
    print(f" Administrator/root : {'yes' if report.is_admin else 'NO'}")
    print("\n Wi-Fi adapters:")
    for adapter in report.wifi_adapters:
        print(f"   - {adapter.name} (up={adapter.is_up}, ip={adapter.ipv4 or '-'})")
    if not report.wifi_adapters:
        print("   (none)")
    print("\n Ethernet adapters:")
    for adapter in report.ethernet_adapters:
        print(f"   - {adapter.name} (up={adapter.is_up}, ip={adapter.ipv4 or '-'})")
    if not report.ethernet_adapters:
        print("   (none)")
    conn = report.wifi_connection
    print("\n Uplink Wi-Fi:",
          f"connected to '{conn.ssid}' ({conn.signal}%)" if conn.connected
          else "not connected")
    print("\n Capabilities:")
    for cap in report.capabilities:
        mark = "OK " if cap.supported else "N/A"
        print(f"   [{mark}] {cap.name}: {cap.detail}")
    print("=" * 66)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, initialise services and launch the requested mode."""
    parser = argparse.ArgumentParser(
        prog="wifi-extender",
        description="Turn this machine into a Wi-Fi extender / repeater.",
    )
    parser.add_argument(
        "--report", action="store_true",
        help="Print the system capability report and exit (no GUI).",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable debug logging.",
    )
    args = parser.parse_args(argv)

    configure_logging(logging.DEBUG if args.verbose else logging.INFO)
    logger = get_logger("main")
    logger.info("Starting WiFi Extender on %s (admin=%s)",
                current_platform(), is_admin())

    if args.report:
        return _print_report()

    config = ConfigManager()

    try:
        # Imported here so --report works even on a machine without PyQt6.
        from gui import run_gui
    except ImportError as exc:
        logger.error("PyQt6 (and friends) are required for the GUI: %s", exc)
        print("The GUI needs PyQt6/pyqtgraph. Install with:\n"
              "  pip install -r requirements.txt\n"
              "Meanwhile, 'python main.py --report' works without them.",
              file=sys.stderr)
        return 2

    return run_gui(config)


if __name__ == "__main__":
    raise SystemExit(main())
