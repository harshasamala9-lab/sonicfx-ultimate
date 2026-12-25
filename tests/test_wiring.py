"""Unit tests for explicit playback → hardware wiring (no live PipeWire)."""
from __future__ import annotations

import json

import pytest

from sonicfx.pipewire import wiring
from sonicfx.pipewire.wiring import (
    WiringError,
    link_playback,
    parse_link_list,
    select_link_pairs,
    sink_infos_from_dump,
)


def _node(
    name: str,
    description: str = "",
    *,
    media_class: str = "Audio/Sink",
    serial: int = 1,
    node_id: int = 10,
) -> dict:
    return {
        "id": node_id,
        "type": "PipeWire:Interface:Node",
        "info": {
            "props": {
                "node.name": name,
                "node.description": description or name,
                "media.class": media_class,
                "object.serial": serial,
            }
        },
    }


class TestLinkListParser:
    def test_parses_forward_and_reverse_links(self) -> None:
        text = (
            "sonicfx_out:output_FL\n"
            "  |-> alsa_output.pci:playback_FL\n"
            "sonicfx_out:output_FR\n"
            "  |-> alsa_output.pci:playback_FR\n"
            "alsa_output.pci:monitor_FL\n"
            "  |<- sonicfx_out:output_FL\n"
        )
        assert parse_link_list(text) == [
            ("sonicfx_out:output_FL", "alsa_output.pci:playback_FL"),
            ("sonicfx_out:output_FR", "alsa_output.pci:playback_FR"),
            ("sonicfx_out:output_FL", "alsa_output.pci:monitor_FL"),
        ]

    def test_ignores_orphan_links_and_blank_lines(self) -> None:
        assert parse_link_list("\n  |-> orphan:port\n") == []


class TestSinkDiscovery:
    def test_verify_actual_pair_and_transport_behind_bluetooth_sink(self) -> None:
        headset = _node("bluez_output.test", serial=368)
        headset["info"]["props"].update({"device.id": 42, "audio.channels": 2})
        ports = [
            {
                "type": "PipeWire:Interface:Port",
                "info": {"props": {"node.id": 10, "port.direction": "in", "audio.channel": ch}},
            }
            for ch in ("FL", "FR")
        ]
        transport = _node(
            "bluez_output_internal.test", media_class="Audio/Sink/Internal", node_id=15
        )
        transport["info"]["props"].update({
            "device.id": 42, "api.bluez5.internal": True, "api.bluez5.profile": "a2dp-sink",
            "api.bluez5.codec": "aac",
        })
        transport["info"]["params"] = {"Props": [{"softVolumes": [1.7, 1.4]}]}
        objects = [headset, transport, *ports]
        [music] = sink_infos_from_dump(objects)
        assert music.monitor_ready
        assert music.output_gain == pytest.approx(1.7)
        assert not sink_infos_from_dump(objects[:-1])[0].monitor_ready
        assert not sink_infos_from_dump([*objects, ports[0]])[0].monitor_ready

        transport["info"]["props"].update({
            "api.bluez5.profile": "headset-head-unit", "api.bluez5.codec": "msbc",
        })
        [call] = sink_infos_from_dump(objects)
        assert call.serial == music.serial and call.channels == 2
        assert call.bluetooth_call and not call.monitor_ready

    def test_height_playback_requires_actual_matching_input_ports(self) -> None:
        node = _node("alsa_output.theatre", serial=98)
        node["info"]["props"]["audio.channels"] = 12
        channels = "FL FR FC LFE RL RR SL SR TFL TFR TRL TRR".split()
        ports = [
            {
                "type": "PipeWire:Interface:Port",
                "info": {"props": {"node.id": 10, "port.direction": "in", "audio.channel": ch}},
            }
            for ch in channels
        ]
        # Software loopbacks can have both a plausible name and all 12 ports.
        assert not sink_infos_from_dump([node, *ports])[0].discrete_714
        node["info"]["props"]["factory.name"] = "api.alsa.pcm.sink"
        assert sink_infos_from_dump([node, *ports])[0].discrete_714
        extra = {
            "type": "PipeWire:Interface:Port",
            "info": {"props": {"node.id": 10, "port.direction": "in"}},
        }
        assert not sink_infos_from_dump([node, *ports, extra])[0].discrete_714
        null = _node("null", serial=10)
        null["info"]["props"]["factory.name"] = "support.null-audio-sink"
        assert not sink_infos_from_dump([null, *ports])[0].discrete_714
        for wrong in ({"audio.channel": "AUX11"}, {"port.direction": "out"}, {"node.id": 11}):
            props = {**ports[-1]["info"]["props"], **wrong}
            wrong_port = {**ports[-1], "info": {"props": props}}
            assert not sink_infos_from_dump([node, *ports[:-1], wrong_port])[0].discrete_714

    def test_extracts_sinks_and_excludes_sonicfx(self) -> None:
        objects = [
            _node("alsa_output.usb", "USB Speakers", serial=42, node_id=58),
            _node("sonicfx_sink", "SonicFX Ultimate", serial=99, node_id=59),
            _node("alsa_input.mic", "Mic", media_class="Audio/Source", serial=7),
        ]
        sinks = sink_infos_from_dump(objects, default_name="alsa_output.usb")
        assert [(sink.name, sink.serial) for sink in sinks] == [
            ("alsa_output.usb", 42)
        ]
        assert sinks[0].is_default is True
        assert sinks[0].description == "USB Speakers"

    def test_default_sink_is_listed_first(self) -> None:
        objects = [
            _node("alsa_card.a", "Alpha", serial=1, node_id=1),
            _node("alsa_card.z", "Zulu", serial=2, node_id=2),
        ]
        sinks = sink_infos_from_dump(objects, default_name="alsa_card.z")
        assert [sink.name for sink in sinks] == ["alsa_card.z", "alsa_card.a"]
        assert sinks[0].is_default is True

    def test_scan_uses_effective_default_from_the_same_snapshot(self, monkeypatch) -> None:
        objects = [
            _node("speaker", node_id=1),
            _node("usb", node_id=2),
            {
                "type": "PipeWire:Interface:Metadata",
                "props": {"metadata.name": "default"},
                "metadata": [
                    {"key": "default.configured.audio.sink", "value": {"name": "speaker"}},
                    {"key": "default.audio.sink", "value": {"name": "usb"}},
                ],
            },
        ]

        def run(args):
            assert args == ["pw-dump"]
            return json.dumps(objects)

        monkeypatch.setattr(wiring, "_run", run)
        assert [(s.name, s.is_default) for s in wiring.list_sinks()] == [
            ("usb", True), ("speaker", False)
        ]

    def test_missing_serial_falls_back_to_node_id(self) -> None:
        node = _node("alsa_output.x", node_id=77)
        del node["info"]["props"]["object.serial"]
        sinks = sink_infos_from_dump([node])
        assert sinks[0].serial == 77


class TestPortSelection:
    def test_selects_fl_fr_pairs(self) -> None:
        playback = "sonicfx_out"
        outputs = {"sonicfx_out:output_FL", "sonicfx_out:output_FR"}
        inputs = {
            "alsa:playback_FL",
            "alsa:playback_FR",
            "alsa:monitor_FL",
            "alsa:monitor_FR",
        }
        assert select_link_pairs(playback, "alsa", outputs, inputs) == (
            ("sonicfx_out:output_FL", "alsa:playback_FL"),
            ("sonicfx_out:output_FR", "alsa:playback_FR"),
        )

    def test_missing_playback_port_is_an_error(self) -> None:
        with pytest.raises(WiringError, match="does not exist"):
            select_link_pairs(
                "sonicfx_out", "alsa", {"sonicfx_out:output_FL"}, {"alsa:playback_FL"}
            )

    def test_missing_target_channel_is_an_error(self) -> None:
        with pytest.raises(WiringError, match="no FR input"):
            select_link_pairs(
                "sonicfx_out",
                "alsa",
                {"sonicfx_out:output_FL", "sonicfx_out:output_FR"},
                {"alsa:playback_FL"},
            )

    def test_selects_all_eight_discrete_channels_in_order(self) -> None:
        positions = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")
        outputs = {f"sonicfx_out:output_{name}" for name in positions}
        inputs = {
            f"receiver:playback_{name}"
            for name in positions
        } | {f"receiver:monitor_{name}" for name in positions}
        pairs = select_link_pairs(
            "sonicfx_out", "receiver", outputs, inputs, positions
        )
        assert len(pairs) == 8
        assert [source for source, _target in pairs] == [
            f"sonicfx_out:output_{name}" for name in positions
        ]
        assert [target for _source, target in pairs] == [
            f"receiver:playback_{name}" for name in positions
        ]
        # The monitor ports are never used for playback wiring.
        assert all("monitor" not in target for _source, target in pairs)

    def test_discrete_wiring_never_silently_drops_a_channel(self) -> None:
        positions = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")
        outputs = {f"sonicfx_out:output_{name}" for name in positions}
        inputs = {
            f"receiver:playback_{name}"
            for name in ("FL", "FR", "FC", "LFE", "RL", "RR", "SL")
        }
        with pytest.raises(WiringError, match="no SR input"):
            select_link_pairs(
                "sonicfx_out", "receiver", outputs, inputs, positions
            )


class TestLoopGuard:
    def test_recover_missing_link_keeps_the_working_channel(self, monkeypatch) -> None:
        active = {"FL"}
        calls = []

        def run(args):
            if args == ["pw-dump"]:
                return json.dumps([_node("usb", serial=88)])
            if args == ["pw-link", "-o"]:
                return "sonicfx_out:output_FL\nsonicfx_out:output_FR"
            if args == ["pw-link", "-i"]:
                return "usb:playback_FL\nusb:playback_FR"
            assert args == ["pw-link", "-l"]
            return "\n".join(f"sonicfx_out:output_{ch}\n |-> usb:playback_{ch}" for ch in active)

        def connect(args, **kwargs):
            calls.append(args)
            active.add("FR")
            return wiring.subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(wiring, "_run", run)
        monkeypatch.setattr(wiring.subprocess, "run", connect)
        recovered = link_playback("sonicfx_out", "usb")
        assert link_playback("sonicfx_out", "usb") == recovered
        assert calls == [["pw-link", "sonicfx_out:output_FR", "usb:playback_FR"]]

    def test_refuses_sonicfx_target_by_name(self) -> None:
        with pytest.raises(WiringError, match="itself"):
            link_playback("sonicfx_out", "sonicfx_sink")

    def test_refuses_non_positive_serial(self) -> None:
        with pytest.raises(WiringError, match="positive"):
            link_playback("sonicfx_out", 0)


def test_sink_metadata_feeds_auto_spatial_mode() -> None:
    node = _node("bluez_output.jbl", "JBL Tuner FM", serial=5, node_id=55)
    node["info"]["props"].update({"device.id": 130, "audio.channels": "2"})
    device = {
        "id": 130,
        "type": "PipeWire:Interface:Device",
        "info": {
            "props": {
                "media.class": "Audio/Device",
                "device.name": "bluez_card.jbl",
                "device.form-factor": "speaker",
                "device.icon-name": "audio-speakers-bluetooth",
                "device.api": "bluez5",
            }
        },
    }
    sink = sink_infos_from_dump([node, device])[0]
    assert sink.icon_name == "audio-speakers-bluetooth"
    assert sink.form_factor == "speaker"
    assert sink.api == "bluez5"
    assert sink.channels == 2


def test_sink_metadata_defaults_are_safe() -> None:
    sink = sink_infos_from_dump([_node("alsa_output.x", "Unknown")])[0]
    assert sink.icon_name == ""
    assert sink.form_factor == ""
    assert sink.api == ""
    assert sink.channels == 2


def test_music_switch_targets_the_selected_idle_headset_only(monkeypatch) -> None:
    node = _node("bluez_output.x", serial=50)
    node["info"]["props"].update({"device.id": 42, "api.bluez5.profile": "headset-head-unit"})
    mic = _node("bluez_input.x", media_class="Audio/Source", node_id=12)
    mic["info"]["props"]["device.id"] = 42
    device = {
        "id": 42, "type": "PipeWire:Interface:Device",
        "info": {
            "props": {"device.name": "bluez_card.x"},
            "params": {"EnumProfile": [
                {"name": "headset-head-unit", "priority": 200},
                {"name": "a2dp-sink-sbc", "priority": 132},
                {"name": "a2dp-sink", "priority": 133},
                {"name": "a2dp-sink-other", "priority": 140, "available": "no"},
            ]},
        },
    }
    objects = [node, mic, device]
    [sink] = sink_infos_from_dump(objects)
    actions = []

    def run(args):
        if args == ["pw-dump"]:
            return json.dumps(objects)
        actions.append(args)
        return ""

    monkeypatch.setattr(wiring, "_run", run)
    mic["info"]["state"] = "running"
    with pytest.raises(WiringError, match="microphone in use"):
        wiring.switch_to_music_profile(sink)
    assert not actions
    mic["info"]["state"] = "suspended"
    wiring.switch_to_music_profile(sink)
    assert actions == [["pactl", "set-card-profile", "bluez_card.x", "a2dp-sink"]]
    node["info"]["props"]["object.serial"] = 51
    with pytest.raises(WiringError, match="output changed"):
        wiring.switch_to_music_profile(sink)
    assert len(actions) == 1
