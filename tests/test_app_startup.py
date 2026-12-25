"""Startup/autostart regression tests (no desktop session required)."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import sonicfx.app as app_module


class _Signal:
    def __init__(self) -> None:
        self.slots: list[object] = []

    def connect(self, slot) -> None:
        self.slots.append(slot)


class _Timer:
    def __init__(self) -> None:
        self.timeout = _Signal()
        self.started = False

    def setInterval(self, _ms: int) -> None:
        pass

    def timeout_connect_noop(self) -> None:
        pass

    def connect(self, _slot) -> None:
        pass

    def start(self, _ms: int | None = None) -> None:
        self.started = True


class _SignalModule:
    SIGINT = 2
    SIGTERM = 15

    @staticmethod
    def signal(*_args, **_kwargs) -> None:
        return None


class _FakeApp:
    instances: list[_FakeApp] = []

    def __init__(self, args: list[str]) -> None:
        self.args = list(args)
        self.aboutToQuit = _Signal()
        self.quit_called = False
        _FakeApp.instances.append(self)

    def setApplicationName(self, _name: str) -> None:
        pass

    def setApplicationDisplayName(self, _name: str) -> None:
        pass

    def setOrganizationName(self, _name: str) -> None:
        pass

    def setOrganizationDomain(self, _name: str) -> None:
        pass

    def setApplicationVersion(self, _version: str) -> None:
        pass

    def setDesktopFileName(self, _name: str) -> None:
        pass

    def setQuitOnLastWindowClosed(self, _enabled: bool) -> None:
        pass

    def platformName(self) -> str:
        return "offscreen"

    def exec(self) -> int:
        return 0

    def quit(self) -> None:
        self.quit_called = True


class _FakeWindow:
    instances: list[_FakeWindow] = []

    def __init__(self, controller) -> None:
        self.controller = controller
        self.shown = False
        self.shutdown_calls = 0
        _FakeWindow.instances.append(self)

    def show(self) -> None:
        self.shown = True

    def shutdown(self) -> None:
        self.shutdown_calls += 1


def _install_startup_fakes(
    monkeypatch, tmp_path: Path, *, lock_available: bool = True
) -> tuple[Path, list[str]]:
    state = tmp_path / "state"
    state.mkdir()
    locks: list[str] = []

    class _FakeLockFile:
        def __init__(self, path: str) -> None:
            self.path = path
            locks.append(path)

        def setStaleLockTime(self, _ms: int) -> None:
            pass

        def tryLock(self, _timeout: int) -> bool:
            return lock_available

    class _FakeController:
        instances: list[_FakeController] = []

        def __init__(self, *, start_stopped: bool = False) -> None:
            self.start_stopped = start_stopped
            _FakeController.instances.append(self)

    monkeypatch.setattr(app_module, "setup_logging", lambda: None)
    monkeypatch.setattr(app_module, "log_dir", lambda: state / "logs")
    monkeypatch.setattr(app_module, "_enable_native_crash_log", lambda: None)
    monkeypatch.setattr(app_module, "_prefer_x11_on_wayland", lambda: None)
    monkeypatch.setattr(app_module, "apply_theme", lambda _app: None)
    monkeypatch.setattr(app_module, "QLockFile", _FakeLockFile)
    monkeypatch.setattr(app_module, "QApplication", _FakeApp)
    monkeypatch.setattr(app_module, "QTimer", _Timer)
    monkeypatch.setattr(app_module, "Controller", _FakeController)
    monkeypatch.setattr(app_module, "MainWindow", _FakeWindow)
    monkeypatch.setattr(app_module, "signal", _SignalModule())
    monkeypatch.setattr(app_module, "gc", SimpleGC())
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    _FakeApp.instances = []
    _FakeWindow.instances = []
    return state, locks


class SimpleGC:
    @staticmethod
    def disable() -> None:
        return None


def test_autostart_launch_succeeds_after_a_marker_from_earlier_today(
    tmp_path, monkeypatch
) -> None:
    state, locks = _install_startup_fakes(monkeypatch, tmp_path)
    marker = state / f"autostart-{date.today().isoformat()}.claimed"
    marker.write_text("", encoding="utf-8")

    code = app_module.main(["sonicfx", "--autostart"])

    assert code == 0
    assert locks == [str(state / "sonicfx.lock")]
    assert _FakeApp.instances and _FakeApp.instances[0].args == ["sonicfx"]
    assert _FakeWindow.instances and _FakeWindow.instances[0].shown is True
    assert not _FakeWindow.instances[0].controller.start_stopped
    assert _FakeWindow.instances[0].shutdown_calls >= 1


def test_linux_player_only_launch_does_not_request_the_engine(tmp_path, monkeypatch) -> None:
    _install_startup_fakes(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    assert app_module.main(["sonicfx", "--start-stopped"]) == 0
    assert _FakeApp.instances[0].args == ["sonicfx"]
    assert _FakeWindow.instances[0].controller.start_stopped


def test_second_launch_exits_while_the_instance_lock_is_held(
    tmp_path, monkeypatch
) -> None:
    _install_startup_fakes(monkeypatch, tmp_path, lock_available=False)

    code = app_module.main(["sonicfx", "--autostart"])

    assert code == 0
    assert _FakeApp.instances == []
    assert _FakeWindow.instances == []
