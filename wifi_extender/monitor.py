"""
monitor.py
==========

Background network monitoring for the WiFi Extender.

The :class:`NetworkMonitor` runs on its own daemon thread and periodically
samples:

* **Throughput** — per-second upload/download rate for a chosen interface
  (derived from cumulative byte counters via :mod:`psutil`).
* **Internet availability** — a lightweight ping to a configurable host.
* **Uplink signal strength** — the associated Wi-Fi RSSI percentage.
* **Connected clients** — delegated to the active hotspot backend.

Results are pushed to a single callback as an immutable :class:`MonitorSample`
so the GUI can update charts/tables without touching monitoring internals. The
monitor is fully thread-safe and stops cleanly.
"""

from __future__ import annotations

import platform
import socket
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque

import psutil

from hotspot import ConnectedClient, HotspotController
from network import NetworkManager
from utils import get_logger, run_command

logger = get_logger("monitor")


@dataclass(slots=True)
class MonitorSample:
    """One monitoring tick's worth of data.

    Attributes:
        timestamp: Unix time of the sample.
        upload_bps: Upload rate in **bytes per second** since the last sample.
        download_bps: Download rate in bytes per second since the last sample.
        total_sent: Cumulative bytes sent on the monitored interface.
        total_recv: Cumulative bytes received on the monitored interface.
        internet_up: Whether the ping probe reached the internet.
        latency_ms: Round-trip latency in milliseconds (``-1`` if unreachable).
        signal: Uplink Wi-Fi signal strength percentage (0-100).
        clients: Currently associated hotspot clients.
    """

    timestamp: float
    upload_bps: float = 0.0
    download_bps: float = 0.0
    total_sent: int = 0
    total_recv: int = 0
    internet_up: bool = False
    latency_ms: float = -1.0
    signal: int = 0
    clients: list[ConnectedClient] = field(default_factory=list)

    @property
    def upload_mbps(self) -> float:
        """Upload rate in megabits per second."""
        return self.upload_bps * 8 / 1_000_000

    @property
    def download_mbps(self) -> float:
        """Download rate in megabits per second."""
        return self.download_bps * 8 / 1_000_000


class NetworkMonitor:
    """Threaded sampler that emits :class:`MonitorSample` objects on an interval.

    Args:
        controller: The active :class:`hotspot.HotspotController`, used to fetch
            connected clients. May be ``None`` for standalone monitoring.
        network_manager: Provides Wi-Fi signal readings.
        callback: Invoked with each :class:`MonitorSample`. Called from the
            monitor thread, so GUI callbacks must marshal to the UI thread.
        interval: Seconds between samples.
        ping_host: Host used for the internet-availability probe.
        history: Number of recent samples to retain for the bandwidth graph.
    """

    def __init__(
        self,
        controller: HotspotController | None,
        network_manager: NetworkManager,
        callback: Callable[[MonitorSample], None],
        *,
        interval: float = 1.0,
        ping_host: str = "8.8.8.8",
        history: int = 120,
    ) -> None:
        self._controller = controller
        self._nm = network_manager
        self._callback = callback
        self._interval = max(0.5, interval)
        self._ping_host = ping_host

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

        self._monitored_iface: str | None = None
        self._prev_sent = 0
        self._prev_recv = 0
        self._prev_time = 0.0

        #: Rolling history of samples for charting (thread-safe via the lock).
        self.samples: Deque[MonitorSample] = deque(maxlen=history)

        # Ping is comparatively slow; run it less often than throughput sampling.
        self._ping_every = max(1, int(3.0 / self._interval))
        self._tick = 0
        self._last_internet_up = False
        self._last_latency = -1.0

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def set_interface(self, iface: str | None) -> None:
        """Set which interface's byte counters drive throughput calculation."""
        with self._lock:
            self._monitored_iface = iface
            self._prev_sent = 0
            self._prev_recv = 0
            self._prev_time = 0.0

    def start(self) -> None:
        """Start the background monitoring thread (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="NetMonitor", daemon=True
        )
        self._thread.start()
        logger.info("Network monitor started (interval=%.1fs)", self._interval)

    def stop(self) -> None:
        """Signal the monitoring thread to stop and wait briefly for it."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)
        logger.info("Network monitor stopped")

    def set_ping_host(self, host: str) -> None:
        """Update the internet-availability probe target."""
        with self._lock:
            self._ping_host = host

    # ------------------------------------------------------------------ #
    # Worker loop
    # ------------------------------------------------------------------ #
    def _run(self) -> None:
        while not self._stop_event.is_set():
            start = time.monotonic()
            try:
                sample = self._collect()
                with self._lock:
                    self.samples.append(sample)
                self._callback(sample)
            except Exception as exc:  # noqa: BLE001 - monitoring must never die
                logger.debug("monitor tick failed: %s", exc)
            # Sleep the remainder of the interval, accounting for work time.
            elapsed = time.monotonic() - start
            self._stop_event.wait(max(0.0, self._interval - elapsed))

    def _collect(self) -> MonitorSample:
        now = time.time()
        sent, recv = self._read_counters()

        upload_bps = download_bps = 0.0
        if self._prev_time:
            dt = now - self._prev_time
            if dt > 0:
                upload_bps = max(0.0, (sent - self._prev_sent) / dt)
                download_bps = max(0.0, (recv - self._prev_recv) / dt)
        self._prev_sent, self._prev_recv, self._prev_time = sent, recv, now

        self._tick += 1
        if self._tick % self._ping_every == 0:
            self._last_internet_up, self._last_latency = self._ping()

        signal = 0
        try:
            report_conn = self._nm.current_wifi_connection(
                self._nm.list_adapters()
            )
            signal = report_conn.signal
        except Exception:  # noqa: BLE001
            pass

        clients: list[ConnectedClient] = []
        if self._controller and self._controller.active:
            try:
                clients = self._controller.connected_clients()
            except Exception as exc:  # noqa: BLE001
                logger.debug("client enumeration failed: %s", exc)

        return MonitorSample(
            timestamp=now,
            upload_bps=upload_bps,
            download_bps=download_bps,
            total_sent=sent,
            total_recv=recv,
            internet_up=self._last_internet_up,
            latency_ms=self._last_latency,
            signal=signal,
            clients=clients,
        )

    def _read_counters(self) -> tuple[int, int]:
        """Return (bytes_sent, bytes_recv) for the monitored interface or total."""
        with self._lock:
            iface = self._monitored_iface
        try:
            if iface:
                per_nic = psutil.net_io_counters(pernic=True)
                if iface in per_nic:
                    io = per_nic[iface]
                    return io.bytes_sent, io.bytes_recv
            total = psutil.net_io_counters()
            return total.bytes_sent, total.bytes_recv
        except Exception:  # noqa: BLE001
            return self._prev_sent, self._prev_recv

    # ------------------------------------------------------------------ #
    # Ping probe
    # ------------------------------------------------------------------ #
    def _ping(self) -> tuple[bool, float]:
        """Ping the configured host, returning (reachable, latency_ms).

        Uses the system ``ping`` binary for accurate latency, with a fast TCP
        connect fallback if ``ping`` is restricted (common in locked-down envs).
        """
        with self._lock:
            host = self._ping_host

        system = platform.system()
        count_flag = "-n" if system == "Windows" else "-c"
        timeout_flag = "-w" if system == "Windows" else "-W"
        # Windows -w is milliseconds; Unix -W is seconds.
        timeout_val = "1500" if system == "Windows" else "1"

        result = run_command(
            ["ping", count_flag, "1", timeout_flag, timeout_val, host], timeout=5
        )
        if result.ok:
            latency = self._parse_latency(result.stdout)
            return True, latency
        # Fallback: a raw TCP connect to a well-known port proves connectivity.
        return self._tcp_probe(host), -1.0

    @staticmethod
    def _parse_latency(output: str) -> float:
        """Extract a round-trip time in ms from ``ping`` output (best effort)."""
        import re

        # Matches "time=12.3 ms", "time=12ms", "time<1ms".
        m = re.search(r"time[=<]\s*([\d.]+)\s*ms", output)
        if m:
            return float(m.group(1))
        return -1.0

    @staticmethod
    def _tcp_probe(host: str, port: int = 53, timeout: float = 1.5) -> bool:
        """Return ``True`` if a TCP connection to *host:port* succeeds."""
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            # Retry against a guaranteed-open web port before giving up.
            try:
                with socket.create_connection(("1.1.1.1", 80), timeout=timeout):
                    return True
            except OSError:
                return False
