"""
network.py
==========

Cross-platform network *discovery* and *capability detection*.

This module answers questions like:

* Which OS are we on?
* What Wi-Fi and Ethernet adapters exist, and which are up?
* Are we connected to an uplink Wi-Fi network right now?
* Does this machine's OS/driver combination support a hosted network / mobile
  hotspot / Internet sharing at all?

It performs **detection only** — it never mutates system state. The actual
hotspot creation and NAT/ICS configuration live in :mod:`hotspot` and
:mod:`sharing`. Keeping detection separate lets the GUI present an honest,
read-only capability report before the user commits to anything.
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass, field
from enum import Enum
from typing import Final

import psutil

from utils import (
    Capability,
    command_exists,
    current_platform,
    get_logger,
    is_admin,
    run_command,
)

logger = get_logger("network")


class AdapterType(str, Enum):
    """Coarse classification of a network interface."""

    WIFI = "wifi"
    ETHERNET = "ethernet"
    VIRTUAL = "virtual"
    LOOPBACK = "loopback"
    OTHER = "other"


@dataclass(slots=True)
class Adapter:
    """A single network interface and its salient runtime attributes.

    Attributes:
        name: OS interface name (e.g. ``wlan0``, ``Wi-Fi``, ``en0``).
        type: Classified :class:`AdapterType`.
        is_up: Whether the interface is administratively/operationally up.
        mac: Hardware address, if known.
        ipv4: First IPv4 address bound to the interface, if any.
        description: Friendly adapter description / driver name where available.
    """

    name: str
    type: AdapterType
    is_up: bool = False
    mac: str = ""
    ipv4: str = ""
    description: str = ""

    @property
    def is_wifi(self) -> bool:
        return self.type is AdapterType.WIFI

    @property
    def is_ethernet(self) -> bool:
        return self.type is AdapterType.ETHERNET


@dataclass(slots=True)
class WifiConnection:
    """Describes the currently associated uplink Wi-Fi network, if any.

    Attributes:
        connected: Whether the Wi-Fi interface is associated with an AP.
        ssid: The SSID of the associated network.
        signal: Signal strength as a percentage 0-100 (best effort).
        interface: The Wi-Fi interface carrying the connection.
    """

    connected: bool = False
    ssid: str = ""
    signal: int = 0
    interface: str = ""


@dataclass(slots=True)
class SystemReport:
    """Aggregated snapshot returned by :meth:`NetworkManager.build_report`.

    This is the single object the GUI renders on start-up to tell the user what
    their machine can and cannot do.
    """

    platform: str
    is_admin: bool
    adapters: list[Adapter] = field(default_factory=list)
    wifi_connection: WifiConnection = field(default_factory=WifiConnection)
    capabilities: list[Capability] = field(default_factory=list)

    @property
    def wifi_adapters(self) -> list[Adapter]:
        return [a for a in self.adapters if a.is_wifi]

    @property
    def ethernet_adapters(self) -> list[Adapter]:
        return [a for a in self.adapters if a.is_ethernet]

    def capability(self, name: str) -> Capability | None:
        """Return the named capability, or ``None`` if it was not probed."""
        return next((c for c in self.capabilities if c.name == name), None)


# Interface name fragments that hint at adapter type when the OS is vague.
_WIFI_HINTS: Final[tuple[str, ...]] = ("wlan", "wi-fi", "wifi", "wlp", "wlx", "ath", "en1")
_ETH_HINTS: Final[tuple[str, ...]] = ("eth", "en0", "eno", "enp", "ethernet", "lan")
_VIRTUAL_HINTS: Final[tuple[str, ...]] = (
    "veth", "docker", "vmnet", "vbox", "virtual", "loopback", "tun", "tap", "hyper-v",
    "bridge", "utun", "awdl", "llw", "bluetooth",
)


class NetworkManager:
    """Read-only cross-platform network discovery facade.

    Instantiate once and call :meth:`build_report` (cheap enough to call on a
    timer). Individual probes are also public so the monitor can poll just the
    Wi-Fi signal without re-scanning everything.
    """

    def __init__(self) -> None:
        self.platform = current_platform()

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def build_report(self) -> SystemReport:
        """Return a full :class:`SystemReport` describing the current machine."""
        report = SystemReport(platform=self.platform, is_admin=is_admin())
        report.adapters = self.list_adapters()
        report.wifi_connection = self.current_wifi_connection(report.wifi_adapters)
        report.capabilities = self.detect_capabilities(report)
        return report

    # ------------------------------------------------------------------ #
    # Adapter enumeration
    # ------------------------------------------------------------------ #
    def list_adapters(self) -> list[Adapter]:
        """Enumerate all network interfaces via :mod:`psutil`, then classify them.

        ``psutil`` gives us a portable base (addresses + up/down + MAC). We then
        refine the Wi-Fi/Ethernet classification per platform because psutil
        alone cannot always tell a wireless NIC from a wired one.
        """
        adapters: list[Adapter] = []
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()

        wifi_names = self._platform_wifi_interface_names()

        for name, addr_list in addrs.items():
            mac = ""
            ipv4 = ""
            for addr in addr_list:
                if addr.family == psutil.AF_LINK:  # type: ignore[attr-defined]
                    mac = addr.address or ""
                elif addr.family == socket.AF_INET:
                    if not addr.address.startswith("127."):
                        ipv4 = addr.address

            is_up = stats[name].isup if name in stats else False
            adapter_type = self._classify(name, wifi_names)
            adapters.append(
                Adapter(
                    name=name,
                    type=adapter_type,
                    is_up=is_up,
                    mac=mac,
                    ipv4=ipv4,
                    description=name,
                )
            )

        logger.debug("Discovered %d adapters", len(adapters))
        return adapters

    def _classify(self, name: str, wifi_names: set[str]) -> AdapterType:
        """Classify an interface by name heuristics plus platform hints."""
        lower = name.lower()
        if name in wifi_names or any(h in lower for h in _WIFI_HINTS):
            # Guard against 'en0' matching an ethernet hint on macOS: wifi_names
            # from the OS query takes precedence and is checked first above.
            if any(h in lower for h in _VIRTUAL_HINTS) and name not in wifi_names:
                return AdapterType.VIRTUAL
            return AdapterType.WIFI
        if lower.startswith("lo") or "loopback" in lower:
            return AdapterType.LOOPBACK
        if any(h in lower for h in _VIRTUAL_HINTS):
            return AdapterType.VIRTUAL
        if any(h in lower for h in _ETH_HINTS):
            return AdapterType.ETHERNET
        return AdapterType.OTHER

    def _platform_wifi_interface_names(self) -> set[str]:
        """Ask the OS which interfaces are genuinely wireless (authoritative)."""
        if self.platform == "windows":
            return self._windows_wifi_names()
        if self.platform == "linux":
            return self._linux_wifi_names()
        if self.platform == "macos":
            return self._macos_wifi_names()
        return set()

    # ------------------------------------------------------------------ #
    # Wi-Fi connection state
    # ------------------------------------------------------------------ #
    def current_wifi_connection(self, wifi_adapters: list[Adapter]) -> WifiConnection:
        """Return the active uplink Wi-Fi connection across platforms."""
        try:
            if self.platform == "windows":
                return self._windows_wifi_connection()
            if self.platform == "linux":
                return self._linux_wifi_connection()
            if self.platform == "macos":
                return self._macos_wifi_connection(wifi_adapters)
        except Exception as exc:  # noqa: BLE001 - detection must never crash
            logger.debug("wifi connection probe failed: %s", exc)
        return WifiConnection()

    # ------------------------------------------------------------------ #
    # Windows probes
    # ------------------------------------------------------------------ #
    def _windows_wifi_names(self) -> set[str]:
        result = run_command(["netsh", "wlan", "show", "interfaces"])
        names: set[str] = set()
        for line in result.stdout.splitlines():
            m = re.match(r"\s*Name\s*:\s*(.+)", line)
            if m:
                names.add(m.group(1).strip())
        return names

    def _windows_wifi_connection(self) -> WifiConnection:
        result = run_command(["netsh", "wlan", "show", "interfaces"])
        if not result.ok:
            return WifiConnection()
        conn = WifiConnection()
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("Name") and ":" in line:
                conn.interface = line.split(":", 1)[1].strip()
            elif line.startswith("SSID") and not line.startswith("BSSID"):
                ssid = line.split(":", 1)[1].strip()
                if ssid:
                    conn.ssid = ssid
            elif line.startswith("State"):
                conn.connected = "connected" in line.lower()
            elif line.startswith("Signal"):
                m = re.search(r"(\d+)\s*%", line)
                if m:
                    conn.signal = int(m.group(1))
        conn.connected = conn.connected and bool(conn.ssid)
        return conn

    # ------------------------------------------------------------------ #
    # Linux probes
    # ------------------------------------------------------------------ #
    def _linux_wifi_names(self) -> set[str]:
        names: set[str] = set()
        # Prefer `iw` which authoritatively lists wireless PHYs/interfaces.
        if command_exists("iw"):
            result = run_command(["iw", "dev"])
            for m in re.finditer(r"Interface\s+(\S+)", result.stdout):
                names.add(m.group(1))
        if not names and command_exists("nmcli"):
            result = run_command(
                ["nmcli", "-t", "-f", "DEVICE,TYPE", "device", "status"]
            )
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wifi":
                    names.add(parts[0])
        return names

    def _linux_wifi_connection(self) -> WifiConnection:
        if command_exists("nmcli"):
            result = run_command(
                ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL,DEVICE", "device", "wifi"]
            )
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 4 and parts[0] == "yes":
                    return WifiConnection(
                        connected=True,
                        ssid=parts[1],
                        signal=int(parts[2]) if parts[2].isdigit() else 0,
                        interface=parts[3],
                    )
        # Fallback: iwgetid
        if command_exists("iwgetid"):
            ssid = run_command(["iwgetid", "-r"]).stdout.strip()
            if ssid:
                return WifiConnection(connected=True, ssid=ssid)
        return WifiConnection()

    # ------------------------------------------------------------------ #
    # macOS probes
    # ------------------------------------------------------------------ #
    def _macos_wifi_names(self) -> set[str]:
        names: set[str] = set()
        result = run_command(["networksetup", "-listallhardwareports"])
        blocks = result.stdout.split("Hardware Port:")
        for block in blocks:
            if "Wi-Fi" in block or "AirPort" in block:
                m = re.search(r"Device:\s*(\S+)", block)
                if m:
                    names.add(m.group(1))
        return names

    def _macos_wifi_connection(self, wifi_adapters: list[Adapter]) -> WifiConnection:
        iface = wifi_adapters[0].name if wifi_adapters else "en0"
        # networksetup gives the SSID reliably across recent macOS versions.
        result = run_command(["networksetup", "-getairportnetwork", iface])
        if result.ok and ":" in result.stdout:
            ssid = result.stdout.split(":", 1)[1].strip()
            if ssid and "not associated" not in ssid.lower():
                return WifiConnection(connected=True, ssid=ssid, interface=iface)
        return WifiConnection(interface=iface)

    # ------------------------------------------------------------------ #
    # Capability detection
    # ------------------------------------------------------------------ #
    def detect_capabilities(self, report: SystemReport) -> list[Capability]:
        """Probe platform-specific hotspot/sharing capabilities.

        Returns a list of :class:`Capability` describing hosted-network support,
        mobile-hotspot support and internet-sharing tooling availability, each
        with a human-readable ``detail`` explaining the verdict.
        """
        if self.platform == "windows":
            return self._windows_capabilities(report)
        if self.platform == "linux":
            return self._linux_capabilities(report)
        if self.platform == "macos":
            return self._macos_capabilities(report)
        return [Capability("hotspot", False, "Unsupported platform")]

    def _windows_capabilities(self, report: SystemReport) -> list[Capability]:
        caps: list[Capability] = []

        # Hosted network (legacy netsh) — driver dependent.
        drivers = run_command(["netsh", "wlan", "show", "drivers"])
        hosted_ok = False
        hosted_detail = "Could not query WLAN drivers."
        if drivers.ok:
            m = re.search(
                r"Hosted network supported\s*:\s*(\w+)", drivers.stdout, re.IGNORECASE
            )
            if m:
                hosted_ok = m.group(1).strip().lower() == "yes"
                hosted_detail = (
                    "Driver reports hosted network supported."
                    if hosted_ok
                    else "Driver reports hosted network NOT supported "
                    "(modern Windows/driver limitation). Mobile Hotspot will be used."
                )
        caps.append(Capability("hosted_network", hosted_ok, hosted_detail))

        # Mobile Hotspot (Windows 10+ WinRT tethering) — assume present on Win10+.
        caps.append(
            Capability(
                "mobile_hotspot",
                True,
                "Windows Mobile Hotspot (Settings > Network > Mobile hotspot) "
                "is the recommended path on Windows 10/11.",
            )
        )

        # ICS availability (SharedAccess service exists on all desktop SKUs).
        caps.append(
            Capability(
                "ics",
                True,
                "Internet Connection Sharing (SharedAccess) service available.",
                extra={"requires_admin": "true"},
            )
        )
        caps.append(
            Capability(
                "hotspot",
                bool(report.wifi_adapters) and (hosted_ok or True),
                "Hotspot possible via Mobile Hotspot"
                + (" or legacy hosted network." if hosted_ok else "."),
            )
        )
        return caps

    def _linux_capabilities(self, report: SystemReport) -> list[Capability]:
        caps: list[Capability] = []
        has_nmcli = command_exists("nmcli")
        has_hostapd = command_exists("hostapd")
        has_dnsmasq = command_exists("dnsmasq")

        caps.append(
            Capability(
                "networkmanager",
                has_nmcli,
                "nmcli present — NetworkManager AP hotspot supported."
                if has_nmcli
                else "nmcli not found; install NetworkManager for the easy path.",
            )
        )
        caps.append(
            Capability(
                "hostapd",
                has_hostapd,
                "hostapd present — manual AP path available."
                if has_hostapd
                else "hostapd not found (apt/dnf install hostapd).",
            )
        )
        caps.append(
            Capability(
                "dnsmasq",
                has_dnsmasq,
                "dnsmasq present — DHCP/DNS for clients available."
                if has_dnsmasq
                else "dnsmasq not found; NetworkManager can still provide DHCP.",
            )
        )

        # AP mode support via `iw list` (look for "AP" in supported interface modes).
        ap_mode = False
        ap_detail = "Could not determine AP mode support."
        if command_exists("iw"):
            listing = run_command(["iw", "list"])
            if listing.ok:
                # The 'Supported interface modes' block contains a '* AP' line.
                ap_mode = bool(re.search(r"\*\s*AP\b", listing.stdout))
                ap_detail = (
                    "Wi-Fi driver supports AP (master) mode."
                    if ap_mode
                    else "Wi-Fi driver does NOT advertise AP mode; hotspot may fail."
                )
        caps.append(Capability("ap_mode", ap_mode, ap_detail))

        can_nat = command_exists("iptables") or command_exists("nft")
        caps.append(
            Capability(
                "nat",
                can_nat,
                "iptables/nftables available for NAT."
                if can_nat
                else "Neither iptables nor nft found; NAT sharing unavailable.",
            )
        )

        possible = bool(report.wifi_adapters) and (has_nmcli or has_hostapd)
        caps.append(
            Capability(
                "hotspot",
                possible,
                "Hotspot supported via "
                + ("NetworkManager" if has_nmcli else "hostapd")
                + "."
                if possible
                else "No usable Wi-Fi adapter or AP backend found.",
            )
        )
        return caps

    def _macos_capabilities(self, report: SystemReport) -> list[Capability]:
        caps: list[Capability] = []
        # macOS cannot share Wi-Fi -> Wi-Fi. It can share Ethernet/USB/iPhone -> Wi-Fi.
        has_ethernet = bool(report.ethernet_adapters)
        caps.append(
            Capability(
                "internet_sharing",
                True,
                "macOS Internet Sharing exists but is GUI-only (System Settings > "
                "General > Sharing). It cannot be fully scripted and, critically, "
                "cannot share a Wi-Fi uplink back over the SAME Wi-Fi radio.",
            )
        )
        caps.append(
            Capability(
                "wifi_to_wifi",
                False,
                "Apple does not allow sharing a Wi-Fi internet source over Wi-Fi "
                "using a single adapter. Use an Ethernet/USB/iPhone uplink instead.",
            )
        )
        caps.append(
            Capability(
                "hotspot",
                has_ethernet,
                "Wi-Fi hotspot possible ONLY when the internet source is wired "
                "(Ethernet/USB/Thunderbolt). "
                + ("A wired uplink was detected." if has_ethernet
                   else "No wired uplink detected."),
            )
        )
        return caps


def local_ip_for_route(target: str = "8.8.8.8") -> str:
    """Return the local IP the OS would use to reach *target* (no packets sent).

    Uses a connected UDP socket trick: ``connect`` on a datagram socket only sets
    the default route/source address without generating traffic.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target, 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()
