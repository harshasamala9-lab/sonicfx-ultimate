"""Qt application bootstrap for SonicFX Ultimate (``sonicfx`` command).

The window is presentation only; :class:`~sonicfx.ui.controller.Controller`
owns the engine, persistence and default-output routing. On every exit path
(window close, SIGINT/SIGTERM, Qt quit) the controller restores the previous
default sink before the process leaves.
"""
from __future__ import annotations

import faulthandler
import gc
import os
import signal
import subprocess
import sys
import time

from PySide6.QtCore import QLockFile, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from sonicfx import autostart
from sonicfx.logging_setup import get_logger, log_dir, setup_logging
from sonicfx.ui.main_window import MainWindow
from sonicfx.ui.theme import apply_theme

if sys.platform == "win32":
    from sonicfx.windows.controller import WindowsController as Controller
else:
    from sonicfx.ui.controller import Controller

log = get_logger("app")

APP_VERSION = "1.0.0"
_CRASH_STREAM = None
_GC_INTERVAL_MS = 60_000


def _collect_cycles() -> None:
    """Run cyclic GC on the GUI thread only.

    CPython may trigger a collection from any thread, including one of the
    monitor workers.  PySide deletes the C++ side of a QObject when its Python
    wrapper is collected, and Qt requires that deletion to happen on the
    object's owning thread; a worker-thread collection while the main thread is
    inside ``paintEvent`` crashed this app with SIGSEGV.  Automatic collection
    is therefore disabled and this timer runs it while no paint is active.
    """
    started = time.perf_counter()
    collected = gc.collect()
    elapsed_ms = (time.perf_counter() - started) * 1_000.0
    if collected or elapsed_ms >= 25.0:
        log.debug(
            "cyclic GC: %d unreachable object(s) in %.1f ms",
            collected,
            elapsed_ms,
        )


def _enable_native_crash_log() -> None:
    """Record a Python traceback if Qt or a native library segfaults."""
    global _CRASH_STREAM
    try:
        _CRASH_STREAM = (log_dir() / "crash.log").open(
            "a", encoding="utf-8"
        )
    except OSError:
        faulthandler.enable()
        return
    faulthandler.enable(file=_CRASH_STREAM, all_threads=True)


def _x11_display_reachable() -> bool:
    """Probe the display named by ``DISPLAY``; never trust the env alone.

    After a session restart ``DISPLAY`` can survive while XWayland is gone.
    Forcing XCB then exits with "The X11 connection broke" before the window
    appears, so the probe falls back to Wayland instead.
    """
    if not os.environ.get("DISPLAY"):
        return False
    try:
        result = subprocess.run(
            ["xdpyinfo"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        # xdpyinfo is not installed (or wedged): a present socket is the best
        # signal we have.  Qt will report the real error if it is stale.
        display = os.environ.get("DISPLAY", "")
        number = display.rsplit(":", 1)[-1].split(".", 1)[0]
        return number.isdigit() and os.path.exists(f"/tmp/.X11-unix/X{number}")
    return result.returncode == 0


def _prefer_x11_on_wayland() -> None:
    """Use XWayland on Wayland sessions unless the user chose a platform.

    PySide6 6.12's native Wayland plugin terminated the app with SIGSEGV after
    a preset change on this host; the identical sequence is stable through
    XCB. An explicit ``QT_QPA_PLATFORM`` always wins, systems without
    XWayland keep the native Wayland plugin, and a dead X server is never
    forced.
    """
    if sys.platform != "linux":
        return
    if os.environ.get("QT_QPA_PLATFORM"):
        return
    if not os.environ.get("WAYLAND_DISPLAY") or not os.environ.get("DISPLAY"):
        return
    if not _x11_display_reachable():
        return
    os.environ["QT_QPA_PLATFORM"] = "xcb"


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv)
    # Open the Linux file player without taking over an existing desktop
    # audio session. The next normal launch still uses the saved settings.
    start_stopped = sys.platform == "linux" and "--start-stopped" in args
    args = [arg for arg in args if arg not in (autostart.AUTOSTART_FLAG, "--start-stopped")]

    setup_logging()

    # The desktop autostart entry is evaluated on every login.  Automatic
    # launches are not suppressed by a once-per-day marker: a logout or crash
    # must not block a later launch in the same day.  The lifetime lock below
    # handles concurrent session-manager/manual launches instead.
    state_dir = log_dir().parent
    instance_lock = QLockFile(str(state_dir / "sonicfx.lock"))
    instance_lock.setStaleLockTime(30_000)
    if not instance_lock.tryLock(100):
        log.info("another SonicFX instance is already running; exiting")
        return 0

    _enable_native_crash_log()
    _prefer_x11_on_wayland()
    log.info("starting SonicFX Ultimate %s", APP_VERSION)

    app = QApplication(args)
    app.setApplicationName("SonicFX Ultimate")
    app.setApplicationDisplayName("SonicFX Ultimate")
    app.setOrganizationName("SonicFX")
    app.setOrganizationDomain("sonicfx.local")
    app.setApplicationVersion(APP_VERSION)
    app.setDesktopFileName("sonicfx-ultimate")
    app.setQuitOnLastWindowClosed(True)
    log.info("Qt platform: %s", app.platformName())
    apply_theme(app)
    # See _collect_cycles: never let a worker thread finalize Qt wrappers.
    gc.disable()
    gc_timer = QTimer()
    gc_timer.setInterval(_GC_INTERVAL_MS)
    gc_timer.timeout.connect(_collect_cycles)
    gc_timer.start()

    try:
        controller = Controller(start_stopped=True) if start_stopped else Controller()
    except Exception as exc:  # noqa: BLE001 - startup boundary
        log.exception("controller startup failed")
        QMessageBox.critical(
            None,
            "SonicFX Ultimate",
            f"SonicFX could not start:\n{exc}\n\nSee {log_dir()}.",
        )
        return 1

    window = MainWindow(controller)
    # The window owns the visualiser QThreads; stop them before Qt destroys
    # QApplication.  The controller is stopped inside the same call.
    app.aboutToQuit.connect(window.shutdown)

    def _handle_signal(signum: int, _frame) -> None:
        log.info("received signal %s; shutting down", signum)
        app.quit()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle_signal)
    # Python signal handlers only run between bytecode instructions; a periodic
    # no-op timer keeps the interpreter responsive during Qt's event loop.
    signal_timer = QTimer()
    signal_timer.timeout.connect(lambda: None)
    signal_timer.start(250)

    def _excepthook(exc_type, exc, tb) -> None:
        log.error("uncaught exception", exc_info=(exc_type, exc, tb))
        QMessageBox.critical(
            window,
            "SonicFX Ultimate",
            f"Unexpected error:\n{exc_type.__name__}: {exc}",
        )

    sys.excepthook = _excepthook
    window.show()
    log.info("window shown")

    code = 0
    try:
        code = app.exec()
    finally:
        window.shutdown()
        log.info("exiting with code %s", code)
    return code


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(main())
