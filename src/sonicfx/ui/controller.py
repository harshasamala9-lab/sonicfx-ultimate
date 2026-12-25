"""GUI ↔ engine controller.

Owns the only mutable UI state, persists it with :class:`QSettings`, debounces
DSP edits into supervised restarts, and keeps system-wide routing safe:

* routing is only attempted after the chain is running and wired;
* the previous default sink is restored on stop, routing-off, apply failure,
  app exit, and after a crash at next launch;
* engine work runs in a worker thread, so the window never blocks on PipeWire;
* a second background worker reads a passive ``*.monitor`` capture of the
  active output device and drives the live Peak meter (never the audio path).
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import (
    QMetaObject,
    QObject,
    QSettings,
    QThread,
    QTimer,
    Qt,
    Signal,
    Slot,
)

from sonicfx import autostart
from sonicfx.audio import monitor as monitor_module
from sonicfx.audio.engine import Engine, EngineStatus
from sonicfx.audio.test_signal import TestSignalError, TestSignalPlayer, soundtrack_path
from sonicfx.dsp.filters import BiquadBand, FilterKind
from sonicfx.logging_setup import get_logger
from sonicfx.pipewire import easyeffects as easyeffects_module
from sonicfx.pipewire import tap as tap_module
from sonicfx.pipewire.backup import create_bass_only_backup
from sonicfx.pipewire.chain import ChainSpec
from sonicfx.pipewire.easyeffects import EasyEffectsError
from sonicfx.pipewire.routing import DefaultSinkRouter, RoutingError
from sonicfx.pipewire.spatial import (
    BASS_ONLY_CROSSOVER_DEFAULT_HZ,
    BASS_ONLY_CROSSOVER_MAX_HZ,
    BASS_ONLY_CROSSOVER_MIN_HZ,
    BASS_ONLY_GAIN_MAX_DB,
    BASS_ONLY_GAIN_MIN_DB,
    BASS_ONLY_PHASE_MAX_DEG,
    RoomSize,
    SpatialLayout,
    SpatialMode,
    SpatialSpec,
    find_sofa_file,
    infer_spatial_mode,
    limiter_available,
)
from sonicfx.pipewire.tap import LevelTap, TapError
from sonicfx.pipewire.wiring import SinkInfo, default_sink_name, list_sinks, switch_to_music_profile
from sonicfx.profiles.presets import DEFAULT_PRESET_KEY, get_preset, preset_keys

log = get_logger("ui.controller")

_SHAPED = frozenset({FilterKind.PEAKING, FilterKind.LOW_SHELF, FilterKind.HIGH_SHELF})
_GAIN_LIMIT_DB = 12.0
_DEBOUNCE_MS = 300
# When EasyEffects adds its bass plugins, leave headroom so the two stages do
# not stack into a boomy or clipped low end.
_BRIDGE_BASS_SCALE = 0.5
_BRIDGE_GAIN_CUT_DB = -3.0

# Peak meter: held-peak display semantics (dB domain).
_PEAK_FLOOR_DB = -60.0
_PEAK_DECAY_DB_PER_S = 10.0
_METER_TICK_MS = 100
_DEVICE_POLL_MS = 4_000
_TEST_POLL_MS = 250


def _amp_to_db(amplitude: float) -> float:
    return _PEAK_FLOOR_DB if amplitude <= 0.0 else max(
        _PEAK_FLOOR_DB, 20.0 * math.log10(amplitude)
    )


def _db_to_amp(db: float) -> float:
    return 0.0 if db <= _PEAK_FLOOR_DB else 10.0 ** (db / 20.0)


def _is_headset_sink(sink: SinkInfo) -> bool:
    """True for a headphone/headset (including Bluetooth earbuds)."""
    form_factor = (sink.form_factor or "").lower()
    icon_name = (sink.icon_name or "").lower()
    name = (sink.name or "").lower()
    api = (sink.api or "").lower()
    return (
        form_factor
        in {"headset", "headphone", "headphones", "hands-free", "earbud", "earbuds"}
        or icon_name.startswith(("audio-headset", "audio-headphones"))
        or name.startswith("bluez_output.")
        or api == "bluez5"
    )


def _fallback_sink(
    selectable: list[SinkInfo],
    *,
    newly_available: set[str] | None = None,
    current: str = "",
) -> str:
    """Pick a safe temporary output while the saved preference is absent.

    A newly published headset (AirPods often register after boot) wins over a
    stale built-in default.  With no new headset, follow a changed physical
    default; while following an unchanged default, stay on ``current``.
    """
    if not selectable:
        return ""
    if newly_available:
        for sink in selectable:
            if sink.name in newly_available and _is_headset_sink(sink):
                return sink.name
    default = next((sink.name for sink in selectable if sink.is_default), "")
    if current:
        return default if default and default != current else current
    if default:
        return default
    for sink in selectable:
        if _is_headset_sink(sink):
            return sink.name
    return selectable[0].name


def _bridge_result_wired(result: object) -> bool:
    """Whether an EasyEffects bridge result verified its live output links.

    Test doubles may return ``None``/omit the field; treat that as wired so the
    controller's explicit availability checks remain authoritative there.
    """
    return bool(getattr(result, "wired", True))


@dataclass(frozen=True)
class SpatialUiState:
    """Everything the window needs to present spatial processing honestly."""

    enabled: bool
    mode: str
    effective_mode: str
    room: str
    amount: int
    available: bool
    limiter: bool
    #: The active preset owns the mode (for example the Headphones preset is
    #: always binaural).  The window disables the mode selector in that case.
    fixed_mode: bool = False
    #: Virtual bed used by binaural mode: ``"7.1.4"`` or ``"7.1"``.
    layout: str = "7.1"
    #: Continuous virtual-cinema controls, 0..100.
    width: int = 65
    bass: int = 50
    #: Physical playback channels the graph will produce (2, 6 or 8).
    output_channels: int = 2
    #: Channel count reported by the selected output device.
    device_channels: int = 2
    #: Why the requested mode was reduced to the effective mode.
    fallback: str = ""
    device: str = ""
    running: bool = False
    #: Dedicated bass-only controls (ignored by the other modes).
    crossover: int = int(BASS_ONLY_CROSSOVER_DEFAULT_HZ)
    gain_db: int = 0
    phase: int = 0
    #: The bridge is available and wired; physical LFE bypasses it.
    easyeffects_bridge: bool = False
    #: True when bass-only is being sent to a real 6/8-channel LFE port.
    physical_lfe: bool = False
    soundtrack_available: bool = False
    soundtrack_ready: bool = False
    soundtrack_playing: bool = False
    soundtrack_headphone: bool = False
    soundtrack_preparing: bool = False
    soundtrack_monitor_available: bool = False
    bluetooth_call: bool = False

    @property
    def effective_label(self) -> str:
        return SpatialMode(self.effective_mode).label

    @property
    def discrete(self) -> bool:
        return self.effective_mode == SpatialMode.DISCRETE.value

    @property
    def bass_only(self) -> bool:
        return self.effective_mode == SpatialMode.BASS_ONLY.value


class EngineWorker(QObject):
    """Runs blocking engine calls off the GUI thread (one operation at a time)."""

    status_ready = Signal(object)
    failed = Signal(str, object)
    music_profile_finished = Signal(str, str)
    devices_ready = Signal(int, object)

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self._engine = engine

    @Slot(object, object)
    def start(self, spec: ChainSpec, output: str) -> None:
        try:
            self.status_ready.emit(self._engine.start(spec, output=output))
        except Exception as exc:  # noqa: BLE001 - boundary; report, never crash Qt
            log.exception("engine start failed")
            self.failed.emit(str(exc), self._engine.status())

    @Slot(object, object)
    def apply(self, spec: ChainSpec, output: str) -> None:
        try:
            self.status_ready.emit(self._engine.apply(spec, output=output))
        except Exception as exc:  # noqa: BLE001
            log.exception("engine apply failed")
            self.failed.emit(str(exc), self._engine.status())

    @Slot()
    def bypass(self) -> None:
        try:
            self.status_ready.emit(self._engine.bypass())
        except Exception as exc:  # noqa: BLE001
            log.exception("engine stop failed")
            self.failed.emit(str(exc), self._engine.status())

    @Slot(object)
    def switch_to_music(self, sink: SinkInfo) -> None:
        try:
            switch_to_music_profile(sink)
        except Exception as exc:  # noqa: BLE001 - report failures across the worker boundary
            self.music_profile_finished.emit(sink.name, str(exc))
        else:
            self.music_profile_finished.emit(sink.name, "")

    @Slot(int)
    def scan_devices(self, revision: int) -> None:
        try:
            sinks = list_sinks()
        except Exception:  # noqa: BLE001 - don't take down the Qt worker on a bad dump
            log.exception("could not scan output devices")
            sinks = None
        self.devices_ready.emit(revision, sinks)

    @Slot()
    def shutdown(self) -> None:
        self._engine.shutdown()


class MeterWorker(QThread):
    """Background monitor reader for the live Peak meter.

    One attempt owns one :class:`LevelTap` on a ``*.monitor`` source. The loop
    asks a provider for the current target (empty = meter off), captures it,
    emits peaks, and restarts with a fresh tap when the stream ends, when the
    target disappears, or when :meth:`refresh` signals a routing change. The
    GUI thread only ever sees :attr:`levels`, as raw amplitudes.
    """

    levels = Signal(float, float)

    READ_TIMEOUT_S = 0.15
    RETRY_DELAY_S = 0.75
    IDLE_WAIT_S = 0.2
    MIN_LIFETIME_S = 1.0  # shorter means the capture failed to start

    def __init__(
        self,
        target_provider,
        tap_factory=LevelTap,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._target_provider = target_provider
        self._tap_factory = tap_factory
        self._refresh = threading.Event()
        self._stop = threading.Event()

    def refresh(self) -> None:
        """Restart the capture: the chain, output device or state changed."""
        self._refresh.set()

    def stop(self) -> None:
        """Stop the loop; pair with :meth:`wait` from the caller."""
        self._stop.set()
        self._refresh.set()

    def run(self) -> None:
        capturing = False
        while True:
            if self._stop.is_set():
                break
            target = self._target_provider()
            if not target:
                self._refresh.clear()
                if capturing:
                    capturing = False  # one final drain-to-zero, then silence
                    self.levels.emit(0.0, 0.0)
                if self._stop.wait(self.IDLE_WAIT_S):
                    break
                continue
            self._refresh.clear()
            started = time.monotonic()
            try:
                tap = self._tap_factory(target)
                tap.start()
            except TapError as exc:
                log.warning("peak meter target %r unavailable: %s", target, exc)
                self.levels.emit(0.0, 0.0)
                if self._stop.wait(self.RETRY_DELAY_S):
                    break
                continue
            capturing = True
            try:
                outcome = self._drain(tap, target)
            except Exception:  # noqa: BLE001 - the meter must never crash Qt
                log.exception("peak meter drain failed")
                self.levels.emit(0.0, 0.0)
                outcome = "dead"
            lifetime = time.monotonic() - started
            tap.stop()
            if outcome == "stop":
                break
            backoff = 0.0 if lifetime >= self.MIN_LIFETIME_S else self.RETRY_DELAY_S
            if backoff and self._stop.wait(backoff):
                break
        self.levels.emit(0.0, 0.0)

    def _drain(self, tap: LevelTap, target: str) -> str:
        """Read one tap until stop/refresh/target-change/stream end."""
        while True:
            if self._stop.is_set():
                return "stop"
            if self._refresh.is_set():
                self._refresh.clear()
                return "refresh"
            # A refresh can be consumed while the capture is still starting;
            # compare the target itself so a device change is never lost and
            # the meter cannot keep reading the old device's monitor.
            current = self._target_provider()
            if not current or current != target:
                return "retarget"
            levels = tap.read(timeout=self.READ_TIMEOUT_S)
            if levels is None:
                self.levels.emit(0.0, 0.0)  # stream is over: drain the bar
                return "dead"
            self.levels.emit(levels[0], levels[1])


class Controller(QObject):
    """Application controller; the window only reads and calls this surface."""

    start_requested = Signal(object, object)
    apply_requested = Signal(object, object)
    bypass_requested = Signal()
    _music_profile_requested = Signal(object)
    _scan_requested = Signal(int)

    status_changed = Signal(object)
    error = Signal(str)
    state_changed = Signal(bool)
    busy_changed = Signal(bool)
    meter_changed = Signal(float, float)

    preset_changed = Signal(str)
    bands_changed = Signal(object)
    custom_changed = Signal(bool)
    sinks_changed = Signal(object)
    output_changed = Signal(str)
    route_changed = Signal(bool)
    use_default_changed = Signal(bool)
    login_autostart_changed = Signal(bool)
    easyeffects_changed = Signal(bool)
    spatial_changed = Signal(object)
    test_signal_changed = Signal(str)
    _monitor_prepared = Signal(int, str)

    def __init__(
        self,
        engine: Engine | None = None,
        settings: QSettings | None = None,
        router: DefaultSinkRouter | None = None,
        *,
        test_player: TestSignalPlayer | None = None,
        backup_root: Path | str | None = None,
        start_stopped: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings or QSettings("SonicFX", "SonicFX Ultimate")
        self._engine = engine or Engine()
        self._router = router or DefaultSinkRouter()
        self._test_player = test_player or TestSignalPlayer()
        self._soundtrack_serial: int | None = None
        self._soundtrack_headphone = False
        self._monitor_pending_serial: int | None = None
        self._monitor_pending_name = ""
        self._monitor_cancel = threading.Event()
        self._monitor_generation = 0
        self._soundtrack_available = soundtrack_path() is not None
        self._backup_root = Path(backup_root) if backup_root is not None else None
        self._recover_stale_route()

        self._preset_key = self._read_str("preset", "songs")
        if self._preset_key not in preset_keys():
            self._preset_key = DEFAULT_PRESET_KEY
        self._bands = self._load_bands(self._preset_key)
        saved_output = self._read_str("output_device", "")
        # Never boot pointing the chain at a SonicFX/EasyEffects virtual sink:
        # that was how EasyEffects ended up wired back into its own input.
        self._output = (
            saved_output
            if easyeffects_module.is_physical_output(saved_output)
            else ""
        )
        # Remember the device the user last chose.  Bluetooth sinks appear a
        # moment after the app starts, so the first scan may only see the
        # laptop.  Keeping the preference lets the device poll return to the
        # earbuds as soon as PipeWire publishes them instead of silently
        # staying on the fallback output.
        self._preferred_output = self._output
        self._output_fallback = False
        self._use_default = self._read_bool("use_as_default", True)
        self._easyeffects_bridge = self._read_bool("easyeffects_bridge", False)
        self._bridge_was_available = False
        self._bridge_ready = False
        self._auto_start = not start_stopped and self._read_bool("auto_start_engine", True)
        self._login_autostart = autostart.is_enabled()
        mode = self._read_str("spatial_mode", SpatialMode.AUTO.value)
        self._spatial_mode = (
            mode if mode in {item.value for item in SpatialMode} else SpatialMode.AUTO.value
        )
        room = self._read_str("spatial_room", RoomSize.MEDIUM.value)
        self._spatial_room = (
            room if room in {item.value for item in RoomSize} else RoomSize.MEDIUM.value
        )
        self._spatial_enabled = self._read_bool("virtual_cinema_enabled", True)
        self._spatial_amount = max(0, min(100, self._read_int("spatial_amount", 75)))
        self._spatial_width = max(0, min(100, self._read_int("spatial_width", 65)))
        self._spatial_bass = max(0, min(100, self._read_int("spatial_bass", 50)))
        self._spatial_crossover = max(
            int(BASS_ONLY_CROSSOVER_MIN_HZ),
            min(
                int(BASS_ONLY_CROSSOVER_MAX_HZ),
                self._read_int(
                    "spatial_crossover", int(BASS_ONLY_CROSSOVER_DEFAULT_HZ)
                ),
            ),
        )
        self._spatial_gain_db = max(
            int(BASS_ONLY_GAIN_MIN_DB),
            min(
                int(BASS_ONLY_GAIN_MAX_DB),
                self._read_int("spatial_gain_db", 0),
            ),
        )
        self._spatial_phase = max(
            0,
            min(
                int(BASS_ONLY_PHASE_MAX_DEG),
                self._read_int("spatial_phase", 0),
            ),
        )
        layout = self._read_str("spatial_layout", SpatialLayout.SURROUND_71.value)
        self._spatial_layout = (
            layout
            if layout in {item.value for item in SpatialLayout}
            else SpatialLayout.SURROUND_71.value
        )
        self._sinks: list[SinkInfo] = []
        self._sink_signature: tuple[tuple[object, ...], ...] | None = None
        self._sofa_path = find_sofa_file()
        self._limiter_installed = limiter_available()

        self._running = False
        self._busy = False
        self._pending_apply = False
        self._route_active = False
        self._status: EngineStatus = self._engine.status()
        self._shutdown = False

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(_DEBOUNCE_MS)
        self._debounce.timeout.connect(self._apply_now)

        self._thread = QThread(self)
        self._worker = EngineWorker(self._engine)
        self._worker.moveToThread(self._thread)
        self._worker.status_ready.connect(self._on_status)
        self._worker.failed.connect(self._on_failed)
        self._scan_revision = 0
        self._scan_pending = False
        self._scan_requested.connect(self._worker.scan_devices)
        self._worker.devices_ready.connect(self._on_devices_ready)
        self._music_profile_pending = False
        self._music_profile_requested.connect(self._worker.switch_to_music)
        self._worker.music_profile_finished.connect(self._on_music_profile_finished)
        self.start_requested.connect(
            self._worker.start, Qt.ConnectionType.QueuedConnection
        )
        self.apply_requested.connect(
            self._worker.apply, Qt.ConnectionType.QueuedConnection
        )
        self.bypass_requested.connect(
            self._worker.bypass, Qt.ConnectionType.QueuedConnection
        )
        self._thread.start()

        # Live peak meter: a separate worker reads a passive *.monitor* copy of
        # the active output device; the held-peak state and smoothing live here.
        self._peak_db = (_PEAK_FLOOR_DB, _PEAK_FLOOR_DB)
        self._meter_worker = MeterWorker(self._meter_target)
        self._meter_worker.levels.connect(self._on_meter_levels)
        self._meter_worker.start()
        self._meter_tick = QTimer(self)
        self._meter_tick.setInterval(_METER_TICK_MS)
        self._meter_tick.timeout.connect(self._decay_and_emit)

        # Hot-plug/unplug watcher: refresh the selectable sinks without the
        # user pressing Refresh, and rebuild the graph when the selected
        # device's channel count changes (stereo ↔ 5.1/7.1).
        self._device_poll = QTimer(self)
        self._device_poll.setInterval(_DEVICE_POLL_MS)
        self._device_poll.timeout.connect(self._poll_devices)

        self._test_poll = QTimer(self)
        self._test_poll.setInterval(_TEST_POLL_MS)
        self._test_poll.timeout.connect(self._poll_test_signal)
        self._monitor_prepared.connect(
            self._on_monitor_prepared, Qt.ConnectionType.QueuedConnection
        )

    # -- read-only state for the window ------------------------------------
    @property
    def preset_key(self) -> str:
        return self._preset_key

    @property
    def bands(self) -> tuple[BiquadBand, ...]:
        return self._bands

    @property
    def output(self) -> str:
        return self._output

    @property
    def easyeffects_bridge(self) -> bool:
        return self._easyeffects_bridge

    @property
    def easyeffects_available(self) -> bool:
        """EasyEffects is running and exposes its virtual output sink."""
        return any(
            sink.name == easyeffects_module.SINK_NAME for sink in self._sinks
        )

    @property
    def bridge_active(self) -> bool:
        """The bridge is enabled, configured, and its sink currently exists."""
        return (
            self._easyeffects_bridge
            and self._bridge_ready
            and self.easyeffects_available
        )

    @property
    def physical_lfe_active(self) -> bool:
        """Whether bass-only has a genuine physical LFE output.

        EasyEffects exposes a stereo sink. A real 5.1/7.1 bass-only graph
        therefore bypasses that stereo bridge and is wired directly to the
        selected device so its LFE channel is not collapsed or lost. Stereo
        devices use the LFE-derived mono bass fold-down instead.
        """
        return (
            self._spatial_enabled
            and self.spatial_effective_mode is SpatialMode.BASS_ONLY
            and self.spatial_output_channels in (6, 8)
        )

    @property
    def bridge_routed(self) -> bool:
        """True when SonicFX audio currently travels through EasyEffects."""
        return self.bridge_active and not self.physical_lfe_active

    @property
    def effective_output(self) -> str:
        """Where the SonicFX chain is wired, after the optional bridge."""
        if self.bridge_routed:
            return easyeffects_module.SINK_NAME
        return self._output

    @property
    def use_default(self) -> bool:
        return self._use_default

    @property
    def running(self) -> bool:
        return self._running

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def status(self) -> EngineStatus:
        return self._status

    @property
    def route_active(self) -> bool:
        return self._route_active

    @property
    def meter_peak_db(self) -> tuple[float, float]:
        """Held peak levels in dBFS (L, R); ``-60`` means digital silence."""
        return self._peak_db

    # -- Cinema Spatial (Linux only; Windows controller omits this surface) --
    @property
    def supports_spatial(self) -> bool:
        return True

    @property
    def spatial_mode(self) -> str:
        return self._spatial_mode

    @property
    def spatial_room(self) -> str:
        return self._spatial_room

    @property
    def spatial_amount(self) -> int:
        return self._spatial_amount

    @property
    def spatial_layout(self) -> str:
        return self._spatial_layout

    @property
    def spatial_enabled(self) -> bool:
        return self._spatial_enabled

    @property
    def spatial_width(self) -> int:
        return self._spatial_width

    @property
    def spatial_bass(self) -> int:
        return self._spatial_bass

    @property
    def spatial_crossover(self) -> int:
        return self._spatial_crossover

    @property
    def spatial_gain_db(self) -> int:
        return self._spatial_gain_db

    @property
    def spatial_phase(self) -> int:
        return self._spatial_phase

    @property
    def spatial_available(self) -> bool:
        """A SOFA HRTF file is present (needed by binaural mode)."""
        return self._sofa_path is not None

    @property
    def device_channels(self) -> int:
        sink = next((item for item in self._sinks if item.name == self._output), None)
        return int(sink.channels) if sink is not None else 2

    @property
    def spatial_effective_mode(self) -> SpatialMode:
        """Resolve the requested mode against the real device and assets."""
        sink = next((item for item in self._sinks if item.name == self._output), None)
        channels = int(sink.channels) if sink is not None else 2
        preset_mode = get_preset(self._preset_key).preferred_spatial_mode
        requested = preset_mode if preset_mode is not None else self._spatial_mode
        if requested == SpatialMode.AUTO.value:
            mode = infer_spatial_mode(
                icon_name=sink.icon_name if sink is not None else "",
                form_factor=sink.form_factor if sink is not None else "",
                node_name=sink.name if sink is not None else "",
                channels=channels,
            )
        else:
            mode = SpatialMode(requested)
        if mode is SpatialMode.DISCRETE and (channels < 6 or self.bridge_active):
            mode = (
                SpatialMode.BINAURAL
                if self._sofa_path is not None
                else SpatialMode.SPEAKER
            )
        if mode is SpatialMode.BINAURAL and self._sofa_path is None:
            mode = SpatialMode.SPEAKER
        return mode

    @property
    def spatial_output_channels(self) -> int:
        """Physical channels the rendered graph will produce.

        Bass-only uses the real LFE channel only when the selected device
        genuinely exposes 6 or 8 channels.  Every stereo/unknown device gets
        the dual-mono stereo path instead; no LFE channel is invented.

        The EasyEffects bridge is bypassed for a genuine multichannel
        bass-only LFE path because its sink is stereo. Other bridged modes
        remain two-channel.
        """
        mode = self.spatial_effective_mode
        if mode is SpatialMode.BASS_ONLY:
            sink = self._selected_sink()
            if sink and sink.discrete_714:
                return 8  # use the verified floor ports, including LFE
            if sink and sink.channels in (6, 8):
                return sink.channels
            return 2
        if self.bridge_routed:
            return 2
        if mode is not SpatialMode.DISCRETE:
            return 2
        return 8 if self.device_channels >= 8 else 6

    def spatial_fallback(self) -> str:
        """Truthful explanation when the requested mode is reduced."""
        sink = next((item for item in self._sinks if item.name == self._output), None)
        channels = int(sink.channels) if sink is not None else 2
        preset_mode = get_preset(self._preset_key).preferred_spatial_mode
        requested = preset_mode if preset_mode is not None else self._spatial_mode
        if requested == SpatialMode.AUTO.value:
            raw = infer_spatial_mode(
                icon_name=sink.icon_name if sink is not None else "",
                form_factor=sink.form_factor if sink is not None else "",
                node_name=sink.name if sink is not None else "",
                channels=channels,
            )
        else:
            raw = SpatialMode(requested)
        reasons: list[str] = []
        if self.bridge_active and raw is SpatialMode.DISCRETE and channels >= 6:
            reasons.append(
                "the EasyEffects bridge is a stereo plugin path, so discrete "
                "5.1/7.1 is not available"
            )
        if raw is SpatialMode.DISCRETE and channels < 6:
            reasons.append(
                f"the selected output reports {channels} channels, so discrete "
                "5.1/7.1 is not available"
            )
        # Binaural always needs an HRTF.  A discrete fallback also needs one
        # only when the device is stereo and binaural is the chosen substitute;
        # a real 6/8-channel device is rendered discretely without any SOFA.
        if raw is SpatialMode.BINAURAL and self._sofa_path is None:
            reasons.append(
                "no SOFA HRTF file was found, so binaural rendering is unavailable"
            )
        elif (
            raw is SpatialMode.DISCRETE
            and channels < 6
            and self._sofa_path is None
        ):
            reasons.append(
                "no SOFA HRTF file was found, so the binaural fallback is "
                "unavailable too"
            )
        if not reasons:
            return ""
        return "; ".join(reasons) + f". Using {self.spatial_effective_mode.label}."

    def spatial_state(self) -> SpatialUiState:
        preset = get_preset(self._preset_key)
        effective = self.spatial_effective_mode
        fixed = preset.preferred_spatial_mode is not None
        selected = self._selected_sink()
        direct_ready = selected is not None and bool(selected.discrete_714)
        return SpatialUiState(
            enabled=self._spatial_enabled,
            # A fixed preset reports the mode it actually uses, so the combo
            # never shows a misleading Auto/Speaker choice.
            mode=effective.value if fixed else self._spatial_mode,
            effective_mode=effective.value,
            room=self._spatial_room,
            amount=self._spatial_amount,
            available=self.spatial_available,
            limiter=self._limiter_installed,
            fixed_mode=fixed,
            layout=self._spatial_layout,
            width=self._spatial_width,
            bass=self._spatial_bass,
            output_channels=self.spatial_output_channels,
            device_channels=self.device_channels,
            fallback=self.spatial_fallback(),
            device=self._output,
            running=self._running,
            crossover=self._spatial_crossover,
            gain_db=self._spatial_gain_db,
            phase=self._spatial_phase,
            easyeffects_bridge=self.bridge_active,
            physical_lfe=self.physical_lfe_active,
            soundtrack_available=self._soundtrack_available,
            soundtrack_ready=direct_ready,
            soundtrack_playing=self._soundtrack_serial is not None,
            soundtrack_headphone=self._soundtrack_headphone,
            soundtrack_preparing=self._monitor_pending_serial is not None,
            soundtrack_monitor_available=self._is_monitor_sink(selected),
            bluetooth_call=bool(selected and selected.bluetooth_call),
        )

    def login_autostart_enabled(self) -> bool:
        return self._login_autostart

    def is_custom(self) -> bool:
        base = get_preset(self._preset_key).bands
        if len(base) != len(self._bands):
            return True
        return any(
            abs(a.gain_db - b.gain_db) > 1e-6
            for a, b in zip(base, self._bands, strict=False)
            if a.kind in _SHAPED
        )

    # -- lifecycle ---------------------------------------------------------
    def bootstrap(self) -> None:
        """Emit the initial state once the window has connected its signals."""
        self._sync_login_autostart()
        self.refresh_sinks()
        self.preset_changed.emit(self._preset_key)
        self.bands_changed.emit(self._bands)
        self.custom_changed.emit(self.is_custom())
        self.spatial_changed.emit(self.spatial_state())
        self.use_default_changed.emit(self._use_default)
        self.login_autostart_changed.emit(self._login_autostart)
        self.easyeffects_changed.emit(self._easyeffects_bridge)
        self.route_changed.emit(self._route_active)
        self._device_poll.start()
        if self._auto_start:
            QTimer.singleShot(250, self.start_engine)

    def shutdown(self) -> None:
        """Stop the engine, restore routing, and join the worker threads."""
        if self._shutdown:
            return
        self._shutdown = True
        self._debounce.stop()
        self._pending_apply = False
        self._device_poll.stop()
        self._test_poll.stop()
        self._cancel_monitor_preparation()
        self._test_player.stop()
        self._meter_tick.stop()
        self._peak_db = (_PEAK_FLOOR_DB, _PEAK_FLOOR_DB)
        self.meter_changed.emit(0.0, 0.0)
        self._meter_worker.stop()
        if not self._meter_worker.wait(2_000):
            log.warning("meter worker did not finish in time; terminating")
            self._meter_worker.terminate()
            if not self._meter_worker.wait(1_000):
                log.error("meter worker thread refused to exit")
        self._restore_route()
        if self._thread.isRunning():
            QMetaObject.invokeMethod(
                self._worker,
                "shutdown",
                Qt.ConnectionType.BlockingQueuedConnection,
            )
            self._thread.quit()
            if not self._thread.wait(5_000):
                log.warning("engine worker thread did not finish in time")
        # A status that raced with shutdown must not leave SonicFX as default.
        self._restore_route()
        self._settings.sync()

    # -- engine control ----------------------------------------------------
    def start_engine(self) -> None:
        if self._shutdown or self._running or self._busy:
            return
        if self._easyeffects_bridge or not self._output:
            # Re-check live sinks: EasyEffects may have exited between device
            # polls, in which case the bridge target no longer exists.
            self._refresh_sinks(force=not self._output)
        if not self._output:
            self._show_error(
                "No output device is available. Connect speakers or headphones "
                "and press Refresh."
            )
            return
        try:
            spec = self._spec()
        except Exception as exc:  # noqa: BLE001 - invalid profile guard
            self._show_error(f"Could not build the audio chain: {exc}")
            return
        self._set_busy(True)
        self.start_requested.emit(spec, self.effective_output)

    def stop_engine(self) -> None:
        if self._shutdown or self._busy:
            return
        self._debounce.stop()
        self._pending_apply = False
        if not self._running:
            self._restore_route()
            return
        self._restore_route()
        self._set_busy(True)
        self.bypass_requested.emit()

    def set_enabled(self, enabled: bool) -> None:
        if enabled:
            self.start_engine()
        else:
            self.stop_engine()

    def apply_now(self) -> None:
        """Force pending edits to apply immediately (used by tests/UI)."""
        self._debounce.stop()
        self._apply_now()

    # -- user edits --------------------------------------------------------
    def select_preset(self, key: str) -> None:
        try:
            preset = get_preset(key)
        except KeyError as exc:
            self._show_error(str(exc))
            return
        self._preset_key = key
        self._bands = preset.bands
        # Re-discover on preset changes so an HRTF installed (or removed) while
        # the app is running is reflected in the spatial card immediately.
        self._sofa_path = find_sofa_file()
        self._settings.setValue("preset", key)
        self._persist_bands()
        self.preset_changed.emit(key)
        self.bands_changed.emit(self._bands)
        self.custom_changed.emit(False)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("preset selected: %s", key)

    def reset_preset(self) -> None:
        self.select_preset(self._preset_key)

    def set_band_gain(self, index: int, gain_db: float) -> None:
        if not 0 <= index < len(self._bands):
            return
        band = self._bands[index]
        if band.kind not in _SHAPED:
            return
        gain = max(-_GAIN_LIMIT_DB, min(_GAIN_LIMIT_DB, float(gain_db)))
        if abs(band.gain_db - gain) < 1e-9:
            return
        self._bands = (
            self._bands[:index]
            + (replace(band, gain_db=gain),)
            + self._bands[index + 1 :]
        )
        self._persist_bands()
        self.bands_changed.emit(self._bands)
        self.custom_changed.emit(self.is_custom())
        if self._running:
            self._schedule_apply()

    def set_spatial_mode(self, mode: str) -> None:
        """Override Auto/Headphones/Speakers for the spatial stage."""
        try:
            value = SpatialMode(mode)
        except ValueError:
            return
        if get_preset(self._preset_key).preferred_spatial_mode is not None:
            # The preset owns the mode (Headphones is always binaural).  The
            # window disables the selector, but keep this guard for programmatic
            # callers and stale UI events.
            self.spatial_changed.emit(self.spatial_state())
            return
        if value.value == self._spatial_mode:
            return
        if value is SpatialMode.BASS_ONLY:
            # Snapshot the user's current settings/routing before the new mode
            # can persist anything.  A failure is reported but does not block
            # audio: the mode is still available.
            self._snapshot_before_bass_only()
        self._spatial_mode = value.value
        self._sofa_path = find_sofa_file()
        self._settings.setValue("spatial_mode", self._spatial_mode)
        # A missing HRTF or a stereo output is resolved by fallback in
        # spatial_effective_mode(); the user's choice is still remembered so a
        # later HRTF install or device change can honour it.
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("spatial mode: %s", self._spatial_mode)

    def set_spatial_enabled(self, enabled: bool) -> None:
        """Build or remove the virtual cinema stage without stopping EQ."""
        enabled = bool(enabled)
        if enabled == self._spatial_enabled:
            return
        self._spatial_enabled = enabled
        self._settings.setValue("virtual_cinema_enabled", enabled)
        if not enabled:
            self._stop_test_signal()
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("virtual cinema %s", "enabled" if enabled else "disabled")

    def set_spatial_width(self, width: int) -> None:
        value = max(0, min(100, int(width)))
        if value == self._spatial_width:
            return
        self._spatial_width = value
        self._settings.setValue("spatial_width", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_bass(self, bass: int) -> None:
        value = max(0, min(100, int(bass)))
        if value == self._spatial_bass:
            return
        self._spatial_bass = value
        self._settings.setValue("spatial_bass", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_crossover(self, hz: int) -> None:
        """Set the bass-only Linkwitz-Riley crossover, in hertz."""
        value = max(
            int(BASS_ONLY_CROSSOVER_MIN_HZ),
            min(int(BASS_ONLY_CROSSOVER_MAX_HZ), int(hz)),
        )
        if value == self._spatial_crossover:
            return
        self._spatial_crossover = value
        self._settings.setValue("spatial_crossover", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_gain_db(self, gain_db: int) -> None:
        """Set the bass-only output gain, in decibels."""
        value = max(
            int(BASS_ONLY_GAIN_MIN_DB),
            min(int(BASS_ONLY_GAIN_MAX_DB), int(gain_db)),
        )
        if value == self._spatial_gain_db:
            return
        self._spatial_gain_db = value
        self._settings.setValue("spatial_gain_db", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_phase(self, degrees: int) -> None:
        """Set the bass-only phase delay at the crossover, 0–180 degrees."""
        value = max(0, min(int(BASS_ONLY_PHASE_MAX_DEG), int(degrees)))
        if value == self._spatial_phase:
            return
        self._spatial_phase = value
        self._settings.setValue("spatial_phase", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def reset_virtual_cinema(self) -> None:
        """Restore the default virtual-cinema bed and continuous controls."""
        self._spatial_enabled = True
        self._spatial_mode = SpatialMode.AUTO.value
        self._spatial_room = RoomSize.MEDIUM.value
        self._spatial_layout = SpatialLayout.SURROUND_71.value
        self._spatial_amount = 75
        self._spatial_width = 65
        self._spatial_bass = 50
        self._spatial_crossover = int(BASS_ONLY_CROSSOVER_DEFAULT_HZ)
        self._spatial_gain_db = 0
        self._spatial_phase = 0
        self._sofa_path = find_sofa_file()
        for key, value in (
            ("virtual_cinema_enabled", True),
            ("spatial_mode", self._spatial_mode),
            ("spatial_room", self._spatial_room),
            ("spatial_layout", self._spatial_layout),
            ("spatial_amount", self._spatial_amount),
            ("spatial_width", self._spatial_width),
            ("spatial_bass", self._spatial_bass),
            ("spatial_crossover", self._spatial_crossover),
            ("spatial_gain_db", self._spatial_gain_db),
            ("spatial_phase", self._spatial_phase),
        ):
            self._settings.setValue(key, value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("virtual cinema settings reset")

    def enable_cinema_theatre(self) -> None:
        """Apply the one-click Cinema Theatre scene.

        This is a bundle, not a new renderer: the ``cinema_theatre`` EQ
        preset, the theatre hall room, the 7.1.4 bed (headphones only),
        Auto output mode, and stronger intensity/width/bass.  The output
        mode stays Auto, so headphones still get binaural, stereo speakers
        transaural and a real 6/8-channel device discrete — the hall tuning
        applies in whichever renderer the device resolves to.  Every part
        remains individually adjustable afterwards; Reset restores the
        defaults.
        """
        self.select_preset("cinema_theatre")
        self._spatial_enabled = True
        self._spatial_mode = SpatialMode.AUTO.value
        self._spatial_room = RoomSize.THEATRE.value
        self._spatial_layout = SpatialLayout.HEIGHT_714.value
        self._spatial_amount = 90
        self._spatial_width = 85
        self._spatial_bass = 70
        self._sofa_path = find_sofa_file()
        for key, value in (
            ("virtual_cinema_enabled", True),
            ("spatial_mode", self._spatial_mode),
            ("spatial_room", self._spatial_room),
            ("spatial_layout", self._spatial_layout),
            ("spatial_amount", self._spatial_amount),
            ("spatial_width", self._spatial_width),
            ("spatial_bass", self._spatial_bass),
        ):
            self._settings.setValue(key, value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("cinema theatre scene applied")

    def _selected_sink(self) -> SinkInfo | None:
        return next((sink for sink in self._sinks if sink.name == self._output), None)

    def request_music_profile(self) -> None:
        """Switch only on a button press; never fight headset calls during polling."""
        sink = self._selected_sink()
        if self._shutdown or self._music_profile_pending or not sink or not sink.bluetooth_call:
            return
        self._music_profile_pending = True
        self._scan_revision += 1
        self.test_signal_changed.emit(f"Switching {sink.description} to music mode…")
        self._music_profile_requested.emit(sink)

    @Slot(str, str)
    def _on_music_profile_finished(self, name: str, error: str) -> None:
        self._music_profile_pending = False
        if self._shutdown or name != self._output:
            return
        self.test_signal_changed.emit(error)
        # Let WirePlumber publish the new transport before inspecting its ports.
        QTimer.singleShot(500, self._poll_devices)

    @staticmethod
    def _is_monitor_sink(sink: SinkInfo | None) -> bool:
        return bool(
            sink is not None
            and easyeffects_module.is_physical_output(sink.name)
            and sink.monitor_ready
        )

    def _monitor_output_sink(self) -> SinkInfo | None:
        sink = self._selected_sink()
        return sink if self._is_monitor_sink(sink) else None

    def _cancel_monitor_preparation(self) -> bool:
        if self._monitor_pending_serial is None:
            return False
        self._monitor_cancel.set()
        self._monitor_pending_serial = None
        self._monitor_pending_name = ""
        self._monitor_generation += 1
        return True

    def _start_monitor_preparation(self, sink: SinkInfo, master: Path) -> None:
        # A previous audio test finishing during the render would otherwise
        # run _poll_test_signal and silently cancel the user's Play request.
        if self._test_poll.isActive():
            self._stop_test_signal()
        target = monitor_module.monitor_path()
        self._monitor_generation += 1
        generation = self._monitor_generation
        cancel = threading.Event()
        self._monitor_cancel = cancel
        self._monitor_pending_serial = sink.serial
        self._monitor_pending_name = sink.name

        def prepare() -> None:
            error = ""
            try:
                monitor_module.ensure_monitor(
                    master, target, cancel=cancel.is_set
                )
            except monitor_module.MonitorError as exc:
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 - background worker boundary
                log.exception("headphone monitor preparation failed")
                error = str(exc) or exc.__class__.__name__
            if cancel.is_set() or self._shutdown:
                return
            try:
                self._monitor_prepared.emit(generation, error)
            except RuntimeError:
                # The Qt object was destroyed while the daemon worker finished.
                pass

        threading.Thread(
            target=prepare, name="sonicfx-headphone-monitor", daemon=True
        ).start()
        message = (
            "Preparing the derived 2-channel HRTF headphone monitor for "
            f"{sink.description} from the 7.1.4 master. Playback will start automatically. "
            "Not 7.1.4 loudspeaker output."
        )
        self.test_signal_changed.emit(message)
        self.spatial_changed.emit(self.spatial_state())
        log.info("headphone monitor preparation started for %s", sink.name)

    def _play_monitor(self, sink: SinkInfo) -> None:
        try:
            self._test_player.play_monitor(sink.name, sink.serial)
        except TestSignalError as exc:
            message = f"Could not play Black Meridian headphone monitor: {exc}"
            self._show_error(message)
            self.test_signal_changed.emit(message)
            self.spatial_changed.emit(self.spatial_state())
            return
        self._soundtrack_serial = sink.serial
        self._soundtrack_headphone = True
        self._monitor_pending_serial = None
        self._monitor_pending_name = ""
        self._meter_worker.refresh()
        message = (
            f"Black Meridian · headphone monitor on {sink.description} · 2:08 · "
            "derived 2-channel HRTF with 120 Hz bass management, not 7.1.4 "
            "loudspeaker output. Virtual cinema and EasyEffects are bypassed."
        )
        self.test_signal_changed.emit(message)
        self.spatial_changed.emit(self.spatial_state())
        self._test_poll.start()
        log.info("Black Meridian headphone monitor playing on %s", sink.name)

    @Slot(int, str)
    def _on_monitor_prepared(self, generation: int, error: str) -> None:
        if self._shutdown or generation != self._monitor_generation:
            return
        if self._monitor_pending_serial is None:
            return
        serial = self._monitor_pending_serial
        name = self._monitor_pending_name
        self._monitor_pending_serial = None
        self._monitor_pending_name = ""
        if error:
            message = f"Could not prepare Black Meridian headphone monitor: {error}"
            self._show_error(message)
            self.test_signal_changed.emit(message)
            self.spatial_changed.emit(self.spatial_state())
            return
        sink = self._monitor_output_sink()
        if sink is None or sink.name != name or sink.serial != serial:
            message = (
                "Black Meridian headphone monitor is ready, but the selected "
                "output changed. Press Play to listen on the current 2-channel device."
            )
            self.test_signal_changed.emit(message)
            self.spatial_changed.emit(self.spatial_state())
            return
        self._play_monitor(sink)

    def toggle_soundtrack(self) -> None:
        """Play direct 7.1.4 on a 12-port sink, or its derived 2-ch monitor."""
        if self._soundtrack_serial is not None:
            self._stop_test_signal()
            return
        if self._monitor_pending_serial is not None:
            # Repeated clicks while the one-off render runs must not cancel it
            # and restart the wait; changing output or starting a probe cancels.
            self.test_signal_changed.emit(
                "Still preparing the derived 2-channel HRTF headphone monitor "
                "for first playback. Not 7.1.4 loudspeaker output."
            )
            return
        selected = self._selected_sink()
        master = soundtrack_path()
        if master is None:
            message = "Black Meridian 7.1.4 is not installed."
            self._show_error(message)
            self.test_signal_changed.emit(message)
            return
        if selected is not None and selected.bluetooth_call:
            self.test_signal_changed.emit(
                f"{selected.description} is using Bluetooth call audio. Select High Fidelity "
                "Playback (A2DP) in Sound settings, then press Play. Using the built-in "
                "microphone keeps the headphones in music mode."
            )
            return
        if selected is not None and selected.discrete_714:
            try:
                self._test_player.play_soundtrack(selected.name, selected.serial)
            except TestSignalError as exc:
                message = f"Could not play Black Meridian: {exc}"
                self._show_error(message)
                self.test_signal_changed.emit(message)
                return
            self._soundtrack_serial = selected.serial
            self._soundtrack_headphone = False
            self._meter_worker.refresh()
            self.test_signal_changed.emit(
                f"Black Meridian · 7.1.4 direct to {selected.description} · 2:08. "
                "The virtual cinema and EasyEffects stages are bypassed."
            )
            self.spatial_changed.emit(self.spatial_state())
            self._test_poll.start()
            return
        if self._is_monitor_sink(selected):
            assert selected is not None
            if monitor_module.monitor_is_current(master, monitor_module.monitor_path()):
                self._play_monitor(selected)
            else:
                self._start_monitor_preparation(selected, master)
            return
        description = (
            selected.description
            if selected is not None
            else (self._output or "no selected device")
        )
        channels = int(getattr(selected, "channels", 0) or 0)
        if channels == 12:
            reason = (
                f"{description} reports 12 channels but does not expose all 12 named "
                "7.1.4 input ports (FL FR FC LFE RL RR SL SR TFL TFR TRL TRR)."
            )
        elif channels == 2:
            reason = f"{description} has no verified physical FL and FR input pair."
        else:
            reason = (
                f"{description} reports {channels or 'unknown'} channel(s); Black Meridian "
                "7.1.4 playback requires a physical 7.1.4 output with 12 named input "
                "ports, and the derived headphone monitor requires a 2-channel output."
            )
        message = (
            reason
            + " Select a 12-port 7.1.4 device or a 2-channel output for the headphone monitor."
        )
        self._show_error(message)
        self.test_signal_changed.emit(message)

    def play_test_signal(self) -> None:
        """Play a real, quiet probe that exercises the active output path."""
        if not self._running:
            self._show_error("Start the engine before running the audio test.")
            return
        if self._soundtrack_serial is not None or self._monitor_pending_serial is not None:
            self._stop_test_signal()
        mode = self.spatial_effective_mode if self._spatial_enabled else None
        direct = self._spatial_enabled and mode is SpatialMode.DISCRETE
        # Only the direct discrete probe is multichannel. The bass-only test
        # goes through the same two-channel input as ordinary applications.
        channels = self.spatial_output_channels if direct else 2
        if direct:
            target = self._output
        else:
            target = (self._status.sink_name if self._status else None) or "sonicfx_sink"
        try:
            probe = self._test_player.play(
                target, channels, bass_only=mode is SpatialMode.BASS_ONLY
            )
        except TestSignalError as exc:
            self._show_error(f"Could not play the audio test: {exc}")
            return
        description = next(
            (sink.description for sink in self._sinks if sink.name == self._output),
            self._output or "the selected device",
        )
        if direct:
            label = "7.1" if probe.channels >= 8 else "5.1"
            message = (
                f"Playing the {label} channel-map test directly on {description} "
                f"({probe.channels} channels). This verifies the physical device "
                "map; the virtual upmixer is bypassed."
            )
        elif mode is None:
            message = (
                f"Playing the stereo direction probe through the tonal chain on "
                f"{description}; virtual surround is off."
            )
        elif mode is SpatialMode.BASS_ONLY:
            message = (
                f"Playing two clean bass sweeps through the bass-only chain on {description}. "
                f"The signal is summed to mono and low-passed at {self._spatial_crossover} Hz."
            )
            if self.bridge_routed:
                message += (
                    " EasyEffects Bass Enhancer and Bass Loudness process the "
                    "result before the physical device."
                )
            elif self.physical_lfe_active:
                message += " Only the physical LFE output carries the probe."
        else:
            message = (
                f"Playing the stereo direction probe through the virtual cinema "
                f"chain on {description}: left, right, centre, a side glide, then bass."
            )
        self.test_signal_changed.emit(message)
        self._test_poll.start()
        log.info("audio test started: target=%s channels=%d", target, probe.channels)

    def _stop_test_signal(self) -> None:
        self._test_poll.stop()
        self._test_player.stop()
        cancelled = self._cancel_monitor_preparation()
        playing = self._soundtrack_serial is not None
        if playing:
            self._soundtrack_serial = None
            self._soundtrack_headphone = False
            self._meter_worker.refresh()
        self.test_signal_changed.emit("")
        if playing or cancelled:
            self.spatial_changed.emit(self.spatial_state())

    @Slot()
    def _poll_test_signal(self) -> None:
        if self._test_player.running:
            return
        failed = self._soundtrack_serial is not None and self._test_player.poll()
        headphone = self._soundtrack_headphone
        self._stop_test_signal()
        if failed:
            if headphone:
                message = (
                    "Black Meridian headphone monitor stopped: the 2-channel "
                    "output is unavailable."
                )
            else:
                message = "Black Meridian stopped: the 7.1.4 output is unavailable."
            self._show_error(message)
            self.test_signal_changed.emit(message)

    def set_spatial_room(self, room: str) -> None:
        try:
            value = RoomSize(room)
        except ValueError:
            return
        if value.value == self._spatial_room:
            return
        self._spatial_room = value.value
        self._settings.setValue("spatial_room", self._spatial_room)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_amount(self, amount: int) -> None:
        value = max(0, min(100, int(amount)))
        if value == self._spatial_amount:
            return
        self._spatial_amount = value
        self._settings.setValue("spatial_amount", value)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()

    def set_spatial_layout(self, layout: str) -> None:
        """Choose the virtual bed: the original 7.1.4 ring or a 7.1 bed."""
        try:
            value = SpatialLayout(layout)
        except ValueError:
            return
        if value.value == self._spatial_layout:
            return
        self._spatial_layout = value.value
        self._settings.setValue("spatial_layout", self._spatial_layout)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("spatial layout: %s", self._spatial_layout)

    def set_output(self, name: str) -> None:
        if not name or name == self._output:
            return
        if not easyeffects_module.is_physical_output(name):
            self._show_error(
                "Choose a physical playback device. EasyEffects is inserted "
                "only through the serial bridge toggle, so it cannot be the "
                "selected output."
            )
            self.output_changed.emit(self._output)
            return
        self._scan_revision += 1
        sinks = list_sinks()
        self._sinks = sinks
        names = {sink.name for sink in sinks}
        if name not in names:
            self._show_error(f"Output device {name!r} is no longer available.")
            self.refresh_sinks()
            return
        self._output = name
        self._preferred_output = name
        self._output_fallback = False
        self._settings.setValue("output_device", name)
        self._stop_test_signal()
        if self._easyeffects_bridge and self.easyeffects_available:
            self._retarget_bridge_output(name, restart=False)
        self.output_changed.emit(name)
        # In Auto mode the output class decides binaural/speaker/discrete; tell
        # the window before the debounced restart so the hint is never stale.
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._meter_worker.refresh()  # tap the new device's monitor
            self._schedule_apply()

    def refresh_sinks(self) -> None:
        """Manual rescan: always refresh the visible device list."""
        self._refresh_sinks(force=True)

    @Slot()
    def _poll_devices(self) -> None:
        """Coalesce timed scans. pw-dump can block for several display frames."""
        if self._shutdown or self._scan_pending or self._music_profile_pending:
            return
        self._scan_pending = True
        self._scan_requested.emit(self._scan_revision)

    @Slot(int, object)
    def _on_devices_ready(self, revision: int, sinks: list[SinkInfo] | None) -> None:
        self._scan_pending = False
        # A manual refresh, profile switch or device selection takes priority
        # over a snapshot the worker started before that action.
        if self._shutdown or revision != self._scan_revision or sinks is None:
            return
        self._refresh_sinks(force=False, sinks=sinks)
        self._guard_bridge_route()

    def _refresh_sinks(self, *, force: bool, sinks: list[SinkInfo] | None = None) -> None:
        if sinks is None:
            self._scan_revision += 1
            sinks = list_sinks()
        signature = tuple(
            (
                sink.name,
                sink.serial,
                sink.description,
                sink.channels,
                sink.discrete_714,
                sink.stereo_pair,
                sink.bluetooth_call,
                sink.icon_name,
                sink.form_factor,
                sink.is_default,
            )
            for sink in sinks
        )
        if not force and signature == self._sink_signature:
            # Retry a bridge whose sink is present but whose live output link
            # has not been verified yet.
            if not (
                self._easyeffects_bridge
                and self.easyeffects_available
                and not self._bridge_ready
            ):
                return
        previous_effective_output = self.effective_output
        previous_serial = next(
            (sink.serial for sink in self._sinks if sink.name == previous_effective_output), None
        )
        previous_output = self._output
        previous_channels = self.device_channels, self.spatial_output_channels
        previous_names = {sink.name for sink in self._sinks}
        self._sink_signature = signature
        self._sinks = sinks
        all_names = [sink.name for sink in sinks]
        selectable = [
            sink for sink in sinks if easyeffects_module.is_physical_output(sink.name)
        ]
        names = [sink.name for sink in selectable]
        bridge_available = easyeffects_module.SINK_NAME in all_names
        preferred = self._preferred_output
        if preferred and not easyeffects_module.is_physical_output(preferred):
            preferred = ""
            self._preferred_output = ""
        if self._output not in names:
            if preferred in names:
                # The saved headset/Bluetooth sink is back; prefer it over the
                # temporary fallback chosen while it was unavailable.
                self._output = preferred
                self._output_fallback = False
                self._settings.setValue("output_device", self._output)
            else:
                chosen = _fallback_sink(selectable)
                self._output = chosen
                self._output_fallback = bool(self._output)
                if not preferred:
                    # No saved preference yet: remember a real device so a
                    # later launch can restore it.
                    self._settings.setValue("output_device", self._output)
        elif (
            self._output_fallback
            and preferred
            and preferred in names
            and preferred != self._output
        ):
            # The saved device appeared after the initial scan (common with
            # Bluetooth).  Return to it instead of staying on the laptop.
            self._output = preferred
            self._output_fallback = False
            self._settings.setValue("output_device", self._output)
        elif self._output_fallback:
            # The saved preference is still unavailable (for example a
            # disconnected headset), but AirPods/another headset may have just
            # connected or become the system default.  Follow it instead of
            # staying on the laptop fallback; keep the saved preference intact
            # so it returns when it reappears.
            newly_available = set(names) - previous_names
            candidate = _fallback_sink(
                selectable,
                newly_available=newly_available,
                current=self._output,
            )
            if candidate and candidate != self._output:
                self._output = candidate
                if not preferred:
                    self._settings.setValue("output_device", self._output)
        output_changed = self._output != previous_output
        channels_changed = (self.device_channels, self.spatial_output_channels) != previous_channels
        playback_valid = True
        if self._soundtrack_serial is not None:
            if self._soundtrack_headphone:
                playback_valid = any(
                    sink.serial == self._soundtrack_serial
                    and self._is_monitor_sink(sink)
                    for sink in selectable
                )
            else:
                playback_valid = any(
                    sink.serial == self._soundtrack_serial and sink.discrete_714
                    for sink in selectable
                )
        preparation_valid = True
        if self._monitor_pending_serial is not None:
            preparation_valid = any(
                sink.name == self._output
                and sink.serial == self._monitor_pending_serial
                and self._is_monitor_sink(sink)
                for sink in selectable
            )
        if output_changed or not playback_valid or not preparation_valid:
            was_soundtrack = (
                self._soundtrack_serial is not None or self._monitor_pending_serial is not None
            )
            self._stop_test_signal()
            if was_soundtrack:
                selected = self._selected_sink()
                self.test_signal_changed.emit(
                    "Black Meridian stopped: Bluetooth changed to call mode. "
                    "Select High Fidelity Playback (A2DP) in Sound settings."
                    if selected and selected.bluetooth_call
                    else "Black Meridian stopped because the selected output or its ports changed."
                )
        if self._easyeffects_bridge:
            if not bridge_available:
                if self._bridge_was_available:
                    self._show_error(
                        "EasyEffects stopped, so the serial bridge is unavailable. "
                        "Processing continues directly on the selected device; start "
                        "EasyEffects to resume the bridge."
                    )
                self._bridge_ready = False
            elif not self._bridge_ready:
                try:
                    result = easyeffects_module.enable_bridge(
                        output_device=self._output or None,
                        state_dir=getattr(self._router, "state_dir", None),
                        backup_root=self._backup_root,
                        wire_timeout=0.5,
                    )
                    self._bridge_ready = _bridge_result_wired(result)
                except EasyEffectsError:
                    self._bridge_ready = False
                    log.exception("could not reapply the EasyEffects bridge")
            elif output_changed and self._output:
                self._retarget_bridge_output(self._output, restart=False)
        self._bridge_was_available = bridge_available
        target = self.effective_output
        serial = next((sink.serial for sink in sinks if sink.name == target), None)
        effective_changed = target != previous_effective_output or serial != previous_serial
        if output_changed and self._running:
            # The old device vanished: follow it with the meter and rewire the
            # running chain instead of silently pointing at a dead sink.
            self._meter_worker.refresh()
        if self._running and (output_changed or channels_changed or effective_changed):
            if self._output:
                self._schedule_apply()
        # Emit only physical playback sinks so the selector cannot offer
        # SonicFX/EasyEffects virtual devices as an output.
        self.sinks_changed.emit(selectable)
        if output_changed or force:
            self.output_changed.emit(self._output)
        self.spatial_changed.emit(self.spatial_state())
        if output_changed or channels_changed:
            log.info(
                "output devices changed: output=%s channels=%d",
                self._output,
                self.device_channels,
            )

    def set_use_default(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._use_default:
            return
        self._use_default = enabled
        self._settings.setValue("use_as_default", enabled)
        self.use_default_changed.emit(enabled)
        if enabled:
            if self._running:
                self._set_busy(True)
                try:
                    self._sync_route()
                finally:
                    self._set_busy(False)
        else:
            self._restore_route()
        log.info("system default routing %s", "enabled" if enabled else "disabled")

    def set_easyeffects_bridge(self, enabled: bool) -> None:
        """Wire SonicFX into EasyEffects instead of a physical sink."""
        enabled = bool(enabled)
        if enabled == self._easyeffects_bridge:
            return
        if enabled and not self.easyeffects_available:
            self._show_error(
                "EasyEffects is not running (no easyeffects_sink). Start it and "
                "try again; the bridge was not enabled."
            )
            self.easyeffects_changed.emit(self._easyeffects_bridge)
            return
        bridge_wired = True
        try:
            if enabled:
                result = easyeffects_module.enable_bridge(
                    output_device=self._output or None,
                    state_dir=getattr(self._router, "state_dir", None),
                    backup_root=self._backup_root,
                    wire_timeout=0.5,
                )
                bridge_wired = _bridge_result_wired(result)
            else:
                easyeffects_module.disable_bridge(
                    state_dir=getattr(self._router, "state_dir", None),
                    backup_root=self._backup_root,
                )
        except EasyEffectsError as exc:
            self._show_error(f"Could not change the EasyEffects bridge: {exc}")
            self.easyeffects_changed.emit(self._easyeffects_bridge)
            return
        self._easyeffects_bridge = enabled
        self._bridge_ready = enabled and bridge_wired
        if enabled and not bridge_wired:
            log.warning(
                "EasyEffects bridge enabled, but its output is not linked yet; "
                "SonicFX will retry and continue directly meanwhile"
            )
        self._bridge_was_available = self.easyeffects_available
        self._settings.setValue("easyeffects_bridge", enabled)
        self.easyeffects_changed.emit(enabled)
        self.spatial_changed.emit(self.spatial_state())
        if self._running:
            self._schedule_apply()
        log.info("EasyEffects serial bridge %s", "enabled" if enabled else "disabled")

    # -- EasyEffects loop prevention ---------------------------------------
    def _retarget_bridge_output(self, output: str, *, restart: bool) -> None:
        """Keep EasyEffects pinned to the physical output, never SonicFX."""
        if not self._easyeffects_bridge or not output:
            return
        if not easyeffects_module.is_physical_output(output):
            return
        try:
            result = easyeffects_module.enable_bridge(
                output_device=output,
                state_dir=getattr(self._router, "state_dir", None),
                backup_root=self._backup_root,
                restart=restart,
                wire_timeout=0.5,
            )
            self._bridge_ready = _bridge_result_wired(result)
        except EasyEffectsError:
            self._bridge_ready = False
            log.exception("could not pin the EasyEffects bridge output")

    def _guard_bridge_route(self) -> None:
        """Periodic watchdog: repair EasyEffects output links if they drift.

        PipeWire/EasyEffects may follow the system default when SonicFX is set
        as default. Rewiring alone is enough at runtime; the config is also
        re-pinned so the next EasyEffects launch starts on the physical device.
        """
        if self._shutdown or not self.bridge_active:
            return
        target = self._output
        if not easyeffects_module.is_physical_output(target):
            return
        try:
            easyeffects_module.pin_output_device(target)
        except EasyEffectsError:
            log.exception("could not re-pin EasyEffects output config")
        try:
            if not easyeffects_module.wire_bridge_output(target, timeout=0.3):
                log.warning(
                    "EasyEffects output is not linked to %s; will retry", target
                )
        except EasyEffectsError:
            log.exception("could not verify EasyEffects output links")

    def set_login_autostart(self, enabled: bool) -> None:
        try:
            if enabled:
                autostart.enable()
            else:
                autostart.disable()
        except OSError as exc:
            log.exception("login autostart change failed")
            self._show_error(f"Could not update login autostart: {exc}")
            self.login_autostart_changed.emit(self._login_autostart)
            return
        self._login_autostart = enabled
        self._settings.setValue("login_autostart", enabled)
        self.login_autostart_changed.emit(enabled)

    # -- engine signal handlers -------------------------------------------
    @Slot(object)
    def _on_status(self, status: EngineStatus) -> None:
        if self._shutdown:
            return
        self._status = status
        self._running = status.running
        self._set_busy(False)
        self._meter_worker.refresh()
        if self._running:
            self._meter_tick.start()
        else:
            self._meter_tick.stop()
            self._peak_db = (_PEAK_FLOOR_DB, _PEAK_FLOOR_DB)
            self.meter_changed.emit(0.0, 0.0)
        if status.running:
            if self._use_default:
                self._sync_route(status.sink_name)
            else:
                self._route_active = False
                self.route_changed.emit(False)
        else:
            self._route_active = False
            self.route_changed.emit(False)
            self._stop_test_signal()
        self.state_changed.emit(self._running)
        self.status_changed.emit(status)
        self.spatial_changed.emit(self.spatial_state())
        if self._running and self._pending_apply:
            QTimer.singleShot(0, self._apply_now)

    @Slot(str, object)
    def _on_failed(self, message: str, status: EngineStatus) -> None:
        if self._shutdown:
            return
        self._status = status
        self._running = status.running
        self._set_busy(False)
        self._pending_apply = False
        self._meter_worker.refresh()
        if self._running:
            self._meter_tick.start()
        else:
            self._meter_tick.stop()
            self._peak_db = (_PEAK_FLOOR_DB, _PEAK_FLOOR_DB)
            self.meter_changed.emit(0.0, 0.0)
        self._restore_route()
        self._stop_test_signal()
        self.state_changed.emit(self._running)
        self.status_changed.emit(status)
        self.spatial_changed.emit(self.spatial_state())
        self._show_error(message)

    # -- peak meter ---------------------------------------------------------
    def _meter_target(self) -> str:
        """Current ``*.monitor`` capture target; empty while metering is off.

        The tap pulls the read-only monitor copy of the *active output device*
        (so Bluetooth and wired devices behave the same); with no device known
        it falls back to the chain's own monitor.
        """
        if self._shutdown or not self._running or self._soundtrack_serial is not None:
            return ""
        output = self._output or ""
        if output:
            return tap_module.monitor_target(output)
        return tap_module.monitor_target("sonicfx_sink")

    @Slot(float, float)
    def _on_meter_levels(self, left: float, right: float) -> None:
        """Raw peaks from the worker: instant attack on the held values."""
        if self._shutdown or not self._running:
            # A capture result can already be queued when the engine stops;
            # never let it repopulate a meter that was just reset to silence.
            return
        self._peak_db = (
            max(self._peak_db[0], _amp_to_db(left)),
            max(self._peak_db[1], _amp_to_db(right)),
        )
        self.meter_changed.emit(
            _db_to_amp(self._peak_db[0]), _db_to_amp(self._peak_db[1])
        )

    @Slot()
    def _decay_and_emit(self) -> None:
        """Release the held peaks (standard-ish 10 dB/s) and report them."""
        drop = _PEAK_DECAY_DB_PER_S * (_METER_TICK_MS / 1000.0)
        self._peak_db = (
            max(_PEAK_FLOOR_DB, self._peak_db[0] - drop),
            max(_PEAK_FLOOR_DB, self._peak_db[1] - drop),
        )
        self.meter_changed.emit(
            _db_to_amp(self._peak_db[0]), _db_to_amp(self._peak_db[1])
        )

    # -- applying changes --------------------------------------------------
    def _schedule_apply(self) -> None:
        if not self._running:
            return
        self._pending_apply = True
        self._debounce.start()

    def _apply_now(self) -> None:
        if self._shutdown or not self._pending_apply:
            return
        if self._busy:
            self._debounce.start(150)
            return
        if not self._running:
            self._pending_apply = False
            return
        self._pending_apply = False
        try:
            spec = self._spec()
        except Exception as exc:  # noqa: BLE001
            self._show_error(f"Could not build the audio chain: {exc}")
            return
        self._set_busy(True)
        self.apply_requested.emit(spec, self.effective_output)

    # -- routing -----------------------------------------------------------
    def _sync_route(self, sink_name: str | None = None) -> None:
        sink = sink_name or (self._status.sink_name if self._status else None)
        if not sink:
            sink = "sonicfx_sink"
        if self._route_active and self._router.is_active(sink):
            self._guard_bridge_route()
            return
        try:
            route = self._router.make_default(sink)
        except RoutingError as exc:
            log.error("default routing failed: %s", exc)
            self._route_active = False
            self._use_default = False
            self._settings.setValue("use_as_default", False)
            self.use_default_changed.emit(False)
            self.route_changed.emit(False)
            self._show_error(f"Default output was not changed: {exc}")
            return
        self._route_active = route.active
        self.route_changed.emit(route.active)
        log.info("default output now SonicFX; previous=%s", route.previous_default)
        self._guard_bridge_route()

    def _restore_route(self) -> None:
        try:
            restored = self._router.restore()
        except RoutingError:
            log.exception("default route restore failed")
            restored = False
        if (
            (self._route_active or restored)
            and self._output
            and default_sink_name() == "sonicfx_sink"
        ):
            # The recorded device disappeared; never leave the system pointing
            # at a chain that is about to stop.
            try:
                self._router.restore_to(self._output)
            except RoutingError:
                log.exception("fallback default restore failed")
        if self._route_active or restored:
            self._route_active = False
            self.route_changed.emit(False)

    def _recover_stale_route(self) -> None:
        try:
            if self._router.recover_stale(pid=os.getpid()):
                log.info("restored a default output left behind by a previous run")
        except RoutingError:
            log.exception("stale default route recovery failed")

    def _sync_login_autostart(self) -> None:
        want = self._read_bool("login_autostart", True)
        if want != self._login_autostart:
            try:
                if want:
                    autostart.enable()
                else:
                    autostart.disable()
                self._login_autostart = want
            except OSError:
                log.exception("initial login autostart setup failed")
        self._settings.setValue("login_autostart", self._login_autostart)

    # -- helpers -----------------------------------------------------------
    def _snapshot_before_bass_only(self) -> None:
        """Save the pre-bass-only settings/routing when the mode is selected."""
        try:
            self._settings.sync()
            name = self._settings.fileName()
            settings_path = Path(name) if name else None
            routing_path = getattr(self._router, "state_path", None)
            result = create_bass_only_backup(
                settings_path=settings_path,
                routing_path=routing_path,
                backup_root=self._backup_root,
            )
        except Exception as exc:  # noqa: BLE001 - never block audio for a backup
            log.exception("bass-only configuration backup failed")
            self._show_error(
                "Bass-only mode is available, but the pre-change configuration "
                f"backup could not be created: {exc}"
            )
            return
        log.info("bass-only configuration backup: %s", result.directory)

    def _spec(self) -> ChainSpec:
        spatial = None
        if self._spatial_enabled:
            mode = self.spatial_effective_mode
            if mode is SpatialMode.BINAURAL:
                sofa = find_sofa_file()
                if sofa is None:
                    # Effective-mode resolution should already have fallen back,
                    # but a file can disappear between discovery and apply.
                    raise RuntimeError(
                        "Binaural spatial processing needs a SOFA HRTF file. "
                        "Install libmysofa1 or place a .sofa file in "
                        "~/.local/share/sonicfx/hrtf/."
                    )
                self._sofa_path = sofa
            else:
                # Speaker/discrete modes do not use HRTFs.  Do not clear the
                # discovered path: the user may switch back to binaural later.
                sofa = None
            bass_boost = self._spatial_bass / 100.0
            gain_db = float(self._spatial_gain_db)
            if self.bridge_routed and mode is SpatialMode.BASS_ONLY:
                # EasyEffects' two bass plugins add loudness and harmonics on
                # top of the extract.  Keep the saved values intact and only
                # reduce the signal actually sent through the bridge.
                bass_boost *= _BRIDGE_BASS_SCALE
                gain_db = max(BASS_ONLY_GAIN_MIN_DB, gain_db + _BRIDGE_GAIN_CUT_DB)
            spatial = SpatialSpec(
                mode=mode,
                room=RoomSize(self._spatial_room),
                amount=self._spatial_amount / 100.0,
                width=self._spatial_width / 100.0,
                bass_boost=bass_boost,
                sofa_path=str(sofa) if sofa is not None else None,
                limiter=self._limiter_installed,
                layout=SpatialLayout(self._spatial_layout),
                output_channels=self.spatial_output_channels,
                crossover_hz=float(self._spatial_crossover),
                gain_db=gain_db,
                phase_deg=float(self._spatial_phase),
            )
        return ChainSpec(
            bands=self._bands,
            sink_description="SonicFX Ultimate",
            autoconnect=False,
            spatial=spatial,
        )

    def _set_busy(self, busy: bool) -> None:
        if self._busy == busy:
            return
        self._busy = busy
        self.busy_changed.emit(busy)

    def _show_error(self, message: str) -> None:
        log.error("%s", message)
        self.error.emit(message)

    def _persist_bands(self) -> None:
        self._settings.setValue(
            "band_gains", json.dumps([round(b.gain_db, 2) for b in self._bands])
        )
        self._settings.sync()

    def _load_bands(self, key: str) -> tuple[BiquadBand, ...]:
        preset = get_preset(key)
        raw = self._settings.value("band_gains")
        if not isinstance(raw, str):
            return preset.bands
        try:
            gains = json.loads(raw)
        except json.JSONDecodeError:
            return preset.bands
        if not isinstance(gains, list) or len(gains) != len(preset.bands):
            return preset.bands
        loaded: list[BiquadBand] = []
        try:
            for band, gain in zip(preset.bands, gains, strict=True):
                value = float(gain)
                if band.kind in _SHAPED:
                    if not -_GAIN_LIMIT_DB <= value <= _GAIN_LIMIT_DB:
                        return preset.bands
                    loaded.append(replace(band, gain_db=value))
                else:
                    loaded.append(band)
        except (TypeError, ValueError):
            return preset.bands
        return tuple(loaded)

    def _read_bool(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    def _read_str(self, key: str, default: str) -> str:
        value = self._settings.value(key, default)
        return str(value) if value is not None else default

    def _read_int(self, key: str, default: int) -> int:
        value = self._settings.value(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
