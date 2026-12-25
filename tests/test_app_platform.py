"""Qt platform selection defaults (native Wayland crash workaround)."""
from __future__ import annotations

import os
import sys

import sonicfx.app as app_module
from sonicfx.app import _prefer_x11_on_wayland


def test_wayland_session_defaults_to_xcb(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(app_module, "_x11_display_reachable", lambda: True)

    _prefer_x11_on_wayland()

    assert os.environ["QT_QPA_PLATFORM"] == "xcb"


def test_dead_x_server_keeps_native_wayland(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(app_module, "_x11_display_reachable", lambda: False)

    _prefer_x11_on_wayland()

    assert "QT_QPA_PLATFORM" not in os.environ


def test_explicit_platform_wins(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")

    _prefer_x11_on_wayland()

    assert os.environ["QT_QPA_PLATFORM"] == "wayland"


def test_no_xwayland_keeps_native_wayland(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("DISPLAY", raising=False)

    _prefer_x11_on_wayland()

    assert "QT_QPA_PLATFORM" not in os.environ
