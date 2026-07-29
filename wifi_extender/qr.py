"""
qr.py
=====

Wi-Fi credential QR-code generation.

Phones can join a network by scanning a QR code encoded in the standard Wi-Fi
join format::

    WIFI:T:<auth>;S:<ssid>;P:<password>;H:<hidden>;;

This module turns a :class:`config.HotspotProfile` into that payload and renders
it as a :class:`PIL.Image.Image` (for saving to ``assets/`` or embedding as a
Qt pixmap). Special characters in the SSID/password are escaped per the spec.

Only :mod:`qrcode` (which depends on :mod:`Pillow`) is required.
"""

from __future__ import annotations

from pathlib import Path

import qrcode
from qrcode.constants import ERROR_CORRECT_M

from config import HotspotProfile
from utils import get_logger

logger = get_logger("qr")


def _escape(value: str) -> str:
    r"""Escape ``\``, ``;``, ``,``, ``:`` and ``"`` for the WIFI: URI scheme."""
    for special in ("\\", ";", ",", ":", '"'):
        value = value.replace(special, "\\" + special)
    return value


def build_wifi_payload(profile: HotspotProfile) -> str:
    """Return the standard ``WIFI:...`` string for *profile*.

    The auth token is ``nopass`` for open networks, otherwise ``WPA`` (which
    phones accept for both WPA2 and WPA3).
    """
    if profile.security == "open":
        auth = "nopass"
        password_field = ""
    else:
        auth = "WPA"
        password_field = f"P:{_escape(profile.password)};"

    hidden = "true" if profile.hidden else "false"
    return (
        f"WIFI:T:{auth};"
        f"S:{_escape(profile.ssid)};"
        f"{password_field}"
        f"H:{hidden};;"
    )


def generate_qr_image(profile: HotspotProfile, box_size: int = 10, border: int = 4):
    """Render *profile*'s Wi-Fi credentials to a PIL image.

    Args:
        profile: The hotspot profile to encode.
        box_size: Pixel size of each QR module.
        border: Quiet-zone width in modules (the spec minimum is 4).

    Returns:
        A :class:`PIL.Image.Image` in mode ``RGB``.
    """
    payload = build_wifi_payload(profile)
    logger.debug("Generating QR for SSID=%s", profile.ssid)

    qr = qrcode.QRCode(
        version=None,  # auto-size to fit the payload
        error_correction=ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


def save_qr(profile: HotspotProfile, path: str | Path) -> Path:
    """Generate and save the QR PNG for *profile* to *path*; return the path."""
    image = generate_qr_image(profile)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")
    logger.info("Saved Wi-Fi QR code to %s", path)
    return path


def qr_pixmap(profile: HotspotProfile):  # type: ignore[no-untyped-def]
    """Return a :class:`PyQt6.QtGui.QPixmap` of the QR code for GUI display.

    Imported lazily so headless/CLI use of this module does not require Qt.
    """
    import io

    from PyQt6.QtGui import QPixmap

    image = generate_qr_image(profile)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    pixmap = QPixmap()
    pixmap.loadFromData(buffer.getvalue(), "PNG")
    return pixmap
