"""Explicit routing of the SonicFX chain playback to a chosen output device.

The chain's playback side is a passive ``Stream/Output/Audio`` node. SonicFX
never lets the session manager guess where it goes: the user picks an output in
the GUI and this module links ``<playback>:output_FL/FR`` to that device's
input ports with ``pw-link``, removing any previous links from our playback
node first. Routing into SonicFX itself is refused (loop prevention).

All of this is control plane: no Python runs in the audio graph.
"""
from __future__ import annotations

import json
import math
import subprocess
import time
from dataclasses import dataclass

__all__ = [
    "CHANNELS_714",
    "LinkPair",
    "SinkInfo",
    "WiringError",
    "default_sink_name",
    "link_playback",
    "list_sinks",
    "select_link_pairs",
    "sink_infos_from_dump",
    "switch_to_music_profile",
]

# WAVEFORMATEXTENSIBLE order. PipeWire calls the back speakers RL/RR and TRL/TRR.
CHANNELS_714 = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "TFL", "TFR", "TRL", "TRR")


class WiringError(RuntimeError):
    """The chain could not be routed to the requested output."""


@dataclass(frozen=True)
class SinkInfo:
    """One selectable hardware/virtual output with Auto-mode metadata."""

    name: str
    serial: int
    description: str
    is_default: bool = False
    icon_name: str = ""
    form_factor: str = ""
    api: str = ""
    channels: int = 2
    discrete_714: bool = False
    stereo_pair: bool = False
    bluetooth_call: bool = False
    output_gain: float = 1.0
    device_id: int = 0

    @property
    def monitor_ready(self) -> bool:
        """A live FL/FR pair, including the transport behind a Bluetooth sink."""
        return (
            self.serial > 0 and self.channels == 2 and self.stereo_pair
            and not self.discrete_714 and not self.bluetooth_call
        )


@dataclass(frozen=True)
class LinkPair:
    """One created link, source port → target port."""

    source: str
    target: str


def _run(args: list[str], *, timeout: float = 5.0) -> str:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise WiringError(f"{args[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise WiringError(f"{args[0]} timed out") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WiringError(f"{args[0]} failed: {detail}")
    return result.stdout


# -- pure helpers (unit-tested without PipeWire) -----------------------------
def parse_link_list(text: str) -> list[tuple[str, str]]:
    """Parse ``pw-link -l`` output into ``(source_port, target_port)`` pairs."""
    pairs: list[tuple[str, str]] = []
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("|->"):
            if current:
                pairs.append((current, line[3:].strip()))
        elif line.startswith("|<-"):
            if current:
                pairs.append((line[3:].strip(), current))
        else:
            current = line
    return pairs


def _int_prop(value: object, default: int) -> int:
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError, OverflowError):
        return default
    return number if number > 0 else default


def _software_gain(info: dict) -> float:
    """Largest linear software gain applied after a stream reaches this node."""
    for params in (info.get("params") or {}).get("Props") or []:
        volumes = params.get("softVolumes") or params.get("channelVolumes")
        if isinstance(volumes, list) and volumes:
            gains = (v for v in volumes if isinstance(v, (int, float)) and math.isfinite(v))
            return max(gains, default=1.0)
    return 1.0


def sink_infos_from_dump(
    objects: list[dict], default_name: str | None = None
) -> list[SinkInfo]:
    """Extract selectable sinks from parsed ``pw-dump`` objects.

    SonicFX's own nodes (``sonicfx*``) are excluded so the chain can never be
    routed into itself. The default sink is listed first.

    PipeWire puts ``device.form-factor`` and ``device.icon-name`` on the
    separate ``Audio/Device`` object, not on the sink node.  Auto mode needs
    that metadata, so the sink's ``device.id`` is resolved against the device
    objects before falling back to node properties.
    """
    devices: dict[int, dict] = {}
    profiles: dict[int, str] = {}
    bluetooth_outputs: dict[int, dict] = {}
    input_ports: dict[int, list[str]] = {}
    for obj in objects:
        if obj.get("type") == "PipeWire:Interface:Node":
            info = obj.get("info") or {}
            props = info.get("props") or {}
            # WirePlumber can keep the same two-port front end and serial
            # while swapping AAC for a mono 16 kHz hands-free transport.
            if (
                props.get("media.class") == "Audio/Sink/Internal"
                and props.get("api.bluez5.internal")
            ):
                device_id = _int_prop(props.get("device.id"), 0)
                if device_id:
                    bluetooth_outputs[device_id] = info
            continue
        if obj.get("type") == "PipeWire:Interface:Port":
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("port.direction") == "in":
                node_id = _int_prop(props.get("node.id"), -1)
                input_ports.setdefault(node_id, []).append(str(props.get("audio.channel") or ""))
            continue
        if obj.get("type") != "PipeWire:Interface:Device":
            continue
        raw_id = obj.get("id")
        try:
            device_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        info = obj.get("info") or {}
        devices[device_id] = info.get("props") or {}
        for profile in (info.get("params") or {}).get("Profile") or []:
            profiles[device_id] = str(profile.get("name") or "")

    def prop(*sources: dict, keys: tuple[str, ...]) -> object:
        for source in sources:
            for key in keys:
                value = source.get(key)
                if value not in (None, ""):
                    return value
        return ""

    sinks: list[SinkInfo] = []
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        if props.get("media.class") != "Audio/Sink":
            continue
        name = str(props.get("node.name") or "")
        if not name or name.startswith("sonicfx"):
            continue
        device_id = _int_prop(props.get("device.id"), 0)
        device_props = devices.get(device_id, {})
        transport = bluetooth_outputs.get(device_id, {})
        bt_props = transport.get("props") or {}
        api = str(prop(props, device_props, keys=("device.api",)))
        profile = str(prop(bt_props, props, keys=("api.bluez5.profile",))).lower()
        if not profile and api == "bluez5":
            profile = profiles.get(device_id, "").lower()
        codec = str(prop(bt_props, props, keys=("api.bluez5.codec",))).lower()
        bluetooth_call = profile.startswith(("headset", "hfp", "hsp")) or codec in (
            "msbc", "cvsd",
        )
        description = str(
            prop(
                props,
                device_props,
                keys=(
                    "node.description",
                    "node.nick",
                    "device.description",
                    "device.nick",
                ),
            )
            or name
        )
        try:
            serial = int(props.get("object.serial") or obj.get("id") or 0)
        except (TypeError, ValueError):
            serial = 0
        ports = input_ports.get(_int_prop(obj.get("id"), 0), [])
        # Verify labels, not just a channel count: a 12-port AUX interface or
        # a 7.1 sink with four extra floor speakers cannot carry this layout.
        # A filter, loopback or software mixer can also expose all 12 names.
        # Require a backing device or native playback factory for file playback.
        hardware = (
            device_props.get("media.class") == "Audio/Device"
            or props.get("factory.name") == "api.alsa.pcm.sink"
            or bool(transport)
        )
        live = (
            hardware
            and (api != "bluez5" or bool(transport or props.get("api.bluez5.profile")))
            and info.get("state") != "error"
            and transport.get("state") != "error"
            and str(props.get("node.virtual", "")).lower() not in ("true", "1")
            and props.get("factory.name") != "support.null-audio-sink"
            and serial > 0 and bool(props.get("object.serial"))
            and not bluetooth_call
        )
        discrete_714 = (
            live
            and len(ports) == len(CHANNELS_714)
            and set(ports) == set(CHANNELS_714)
        )
        sinks.append(
            SinkInfo(
                name=name,
                serial=serial,
                description=description,
                is_default=name == default_name,
                icon_name=str(
                    prop(
                        props,
                        device_props,
                        keys=("device.icon_name", "device.icon-name"),
                    )
                ),
                form_factor=str(
                    prop(
                        props,
                        device_props,
                        keys=("device.form_factor", "device.form-factor"),
                    )
                ),
                api=api,
                channels=12 if discrete_714 else _int_prop(
                    prop(props, keys=("audio.channels", "device.channels")), len(ports) or 2
                ),
                discrete_714=discrete_714,
                stereo_pair=live and sorted(ports) == ["FL", "FR"],
                bluetooth_call=bluetooth_call,
                output_gain=_software_gain(info) * _software_gain(transport),
                device_id=device_id,
            )
        )
    sinks.sort(key=lambda sink: (not sink.is_default, sink.description.casefold()))
    return sinks


def _port_channel(port: str, channels: tuple[str, ...]) -> str | None:
    """Return the requested channel token found in a port name, if any."""
    leaf = port.rsplit(":", 1)[-1].upper()
    for token in leaf.replace("-", "_").split("_"):
        if token in channels:
            return token
    return None


def select_link_pairs(
    playback_name: str,
    target_name: str,
    outputs: set[str],
    inputs: set[str],
    positions: tuple[str, ...] = ("FL", "FR"),
) -> tuple[tuple[str, str], ...]:
    """Choose one ``(source, target)`` port pair per playback position.

    ``positions`` is the playback side's PipeWire channel order.  Stereo uses
    ``("FL", "FR")``; discrete Cinema Spatial passes the full 5.1/7.1 order.
    Every requested channel must exist on both sides — silently dropping a
    channel would make the UI's channel claim untruthful.
    """
    if not positions:
        raise WiringError("at least one playback channel is required")
    pairs: list[tuple[str, str]] = []
    for channel in positions:
        source = f"{playback_name}:output_{channel}"
        if source not in outputs:
            raise WiringError(f"playback port {source!r} does not exist")
        candidates = sorted(
            (port for port in inputs if _port_channel(port, positions) == channel),
            # A sink's real inputs are playback_FL/FR; prefer them over any
            # similarly-named monitor port so capture monitoring is never wired.
            key=lambda port: (
                0 if port.rsplit(":", 1)[-1].lower().startswith("playback") else 1,
                port,
            ),
        )
        if not candidates:
            raise WiringError(
                f"output {target_name!r} has no {channel} input port"
            )
        pairs.append((source, candidates[0]))
    return tuple(pairs)


# -- live session helpers ----------------------------------------------------
def _nodes() -> list[tuple[int, dict[str, str]]]:
    try:
        objects = json.loads(_run(["pw-dump"]))
    except (WiringError, json.JSONDecodeError):
        return []
    nodes: list[tuple[int, dict[str, str]]] = []
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        raw_props = (obj.get("info") or {}).get("props") or {}
        props = {str(key): str(value) for key, value in raw_props.items()}
        try:
            serial = int(props.get("object.serial") or obj.get("id") or 0)
        except (TypeError, ValueError):
            serial = 0
        nodes.append((serial, props))
    return nodes


def default_sink_name() -> str | None:
    """Node name of the current default sink (via WirePlumber), if available."""
    try:
        output = _run(["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"])
    except WiringError:
        return None
    for raw in output.splitlines():
        line = raw.strip().lstrip("*").strip()
        if not line.startswith("node.name"):
            continue
        _, _, value = line.partition("=")
        value = value.strip().strip('"')
        if value:
            return value
    return None


def list_sinks() -> list[SinkInfo]:
    """Selectable outputs, default first, SonicFX's own nodes excluded."""
    try:
        objects = json.loads(_run(["pw-dump"]))
    except (WiringError, json.JSONDecodeError):
        return []
    # Read the effective (not just configured) default from the same snapshot.
    # Older servers may not expose this metadata; retain the wpctl fallback.
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        if (obj.get("props") or {}).get("metadata.name") != "default":
            continue
        for item in obj.get("metadata") or []:
            if item.get("key") == "default.audio.sink":
                value = item.get("value")
                if isinstance(value, dict) and value.get("name"):
                    return sink_infos_from_dump(objects, default_name=value["name"])
    return sink_infos_from_dump(objects, default_name=default_sink_name())


def switch_to_music_profile(sink: SinkInfo) -> None:
    """User-requested A2DP switch, only on this live headset with an idle mic."""
    try:
        objects = json.loads(_run(["pw-dump"]))
    except json.JSONDecodeError as exc:
        raise WiringError("Could not read the current Bluetooth profile") from exc
    live = next((
        item for item in sink_infos_from_dump(objects)
        if item.name == sink.name and item.serial == sink.serial
    ), None)
    if not live or not live.bluetooth_call or not live.device_id:
        raise WiringError("Bluetooth output changed. Refresh the device list.")

    device: dict = {}
    for obj in objects:
        info = obj.get("info") or {}
        if obj.get("type") == "PipeWire:Interface:Device" and obj.get("id") == live.device_id:
            device = info
        props = info.get("props") or {}
        if (
            _int_prop(props.get("device.id"), 0) == live.device_id
            and str(props.get("media.class", "")).startswith("Audio/Source")
            and info.get("state") == "running"
        ):
            raise WiringError("Headset microphone in use. Switch to the built-in mic first.")

    card = str((device.get("props") or {}).get("device.name") or "")
    profiles = (device.get("params") or {}).get("EnumProfile") or []
    available = [
        p for p in profiles
        if str(p.get("name", "")).startswith("a2dp-sink") and p.get("available") != "no"
    ]
    if not card.startswith("bluez_card.") or not available:
        raise WiringError("No High Fidelity Playback (A2DP) profile available for this headset.")
    best = max(available, key=lambda p: _int_prop(p.get("priority"), 0))
    # The stable card name cannot be recycled as another device's numeric ID.
    _run(["pactl", "set-card-profile", card, best["name"]])


def _resolve_target(target: str | int) -> tuple[str, int]:
    nodes = _nodes()
    if isinstance(target, int):
        for serial, props in nodes:
            if serial == target and props.get("node.name"):
                return props["node.name"], serial
        raise WiringError(f"output node serial {target} not found")
    for serial, props in nodes:
        if props.get("node.name") == target:
            return target, serial
    raise WiringError(f"output device {target!r} not found")


def link_playback(
    playback_name: str,
    target: str | int,
    *,
    positions: tuple[str, ...] = ("FL", "FR"),
    timeout: float = 3.0,
) -> tuple[LinkPair, ...]:
    """Route ``playback_name`` to the chosen output, replacing old links.

    ``positions`` must match the playback node's channel order exactly; the
    controller derives it from the active :class:`~sonicfx.pipewire.chain.
    ChainSpec` so discrete 7.1 links all eight physical channels and a stereo
    chain links only FL/FR.
    """
    if isinstance(target, int) and target <= 0:
        raise WiringError("output serial must be positive")
    if isinstance(target, str) and target.startswith("sonicfx"):
        raise WiringError("refusing to route SonicFX into itself")
    target_name, _serial = _resolve_target(target)
    if target_name.startswith("sonicfx") or target_name == playback_name:
        raise WiringError("refusing to route SonicFX into itself")

    deadline = time.monotonic() + timeout
    while True:
        outputs = {
            line for line in _run(["pw-link", "-o"]).splitlines()
            if line.strip().startswith(f"{playback_name}:")
        }
        inputs = {
            line for line in _run(["pw-link", "-i"]).splitlines()
            if line.strip().startswith(f"{target_name}:")
        }
        outputs = {line.strip() for line in outputs}
        inputs = {line.strip() for line in inputs}
        ready = all(
            f"{playback_name}:output_{channel}" in outputs for channel in positions
        )
        if ready and inputs:
            break
        if time.monotonic() >= deadline:
            raise WiringError(
                f"ports for {playback_name!r} or {target_name!r} did not appear"
            )
        time.sleep(0.05)

    pairs = select_link_pairs(
        playback_name, target_name, outputs, inputs, positions
    )

    def playback_links() -> set[tuple[str, str]]:
        return {
            (source, dest)
            for source, dest in parse_link_list(_run(["pw-link", "-l"]))
            if source.startswith(f"{playback_name}:")
        }

    # A recreated Bluetooth node can keep its name but lose its links. Never
    # tear down a working channel just to restore its missing partner.
    active = playback_links()
    wanted = set(pairs)
    if active == wanted:
        return tuple(LinkPair(*pair) for pair in pairs)
    for source, dest in active - wanted:
        subprocess.run(
            ["pw-link", "-d", source, dest],
            capture_output=True,
            check=False,
            timeout=5.0,
        )
    for source, dest in pairs:
        if (source, dest) in active:
            continue
        result = subprocess.run(
            ["pw-link", source, dest],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        if result.returncode != 0 and "exist" not in result.stderr.lower():
            raise WiringError(
                f"could not link {source} -> {dest}: {result.stderr.strip()}"
            )
    actual = playback_links()
    if actual != wanted:
        raise WiringError(
            f"link verification failed: missing={wanted - actual}, extra={actual - wanted}"
        )
    return tuple(LinkPair(*pair) for pair in pairs)
