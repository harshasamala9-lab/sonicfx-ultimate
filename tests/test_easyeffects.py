"""EasyEffects serial bridge tests (config files only, no process changes)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from sonicfx.pipewire import easyeffects as ee
from sonicfx.pipewire.easyeffects import (
    BRIDGE_KIND,
    EasyEffectsError,
    disable_bridge,
    enable_bridge,
    is_enabled,
    list_bridge_backups,
    main,
    restore_bridge,
)

STAMP = datetime(2026, 12, 3, 16, 0, 0)
_REAL_WIRE_BRIDGE_OUTPUT = ee.wire_bridge_output
_REAL_RESTART_EASYEFFECTS = ee._restart_easyeffects

MAIN_CONFIG = """[StreamInputs]
inputDevice=alsa_input.pci-0000_00_1f.3.analog-stereo

[StreamOutputs]
blocklist=sonicfx_out,Brave
blocklistUsesMediaName=true
outputDevice=bluez_output.41:42:FF:2F:C9:46
plugins=bass_enhancer#0,bass_loudness#0,deepfilternet#0
visiblePage=pluginsPage

[Window]
visiblePage=inputPage
"""

ENHANCER_CONFIG = """[soe][BassEnhancer#0]
bypass=true
amount=0.000000
harmonics=0.000000
"""

LOUDNESS_CONFIG = """[soe][BassLoudness#0]
bypass=true
loudness=0.000000
output=0.000000
"""


@pytest.fixture(autouse=True)
def no_restart(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Never let a test stop the real EasyEffects process."""
    calls: list[bool] = []

    def fake(*, restart: bool, apply=None) -> bool:
        calls.append(restart)
        if restart and apply is not None:
            apply()
        return restart

    monkeypatch.setattr(ee, "_restart_easyeffects", fake)
    return calls


@pytest.fixture(autouse=True)
def no_live_wire(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Never call real ``pw-link`` from unit tests."""
    calls: list[str] = []

    def fake(output_device: str, *, timeout: float = 3.0) -> bool:
        calls.append(output_device)
        return True

    monkeypatch.setattr(ee, "wire_bridge_output", fake)
    return calls


@pytest.fixture
def config(tmp_path: Path) -> Path:
    db = tmp_path / "easyeffects" / "db"
    db.mkdir(parents=True)
    (db / "easyeffectsrc").write_text(MAIN_CONFIG, encoding="utf-8")
    (db / "bassEnhancerrc").write_text(ENHANCER_CONFIG, encoding="utf-8")
    (db / "bassLoudnessrc").write_text(LOUDNESS_CONFIG, encoding="utf-8")
    return db


def _args(config: Path, tmp_path: Path, **extra):
    kwargs = {
        "config_dir": config,
        "backup_root": tmp_path / "backups",
        "state_dir": tmp_path / "state",
        "now": STAMP,
    }
    kwargs.update(extra)
    return kwargs


def test_enable_updates_config_and_snapshots(
    config: Path, tmp_path: Path, no_restart: list[bool]
) -> None:
    result = enable_bridge(**_args(config, tmp_path))

    main = (config / "easyeffectsrc").read_text(encoding="utf-8")
    assert "blocklist=Brave" in main
    assert "sonicfx_out" not in main
    assert "outputDevice=bluez_output.41:42:FF:2F:C9:46" in main
    assert "plugins=bass_enhancer#0,bass_loudness#0,deepfilternet#0" in main

    enhancer = (config / "bassEnhancerrc").read_text(encoding="utf-8")
    assert "bypass=false" in enhancer
    assert "amount=3.0" in enhancer
    assert "harmonics=2.0" in enhancer
    assert "scope=60.0" in enhancer
    assert "floorActive=false" in enhancer

    loudness = (config / "bassLoudnessrc").read_text(encoding="utf-8")
    assert "bypass=false" in loudness
    assert "loudness=-3.1" in loudness
    assert "output=-6.0" in loudness

    assert result.backup.name == "easyeffects-bridge-20261203-160000"
    assert (result.backup / "easyeffectsrc").read_text() == MAIN_CONFIG
    data = json.loads((result.backup / "manifest.json").read_text())
    assert data["kind"] == BRIDGE_KIND
    assert data["config_dir"] == str(config)
    assert set(data["files"]) >= {"easyeffectsrc", "bassEnhancerrc", "bassLoudnessrc"}
    assert set(result.changed) == {
        config / "easyeffectsrc",
        config / "bassEnhancerrc",
        config / "bassLoudnessrc",
    }
    assert no_restart == [True]
    assert is_enabled(config_dir=config) is True


def test_enable_is_idempotent(config: Path, tmp_path: Path) -> None:
    first = enable_bridge(**_args(config, tmp_path))
    second = enable_bridge(**_args(config, tmp_path, now=datetime(2026, 12, 3, 16, 1)))

    assert second.changed == ()
    assert second.backup == first.backup
    assert len(list_bridge_backups(tmp_path / "backups", tmp_path / "state")) == 1


def test_enable_retargets_output_without_restarting_when_already_enabled(
    config: Path,
    tmp_path: Path,
    no_restart: list[bool],
    no_live_wire: list[str],
) -> None:
    enable_bridge(**_args(config, tmp_path))
    no_restart.clear()
    no_live_wire.clear()

    result = enable_bridge(
        **_args(
            config,
            tmp_path,
            output_device="bluez_output.speaker",
            now=datetime(2026, 12, 3, 16, 1),
        )
    )

    assert result.restarted is False
    assert result.wired is True
    assert no_restart == []
    assert no_live_wire == ["bluez_output.speaker"]
    assert "outputDevice=bluez_output.speaker" in (
        config / "easyeffectsrc"
    ).read_text(encoding="utf-8")


def test_restart_flatpak_waits_for_old_process_and_sink_then_launches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[object, ...]] = []
    monkeypatch.setattr(ee, "_find_pid", lambda: 4321)
    monkeypatch.setattr(
        ee,
        "_process_details",
        lambda _pid: (["easyeffects"], {"FLATPAK_ID": ee.FLATPAK_ID}, "/"),
    )

    def fake_run(argv, **_kwargs):
        events.append(("run", list(argv)))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ee.subprocess, "run", fake_run)
    monkeypatch.setattr(
        ee,
        "_wait_for_process_exit",
        lambda pid, timeout=5.0: events.append(("pid_gone", pid)) or True,
    )
    monkeypatch.setattr(
        ee,
        "_wait_for_sink_gone",
        lambda name=ee.SINK_NAME, timeout=3.0: events.append(("sink_gone", name))
        or True,
    )
    monkeypatch.setattr(
        ee,
        "_launch",
        lambda argv, _env, _cwd: events.append(("launch", list(argv))),
    )
    monkeypatch.setattr(
        ee,
        "_wait_for_sink",
        lambda name=ee.SINK_NAME, timeout=5.0: events.append(("sink_ready", name))
        or False,
    )

    assert (
        _REAL_RESTART_EASYEFFECTS(
            restart=True, apply=lambda: events.append(("apply",))
        )
        is True
    )
    assert events == [
        ("run", ["flatpak", "kill", ee.FLATPAK_ID]),
        ("pid_gone", 4321),
        ("sink_gone", ee.SINK_NAME),
        ("apply",),
        ("launch", ["flatpak", "run", ee.FLATPAK_ID]),
        ("sink_ready", ee.SINK_NAME),
    ]


def test_restart_aborts_before_applying_when_old_process_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched: list[object] = []
    applied = False
    monkeypatch.setattr(ee, "_find_pid", lambda: 4321)
    monkeypatch.setattr(
        ee,
        "_process_details",
        lambda _pid: (["easyeffects"], {"FLATPAK_ID": ee.FLATPAK_ID}, "/"),
    )
    monkeypatch.setattr(ee.subprocess, "run", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(ee, "_wait_for_process_exit", lambda *a, **k: False)
    monkeypatch.setattr(ee, "_launch", lambda *a, **k: launched.append(a))

    def apply() -> None:
        nonlocal applied
        applied = True

    with pytest.raises(EasyEffectsError, match="did not stop"):
        _REAL_RESTART_EASYEFFECTS(restart=True, apply=apply)

    assert applied is False
    assert launched == []


def test_enable_reports_a_failed_live_wire(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ee, "wire_bridge_output", lambda *_a, **_k: False)

    result = enable_bridge(**_args(config, tmp_path))

    assert result.wired is False


def test_disable_restores_blocklist_and_bypass_only(
    config: Path, tmp_path: Path
) -> None:
    enable_bridge(**_args(config, tmp_path))
    # Simulate a later EasyEffects tweak that the bridge does not own.
    enhancer = config / "bassEnhancerrc"
    enhancer.write_text(
        enhancer.read_text(encoding="utf-8").replace("scope=60.0", "scope=88.0"),
        encoding="utf-8",
    )

    disable_bridge(**_args(config, tmp_path, now=datetime(2026, 12, 3, 16, 2)))

    main = (config / "easyeffectsrc").read_text(encoding="utf-8")
    assert "blocklist=Brave,sonicfx_out" in main
    assert "bypass=true" in (config / "bassEnhancerrc").read_text()
    assert "bypass=true" in (config / "bassLoudnessrc").read_text()
    # The user's later tweak survived the targeted disable.
    assert "scope=88.0" in enhancer.read_text(encoding="utf-8")
    assert is_enabled(config_dir=config) is False
    assert len(list_bridge_backups(tmp_path / "backups", tmp_path / "state")) == 2


def test_missing_config_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(EasyEffectsError, match="configuration not found"):
        enable_bridge(**_args(tmp_path / "empty", tmp_path))


def test_same_timestamp_gets_a_unique_backup(config: Path, tmp_path: Path) -> None:
    enable_bridge(**_args(config, tmp_path))
    with pytest.raises(EasyEffectsError, match="configuration not found"):
        # Different config, same timestamp: the backup directory still wins.
        enable_bridge(**_args(tmp_path / "missing", tmp_path))

    other = tmp_path / "second"
    other.mkdir()
    (other / "easyeffectsrc").write_text(MAIN_CONFIG)
    result = enable_bridge(**_args(other, tmp_path))
    assert result.backup.name == "easyeffects-bridge-20261203-160000-1"


def test_restore_copies_the_snapshot_back(config: Path, tmp_path: Path) -> None:
    result = enable_bridge(**_args(config, tmp_path))
    (config / "easyeffectsrc").write_text("[StreamOutputs]\nblocklist=everything\n")
    (config / "bassEnhancerrc").unlink()

    restored = restore_bridge(
        result.backup, config_dir=config, restart=False
    )

    assert len(restored) == 3
    assert (config / "easyeffectsrc").read_text() == MAIN_CONFIG
    assert (config / "bassEnhancerrc").is_file()
    # The snapshot is the pre-bridge configuration, so the bridge is off again.
    assert is_enabled(config_dir=config) is False


def test_restore_rejects_a_foreign_backup(config: Path, tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    with pytest.raises(EasyEffectsError, match="not an EasyEffects bridge backup"):
        restore_bridge(foreign, config_dir=config, restart=False)


def test_enable_corrects_output_that_points_at_sonicfx(
    config: Path, tmp_path: Path, no_live_wire: list[str]
) -> None:
    main = config / "easyeffectsrc"
    main.write_text(
        MAIN_CONFIG.replace(
            "outputDevice=bluez_output.41:42:FF:2F:C9:46",
            "outputDevice=sonicfx_sink",
        ),
        encoding="utf-8",
    )
    assert is_enabled(config_dir=config) is False

    result = enable_bridge(
        **_args(config, tmp_path, output_device="bluez_output.speaker")
    )

    text = main.read_text(encoding="utf-8")
    assert "outputDevice=bluez_output.speaker" in text
    assert "outputDevice=sonicfx_sink" not in text
    assert is_enabled(config_dir=config) is True
    assert no_live_wire[-1] == "bluez_output.speaker"
    assert set(result.changed) == {
        main,
        config / "bassEnhancerrc",
        config / "bassLoudnessrc",
    }


def test_enable_refuses_a_virtual_requested_output(
    config: Path, tmp_path: Path
) -> None:
    with pytest.raises(EasyEffectsError, match="virtual"):
        enable_bridge(**_args(config, tmp_path, output_device="sonicfx_sink"))


def test_pin_output_device_edits_only_the_output_key(config: Path) -> None:
    path = ee.pin_output_device("alsa_output.safe", config_dir=config)
    assert path == config / "easyeffectsrc"
    text = (config / "easyeffectsrc").read_text(encoding="utf-8")
    assert "outputDevice=alsa_output.safe" in text
    assert "blocklist=sonicfx_out,Brave" in text
    assert ee.pin_output_device("alsa_output.safe", config_dir=config) is None
    with pytest.raises(EasyEffectsError, match="virtual"):
        ee.pin_output_device("sonicfx_sink", config_dir=config)
    with pytest.raises(EasyEffectsError, match="virtual"):
        ee.pin_output_device("easyeffects_sink", config_dir=config)


def test_wire_plan_removes_feedback_links_and_adds_physical() -> None:
    outputs = (
        "ee_soe_output_level:output_FL\n"
        "ee_soe_output_level:output_FR\n"
        "ee_soe_spectrum:output_FL\n"
    )
    inputs = (
        "bluez_output.jbl:playback_FL\n"
        "bluez_output.jbl:playback_FR\n"
        "sonicfx_sink:playback_FL\n"
        "sonicfx_sink:playback_FR\n"
    )
    links = (
        "ee_soe_output_level:output_FL\n  |-> sonicfx_sink:playback_FL\n"
        "ee_soe_output_level:output_FR\n  |-> sonicfx_sink:playback_FR\n"
        "ee_soe_output_level:input_FL\n  |<- ee_soe_spectrum:output_FL\n"
    )
    remove, add, ready = ee._wire_plan(outputs, inputs, links, "bluez_output.jbl")
    assert ready is True
    assert set(remove) == {
        ("ee_soe_output_level:output_FL", "sonicfx_sink:playback_FL"),
        ("ee_soe_output_level:output_FR", "sonicfx_sink:playback_FR"),
    }
    assert add == [
        ("ee_soe_output_level:output_FL", "bluez_output.jbl:playback_FL"),
        ("ee_soe_output_level:output_FR", "bluez_output.jbl:playback_FR"),
    ]

    linked = (
        "ee_soe_output_level:output_FL\n"
        "  |-> bluez_output.jbl:playback_FL\n"
        "ee_soe_output_level:output_FR\n"
        "  |-> bluez_output.jbl:playback_FR\n"
    )
    assert ee._wire_plan(outputs, inputs, linked, "bluez_output.jbl") == (
        [],
        [],
        True,
    )
    assert ee._wire_plan(
        outputs, "bluez_output.jbl:playback_FL\n", linked, "bluez_output.jbl"
    ) == ([], [], False)


def test_wire_bridge_output_repairs_live_links(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = "ee_soe_output_level:output_FL\nee_soe_output_level:output_FR\n"
    inputs = (
        "bluez_output.jbl:playback_FL\n"
        "bluez_output.jbl:playback_FR\n"
        "sonicfx_sink:playback_FL\n"
        "sonicfx_sink:playback_FR\n"
    )
    links = {
        ("ee_soe_output_level:output_FL", "sonicfx_sink:playback_FL"),
        ("ee_soe_output_level:output_FR", "sonicfx_sink:playback_FR"),
    }
    commands: list[list[str]] = []

    def fake_pw_link(args, *, timeout: float = 2.0):
        args = list(args)
        commands.append(args)
        if args == ["-o"]:
            return 0, outputs, ""
        if args == ["-i"]:
            return 0, inputs, ""
        if args == ["-l"]:
            text = "".join(f"{src}\n  |-> {dest}\n" for src, dest in sorted(links))
            return 0, text, ""
        if args[0] == "-d":
            links.discard((args[1], args[2]))
            return 0, "", ""
        links.add((args[0], args[1]))
        return 0, "", ""

    monkeypatch.setattr(ee, "_pw_link", fake_pw_link)
    assert _REAL_WIRE_BRIDGE_OUTPUT("bluez_output.jbl", timeout=0.0) is True
    assert links == {
        ("ee_soe_output_level:output_FL", "bluez_output.jbl:playback_FL"),
        ("ee_soe_output_level:output_FR", "bluez_output.jbl:playback_FR"),
    }
    assert ["-d", "ee_soe_output_level:output_FL", "sonicfx_sink:playback_FL"] in commands


def test_key_editing_preserves_unrelated_lines() -> None:
    text = "# comment\n[Section]\nkeep=1\n  change   = old \n\n[Other]\nx=2\n"
    updated = ee._set_key(text, "Section", "change", "new")
    assert "# comment" in updated
    assert "keep=1" in updated
    assert "change=new" in updated
    assert "[Other]" in updated
    assert "x=2" in updated
    assert ee._get_key(updated, "Section", "change") == "new"
    assert ee._get_key(updated, "Section", "missing") is None

    listed = ee._set_list(updated, "Section", "list", ["a", "b", "a"])
    assert "list=a,b" in listed
    assert ee._get_list(listed, "Section", "list") == ["a", "b"]


def test_cli_enable_disable_and_list(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    common = [
        "--config-dir",
        str(config),
        "--backup-root",
        str(tmp_path / "backups"),
        "--state-dir",
        str(tmp_path / "state"),
        "--no-restart",
    ]
    assert main([*common, "--enable"]) == 0
    assert "bridge enabled" in capsys.readouterr().out
    assert is_enabled(config_dir=config) is True

    assert main([*common, "--disable"]) == 0
    assert "bridge disabled" in capsys.readouterr().out

    assert main([*common, "--list"]) == 0
    listing = capsys.readouterr().out
    assert "easyeffects-bridge-" in listing
