"""Restorable configuration snapshots for the bass-only cinema mode.

Entering bass-only changes the saved SonicFX spatial settings and, depending on
the user's routing preference, the system default sink.  Before the first such
switch the controller calls :func:`create_bass_only_backup`, which copies the
QSettings file, the routing state, and the active chain generation into a
timestamped directory.  Nothing system-wide is edited by this module.

The backup is deliberately ordinary files, so it can be restored with ``cp``
even if SonicFX itself cannot start:

    python -m sonicfx.pipewire.backup --list
    python -m sonicfx.pipewire.backup --restore <backup-directory>

Restore while SonicFX is stopped; QSettings is loaded into memory at startup.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from collections.abc import Sequence

__all__ = [
    "BACKUP_KIND",
    "BackupError",
    "BackupResult",
    "create_bass_only_backup",
    "default_backup_root",
    "list_bass_only_backups",
    "restore_bass_only_backup",
]

BACKUP_KIND = "sonicfx-bass-only-backup"
BACKUP_VERSION = 1


class BackupError(RuntimeError):
    """A restorable snapshot could not be created or restored."""


@dataclass(frozen=True)
class BackupResult:
    """One completed snapshot."""

    directory: Path
    manifest: Path
    copied: tuple[Path, ...]


def _state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def default_backup_root(state_dir: Path | str | None = None) -> Path:
    """Directory holding timestamped bass-only snapshots."""
    base = Path(state_dir) if state_dir is not None else _state_home() / "sonicfx"
    return base / "backups"


def _default_settings_path() -> Path:
    return _config_home() / "SonicFX" / "SonicFX Ultimate.conf"


def _run_text(args: list[str]) -> str:
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=6.0, check=False
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return f"{args[0]} unavailable: {exc}\n"
    text = result.stdout
    if result.returncode != 0:
        text += result.stderr
    return text


def _unique_directory(root: Path, stem: str) -> Path:
    candidate = root / stem
    index = 1
    while candidate.exists():
        candidate = root / f"{stem}-{index}"
        index += 1
    return candidate


def _copy_into(source: Path, target: Path) -> bool:
    if not source.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return True


def create_bass_only_backup(
    *,
    settings_path: Path | str | None = None,
    routing_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    backup_root: Path | str | None = None,
    now: datetime | None = None,
) -> BackupResult:
    """Copy the current audio-app configuration before bass-only is selected.

    Missing optional files are recorded as absent rather than treated as an
    error.  The QSettings file is the one file that must exist: without it
    there is nothing meaningful to restore.
    """
    state = Path(state_dir) if state_dir is not None else _state_home() / "sonicfx"
    root = Path(backup_root) if backup_root is not None else default_backup_root(state)
    settings = Path(settings_path) if settings_path is not None else _default_settings_path()
    routing = Path(routing_path) if routing_path is not None else state / "routing.json"
    if not settings.is_file():
        raise BackupError(f"settings file does not exist yet: {settings}")

    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    final_dir = _unique_directory(root, f"bass-only-{stamp}")
    root.mkdir(parents=True, exist_ok=True)
    temp_dir = root / f".{final_dir.name}.tmp"
    if temp_dir.exists():
        shutil.rmtree(temp_dir)
    temp_dir.mkdir(parents=True)

    copied: list[Path] = []
    entries: dict[str, str] = {}

    def take(key: str, source: Path, relative: str) -> None:
        target = temp_dir / relative
        if _copy_into(source, target):
            entries[key] = relative
            copied.append(target)

    try:
        take("settings", settings, "config/SonicFX Ultimate.conf")
        take("routing", routing, "state/routing.json")

        chains = state / "chains"
        if chains.is_dir():
            chain_target = temp_dir / "state" / "chains"
            chain_target.mkdir(parents=True, exist_ok=True)
            chain_copied = False
            for source in sorted(chains.glob("chain-*.conf")):
                target = chain_target / source.name
                if _copy_into(source, target):
                    copied.append(target)
                    chain_copied = True
            if chain_copied:
                entries["chains"] = "state/chains"
        take("chain_pid", state / "chain.pid", "state/chain.pid")

        environment = temp_dir / "environment.txt"
        environment.write_text(
            "SonicFX bass-only backup\n"
            f"created: {(now or datetime.now()).isoformat()}\n\n"
            "pactl info\n"
            "----------\n"
            + _run_text(["pactl", "info"])
            + "\npactl list short sinks\n"
            "----------------------\n"
            + _run_text(["pactl", "list", "short", "sinks"])
            + "\npactl list short cards\n"
            "----------------------\n"
            + _run_text(["pactl", "list", "short", "cards"]),
            encoding="utf-8",
        )
        copied.append(environment)

        default_sink = ""
        for line in _run_text(["pactl", "get-default-sink"]).splitlines():
            if line.strip():
                default_sink = line.strip()
                break

        manifest = {
            "kind": BACKUP_KIND,
            "version": BACKUP_VERSION,
            "created_at": (now or datetime.now()).isoformat(timespec="seconds"),
            "settings_path": str(settings),
            "routing_path": str(routing),
            "chain_dir": str(state / "chains"),
            "default_sink": default_sink,
            "files": entries,
        }
        manifest_path = temp_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (temp_dir / "README.txt").write_text(
            "SonicFX bass-only configuration backup\n"
            "======================================\n\n"
            "Restore while SonicFX is stopped:\n\n"
            f"  .venv/bin/python -m sonicfx.pipewire.backup --restore {final_dir}\n\n"
            "Or copy the files manually:\n\n"
            f"  cp '{final_dir / 'config/SonicFX Ultimate.conf'}' "
            f"'{settings}'\n"
            f"  cp '{final_dir / 'state/routing.json'}' '{routing}'\n\n"
            "If the backup recorded a previous default sink, restore the system\n"
            "default after the app has exited:\n\n"
            f"  pactl set-default-sink {default_sink or '<previous-sink>'}\n",
            encoding="utf-8",
        )
        copied.append(manifest_path)
        os.replace(temp_dir, final_dir)
    except Exception as exc:  # noqa: BLE001 - clean up the partial snapshot
        shutil.rmtree(temp_dir, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"could not create the bass-only backup: {exc}") from exc

    return BackupResult(
        directory=final_dir,
        manifest=final_dir / "manifest.json",
        copied=tuple(final_dir / path.relative_to(temp_dir) for path in copied),
    )


def list_bass_only_backups(
    backup_root: Path | str | None = None,
) -> tuple[Path, ...]:
    """Newest bass-only backup first; invalid directories are ignored."""
    root = Path(backup_root) if backup_root is not None else default_backup_root()
    if not root.is_dir():
        return ()
    found: list[Path] = []
    for path in root.iterdir():
        if not path.is_dir() or not path.name.startswith("bass-only-"):
            continue
        manifest = path / "manifest.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("kind") == BACKUP_KIND:
            found.append(path)
    return tuple(sorted(found, reverse=True))


def restore_bass_only_backup(
    backup_dir: Path | str,
    *,
    settings_path: Path | str | None = None,
    routing_path: Path | str | None = None,
) -> tuple[Path, ...]:
    """Copy the backed-up settings/routing files back into place.

    The caller is responsible for stopping SonicFX first: QSettings writes its
    in-memory state on exit and would overwrite the restored file.
    """
    source_dir = Path(backup_dir)
    manifest_path = source_dir / "manifest.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError(f"not a SonicFX backup: {source_dir}") from exc
    if data.get("kind") != BACKUP_KIND:
        raise BackupError(f"unexpected backup kind: {data.get('kind')!r}")

    files = data.get("files") or {}
    if not isinstance(files, dict):
        raise BackupError("backup manifest has no file map")
    restored: list[Path] = []

    def put(relative: object, target: Path) -> None:
        if not isinstance(relative, str):
            return
        source = source_dir / relative
        if not source.is_file():
            raise BackupError(f"backup file is missing: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        restored.append(target)

    settings_target = settings_path or data.get("settings_path")
    if not settings_target:
        raise BackupError("backup manifest has no settings path")
    put(files.get("settings"), Path(str(settings_target)))
    if files.get("routing"):
        routing_target = routing_path or data.get("routing_path")
        if routing_target:
            put(files["routing"], Path(str(routing_target)))
    return tuple(restored)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List or restore SonicFX bass-only configuration backups."
    )
    parser.add_argument(
        "--backup-root",
        type=Path,
        default=None,
        help="backup directory (default: ~/.local/state/sonicfx/backups)",
    )
    parser.add_argument("--list", action="store_true", help="list snapshots")
    parser.add_argument("--restore", type=Path, metavar="DIR", help="restore one snapshot")
    parser.add_argument("--settings", type=Path, default=None, help="override settings path")
    parser.add_argument("--routing", type=Path, default=None, help="override routing path")
    args = parser.parse_args(argv)

    if args.restore is not None:
        restored = restore_bass_only_backup(
            args.restore,
            settings_path=args.settings,
            routing_path=args.routing,
        )
        for path in restored:
            print(f"restored {path}")
        return 0

    backups = list_bass_only_backups(args.backup_root)
    if not backups:
        print("no bass-only backups found")
        return 0
    for path in backups:
        try:
            data = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            created = data.get("created_at", "?")
            sink = data.get("default_sink") or "?"
        except (OSError, json.JSONDecodeError):
            created, sink = "?", "?"
        print(f"{path}  {created}  default={sink}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
