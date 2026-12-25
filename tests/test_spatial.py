"""Cinema Spatial design, rendering and daemon-preparation tests (no audio)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.io import wavfile

from sonicfx.dsp import irs
from sonicfx.pipewire import spatial as spatial_module
from sonicfx.pipewire.chain import ChainSpec, ChainSpecError, render_chain_conf
from sonicfx.pipewire.daemon import ChainDaemon
from sonicfx.pipewire.spatial import (
    RoomSize,
    SpatialLayout,
    SpatialMode,
    SpatialSpec,
    ensure_room_ir,
    find_sofa_file,
    infer_spatial_mode,
    limiter_available,
    room_ir_path,
)
from sonicfx.profiles.presets import get_preset


@pytest.fixture
def sofa(tmp_path: Path) -> Path:
    path = tmp_path / "test-hrtf.sofa"
    path.write_bytes(b"SOFA")
    return path


def _spec(
    sofa: Path | None = None,
    *,
    mode: SpatialMode = SpatialMode.BINAURAL,
    room: RoomSize = RoomSize.MEDIUM,
    amount: float = 0.75,
    room_ir: str | None = None,
    limiter: bool = True,
    layout: SpatialLayout = SpatialLayout.HEIGHT_714,
    output_channels: int = 2,
    width: float = 0.65,
    bass_boost: float = 0.35,
    crossover_hz: float = 80.0,
    gain_db: float = 0.0,
    phase_deg: float = 0.0,
) -> SpatialSpec:
    return SpatialSpec(
        mode=mode,
        room=room,
        amount=amount,
        width=width,
        bass_boost=bass_boost,
        sofa_path=str(sofa) if sofa is not None else None,
        room_ir=room_ir,
        limiter=limiter,
        layout=layout,
        output_channels=output_channels,
        crossover_hz=crossover_hz,
        gain_db=gain_db,
        phase_deg=phase_deg,
    )


class TestAutoMode:
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"icon_name": "audio-headphones"}, SpatialMode.BINAURAL),
            ({"form_factor": "headset"}, SpatialMode.BINAURAL),
            ({"node_name": "bluez_output.AC_12"}, SpatialMode.BINAURAL),
            ({"icon_name": "audio-speakers"}, SpatialMode.SPEAKER),
            ({"node_name": "alsa_output.hdmi-stereo"}, SpatialMode.SPEAKER),
            ({"channels": 6}, SpatialMode.DISCRETE),
            ({"channels": 8}, SpatialMode.DISCRETE),
            ({"node_name": "alsa_output.pci-0000"}, SpatialMode.BINAURAL),
        ],
    )
    def test_metadata_inference(self, kwargs, expected) -> None:
        assert infer_spatial_mode(**kwargs) is expected

    def test_auto_is_not_renderable(self) -> None:
        with pytest.raises(ValueError, match="resolved"):
            SpatialSpec(mode=SpatialMode.AUTO)


class TestSofaDiscovery:
    def test_no_hrtf_returns_none(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("SONICFX_SOFA", raising=False)
        monkeypatch.setattr(spatial_module, "DEFAULT_SOFA_CANDIDATES", ())
        monkeypatch.setattr(spatial_module, "USER_SOFA_DIR", tmp_path / "missing")
        assert find_sofa_file() is None

    def test_environment_file_wins(self, tmp_path, monkeypatch, sofa) -> None:
        monkeypatch.setenv("SONICFX_SOFA", str(sofa))
        monkeypatch.setattr(spatial_module, "DEFAULT_SOFA_CANDIDATES", ())
        monkeypatch.setattr(spatial_module, "USER_SOFA_DIR", tmp_path / "user")
        assert find_sofa_file() == sofa

    def test_environment_directory(self, tmp_path, monkeypatch, sofa) -> None:
        monkeypatch.setenv("SONICFX_SOFA", str(sofa.parent))
        monkeypatch.setattr(spatial_module, "DEFAULT_SOFA_CANDIDATES", ())
        monkeypatch.setattr(spatial_module, "USER_SOFA_DIR", tmp_path / "user")
        assert find_sofa_file() == sofa

    def test_user_directory(self, tmp_path, monkeypatch, sofa) -> None:
        monkeypatch.delenv("SONICFX_SOFA", raising=False)
        monkeypatch.setattr(spatial_module, "DEFAULT_SOFA_CANDIDATES", ())
        user = tmp_path / "user"
        user.mkdir()
        (user / "custom.sofa").write_bytes(b"SOFA")
        monkeypatch.setattr(spatial_module, "USER_SOFA_DIR", user)
        assert find_sofa_file() == user / "custom.sofa"


class TestLimiterDiscovery:
    def test_limiter_roots_are_checked(self, tmp_path, monkeypatch) -> None:
        assert limiter_available(roots=(tmp_path,)) is False
        (tmp_path / "fast_lookahead_limiter_1913.so").write_bytes(b"elf")
        assert limiter_available(roots=(tmp_path,)) is True


class TestSpatialSpec:
    def test_defaults_and_labels(self, sofa) -> None:
        spec = _spec(sofa)
        assert spec.mode is SpatialMode.BINAURAL
        assert spec.room is RoomSize.MEDIUM
        assert spec.layout is SpatialLayout.HEIGHT_714
        assert spec.amount == pytest.approx(0.75)
        assert "Headphones" in spec.mode.label
        assert "Medium" in spec.room.label
        assert "7.1.4" in spec.layout.label

    def test_surround_71_layout_is_height_free(self) -> None:
        spec = _spec(layout=SpatialLayout.SURROUND_71)
        assert spec.layout.value == "7.1"
        assert spec.layout.speaker_count == 8
        assert SpatialLayout.HEIGHT_714.speaker_count == 12
        assert "no height" in spec.layout.label

    @pytest.mark.parametrize("amount", [-0.1, 1.1, float("nan"), float("inf")])
    def test_amount_is_bounded(self, amount) -> None:
        with pytest.raises(ValueError, match="amount"):
            _spec(mode=SpatialMode.SPEAKER, amount=amount)

    def test_missing_explicit_sofa_is_not_resolved(self, tmp_path) -> None:
        spec = _spec(tmp_path / "missing.sofa")
        assert spec.resolved_sofa() is None

    def test_sofa_paths_are_normalised(self, sofa) -> None:
        spec = _spec(sofa)
        assert isinstance(spec.sofa_path, str)
        assert spec.resolved_sofa() == str(sofa)

    def test_theatre_room_is_a_larger_hall_than_large_cinema(
        self, tmp_path: Path
    ) -> None:
        theatre = _spec(room=RoomSize.THEATRE)
        large = _spec(room=RoomSize.LARGE)
        assert theatre.theatre is True
        assert large.theatre is False
        assert "theatre" in theatre.room.label.lower()
        params, large_params = theatre.room_params(), large.room_params()
        assert params["rt60_s"] > large_params["rt60_s"]
        assert params["predelay_ms"] > large_params["predelay_ms"]
        assert params["wet_gain"] > large_params["wet_gain"]
        assert params["size_norm"] == 1.0
        path = room_ir_path(tmp_path, theatre, 48_000)
        assert "theatre" in path.name

    def test_speaker_room_is_drier_than_binaural(self) -> None:
        binaural = _spec(mode=SpatialMode.BINAURAL).room_params()
        speaker = _spec(mode=SpatialMode.SPEAKER).room_params()
        assert speaker["wet_gain"] < binaural["wet_gain"]
        assert speaker["spread_norm"] < binaural["spread_norm"]
        assert binaural["spread_norm"] <= 1.0

    @pytest.mark.parametrize(
        ("channels", "positions"),
        [
            (8, ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")),
            (6, ("FL", "FR", "FC", "LFE", "RL", "RR")),
        ],
    )
    def test_discrete_output_order(self, channels, positions) -> None:
        spec = _spec(mode=SpatialMode.DISCRETE, output_channels=channels)
        assert spec.output_channels == channels
        assert spec.output_positions == positions
        assert spec.virtual_channels == 8
        assert spec.sofa_path is None
        assert spec.discrete is True

    @pytest.mark.parametrize("channels", [2, 4, 5, 7, 9])
    def test_discrete_rejects_non_5_1_7_1_counts(self, channels) -> None:
        with pytest.raises(ValueError, match="6 .*8"):
            _spec(mode=SpatialMode.DISCRETE, output_channels=channels)

    def test_binaural_rejects_multichannel_output(self, sofa) -> None:
        with pytest.raises(ValueError, match="exactly 2"):
            _spec(sofa, output_channels=8)

    @pytest.mark.parametrize(
        ("channels", "positions"),
        [
            (2, ("FL", "FR")),
            (6, ("FL", "FR", "FC", "LFE", "RL", "RR")),
            (8, ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")),
        ],
    )
    def test_bass_only_output_geometry(self, channels, positions) -> None:
        spec = _spec(mode=SpatialMode.BASS_ONLY, output_channels=channels)
        assert spec.bass_only is True
        assert spec.discrete is False
        assert spec.output_channels == channels
        assert spec.output_positions == positions
        assert spec.virtual_channels == 1
        assert "Bass only" in spec.mode.label

    @pytest.mark.parametrize("channels", [1, 3, 4, 5, 7, 9])
    def test_bass_only_rejects_unsupported_channel_counts(self, channels) -> None:
        with pytest.raises(ValueError, match="2 .*6.*8"):
            _spec(mode=SpatialMode.BASS_ONLY, output_channels=channels)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("crossover_hz", 39.0),
            ("crossover_hz", 161.0),
            ("crossover_hz", float("nan")),
            ("gain_db", -25.0),
            ("gain_db", 13.0),
            ("phase_deg", -1.0),
            ("phase_deg", 181.0),
        ],
    )
    def test_bass_only_controls_are_bounded(self, field, value) -> None:
        with pytest.raises(ValueError, match=field):
            _spec(mode=SpatialMode.BASS_ONLY, **{field: value})

    def test_bass_only_does_not_need_an_hrtf(self) -> None:
        spec = _spec(mode=SpatialMode.BASS_ONLY)
        assert spec.sofa_path is None
        conf = render_chain_conf(ChainSpec(spatial=spec))
        assert "type = sofa" not in conf


class TestChainValidation:
    def test_binaural_requires_an_existing_hrtf(self, tmp_path) -> None:
        with pytest.raises(ChainSpecError, match="SOFA"):
            ChainSpec(spatial=_spec(tmp_path / "missing.sofa"))

    def test_speaker_does_not_require_an_hrtf(self) -> None:
        spec = ChainSpec(spatial=_spec(mode=SpatialMode.SPEAKER))
        assert spec.spatial is not None
        assert spec.spatial.sofa_path is None
        # A system SOFA may still be discovered, but the speaker renderer does
        # not consult it; only the chain's stereo/spatial checks apply.
        assert "type = sofa" not in render_chain_conf(spec)

    def test_spatial_requires_stereo(self, sofa) -> None:
        with pytest.raises(ChainSpecError, match="stereo"):
            ChainSpec(channels=1, spatial=_spec(sofa))

    def test_discrete_needs_no_hrtf(self) -> None:
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.DISCRETE, output_channels=8)
        )
        assert spec.spatial is not None
        assert spec.spatial.mode is SpatialMode.DISCRETE
        assert spec.spatial.sofa_path is None
        assert "type = sofa" not in render_chain_conf(spec)
        assert spec.playback_channels == 8
        assert spec.playback_positions[0] == "FL"
        assert spec.playback_positions[-1] == "SR"

    def test_fingerprint_is_stable_and_sensitive(self, sofa) -> None:
        base = ChainSpec(spatial=_spec(sofa))
        same = ChainSpec(spatial=_spec(sofa))
        changed_amount = ChainSpec(spatial=_spec(sofa, amount=0.5))
        changed_room = ChainSpec(spatial=_spec(sofa, room=RoomSize.LARGE))
        changed_limiter = ChainSpec(spatial=_spec(sofa, limiter=False))
        changed_layout = ChainSpec(
            spatial=_spec(sofa, layout=SpatialLayout.SURROUND_71)
        )
        assert base.fingerprint() == same.fingerprint()
        assert len(
            {
                base.fingerprint(),
                changed_amount.fingerprint(),
                changed_room.fingerprint(),
                changed_limiter.fingerprint(),
                changed_layout.fingerprint(),
            }
        ) == 5

    def test_room_ir_does_not_change_graph_fingerprint(self, sofa) -> None:
        first = ChainSpec(spatial=_spec(sofa, room_ir="/tmp/a.wav"))
        second = ChainSpec(spatial=_spec(sofa, room_ir="/tmp/b.wav"))
        assert first.fingerprint() == second.fingerprint()

    def test_bass_only_controls_are_in_the_fingerprint(self) -> None:
        base = ChainSpec(spatial=_spec(mode=SpatialMode.BASS_ONLY))
        same = ChainSpec(spatial=_spec(mode=SpatialMode.BASS_ONLY))
        changed = [
            ChainSpec(
                spatial=_spec(mode=SpatialMode.BASS_ONLY, **{field: value})
            )
            for field, value in (
                ("crossover_hz", 100.0),
                ("gain_db", 3.0),
                ("phase_deg", 45.0),
            )
        ]
        assert base.fingerprint() == same.fingerprint()
        assert len({base.fingerprint(), *(item.fingerprint() for item in changed)}) == 4

    def test_bass_only_controls_do_not_change_other_modes(self, sofa) -> None:
        # The existing binaural/speaker/discrete graphs must stay byte-for-byte
        # unaffected by the new bass-only controls.
        base = _spec(sofa)
        tuned = _spec(sofa, crossover_hz=140.0, gain_db=9.0, phase_deg=170.0)
        assert base.fingerprint_payload() == tuned.fingerprint_payload()
        assert (
            ChainSpec(spatial=base).fingerprint()
            == ChainSpec(spatial=tuned).fingerprint()
        )


class TestRender:
    def test_binaural_topology(self, sofa, tmp_path) -> None:
        room = tmp_path / "room.wav"
        spec = ChainSpec(
            spatial=_spec(sofa, room_ir=str(room)),
            bands=get_preset("cinema_spatial").bands,
        )
        conf = render_chain_conf(spec, generation=4)
        assert conf.count("type = sofa") == 11
        assert conf.count("label = bq_allpass") >= 8
        assert conf.count("label = convolver") == 2
        assert "label = fastLookaheadLimiter" in conf
        assert 'input = "lim:Input 1"' in conf
        assert 'input = "lim:Input 2"' in conf
        assert 'outputs = [ "lim:Output 1" "lim:Output 2" ]' in conf
        assert 'inputs = [ "tone:In 1" "tone:In 2" ]' in conf
        assert "name = centreBandHp" in conf
        assert "name = frontLhp" in conf
        assert "name = frontLhp2Hp" in conf
        assert "name = lfe2Lp" in conf
        # Binaural bass is one mono bus with the punch boost; the HRTF front
        # feeds are high-passed at the same 120 Hz, so the two never overlap.
        assert "name = lfePunch" in conf
        assert "name = frontLPunch" not in conf
        assert "name = frontLmix" not in conf
        assert "safetyL" not in conf
        assert 'node.name        = "sonicfx_sink"' in conf
        assert 'sonicfx.generation = "4"' in conf

    def test_theatre_keeps_the_full_curve_in_one_native_eq(self, sofa) -> None:
        bands = get_preset("cinema_theatre").bands
        graph = render_chain_conf(ChainSpec(
            spatial=_spec(sofa, room=RoomSize.THEATRE),
            bands=(*bands, replace(bands[0], enabled=False)),
        ))
        assert graph.count("label = param_eq") == 1
        assert graph.count("type = bq_") == len(bands) == 8
        assert graph.index("type = bq_highpass freq = 25") < graph.index(
            "type = bq_lowshelf freq = 60 q = 0.7 gain = 4.5"
        ) < graph.index("type = bq_highshelf freq = 12000 q = 0.7 gain = 1.5")
        for port in (1, 2):
            assert f'output = "tone:Out {port}" input = "mid:In {port}"' in graph
        assert graph.count("type = sofa") == 11

    def test_cinema_71_topology_has_no_height_feeds(self, sofa, tmp_path) -> None:
        room = tmp_path / "room.wav"
        spec = ChainSpec(
            spatial=_spec(
                sofa,
                layout=SpatialLayout.SURROUND_71,
                room_ir=str(room),
            ),
            bands=get_preset("cinema_spatial").bands,
        )
        conf = render_chain_conf(spec, generation=5)
        # Seven HRTF-rendered bed speakers plus the non-spatialised LFE.
        assert conf.count("type = sofa") == 7
        for name in ("TFL", "TFR", "TBL", "TBR"):
            assert f"spk{name}" not in conf
        for name in ("FL", "FR", "FC", "SL", "SR", "BL", "BR"):
            assert f"name = spk{name}" in conf
        assert "7.1 layout" in conf
        assert "name = lfe2Lp" in conf
        assert 'outputs = [ "lim:Output 1" "lim:Output 2" ]' in conf

    def test_speaker_topology(self, tmp_path) -> None:
        room = tmp_path / "room.wav"
        spec = ChainSpec(spatial=_spec(mode=SpatialMode.SPEAKER, room_ir=str(room)))
        conf = render_chain_conf(spec)
        assert "type = sofa" not in conf
        assert "label = convolver" in conf
        assert "name = crossL" in conf
        assert "name = crossR" in conf
        assert "name = amb1Ap" in conf
        assert "name = leftCtc" in conf
        assert 'outputs = [ "lim:Output 1" "lim:Output 2" ]' in conf

    @pytest.mark.parametrize(
        "mode,channels",
        [
            (SpatialMode.BINAURAL, 2),
            (SpatialMode.SPEAKER, 2),
            (SpatialMode.DISCRETE, 8),
        ],
    )
    def test_theatre_hall_tuning_changes_surround_delays(
        self, sofa, tmp_path, mode, channels
    ) -> None:
        kwargs = {"mode": mode, "room": RoomSize.THEATRE, "output_channels": channels}
        if mode is SpatialMode.BINAURAL:
            spec = ChainSpec(
                spatial=_spec(sofa, room_ir=str(tmp_path / "room.wav"), **kwargs)
            )
        elif mode is SpatialMode.SPEAKER:
            spec = ChainSpec(
                spatial=_spec(room_ir=str(tmp_path / "room.wav"), **kwargs)
            )
        else:
            spec = ChainSpec(spatial=_spec(**kwargs))
        assert spec.spatial is not None and spec.spatial.theatre is True
        conf = render_chain_conf(spec)
        assert "theatre room" in conf
        # Hall depth stretches the surround decorrelation delays; the
        # centre path is untouched, so no new centre delay appears.
        if mode is SpatialMode.SPEAKER:
            assert '"Delay (s)" = 0.038' in conf  # amb2 hall tap
        else:
            assert '"Delay (s)" = 0.04' in conf  # rear-left hall tap
            assert '"Delay (s)" = 0.048' in conf  # rear-right hall tap
        if mode is SpatialMode.BINAURAL:
            assert '"Radius" = 2.1' in conf  # surrounds sit further back
            assert '"Radius" = 1.15' in conf  # screen stays close
        plain = render_chain_conf(
            ChainSpec(
                spatial=_spec(
                    sofa if mode is SpatialMode.BINAURAL else None,
                    mode=mode,
                    room=RoomSize.LARGE,
                    room_ir=str(tmp_path / "room.wav")
                    if mode is not SpatialMode.DISCRETE
                    else None,
                    output_channels=channels,
                )
            )
        )
        assert conf != plain

    def test_discrete_71_topology_uses_independent_channel_limiters(self) -> None:
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.DISCRETE, output_channels=8)
        )
        conf = render_chain_conf(spec)
        assert "type = sofa" not in conf
        assert "label = convolver" not in conf
        assert conf.count("label = fastLookaheadLimiter") == 8
        assert (
            'outputs = [ "lim0:Output 1" "lim1:Output 1" "lim2:Output 1" '
            '"lim3:Output 1" "lim4:Output 1" "lim5:Output 1" '
            '"lim6:Output 1" "lim7:Output 1" ]'
        ) in conf
        # Centre and LFE each get their own instance; no channel is paired
        # with an unrelated channel through a shared gain envelope.
        sources = (
            "frontLPunch",
            "frontRPunch",
            "centreGain",
            "lfe2Gain",
            "rlGain",
            "rrGain",
            "slGain",
            "srGain",
        )
        for index, source in enumerate(sources):
            assert f'output = "{source}:Out" input = "lim{index}:Input 1"' in conf
            assert f'output = "{source}:Out" input = "lim{index}:Input 2"' in conf
        assert conf.count('input = "lim2:Input 1"') == 1
        assert conf.count('input = "lim3:Input 1"') == 1
        assert conf.count('input = "lim2:Input 2"') == 1
        assert conf.count('input = "lim3:Input 2"') == 1
        assert "audio.position   = [ FL FR FC LFE RL RR SL SR ]" in conf
        assert "name = surL" not in conf

    def test_discrete_51_folds_side_into_rear(self) -> None:
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.DISCRETE, output_channels=6)
        )
        conf = render_chain_conf(spec)
        assert conf.count("label = fastLookaheadLimiter") == 6
        assert "name = surL" in conf
        assert "name = surR" in conf
        assert "name = surLTrim" in conf
        assert (
            'outputs = [ "lim0:Output 1" "lim1:Output 1" "lim2:Output 1" '
            '"lim3:Output 1" "lim4:Output 1" "lim5:Output 1" ]'
        ) in conf
        assert "audio.position   = [ FL FR FC LFE RL RR ]" in conf

    @pytest.mark.parametrize(
        ("bass", "punch_db", "deep_db", "lfe_gain"),
        [(0.0, 0.0, 0.0, 0.9), (0.35, 3.15, 2.8, 1.0575), (1.0, 9.0, 8.0, 1.35)],
    )
    def test_bass_control_drives_punch_deep_shelf_and_lfe_gain(
        self, bass, punch_db, deep_db, lfe_gain
    ) -> None:
        spec = ChainSpec(
            spatial=_spec(
                mode=SpatialMode.DISCRETE,
                output_channels=8,
                bass_boost=bass,
            )
        )
        conf = render_chain_conf(spec)
        # A broad 100 Hz punch band is audible on laptop speakers and TWS;
        # the 40 Hz shelf is the deep cinema rumble.
        assert (
            f'control = {{ "Freq" = 100 "Q" = 0.75 "Gain" = {punch_db:g} }}'
            in conf
        )
        assert (
            f'control = {{ "Mult" = {lfe_gain:g} "Add" = 0 }}' in conf
        )
        if bass > 0:
            assert (
                f'control = {{ "Freq" = 40 "Gain" = {deep_db:g} "Q" = 0.707 }}'
                in conf
            )
        else:
            assert "name = lfe2Shelf" not in conf

        # The main/sub split is two cascaded 2nd-order filters per side: an
        # LR4 crossover sums flat instead of notching at the crossover.
        assert "name = frontLhpHp" in conf
        assert "name = frontLhp2Hp" in conf
        assert "name = lfe1Lp" in conf
        assert "name = lfe2Lp" in conf
        assert "highpass = 55" not in conf
        assert "lowpass = 90" not in conf

    def test_bass_only_stereo_topology_sums_to_dual_mono(self) -> None:
        spec = ChainSpec(spatial=_spec(mode=SpatialMode.BASS_ONLY, output_channels=2))
        conf = render_chain_conf(spec)
        # One mono bus with a 0.5/0.5 sum, not two independently filtered
        # channels: the bass-only image must be identical in both ears.
        assert 'name = bassMono label = mixer' in conf
        assert 'control = { "Gain 1" = 0.5 "Gain 2" = 0.5 }' in conf
        assert 'name = bassRumbleHp label = bq_highpass' in conf
        assert 'control = { "Freq" = 20 "Q" = 0.707 }' in conf
        # Two cascaded 2nd-order low-passes = 4th-order LR4 at 80 Hz.
        assert 'name = bassLp1Lp label = bq_lowpass' in conf
        assert 'name = bassLp2Lp label = bq_lowpass' in conf
        assert conf.count('"Freq" = 80 "Q" = 0.707') == 2
        assert 'name = bassBoostShelf label = bq_lowshelf' in conf
        assert 'name = bassGain label = linear' in conf
        assert 'name = bassPhaseDelay label = delay' in conf
        # Both limiter inputs come from the same mono bass bus; the stereo
        # output is dual mono, never an invented LFE channel.
        assert conf.count('output = "bassPhaseDelay:Out" input = "lim:Input ') == 2
        assert 'outputs = [ "lim:Output 1" "lim:Output 2" ]' in conf
        assert "type = sofa" not in conf
        assert "label = convolver" not in conf
        assert "audio.channels   = 2" in conf
        assert "audio.position   = [ FL FR ]" in conf
        assert "LFE" not in conf

    def test_bass_only_71_routes_signal_only_to_the_real_lfe(self) -> None:
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.BASS_ONLY, output_channels=8)
        )
        conf = render_chain_conf(spec)
        assert (
            'name = bassLim plugin = fast_lookahead_limiter_1913 '
            'label = fastLookaheadLimiter'
        ) in conf
        assert conf.count('output = "bassPhaseDelay:Out" input = "bassLim:Input') == 2
        # FL FR FC LFE RL RR SL SR: only index 3 (LFE) carries the bass.
        assert (
            'outputs = [ "bassMute0:Out" "bassMute1:Out" "bassMute2:Out" '
            '"bassLim:Output 1" "bassMute4:Out" "bassMute5:Out" '
            '"bassMute6:Out" "bassMute7:Out" ]'
        ) in conf
        for index in (0, 1, 2, 4, 5, 6, 7):
            assert f'name = bassMute{index} label = linear' in conf
            # Each mute is fed the bass bus; an unlinked node would be dropped
            # by PipeWire and the 8-channel playback node would lose ports.
            assert (
                f'output = "bassPhaseDelay:Out" input = "bassMute{index}:In"'
                in conf
            )
        # The mute law is exactly zero, not a low gain that would leak.
        assert conf.count('control = { "Mult" = 0 "Add" = 0 }') == 7
        assert "name = bassMute3" not in conf
        assert "audio.position   = [ FL FR FC LFE RL RR SL SR ]" in conf

    def test_bass_only_51_routes_signal_only_to_the_real_lfe(self) -> None:
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.BASS_ONLY, output_channels=6)
        )
        conf = render_chain_conf(spec)
        assert (
            'outputs = [ "bassMute0:Out" "bassMute1:Out" "bassMute2:Out" '
            '"bassLim:Output 1" "bassMute4:Out" "bassMute5:Out" ]'
        ) in conf
        assert "audio.position   = [ FL FR FC LFE RL RR ]" in conf
        assert "name = bassMute3" not in conf

    def test_bass_only_controls_drive_the_rendered_graph(self) -> None:
        spec = ChainSpec(
            spatial=_spec(
                mode=SpatialMode.BASS_ONLY,
                output_channels=2,
                crossover_hz=120.0,
                gain_db=-6.0,
                phase_deg=90.0,
                bass_boost=0.0,
            )
        )
        conf = render_chain_conf(spec)
        assert conf.count('"Freq" = 120 "Q" = 0.707') == 2
        # 0 dB boost must not leave a shelf node behind; the 100 Hz punch
        # belongs to the shared bass management, not to bass-only.
        assert "name = bassBoostShelf" not in conf
        assert "name = bassBoostPunch" not in conf
        assert 'name = bassGain label = linear' in conf
        assert 'control = { "Mult" = 0.501187 "Add" = 0 }' in conf
        # 90° at 120 Hz is a quarter of a 120 Hz period.
        assert 'control = { "Delay (s)" = 0.002083 "Feedback" = 0 "Feedforward" = 0 }' in conf

    def test_bass_only_boost_is_a_deep_shelf_not_a_punch_band(self) -> None:
        spec = ChainSpec(
            spatial=_spec(
                mode=SpatialMode.BASS_ONLY,
                output_channels=2,
                bass_boost=0.5,
                crossover_hz=80.0,
            )
        )
        conf = render_chain_conf(spec)
        assert 'control = { "Freq" = 40 "Gain" = 6 "Q" = 0.707 }' in conf
        assert "name = bassBoostPunch" not in conf

    def test_bass_only_limiter_fallback_keeps_lfe_safe(self) -> None:
        spec = ChainSpec(
            spatial=_spec(
                mode=SpatialMode.BASS_ONLY,
                output_channels=8,
                limiter=False,
            )
        )
        conf = render_chain_conf(spec)
        assert "fastLookaheadLimiter" not in conf
        assert 'name = bassSafety label = linear' in conf
        assert 'control = { "Mult" = 0.55 "Add" = 0 }' in conf
        assert (
            'outputs = [ "bassMute0:Out" "bassMute1:Out" "bassMute2:Out" '
            '"bassSafety:Out" "bassMute4:Out" "bassMute5:Out" '
            '"bassMute6:Out" "bassMute7:Out" ]'
        ) in conf
        assert "name = safetyL" not in conf
        assert "name = safetyR" not in conf

    def test_discrete_limiter_fallback_is_per_channel(self) -> None:
        spec = ChainSpec(
            spatial=_spec(
                mode=SpatialMode.DISCRETE,
                output_channels=8,
                limiter=False,
            )
        )
        conf = render_chain_conf(spec)
        assert "fastLookaheadLimiter" not in conf
        for index in range(8):
            assert f"name = safety{index}" in conf
        assert (
            'outputs = [ "safety0:Out" "safety1:Out" "safety2:Out" '
            '"safety3:Out" "safety4:Out" "safety5:Out" "safety6:Out" '
            '"safety7:Out" ]'
        ) in conf

    def test_limiter_fallback_uses_fixed_headroom(self, sofa, tmp_path) -> None:
        spec = ChainSpec(
            spatial=_spec(sofa, room_ir=str(tmp_path / "room.wav"), limiter=False)
        )
        conf = render_chain_conf(spec)
        assert "fastLookaheadLimiter" not in conf
        assert "name = safetyL" in conf
        assert "name = safetyR" in conf
        assert 'outputs = [ "safetyL:Out" "safetyR:Out" ]' in conf

    def test_room_ir_is_wired_after_the_virtual_bus(self, sofa, tmp_path) -> None:
        room = tmp_path / "room.wav"
        conf = render_chain_conf(
            ChainSpec(spatial=_spec(sofa, room_ir=str(room)))
        )
        # The convolver is fed by the mixed virtual bus, not by a single
        # speaker or by the dry input.
        assert 'output = "LTrim:Out" input = "convL:In"' in conf
        assert 'output = "RTrim:Out" input = "convR:In"' in conf
        assert 'output = "LMix:Out" input = "LTrim:In"' in conf

    def test_empty_bands_still_have_a_tone_hub(self, sofa, tmp_path) -> None:
        conf = render_chain_conf(
            ChainSpec(spatial=_spec(sofa, room_ir=str(tmp_path / "room.wav")))
        )
        assert "name = hubL" in conf
        assert "name = hubR" in conf


class TestRoomResponse:
    @pytest.mark.parametrize("rate", [44_100, 48_000, 96_000])
    def test_theatre_reflections_leave_headroom_across_sample_rates(self, tmp_path, rate) -> None:
        spec = _spec(room=RoomSize.THEATRE)
        _, pcm = wavfile.read(ensure_room_ir(tmp_path, spec, rate))
        response = pcm.astype(np.float64) / 32767
        assert np.allclose(response[0], 1.0)
        # Check the actual convolver asset, including early reflections and PCM
        # quantisation. A long, peak-normalised noise tail used to dominate it.
        tail_power = np.sum(response[1:] ** 2, axis=0)
        assert np.all((tail_power > 0.03) & (tail_power < 0.1))
        assert np.any(response[rate // 2 :])
        gain = np.abs(np.fft.rfft(response, axis=0))
        assert np.percentile(gain, 95) < 10 ** (3 / 20)
        assert gain.max() < 10 ** (6 / 20)

    def test_zero_room_mix_is_a_direct_impulse(self) -> None:
        ir = irs.stereo_room_ir(48_000, rt60_s=0.85, wet_gain=0)
        assert np.all(ir[0] == 1)
        assert not np.any(ir[1:])

    def test_room_path_is_stable_and_mode_sensitive(self, tmp_path) -> None:
        binaural = _spec(mode=SpatialMode.BINAURAL)
        speaker = _spec(mode=SpatialMode.SPEAKER)
        first = room_ir_path(tmp_path, binaural, 48_000)
        second = room_ir_path(tmp_path, binaural, 48_000)
        other_rate = room_ir_path(tmp_path, binaural, 44_100)
        other_mode = room_ir_path(tmp_path, speaker, 48_000)
        assert first == second
        assert first != other_rate
        assert first != other_mode

    def test_ensure_room_ir_writes_a_stereo_wav_once(self, tmp_path) -> None:
        spec = _spec(mode=SpatialMode.SPEAKER, room=RoomSize.SMALL)
        path = ensure_room_ir(tmp_path, spec, 48_000)
        assert path.is_file()
        assert path.parent == tmp_path / "irs"
        fs, data = wavfile.read(path)
        assert fs == 48_000
        assert data.ndim == 2 and data.shape[1] == 2
        assert data.dtype == np.int16
        assert np.min(np.abs(data[0])) > 30_000
        mtime = path.stat().st_mtime_ns
        again = ensure_room_ir(tmp_path, spec, 48_000)
        assert again == path
        assert path.stat().st_mtime_ns == mtime

    def test_ensure_room_ir_reuses_an_explicit_file(self, tmp_path) -> None:
        explicit = tmp_path / "given.wav"
        explicit.write_bytes(b"not really a wav")
        spec = _spec(
            mode=SpatialMode.SPEAKER,
            room_ir=str(explicit),
        )
        assert ensure_room_ir(tmp_path, spec, 48_000) == explicit

    def test_stereo_ir_has_direct_path_and_early_reflections(self) -> None:
        ir = irs.stereo_room_ir(
            48_000, rt60_s=0.85, size_norm=0.5, wet_gain=0.1, spread_norm=0.35
        )
        assert ir.shape[1] == 2
        assert np.allclose(ir[0], 1.0, atol=1e-6)
        assert abs(ir[int(0.007 * 48_000), 0]) > 0.05
        assert abs(ir[int(0.008 * 48_000), 1]) > 0.05

    def test_spread_controls_side_energy(self) -> None:
        narrow = irs.stereo_room_ir(48_000, rt60_s=0.85, wet_gain=0.15, spread_norm=0.0)
        wide = irs.stereo_room_ir(48_000, rt60_s=0.85, wet_gain=0.15, spread_norm=1.0)
        side_narrow = (narrow[:, 0] - narrow[:, 1]) / 2.0
        side_wide = (wide[:, 0] - wide[:, 1]) / 2.0
        assert np.sqrt(np.mean(side_wide**2)) > np.sqrt(np.mean(side_narrow**2)) * 2.0
        assert np.allclose(narrow[0], wide[0])

    def test_write_room_ir_is_16_bit_stereo(self, tmp_path) -> None:
        path = irs.write_room_ir(
            tmp_path / "room.wav",
            48_000,
            rt60_s=0.6,
            wet_gain=0.1,
            spread_norm=0.3,
            seed=3,
        )
        fs, data = wavfile.read(path)
        assert fs == 48_000
        assert data.shape[1] == 2
        assert data.dtype == np.int16


class TestDaemonPreparation:
    def test_prepare_spec_generates_room_ir(self, tmp_path) -> None:
        daemon = ChainDaemon(tmp_path)
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.SPEAKER, room=RoomSize.SMALL)
        )
        prepared = daemon._prepare_spec(spec)
        assert prepared is not spec
        assert prepared.spatial is not None
        assert prepared.spatial.room_ir is not None
        room = Path(prepared.spatial.room_ir)
        assert room.is_file()
        assert room.parent == tmp_path / "irs"
        assert daemon._prepare_spec(prepared) is prepared

    def test_prepared_room_is_rendered_into_the_conf(self, tmp_path) -> None:
        daemon = ChainDaemon(tmp_path)
        prepared = daemon._prepare_spec(
            ChainSpec(spatial=_spec(mode=SpatialMode.SPEAKER))
        )
        conf = daemon._write_conf(prepared, generation=2)
        text = conf.read_text(encoding="utf-8")
        assert prepared.spatial is not None
        assert prepared.spatial.room_ir in text
        assert "label = convolver" in text

    def test_prepare_spec_without_spatial_is_a_noop(self, tmp_path) -> None:
        daemon = ChainDaemon(tmp_path)
        spec = ChainSpec()
        assert daemon._prepare_spec(spec) is spec

    def test_prepare_spec_skips_room_ir_for_discrete(self, tmp_path) -> None:
        daemon = ChainDaemon(tmp_path)
        spec = ChainSpec(
            spatial=_spec(mode=SpatialMode.DISCRETE, output_channels=8)
        )
        prepared = daemon._prepare_spec(spec)
        assert prepared is spec
        assert not (tmp_path / "irs").exists()

    def test_prepare_spec_skips_room_ir_for_bass_only(self, tmp_path) -> None:
        daemon = ChainDaemon(tmp_path)
        spec = ChainSpec(spatial=_spec(mode=SpatialMode.BASS_ONLY))
        prepared = daemon._prepare_spec(spec)
        assert prepared is spec
        assert not (tmp_path / "irs").exists()


class TestPreset:
    def test_cinema_spatial_requests_the_native_stage(self) -> None:
        preset = get_preset("cinema_spatial")
        assert preset.spatial is True
        assert any(band.freq > 1_000.0 for band in preset.bands)
        assert get_preset("songs").spatial is False

    def test_preset_builds_a_speaker_chain_without_an_hrtf(self) -> None:
        spec = ChainSpec(
            bands=get_preset("cinema_spatial").bands,
            spatial=_spec(mode=SpatialMode.SPEAKER),
        )
        assert spec.spatial is not None
        conf = render_chain_conf(spec)
        assert "type = sofa" not in conf
