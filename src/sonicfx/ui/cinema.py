"""Virtual Cinema 7.1 card, visualiser and passive monitor worker.

The card is presentation only: it reads a ``SpatialUiState``-shaped object from
the controller and emits user intent.  The visualiser consumes
:class:`~sonicfx.dsp.cinema.CinemaSnapshot` frames produced by a read-only
``parec`` monitor tap; it never touches the PipeWire audio graph.

Truthfulness rules baked into the painting:

* binaural/speaker output is labelled *estimated* because eight virtual feeds
  have already been collapsed to two channels;
* discrete output is labelled *measured* and the indicator count matches the
  physical channel count reported by the device (5.1 has no separate sides);
* the LFE indicator is explicitly non-directional.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QThread, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from sonicfx.dsp.cinema import CHANNEL_ANGLES, CHANNEL_LABELS, CinemaSnapshot
from sonicfx.logging_setup import get_logger
from sonicfx.pipewire.tap import LevelTap, TapError
from sonicfx.ui.theme import repolish

log = get_logger("ui.cinema")

__all__ = ["CinemaCard", "CinemaStage", "CinemaTap", "CinemaWorker"]

_FRONT_INDEXES = (0, 1, 2)
_SIDE_INDEXES = (4, 5)
_REAR_INDEXES = (6, 7)
_LFE_INDEX = 3


def stage_caption(mode: str, channels: int, enabled: bool) -> str:
    """Honest bottom-of-stage caption for the effective renderer.

    Speaker and binaural output are both two-channel results, but they are not
    the same renderer: the caption must never call transaural stereo "HRTF".
    """
    if not enabled:
        return "VIRTUAL SURROUND OFF · EQ CHAIN UNAFFECTED"
    if mode == "discrete":
        return (
            "DISCRETE 7.1 · 8 PHYSICAL CHANNELS · MEASURED"
            if channels >= 8
            else "DISCRETE 5.1 · 6 PHYSICAL CHANNELS · MEASURED"
        )
    if mode == "binaural":
        return "HRTF BINAURAL · ESTIMATED FROM STEREO OUTPUT"
    if mode == "bass_only":
        if channels >= 6:
            return "BASS ONLY · MONO BASS → PHYSICAL LFE · OTHER CHANNELS MUTED"
        return "BASS ONLY · MONO BASS → BOTH STEREO CHANNELS · NOT LFE"
    return "TRANSAURAL STEREO · ESTIMATED FROM STEREO OUTPUT"


@dataclass(frozen=True)
class CinemaTap:
    """One read-only capture target for the visualiser."""

    target: str
    channels: int


class CinemaWorker(QThread):
    """Passive monitor worker for the Virtual Cinema visualiser.

    The worker restarts the capture when the target or its channel count
    changes, so a device switch from stereo to 5.1/7.1 cannot leave the
    analyser reading the old layout.  It never runs in the paint thread.
    """

    snapshot = Signal(object)

    READ_TIMEOUT_S = 0.06
    RETRY_DELAY_S = 0.75
    IDLE_WAIT_S = 0.25
    MIN_LIFETIME_S = 1.0

    def __init__(
        self,
        target_provider,
        *,
        sample_rate: int = 48_000,
        tap_factory=LevelTap,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._target_provider = target_provider
        self._sample_rate = int(sample_rate)
        self._tap_factory = tap_factory
        self._refresh = threading.Event()
        self._stop = threading.Event()

    def refresh(self) -> None:
        self._refresh.set()

    def stop(self) -> None:
        self._stop.set()
        self._refresh.set()

    def run(self) -> None:  # noqa: C901 - explicit capture loop is clearer
        capturing = False
        while True:
            if self._stop.is_set():
                break
            spec = self._target_provider()
            if spec is None:
                self._refresh.clear()
                if capturing:
                    capturing = False
                    self.snapshot.emit(CinemaSnapshot.idle())
                if self._stop.wait(self.IDLE_WAIT_S):
                    break
                continue
            self._refresh.clear()
            started = time.monotonic()
            try:
                tap = self._tap_factory(spec.target, channels=spec.channels)
                tap.start()
            except TapError as exc:
                log.warning("cinema target %r unavailable: %s", spec.target, exc)
                self.snapshot.emit(CinemaSnapshot.idle(spec.channels))
                if self._stop.wait(self.RETRY_DELAY_S):
                    break
                continue
            capturing = True
            analyzer = self._analyzer(spec.channels)
            try:
                outcome = self._drain(tap, analyzer, spec)
            except Exception:  # noqa: BLE001 - the visualiser never crashes Qt
                log.exception("cinema drain failed")
                self.snapshot.emit(CinemaSnapshot.idle(spec.channels))
                outcome = "dead"
            lifetime = time.monotonic() - started
            tap.stop()
            if outcome == "stop":
                break
            backoff = 0.0 if lifetime >= self.MIN_LIFETIME_S else self.RETRY_DELAY_S
            if backoff and self._stop.wait(backoff):
                break
        self.snapshot.emit(CinemaSnapshot.idle())

    def _analyzer(self, channels: int):
        from sonicfx.dsp.cinema import CinemaAnalyzer, CinemaConfig

        return CinemaAnalyzer(
            CinemaConfig(sample_rate=self._sample_rate),
            device_channels=channels,
        )

    def _drain(self, tap, analyzer, spec: CinemaTap) -> str:
        while True:
            if self._stop.is_set():
                return "stop"
            if self._refresh.is_set():
                self._refresh.clear()
                return "refresh"
            current = self._target_provider()
            if current is None or current != spec:
                return "retarget"
            frames = tap.read_frames(timeout=self.READ_TIMEOUT_S)
            if frames is None:
                return "dead"
            if frames.size == 0:
                continue
            self.snapshot.emit(analyzer.process(frames))


class CinemaStage(QWidget):
    """Top-down 7.1 cinema plan with real, audio-driven activity."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("Virtual Cinema 7.1 visualiser")
        self.setMinimumHeight(208)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._snapshot = CinemaSnapshot.idle()
        self._enabled = True
        self._mode = "binaural"
        self._channels = 2
        self._theatre = False
        self._pulse = 0.0

    # -- state --------------------------------------------------------------
    def set_snapshot(self, snapshot: CinemaSnapshot) -> None:
        previous = self._snapshot
        self._snapshot = snapshot
        strongest = max(snapshot.activities, default=0.0)
        if snapshot.silent:
            self._pulse *= 0.80
        else:
            self._pulse = min(
                1.0,
                self._pulse * 0.86 + snapshot.transient * 0.10 + strongest * 0.08,
            )
        # A silent monitor can emit many identical frames every second.
        if snapshot.silent and previous.silent and self._pulse < 0.001:
            return
        if previous.seq != snapshot.seq or previous.silent != snapshot.silent:
            self.update()

    def set_geometry(
        self, *, mode: str, channels: int, enabled: bool, theatre: bool = False
    ) -> None:
        changed = (
            mode != self._mode
            or channels != self._channels
            or enabled != self._enabled
            or theatre != self._theatre
        )
        self._mode = mode
        self._channels = int(channels)
        self._enabled = bool(enabled)
        self._theatre = bool(theatre)
        if changed:
            self.update()

    def set_enabled(self, enabled: bool) -> None:
        if enabled != self._enabled:
            self._enabled = bool(enabled)
            self.update()

    # -- geometry ------------------------------------------------------------
    def _ring(self) -> tuple[float, float, float, float]:
        width = max(1.0, float(self.width()))
        height = max(1.0, float(self.height()))
        cx = width * 0.5
        cy = height * 0.56
        rx = min(width * 0.37, height * 1.10)
        ry = height * 0.34
        return cx, cy, rx, ry

    @staticmethod
    def _point(cx: float, cy: float, rx: float, ry: float, angle: float):
        radians = math.radians(angle)
        return cx + rx * math.sin(radians), cy - ry * math.cos(radians)

    # -- painting ------------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        self._paint_background(painter, rect)
        if rect.width() < 180 or rect.height() < 120:
            painter.end()
            return
        if self._mode == "bass_only":
            self._paint_bass_only(painter, rect)
            painter.end()
            return
        cx, cy, rx, ry = self._ring()
        snapshot = self._snapshot
        activities = snapshot.activities if self._enabled else (0.0,) * 8
        mapped = snapshot.mapped if self._enabled else (False,) * 8

        self._paint_grid(painter, rect, cx, cy, rx, ry)
        if self._theatre:
            self._paint_theatre_hall(painter, rect, cx, cy, rx, ry, activities)
        self._paint_ring(painter, cx, cy, rx, ry)
        self._paint_paths(painter, cx, cy, rx, ry, activities, mapped)
        self._paint_direction(painter, cx, cy, rx, ry, snapshot)
        self._paint_listener(painter, cx, cy)
        self._paint_speakers(painter, cx, cy, rx, ry, activities, mapped)
        self._paint_caption(painter, rect)
        painter.end()

    def _paint_background(self, painter: QPainter, rect: QRectF) -> None:
        path = QPainterPath()
        path.addRoundedRect(rect, 13.0, 13.0)
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0.0, QColor("#0a0f1c"))
        gradient.setColorAt(0.55, QColor("#111827"))
        gradient.setColorAt(1.0, QColor("#0b1220"))
        painter.fillPath(path, gradient)
        painter.setPen(QPen(QColor(255, 255, 255, 14), 1.0))
        painter.drawPath(path)

    def _paint_bass_only(self, painter: QPainter, rect: QRectF) -> None:
        """A deliberately non-surround plan for the mono bass-only mode.

        Drawing eight speaker indicators here would claim separation the renderer
        does not create.  The plan shows one non-directional bass source, the
        listener, and a level halo driven by the measured/estimated bass energy.
        """
        snapshot = self._snapshot if self._enabled else CinemaSnapshot.idle(self._channels)
        activity = float(snapshot.activities[_LFE_INDEX]) if self._enabled else 0.0
        level = max(snapshot.level, default=0.0) if self._enabled else 0.0
        cx = rect.center().x()
        cy = rect.center().y() + rect.height() * 0.10
        radius = min(rect.width() * 0.22, rect.height() * 0.30)

        painter.save()
        painter.setClipRect(rect.adjusted(2, 2, -2, -2))
        for index in range(4):
            ring = radius * (1.05 + 0.48 * index)
            alpha = int((18 + 82 * activity) * (1.0 - index * 0.20))
            colour = QColor(154, 107, 255, max(0, alpha))
            painter.setPen(QPen(colour, 1.0 + 1.6 * activity))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), ring, ring * 0.70)

        sub = QRectF(cx - 38.0, cy - radius * 1.55, 76.0, 45.0)
        glow = QRadialGradient(cx, sub.center().y(), 95.0)
        glow.setColorAt(0.0, QColor(154, 107, 255, 90 + int(100 * activity)))
        glow.setColorAt(1.0, QColor(154, 107, 255, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QPointF(cx, sub.center().y()), 95.0, 70.0)

        path = QPainterPath()
        path.addRoundedRect(sub, 8.0, 8.0)
        painter.setPen(QPen(QColor(154, 107, 255, 170 + int(60 * activity)), 1.2))
        painter.setBrush(QColor(29, 25, 48, 235))
        painter.drawPath(path)
        painter.setBrush(QColor(154, 107, 255, 60 + int(120 * activity)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx - 17.0, sub.center().y()), 11.0, 11.0)
        painter.drawEllipse(QPointF(cx + 17.0, sub.center().y()), 7.0, 7.0)
        painter.setPen(QColor("#e8ecf6"))
        font = QFont(self.font())
        font.setPointSizeF(max(6.8, font.pointSizeF() - 2.4))
        font.setBold(activity > 0.35)
        painter.setFont(font)
        painter.drawText(
            QRectF(cx - 80.0, sub.top() - 15.0, 160.0, 13.0),
            Qt.AlignmentFlag.AlignHCenter,
            "PHYSICAL LFE" if self._channels >= 6 else "MONO BASS",
        )

        painter.setPen(QPen(QColor(255, 255, 255, 40), 1.0))
        painter.setBrush(QColor(23, 30, 48))
        painter.drawEllipse(QPointF(cx, cy + radius * 0.30), 10.0, 10.0)
        painter.setBrush(QColor(154, 107, 255, 190))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(cx, cy + radius * 0.30), 4.0, 4.0)
        painter.setPen(QColor(139, 147, 167))
        font.setBold(False)
        painter.setFont(font)
        painter.drawText(
            QRectF(cx - 50.0, cy + radius * 0.30 + 13.0, 100.0, 13.0),
            Qt.AlignmentFlag.AlignHCenter,
            "LISTENER",
        )

        meter = QRectF(rect.left() + 18.0, rect.top() + 16.0, min(190.0, rect.width() * 0.34), 4.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(46, 54, 74, 220))
        painter.drawRoundedRect(meter, 2.0, 2.0)
        if activity > 0.005:
            filled = QRectF(meter.left(), meter.top(), meter.width() * activity, meter.height())
            painter.setBrush(QColor(154, 107, 255))
            painter.drawRoundedRect(filled, 2.0, 2.0)
        painter.setPen(QColor(107, 116, 136))
        font.setPointSizeF(max(6.5, font.pointSizeF() - 3.0))
        painter.setFont(font)
        painter.drawText(
            QRectF(rect.left() + 18.0, rect.top() + 23.0, 190.0, 13.0),
            Qt.AlignmentFlag.AlignLeft,
            f"BASS ENERGY {int(round(activity * 100)):d}% · LEVEL {level:.2f}",
        )
        painter.restore()
        self._paint_caption(painter, rect)

    def _paint_theatre_hall(
        self,
        painter: QPainter,
        rect: QRectF,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        activities: tuple[float, ...],
    ) -> None:
        """Venue dressing for the theatre hall: screen ahead, seats behind.

        This is decoration only — it never claims extra channels.  The screen
        glow follows the measured/estimated front/centre activity, and the
        seating arcs mark the rear half the hall tuning envelops.
        """
        painter.save()
        painter.setClipRect(rect.adjusted(2, 2, -2, -2))
        front = max(activities[0], activities[1], activities[2]) if self._enabled else 0.0
        screen_w = rx * 1.25
        screen = QRectF(cx - screen_w / 2, rect.top() + 12.0, screen_w, 15.0)
        glow = QRadialGradient(screen.center(), screen_w * 0.62)
        glow.setColorAt(0.0, QColor(255, 214, 140, 40 + int(110 * front)))
        glow.setColorAt(1.0, QColor(255, 214, 140, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(screen.adjusted(-18.0, -14.0, 18.0, 14.0))
        painter.setPen(QPen(QColor(255, 204, 102, 150 + int(80 * front)), 1.2))
        painter.setBrush(QColor(38, 32, 22, 235))
        painter.drawRoundedRect(screen, 4.0, 4.0)
        font = QFont(self.font())
        font.setPointSizeF(max(6.5, font.pointSizeF() - 3.0))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2.0)
        painter.setFont(font)
        painter.setPen(QColor(255, 220, 160))
        painter.drawText(
            screen.adjusted(0, 1.5, 0, 0),
            Qt.AlignmentFlag.AlignCenter,
            "SCREEN",
        )
        # Seat rows: elliptical arcs through the rear (south) half.  Qt arc
        # angles run clockwise from east, so 25°..155° is the rear half.
        rear_level = max(activities[6], activities[7]) if self._enabled else 0.0
        painter.setPen(QPen(QColor(140, 160, 210, 45 + int(60 * rear_level)), 1.0))
        for scale in (0.48, 0.66, 0.84):
            seat_rect = QRectF(cx - rx * scale, cy - ry * scale, 2 * rx * scale, 2 * ry * scale)
            painter.drawArc(seat_rect, 25 * 16, 130 * 16)
        # Side walls.
        painter.setPen(QPen(QColor(140, 160, 210, 34), 1.0))
        for side in (-1.0, 1.0):
            painter.drawLine(
                QPointF(cx + side * rx * 1.28, rect.top() + 30.0),
                QPointF(cx + side * rx * 1.28, rect.bottom() - 34.0),
            )
        painter.restore()

    def _paint_grid(
        self,
        painter: QPainter,
        rect: QRectF,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
    ) -> None:
        painter.save()
        painter.setClipRect(rect.adjusted(2, 2, -2, -2))
        grid = QColor(90, 120, 180, 18)
        for index in range(1, 7):
            y = rect.top() + rect.height() * index / 7.0
            painter.setPen(QPen(grid, 1.0))
            painter.drawLine(QPointF(rect.left() + 12, y), QPointF(rect.right() - 12, y))
        for index in range(-4, 5):
            x = rect.center().x() + rect.width() * index / 10.0
            painter.setPen(QPen(QColor(90, 120, 180, 10), 1.0))
            painter.drawLine(QPointF(x, rect.top() + 10), QPointF(x, rect.bottom() - 10))
        painter.restore()

    def _paint_ring(
        self, painter: QPainter, cx: float, cy: float, rx: float, ry: float
    ) -> None:
        painter.setPen(QPen(QColor(91, 124, 250, 42), 1.2))
        painter.drawEllipse(QRectF(cx - rx, cy - ry, 2 * rx, 2 * ry))
        painter.setPen(QPen(QColor(91, 124, 250, 20), 1.0, Qt.PenStyle.DashLine))
        painter.drawEllipse(
            QRectF(cx - rx * 0.58, cy - ry * 0.58, rx * 1.16, ry * 1.16)
        )

    def _paint_paths(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        activities: tuple[float, ...],
        mapped: tuple[bool, ...],
    ) -> None:
        for index, (angle, activity) in enumerate(zip(CHANNEL_ANGLES, activities, strict=True)):
            if not mapped[index]:
                continue
            x, y = self._point(cx, cy, rx, ry, angle)
            alpha = 12 + int(90 * min(1.0, activity))
            color = QColor(123, 150, 255, alpha)
            pen = QPen(color, 0.8 + 2.4 * activity)
            if index == _LFE_INDEX:
                pen.setStyle(Qt.PenStyle.DashLine)
                pen.setColor(QColor(154, 107, 255, alpha))
            painter.setPen(pen)
            painter.drawLine(QPointF(cx, cy), QPointF(x, y))

    def _paint_direction(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        snapshot: CinemaSnapshot,
    ) -> None:
        if not self._enabled or snapshot.silent:
            return
        x_norm, y_norm = snapshot.direction
        magnitude = math.hypot(x_norm, y_norm)
        if magnitude <= 0.02:
            return
        x = cx + rx * x_norm * 0.82
        y = cy - ry * y_norm * 0.82
        level = max(snapshot.level)
        radius = 7.0 + 11.0 * level

        trail = QLinearGradient(cx, cy, x, y)
        trail.setColorAt(0.0, QColor(123, 150, 255, 0))
        trail.setColorAt(0.75, QColor(123, 150, 255, 70))
        trail.setColorAt(1.0, QColor(255, 208, 138, 170))
        painter.setPen(QPen(trail, 1.4))
        painter.drawLine(QPointF(cx, cy), QPointF(x, y))

        glow = QRadialGradient(x, y, radius * 3.0)
        glow.setColorAt(0.0, QColor(255, 230, 180, 210))
        glow.setColorAt(0.35, QColor(123, 150, 255, 120))
        glow.setColorAt(1.0, QColor(91, 124, 250, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QPointF(x, y), radius * 3.0, radius * 3.0)
        painter.setBrush(QColor("#ffe6b4"))
        painter.drawEllipse(QPointF(x, y), radius * 0.42, radius * 0.42)

        if self._pulse > 0.03:
            for index in range(2):
                ring = 9.0 + 24.0 * self._pulse + index * 13.0
                alpha = int(70 * self._pulse * (1.0 - index * 0.35))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(123, 150, 255, alpha), 1.0))
                painter.drawEllipse(QPointF(x, y), ring * 1.35, ring)

    def _paint_listener(self, painter: QPainter, cx: float, cy: float) -> None:
        painter.setPen(QPen(QColor(255, 255, 255, 40), 1.0))
        painter.setBrush(QColor(23, 30, 48))
        head = QRectF(cx - 9.0, cy - 9.0, 18.0, 18.0)
        painter.drawEllipse(head)
        painter.setBrush(QColor(123, 150, 255, 190))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QRectF(cx - 3.4, cy - 3.4, 6.8, 6.8))
        painter.setPen(QPen(QColor(139, 147, 167, 150), 1.0))
        font = QFont(self.font())
        font.setPointSizeF(max(6.5, font.pointSizeF() - 3.0))
        painter.setFont(font)
        painter.drawText(
            QRectF(cx - 40.0, cy + 12.0, 80.0, 14.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            "LISTENER",
        )

    def _paint_speakers(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        rx: float,
        ry: float,
        activities: tuple[float, ...],
        mapped: tuple[bool, ...],
    ) -> None:
        for index, (label, angle, activity) in enumerate(
            zip(CHANNEL_LABELS, CHANNEL_ANGLES, activities, strict=True)
        ):
            if index == _LFE_INDEX:
                x = cx
                y = cy - ry * 0.50
                size = (34.0, 17.0)
            else:
                x, y = self._point(cx, cy, rx, ry, angle)
                dx = math.sin(math.radians(angle))
                dy = -math.cos(math.radians(angle))
                x += dx * 17.0
                y += dy * 15.0
                size = (44.0, 20.0)
            is_mapped = bool(mapped[index])
            chip = QRectF(x - size[0] / 2, y - size[1] / 2, size[0], size[1])
            active = min(1.0, float(activity)) if is_mapped else 0.0
            if not self._enabled:
                border = QColor(37, 43, 58, 220)
                fill = QColor(23, 27, 38, 220)
                text = QColor(107, 116, 136)
            elif is_mapped:
                border = QColor(
                    int(91 + 90 * active),
                    int(124 + 60 * active),
                    int(250 - 30 * active),
                    150 + int(80 * active),
                )
                fill = QColor(24 + int(18 * active), 31 + int(22 * active), 50 + int(30 * active))
                text = QColor("#e8ecf6") if active > 0.02 else QColor("#8b93a7")
            else:
                border = QColor(50, 57, 74, 180)
                fill = QColor(20, 24, 34, 200)
                text = QColor(107, 116, 136)
            path = QPainterPath()
            path.addRoundedRect(chip, 5.0, 5.0)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(fill)
            painter.drawPath(path)
            font = QFont(self.font())
            font.setPointSizeF(max(7.0, font.pointSizeF() - 2.0))
            font.setBold(active > 0.45)
            painter.setFont(font)
            painter.setPen(text)
            painter.drawText(
                chip.adjusted(0, 0, 0, -3 if is_mapped else 0),
                Qt.AlignmentFlag.AlignCenter,
                label if is_mapped else "—",
            )

            if is_mapped:
                bar = QRectF(chip.left() + 4.0, chip.bottom() + 2.5, chip.width() - 8.0, 2.5)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(46, 54, 74, 220))
                painter.drawRoundedRect(bar, 1.2, 1.2)
                if active > 0.005:
                    filled = QRectF(bar.left(), bar.top(), bar.width() * active, bar.height())
                    colour = QColor(100, 226, 168) if index == _LFE_INDEX else QColor(
                        123, 150, 255
                    )
                    painter.setBrush(colour)
                    painter.drawRoundedRect(filled, 1.2, 1.2)

        if self._enabled and self._channels == 6:
            font = QFont(self.font())
            font.setPointSizeF(max(6.5, font.pointSizeF() - 3.0))
            painter.setFont(font)
            painter.setPen(QColor(107, 116, 136))
            painter.drawText(
                QRectF(cx - 100.0, cy + ry * 0.84, 200.0, 13.0),
                Qt.AlignmentFlag.AlignHCenter,
                "5.1 DEVICE · SIDE PAIR FOLDED INTO REAR",
            )

    def _paint_caption(self, painter: QPainter, rect: QRectF) -> None:
        font = QFont(self.font())
        font.setPointSizeF(max(6.5, font.pointSizeF() - 3.0))
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.7)
        painter.setFont(font)
        left = stage_caption(self._mode, self._channels, self._enabled)
        if not self._enabled:
            colour = QColor(139, 147, 167)
        elif self._mode == "discrete":
            colour = QColor(100, 226, 168)
        elif self._mode == "bass_only":
            colour = QColor(178, 150, 255)
        else:
            colour = QColor(255, 204, 102)
        painter.setPen(colour)
        painter.drawText(
            QRectF(rect.left() + 13.0, rect.bottom() - 20.0, rect.width() * 0.64, 14.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            left,
        )
        painter.setPen(QColor(107, 116, 136))
        right_text = (
            "DUAL MONO · NOT LFE"
            if self._mode == "bass_only" and self._channels < 6
            else "LFE IS NON-DIRECTIONAL"
        )
        painter.drawText(
            QRectF(
                rect.right() - rect.width() * 0.34 - 13.0,
                rect.bottom() - 20.0,
                rect.width() * 0.34,
                14.0,
            ),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            right_text,
        )
        painter.setPen(QPen(QColor(37, 43, 58, 230), 1.0))
        painter.drawLine(
            QPointF(rect.left() + 13.0, rect.bottom() - 27.0),
            QPointF(rect.right() - 13.0, rect.bottom() - 27.0),
        )


class CinemaCard(QFrame):
    """The complete Virtual Cinema 7.1 status and controls card."""

    enabled_changed = Signal(bool)
    amount_changed = Signal(int)
    width_changed = Signal(int)
    bass_changed = Signal(int)
    crossover_changed = Signal(int)
    gain_changed = Signal(int)
    phase_changed = Signal(int)
    mode_changed = Signal(str)
    layout_changed = Signal(str)
    room_changed = Signal(str)
    theatre_requested = Signal()
    music_profile_requested = Signal()
    soundtrack_requested = Signal()
    test_requested = Signal()
    reset_requested = Signal()
    output_changed = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self._updating = False
        self._state = None
        self._worker = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(9)

        header = QHBoxLayout()
        header.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        self._title = QLabel("SONICFX VIRTUAL CINEMA 7.1")
        self._title.setObjectName("CinemaTitle")
        titles.addWidget(self._title)
        self._status = QLabel("Virtual surround off")
        self._status.setObjectName("CinemaStatus")
        titles.addWidget(self._status)
        header.addLayout(titles)
        header.addStretch(1)
        self._enable = QCheckBox("Virtual surround")
        self._enable.setCursor(Qt.CursorShape.PointingHandCursor)
        self._enable.setAccessibleName("Enable virtual surround")
        header.addWidget(self._enable, 0, Qt.AlignmentFlag.AlignVCenter)
        self._theatre = QPushButton("Cinema Theatre")
        self._theatre.setObjectName("Ghost")
        self._theatre.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theatre.setAccessibleName("Apply the Cinema Theatre scene")
        self._theatre.setToolTip(
            "One-click theatre scene: Cinema Theatre EQ, theatre hall room, "
            "7.1.4 bed, 90% intensity, 85% width, 70% bass. Output mode stays "
            "Auto for your device."
        )
        header.addWidget(self._theatre, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)

        self._stage = CinemaStage()
        layout.addWidget(self._stage, 1)

        sliders = QGridLayout()
        sliders.setHorizontalSpacing(9)
        sliders.setVerticalSpacing(5)
        self._amount, self._amount_value = self._add_slider(
            sliders, 0, "Intensity", "Surround intensity"
        )
        self._bass, self._bass_value = self._add_slider(
            sliders, 3, "Bass", "Punch and deep LFE bass enhancement"
        )
        self._width, self._width_value = self._add_slider(
            sliders, 6, "Width", "Side and rear spatial width"
        )
        self._crossover, self._crossover_value = self._add_slider(
            sliders,
            0,
            "Crossover",
            "Bass-only low-pass crossover",
            row=1,
            minimum=40,
            maximum=160,
            step=5,
            value=80,
        )
        self._gain, self._gain_value = self._add_slider(
            sliders,
            3,
            "Sub gain",
            "Bass-only output gain in decibels",
            row=1,
            minimum=-24,
            maximum=12,
            step=1,
            value=0,
        )
        self._phase, self._phase_value = self._add_slider(
            sliders,
            6,
            "Phase",
            "Bass-only phase at the crossover",
            row=1,
            minimum=0,
            maximum=180,
            step=5,
            value=0,
        )
        self._crossover_value.setText("80 Hz")
        self._gain_value.setText("0 dB")
        self._phase_value.setText("0°")
        layout.addLayout(sliders)

        secondary = QHBoxLayout()
        secondary.setSpacing(7)
        self._mode = QComboBox()
        for value, label in (
            ("auto", "Auto (from device)"),
            ("binaural", "Headphones · binaural"),
            ("speaker", "Stereo speakers · transaural"),
            ("discrete", "Multichannel · discrete"),
            ("bass_only", "Bass only · cinema LFE bass"),
        ):
            self._mode.addItem(label, value)
        self._mode.setMinimumWidth(172)
        self._mode.setAccessibleName("Virtual cinema output mode")
        secondary.addWidget(self._caption("Output"))
        secondary.addWidget(self._mode)

        self._layout = QComboBox()
        self._layout.addItem("7.1 · no height", "7.1")
        self._layout.addItem("7.1.4 · height", "7.1.4")
        self._layout.setMinimumWidth(112)
        self._layout.setAccessibleName("Virtual speaker bed")
        secondary.addWidget(self._caption("Bed"))
        secondary.addWidget(self._layout)

        self._room = QComboBox()
        self._room.addItem("Small room", "small")
        self._room.addItem("Medium room", "medium")
        self._room.addItem("Large cinema", "large")
        self._room.addItem("Cinema theatre hall", "theatre")
        self._room.setMinimumWidth(106)
        self._room.setAccessibleName("Virtual room size")
        secondary.addWidget(self._caption("Room"))
        secondary.addWidget(self._room)
        secondary.addStretch(1)

        self._test = QPushButton("Audio test")
        self._test.setObjectName("Ghost")
        self._test.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test.setToolTip("Play a quiet channel and direction probe")
        secondary.addWidget(self._test)
        self._reset = QPushButton("Reset")
        self._reset.setObjectName("Ghost")
        self._reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset.setToolTip("Restore the default virtual cinema settings")
        secondary.addWidget(self._reset)
        layout.addLayout(secondary)

        device_row = QHBoxLayout()
        device_row.setSpacing(7)
        device_row.addWidget(self._caption("Device"))
        self.output_combo = QComboBox()
        self.output_combo.setMinimumWidth(280)
        self.output_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.output_combo.setAccessibleName("Playback output device")
        device_row.addWidget(self.output_combo, 1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("Ghost")
        self.refresh_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_button.setToolTip("Rescan available hardware outputs")
        device_row.addWidget(self.refresh_button)
        self._music_profile = QPushButton("Switch to music (A2DP)")
        self._music_profile.setObjectName("Ghost")
        self._music_profile.setCursor(Qt.CursorShape.PointingHandCursor)
        self._music_profile.setToolTip(
            "Use high-fidelity Bluetooth playback on this device. "
            "Switch to the built-in microphone first if the headset mic is in use."
        )
        self._music_profile.hide()
        device_row.addWidget(self._music_profile)
        self._soundtrack = QPushButton("Play Black Meridian · 7.1.4")
        self._soundtrack.setObjectName("Ghost")
        self._soundtrack.setCursor(Qt.CursorShape.PointingHandCursor)
        self._soundtrack.setVisible(False)
        device_row.addWidget(self._soundtrack)
        layout.addLayout(device_row)

        self._test_message = QLabel()
        self._test_message.setObjectName("Muted")
        self._test_message.setWordWrap(True)
        self._test_message.setVisible(False)
        layout.addWidget(self._test_message)

        self._hint = QLabel()
        self._hint.setObjectName("Faint")
        self._hint.setWordWrap(True)
        layout.addWidget(self._hint)

        self._enable.toggled.connect(self._on_enabled)
        self._amount.valueChanged.connect(self._on_amount)
        self._bass.valueChanged.connect(self._on_bass)
        self._width.valueChanged.connect(self._on_width)
        self._crossover.valueChanged.connect(self._on_crossover)
        self._gain.valueChanged.connect(self._on_gain)
        self._phase.valueChanged.connect(self._on_phase)
        self._mode.currentIndexChanged.connect(self._on_mode)
        self._layout.currentIndexChanged.connect(self._on_layout)
        self._room.currentIndexChanged.connect(self._on_room)
        self._theatre.clicked.connect(self.theatre_requested)
        self._music_profile.clicked.connect(self.music_profile_requested)
        self._soundtrack.clicked.connect(self.soundtrack_requested)
        self._test.clicked.connect(self.test_requested)
        self._reset.clicked.connect(self.reset_requested)
        self.output_combo.currentIndexChanged.connect(self._on_output)
        self.refresh_button.clicked.connect(self.refresh_requested)

    # -- construction helpers ----------------------------------------------
    @staticmethod
    def _caption(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("StatCaption")
        return label

    def _add_slider(
        self,
        grid: QGridLayout,
        column: int,
        title: str,
        accessible: str,
        *,
        row: int = 0,
        minimum: int = 0,
        maximum: int = 100,
        step: int = 1,
        value: int = 0,
    ) -> tuple[QSlider, QLabel]:
        label = self._caption(title)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum, maximum)
        slider.setSingleStep(step)
        slider.setPageStep(max(step, (maximum - minimum) // 10))
        # A live change can restart the native graph. Preview the label on
        # every move, but commit only on release, even during a slow drag.
        slider.setTracking(False)
        slider.sliderMoved.connect(self._show_slider_values)
        slider.setValue(value)
        slider.setMinimumWidth(95)
        slider.setAccessibleName(accessible)
        value_label = QLabel("")
        value_label.setObjectName("Muted")
        value_label.setMinimumWidth(46)
        grid.addWidget(label, row, column)
        grid.addWidget(slider, row, column + 1)
        grid.addWidget(value_label, row, column + 2)
        grid.setColumnStretch(column + 1, 1)
        return slider, value_label

    def _show_slider_values(self) -> None:
        self._amount_value.setText(f"{self._amount.sliderPosition()}%")
        self._bass_value.setText(f"{self._bass.sliderPosition()}%")
        self._width_value.setText(f"{self._width.sliderPosition()}%")
        self._crossover_value.setText(f"{self._crossover.sliderPosition()} Hz")
        gain = self._gain.sliderPosition()
        self._gain_value.setText(f"{gain:+d} dB" if gain else "0 dB")
        self._phase_value.setText(f"{self._phase.sliderPosition()}°")

    # -- worker binding ------------------------------------------------------
    def bind_worker(self, worker: CinemaWorker | None) -> None:
        if self._worker is not None:
            try:
                self._worker.snapshot.disconnect(self._stage.set_snapshot)
            except (RuntimeError, TypeError):
                pass
        self._worker = worker
        if worker is not None:
            worker.snapshot.connect(self._stage.set_snapshot)

    # -- presentation --------------------------------------------------------
    def apply_state(self, state, sinks=None) -> None:
        self._state = state
        enabled = bool(getattr(state, "enabled", False))
        mode = str(getattr(state, "effective_mode", "speaker"))
        channels = int(getattr(state, "output_channels", 2))
        running = bool(getattr(state, "running", False))
        fixed = bool(getattr(state, "fixed_mode", False))
        fallback = str(getattr(state, "fallback", "") or "")
        layout = str(getattr(state, "layout", "7.1"))

        self._updating = True
        try:
            self._enable.setChecked(enabled)
            if not self._amount.isSliderDown():
                self._amount.setValue(int(getattr(state, "amount", 75)))
            if not self._bass.isSliderDown():
                self._bass.setValue(int(getattr(state, "bass", 50)))
            if not self._width.isSliderDown():
                self._width.setValue(int(getattr(state, "width", 65)))
            if not self._crossover.isSliderDown():
                self._crossover.setValue(int(getattr(state, "crossover", 80)))
            if not self._gain.isSliderDown():
                self._gain.setValue(int(getattr(state, "gain_db", 0)))
            if not self._phase.isSliderDown():
                self._phase.setValue(int(getattr(state, "phase", 0)))
            self._show_slider_values()
            self._set_combo(self._mode, getattr(state, "mode", "auto"))
            self._set_combo(self._layout, layout)
            self._set_combo(self._room, getattr(state, "room", "medium"))
        finally:
            self._updating = False

        self._enable.setText("Virtual surround on" if enabled else "Virtual surround")
        self._mode.setEnabled(not fixed)
        self._mode.setToolTip(
            "Pinned by the Headphones preset; select another preset to "
            "choose a different output mode."
            if fixed
            else "Auto follows the selected device's real channel count."
        )
        self._layout.setEnabled(enabled and mode == "binaural")
        self._layout.setToolTip(
            "Virtual bed used by the HRTF renderer; discrete output follows the "
            "device's physical layout."
            if mode == "binaural"
            else "The bed selector applies to binaural headphones only."
        )
        theatre = str(getattr(state, "room", "")) == "theatre"
        self._theatre.setToolTip(
            "Cinema Theatre is active: hall room, theatre EQ and surround "
            "tuning. Click to re-apply the scene defaults."
            if theatre
            else "One-click theatre scene: Cinema Theatre EQ, theatre hall "
            "room, 7.1.4 bed, 90% intensity, 85% width, 70% bass. Output "
            "mode stays Auto for your device."
        )
        self._room.setEnabled(enabled and mode in ("binaural", "speaker"))
        self._room.setToolTip(
            "Synthetic room character. Cinema theatre hall is a larger "
            "venue with a longer predelay and more enveloping surrounds."
            if mode in ("binaural", "speaker")
            else "Discrete output uses the real room acoustics; the theatre "
            "hall surround tuning still applies."
        )
        playing = bool(getattr(state, "soundtrack_playing", False))
        ready = bool(getattr(state, "soundtrack_ready", False))
        headphone = bool(getattr(state, "soundtrack_headphone", False))
        preparing = bool(getattr(state, "soundtrack_preparing", False))
        bluetooth_call = bool(getattr(state, "bluetooth_call", False))
        monitor_available = bool(
            getattr(state, "soundtrack_monitor_available", False)
        )
        self._music_profile.setVisible(bluetooth_call and not playing)
        self._soundtrack.setVisible(
            bool(getattr(state, "soundtrack_available", False)) and (playing or not bluetooth_call)
        )
        # Stay clickable on every output so an incompatible map gets an explicit
        # explanation instead of a dead control, and preparation can be cancelled.
        # The controller plays direct 7.1.4 only on a 12-port sink and offers the
        # clearly labelled derived 2-channel headphone monitor on stereo outputs.
        self._soundtrack.setEnabled(True)
        if playing:
            self._soundtrack.setText("Stop Black Meridian")
            if headphone:
                tip = (
                    "Stop the derived 2-channel HRTF headphone monitor; genuine "
                    "7.1.4 playback still requires a 12-port physical device."
                )
            else:
                tip = (
                    "Stop direct 12-channel playback on the selected device; the "
                    "virtual processing remains bypassed."
                )
        elif preparing:
            self._soundtrack.setText("Preparing headphone monitor…")
            tip = (
                "Preparing the cached 2-channel HRTF monitor from the 7.1.4 "
                "master (headphones recommended). This is not 7.1.4 "
                "loudspeaker output; changing output or starting a probe "
                "cancels preparation."
            )
        elif ready:
            self._soundtrack.setText("Play Black Meridian · 7.1.4")
            tip = (
                "Direct 12-channel playback on the selected device, bypassing "
                "virtual processing."
            )
        elif monitor_available:
            self._soundtrack.setText("Play Black Meridian · HRTF monitor")
            tip = (
                "Derived 2-channel HRTF headphone monitor with 120 Hz bass "
                "management (headphones recommended). Not 7.1.4 loudspeaker "
                "output; the 7.1.4 and ADM masters stay untouched. The first "
                "click prepares a cached copy and starts playback automatically."
            )
        else:
            self._soundtrack.setText("Play Black Meridian · 7.1.4")
            tip = (
                "Requires a physical 7.1.4 device with all 12 named input ports "
                "(FL FR FC LFE RL RR SL SR TFL TFR TRL TRR); the derived "
                "2-channel monitor is offered only on a 2-channel physical "
                "output. Click to check the selected output."
            )
        self._soundtrack.setToolTip(tip)
        self._test.setEnabled(running and not playing)
        bass_only = mode == "bass_only"
        if playing:
            self._test.setToolTip("Stop Black Meridian to run the audio test")
        elif not running:
            self._test.setToolTip("Start the engine to run the audio test")
        elif enabled and bass_only:
            self._test.setToolTip("Play two clean bass sweeps through the selected crossover")
        else:
            self._test.setToolTip("Play a quiet channel and direction probe")
        self._amount.setEnabled(enabled and not bass_only)
        self._bass.setEnabled(enabled)
        self._width.setEnabled(enabled and not bass_only)
        self._crossover.setEnabled(enabled and bass_only)
        self._gain.setEnabled(enabled and bass_only)
        self._phase.setEnabled(enabled and bass_only)
        self._crossover.setToolTip(
            "4th-order Linkwitz-Riley low-pass. 80 Hz is the cinema default; "
            "raise it only if the main speakers are very small."
        )
        self._gain.setToolTip(
            "Output gain after the bass boost and before the limiter."
        )
        self._phase.setToolTip(
            "Delay at the crossover frequency; 180° is half a period. This "
            "rotates the bass-only signal, it does not time-align an unknown sub."
        )
        # The stage meter only knows 2/6/8 feeds. Don't draw a smaller, misleading
        # speaker map while the dedicated 12-channel file is playing.
        self._stage.setVisible(not playing)
        self._stage.set_geometry(
            mode=mode, channels=channels, enabled=enabled, theatre=theatre
        )
        self._stage.set_enabled(enabled)

        if playing:
            if headphone:
                status = "Black Meridian · 2-ch HRTF monitor · derived, not 7.1.4 output"
                status_state = "active"
            else:
                status = "Black Meridian · 7.1.4 · 12 discrete channels"
                status_state = "discrete"
        elif bluetooth_call:
            status = "Bluetooth call mode · switch to A2DP for full-quality bass and music"
            status_state = "off"
        elif not enabled:
            status = "Virtual surround off · EQ chain unaffected"
            status_state = "off"
        elif mode == "discrete":
            label = "7.1" if channels >= 8 else "5.1"
            status = f"DISCRETE {label} · {channels} physical channels · measured"
            if theatre:
                status += " · theatre hall tuning"
            status_state = "discrete"
        elif mode == "binaural":
            feeds = 8 if layout == "7.1" else 12
            status = (
                f"HRTF binaural · {feeds} virtual feeds → 2 stereo channels"
            )
            if theatre:
                status += " · theatre hall"
            status_state = "active"
        elif mode == "bass_only":
            if channels >= 6:
                status = (
                    f"BASS ONLY · mono bass → physical LFE · {channels}-channel "
                    "device"
                )
                if bool(getattr(state, "easyeffects_bridge", False)):
                    status += " · direct LFE (EasyEffects stereo bypass)"
            else:
                if bool(getattr(state, "easyeffects_bridge", False)):
                    status = (
                        "BASS ONLY · LFE-derived mono bass → EasyEffects → "
                        "both stereo channels"
                    )
                else:
                    status = (
                        "BASS ONLY · LFE-derived mono bass → both stereo "
                        "channels"
                    )
            status_state = "bass"
        else:
            # Speaker mode is a two-channel transaural renderer; it never
            # creates the eight virtual feeds the discrete/binaural beds use.
            status = "Transaural stereo · 2-channel renderer · estimated"
            if theatre:
                status += " · theatre hall ambience"
            status_state = "active"
        self._status.setText(status)
        if self._status.property("state") != status_state:
            self._status.setProperty("state", status_state)
            repolish(self._status)
        self._hint.setText(self._hint_text(state, mode, channels, layout, fallback))
        self._hint.setVisible(not playing)

        if sinks is not None:
            self.set_sinks(sinks, str(getattr(state, "device", "") or ""))

    def set_sinks(self, sinks, current: str) -> None:
        self._updating = True
        try:
            self.output_combo.clear()
            for sink in sinks:
                channels = int(getattr(sink, "channels", 2))
                label = f"{sink.description} · {channels} ch"
                self.output_combo.addItem(label, sink.name)
                index = self.output_combo.count() - 1
                self.output_combo.setItemData(
                    index, sink.name, Qt.ItemDataRole.ToolTipRole
                )
            if not sinks:
                self.output_combo.addItem("No output device found", "")
            self.output_combo.setEnabled(bool(sinks))
            index = self.output_combo.findData(current)
            if index >= 0:
                self.output_combo.setCurrentIndex(index)
        finally:
            self._updating = False

    def show_test_message(self, text: str) -> None:
        message = " ".join(str(text).split())[:320]
        self._test_message.setText(message)
        self._test_message.setVisible(bool(message))

    @staticmethod
    def _hint_text(
        state, mode: str, channels: int, layout: str, fallback: str
    ) -> str:
        if getattr(state, "bluetooth_call", False):
            return (
                "The headset is using a reduced-bandwidth voice connection. "
                "Use the built-in microphone and switch to music mode to restore "
                "full-range playback and the headphone monitor."
            )
        parts: list[str] = []
        if fallback:
            parts.append("Fallback: " + fallback)
        if not bool(getattr(state, "enabled", False)):
            parts.append(
                "Enable virtual surround to build the HRTF or discrete stage. "
                "Your equaliser and device routing continue to work normally."
            )
        elif mode == "discrete":
            layout = "7.1" if channels >= 8 else "5.1"
            parts.append(
                f"The selected device reports {channels} real channels. The graph "
                f"upmixes stereo input to discrete {layout} and writes the device's "
                "physical channels. Per-channel indicators are measured from the "
                "device monitor; LFE is non-directional."
            )
        elif mode == "bass_only":
            crossover = int(getattr(state, "crossover", 80))
            gain = int(getattr(state, "gain_db", 0))
            phase = int(getattr(state, "phase", 0))
            if channels >= 6:
                bridge_note = (
                    " EasyEffects is stereo, so this true LFE path bypasses "
                    "the bridge."
                    if bool(getattr(state, "easyeffects_bridge", False))
                    else ""
                )
                parts.append(
                    f"Stereo is summed to mono and low-passed with a 4th-order "
                    f"Linkwitz-Riley crossover at {crossover} Hz, then written to "
                    f"the device's real LFE channel. The other {channels - 1} "
                    "physical channels are muted. This device genuinely exposes "
                    "an LFE/subwoofer channel; the result is still a mono bass "
                    f"extract, not decoded 5.1/7.1 content.{bridge_note}"
                )
            else:
                bridge_note = (
                    " The LFE-derived mono bus is sent through EasyEffects "
                    "Bass Enhancer and Bass Loudness before the stereo fold-down."
                    if bool(getattr(state, "easyeffects_bridge", False))
                    else ""
                )
                parts.append(
                    f"Stereo is summed to mono and low-passed with a 4th-order "
                    f"Linkwitz-Riley crossover at {crossover} Hz. The selected "
                    f"device reports {channels} channels, so the same mono bass is "
                    "sent identically to FL and FR. This is an LFE-derived "
                    "dual-mono stereo fold-down, not a discrete LFE channel; "
                    f"no subwoofer output is invented.{bridge_note}"
                )
            parts.append(
                f"Bass boost is a 40 Hz shelf; output gain is {gain:+d} dB and "
                f"phase is {phase}° at the crossover (a delay, not time alignment "
                "with an unknown subwoofer). The limiter still protects the output."
            )
        elif mode == "binaural" and layout == "7.1.4":
            parts.append(
                "Measured SOFA HRTFs render eleven virtual speakers plus LFE "
                "(including four height feeds) to stereo. The eight bed "
                "indicators are estimated from the processed stereo output; "
                "height feeds are not shown."
            )
        elif mode == "binaural":
            parts.append(
                "Measured SOFA HRTFs render the eight virtual feeds to stereo. "
                "The eight indicators are estimated from the processed stereo "
                "output, not measured per virtual channel."
            )
        else:
            parts.append(
                "A two-channel transaural renderer creates width and room "
                "reflections. The eight indicators are estimated from the "
                "processed stereo output; no additional physical channels exist."
            )
        if (
            bool(getattr(state, "enabled", False))
            and str(getattr(state, "room", "")) == "theatre"
            and mode != "bass_only"
        ):
            parts.append(
                "Cinema Theatre hall: a longer screen-to-seat predelay, a "
                "longer diffuse decay and more enveloping side/rear feeds "
                "(with longer hall delays) wrap the sound around the "
                "listener, while the band-limited centre keeps dialogue "
                "anchored to the screen. Synthetic hall, not a measured "
                "theatre, and not object audio."
            )
        if (
            mode not in ("bass_only", "discrete")
            and not bool(getattr(state, "available", True))
        ):
            parts.append(
                "No SOFA HRTF file was found; binaural mode falls back to the "
                "stereo transaural renderer."
            )
        if not bool(getattr(state, "limiter", True)):
            parts.append(
                "The SWH look-ahead limiter is missing, so fixed headroom is used."
            )
        return " ".join(parts)

    @staticmethod
    def _set_combo(combo: QComboBox, value) -> None:
        index = combo.findData(str(value))
        if index >= 0:
            combo.setCurrentIndex(index)

    # -- signals -------------------------------------------------------------
    def _on_enabled(self, checked: bool) -> None:
        if not self._updating:
            self.enabled_changed.emit(bool(checked))

    def _on_amount(self, value: int) -> None:
        self._amount_value.setText(f"{int(value)}%")
        if not self._updating:
            self.amount_changed.emit(int(value))

    def _on_bass(self, value: int) -> None:
        self._bass_value.setText(f"{int(value)}%")
        if not self._updating:
            self.bass_changed.emit(int(value))

    def _on_width(self, value: int) -> None:
        self._width_value.setText(f"{int(value)}%")
        if not self._updating:
            self.width_changed.emit(int(value))

    def _on_crossover(self, value: int) -> None:
        self._crossover_value.setText(f"{int(value)} Hz")
        if not self._updating:
            self.crossover_changed.emit(int(value))

    def _on_gain(self, value: int) -> None:
        self._gain_value.setText(f"{int(value):+d} dB" if int(value) else "0 dB")
        if not self._updating:
            self.gain_changed.emit(int(value))

    def _on_phase(self, value: int) -> None:
        self._phase_value.setText(f"{int(value)}°")
        if not self._updating:
            self.phase_changed.emit(int(value))

    def _on_mode(self, _index: int) -> None:
        if self._updating:
            return
        value = self._mode.currentData()
        if isinstance(value, str):
            self.mode_changed.emit(value)

    def _on_layout(self, _index: int) -> None:
        if self._updating:
            return
        value = self._layout.currentData()
        if isinstance(value, str):
            self.layout_changed.emit(value)

    def _on_room(self, _index: int) -> None:
        if self._updating:
            return
        value = self._room.currentData()
        if isinstance(value, str):
            self.room_changed.emit(value)

    def _on_output(self, _index: int) -> None:
        if self._updating:
            return
        value = self.output_combo.currentData()
        if isinstance(value, str) and value:
            self.output_changed.emit(value)
