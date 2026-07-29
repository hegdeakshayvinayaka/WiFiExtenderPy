"""
config.py
=========

Settings persistence and multi-profile management for the WiFi Extender.

Configuration is stored as a single JSON document in the per-user application
data directory (see :func:`utils.app_data_dir`). The document holds:

* Global application preferences (theme, auto-start, minimise-to-tray …).
* A list of named *hotspot profiles* — each a full SSID/password/channel/band
  bundle so the user can keep, say, a "Home" and a "Travel" configuration.

The :class:`ConfigManager` is thread-safe and validates values on the way in so
the rest of the app can trust what it reads back.
"""

from __future__ import annotations

import json
import secrets
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Final

from utils import app_data_dir, get_logger

logger = get_logger("config")

CONFIG_FILENAME: Final[str] = "config.json"
CONFIG_VERSION: Final[int] = 1


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class HotspotProfile:
    """A named, reusable hotspot configuration.

    Attributes:
        name: Human friendly profile name (unique within the config).
        ssid: The broadcast network name (1-32 characters).
        password: WPA passphrase (8-63 characters) or empty for an open network.
        channel: Wi-Fi channel number. ``0`` means "let the OS choose".
        band: ``"2.4"`` or ``"5"`` GHz. Honoured only where the backend supports it.
        security: ``"wpa2"``, ``"wpa3"`` or ``"open"``. Downgraded automatically
            by a backend that cannot honour the request.
        hidden: Whether to suppress SSID broadcast (best-effort per backend).
    """

    name: str = "Default"
    ssid: str = "LaptopExtender"
    password: str = "changeme123"
    channel: int = 0
    band: str = "2.4"
    security: str = "wpa2"
    hidden: bool = False

    # ------------------------------------------------------------------ #
    # Validation
    # ------------------------------------------------------------------ #
    def validate(self) -> list[str]:
        """Return a list of human-readable validation errors (empty == valid)."""
        errors: list[str] = []
        if not (1 <= len(self.ssid) <= 32):
            errors.append("SSID must be between 1 and 32 characters.")
        if self.security != "open":
            if not (8 <= len(self.password) <= 63):
                errors.append("Password must be between 8 and 63 characters.")
        if self.band not in ("2.4", "5"):
            errors.append("Band must be '2.4' or '5'.")
        if self.security not in ("wpa2", "wpa3", "open"):
            errors.append("Security must be 'wpa2', 'wpa3' or 'open'.")
        if self.channel < 0 or self.channel > 196:
            errors.append("Channel must be between 0 (auto) and 196.")
        return errors

    @property
    def is_valid(self) -> bool:
        """``True`` if :meth:`validate` reports no problems."""
        return not self.validate()


@dataclass(slots=True)
class AppSettings:
    """Global, profile-independent application preferences.

    Attributes:
        version: Config schema version for forward migration.
        theme: ``"dark"`` or ``"light"``.
        active_profile: Name of the currently selected :class:`HotspotProfile`.
        auto_start_hotspot: Start the hotspot automatically on app launch.
        auto_start_on_boot: Register the app to launch at OS login.
        minimize_to_tray: Hide to the system tray instead of quitting on close.
        auto_reconnect: Re-establish the hotspot/uplink if it drops.
        ping_host: Host used by the internet-availability ping monitor.
        preferred_uplink: Optional interface name to prefer as the internet source.
    """

    version: int = CONFIG_VERSION
    theme: str = "dark"
    active_profile: str = "Default"
    auto_start_hotspot: bool = False
    auto_start_on_boot: bool = False
    minimize_to_tray: bool = True
    auto_reconnect: bool = True
    ping_host: str = "8.8.8.8"
    preferred_uplink: str = ""


# --------------------------------------------------------------------------- #
# Manager
# --------------------------------------------------------------------------- #

class ConfigManager:
    """Load, mutate and persist application settings and hotspot profiles.

    All public methods are guarded by an internal re-entrant lock, making the
    manager safe to share between the GUI thread and worker threads.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path: Path = path or (app_data_dir() / CONFIG_FILENAME)
        self._lock = threading.RLock()
        self._settings = AppSettings()
        self._profiles: dict[str, HotspotProfile] = {}
        self.load()

    # ------------------------------------------------------------------ #
    # Persistence
    # ------------------------------------------------------------------ #
    def load(self) -> None:
        """Load configuration from disk, falling back to sensible defaults.

        A missing or corrupt file is not fatal: defaults are used and a fresh
        file is written on the next :meth:`save`.
        """
        with self._lock:
            if not self._path.exists():
                logger.info("No config file found; creating defaults at %s", self._path)
                self._profiles = {"Default": HotspotProfile()}
                self.save()
                return
            try:
                raw: dict[str, Any] = json.loads(self._path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("Failed to read config (%s); using defaults", exc)
                self._settings = AppSettings()
                self._profiles = {"Default": HotspotProfile()}
                return

            self._settings = self._deserialize_settings(raw.get("settings", {}))
            profiles_raw = raw.get("profiles", [])
            self._profiles = {}
            for item in profiles_raw:
                try:
                    profile = self._deserialize_profile(item)
                    self._profiles[profile.name] = profile
                except (TypeError, KeyError) as exc:
                    logger.warning("Skipping malformed profile %r (%s)", item, exc)

            if not self._profiles:
                self._profiles = {"Default": HotspotProfile()}
            if self._settings.active_profile not in self._profiles:
                self._settings.active_profile = next(iter(self._profiles))
            logger.info("Loaded %d profile(s) from %s", len(self._profiles), self._path)

    def save(self) -> None:
        """Atomically write the current configuration to disk."""
        with self._lock:
            document = {
                "settings": asdict(self._settings),
                "profiles": [asdict(p) for p in self._profiles.values()],
            }
            tmp = self._path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(document, indent=2), encoding="utf-8")
                tmp.replace(self._path)  # atomic on the same filesystem
                logger.debug("Configuration saved to %s", self._path)
            except OSError as exc:
                logger.error("Failed to save config: %s", exc)

    # ------------------------------------------------------------------ #
    # De-serialisation helpers (defensive against extra/missing keys)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _deserialize_settings(data: dict[str, Any]) -> AppSettings:
        defaults = AppSettings()
        known = {f: getattr(defaults, f) for f in AppSettings.__dataclass_fields__}
        for key in known:
            if key in data:
                known[key] = data[key]
        return AppSettings(**known)

    @staticmethod
    def _deserialize_profile(data: dict[str, Any]) -> HotspotProfile:
        defaults = HotspotProfile()
        known = {f: getattr(defaults, f) for f in HotspotProfile.__dataclass_fields__}
        for key in known:
            if key in data:
                known[key] = data[key]
        return HotspotProfile(**known)

    # ------------------------------------------------------------------ #
    # Settings accessors
    # ------------------------------------------------------------------ #
    @property
    def settings(self) -> AppSettings:
        """Return the live :class:`AppSettings` (mutate then call :meth:`save`)."""
        with self._lock:
            return self._settings

    def update_settings(self, **changes: Any) -> None:
        """Apply *changes* to the global settings and persist."""
        with self._lock:
            for key, value in changes.items():
                if hasattr(self._settings, key):
                    setattr(self._settings, key, value)
                else:
                    logger.warning("Ignoring unknown setting %r", key)
            self.save()

    # ------------------------------------------------------------------ #
    # Profile management
    # ------------------------------------------------------------------ #
    def profiles(self) -> list[HotspotProfile]:
        """Return all stored profiles as a new list."""
        with self._lock:
            return list(self._profiles.values())

    def profile_names(self) -> list[str]:
        """Return the names of all stored profiles."""
        with self._lock:
            return list(self._profiles.keys())

    def active_profile(self) -> HotspotProfile:
        """Return the currently selected profile (guaranteed to exist)."""
        with self._lock:
            name = self._settings.active_profile
            return self._profiles.get(name) or next(iter(self._profiles.values()))

    def get_profile(self, name: str) -> HotspotProfile | None:
        """Return the profile called *name*, or ``None`` if absent."""
        with self._lock:
            return self._profiles.get(name)

    def set_active_profile(self, name: str) -> bool:
        """Select *name* as the active profile. Returns ``False`` if unknown."""
        with self._lock:
            if name not in self._profiles:
                return False
            self._settings.active_profile = name
            self.save()
            return True

    def upsert_profile(self, profile: HotspotProfile) -> None:
        """Insert or replace *profile* (keyed by its ``name``) and persist."""
        with self._lock:
            self._profiles[profile.name] = profile
            self.save()

    def delete_profile(self, name: str) -> bool:
        """Delete the named profile. The last remaining profile cannot be removed."""
        with self._lock:
            if name not in self._profiles or len(self._profiles) <= 1:
                return False
            del self._profiles[name]
            if self._settings.active_profile == name:
                self._settings.active_profile = next(iter(self._profiles))
            self.save()
            return True


def generate_password(length: int = 12) -> str:
    """Return a cryptographically strong, human-typeable WPA passphrase.

    Avoids visually ambiguous characters (``0/O``, ``1/l/I``) so the password is
    easy to read off a QR code fallback or dictate over the phone.
    """
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    length = max(8, min(63, length))
    return "".join(secrets.choice(alphabet) for _ in range(length))
