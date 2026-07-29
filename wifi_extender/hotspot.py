"""
hotspot.py
==========

Platform hotspot (access-point) backends plus the high-level
:class:`HotspotController` that the GUI talks to.

Design
------
Each operating system exposes a wildly different way to bring up a software AP,
so every backend implements one small contract — :class:`HotspotBackend` — with
``start``/``stop``/``status``/``connected_clients``. The controller:

1. Picks the best backend for the OS and the machine's capabilities.
2. Brings up the AP.
3. Delegates NAT/ICS to a :class:`sharing.SharingBackend`.
4. Guarantees clean teardown (even on crash) via :meth:`HotspotController.stop`.

The backends never raise on operational failure; they return a
:class:`HotspotResult` describing what happened and, when relevant, a
:class:`utils.Capability` explaining an OS limitation in plain language.

Windows notes
-------------
Modern Wi-Fi drivers frequently report *"Hosted network supported: No"*, which
breaks the legacy ``netsh wlan start hostednetwork`` path. Windows 10/11 instead
expose the **Mobile Hotspot** via the WinRT
``Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager`` API,
which we drive through ``winrt``/``winsdk`` when available. We try Mobile Hotspot
first and fall back to the hosted network only if it is genuinely supported.
"""

from __future__ import annotations

import abc
import re
import time
from dataclasses import dataclass, field

import psutil

from config import HotspotProfile
from network import Adapter, NetworkManager, SystemReport
from sharing import SharingBackend, SharingResult, get_sharing_backend
from utils import (
    Capability,
    command_exists,
    current_platform,
    get_logger,
    is_admin,
    run_command,
)

logger = get_logger("hotspot")


# --------------------------------------------------------------------------- #
# Shared data models
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class ConnectedClient:
    """A device currently associated with the hotspot.

    Attributes:
        mac: Client hardware address (normalised lower-case, colon separated).
        ip: Leased IPv4 address, if known.
        hostname: Resolved hostname, if known.
    """

    mac: str
    ip: str = ""
    hostname: str = ""


@dataclass(slots=True)
class HotspotResult:
    """Outcome of a hotspot lifecycle operation.

    Attributes:
        ok: Whether the operation succeeded.
        message: Human-readable explanation for the log / GUI.
        backend: Name of the backend that handled the request.
        capability: Optional capability hint (e.g. why something is unsupported).
    """

    ok: bool
    message: str
    backend: str = ""
    capability: Capability | None = None


@dataclass(slots=True)
class HotspotStatus:
    """Live status snapshot of the hotspot."""

    active: bool = False
    ssid: str = ""
    backend: str = ""
    clients: int = 0
    detail: str = ""


# --------------------------------------------------------------------------- #
# Backend contract
# --------------------------------------------------------------------------- #

class HotspotBackend(abc.ABC):
    """Abstract platform hotspot implementation."""

    #: Short identifier used in logs and status.
    name: str = "abstract"

    #: Whether this backend also arranges its own internet sharing. When ``True``
    #: (e.g. Windows Mobile Hotspot, nmcli), the controller skips the separate
    #: :class:`sharing.SharingBackend` step.
    provides_sharing: bool = False

    #: The OS interface name the AP runs on, populated after a successful start.
    ap_interface: str = ""

    @abc.abstractmethod
    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        """Bring up the AP described by *profile*, optionally bound to *uplink*."""

    @abc.abstractmethod
    def stop(self) -> HotspotResult:
        """Tear the AP down and restore any state it changed."""

    @abc.abstractmethod
    def status(self) -> HotspotStatus:
        """Return a live :class:`HotspotStatus`."""

    def connected_clients(self) -> list[ConnectedClient]:
        """Return the list of currently associated clients (best effort)."""
        return []


# --------------------------------------------------------------------------- #
# Client discovery helper (shared by several backends)
# --------------------------------------------------------------------------- #

def _parse_arp_table(subnet_prefix: str | None = None) -> list[ConnectedClient]:
    """Return clients from the system ARP cache, optionally filtered by subnet.

    The ARP table is the most portable way to see who is on our L2 segment. It
    is not perfectly reliable (entries age out), so backends that have a better
    source — nmcli station dumps, ``netsh`` client lists, dnsmasq leases — should
    prefer those and use this only as a fallback.
    """
    clients: list[ConnectedClient] = []
    result = run_command(["arp", "-a"])
    if not result.ok:
        return clients

    # Matches both Windows ("  192.168.137.5   aa-bb-cc-dd-ee-ff  dynamic") and
    # Unix ("? (192.168.137.5) at aa:bb:cc:dd:ee:ff [ether] on wlan0") formats.
    pattern = re.compile(
        r"(?P<ip>\d{1,3}(?:\.\d{1,3}){3}).*?"
        r"(?P<mac>(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2})"
    )
    for line in result.stdout.splitlines():
        match = pattern.search(line)
        if not match:
            continue
        ip = match.group("ip")
        mac = match.group("mac").replace("-", ":").lower()
        if mac in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"):
            continue
        if subnet_prefix and not ip.startswith(subnet_prefix):
            continue
        clients.append(ConnectedClient(mac=mac, ip=ip))
    return clients


# --------------------------------------------------------------------------- #
# Windows — Mobile Hotspot (WinRT) with netsh hosted-network fallback
# --------------------------------------------------------------------------- #

class WindowsMobileHotspot(HotspotBackend):
    """Drive the Windows 10/11 Mobile Hotspot through the WinRT tethering API.

    The tethering manager automatically handles NAT/DHCP for clients, so this
    backend advertises :attr:`provides_sharing` and needs no separate ICS step.
    The SSID/password are configured via the WinRT tethering access-point
    configuration; note the OS ultimately controls the subnet (192.168.137.0/24).
    """

    name = "windows-mobile-hotspot"
    provides_sharing = True

    def __init__(self) -> None:
        self._active = False
        self._ssid = ""

    # -- WinRT plumbing ------------------------------------------------- #
    def _tethering_manager(self):  # type: ignore[no-untyped-def]
        """Return a NetworkOperatorTetheringManager for the internet profile."""
        connectivity, networkoperators = _winrt_modules()
        profile = connectivity.NetworkInformation.get_internet_connection_profile()
        if profile is None:
            raise RuntimeError("No active internet connection profile found.")
        return networkoperators.NetworkOperatorTetheringManager.create_from_connection_profile(
            profile
        )

    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        if not is_admin():
            logger.warning("Mobile Hotspot start attempted without admin rights")
        try:
            _connectivity, networkoperators = _winrt_modules()
            TetheringOperationStatus = networkoperators.TetheringOperationStatus

            manager = self._tethering_manager()

            # Apply SSID/passphrase to the AP configuration.
            ap_config = manager.get_current_access_point_configuration()
            ap_config.ssid = profile.ssid
            if profile.security != "open":
                ap_config.passphrase = profile.password
            _await(manager.configure_access_point_async(ap_config))

            op = _await(manager.start_tethering_async())
            status = op.status
            if status == TetheringOperationStatus.SUCCESS or (
                manager.tethering_operational_state == 1
            ):
                self._active = True
                self._ssid = profile.ssid
                self.ap_interface = "Mobile Hotspot"
                return HotspotResult(
                    True,
                    f"Mobile Hotspot '{profile.ssid}' started "
                    "(NAT/DHCP handled by Windows).",
                    backend=self.name,
                )
            return HotspotResult(
                False,
                f"Mobile Hotspot failed to start (status={status}). "
                "Ensure Wi-Fi is on and you are connected to an uplink network.",
                backend=self.name,
            )
        except Exception as exc:  # noqa: BLE001 - WinRT/import/runtime issues
            logger.info("Mobile Hotspot unavailable (%s)", exc)
            return HotspotResult(
                False,
                f"Windows Mobile Hotspot API unavailable: {exc}",
                backend=self.name,
                capability=Capability("mobile_hotspot", False, str(exc)),
            )

    def stop(self) -> HotspotResult:
        try:
            manager = self._tethering_manager()
            _await(manager.stop_tethering_async())
        except Exception as exc:  # noqa: BLE001
            logger.debug("Mobile Hotspot stop issue (%s)", exc)
        self._active = False
        return HotspotResult(True, "Mobile Hotspot stopped.", backend=self.name)

    def status(self) -> HotspotStatus:
        active = self._active
        try:
            manager = self._tethering_manager()
            active = manager.tethering_operational_state == 1
        except Exception:  # noqa: BLE001
            pass
        clients = self.connected_clients()
        return HotspotStatus(
            active=active,
            ssid=self._ssid,
            backend=self.name,
            clients=len(clients),
            detail="Windows Mobile Hotspot",
        )

    def connected_clients(self) -> list[ConnectedClient]:
        # WinRT exposes a client count; MAC/IP come from the ARP table on 192.168.137.x
        return _parse_arp_table(subnet_prefix="192.168.137.")


class WindowsHostedNetwork(HotspotBackend):
    """Legacy ``netsh wlan`` hosted network — only when the driver supports it."""

    name = "windows-hosted-network"
    provides_sharing = False

    def __init__(self) -> None:
        self._active = False
        self._ssid = ""

    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        if profile.security == "open":
            return HotspotResult(
                False,
                "netsh hosted network requires a WPA2 password (open networks "
                "are not supported by this API).",
                backend=self.name,
            )
        cfg = run_command(
            [
                "netsh", "wlan", "set", "hostednetwork", "mode=allow",
                f"ssid={profile.ssid}", f"key={profile.password}",
            ]
        )
        if not cfg.ok:
            return HotspotResult(
                False, f"Failed to configure hosted network: {cfg.output}",
                backend=self.name,
            )
        start = run_command(["netsh", "wlan", "start", "hostednetwork"])
        if not start.ok:
            return HotspotResult(
                False,
                "Failed to start hosted network. This usually means the Wi-Fi "
                "driver does not support hosted networks on modern Windows. "
                f"Details: {start.output}",
                backend=self.name,
                capability=Capability("hosted_network", False, start.output),
            )
        self._active = True
        self._ssid = profile.ssid
        self.ap_interface = self._hosted_interface_name()
        return HotspotResult(
            True,
            f"Hosted network '{profile.ssid}' started. Enable ICS to share internet.",
            backend=self.name,
        )

    def stop(self) -> HotspotResult:
        run_command(["netsh", "wlan", "stop", "hostednetwork"])
        self._active = False
        return HotspotResult(True, "Hosted network stopped.", backend=self.name)

    def status(self) -> HotspotStatus:
        result = run_command(["netsh", "wlan", "show", "hostednetwork"])
        active = "Status" in result.stdout and "Started" in result.stdout
        clients = 0
        m = re.search(r"Number of clients\s*:\s*(\d+)", result.stdout)
        if m:
            clients = int(m.group(1))
        return HotspotStatus(
            active=active, ssid=self._ssid, backend=self.name,
            clients=clients, detail="Windows hosted network",
        )

    def _hosted_interface_name(self) -> str:
        """Return the friendly name of the virtual hosted-network adapter."""
        result = run_command(["netsh", "wlan", "show", "hostednetwork"])
        m = re.search(r"Interface name\s*:\s*(.+)", result.stdout)
        return m.group(1).strip() if m else "Local Area Connection*"

    def connected_clients(self) -> list[ConnectedClient]:
        return _parse_arp_table(subnet_prefix="192.168.137.")


# --------------------------------------------------------------------------- #
# Linux — NetworkManager (nmcli) preferred, hostapd + dnsmasq fallback
# --------------------------------------------------------------------------- #

class LinuxNMCLIHotspot(HotspotBackend):
    """Create an AP via NetworkManager's built-in hotspot support.

    NetworkManager wires up the AP, an internal DHCP server and shared-mode NAT
    in one step, so this backend also advertises :attr:`provides_sharing`.
    """

    name = "linux-nmcli"
    provides_sharing = True
    _CON_NAME = "wifi-extender-hotspot"

    def __init__(self, wifi_iface: str) -> None:
        self._iface = wifi_iface
        self._active = False
        self._ssid = ""
        self.ap_interface = wifi_iface

    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        band = "bg" if profile.band == "2.4" else "a"
        # Remove a stale connection of the same name first (idempotency).
        run_command(["nmcli", "connection", "delete", self._CON_NAME])

        create = run_command(
            [
                "nmcli", "connection", "add", "type", "wifi",
                "ifname", self._iface, "con-name", self._CON_NAME,
                "autoconnect", "no", "ssid", profile.ssid,
            ],
            check=True,
        )
        if not create.ok:
            return HotspotResult(
                False, f"nmcli could not create the connection: {create.output}",
                backend=self.name,
            )

        settings = [
            ["802-11-wireless.mode", "ap"],
            ["802-11-wireless.band", band],
            ["ipv4.method", "shared"],  # gives DHCP + NAT automatically
        ]
        if profile.channel:
            settings.append(["802-11-wireless.channel", str(profile.channel)])
        if profile.hidden:
            settings.append(["802-11-wireless.hidden", "yes"])
        if profile.security == "open":
            settings.append(["wifi-sec.key-mgmt", "none"])
        else:
            key_mgmt = "sae" if profile.security == "wpa3" else "wpa-psk"
            settings.append(["wifi-sec.key-mgmt", key_mgmt])
            settings.append(["wifi-sec.psk", profile.password])

        for key, value in settings:
            mod = run_command(
                ["nmcli", "connection", "modify", self._CON_NAME, key, value]
            )
            if not mod.ok:
                logger.warning("nmcli modify %s failed: %s", key, mod.output)

        up = run_command(["nmcli", "connection", "up", self._CON_NAME], check=True)
        if not up.ok:
            run_command(["nmcli", "connection", "delete", self._CON_NAME])
            return HotspotResult(
                False,
                "nmcli failed to activate the hotspot. WPA3 (sae) may be "
                f"unsupported by your driver — try WPA2. Details: {up.output}",
                backend=self.name,
            )
        self._active = True
        self._ssid = profile.ssid
        return HotspotResult(
            True, f"NetworkManager hotspot '{profile.ssid}' active on {self._iface}.",
            backend=self.name,
        )

    def stop(self) -> HotspotResult:
        run_command(["nmcli", "connection", "down", self._CON_NAME])
        run_command(["nmcli", "connection", "delete", self._CON_NAME])
        self._active = False
        return HotspotResult(True, "NetworkManager hotspot removed.", backend=self.name)

    def status(self) -> HotspotStatus:
        result = run_command(
            ["nmcli", "-t", "-f", "NAME,DEVICE,STATE", "connection", "show", "--active"]
        )
        active = any(
            line.startswith(self._CON_NAME) for line in result.stdout.splitlines()
        )
        clients = self.connected_clients()
        return HotspotStatus(
            active=active, ssid=self._ssid, backend=self.name,
            clients=len(clients), detail="NetworkManager (nmcli) shared AP",
        )

    def connected_clients(self) -> list[ConnectedClient]:
        # `iw dev <iface> station dump` lists associated MACs authoritatively.
        clients: dict[str, ConnectedClient] = {}
        if command_exists("iw"):
            dump = run_command(["iw", "dev", self._iface, "station", "dump"])
            for m in re.finditer(r"Station\s+([0-9a-fA-F:]{17})", dump.stdout):
                mac = m.group(1).lower()
                clients[mac] = ConnectedClient(mac=mac)
        # Enrich with IPs from ARP.
        for client in _parse_arp_table(subnet_prefix="10.42."):
            if client.mac in clients:
                clients[client.mac].ip = client.ip
            else:
                clients[client.mac] = client
        return list(clients.values())


class LinuxHostapdHotspot(HotspotBackend):
    """Manual AP using ``hostapd`` for the radio and ``dnsmasq`` for DHCP/DNS.

    This is the low-level fallback when NetworkManager is unavailable. It writes
    temporary config files, assigns a static gateway IP to the Wi-Fi interface,
    launches both daemons and reverses everything on stop. NAT is delegated to
    the :class:`sharing.LinuxNAT` backend by the controller.
    """

    name = "linux-hostapd"
    provides_sharing = False
    _GATEWAY = "192.168.137.1"
    _DHCP_RANGE = "192.168.137.10,192.168.137.200,255.255.255.0,24h"

    def __init__(self, wifi_iface: str) -> None:
        self._iface = wifi_iface
        self.ap_interface = wifi_iface
        self._active = False
        self._ssid = ""
        self._hostapd_proc = None
        self._dnsmasq_proc = None
        self._hostapd_conf = "/tmp/wifi_extender_hostapd.conf"
        self._dnsmasq_conf = "/tmp/wifi_extender_dnsmasq.conf"

    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        import subprocess  # local: only Linux path spawns long-lived daemons

        if not command_exists("hostapd"):
            return HotspotResult(
                False, "hostapd is not installed (try: sudo apt install hostapd).",
                backend=self.name,
                capability=Capability("hostapd", False, "not installed"),
            )
        self._write_hostapd_conf(profile)

        # Assign the gateway IP to the Wi-Fi interface.
        run_command(["ip", "addr", "flush", "dev", self._iface])
        run_command(
            ["ip", "addr", "add", f"{self._GATEWAY}/24", "dev", self._iface], check=True
        )
        run_command(["ip", "link", "set", self._iface, "up"], check=True)

        try:
            self._hostapd_proc = subprocess.Popen(  # noqa: S603
                ["hostapd", self._hostapd_conf],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return HotspotResult(False, f"Could not launch hostapd: {exc}",
                                 backend=self.name)
        time.sleep(1.5)  # give hostapd a moment to claim the radio
        if self._hostapd_proc.poll() is not None:
            return HotspotResult(
                False,
                "hostapd exited immediately — the driver likely lacks AP mode "
                "support, or the interface is managed by NetworkManager. Try "
                "`sudo nmcli device set <iface> managed no` first.",
                backend=self.name,
            )

        # Start dnsmasq for DHCP/DNS if available (otherwise clients need static IPs).
        if command_exists("dnsmasq"):
            self._write_dnsmasq_conf()
            try:
                self._dnsmasq_proc = subprocess.Popen(  # noqa: S603
                    ["dnsmasq", "-C", self._dnsmasq_conf, "-d"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                logger.warning("dnsmasq failed to start: %s", exc)

        self._active = True
        self._ssid = profile.ssid
        return HotspotResult(
            True, f"hostapd AP '{profile.ssid}' up on {self._iface} "
            f"(gateway {self._GATEWAY}).",
            backend=self.name,
        )

    def stop(self) -> HotspotResult:
        for proc in (self._dnsmasq_proc, self._hostapd_proc):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    proc.kill()
        self._dnsmasq_proc = None
        self._hostapd_proc = None
        # Release the static IP so the interface can rejoin normal networks.
        run_command(["ip", "addr", "flush", "dev", self._iface])
        self._active = False
        return HotspotResult(True, "hostapd/dnsmasq stopped, interface reset.",
                             backend=self.name)

    def status(self) -> HotspotStatus:
        active = self._hostapd_proc is not None and self._hostapd_proc.poll() is None
        clients = self.connected_clients()
        return HotspotStatus(
            active=active, ssid=self._ssid, backend=self.name,
            clients=len(clients), detail="hostapd + dnsmasq",
        )

    def connected_clients(self) -> list[ConnectedClient]:
        return _parse_arp_table(subnet_prefix="192.168.137.")

    # -- config file writers ------------------------------------------- #
    def _write_hostapd_conf(self, profile: HotspotProfile) -> None:
        channel = profile.channel or (6 if profile.band == "2.4" else 36)
        hw_mode = "g" if profile.band == "2.4" else "a"
        lines = [
            f"interface={self._iface}",
            "driver=nl80211",
            f"ssid={profile.ssid}",
            f"hw_mode={hw_mode}",
            f"channel={channel}",
            "auth_algs=1",
            f"ignore_broadcast_ssid={1 if profile.hidden else 0}",
        ]
        if profile.security != "open":
            lines += [
                "wpa=2",
                f"wpa_passphrase={profile.password}",
                "wpa_key_mgmt=" + ("SAE" if profile.security == "wpa3" else "WPA-PSK"),
                "rsn_pairwise=CCMP",
            ]
            if profile.security == "wpa3":
                lines.append("ieee80211w=2")
        with open(self._hostapd_conf, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def _write_dnsmasq_conf(self) -> None:
        lines = [
            f"interface={self._iface}",
            "bind-interfaces",
            f"dhcp-range={self._DHCP_RANGE}",
            f"dhcp-option=3,{self._GATEWAY}",
            f"dhcp-option=6,{self._GATEWAY},8.8.8.8",
            "server=8.8.8.8",
        ]
        with open(self._dnsmasq_conf, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------------- #
# macOS — cannot script AP creation; report honestly
# --------------------------------------------------------------------------- #

class MacOSHotspot(HotspotBackend):
    """macOS AP creation is not scriptable; explain the built-in path instead."""

    name = "macos-internet-sharing"
    provides_sharing = True  # nothing for the controller to add

    _GUIDE = (
        "macOS does not expose an API to create a Wi-Fi hotspot programmatically. "
        "Use System Settings > General > Sharing > Internet Sharing. Crucially, "
        "the internet source must be WIRED (Ethernet/USB/Thunderbolt or an iPhone "
        "over USB) — a single Wi-Fi radio cannot be both uplink and hotspot."
    )

    def start(self, profile: HotspotProfile, uplink: Adapter | None) -> HotspotResult:
        return HotspotResult(
            False, self._GUIDE, backend=self.name,
            capability=Capability("wifi_to_wifi", False, "Apple restriction"),
        )

    def stop(self) -> HotspotResult:
        return HotspotResult(True, "Nothing to stop (macOS sharing is manual).",
                             backend=self.name)

    def status(self) -> HotspotStatus:
        return HotspotStatus(active=False, backend=self.name, detail="manual only")


# --------------------------------------------------------------------------- #
# High-level controller
# --------------------------------------------------------------------------- #

class HotspotController:
    """Selects a backend, orchestrates start/stop and composes internet sharing.

    This is the single object the GUI drives. It is safe to call
    :meth:`start`/:meth:`stop` repeatedly; teardown is always attempted for both
    the AP and the sharing layer even if one half failed.
    """

    def __init__(self, network_manager: NetworkManager | None = None) -> None:
        self._nm = network_manager or NetworkManager()
        self._platform = current_platform()
        self._backend: HotspotBackend | None = None
        self._sharing: SharingBackend | None = None
        self._active = False
        self._last_profile: HotspotProfile | None = None

    # ------------------------------------------------------------------ #
    @property
    def active(self) -> bool:
        return self._active

    def select_backend(self, report: SystemReport) -> HotspotBackend:
        """Choose the most capable hotspot backend for this machine."""
        if self._platform == "windows":
            hosted = report.capability("hosted_network")
            # Prefer Mobile Hotspot; fall back to hosted network only if supported.
            if hosted and hosted.supported:
                logger.info("Windows: hosted network supported; keeping it as fallback")
            return WindowsMobileHotspot()
        if self._platform == "linux":
            wifi = report.wifi_adapters[0].name if report.wifi_adapters else "wlan0"
            nm_cap = report.capability("networkmanager")
            if nm_cap and nm_cap.supported:
                return LinuxNMCLIHotspot(wifi)
            return LinuxHostapdHotspot(wifi)
        if self._platform == "macos":
            return MacOSHotspot()
        raise RuntimeError(f"Unsupported platform: {self._platform}")

    def _choose_uplink(self, report: SystemReport) -> Adapter | None:
        """Pick the interface that currently provides internet.

        Preference order: an honoured user override, then a connected Wi-Fi
        uplink, then any up Ethernet adapter with an IPv4 address.
        """
        preferred = report.capability  # placeholder to keep type checkers calm
        settings_pref = getattr(self, "_preferred_uplink", "")
        if settings_pref:
            for adapter in report.adapters:
                if adapter.name == settings_pref:
                    return adapter
        if report.wifi_connection.connected:
            for adapter in report.wifi_adapters:
                if adapter.name == report.wifi_connection.interface or adapter.is_up:
                    return adapter
        for adapter in report.ethernet_adapters:
            if adapter.is_up and adapter.ipv4:
                return adapter
        return None

    # ------------------------------------------------------------------ #
    def start(self, profile: HotspotProfile, preferred_uplink: str = "") -> HotspotResult:
        """Start the hotspot for *profile* and enable internet sharing.

        Args:
            profile: The validated :class:`config.HotspotProfile` to broadcast.
            preferred_uplink: Optional interface name to force as the uplink.
        """
        errors = profile.validate()
        if errors:
            return HotspotResult(False, "Invalid profile: " + "; ".join(errors))

        self._preferred_uplink = preferred_uplink  # type: ignore[attr-defined]
        report = self._nm.build_report()

        hotspot_cap = report.capability("hotspot")
        if hotspot_cap and not hotspot_cap.supported:
            return HotspotResult(
                False, hotspot_cap.detail, capability=hotspot_cap,
                backend="none",
            )

        uplink = self._choose_uplink(report)
        if uplink is None and self._platform != "macos":
            logger.warning("No internet uplink detected; hotspot will have no internet")

        self._backend = self.select_backend(report)
        logger.info("Selected hotspot backend: %s", self._backend.name)

        result = self._backend.start(profile, uplink)

        # On Windows, if Mobile Hotspot failed but the driver supports the hosted
        # network, transparently fall back to it.
        if (not result.ok and self._platform == "windows"
                and isinstance(self._backend, WindowsMobileHotspot)):
            hosted_cap = report.capability("hosted_network")
            if hosted_cap and hosted_cap.supported:
                logger.info("Falling back to Windows hosted network")
                self._backend = WindowsHostedNetwork()
                result = self._backend.start(profile, uplink)

        if not result.ok:
            return result

        # Compose internet sharing when the backend does not handle it itself.
        if not self._backend.provides_sharing and uplink is not None:
            self._sharing = get_sharing_backend()
            ap_iface = self._backend.ap_interface or uplink.name
            share = self._sharing.start(uplink.name, ap_iface)
            if not share.ok:
                logger.warning("Sharing not fully configured: %s", share.message)
                result = HotspotResult(
                    True,
                    f"{result.message} NOTE: internet sharing needs attention: "
                    f"{share.message}",
                    backend=result.backend,
                )
            else:
                result = HotspotResult(
                    True, f"{result.message} {share.message}", backend=result.backend
                )

        self._active = True
        self._last_profile = profile
        return result

    def stop(self) -> HotspotResult:
        """Stop sharing and the hotspot, always attempting both."""
        messages: list[str] = []
        if self._sharing is not None:
            share_stop = self._sharing.stop()
            messages.append(share_stop.message)
            self._sharing = None
        if self._backend is not None:
            backend_stop = self._backend.stop()
            messages.append(backend_stop.message)
        self._active = False
        return HotspotResult(True, " | ".join(messages) or "Hotspot stopped.")

    def status(self) -> HotspotStatus:
        """Return the current hotspot status (inactive if never started)."""
        if self._backend is None:
            return HotspotStatus(active=False, detail="not started")
        return self._backend.status()

    def connected_clients(self) -> list[ConnectedClient]:
        """Return currently associated clients, enriched with hostnames."""
        if self._backend is None:
            return []
        clients = self._backend.connected_clients()
        _resolve_hostnames(clients)
        return clients


def _resolve_hostnames(clients: list[ConnectedClient]) -> None:
    """Best-effort reverse-DNS to fill in client hostnames (in place)."""
    import socket

    for client in clients:
        if client.ip and not client.hostname:
            try:
                client.hostname = socket.gethostbyaddr(client.ip)[0]
            except (socket.herror, socket.gaierror, OSError):
                client.hostname = ""


def _winrt_modules():  # type: ignore[no-untyped-def]
    """Import the WinRT Connectivity/NetworkOperators modules, whichever exists.

    Two Python projections of the Windows Runtime exist in the wild:

    * ``winsdk`` — the maintained package for Python 3.8-3.11
      (``winsdk.windows.networking.*``).
    * ``winrt``  — the newer split PyWinRT projection for Python 3.12+
      (``winrt.windows.networking.*``).

    This helper returns ``(connectivity_module, networkoperators_module)`` from
    whichever projection is installed, raising :class:`ImportError` if neither
    is — which the caller turns into a graceful fallback to the hosted network.
    """
    for root in ("winsdk", "winrt"):
        try:
            connectivity = __import__(
                f"{root}.windows.networking.connectivity",
                fromlist=["NetworkInformation"],
            )
            networkoperators = __import__(
                f"{root}.windows.networking.networkoperators",
                fromlist=["NetworkOperatorTetheringManager"],
            )
            return connectivity, networkoperators
        except ImportError:
            continue
    raise ImportError(
        "Neither 'winsdk' nor 'winrt' is installed; Mobile Hotspot API "
        "unavailable. Install 'winsdk' (Python <=3.11) or the "
        "'winrt-Windows.Networking.*' packages (Python 3.12+)."
    )


def _await(async_op):  # type: ignore[no-untyped-def]
    """Block on a WinRT ``IAsyncOperation`` / ``IAsyncAction`` and return its result.

    WinRT projections differ:

    * Some (older ``winrt`` builds) expose a synchronous ``.get()``.
    * ``winsdk`` returns an *awaitable* that must be driven by an asyncio loop.

    Because hotspot start/stop runs on a Qt worker thread that has **no** event
    loop, we cannot use :func:`asyncio.get_event_loop`. Instead we create a fresh
    loop for this thread, run the awaitable to completion, then dispose of it.
    """
    # Fast path: a projection that offers a blocking .get().
    getter = getattr(async_op, "get", None)
    if callable(getter):
        try:
            return getter()
        except Exception:  # noqa: BLE001 - fall through to the asyncio path
            pass

    import asyncio

    async def _drive():  # type: ignore[no-untyped-def]
        return await async_op

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(_drive())
    finally:
        asyncio.set_event_loop(None)
        loop.close()
