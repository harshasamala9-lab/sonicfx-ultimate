"""Controller integration tests: threading, debounce, routing safety, metering."""
from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QObject, QSettings, Signal  # noqa: E402

from sonicfx.audio.engine import EngineError, EngineStatus  # noqa: E402
from sonicfx.pipewire import backup as backup_module  # noqa: E402
from sonicfx.pipewire.routing import DefaultRoute, RoutingError  # noqa: E402
from sonicfx.pipewire.wiring import SinkInfo  # noqa: E402
from sonicfx.profiles.presets import get_preset  # noqa: E402
from sonicfx.ui import controller as controller_module  # noqa: E402
from sonicfx.ui.controller import Controller  # noqa: E402


class FakeEngine:
    def __init__(self) -> None:
        self.running = False
        self.generation = 0
        self.output: str | None = None
        self.start_calls: list[tuple[object, str]] = []
        self.apply_calls: list[tuple[object, str]] = []
        self.bypass_calls = 0
        self.shutdown_calls = 0
        self.fail_start = False

    def start(self, spec, *, output=None):
        self.start_calls.append((spec, output))
        if self.fail_start:
            raise EngineError("could not start the audio engine: boom")
        self.running = True
        self.generation += 1
        self.output = output
        return self.status()

    def apply(self, spec, *, output=None):
        self.apply_calls.append((spec, output))
        self.running = True
        self.generation += 1
        self.output = output
        return self.status(gap_ms=123.0)

    def bypass(self):
        self.bypass_calls += 1
        self.running = False
        return self.status()

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.running = False

    def status(self, gap_ms: float | None = None) -> EngineStatus:
        return EngineStatus(
            running=self.running,
            pid=1234 if self.running else None,
            sink_name="sonicfx_sink" if self.running else None,
            generation=self.generation,
            output=self.output,
            gap_ms=gap_ms,
        )


class FakeRouter:
    def __init__(self) -> None:
        self.made: list[str] = []
        self.restored = 0
        self.active = False
        self.fail = False

    def recover_stale(self, *, pid=None) -> bool:
        return False

    def make_default(self, sink: str) -> DefaultRoute:
        if self.fail:
            raise RoutingError("wpctl did not switch")
        self.made.append(sink)
        self.active = True
        return DefaultRoute(sink, "alsa.previous", True)

    def restore(self) -> bool:
        if not self.active:
            return False
        self.active = False
        self.restored += 1
        return True

    def restore_to(self, name: str) -> bool:
        self.active = False
        return True

    def is_active(self, sink: str) -> bool:
        return self.active


class FakeMeterWorker(QObject):
    """MeterWorker stand-in: same lifecycle surface, never captures."""

    levels = Signal(float, float)
    instances: list[FakeMeterWorker] = []

    def __init__(self, target_provider) -> None:
        super().__init__()
        self.target_provider = target_provider
        FakeMeterWorker.instances.append(self)
        self.start_calls = 0
        self.refresh_calls = 0
        self.stopped = False

    def start(self) -> None:
        self.start_calls += 1

    def refresh(self) -> None:
        self.refresh_calls += 1

    def stop(self) -> None:
        self.stopped = True

    def wait(self, _ms: int = 0) -> bool:
        return True


@pytest.fixture
def controller(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.test",
                1,
                "Test Speakers",
                True,
                form_factor="speaker",
                channels=2,
                stereo_pair=True,
            )
        ],
    )
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "wire_bridge_output",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "pin_output_device",
        lambda *_args, **_kwargs: None,
    )
    # The bass-only backup reads the audio environment through pactl.  Keep
    # every test deterministic and off the live server; the real backup module
    # has its own tests.
    monkeypatch.setattr(backup_module, "_run_text", lambda args: "test\n")
    FakeMeterWorker.instances = []

    settings = QSettings(
        str(tmp_path / "settings.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", False)
    settings.setValue("use_as_default", True)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", "alsa_output.test")

    fake_engine = FakeEngine()
    fake_router = FakeRouter()
    fake_router.state_path = tmp_path / "state" / "routing.json"
    fake_router.state_path.parent.mkdir(parents=True)
    fake_router.state_path.write_text(
        '{"previous_default": "alsa_output.test"}\n', encoding="utf-8"
    )
    ctrl = Controller(
        fake_engine,
        settings,
        fake_router,
        backup_root=tmp_path / "backups",
    )
    ctrl.bootstrap()
    yield ctrl, fake_engine, fake_router
    ctrl.shutdown()


def test_start_applies_chain_and_default_route(qtbot, controller) -> None:
    ctrl, engine, router = controller

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000) as seen:
        ctrl.start_engine()

    assert seen.args[0].running is True
    assert engine.start_calls and engine.start_calls[0][1] == "alsa_output.test"
    assert router.made == ["sonicfx_sink"]
    assert ctrl.running is True
    assert ctrl.route_active is True
    assert ctrl.status.gap_ms is None


def test_start_stopped_skips_auto_start_and_routing_but_keeps_polling(
    qtbot, tmp_path, monkeypatch
) -> None:
    saved = "bluez_output.saved"
    tv = SinkInfo(
        "alsa_output.hdmi", 1, "TV", True, form_factor="speaker", channels=2
    )
    sinks = [tv]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: list(sinks))
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "wire_bridge_output",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "pin_output_device",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(backup_module, "_run_text", lambda args: "test\n")
    FakeMeterWorker.instances = []

    settings = QSettings(
        str(tmp_path / "start-stopped.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", True)
    settings.setValue("use_as_default", True)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", saved)

    engine = FakeEngine()
    router = FakeRouter()
    ctrl = Controller(engine, settings, router, start_stopped=True)
    try:
        ctrl.bootstrap()
        assert ctrl.output == tv.name
        assert ctrl._preferred_output == saved
        assert settings.value("output_device") == saved

        # The normal 250 ms auto-start delay must not start or route anything.
        qtbot.wait(450)
        assert engine.start_calls == []
        assert router.made == []
        assert ctrl.running is False
        assert ctrl.route_active is False

        # Periodic discovery remains responsive and restores the saved device.
        sinks.append(
            SinkInfo(
                saved,
                2,
                "Saved Headphones",
                False,
                form_factor="headset",
                channels=2,
            )
        )
        with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
            ctrl._poll_devices()
        qtbot.waitUntil(lambda: ctrl.output == saved, timeout=2_000)
        assert ctrl._output_fallback is False
        assert settings.value("output_device") == saved
        assert engine.start_calls == []
        assert router.made == []
    finally:
        ctrl.shutdown()


def test_slow_background_scan_cannot_undo_a_manual_selection(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _, _ = controller
    original = ctrl._selected_sink()
    headphones = SinkInfo("bluez_output.test", 21, "Headphones", stereo_pair=True)
    scanning, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()

    def scan():
        if threading.get_ident() == gui_thread:
            return [original, headphones]
        scanning.set()
        release.wait(3)
        return [original]

    monkeypatch.setattr(controller_module, "list_sinks", scan)
    ctrl._poll_devices()
    try:
        qtbot.waitUntil(scanning.is_set, timeout=2000)
        ctrl.set_output(headphones.name)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not ctrl._scan_pending, timeout=2000)
    assert ctrl.output == headphones.name
    assert ctrl._settings.value("output_device") == headphones.name


def test_band_edit_debounces_into_one_apply(qtbot, controller) -> None:
    ctrl, engine, _router = controller
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    ctrl.set_band_gain(0, 4.5)
    ctrl.set_band_gain(0, 5.0)
    assert engine.apply_calls == []

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.apply_now()

    assert len(engine.apply_calls) == 1
    assert ctrl.bands[0].gain_db == 5.0
    assert ctrl.status.gap_ms == 123.0


def test_stop_restores_default_and_stops_engine(qtbot, controller) -> None:
    ctrl, engine, router = controller
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.stop_engine()

    assert router.restored == 1
    assert router.active is False
    assert engine.bypass_calls == 1
    assert ctrl.running is False


def test_start_failure_is_reported_and_engine_stopped(qtbot, controller) -> None:
    ctrl, engine, _router = controller
    engine.fail_start = True

    with qtbot.waitSignal(ctrl.error, timeout=4_000) as seen:
        ctrl.start_engine()

    assert "boom" in seen.args[0]
    assert ctrl.running is False


def test_route_failure_disables_preference(qtbot, controller) -> None:
    ctrl, _engine, router = controller
    router.fail = True

    with qtbot.waitSignal(ctrl.error, timeout=4_000):
        ctrl.start_engine()
    qtbot.waitUntil(lambda: ctrl.use_default is False, timeout=2_000)

    assert ctrl.running is True  # audio still runs, just not system-default
    assert ctrl.route_active is False


def test_band_gains_persist_as_json(qtbot, controller, tmp_path) -> None:
    ctrl, _engine, _router = controller
    ctrl.set_band_gain(1, -2.5)
    ctrl._settings.sync()

    raw = ctrl._settings.value("band_gains")
    values = json.loads(raw)
    assert values[1] == -2.5
    assert ctrl.is_custom() is True


def test_meter_worker_starts_and_tracks_levels(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    worker = FakeMeterWorker.instances[-1]
    assert worker.start_calls == 1
    assert worker.target_provider() == ""  # engine stopped: meter off

    seen: list[tuple[float, float]] = []
    ctrl.meter_changed.connect(lambda left, right: seen.append((left, right)))
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    assert worker.refresh_calls >= 1
    assert worker.target_provider() == "alsa_output.test.monitor"

    with qtbot.waitSignal(ctrl.meter_changed, timeout=2_000):
        worker.levels.emit(0.5, 0.25)
    assert seen[-1] == pytest.approx((0.5, 0.25))
    assert ctrl.meter_peak_db[0] == pytest.approx(-6.02, abs=0.02)
    assert ctrl.meter_peak_db[1] == pytest.approx(-12.04, abs=0.02)

    qtbot.waitUntil(lambda: len(seen) >= 2, timeout=2_000)  # decay tick
    assert seen[-1][0] < 0.5


def test_meter_resets_when_engine_stops(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    worker = FakeMeterWorker.instances[-1]
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    with qtbot.waitSignal(ctrl.meter_changed, timeout=2_000):
        worker.levels.emit(0.8, 0.7)

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.stop_engine()

    assert ctrl.meter_peak_db == (-60.0, -60.0)

    # A capture result already queued when the engine stopped must not wake a
    # meter that was just reset to silence.
    worker.levels.emit(0.8, 0.7)
    assert ctrl.meter_peak_db == (-60.0, -60.0)


def test_meter_target_switches_with_output(qtbot, controller, monkeypatch) -> None:
    ctrl, _engine, _router = controller
    worker = FakeMeterWorker.instances[-1]
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo("alsa_output.test", 1, "Test Speakers", True),
            SinkInfo("bluez.speaker", 2, "JBL Flip 5", False),
        ],
    )
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    ctrl.set_output("bluez.speaker")

    assert worker.target_provider() == "bluez.speaker.monitor"
    assert worker.refresh_calls >= 2


def test_refresh_rewires_running_engine_after_device_disappears(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    starts = len(engine.apply_calls)

    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [SinkInfo("bluez.replacement", 9, "Replacement Speaker", False)],
    )
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.refresh_sinks()
        ctrl.apply_now()

    assert ctrl.output == "bluez.replacement"
    assert len(engine.apply_calls) == starts + 1
    assert engine.apply_calls[-1][1] == "bluez.replacement"


def test_republished_output_with_the_same_name_rechecks_links(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [SinkInfo("alsa_output.test", 99, "Test Speakers", True, stereo_pair=True)],
    )
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.refresh_sinks()
        ctrl.apply_now()
    assert engine.apply_calls[-1][1] == "alsa_output.test"
    assert ctrl._settings.value("output_device") == "alsa_output.test"


def test_saved_bluetooth_output_returns_after_late_publication(
    qtbot, tmp_path, monkeypatch
) -> None:
    """A headset can register a beat after startup; do not lose the choice."""
    sinks = [SinkInfo("alsa_output.test", 1, "Test Speakers", True, channels=2)]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: list(sinks))
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    FakeMeterWorker.instances = []

    settings = QSettings(
        str(tmp_path / "late-settings.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", False)
    settings.setValue("use_as_default", True)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", "bluez.late")

    ctrl = Controller(FakeEngine(), settings, FakeRouter())
    try:
        ctrl.bootstrap()
        # Only the laptop is visible at first, so it is the temporary fallback.
        assert ctrl.output == "alsa_output.test"
        # The saved Bluetooth choice must not be overwritten by the fallback.
        assert settings.value("output_device") == "bluez.late"

        sinks.append(
            SinkInfo(
                "bluez.late",
                2,
                "pTron TWS",
                False,
                form_factor="headset",
                channels=2,
            )
        )
        with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
            ctrl.refresh_sinks()

        assert ctrl.output == "bluez.late"
        assert settings.value("output_device") == "bluez.late"
    finally:
        ctrl.shutdown()


def test_fallback_follows_newly_connected_headset_and_keeps_preference(
    qtbot, tmp_path, monkeypatch
) -> None:
    """AirPods arriving after the first scan replace the laptop fallback."""
    builtin = SinkInfo(
        "alsa_output.test",
        1,
        "Built-in Audio",
        True,
        form_factor="internal",
        channels=2,
    )
    airpods = SinkInfo(
        "bluez_output.41:42:05:1E:CE:E6",
        80,
        "Airpods Pro",
        False,
        icon_name="audio-headset-bluetooth",
        form_factor="headset",
        api="bluez5",
        channels=2,
    )
    saved = "bluez_output.F9:0D:D8:89:F7:F5"
    sinks = [builtin]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: list(sinks))
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "wire_bridge_output",
        lambda *a, **k: True,
    )
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "pin_output_device",
        lambda *a, **k: None,
    )
    FakeMeterWorker.instances = []

    settings = QSettings(
        str(tmp_path / "headset-settings.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", False)
    settings.setValue("use_as_default", True)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", saved)

    ctrl = Controller(FakeEngine(), settings, FakeRouter())
    try:
        ctrl.bootstrap()
        assert ctrl.output == "alsa_output.test"
        assert ctrl._output_fallback is True
        assert settings.value("output_device") == saved

        sinks.append(airpods)
        with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
            ctrl.refresh_sinks()

        assert ctrl.output == airpods.name
        assert ctrl._output_fallback is True
        assert ctrl._preferred_output == saved
        assert settings.value("output_device") == saved

        sinks.append(
            SinkInfo(
                saved,
                81,
                "Rockerz 480",
                False,
                form_factor="headset",
                api="bluez5",
                channels=2,
            )
        )
        with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
            ctrl.refresh_sinks()

        assert ctrl.output == saved
        assert ctrl._output_fallback is False
        assert settings.value("output_device") == saved
    finally:
        ctrl.shutdown()


def test_fallback_follows_new_default_without_overwriting_preference(
    qtbot, tmp_path, monkeypatch
) -> None:
    """Dominant default flip is followed while the saved device is absent."""
    saved = "bluez_output.F9:0D:D8:89:F7:F5"
    sinks = [
        SinkInfo(
            "alsa_output.test",
            1,
            "Built-in Audio",
            True,
            form_factor="internal",
            channels=2,
        ),
        SinkInfo(
            "bluez_output.41:42:05:1E:CE:E6",
            80,
            "Airpods Pro",
            False,
            icon_name="audio-headset-bluetooth",
            form_factor="headset",
            api="bluez5",
            channels=2,
        ),
    ]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: list(sinks))
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "wire_bridge_output",
        lambda *_a, **_k: True,
    )
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "pin_output_device",
        lambda *_a, **_k: None,
    )
    FakeMeterWorker.instances = []

    settings = QSettings(
        str(tmp_path / "default-flip.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", False)
    settings.setValue("use_as_default", True)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", saved)

    ctrl = Controller(FakeEngine(), settings, FakeRouter())
    try:
        ctrl.bootstrap()
        assert ctrl.output == "alsa_output.test"
        assert settings.value("output_device") == saved

        # Same sink set, but Bluetooth became the system default.
        sinks[:] = [
            SinkInfo(
                "alsa_output.test",
                1,
                "Built-in Audio",
                False,
                form_factor="internal",
                channels=2,
            ),
            SinkInfo(
                "bluez_output.41:42:05:1E:CE:E6",
                80,
                "Airpods Pro",
                True,
                icon_name="audio-headset-bluetooth",
                form_factor="headset",
                api="bluez5",
                channels=2,
            ),
        ]
        with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
            ctrl.refresh_sinks()

        assert ctrl.output == "bluez_output.41:42:05:1E:CE:E6"
        assert ctrl._output_fallback is True
        assert ctrl._preferred_output == saved
        assert settings.value("output_device") == saved
    finally:
        ctrl.shutdown()


def test_meter_worker_stops_with_controller(controller) -> None:
    ctrl, _engine, _router = controller
    worker = FakeMeterWorker.instances[-1]
    ctrl.shutdown()
    assert worker.stopped is True


def test_cinema_spatial_auto_resolves_speaker_and_builds_spec(
    qtbot, controller
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")

    state = ctrl.spatial_state()
    assert state.enabled is True
    assert state.mode == "auto"
    assert state.effective_mode == "speaker"
    assert state.room == "medium"
    assert state.amount == 75
    assert state.layout == "7.1"
    assert state.width == 65
    assert state.bass == 50
    assert state.output_channels == 2
    assert state.device_channels == 2
    assert state.fallback == ""

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"
    assert spec.spatial.room.value == "medium"
    assert spec.spatial.amount == pytest.approx(0.75)
    assert spec.spatial.width == pytest.approx(0.65)
    assert spec.spatial.bass_boost == pytest.approx(0.50)
    assert spec.spatial.layout.value == "7.1"
    assert spec.spatial.output_channels == 2
    assert spec.spatial.output_positions == ("FL", "FR")
    assert spec.spatial.limiter is ctrl._limiter_installed


def test_enable_cinema_theatre_applies_the_scene_atomically(
    qtbot, controller
) -> None:
    ctrl, engine, _router = controller
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.enable_cinema_theatre()

    assert ctrl.preset_key == "cinema_theatre"
    state = ctrl.spatial_state()
    assert state.enabled is True
    assert state.mode == "auto"
    assert state.effective_mode == "speaker"  # stereo fixture stays truthful
    assert state.room == "theatre"
    assert state.layout == "7.1.4"
    assert state.amount == 90
    assert state.width == 85
    assert state.bass == 70
    assert ctrl._settings.value("preset") == "cinema_theatre"
    assert ctrl._settings.value("spatial_room") == "theatre"
    assert ctrl._settings.value("spatial_layout") == "7.1.4"
    assert int(ctrl._settings.value("spatial_amount")) == 90
    assert int(ctrl._settings.value("spatial_width")) == 85
    assert int(ctrl._settings.value("spatial_bass")) == 70

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.apply_now()
    spec = engine.apply_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.theatre is True
    assert spec.spatial.amount == pytest.approx(0.90)
    assert spec.spatial.width == pytest.approx(0.85)
    assert spec.spatial.bass_boost == pytest.approx(0.70)
    assert spec.bands == get_preset("cinema_theatre").bands


def test_spatial_controls_emit_and_persist(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_room("large")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_amount(150)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("speaker")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_layout("7.1.4")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_width(120)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_bass(-5)

    assert ctrl.spatial_room == "large"
    assert ctrl.spatial_amount == 100
    assert ctrl.spatial_mode == "speaker"
    assert ctrl.spatial_layout == "7.1.4"
    assert ctrl.spatial_width == 100
    assert ctrl.spatial_bass == 0
    assert ctrl._settings.value("spatial_room") == "large"
    assert int(ctrl._settings.value("spatial_amount")) == 100
    assert ctrl._settings.value("spatial_mode") == "speaker"
    assert ctrl._settings.value("spatial_layout") == "7.1.4"
    assert int(ctrl._settings.value("spatial_width")) == 100
    assert int(ctrl._settings.value("spatial_bass")) == 0


def test_virtual_cinema_toggle_rebuilds_the_chain(qtbot, controller) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    assert ctrl.spatial_state().enabled is True

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_enabled(False)
    assert ctrl.spatial_state().enabled is False
    assert ctrl._settings.value("virtual_cinema_enabled") in (False, "false")

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is None  # EQ-only chain, no fake virtual stage

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_enabled(True)
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.apply_now()
    spec = engine.apply_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"


def test_cinema_71_layout_reaches_the_chain_spec(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    sofa = tmp_path / "custom.sofa"
    sofa.write_bytes(b"SOFA")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: sofa)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_layout("7.1.4")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("binaural")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_layout("7.1")

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.layout.value == "7.1"
    assert spec.spatial.sofa_path == str(sofa)


def test_binaural_mode_requires_and_uses_a_sofa(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    sofa = tmp_path / "custom.sofa"
    sofa.write_bytes(b"SOFA")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: sofa)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("binaural")
    assert ctrl.spatial_mode == "binaural"
    assert ctrl.spatial_available is True

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "binaural"
    assert spec.spatial.sofa_path == str(sofa)


def test_binaural_without_hrtf_falls_back_truthfully(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: None)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("binaural")

    # The request is remembered, but the effective mode must be truthful and
    # the UI must say why it fell back.
    assert ctrl.spatial_mode == "binaural"
    assert ctrl.spatial_available is False
    assert ctrl.spatial_effective_mode.value == "speaker"
    state = ctrl.spatial_state()
    assert state.effective_mode == "speaker"
    assert "no SOFA HRTF file" in state.fallback

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"
    assert spec.spatial.sofa_path is None


def test_auto_mode_follows_output_metadata(qtbot, controller, monkeypatch) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    assert ctrl.spatial_effective_mode.value == "speaker"

    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.headphones",
                3,
                "Built-in Headphones",
                False,
                icon_name="audio-headphones",
                form_factor="headset",
                channels=2,
            )
        ],
    )
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_output("alsa_output.headphones")

    assert ctrl.output == "alsa_output.headphones"
    assert ctrl.spatial_effective_mode.value == "binaural"


def test_speaker_mode_keeps_sofa_available_for_later_switch(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    sofa = tmp_path / "custom.sofa"
    sofa.write_bytes(b"SOFA")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: sofa)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("speaker")
    assert ctrl.spatial_available is True

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    # Building a speaker graph must not erase the HRTF discovery state; the
    # window would otherwise disable the binaural option after one speaker run.
    assert ctrl.spatial_available is True
    assert ctrl.spatial_state().available is True
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"


def test_headphones_preset_uses_binaural_on_every_output(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, engine, _router = controller
    # The fixture output is a speaker, which would normally make Auto choose
    # speaker mode.  The Headphones preset must ignore that and pin binaural.
    sofa = tmp_path / "custom.sofa"
    sofa.write_bytes(b"SOFA")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: sofa)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.select_preset("headphones")

    state = ctrl.spatial_state()
    assert state.enabled is True
    assert state.fixed_mode is True
    assert state.available is True
    assert state.mode == "binaural"
    assert state.effective_mode == "binaural"
    assert ctrl.spatial_effective_mode.value == "binaural"

    # A manual mode change cannot silently take the Headphones preset off the
    # HRTF path; the window also disables the selector.
    ctrl.set_spatial_mode("speaker")
    assert ctrl.spatial_effective_mode.value == "binaural"

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "binaural"
    assert spec.spatial.sofa_path == str(sofa)

    # Cinema Spatial keeps the user's own Auto/manual choice.
    ctrl.select_preset("cinema_spatial")
    assert ctrl.spatial_state().fixed_mode is False


@pytest.mark.parametrize(
    ("channels", "positions"),
    [
        (8, ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")),
        (6, ("FL", "FR", "FC", "LFE", "RL", "RR")),
    ],
)
def test_auto_selects_discrete_for_multichannel_output(
    qtbot, controller, monkeypatch, channels, positions
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.receiver",
                5,
                "AV Receiver",
                True,
                form_factor="speaker",
                channels=channels,
            )
        ],
    )

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_output("alsa_output.receiver")

    state = ctrl.spatial_state()
    assert state.effective_mode == "discrete"
    assert state.device_channels == channels
    assert state.output_channels == channels
    assert state.fallback == ""

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "discrete"
    assert spec.spatial.output_channels == channels
    assert spec.spatial.output_positions == positions
    assert spec.spatial.sofa_path is None  # discrete never needs an HRTF


def test_discrete_request_on_stereo_falls_back(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    sofa = tmp_path / "custom.sofa"
    sofa.write_bytes(b"SOFA")
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: sofa)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("discrete")

    state = ctrl.spatial_state()
    assert state.mode == "discrete"
    assert state.effective_mode == "binaural"
    assert state.output_channels == 2
    assert "reports 2 channels" in state.fallback


def test_bass_only_on_stereo_builds_a_summed_mono_spec(
    qtbot, controller
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")

    state = ctrl.spatial_state()
    assert state.mode == "bass_only"
    assert state.effective_mode == "bass_only"
    assert state.bass_only is True
    assert state.output_channels == 2
    assert state.device_channels == 2
    assert state.fallback == ""
    assert ctrl._settings.value("spatial_mode") == "bass_only"

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_crossover(120)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_gain_db(-6)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_phase(90)

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "bass_only"
    assert spec.spatial.output_channels == 2
    assert spec.spatial.output_positions == ("FL", "FR")
    assert spec.spatial.crossover_hz == pytest.approx(120.0)
    assert spec.spatial.gain_db == pytest.approx(-6.0)
    assert spec.spatial.phase_deg == pytest.approx(90.0)
    assert spec.spatial.sofa_path is None  # bass-only never needs an HRTF


@pytest.mark.parametrize(
    ("channels", "positions"),
    [
        (8, ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")),
        (6, ("FL", "FR", "FC", "LFE", "RL", "RR")),
    ],
)
def test_bass_only_on_multichannel_uses_the_real_lfe(
    qtbot, controller, monkeypatch, channels, positions
) -> None:
    ctrl, engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.receiver",
                5,
                "AV Receiver",
                True,
                form_factor="speaker",
                channels=channels,
            )
        ],
    )
    ctrl.set_output("alsa_output.receiver")

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")

    state = ctrl.spatial_state()
    assert state.effective_mode == "bass_only"
    assert state.output_channels == channels
    assert state.device_channels == channels

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "bass_only"
    assert spec.spatial.output_channels == channels
    assert spec.spatial.output_positions == positions
    assert "LFE" in spec.spatial.output_positions


def test_bass_only_controls_are_clamped_persisted_and_reset(
    qtbot, controller
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_crossover(500)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_gain_db(-99)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_phase(999)

    assert ctrl.spatial_crossover == 160
    assert ctrl.spatial_gain_db == -24
    assert ctrl.spatial_phase == 180
    assert int(ctrl._settings.value("spatial_crossover")) == 160
    assert int(ctrl._settings.value("spatial_gain_db")) == -24
    assert int(ctrl._settings.value("spatial_phase")) == 180

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.reset_virtual_cinema()

    assert ctrl.spatial_crossover == 80
    assert ctrl.spatial_gain_db == 0
    assert ctrl.spatial_phase == 0
    assert int(ctrl._settings.value("spatial_crossover")) == 80
    assert int(ctrl._settings.value("spatial_gain_db")) == 0
    assert int(ctrl._settings.value("spatial_phase")) == 0


def test_switching_to_bass_only_creates_a_restorable_backup(
    qtbot, controller, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("speaker")
    ctrl._settings.sync()

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")

    backups = backup_module.list_bass_only_backups(tmp_path / "backups")
    assert len(backups) == 1
    backup = backups[0]
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == backup_module.BACKUP_KIND
    assert manifest["files"]["settings"] == "config/SonicFX Ultimate.conf"
    # The snapshot is the *pre-change* configuration: speaker, not bass-only.
    saved = (backup / "config" / "SonicFX Ultimate.conf").read_text(encoding="utf-8")
    assert "spatial_mode=speaker" in saved
    assert "spatial_mode=bass_only" not in saved

    # Re-selecting the active mode is a no-op, so it must not add a snapshot.
    ctrl.set_spatial_mode("bass_only")
    assert len(backup_module.list_bass_only_backups(tmp_path / "backups")) == 1


def test_bass_only_backup_failure_does_not_block_the_mode(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")

    def fail(**_kwargs):
        raise backup_module.BackupError("disk full")

    monkeypatch.setattr(controller_module, "create_bass_only_backup", fail)

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        ctrl.set_spatial_mode("bass_only")

    assert "disk full" in seen.args[0]
    assert ctrl.spatial_mode == "bass_only"
    assert ctrl.spatial_effective_mode.value == "bass_only"
    assert ctrl._settings.value("spatial_mode") == "bass_only"


def test_audio_test_stays_stereo_for_bass_only_on_multichannel(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.receiver",
                5,
                "AV Receiver",
                True,
                form_factor="speaker",
                channels=8,
            )
        ],
    )
    ctrl.set_output("alsa_output.receiver")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")
    player = FakeTestPlayer()
    ctrl._test_player = player

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    with qtbot.waitSignal(ctrl.test_signal_changed, timeout=2_000) as seen:
        ctrl.play_test_signal()

    # Ordinary apps still feed stereo into the graph; only the playback side
    # is 8-channel, so the probe must stay a stereo sink signal.
    assert player.calls[-1] == ("sonicfx_sink", 2)
    assert player.bass_only
    assert "bass-only chain" in seen.args[0]
    assert "summed to mono" in seen.args[0]


def test_reset_virtual_cinema_restores_defaults(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    ctrl.set_spatial_room("large")
    ctrl.set_spatial_amount(20)
    ctrl.set_spatial_width(10)
    ctrl.set_spatial_bass(90)
    ctrl.set_spatial_layout("7.1.4")
    ctrl.set_spatial_mode("speaker")
    ctrl.set_spatial_enabled(False)

    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.reset_virtual_cinema()

    state = ctrl.spatial_state()
    assert state.enabled is True
    assert state.mode == "auto"
    assert state.room == "medium"
    assert state.layout == "7.1"
    assert state.amount == 75
    assert state.width == 65
    assert state.bass == 50
    assert ctrl._settings.value("spatial_room") == "medium"
    assert int(ctrl._settings.value("spatial_amount")) == 75
    assert int(ctrl._settings.value("spatial_width")) == 65
    assert int(ctrl._settings.value("spatial_bass")) == 50


class FakeTestPlayer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.bass_only = False
        self.monitor_calls: list[tuple[str, int]] = []
        self.stopped = 0
        self.running = False

    def play(self, sink: str, channels: int = 2, *, bass_only: bool = False):
        from types import SimpleNamespace

        self.calls.append((sink, int(channels)))
        self.bass_only = bass_only
        self.running = True
        return SimpleNamespace(channels=int(channels))

    def play_monitor(self, sink: str, serial: int) -> None:
        self.monitor_calls.append((sink, serial))
        self.running = True

    def stop(self) -> None:
        self.stopped += 1
        self.running = False


def _monitor_modules(monkeypatch, tmp_path, *, current: bool):
    target = tmp_path / "monitor.wav"
    master = tmp_path / "Black-Meridian-7.1.4.wav"
    ensure_calls: list[tuple[object, object]] = []
    monkeypatch.setattr(
        controller_module.monitor_module, "monitor_path", lambda: target
    )
    monkeypatch.setattr(
        controller_module.monitor_module,
        "monitor_is_current",
        lambda *_args, **_kwargs: current,
    )
    monkeypatch.setattr(controller_module, "soundtrack_path", lambda: master)
    return target, master, ensure_calls


def test_soundtrack_refuses_unsupported_outputs_and_verifies_direct_loss(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, router = controller
    player = FakeTestPlayer()
    player.play_soundtrack = player.play
    ctrl._test_player = player
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)

    six = SinkInfo("alsa_output.six", 61, "6ch Receiver", channels=6)
    monkeypatch.setattr(controller_module, "list_sinks", lambda: [six])
    ctrl.set_output(six.name)
    notices.clear()
    with qtbot.waitSignal(ctrl.error) as error:
        ctrl.toggle_soundtrack()
    assert "reports 6 channel(s)" in error.args[0]
    assert "derived headphone monitor requires a 2-channel output" in error.args[0]
    assert notices == [error.args[0]]
    assert not player.calls

    # A 12-channel sink with the wrong port map must be refused with a reason.
    wrong_map = SinkInfo("alsa_output.wrong", 77, "12ch Bad Map", channels=12)
    monkeypatch.setattr(controller_module, "list_sinks", lambda: [wrong_map])
    ctrl.set_output(wrong_map.name)
    notices.clear()
    with qtbot.waitSignal(ctrl.error) as error:
        ctrl.toggle_soundtrack()
    assert "reports 12 channels" in error.args[0]
    assert "FL FR FC LFE RL RR SL SR TFL TFR TRL TRR" in error.args[0]
    assert not player.calls

    sinks = [SinkInfo("alsa_output.avr", 42, "Theatre", channels=12, discrete_714=True)]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.set_output("alsa_output.avr")
    ctrl.toggle_soundtrack()
    assert ctrl.spatial_state().soundtrack_playing
    assert player.calls == [("alsa_output.avr", 42)]
    assert not engine.start_calls and not router.made
    sinks[:] = [SinkInfo("alsa_output.avr", 43, "Theatre", channels=2)]
    ctrl.refresh_sinks()
    assert not player.running
    assert not ctrl.spatial_state().soundtrack_playing
    assert not ctrl.spatial_state().soundtrack_ready
    assert len(player.calls) == 1


def test_soundtrack_stereo_prepares_monitor_plays_and_stops(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, engine, router = controller
    _target, _master, ensure_calls = _monitor_modules(
        monkeypatch, tmp_path, current=False
    )
    started = threading.Event()
    release = threading.Event()

    def fake_ensure(source, path, *, cancel=None):
        ensure_calls.append((source, path))
        started.set()
        assert release.wait(2)
        return path

    monkeypatch.setattr(
        controller_module.monitor_module, "ensure_monitor", fake_ensure
    )
    player = FakeTestPlayer()
    ctrl._test_player = player
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)
    state = ctrl.spatial_state()
    assert state.soundtrack_monitor_available is True
    assert state.soundtrack_preparing is False

    ctrl.toggle_soundtrack()
    assert started.wait(2)
    state = ctrl.spatial_state()
    assert state.soundtrack_preparing is True
    assert state.soundtrack_playing is False
    assert state.soundtrack_headphone is False
    assert "Preparing the derived 2-channel HRTF headphone monitor" in notices[-1]
    assert "Not 7.1.4 loudspeaker output" in notices[-1]

    # Repeated clicks while rendering must not cancel or restart the render.
    ctrl.toggle_soundtrack()
    assert len(ensure_calls) == 1
    assert ctrl.spatial_state().soundtrack_preparing is True
    assert "Still preparing" in notices[-1]

    release.set()
    qtbot.waitUntil(lambda: ctrl.spatial_state().soundtrack_playing, timeout=2_000)
    state = ctrl.spatial_state()
    assert state.soundtrack_headphone is True
    assert state.soundtrack_preparing is False
    assert player.monitor_calls == [("alsa_output.test", 1)]
    assert not player.calls
    assert "headphone monitor" in notices[-1]
    assert "not 7.1.4 loudspeaker output" in notices[-1]
    assert "Virtual cinema and EasyEffects are bypassed" in notices[-1]
    assert not engine.start_calls and not router.made

    ctrl.toggle_soundtrack()
    state = ctrl.spatial_state()
    assert state.soundtrack_playing is False
    assert state.soundtrack_headphone is False
    assert player.stopped == 1


def test_soundtrack_cached_monitor_plays_immediately_and_stops_on_device_loss(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    _target, _master, _ensure_calls = _monitor_modules(
        monkeypatch, tmp_path, current=True
    )

    def must_not_render(*_args, **_kwargs):
        raise AssertionError("a current cached monitor must not be re-rendered")

    monkeypatch.setattr(
        controller_module.monitor_module, "ensure_monitor", must_not_render
    )
    sinks = [SinkInfo("alsa_output.test", 1, "Test Speakers", stereo_pair=True)]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.refresh_sinks()
    player = FakeTestPlayer()
    ctrl._test_player = player

    ctrl.toggle_soundtrack()
    state = ctrl.spatial_state()
    assert state.soundtrack_playing is True
    assert state.soundtrack_headphone is True
    assert player.monitor_calls == [("alsa_output.test", 1)]

    sinks[:] = [SinkInfo("alsa_output.test", 2, "Test Speakers", stereo_pair=True)]
    ctrl.refresh_sinks()
    state = ctrl.spatial_state()
    assert state.soundtrack_playing is False
    assert state.soundtrack_headphone is False
    assert player.running is False
    assert player.stopped == 1


def test_monitor_stops_on_bluetooth_call_mode_with_same_sink_serial(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    _monitor_modules(monkeypatch, tmp_path, current=True)
    name = "bluez_output.headphones"
    music = SinkInfo(name, 10, "Headphones", stereo_pair=True)
    sinks = [music]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.set_output(name)
    ctrl.refresh_sinks()
    player = FakeTestPlayer()
    ctrl._test_player = player
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)
    profile_requests = []
    monkeypatch.setattr(controller_module, "switch_to_music_profile", profile_requests.append)
    ctrl.toggle_soundtrack()
    assert player.running
    sinks[:] = [SinkInfo(name, 10, "Headphones", bluetooth_call=True)]
    ctrl._poll_devices()
    qtbot.waitUntil(lambda: not player.running, timeout=2000)
    assert not player.running
    assert not ctrl.spatial_state().soundtrack_monitor_available
    assert "A2DP" in notices[-1]
    ctrl.toggle_soundtrack()
    assert not player.running
    assert "A2DP" in notices[-1]
    assert not profile_requests
    with qtbot.waitSignal(ctrl._worker.music_profile_finished, timeout=2000):
        ctrl.request_music_profile()
        ctrl.request_music_profile()
    assert profile_requests == sinks
    sinks[:] = [music]
    ctrl._poll_devices()
    qtbot.waitUntil(lambda: ctrl.spatial_state().soundtrack_monitor_available, timeout=2000)
    assert ctrl.spatial_state().soundtrack_monitor_available
    assert not player.running


def test_monitor_preparation_cancels_when_output_changes(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    _target, _master, _ensure_calls = _monitor_modules(
        monkeypatch, tmp_path, current=False
    )
    started = threading.Event()
    release = threading.Event()
    cancelled = threading.Event()

    def blocking_ensure(source, path, *, cancel=None):
        started.set()
        assert release.wait(2)
        if cancel is not None and cancel():
            cancelled.set()
        return path

    monkeypatch.setattr(
        controller_module.monitor_module, "ensure_monitor", blocking_ensure
    )
    receiver = SinkInfo("alsa_output.receiver", 9, "Receiver", channels=6)
    stereo = SinkInfo("alsa_output.test", 1, "Test Speakers", stereo_pair=True)
    sinks = [stereo, receiver]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.refresh_sinks()
    player = FakeTestPlayer()
    ctrl._test_player = player

    ctrl.toggle_soundtrack()
    assert started.wait(2)
    assert ctrl.spatial_state().soundtrack_preparing is True

    ctrl.set_output("alsa_output.receiver")
    assert ctrl.spatial_state().soundtrack_preparing is False
    release.set()
    qtbot.wait(100)
    assert cancelled.is_set()
    assert ctrl.spatial_state().soundtrack_playing is False
    assert player.monitor_calls == []


def test_monitor_preparation_failure_is_reported_cleanly(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    _monitor_modules(monkeypatch, tmp_path, current=False)

    def fail_ensure(*_args, **_kwargs):
        raise controller_module.monitor_module.MonitorError("render boom")

    monkeypatch.setattr(
        controller_module.monitor_module, "ensure_monitor", fail_ensure
    )
    player = FakeTestPlayer()
    ctrl._test_player = player
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as error:
        ctrl.toggle_soundtrack()
    assert "Could not prepare Black Meridian headphone monitor: render boom" in (
        error.args[0]
    )
    state = ctrl.spatial_state()
    assert state.soundtrack_preparing is False
    assert state.soundtrack_playing is False
    assert state.soundtrack_headphone is False
    assert notices[-1] == error.args[0]
    assert player.monitor_calls == []


def test_monitor_playback_failure_clears_state_and_reports(
    qtbot, controller, monkeypatch, tmp_path
) -> None:
    ctrl, _engine, _router = controller
    _monitor_modules(monkeypatch, tmp_path, current=True)

    class BrokenMonitorPlayer:
        running = False

        def play_monitor(self, _sink, _serial) -> None:
            raise controller_module.TestSignalError("pw-play is not installed")

        def stop(self) -> None:
            pass

    ctrl._test_player = BrokenMonitorPlayer()
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as error:
        ctrl.toggle_soundtrack()
    assert (
        "Could not play Black Meridian headphone monitor: pw-play is not installed"
        in error.args[0]
    )
    state = ctrl.spatial_state()
    assert state.soundtrack_playing is False
    assert state.soundtrack_headphone is False
    assert state.soundtrack_preparing is False
    assert notices == [error.args[0]]


def test_soundtrack_bypasses_engine_and_suspends_meter_while_playing(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, router = controller
    sinks = [SinkInfo("alsa_output.avr", 42, "Theatre", channels=12, discrete_714=True)]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.set_output("alsa_output.avr")
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    worker = FakeMeterWorker.instances[-1]
    assert worker.target_provider() == "alsa_output.avr.monitor"
    starts = len(engine.start_calls)
    applies = len(engine.apply_calls)
    bypasses = engine.bypass_calls
    routed = list(router.made)

    player = FakeTestPlayer()
    player.play_soundtrack = player.play
    ctrl._test_player = player
    ctrl.toggle_soundtrack()

    assert ctrl.spatial_state().soundtrack_playing is True
    assert worker.target_provider() == ""
    assert len(engine.start_calls) == starts
    assert len(engine.apply_calls) == applies
    assert engine.bypass_calls == bypasses
    assert router.made == routed

    ctrl.toggle_soundtrack()
    assert ctrl.spatial_state().soundtrack_playing is False
    assert worker.target_provider() == "alsa_output.avr.monitor"
    assert player.stopped == 1


def test_soundtrack_player_failure_is_reported_without_playback_state(
    qtbot, controller, monkeypatch
) -> None:
    from sonicfx.audio.test_signal import TestSignalError

    ctrl, _engine, _router = controller
    sinks = [SinkInfo("alsa_output.avr", 42, "Theatre", channels=12, discrete_714=True)]
    monkeypatch.setattr(controller_module, "list_sinks", lambda: sinks)
    ctrl.set_output("alsa_output.avr")

    class BrokenPlayer:
        running = False

        def play_soundtrack(self, _sink, _serial) -> None:
            raise TestSignalError("Expected the 12-channel 7.1.4 PCM master")

        def stop(self) -> None:
            pass

    ctrl._test_player = BrokenPlayer()
    notices: list[str] = []
    ctrl.test_signal_changed.connect(notices.append)
    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        ctrl.toggle_soundtrack()
    assert "Black Meridian" in seen.args[0]
    assert "PCM master" in seen.args[0]
    assert notices == [seen.args[0]]
    assert ctrl.spatial_state().soundtrack_playing is False


def test_audio_test_routes_through_the_virtual_sink(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    player = FakeTestPlayer()
    ctrl._test_player = player

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    with qtbot.waitSignal(ctrl.test_signal_changed, timeout=2_000) as seen:
        ctrl.play_test_signal()

    assert player.calls[-1] == ("sonicfx_sink", 2)
    assert "stereo direction probe" in seen.args[0]
    assert "virtual cinema" in seen.args[0]


def test_audio_test_is_direct_and_multichannel_for_discrete(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    ctrl.select_preset("cinema_spatial")
    monkeypatch.setattr(
        controller_module,
        "list_sinks",
        lambda: [
            SinkInfo(
                "alsa_output.receiver",
                5,
                "AV Receiver",
                True,
                form_factor="speaker",
                channels=8,
            )
        ],
    )
    ctrl.set_output("alsa_output.receiver")
    player = FakeTestPlayer()
    ctrl._test_player = player

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    with qtbot.waitSignal(ctrl.test_signal_changed, timeout=2_000) as seen:
        ctrl.play_test_signal()

    assert player.calls[-1] == ("alsa_output.receiver", 8)
    assert "7.1 channel-map test" in seen.args[0]
    assert "virtual upmixer is bypassed" in seen.args[0]


def test_audio_test_requires_a_running_engine(qtbot, controller) -> None:
    ctrl, _engine, _router = controller
    player = FakeTestPlayer()
    ctrl._test_player = player

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        ctrl.play_test_signal()

    assert "Start the engine" in seen.args[0]
    assert player.calls == []


# -- EasyEffects serial bridge ------------------------------------------------
_PHYSICAL_SINK = SinkInfo(
    "alsa_output.test",
    1,
    "Test Speakers",
    True,
    form_factor="speaker",
    channels=2,
)
_EE_SINK = SinkInfo("easyeffects_sink", 2, "EasyEffects", False, channels=2)


def _publish_sinks(monkeypatch, ctrl, *sinks: SinkInfo) -> None:
    monkeypatch.setattr(controller_module, "list_sinks", lambda: list(sinks))
    ctrl.refresh_sinks()


def _bridge_calls(monkeypatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    def enable(**kwargs):
        calls.append(("enable", kwargs))

    def disable(**kwargs):
        calls.append(("disable", kwargs))

    monkeypatch.setattr(
        controller_module.easyeffects_module, "enable_bridge", enable
    )
    monkeypatch.setattr(
        controller_module.easyeffects_module, "disable_bridge", disable
    )
    return calls


def test_easyeffects_bridge_routes_and_reduces_bass_only(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    calls = _bridge_calls(monkeypatch)

    ctrl.select_preset("cinema_spatial")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_bass(80)
    ctrl.set_spatial_gain_db(0)

    with qtbot.waitSignal(ctrl.easyeffects_changed, timeout=2_000) as seen:
        ctrl.set_easyeffects_bridge(True)

    assert seen.args == [True]
    assert calls and calls[0][0] == "enable"
    assert calls[0][1]["output_device"] == "alsa_output.test"
    assert ctrl.easyeffects_bridge is True
    assert ctrl.bridge_active is True
    assert ctrl.effective_output == "easyeffects_sink"
    assert str(ctrl._settings.value("easyeffects_bridge")).lower() == "true"

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    assert engine.start_calls[-1][1] == "easyeffects_sink"
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "bass_only"
    assert spec.spatial.output_channels == 2
    # The saved controls are untouched; only the rendered signal is reduced.
    assert ctrl.spatial_bass == 80
    assert ctrl.spatial_gain_db == 0
    assert spec.spatial.bass_boost == pytest.approx(0.40)
    assert spec.spatial.gain_db == pytest.approx(-3.0)

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.set_easyeffects_bridge(False)

    assert calls[-1][0] == "disable"
    assert ctrl.easyeffects_bridge is False
    assert ctrl.effective_output == "alsa_output.test"
    assert engine.apply_calls[-1][1] == "alsa_output.test"
    restored = engine.apply_calls[-1][0]
    assert restored.spatial is not None
    assert restored.spatial.bass_boost == pytest.approx(0.80)
    assert restored.spatial.gain_db == pytest.approx(0.0)


def test_easyeffects_bridge_requires_the_sink(qtbot, controller, monkeypatch) -> None:
    ctrl, _engine, _router = controller
    calls = _bridge_calls(monkeypatch)

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        ctrl.set_easyeffects_bridge(True)

    assert "EasyEffects is not running" in seen.args[0]
    assert calls == []
    assert ctrl.easyeffects_bridge is False
    assert ctrl.effective_output == "alsa_output.test"


def test_virtual_outputs_are_rejected_as_playback_device(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)

    for name in ("easyeffects_sink", "sonicfx_sink", "sonicfx_out"):
        with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
            ctrl.set_output(name)
        assert "physical playback device" in seen.args[0]
        assert ctrl.output == "alsa_output.test"


def test_saved_virtual_output_falls_back_to_a_physical_sink(
    qtbot, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        controller_module, "list_sinks", lambda: [_PHYSICAL_SINK, _EE_SINK]
    )
    monkeypatch.setattr(controller_module, "default_sink_name", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(controller_module.autostart, "enable", lambda: None)
    monkeypatch.setattr(controller_module.autostart, "disable", lambda: None)
    monkeypatch.setattr(controller_module, "MeterWorker", FakeMeterWorker)
    monkeypatch.setattr(
        controller_module.easyeffects_module,
        "wire_bridge_output",
        lambda *_args, **_kwargs: True,
    )

    settings = QSettings(
        str(tmp_path / "virtual-settings.ini"), QSettings.Format.IniFormat
    )
    settings.setValue("auto_start_engine", False)
    settings.setValue("use_as_default", False)
    settings.setValue("login_autostart", False)
    settings.setValue("output_device", "easyeffects_sink")
    ctrl = Controller(FakeEngine(), settings, FakeRouter())
    try:
        ctrl.bootstrap()
        assert ctrl.output == "alsa_output.test"
        assert settings.value("output_device") == "alsa_output.test"
    finally:
        ctrl.shutdown()


def test_bridge_retargets_output_when_the_physical_device_changes(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    second = SinkInfo("bluez.speaker", 2, "JBL Tuner", False, channels=2)
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, second, _EE_SINK)
    calls = _bridge_calls(monkeypatch)

    ctrl.set_easyeffects_bridge(True)
    with qtbot.waitSignal(ctrl.output_changed, timeout=2_000):
        ctrl.set_output("bluez.speaker")

    assert calls[-1][0] == "enable"
    assert calls[-1][1]["output_device"] == "bluez.speaker"
    assert calls[-1][1]["restart"] is False
    assert ctrl.output == "bluez.speaker"


def test_bridge_watchdog_repairs_the_live_easyeffects_output(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    _bridge_calls(monkeypatch)
    wired: list[tuple[str, float]] = []

    def fake_wire(target: str, *, timeout: float = 3.0) -> bool:
        wired.append((target, timeout))
        return True

    monkeypatch.setattr(
        controller_module.easyeffects_module, "wire_bridge_output", fake_wire
    )
    ctrl.set_easyeffects_bridge(True)
    wired.clear()

    ctrl._poll_devices()

    qtbot.waitUntil(lambda: bool(wired), timeout=2000)
    assert wired and wired[-1][0] == "alsa_output.test"


def test_sink_signal_offers_only_physical_outputs(qtbot, controller, monkeypatch) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    seen: list[list[str]] = []
    ctrl.sinks_changed.connect(lambda sinks: seen.append([s.name for s in sinks]))

    with qtbot.waitSignal(ctrl.sinks_changed, timeout=2_000):
        ctrl.refresh_sinks()

    assert seen and seen[-1] == ["alsa_output.test"]


def test_easyeffects_bridge_failure_keeps_the_old_state(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)

    def fail(**_kwargs):
        raise controller_module.easyeffects_module.EasyEffectsError("config busy")

    monkeypatch.setattr(controller_module.easyeffects_module, "enable_bridge", fail)

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        ctrl.set_easyeffects_bridge(True)

    assert "config busy" in seen.args[0]
    assert ctrl.easyeffects_bridge is False
    assert ctrl.effective_output == "alsa_output.test"


def test_easyeffects_bridge_leaves_other_modes_untouched(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    _bridge_calls(monkeypatch)
    ctrl.select_preset("cinema_spatial")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("speaker")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_bass(80)
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_gain_db(3)

    ctrl.set_easyeffects_bridge(True)
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    assert engine.start_calls[-1][1] == "easyeffects_sink"
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"
    assert spec.spatial.bass_boost == pytest.approx(0.80)
    assert spec.spatial.gain_db == pytest.approx(3.0)


def test_bootstrap_reapplies_an_enabled_bridge(qtbot, controller, monkeypatch) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    calls = _bridge_calls(monkeypatch)
    ctrl._easyeffects_bridge = True
    ctrl._settings.setValue("easyeffects_bridge", True)

    ctrl.bootstrap()

    assert calls and calls[0][0] == "enable"


def test_bridge_falls_back_when_easyeffects_disappears(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    _bridge_calls(monkeypatch)
    ctrl.set_easyeffects_bridge(True)
    assert ctrl.bridge_active is True

    with qtbot.waitSignal(ctrl.error, timeout=2_000) as seen:
        _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK)

    assert "EasyEffects stopped" in seen.args[0]
    assert ctrl.easyeffects_bridge is True
    assert ctrl.bridge_active is False
    assert not ctrl.spatial_state().easyeffects_bridge
    assert ctrl.effective_output == "alsa_output.test"

    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    assert ctrl.bridge_active is True
    assert ctrl.effective_output == "easyeffects_sink"


def test_bridge_wiring_failure_keeps_direct_output_and_retries(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    results = [False, False, True]

    def enable(**_kwargs):
        return SimpleNamespace(wired=results.pop(0))

    monkeypatch.setattr(controller_module.easyeffects_module, "enable_bridge", enable)

    ctrl.set_easyeffects_bridge(True)
    assert ctrl.easyeffects_bridge is True
    assert ctrl.bridge_active is False
    assert ctrl.effective_output == "alsa_output.test"

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    assert engine.start_calls[-1][1] == "alsa_output.test"

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl._poll_devices()
    assert ctrl.bridge_active is True
    assert engine.apply_calls[-1][1] == "easyeffects_sink"


def test_bridge_disappearance_rewires_running_engine_directly(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    _bridge_calls(monkeypatch)
    ctrl.set_easyeffects_bridge(True)
    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    assert engine.start_calls[-1][1] == "easyeffects_sink"

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK)

    assert ctrl.bridge_active is False
    assert ctrl.effective_output == "alsa_output.test"
    assert engine.apply_calls[-1][1] == "alsa_output.test"


def test_bridge_forces_stereo_and_falls_back_from_discrete(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, engine, _router = controller
    receiver = SinkInfo(
        "alsa_output.receiver",
        5,
        "AV Receiver",
        True,
        form_factor="speaker",
        channels=8,
    )
    _publish_sinks(monkeypatch, ctrl, receiver, _EE_SINK)
    _bridge_calls(monkeypatch)
    monkeypatch.setattr(controller_module, "find_sofa_file", lambda: None)
    ctrl._sofa_path = None
    ctrl.select_preset("cinema_spatial")
    ctrl.set_output("alsa_output.receiver")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("discrete")

    ctrl.set_easyeffects_bridge(True)
    state = ctrl.spatial_state()

    assert state.device_channels == 8
    assert state.output_channels == 2
    assert state.effective_mode == "speaker"
    assert "EasyEffects bridge is a stereo" in state.fallback

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    spec = engine.start_calls[-1][0]
    assert spec.spatial is not None
    assert spec.spatial.mode.value == "speaker"
    assert spec.spatial.output_channels == 2


@pytest.mark.parametrize("channels", [6, 8, 12])
def test_bridge_keeps_a_real_lfe_path_for_bass_only(
    qtbot, controller, monkeypatch, channels
) -> None:
    ctrl, engine, _router = controller
    receiver = SinkInfo(
        "alsa_output.receiver",
        5,
        "AV Receiver",
        True,
        form_factor="speaker",
        channels=channels,
        discrete_714=channels == 12,
    )
    _publish_sinks(monkeypatch, ctrl, receiver, _EE_SINK)
    _bridge_calls(monkeypatch)
    ctrl.select_preset("cinema_spatial")
    ctrl.set_output("alsa_output.receiver")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")
    ctrl.set_easyeffects_bridge(True)

    state = ctrl.spatial_state()
    assert ctrl.bridge_active is True
    assert ctrl.bridge_routed is False
    assert ctrl.physical_lfe_active is True
    assert ctrl.effective_output == "alsa_output.receiver"
    assert state.physical_lfe is True
    assert state.output_channels == min(channels, 8)
    assert state.fallback == ""

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()

    assert engine.start_calls[-1][1] == "alsa_output.receiver"
    assert engine.start_calls[-1][0].spatial.output_channels == min(channels, 8)
    assert "LFE" in engine.start_calls[-1][0].spatial.output_positions
    ctrl._test_player = FakeTestPlayer()
    with qtbot.waitSignal(ctrl.test_signal_changed, timeout=2_000) as seen:
        ctrl.play_test_signal()
    assert "physical LFE" in seen.args[0] and "EasyEffects" not in seen.args[0]


def test_bass_only_audio_test_mentions_easyeffects(
    qtbot, controller, monkeypatch
) -> None:
    ctrl, _engine, _router = controller
    _publish_sinks(monkeypatch, ctrl, _PHYSICAL_SINK, _EE_SINK)
    _bridge_calls(monkeypatch)
    ctrl.select_preset("cinema_spatial")
    with qtbot.waitSignal(ctrl.spatial_changed, timeout=2_000):
        ctrl.set_spatial_mode("bass_only")
    ctrl.set_easyeffects_bridge(True)
    player = FakeTestPlayer()
    ctrl._test_player = player

    with qtbot.waitSignal(ctrl.status_changed, timeout=4_000):
        ctrl.start_engine()
    with qtbot.waitSignal(ctrl.test_signal_changed, timeout=2_000) as seen:
        ctrl.play_test_signal()

    assert "EasyEffects Bass Enhancer and Bass Loudness" in seen.args[0]
