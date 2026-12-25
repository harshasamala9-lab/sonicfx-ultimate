"""Offscreen GUI smoke tests: real widgets, fake controller (never PipeWire)."""
from __future__ import annotations

import os
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sonicfx.audio.engine import EngineStatus  # noqa: E402
from sonicfx.pipewire import tap as tap_module  # noqa: E402
from sonicfx.pipewire.wiring import SinkInfo  # noqa: E402
from sonicfx.profiles.presets import get_preset  # noqa: E402
from sonicfx.ui.cinema import stage_caption  # noqa: E402
from sonicfx.ui.main_window import MainWindow  # noqa: E402
from sonicfx.ui.theme import apply_theme  # noqa: E402


class FakeController(QObject):
    status_changed = Signal(object)
    state_changed = Signal(bool)
    busy_changed = Signal(bool)
    error = Signal(str)
    preset_changed = Signal(str)
    bands_changed = Signal(object)
    custom_changed = Signal(bool)
    sinks_changed = Signal(object)
    output_changed = Signal(str)
    route_changed = Signal(bool)
    use_default_changed = Signal(bool)
    login_autostart_changed = Signal(bool)
    easyeffects_changed = Signal(bool)
    meter_changed = Signal(float, float)

    def __init__(self) -> None:
        super().__init__()
        self._preset_key = "songs"
        self._output = "alsa_output.test"
        self._running = True
        self._busy = False
        self._use_default = True
        self._easyeffects_bridge = False
        self.easyeffects_calls: list[bool] = []
        self.output_calls: list[str] = []
        self.gains: list[tuple[int, float]] = []
        self.enabled_calls: list[bool] = []
        self.shutdown_calls = 0
        self.status = EngineStatus(True, 123, "sonicfx_sink", 3, gap_ms=144.6)

    @property
    def preset_key(self) -> str:
        return self._preset_key

    @property
    def output(self) -> str:
        return self._output

    @property
    def running(self) -> bool:
        return self._running

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def use_default(self) -> bool:
        return self._use_default

    @property
    def easyeffects_bridge(self) -> bool:
        return self._easyeffects_bridge

    @property
    def easyeffects_available(self) -> bool:
        return True

    def set_easyeffects_bridge(self, enabled: bool) -> None:
        self._easyeffects_bridge = bool(enabled)
        self.easyeffects_calls.append(bool(enabled))
        self.easyeffects_changed.emit(bool(enabled))

    def bootstrap(self) -> None:
        self.sinks_changed.emit(
            [SinkInfo("alsa_output.test", 7, "Test Speakers", True)]
        )
        self.output_changed.emit(self._output)
        self.preset_changed.emit(self._preset_key)
        self.bands_changed.emit(get_preset(self._preset_key).bands)
        self.custom_changed.emit(False)
        self.use_default_changed.emit(self._use_default)
        self.login_autostart_changed.emit(False)
        self.easyeffects_changed.emit(self._easyeffects_bridge)
        self.route_changed.emit(True)
        self.status_changed.emit(self.status)
        self.state_changed.emit(self._running)
        self.meter_changed.emit(0.0, 0.0)  # engine running, digital silence

    def select_preset(self, key: str) -> None:
        self._preset_key = key
        self.preset_changed.emit(key)
        self.bands_changed.emit(get_preset(key).bands)
        self.custom_changed.emit(False)

    def reset_preset(self) -> None:
        self.select_preset(self._preset_key)

    def set_band_gain(self, index: int, gain: float) -> None:
        self.gains.append((index, gain))

    def set_output(self, name: str) -> None:
        self.output_calls.append(name)
        self._output = name
        self.output_changed.emit(name)

    def refresh_sinks(self) -> None:
        self.bootstrap()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled_calls.append(enabled)
        self._running = enabled
        self.state_changed.emit(enabled)

    def set_use_default(self, enabled: bool) -> None:
        self._use_default = enabled
        self.use_default_changed.emit(enabled)

    def set_login_autostart(self, enabled: bool) -> None:
        self.login_autostart_changed.emit(enabled)

    def shutdown(self) -> None:
        self.shutdown_calls += 1


def _sandbox_process_spawning(monkeypatch) -> None:
    """Offscreen tests must never spawn parec against the real system."""

    def _deny_popen(*args, **kwargs):
        raise OSError("parec is not available in offscreen tests")

    monkeypatch.setattr(tap_module.subprocess, "Popen", _deny_popen)


def _window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    _sandbox_process_spawning(monkeypatch)
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    controller = FakeController()
    window = MainWindow(controller)
    qtbot.addWidget(window)
    window.show()
    app.processEvents()
    return controller, window


def test_window_reflects_engine_and_preset(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)

    assert window.windowTitle() == "SonicFX Ultimate"
    assert window._chip.text() == "● Running"
    assert window._power.text() == "Stop engine"
    assert window._stat_gap.value.text() == "145 ms"
    assert window._stat_route.value.text() == "SonicFX"
    assert window._preset_name.text() == "Songs / Music"
    assert len(window._band_rows) == len(get_preset("songs").bands)
    assert window._route_toggle.isChecked() is True


def test_band_slider_calls_controller(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)
    row = window._band_rows[0]
    before = len(controller.gains)

    row.slider.setValue(row.slider.value() + 2)

    assert len(controller.gains) > before
    assert controller.gains[-1][0] == 0
    assert controller.gains[-1][1] == row.slider.value() / 2.0


def test_preset_click_rebuilds_band_rows(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)

    controller.select_preset("movies")
    QApplication.processEvents()

    assert window._preset_name.text() == "Movies / Cinema"
    assert len(window._band_rows) == len(get_preset("movies").bands)
    assert window._preset_cards["movies"].isChecked() is True


def test_power_and_routing_toggles_are_wired(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)

    qtbot.mouseClick(window._power, Qt.MouseButton.LeftButton)
    assert controller.enabled_calls == [False]

    window._route_toggle.setChecked(False)
    assert controller.use_default is False
    assert "normal output" in window._route_hint.text()


def test_easyeffects_bridge_toggle_updates_status(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)
    assert window._bridge_toggle.isChecked() is False

    window._bridge_toggle.setChecked(True)
    QApplication.processEvents()

    assert controller.easyeffects_calls == [True]
    assert window._bridge_toggle.isChecked() is True
    assert "EasyEffects" in window._stat_output.value.toolTip()

    window._bridge_toggle.setChecked(False)
    QApplication.processEvents()

    assert controller.easyeffects_calls == [True, False]
    assert "EasyEffects" not in window._stat_output.value.toolTip()


def test_preview_screenshot_renders(qtbot, monkeypatch, tmp_path) -> None:
    _controller, window = _window(qtbot, monkeypatch, tmp_path)
    path = tmp_path / "window.png"
    assert window.grab().save(str(path)) is True
    assert path.stat().st_size > 10_000


def test_peak_meter_renders_live_levels(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)

    assert window._stat_peak.value.text() == "-∞ dB"  # silence at boot
    controller.meter_changed.emit(0.5, 0.25)
    QApplication.processEvents()

    assert window._meter._levels == pytest.approx((0.5, 0.25))
    assert window._stat_peak.value.text() == "-6.0 dB"
    assert "right -12.0 dB" in window._stat_peak.value.toolTip()

    # A device running above 100 % volume clips the monitor copy; the bar
    # stops at full scale while the readout keeps the honest over-0dB value.
    controller.meter_changed.emit(1.5, 0.4)
    QApplication.processEvents()

    assert window._meter._levels == pytest.approx((1.0, 0.4))
    assert window._stat_peak.value.text() == "+3.5 dB"


from sonicfx.ui.controller import SpatialUiState  # noqa: E402


class SpatialFakeController(FakeController):
    """Fake controller exposing the Linux Virtual Cinema surface."""

    spatial_changed = Signal(object)
    test_signal_changed = Signal(str)
    supports_spatial = True

    def __init__(self) -> None:
        super().__init__()
        self._preset_key = "cinema_spatial"
        self._spatial_enabled = True
        self._spatial_mode = "auto"
        self._spatial_room = "medium"
        self._spatial_amount = 75
        self._spatial_width = 65
        self._spatial_bass = 50
        self._spatial_crossover = 80
        self._spatial_gain_db = 0
        self._spatial_phase = 0
        self._spatial_layout = "7.1"
        self._device_channels = 2
        self.spatial_calls: list[tuple[str, object]] = []
        self._soundtrack_available = True
        self._soundtrack_ready = False
        self._soundtrack_playing = False
        self._soundtrack_headphone = False
        self._soundtrack_preparing = False
        self._soundtrack_monitor_available = True
        self.soundtrack_calls = 0

    @property
    def spatial_enabled(self) -> bool:
        return self._spatial_enabled

    @property
    def spatial_output_channels(self) -> int:
        mode = self._effective_mode()
        if mode == "bass_only":
            if self._device_channels >= 8:
                return 8
            if self._device_channels == 6:
                return 6
            return 2
        if mode == "discrete":
            return 8 if self._device_channels >= 8 else 6
        return 2

    def _effective_mode(self) -> str:
        preset = get_preset(self._preset_key)
        requested = preset.preferred_spatial_mode or self._spatial_mode
        if requested == "auto":
            return "discrete" if self._device_channels >= 6 else "speaker"
        if requested == "discrete" and self._device_channels < 6:
            return "binaural"
        return requested

    def _state(self) -> SpatialUiState:
        preset = get_preset(self._preset_key)
        fixed = preset.preferred_spatial_mode is not None
        effective = self._effective_mode()
        return SpatialUiState(
            enabled=self._spatial_enabled,
            mode=effective if fixed else self._spatial_mode,
            effective_mode=effective,
            room=self._spatial_room,
            amount=self._spatial_amount,
            available=True,
            limiter=True,
            fixed_mode=fixed,
            layout=self._spatial_layout,
            width=self._spatial_width,
            bass=self._spatial_bass,
            output_channels=self.spatial_output_channels,
            device_channels=self._device_channels,
            fallback="",
            device=self._output,
            running=self._running,
            crossover=self._spatial_crossover,
            gain_db=self._spatial_gain_db,
            phase=self._spatial_phase,
            soundtrack_available=self._soundtrack_available,
            soundtrack_ready=self._soundtrack_ready,
            soundtrack_playing=self._soundtrack_playing,
            soundtrack_headphone=self._soundtrack_headphone,
            soundtrack_preparing=self._soundtrack_preparing,
            soundtrack_monitor_available=self._soundtrack_monitor_available,
        )

    def bootstrap(self) -> None:
        super().bootstrap()
        self.spatial_changed.emit(self._state())

    def select_preset(self, key: str) -> None:
        self._preset_key = key
        super().select_preset(key)
        self.spatial_changed.emit(self._state())

    def set_spatial_enabled(self, enabled: bool) -> None:
        self._spatial_enabled = bool(enabled)
        self.spatial_calls.append(("enabled", bool(enabled)))
        self.spatial_changed.emit(self._state())

    def set_spatial_mode(self, mode: str) -> None:
        self._spatial_mode = mode
        self.spatial_calls.append(("mode", mode))
        self.spatial_changed.emit(self._state())

    def set_spatial_room(self, room: str) -> None:
        self._spatial_room = room
        self.spatial_calls.append(("room", room))
        self.spatial_changed.emit(self._state())

    def set_spatial_amount(self, amount: int) -> None:
        self._spatial_amount = int(amount)
        self.spatial_calls.append(("amount", int(amount)))
        self.spatial_changed.emit(self._state())

    def set_spatial_width(self, width: int) -> None:
        self._spatial_width = int(width)
        self.spatial_calls.append(("width", int(width)))
        self.spatial_changed.emit(self._state())

    def set_spatial_bass(self, bass: int) -> None:
        self._spatial_bass = int(bass)
        self.spatial_calls.append(("bass", int(bass)))
        self.spatial_changed.emit(self._state())

    def set_spatial_crossover(self, hz: int) -> None:
        self._spatial_crossover = int(hz)
        self.spatial_calls.append(("crossover", int(hz)))
        self.spatial_changed.emit(self._state())

    def set_spatial_gain_db(self, gain_db: int) -> None:
        self._spatial_gain_db = int(gain_db)
        self.spatial_calls.append(("gain_db", int(gain_db)))
        self.spatial_changed.emit(self._state())

    def set_spatial_phase(self, degrees: int) -> None:
        self._spatial_phase = int(degrees)
        self.spatial_calls.append(("phase", int(degrees)))
        self.spatial_changed.emit(self._state())

    def set_spatial_layout(self, layout: str) -> None:
        self._spatial_layout = layout
        self.spatial_calls.append(("layout", layout))
        self.spatial_changed.emit(self._state())

    def play_test_signal(self) -> None:
        self.spatial_calls.append(("test", None))
        self.test_signal_changed.emit("Playing the stereo direction probe")

    def toggle_soundtrack(self) -> None:
        self.soundtrack_calls += 1
        if self._soundtrack_playing:
            self._soundtrack_playing = False
            self._soundtrack_headphone = False
        elif self._soundtrack_preparing:
            self.test_signal_changed.emit(
                "Still preparing the derived 2-channel HRTF headphone monitor "
                "(headphones recommended). Not 7.1.4 loudspeaker output."
            )
        elif self._soundtrack_ready:
            self._soundtrack_playing = True
            self._soundtrack_headphone = False
        elif self._soundtrack_monitor_available:
            self._soundtrack_preparing = True
            self.test_signal_changed.emit(
                "Preparing the derived 2-channel HRTF headphone monitor for Test "
                "Speakers from the 7.1.4 master (headphones recommended). "
                "Not 7.1.4 loudspeaker output."
            )
        else:
            self.test_signal_changed.emit(
                "Test Speakers reports 6 channel(s); Black Meridian 7.1.4 "
                "playback requires a physical 7.1.4 output with 12 named input "
                "ports, and the derived headphone monitor requires a 2-channel "
                "output. Select a 12-port 7.1.4 device or a 2-channel output for "
                "the headphone monitor."
            )
        self.spatial_changed.emit(self._state())

    def enable_cinema_theatre(self) -> None:
        self.spatial_calls.append(("theatre", None))
        self._preset_key = "cinema_theatre"
        self._spatial_enabled = True
        self._spatial_mode = "auto"
        self._spatial_room = "theatre"
        self._spatial_layout = "7.1.4"
        self._spatial_amount = 90
        self._spatial_width = 85
        self._spatial_bass = 70
        self.spatial_changed.emit(self._state())
        self.preset_changed.emit(self._preset_key)

    def reset_virtual_cinema(self) -> None:
        self.spatial_calls.append(("reset", None))
        self._spatial_enabled = True
        self._spatial_mode = "auto"
        self._spatial_room = "medium"
        self._spatial_amount = 75
        self._spatial_width = 65
        self._spatial_bass = 50
        self._spatial_crossover = 80
        self._spatial_gain_db = 0
        self._spatial_phase = 0
        self._spatial_layout = "7.1"
        self.spatial_changed.emit(self._state())


def _spatial_window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    _sandbox_process_spawning(monkeypatch)
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    controller = SpatialFakeController()
    window = MainWindow(controller)
    qtbot.addWidget(window)
    window.show()
    app.processEvents()
    return controller, window


@pytest.mark.parametrize(
    ("mode", "channels", "enabled", "expected"),
    [
        ("speaker", 2, True, "TRANSAURAL STEREO"),
        ("binaural", 2, True, "HRTF BINAURAL"),
        ("discrete", 8, True, "DISCRETE 7.1 · 8 PHYSICAL CHANNELS"),
        ("discrete", 6, True, "DISCRETE 5.1 · 6 PHYSICAL CHANNELS"),
        ("bass_only", 2, True, "BOTH STEREO CHANNELS · NOT LFE"),
        ("bass_only", 8, True, "MONO BASS → PHYSICAL LFE · OTHER CHANNELS MUTED"),
        ("speaker", 2, False, "VIRTUAL SURROUND OFF"),
    ],
)
def test_stage_caption_matches_the_real_renderer(
    mode, channels, enabled, expected
) -> None:
    caption = stage_caption(mode, channels, enabled)
    assert expected in caption
    if mode == "speaker" and enabled:
        assert "HRTF" not in caption
    if mode == "discrete" and enabled:
        assert "MEASURED" in caption
    if mode == "bass_only" and enabled and channels < 6:
        assert "NOT LFE" in caption
    if mode == "bass_only" and enabled and channels >= 6:
        assert "OTHER CHANNELS MUTED" in caption


def test_cinema_card_visible_and_reflects_state(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    assert card is not None
    assert card.isVisible() is True
    assert card._title.text() == "SONICFX VIRTUAL CINEMA 7.1"
    assert "Transaural stereo" in card._status.text()
    # Two-channel transaural processing must not claim a virtual 8/12-feed bed.
    assert "virtual feeds" not in card._status.text()
    assert card._enable.isChecked() is True
    assert card._amount.value() == 75
    assert card._width.value() == 65
    assert card._bass.value() == 50
    assert card._crossover.value() == 80
    assert card._gain.value() == 0
    assert card._phase.value() == 0
    assert card._crossover.isEnabled() is False
    assert card._gain.isEnabled() is False
    assert card._phase.isEnabled() is False
    assert card._mode.currentData() == "auto"
    assert card._layout.currentData() == "7.1"
    assert card._layout.isEnabled() is False  # binaural-only selector
    assert card._room.currentData() == "medium"
    assert card._room.isEnabled() is True
    assert card._stage.accessibleName() == "Virtual Cinema 7.1 visualiser"
    assert card._stage._mode == "speaker"
    assert card._stage._channels == 2
    assert card._test.isEnabled() is True  # FakeController is running
    assert card.output_combo.count() >= 1
    assert controller.spatial_calls == []


def test_cinema_sink_refresh_does_not_override_the_chosen_output(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    sinks = [
        SinkInfo("alsa_output.test", 1, "Laptop Speakers", True, channels=2),
        SinkInfo("bluez.jbl", 2, "JBL Flip 5", False, channels=2),
    ]

    controller.sinks_changed.emit(sinks)
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    # Rebuilding the shared combo must not look like a user selection.
    assert controller.output_calls == []
    assert controller.output == "alsa_output.test"

    card.output_combo.setCurrentIndex(card.output_combo.findData("bluez.jbl"))
    QApplication.processEvents()
    assert controller.output_calls == ["bluez.jbl"]
    assert controller.output == "bluez.jbl"

    # A later device poll repopulates the list again; the JBL choice stays.
    controller.sinks_changed.emit(sinks)
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    assert controller.output_calls == ["bluez.jbl"]
    assert controller.output == "bluez.jbl"
    assert card.output_combo.currentData() == "bluez.jbl"


def test_controller_output_echo_does_not_save_the_fallback_as_preference(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    sinks = [
        SinkInfo("alsa_output.test", 1, "Laptop Speakers", True, channels=2),
        SinkInfo("bluez.jbl", 2, "Bluetooth Headset", False, channels=2),
    ]
    controller.sinks_changed.emit(sinks)
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    controller.output_calls.clear()

    # The controller moved to a temporary fallback; updating the combo to show
    # it must not bounce back through the Cinema card as a user selection.
    controller._output = "bluez.jbl"
    controller.output_changed.emit("bluez.jbl")
    QApplication.processEvents()

    assert controller.output_calls == []
    assert card.output_combo.currentData() == "bluez.jbl"


def test_cinema_controls_call_controller(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    index = card._mode.findData("binaural")
    card._mode.setCurrentIndex(index)
    QApplication.processEvents()
    assert card._layout.isEnabled() is True
    assert card._stage._mode == "binaural"
    assert "8 virtual feeds" in card._status.text()

    index = card._layout.findData("7.1.4")
    card._layout.setCurrentIndex(index)
    QApplication.processEvents()
    assert "12 virtual feeds" in card._status.text()
    assert "four height feeds" in card._hint.text()
    index = card._room.findData("large")
    card._room.setCurrentIndex(index)
    card._amount.setValue(40)
    card._width.setValue(30)
    card._bass.setValue(80)
    QApplication.processEvents()

    assert ("mode", "binaural") in controller.spatial_calls
    assert ("layout", "7.1.4") in controller.spatial_calls
    assert ("room", "large") in controller.spatial_calls
    assert ("amount", 40) in controller.spatial_calls
    assert ("width", 30) in controller.spatial_calls
    assert ("bass", 80) in controller.spatial_calls
    assert card._amount_value.text() == "40%"
    assert card._width_value.text() == "30%"
    assert card._bass_value.text() == "80%"
    assert "HRTF binaural" in card._status.text()
    assert "estimated" in card._hint.text()


def test_cinema_drag_previews_bass_without_intermediate_graph_restarts(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    controller.spatial_calls.clear()
    card._bass.setSliderDown(True)
    for amount in (60, 70, 85, 100):
        card._bass.setSliderPosition(amount)
        assert card._bass_value.text() == f"{amount}%"
    controller.spatial_changed.emit(controller._state())
    assert card._bass_value.text() == "100%"
    assert controller.spatial_calls == []
    card._bass.setSliderDown(False)
    assert controller.spatial_calls == [("bass", 100)]


def test_cinema_theatre_button_applies_the_scene(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    assert card._room.findData("theatre") >= 0
    assert card._stage._theatre is False

    card._theatre.click()
    QApplication.processEvents()

    assert ("theatre", None) in controller.spatial_calls
    assert controller._preset_key == "cinema_theatre"
    assert card._room.currentData() == "theatre"
    assert card._layout.currentData() == "7.1.4"
    assert card._amount.value() == 90
    assert card._width.value() == 85
    assert card._bass.value() == 70
    assert card._stage._theatre is True
    assert "theatre hall" in card._status.text()
    assert "Cinema Theatre hall" in card._hint.text()
    assert "Cinema Theatre is active" in card._theatre.toolTip()


def test_cinema_enable_toggle_and_reset(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    card._enable.setChecked(False)
    QApplication.processEvents()
    assert ("enabled", False) in controller.spatial_calls
    assert "Virtual surround off" in card._status.text()
    assert card._amount.isEnabled() is False

    card._reset.click()
    QApplication.processEvents()
    assert ("reset", None) in controller.spatial_calls
    assert card._enable.isChecked() is True
    assert card._amount.value() == 75
    assert card._layout.currentData() == "7.1"


def test_cinema_card_stays_visible_for_tonal_preset(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    assert card.isVisible() is True

    controller.select_preset("movies")
    QApplication.processEvents()

    # Presets no longer hide or gate the cinema stage.
    assert card.isVisible() is True
    assert card._enable.isChecked() is True
    assert "Virtual Cinema" not in card._status.text()  # status text, not title


def test_headphones_preset_pins_binaural_mode(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    controller.select_preset("headphones")
    QApplication.processEvents()

    assert card.isVisible() is True
    assert card._mode.currentData() == "binaural"
    assert card._mode.isEnabled() is False
    assert "HRTF binaural" in card._status.text()
    assert "pinned" in card._mode.toolTip().lower()


def test_cinema_discrete_status_is_truthful(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    controller._device_channels = 8
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()

    assert "DISCRETE 7.1" in card._status.text()
    assert "8 physical channels" in card._status.text()
    assert "measured" in card._status.text()
    assert card._stage._mode == "discrete"
    assert card._stage._channels == 8
    assert "8 real channels" in card._hint.text()
    assert card._layout.isEnabled() is False


def test_cinema_bass_only_stereo_is_truthful(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    index = card._mode.findData("bass_only")
    card._mode.setCurrentIndex(index)
    QApplication.processEvents()

    assert ("mode", "bass_only") in controller.spatial_calls
    assert "BASS ONLY" in card._status.text()
    assert "both stereo channels" in card._status.text()
    assert "LFE-derived" in card._status.text()
    assert "physical LFE" not in card._status.text()
    assert card._stage._mode == "bass_only"
    assert card._stage._channels == 2
    # Only the controls the renderer actually uses stay live.
    assert card._crossover.isEnabled() is True
    assert card._gain.isEnabled() is True
    assert card._phase.isEnabled() is True
    assert card._bass.isEnabled() is True
    assert card._amount.isEnabled() is False
    assert card._width.isEnabled() is False
    assert card._layout.isEnabled() is False
    assert card._room.isEnabled() is False
    assert card._crossover_value.text() == "80 Hz"
    assert card._gain_value.text() == "0 dB"
    assert card._phase_value.text() == "0°"
    hint = card._hint.text()
    assert "4th-order Linkwitz-Riley" in hint
    assert "dual-mono" in hint
    assert "not a discrete LFE" in hint


def test_cinema_bass_only_multichannel_reports_physical_lfe(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    controller._device_channels = 8
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()

    index = card._mode.findData("bass_only")
    card._mode.setCurrentIndex(index)
    QApplication.processEvents()

    assert "BASS ONLY" in card._status.text()
    assert "physical LFE" in card._status.text()
    assert "8-channel device" in card._status.text()
    assert card._stage._mode == "bass_only"
    assert card._stage._channels == 8
    assert card._amount.isEnabled() is False
    hint = card._hint.text()
    assert "real LFE channel" in hint
    assert "other 7 physical channels are muted" in hint
    assert "not decoded" in hint


def test_cinema_bass_only_controls_emit_and_format(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    index = card._mode.findData("bass_only")
    card._mode.setCurrentIndex(index)
    card._crossover.setValue(120)
    card._gain.setValue(-6)
    card._phase.setValue(90)
    card._bass.setValue(80)
    QApplication.processEvents()

    assert ("crossover", 120) in controller.spatial_calls
    assert ("gain_db", -6) in controller.spatial_calls
    assert ("phase", 90) in controller.spatial_calls
    assert ("bass", 80) in controller.spatial_calls
    assert card._crossover_value.text() == "120 Hz"
    assert card._gain_value.text() == "-6 dB"
    assert card._phase_value.text() == "90°"
    assert "120 Hz" in card._hint.text()
    assert "+-6 dB" not in card._hint.text()  # formatting is signed once
    assert "-6 dB" in card._hint.text()


def test_cinema_bass_only_stage_paints_a_mono_plan(
    qtbot, monkeypatch, tmp_path
) -> None:
    _controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    index = card._mode.findData("bass_only")
    card._mode.setCurrentIndex(index)
    QApplication.processEvents()
    stage = card._stage

    import numpy as np

    from sonicfx.dsp.cinema import CinemaSnapshot

    snapshot = CinemaSnapshot(
        seq=11,
        source="stereo-estimate",
        activities=(0.2, 0.1, 0.2, 0.9, 0.1, 0.1, 0.1, 0.0),
        mapped=(True,) * 8,
        direction=(0.0, 0.0),
        spread=0.0,
        level=(0.7, 0.7),
        bands=(0.3, 0.9, 0.2),
        spectrum=np.zeros(64, dtype=np.float32),
        waveform=np.zeros(64, dtype=np.float32),
        transient=0.6,
        correlation=1.0,
        silent=False,
        clipped=False,
        device_channels=2,
    )
    stage.set_snapshot(snapshot)
    QApplication.processEvents()

    assert stage._mode == "bass_only"
    # The plan must not pretend eight surround feeds exist in bass-only mode.
    assert stage._channels == 2
    path = tmp_path / "bass-only.png"
    assert stage.grab().save(str(path)) is True
    assert path.stat().st_size > 1_000


def test_cinema_soundtrack_button_states_and_suspends_analysers(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    # On a physical two-channel output the first click prepares the derived
    # 2-channel HRTF monitor; the button is never a dead control.
    assert card._soundtrack.isVisible() is True
    assert card._soundtrack.isEnabled() is True
    assert card._soundtrack.text() == "Play Black Meridian · HRTF monitor"
    assert "Derived 2-channel HRTF headphone monitor" in card._soundtrack.toolTip()
    assert "Not 7.1.4 loudspeaker output" in card._soundtrack.toolTip()
    assert card._stage.isHidden() is False
    assert card._hint.isHidden() is False
    assert card._test.isEnabled() is True

    qtbot.mouseClick(card._soundtrack, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert controller.soundtrack_calls == 1
    assert controller._soundtrack_playing is False
    assert controller._soundtrack_preparing is True
    assert card._soundtrack.text() == "Preparing headphone monitor…"
    assert card._soundtrack.isEnabled() is True
    assert "not 7.1.4" in card._soundtrack.toolTip()
    assert card._test_message.isVisible() is True
    assert "Preparing the derived 2-channel HRTF headphone monitor" in (
        card._test_message.text()
    )
    # Repeated clicks keep waiting instead of restarting the render.
    qtbot.mouseClick(card._soundtrack, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert controller.soundtrack_calls == 2
    assert controller._soundtrack_preparing is True
    assert "Still preparing" in card._test_message.text()

    # Once prepared, the derived monitor plays with an explicit non-7.1.4 label
    # and suspends the stereo-only analysers.
    controller._soundtrack_preparing = False
    controller._soundtrack_playing = True
    controller._soundtrack_headphone = True
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    assert card._soundtrack.text() == "Stop Black Meridian"
    assert "derived 2-channel HRTF headphone monitor" in card._soundtrack.toolTip()
    assert "Black Meridian · 2-ch HRTF monitor" in card._status.text()
    assert "not 7.1.4 output" in card._status.text()
    assert card._stage.isHidden() is True
    assert card._hint.isHidden() is True
    assert card._test.isEnabled() is False
    assert window._soundtrack_playing is True
    assert window._wave_target() == ""
    assert window._cinema_target() is None
    assert not window._wave_card._stage._timer.isActive()

    qtbot.mouseClick(card._soundtrack, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert controller.soundtrack_calls == 3
    assert controller._soundtrack_playing is False
    assert controller._soundtrack_headphone is False
    assert card._soundtrack.text() == "Play Black Meridian · HRTF monitor"
    assert card._stage.isHidden() is False
    assert card._hint.isHidden() is False
    assert card._test.isEnabled() is True
    assert window._soundtrack_playing is False
    assert window._wave_target() == "alsa_output.test.monitor"
    assert window._cinema_target() is not None
    assert window._wave_card._stage._timer.isActive()

    # A verified 12-port 7.1.4 output keeps the honest direct-playback path.
    controller._soundtrack_monitor_available = False
    controller._soundtrack_ready = True
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    assert card._soundtrack.text() == "Play Black Meridian · 7.1.4"
    assert "Direct 12-channel playback" in card._soundtrack.toolTip()
    qtbot.mouseClick(card._soundtrack, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert controller.soundtrack_calls == 4
    assert controller._soundtrack_playing is True
    assert controller._soundtrack_headphone is False
    assert card._soundtrack.text() == "Stop Black Meridian"
    assert "Black Meridian · 7.1.4 · 12 discrete channels" in card._status.text()
    assert card._stage.isHidden() is True
    assert card._hint.isHidden() is True
    assert card._test.isEnabled() is False
    assert window._soundtrack_playing is True
    assert window._wave_target() == ""
    assert window._cinema_target() is None


def test_call_mode_offers_explicit_bluetooth_switch_instead_of_play(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card
    state = controller._state()
    controller.spatial_changed.emit(replace(state, bluetooth_call=True))
    assert card._music_profile.isVisible()
    assert card._soundtrack.isHidden()
    assert "A2DP" in card._status.text()
    with qtbot.waitSignal(card.music_profile_requested):
        qtbot.mouseClick(card._music_profile, Qt.MouseButton.LeftButton)
    assert controller.soundtrack_calls == 0
    controller.spatial_changed.emit(state)
    assert card._music_profile.isHidden()
    assert card._soundtrack.isVisible()


def test_cinema_soundtrack_button_is_hidden_without_the_print(
    qtbot, monkeypatch, tmp_path
) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    controller._soundtrack_available = False
    controller._soundtrack_ready = False
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    assert card._soundtrack.isHidden() is True

    controller._soundtrack_available = True
    controller.spatial_changed.emit(controller._state())
    QApplication.processEvents()
    assert card._soundtrack.isHidden() is False


def test_cinema_audio_test_shows_message(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    card = window._cinema_card

    card._test.click()
    QApplication.processEvents()

    assert ("test", None) in controller.spatial_calls
    assert card._test_message.isVisible() is True
    assert "direction probe" in card._test_message.text()


def test_cinema_stage_paints_a_snapshot(qtbot, monkeypatch, tmp_path) -> None:
    _controller, window = _spatial_window(qtbot, monkeypatch, tmp_path)
    stage = window._cinema_card._stage

    import numpy as np

    from sonicfx.dsp.cinema import CinemaSnapshot

    snapshot = CinemaSnapshot(
        seq=7,
        source="stereo-estimate",
        activities=(0.9, 0.1, 0.4, 0.2, 0.3, 0.2, 0.1, 0.0),
        mapped=(True,) * 8,
        direction=(-0.4, 0.8),
        spread=0.35,
        level=(0.6, 0.5),
        bands=(0.2, 0.8, 0.4),
        spectrum=np.zeros(64, dtype=np.float32),
        waveform=np.zeros(64, dtype=np.float32),
        transient=0.5,
        correlation=0.2,
        silent=False,
        clipped=False,
        device_channels=2,
    )
    stage.set_snapshot(snapshot)
    QApplication.processEvents()

    assert stage._snapshot.seq == 7
    assert stage._snapshot.activities[0] == pytest.approx(0.9)
    path = tmp_path / "cinema.png"
    assert stage.grab().save(str(path)) is True
    assert path.stat().st_size > 1_000


def test_shutdown_runs_once_on_every_exit_path(qtbot, monkeypatch, tmp_path) -> None:
    controller, window = _window(qtbot, monkeypatch, tmp_path)

    window.shutdown()  # explicit quit / aboutToQuit path
    window.shutdown()  # idempotent repeat
    window.close()  # closeEvent path
    QApplication.processEvents()

    assert controller.shutdown_calls == 1
