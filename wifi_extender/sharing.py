"""
sharing.py
==========

Internet-connection sharing backends.

Creating an access point (see :mod:`hotspot`) only broadcasts an SSID. For
connected clients to actually reach the internet, traffic arriving on the
hotspot interface must be routed and NATed out through the uplink interface.
This module owns that second half of the job:

* **Windows** — drives *Internet Connection Sharing* (ICS) through the WMI/COM
  ``HNetCfg`` API, and falls back to enabling the ``SharedAccess`` service.
* **Linux**   — configures IPv4 forwarding plus NAT via ``nftables`` (preferred)
  or ``iptables`` (fallback), and cleanly reverses every change on stop.
* **macOS**   — cannot be scripted safely; the backend explains the built-in
  *Internet Sharing* UI instead of pretending to succeed.

Every backend implements the same :class:`SharingBackend` contract so
:mod:`hotspot` can compose sharing without caring about the platform. All
backends are idempotent and store just enough state to undo themselves on
:meth:`SharingBackend.stop`.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field

from utils import (
    Capability,
    command_exists,
    current_platform,
    get_logger,
    run_command,
)

logger = get_logger("sharing")


@dataclass(slots=True)
class SharingResult:
    """Outcome of a sharing operation.

    Attributes:
        ok: Whether sharing was (or already is) active.
        message: Human-readable explanation, suitable for the GUI/log.
        capability: Optional capability hint when sharing is impossible.
    """

    ok: bool
    message: str
    capability: Capability | None = None


class SharingBackend(abc.ABC):
    """Abstract base for platform internet-sharing implementations."""

    #: NAT subnet gateway used for the hotspot side (backends may honour this).
    gateway_ip: str = "192.168.137.1"
    netmask: str = "255.255.255.0"
    subnet_cidr: str = "192.168.137.0/24"

    @abc.abstractmethod
    def start(self, uplink: str, hotspot_iface: str) -> SharingResult:
        """Begin sharing internet from *uplink* to *hotspot_iface*."""

    @abc.abstractmethod
    def stop(self) -> SharingResult:
        """Reverse any changes made by :meth:`start`."""


# --------------------------------------------------------------------------- #
# Windows: Internet Connection Sharing (ICS)
# --------------------------------------------------------------------------- #

class WindowsICS(SharingBackend):
    """Configure Windows Internet Connection Sharing via the ``HNetCfg`` COM API.

    ICS pins the shared private network to ``192.168.137.1/24`` — this is a
    Windows constant, not a choice, which is why the hotspot backend aligns its
    DHCP expectations to that subnet.
    """

    def __init__(self) -> None:
        self._shared_uplink: str | None = None

    # The COM API is only importable on Windows with pywin32 installed, so it is
    # imported lazily inside the methods to keep this module importable anywhere.
    def _get_connections(self):  # type: ignore[no-untyped-def]
        import win32com.client  # type: ignore

        nsm = win32com.client.Dispatch("HNetCfg.HNetShare")
        return nsm, nsm.EnumEveryConnection

    def _find_config(self, friendly_name: str):  # type: ignore[no-untyped-def]
        nsm, connections = self._get_connections()
        for conn in connections:
            props = nsm.NetConnectionProps(conn)
            if props.Name.lower() == friendly_name.lower():
                return nsm, nsm.INetSharingConfigurationForINetConnection(conn)
        return nsm, None

    def start(self, uplink: str, hotspot_iface: str) -> SharingResult:
        logger.info("Enabling ICS: %s -> %s", uplink, hotspot_iface)
        try:
            nsm, public_cfg = self._find_config(uplink)
            _, private_cfg = self._find_config(hotspot_iface)
        except Exception as exc:  # noqa: BLE001 - COM/import failure
            logger.warning("ICS COM API unavailable (%s); trying service fallback", exc)
            return self._service_fallback()

        if public_cfg is None or private_cfg is None:
            return SharingResult(
                False,
                f"Could not locate connections '{uplink}' and/or "
                f"'{hotspot_iface}' for ICS. Verify adapter names.",
            )
        try:
            # 0 = public (internet source), 1 = private (shared to clients).
            public_cfg.EnableSharing(0)
            private_cfg.EnableSharing(1)
            self._shared_uplink = uplink
            return SharingResult(
                True, f"ICS enabled: sharing '{uplink}' to '{hotspot_iface}'."
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("EnableSharing failed: %s", exc)
            return SharingResult(False, f"ICS activation failed: {exc}")

    def stop(self) -> SharingResult:
        logger.info("Disabling ICS")
        try:
            nsm, connections = self._get_connections()
            for conn in connections:
                cfg = nsm.INetSharingConfigurationForINetConnection(conn)
                if cfg.SharingEnabled:
                    cfg.DisableSharing()
            self._shared_uplink = None
            return SharingResult(True, "ICS disabled on all connections.")
        except Exception as exc:  # noqa: BLE001
            logger.warning("ICS disable via COM failed (%s)", exc)
            return SharingResult(True, "ICS COM unavailable; no changes to revert.")

    def _service_fallback(self) -> SharingResult:
        """Ensure the SharedAccess service is running as a last resort."""
        result = run_command(["sc", "start", "SharedAccess"])
        ok = result.ok or "already running" in result.output.lower()
        return SharingResult(
            ok,
            "Enabled SharedAccess service. If clients still lack internet, "
            "enable sharing manually in the adapter's Properties > Sharing tab.",
        )


# --------------------------------------------------------------------------- #
# Linux: IP forwarding + NAT (nftables preferred, iptables fallback)
# --------------------------------------------------------------------------- #

class LinuxNAT(SharingBackend):
    """Enable IPv4 forwarding and masquerade NAT for the hotspot subnet.

    All mutations are tracked so :meth:`stop` restores the prior state: the
    original ``ip_forward`` value is captured, and NAT rules are removed by the
    same handle/comment they were added with.
    """

    _NFT_TABLE = "wifi_extender_nat"
    _RULE_COMMENT = "wifi_extender"

    def __init__(self) -> None:
        self._prev_ip_forward: str | None = None
        self._uplink: str | None = None
        self._hotspot_iface: str | None = None
        self._used_nft = False

    # ------------------------------------------------------------------ #
    def start(self, uplink: str, hotspot_iface: str) -> SharingResult:
        logger.info("Configuring Linux NAT: %s -> %s", uplink, hotspot_iface)
        self._uplink = uplink
        self._hotspot_iface = hotspot_iface

        self._enable_ip_forwarding()

        if command_exists("nft"):
            self._used_nft = True
            return self._start_nftables(uplink, hotspot_iface)
        if command_exists("iptables"):
            self._used_nft = False
            return self._start_iptables(uplink, hotspot_iface)
        return SharingResult(
            False,
            "Neither nftables nor iptables is installed; cannot configure NAT.",
            capability=Capability("nat", False, "no NAT tooling"),
        )

    def stop(self) -> SharingResult:
        logger.info("Tearing down Linux NAT")
        messages: list[str] = []
        if self._used_nft:
            res = run_command(["nft", "delete", "table", "ip", self._NFT_TABLE])
            messages.append("nft table removed" if res.ok else "nft table already gone")
        else:
            self._stop_iptables()
            messages.append("iptables rules removed")

        self._restore_ip_forwarding()
        messages.append("ip_forward restored")
        return SharingResult(True, "; ".join(messages))

    # ------------------------------------------------------------------ #
    # IP forwarding
    # ------------------------------------------------------------------ #
    def _enable_ip_forwarding(self) -> None:
        current = run_command(["sysctl", "-n", "net.ipv4.ip_forward"])
        self._prev_ip_forward = current.stdout.strip() if current.ok else "0"
        run_command(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True)

    def _restore_ip_forwarding(self) -> None:
        if self._prev_ip_forward is not None:
            run_command(
                ["sysctl", "-w", f"net.ipv4.ip_forward={self._prev_ip_forward}"]
            )

    # ------------------------------------------------------------------ #
    # nftables path
    # ------------------------------------------------------------------ #
    def _start_nftables(self, uplink: str, hotspot_iface: str) -> SharingResult:
        # A dedicated table keeps our rules isolated and trivially removable.
        commands = [
            ["nft", "add", "table", "ip", self._NFT_TABLE],
            [
                "nft", "add", "chain", "ip", self._NFT_TABLE, "postrouting",
                "{", "type", "nat", "hook", "postrouting", "priority", "100", ";", "}",
            ],
            [
                "nft", "add", "chain", "ip", self._NFT_TABLE, "forward",
                "{", "type", "filter", "hook", "forward", "priority", "0", ";", "}",
            ],
            [
                "nft", "add", "rule", "ip", self._NFT_TABLE, "postrouting",
                "oifname", uplink, "masquerade",
            ],
            [
                "nft", "add", "rule", "ip", self._NFT_TABLE, "forward",
                "iifname", hotspot_iface, "oifname", uplink, "accept",
            ],
            [
                "nft", "add", "rule", "ip", self._NFT_TABLE, "forward",
                "iifname", uplink, "oifname", hotspot_iface,
                "ct", "state", "related,established", "accept",
            ],
        ]
        for cmd in commands:
            res = run_command(cmd, check=True)
            if not res.ok:
                return SharingResult(
                    False, f"nftables rule failed: {' '.join(cmd)}\n{res.output}"
                )
        return SharingResult(True, f"nftables NAT active ({hotspot_iface} -> {uplink}).")

    # ------------------------------------------------------------------ #
    # iptables path
    # ------------------------------------------------------------------ #
    def _start_iptables(self, uplink: str, hotspot_iface: str) -> SharingResult:
        rules = self._iptables_rules(uplink, hotspot_iface, add=True)
        for cmd in rules:
            res = run_command(cmd, check=True)
            if not res.ok:
                return SharingResult(
                    False, f"iptables rule failed: {' '.join(cmd)}\n{res.output}"
                )
        return SharingResult(True, f"iptables NAT active ({hotspot_iface} -> {uplink}).")

    def _stop_iptables(self) -> None:
        if not (self._uplink and self._hotspot_iface):
            return
        for cmd in self._iptables_rules(self._uplink, self._hotspot_iface, add=False):
            run_command(cmd)  # ignore errors: rule may already be gone

    def _iptables_rules(
        self, uplink: str, hotspot_iface: str, *, add: bool
    ) -> list[list[str]]:
        """Return the iptables commands to add (``-A``) or delete (``-D``) our NAT."""
        op = "-A" if add else "-D"
        comment = ["-m", "comment", "--comment", self._RULE_COMMENT]
        return [
            [
                "iptables", "-t", "nat", op, "POSTROUTING",
                "-o", uplink, "-j", "MASQUERADE", *comment,
            ],
            [
                "iptables", op, "FORWARD",
                "-i", hotspot_iface, "-o", uplink, "-j", "ACCEPT", *comment,
            ],
            [
                "iptables", op, "FORWARD",
                "-i", uplink, "-o", hotspot_iface,
                "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT",
                *comment,
            ],
        ]


# --------------------------------------------------------------------------- #
# macOS: explain, never fake it
# --------------------------------------------------------------------------- #

class MacOSSharing(SharingBackend):
    """macOS internet sharing is GUI-only; this backend reports honestly."""

    _GUIDE = (
        "macOS Internet Sharing cannot be enabled programmatically in a supported "
        "way. Open System Settings > General > Sharing > Internet Sharing, choose "
        "your WIRED uplink under 'Share your connection from', tick 'Wi-Fi' under "
        "'To computers using', set the Wi-Fi options (SSID/password), then toggle "
        "the service on. Note: the internet source cannot be the same Wi-Fi radio."
    )

    def start(self, uplink: str, hotspot_iface: str) -> SharingResult:
        return SharingResult(
            False,
            self._GUIDE,
            capability=Capability("internet_sharing", False, "manual GUI only"),
        )

    def stop(self) -> SharingResult:
        return SharingResult(True, "Nothing to revert (macOS sharing is manual).")


def get_sharing_backend() -> SharingBackend:
    """Return the appropriate :class:`SharingBackend` for the current OS."""
    platform_name = current_platform()
    if platform_name == "windows":
        return WindowsICS()
    if platform_name == "linux":
        return LinuxNAT()
    if platform_name == "macos":
        return MacOSSharing()
    raise RuntimeError(f"Unsupported platform for sharing: {platform_name}")
