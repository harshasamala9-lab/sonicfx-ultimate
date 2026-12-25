"""Bass-only configuration backup tests (no audio, no system changes)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from sonicfx.pipewire import backup as backup_module
from sonicfx.pipewire.backup import (
    BACKUP_KIND,
    BackupError,
    create_bass_only_backup,
    default_backup_root,
    list_bass_only_backups,
    restore_bass_only_backup,
)

STAMP = datetime(2026, 12, 3, 12, 0, 0)


@pytest.fixture(autouse=True)
def fake_pactl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let the tests depend on or touch the live audio server."""

    def run(args: list[str]) -> str:
        if args == ["pactl", "get-default-sink"]:
            return "alsa_output.test-default\n"
        return f"fake output for {' '.join(args)}\n"

    monkeypatch.setattr(backup_module, "_run_text", run)


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    settings = tmp_path / "config" / "SonicFX Ultimate.conf"
    settings.parent.mkdir(parents=True)
    settings.write_text("[General]\npreset=songs\nspatial_mode=discrete\n")
    state = tmp_path / "state"
    chains = state / "chains"
    chains.mkdir(parents=True)
    (chains / "chain-0007.conf").write_text("chain seven\n")
    (chains / "chain-0008.conf").write_text("chain eight\n")
    (chains / "notes.txt").write_text("not a chain\n")
    (state / "routing.json").write_text('{"previous": "alsa_output.test-default"}\n')
    (state / "chain.pid").write_text("4242\n")
    return settings, state


def _create(tmp_path: Path, **kwargs):
    settings, state = _layout(tmp_path)
    kwargs.setdefault("settings_path", settings)
    kwargs.setdefault("state_dir", state)
    kwargs.setdefault("backup_root", tmp_path / "backups")
    kwargs.setdefault("now", STAMP)
    return create_bass_only_backup(**kwargs), settings, state


class TestCreate:
    def test_snapshot_contains_settings_routing_chains_and_manifest(
        self, tmp_path: Path
    ) -> None:
        result, settings, state = _create(tmp_path)
        assert result.directory.name == "bass-only-20261203-120000"
        assert result.directory.is_dir()
        assert result.manifest == result.directory / "manifest.json"

        data = json.loads(result.manifest.read_text(encoding="utf-8"))
        assert data["kind"] == BACKUP_KIND
        assert data["version"] == 1
        assert data["default_sink"] == "alsa_output.test-default"
        assert data["settings_path"] == str(settings)
        assert data["routing_path"] == str(state / "routing.json")
        assert data["files"] == {
            "settings": "config/SonicFX Ultimate.conf",
            "routing": "state/routing.json",
            "chains": "state/chains",
            "chain_pid": "state/chain.pid",
        }

        copied = result.directory / "config" / "SonicFX Ultimate.conf"
        assert copied.read_text() == settings.read_text()
        assert (result.directory / "state" / "routing.json").is_file()
        chains = sorted((result.directory / "state" / "chains").iterdir())
        assert [item.name for item in chains] == ["chain-0007.conf", "chain-0008.conf"]
        assert (result.directory / "state" / "chain.pid").read_text() == "4242\n"

        environment = (result.directory / "environment.txt").read_text()
        assert "fake output for pactl info" in environment
        assert "fake output for pactl list short sinks" in environment

        readme = (result.directory / "README.txt").read_text()
        assert f"--restore {result.directory}" in readme
        assert "pactl set-default-sink alsa_output.test-default" in readme
        assert not any(
            path.name.startswith(".bass-only") for path in result.directory.parent.iterdir()
        )

    def test_same_timestamp_gets_a_unique_directory(self, tmp_path: Path) -> None:
        first, settings, state = _create(tmp_path)
        second = create_bass_only_backup(
            settings_path=settings,
            state_dir=state,
            backup_root=tmp_path / "backups",
            now=STAMP,
        )
        assert first.directory.name == "bass-only-20261203-120000"
        assert second.directory.name == "bass-only-20261203-120000-1"
        assert first.directory.is_dir()
        assert second.directory.is_dir()

    def test_missing_optional_routing_is_recorded_as_absent(self, tmp_path: Path) -> None:
        settings, state = _layout(tmp_path)
        (state / "routing.json").unlink()
        result = create_bass_only_backup(
            settings_path=settings,
            state_dir=state,
            backup_root=tmp_path / "backups",
            now=STAMP,
        )
        data = json.loads(result.manifest.read_text(encoding="utf-8"))
        assert "routing" not in data["files"]
        assert not (result.directory / "state" / "routing.json").exists()
        assert (result.directory / "config" / "SonicFX Ultimate.conf").is_file()

    def test_missing_settings_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(BackupError, match="settings file does not exist"):
            create_bass_only_backup(
                settings_path=tmp_path / "missing.conf",
                state_dir=tmp_path / "state",
                backup_root=tmp_path / "backups",
            )
        assert not (tmp_path / "backups").exists()

    def test_default_backup_root_follows_state_dir(self, tmp_path: Path) -> None:
        assert default_backup_root(tmp_path) == tmp_path / "backups"
        assert default_backup_root() == backup_module._state_home() / "sonicfx" / "backups"


class TestList:
    def test_newest_first_and_invalid_directories_ignored(self, tmp_path: Path) -> None:
        root = tmp_path / "backups"
        older, settings, state = _create(tmp_path)
        newer = create_bass_only_backup(
            settings_path=settings,
            state_dir=state,
            backup_root=root,
            now=datetime(2026, 12, 3, 12, 0, 1),
        )
        junk = root / "bass-only-not-a-backup"
        junk.mkdir()
        (junk / "manifest.json").write_text("{broken")
        (root / "unrelated").mkdir()

        assert list_bass_only_backups(root) == (newer.directory, older.directory)

    def test_missing_root_is_empty(self, tmp_path: Path) -> None:
        assert list_bass_only_backups(tmp_path / "nowhere") == ()


class TestRestore:
    def test_restore_returns_the_previous_settings_and_routing(
        self, tmp_path: Path
    ) -> None:
        result, settings, state = _create(tmp_path)
        routing = state / "routing.json"
        settings.write_text("[General]\nspatial_mode=bass_only\n")
        routing.write_text('{"previous": "sonicfx_sink"}\n')

        restored = restore_bass_only_backup(result.directory)

        assert restored == (settings, routing)
        assert "spatial_mode=discrete" in settings.read_text()
        assert "alsa_output.test-default" in routing.read_text()

    def test_explicit_targets_override_the_manifest_paths(self, tmp_path: Path) -> None:
        result, settings, state = _create(tmp_path)
        target_settings = tmp_path / "elsewhere" / "restored.conf"
        target_routing = tmp_path / "elsewhere" / "routing.json"

        restored = restore_bass_only_backup(
            result.directory,
            settings_path=target_settings,
            routing_path=target_routing,
        )

        assert restored == (target_settings, target_routing)
        assert target_settings.is_file()
        assert target_routing.is_file()
        # The original live files were not touched by the overridden restore.
        assert "spatial_mode=discrete" in settings.read_text()

    def test_missing_backup_file_is_an_error(self, tmp_path: Path) -> None:
        result, _settings, _state = _create(tmp_path)
        (result.directory / "config" / "SonicFX Ultimate.conf").unlink()
        with pytest.raises(BackupError, match="backup file is missing"):
            restore_bass_only_backup(result.directory)

    def test_bad_manifest_is_an_error(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken"
        broken.mkdir()
        with pytest.raises(BackupError, match="not a SonicFX backup"):
            restore_bass_only_backup(broken)

        (broken / "manifest.json").write_text('{"kind": "something-else"}')
        with pytest.raises(BackupError, match="unexpected backup kind"):
            restore_bass_only_backup(broken)

    def test_manifest_without_settings_path_is_an_error(self, tmp_path: Path) -> None:
        result, _settings, _state = _create(tmp_path)
        data = json.loads(result.manifest.read_text(encoding="utf-8"))
        data.pop("settings_path")
        result.manifest.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(BackupError, match="no settings path"):
            restore_bass_only_backup(result.directory)


class TestCli:
    def test_list_and_restore(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        result, _settings, _state = _create(tmp_path)
        root = result.directory.parent

        assert backup_module.main(["--backup-root", str(root), "--list"]) == 0
        output = capsys.readouterr().out
        assert str(result.directory) in output
        assert "alsa_output.test-default" in output

        target = tmp_path / "cli-restored.conf"
        assert (
            backup_module.main(
                ["--restore", str(result.directory), "--settings", str(target)]
            )
            == 0
        )
        assert target.is_file()
        assert "restored" in capsys.readouterr().out

    def test_empty_list_is_reported(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        assert backup_module.main(["--backup-root", str(tmp_path / "empty"), "--list"]) == 0
        assert "no bass-only backups found" in capsys.readouterr().out
