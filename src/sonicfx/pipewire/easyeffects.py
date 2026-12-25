"""SonicFX → EasyEffects serial bridge.

EasyEffects exposes a virtual ``easyeffects_sink``.  When SonicFX writes its
output into that sink instead of a physical device, EasyEffects processes the
already-filtered signal.  This module does two things:

1. edits EasyEffects' ``easyeffectsrc`` blocklist so ``sonicfx_out`` is no
   longer excluded, and enables its Bass Enhancer + Bass Loudness plugins with
   conservative settings;
2. snapshots the EasyEffects configuration first, so the change is restorable.

The bridge never edits PipeWire system files and never changes which sink is
the system default.  EasyEffects is restarted only when it was already
running, because it reads its configuration at startup.  Everything is plain
text files, so it can also be driven from a terminal::

    python -m sonicfx.pipewire.easyeffects --enable
    python -m sonicfx.pipewire.easyeffects --disable
    python -m sonicfx.pipewire.easyeffects --list
    python -m sonicfx.pipewire.easyeffects --restore <backup-directory>

Restore while EasyEffects is stopped; it rewrites its config on exit.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sonicfx.logging_setup import get_logger
from sonicfx.pipewire.backup import default_backup_root
from sonicfx.pipewire.wiring import parse_link_list

log = get_logger("pipewire.easyeffects")

__all__ = [
    "BRIDGE_KIND",
    "CONFIG_FILES",
    "OUTPUT_STREAM",
    "SINK_NAME",
    "BridgeResult",
    "EasyEffectsError",
    "disable_bridge",
    "enable_bridge",
    "is_enabled",
    "is_physical_output",
    "list_bridge_backups",
    "main",
    "pin_output_device",
    "restore_bridge",
    "wire_bridge_output",
]

SINK_NAME = "easyeffects_sink"
BRIDGE_KIND = "sonicfx-easyeffects-bridge"
OUTPUT_STREAM = "sonicfx_out"
OUTPUT_LEVEL_NODE = "ee_soe_output_level"
OUTPUT_CHANNELS = ("FL", "FR")
FLATPAK_ID = "com.github.wwmm.easyeffects"
CONFIG_FILES = ("easyeffectsrc", "bassEnhancerrc", "bassLoudnessrc")
PLUGIN_INSTANCES = ("bass_enhancer#0", "bass_loudness#0")
_ENHANCER_SECTION = "soe][BassEnhancer#0"
_LOUDNESS_SECTION = "soe][BassLoudness#0"

# Deliberately gentle: SonicFX already low-passes and limits the bass, so the
# EasyEffects plugins add colour and loudness rather than a second full boost.
_ENHANCER_VALUES = {
    "bypass": "false",
    "amount": "3.0",
    "harmonics": "2.0",
    "scope": "60.0",
    "blend": "0.0",
    "floorActive": "false",
}
# mda Loudness stores both controls in dB.  These are its documented defaults:
# a neutral reference level and a -6 dB output trim, so the second stage adds
# contour rather than another large gain step.
_LOUDNESS_VALUES = {
    "bypass": "false",
    "loudness": "-3.1",
    "output": "-6.0",
}


class EasyEffectsError(RuntimeError):
    """The bridge could not be applied safely."""


@dataclass(frozen=True)
class BridgeResult:
    """What :func:`enable_bridge` and :func:`disable_bridge` changed."""

    backup: Path
    changed: tuple[Path, ...]
    restarted: bool
    #: True only when the live EasyEffects output link was verified.
    wired: bool = False


def _config_dir(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.environ.get("SONICFX_EASYEFFECTS_CONFIG")
    if override:
        return Path(override)
    # Flatpak EasyEffects reads its own sandboxed config tree, not the native
    # ~/.config/easyeffects one.  Prefer a running instance's XDG_CONFIG_HOME
    # so bridge edits land in the file the process actually reads.
    pid = _find_pid()
    if pid is not None:
        try:
            _, environment, _ = _process_details(pid)
        except EasyEffectsError:
            environment = {}
        xdg_config = environment.get("XDG_CONFIG_HOME")
        if xdg_config:
            candidate = Path(xdg_config) / "easyeffects" / "db"
            if candidate.is_dir():
                return candidate
    return Path.home() / ".config" / "easyeffects" / "db"


def _state_dir(path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "sonicfx"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EasyEffectsError(f"could not read {path}: {exc}") from exc


def _write(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise EasyEffectsError(f"could not write {path}: {exc}") from exc


def _get_key(text: str, section: str, key: str) -> str | None:
    """Return a GKeyFile value without rewriting the file."""
    lines = text.splitlines()
    target = f"[{section}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == target), None)
    if start is None:
        return None
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].strip().startswith("[") and lines[i].strip().endswith("]")
        ),
        len(lines),
    )
    pattern = re.compile(rf"^{re.escape(key)}\s*=\s*(.*)$")
    for line in lines[start + 1 : end]:
        match = pattern.match(line.strip())
        if match is not None:
            return match.group(1).strip()
    return None


def _set_key(text: str, section: str, key: str, value: str) -> str:
    """Set one key, preserving every other line and comment verbatim."""
    lines = text.splitlines()
    target = f"[{section}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == target), None)
    if start is None:
        lines.extend((target, f"{key}={value}"))
        return "\n".join(lines).rstrip() + "\n"
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].strip().startswith("[") and lines[i].strip().endswith("]")
        ),
        len(lines),
    )
    pattern = re.compile(rf"^{re.escape(key)}\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index].strip()):
            lines[index] = f"{key}={value}"
            break
    else:
        lines.insert(end, f"{key}={value}")
    return "\n".join(lines).rstrip() + "\n"


def _get_list(text: str, section: str, key: str) -> list[str]:
    value = _get_key(text, section, key)
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _set_list(text: str, section: str, key: str, values: Sequence[str]) -> str:
    cleaned: list[str] = []
    for item in values:
        item = item.strip()
        if item and item not in cleaned:
            cleaned.append(item)
    return _set_key(text, section, key, ",".join(cleaned))


def is_physical_output(name: str | None) -> bool:
    """True when ``name`` is a real playback device, not a SonicFX/EE sink."""
    if not isinstance(name, str):
        return False
    value = name.strip()
    if not value:
        return False
    return not (
        value.startswith("sonicfx")
        or value.startswith("easyeffects_")
        or value.startswith("ee_")
    )


def _pactl(args: Sequence[str], *, timeout: float = 2.0) -> str | None:
    try:
        result = subprocess.run(
            ["pactl", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _physical_sinks() -> list[str]:
    text = _pactl(["list", "short", "sinks"])
    if not text:
        return []
    sinks: list[str] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and is_physical_output(fields[1]):
            if fields[1] not in sinks:
                sinks.append(fields[1])
    return sinks


def _default_sink() -> str:
    text = _pactl(["get-default-sink"])
    if not text:
        return ""
    for line in text.splitlines():
        candidate = line.strip()
        if candidate:
            return candidate
    return ""


def _resolve_output_device(config: Path, requested: str | None) -> str:
    """Pick the physical output EasyEffects must stay pinned to.

    EasyEffects' own output must never be a SonicFX virtual sink and must not
    be left to follow the system default, because SonicFX may itself be that
    default while the bridge is active.
    """
    if requested is not None and not is_physical_output(requested):
        raise EasyEffectsError(
            f"refusing to route EasyEffects to virtual output {requested!r}; "
            "choose a physical playback device"
        )
    text = _read(config / "easyeffectsrc")
    current = (_get_key(text, "StreamOutputs", "outputDevice") or "").strip()
    candidates = [requested, current, _default_sink(), *_physical_sinks()]
    for candidate in candidates:
        if candidate and is_physical_output(candidate):
            return candidate.strip()
    raise EasyEffectsError(
        "no physical output device was found for EasyEffects; refusing to "
        "leave its output routed back into SonicFX"
    )


def pin_output_device(
    output_device: str, *, config_dir: Path | str | None = None
) -> Path | None:
    """Persist the physical EasyEffects output without touching other keys.

    Returns the updated config path, or ``None`` when it was already pinned.
    """
    if not is_physical_output(output_device):
        raise EasyEffectsError(
            f"refusing to route EasyEffects to virtual output {output_device!r}"
        )
    config = _config_dir(config_dir)
    main = config / "easyeffectsrc"
    if not main.is_file():
        raise EasyEffectsError(f"EasyEffects configuration not found: {main}")
    text = _read(main)
    current = _get_key(text, "StreamOutputs", "outputDevice")
    if current == output_device:
        return None
    updated = _set_key(text, "StreamOutputs", "outputDevice", output_device)
    if updated == text:
        return None
    _write(main, updated)
    return main


def _pw_link(args: Sequence[str], *, timeout: float = 2.0) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            ["pw-link", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return result.returncode, result.stdout, result.stderr


def _wire_plan(
    outputs: str, inputs: str, links: str, output_device: str
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], bool]:
    """Compute EasyEffects output links to remove/create for ``output_device``."""
    required = [
        f"{OUTPUT_LEVEL_NODE}:output_{channel}" for channel in OUTPUT_CHANNELS
    ]
    ee_outputs = {
        line.strip()
        for line in outputs.splitlines()
        if line.strip().startswith(f"{OUTPUT_LEVEL_NODE}:")
    }
    if not all(source in ee_outputs for source in required):
        return [], [], False
    target_inputs = {
        line.strip()
        for line in inputs.splitlines()
        if line.strip().startswith(f"{output_device}:")
    }
    desired = [
        (
            f"{OUTPUT_LEVEL_NODE}:output_{channel}",
            f"{output_device}:playback_{channel}",
        )
        for channel in OUTPUT_CHANNELS
    ]
    if not all(dest in target_inputs for _source, dest in desired):
        return [], [], False
    active = set(parse_link_list(links))
    remove = sorted(
        {
            (source, dest)
            for source, dest in active
            if (
                source in ee_outputs
                or (source.startswith("ee_") and dest.startswith("sonicfx_sink:"))
            )
            and (source, dest) not in desired
        }
    )
    add = [pair for pair in desired if pair not in active]
    return remove, add, True


def wire_bridge_output(output_device: str, *, timeout: float = 3.0) -> bool:
    """Pin EasyEffects' live output ports to ``output_device`` via ``pw-link``.

    Any link from EasyEffects back into SonicFX or its own sink is removed. A
    best-effort boolean is returned: callers may re-run this from a watchdog
    without failing the whole bridge if EasyEffects is still starting up.
    """
    if not is_physical_output(output_device):
        raise EasyEffectsError(
            f"refusing to route EasyEffects to virtual output {output_device!r}"
        )
    deadline = time.monotonic() + max(0.0, timeout)
    desired = [
        (
            f"{OUTPUT_LEVEL_NODE}:output_{channel}",
            f"{output_device}:playback_{channel}",
        )
        for channel in OUTPUT_CHANNELS
    ]
    while True:
        rc_out, outputs, _ = _pw_link(["-o"])
        rc_in, inputs, _ = _pw_link(["-i"])
        rc_list, links, _ = _pw_link(["-l"])
        if rc_out == 0 and rc_in == 0 and rc_list == 0:
            remove, add, ready = _wire_plan(outputs, inputs, links, output_device)
            if ready:
                failed = False
                for source, dest in remove:
                    rc, out, err = _pw_link(["-d", source, dest])
                    if rc != 0 and "no such" not in f"{out}{err}".lower():
                        failed = True
                for source, dest in add:
                    rc, out, err = _pw_link([source, dest])
                    if rc != 0 and "exist" not in f"{out}{err}".lower():
                        failed = True
                if not failed:
                    rc_verify, links_text, _ = _pw_link(["-l"])
                    if rc_verify == 0:
                        active = set(parse_link_list(links_text))
                        if all(pair in active for pair in desired):
                            back = any(
                                source.startswith(f"{OUTPUT_LEVEL_NODE}:output_")
                                and dest.startswith(("sonicfx_", "easyeffects_"))
                                for source, dest in active
                            )
                            if not back:
                                return True
        if time.monotonic() >= deadline:
            log.warning(
                "EasyEffects output could not be pinned to %s", output_device
            )
            return False
        time.sleep(0.1)


def _snapshot(
    config: Path,
    *,
    backup_root: Path | str | None,
    state_dir: Path | str | None,
    now: datetime | None,
) -> Path:
    root = (
        Path(backup_root)
        if backup_root is not None
        else default_backup_root(_state_dir(state_dir))
    )
    if not config.is_dir():
        raise EasyEffectsError(f"EasyEffects configuration directory is missing: {config}")
    stamp = now or datetime.now()
    base = f"easyeffects-bridge-{stamp:%Y%m%d-%H%M%S}"
    final = root / base
    suffix = 1
    while final.exists():
        final = root / f"{base}-{suffix}"
        suffix += 1
    temporary = final.with_name(f".{final.name}.tmp")
    try:
        shutil.copytree(config, temporary)
        manifest = {
            "kind": BRIDGE_KIND,
            "version": 1,
            "config_dir": str(config),
            "files": sorted(path.name for path in temporary.iterdir() if path.is_file()),
        }
        (temporary / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        (temporary / "README.txt").write_text(
            "SonicFX EasyEffects bridge backup\n"
            "=================================\n\n"
            "Restore while EasyEffects is stopped:\n\n"
            f"  python -m sonicfx.pipewire.easyeffects --restore {final}\n\n"
            "Or copy the files back manually:\n\n"
            f"  cp '{final / 'easyeffectsrc'}' '{config / 'easyeffectsrc'}'\n",
            encoding="utf-8",
        )
        os.replace(temporary, final)
    except OSError as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        raise EasyEffectsError(f"could not back up EasyEffects config: {exc}") from exc
    return final


def _find_pid() -> int | None:
    try:
        result = subprocess.run(
            ["pgrep", "-x", "easyeffects"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    pids = [int(value) for value in result.stdout.split() if value.isdigit()]
    return pids[0] if pids else None


def _process_details(pid: int) -> tuple[list[str], dict[str, str], str]:
    try:
        raw_argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        argv = [os.fsdecode(item) for item in raw_argv if item]
        environment: dict[str, str] = {}
        for line in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
            if b"=" in line:
                key, value = line.split(b"=", 1)
                environment[os.fsdecode(key)] = os.fsdecode(value)
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError as exc:
        raise EasyEffectsError(f"could not inspect EasyEffects process: {exc}") from exc
    return argv or ["easyeffects"], environment, cwd


def _launch(argv: Sequence[str], env: dict[str, str], cwd: str) -> None:
    try:
        subprocess.Popen(
            list(argv),
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise EasyEffectsError(f"could not restart EasyEffects: {exc}") from exc


def _sink_exists(name: str = SINK_NAME) -> bool:
    """Best-effort check that PipeWire has published the EasyEffects sink."""
    try:
        result = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        # Without pactl we cannot check; do not turn a successful restart into
        # a failure just because the probe is unavailable.
        return True
    if result.returncode != 0:
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == name:
            return True
    return False


def _wait_for_sink(name: str = SINK_NAME, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _sink_exists(name):
            return True
        time.sleep(0.1)
    return _sink_exists(name)


def _wait_for_process_exit(pid: int, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not Path(f"/proc/{pid}").exists():
            return True
        time.sleep(0.1)
    return not Path(f"/proc/{pid}").exists()


def _wait_for_sink_gone(name: str = SINK_NAME, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _sink_exists(name):
            return True
        time.sleep(0.1)
    return not _sink_exists(name)


def _restart_easyeffects(
    *, restart: bool, apply: Callable[[], None] | None = None
) -> bool:
    if not restart:
        return False
    pid = _find_pid()
    if pid is None:
        return False
    argv, environment, cwd = _process_details(pid)
    is_flatpak = environment.get("FLATPAK_ID") == FLATPAK_ID
    if is_flatpak:
        # Killing the inner sandboxed process is not enough: flatpak would
        # otherwise retain its sandbox/monitor.  ``flatpak kill`` stops the
        # whole app instance cleanly.
        try:
            subprocess.run(
                ["flatpak", "kill", FLATPAK_ID],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EasyEffectsError(f"could not stop EasyEffects: {exc}") from exc
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            raise EasyEffectsError(f"could not stop EasyEffects: {exc}") from exc
    # Wait for the old process to disappear before applying the config and
    # starting the replacement.  Otherwise ``_wait_for_sink`` can see the old
    # instance's sink and report success while it is being torn down.
    if not _wait_for_process_exit(pid, timeout=5.0):
        raise EasyEffectsError("EasyEffects did not stop before the bridge was applied")
    if not _wait_for_sink_gone(timeout=3.0):
        log.warning("EasyEffects sink %s lingered after stopping", SINK_NAME)
    # Apply while EasyEffects is stopped: it reads these files at startup and
    # would otherwise load the previous in-memory bypass state.
    if apply is not None:
        apply()
    if is_flatpak:
        # The inner argv is just ``easyeffects`` inside the sandbox and is not
        # executable on the host.  Relaunch through Flatpak on the host with
        # the host environment, not the sandboxed one.
        _launch(
            ["flatpak", "run", FLATPAK_ID],
            dict(os.environ),
            str(Path.home()),
        )
    else:
        _launch(argv, environment, cwd)
    # EasyEffects recreates its virtual sink during startup.  Wait briefly so
    # the caller does not try to rewire SonicFX into a sink that does not exist
    # yet.  A timeout is not fatal: the app can continue on the physical device.
    if not _wait_for_sink(timeout=6.0):
        log.warning("EasyEffects sink did not appear after restart")
    return True


def is_enabled(*, config_dir: Path | str | None = None) -> bool:
    """True when the config already routes SonicFX through both plugins."""
    config = _config_dir(config_dir)
    main = config / "easyeffectsrc"
    if not main.is_file():
        return False
    text = _read(main)
    if not is_physical_output(_get_key(text, "StreamOutputs", "outputDevice")):
        # An empty or SonicFX/EE output makes EasyEffects follow the default
        # or feed back into SonicFX; that is not a safe active bridge.
        return False
    if OUTPUT_STREAM in _get_list(text, "StreamOutputs", "blocklist"):
        return False
    plugins = _get_list(text, "StreamOutputs", "plugins")
    if any(item not in plugins for item in PLUGIN_INSTANCES):
        return False
    enhancer = config / "bassEnhancerrc"
    loudness = config / "bassLoudnessrc"
    if not enhancer.is_file() or not loudness.is_file():
        return False
    return (
        _get_key(_read(enhancer), _ENHANCER_SECTION, "bypass") == "false"
        and _get_key(_read(loudness), _LOUDNESS_SECTION, "bypass") == "false"
    )


def _apply_bridge_config(
    config: Path, *, output_device: str | None = None
) -> list[Path]:
    """Apply blocklist + plugin edits (and output pin) to an EE config dir."""
    main = config / "easyeffectsrc"
    changed: list[Path] = []

    text = _read(main)
    blocklist = _get_list(text, "StreamOutputs", "blocklist")
    plugins = _get_list(text, "StreamOutputs", "plugins")
    updated = _set_list(
        text,
        "StreamOutputs",
        "blocklist",
        [item for item in blocklist if item != OUTPUT_STREAM],
    )
    updated = _set_list(updated, "StreamOutputs", "plugins", [*plugins, *PLUGIN_INSTANCES])
    if output_device and is_physical_output(output_device):
        updated = _set_key(updated, "StreamOutputs", "outputDevice", output_device)
    if updated != text:
        _write(main, updated)
        changed.append(main)

    for filename, section, values in (
        ("bassEnhancerrc", _ENHANCER_SECTION, _ENHANCER_VALUES),
        ("bassLoudnessrc", _LOUDNESS_SECTION, _LOUDNESS_VALUES),
    ):
        path = config / filename
        original = _read(path) if path.is_file() else ""
        updated = original
        for key, value in values.items():
            updated = _set_key(updated, section, key, value)
        if updated != original:
            _write(path, updated)
            changed.append(path)

    return changed


def enable_bridge(
    *,
    config_dir: Path | str | None = None,
    output_device: str | None = None,
    backup_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    now: datetime | None = None,
    restart: bool = True,
    wire: bool = True,
    wire_timeout: float = 3.0,
) -> BridgeResult:
    """Route EasyEffects safely to a physical output and snapshot first.

    ``output_device`` is the physical device behind the bridge (typically the
    SonicFX output selector). When omitted, a safe existing/default physical
    sink is used. The bridge never leaves EasyEffects pointed at SonicFX.
    """
    config = _config_dir(config_dir)
    main = config / "easyeffectsrc"
    if not main.is_file():
        raise EasyEffectsError(f"EasyEffects configuration not found: {main}")
    target = _resolve_output_device(config, output_device)
    current_output = _get_key(_read(main), "StreamOutputs", "outputDevice")
    was_enabled = is_enabled(config_dir=config)
    already_applied = was_enabled and current_output == target
    if already_applied:
        backups = list_bridge_backups(backup_root, state_dir)
        backup = (
            backups[0]
            if backups
            else (
                Path(backup_root)
                if backup_root is not None
                else default_backup_root(_state_dir(state_dir))
            )
        )
        changed: list[Path] = []
        restarted = False
    else:
        backup = _snapshot(config, backup_root=backup_root, state_dir=state_dir, now=now)
        changed = _apply_bridge_config(config, output_device=target)
        # EasyEffects only needs a restart when the active plugin/blocklist
        # configuration changed.  Retargeting the physical output pin while the
        # bridge is already enabled can be fixed live with pw-link (and in the
        # config for the next launch) without interrupting audio.
        if restart and not was_enabled:

            def apply_while_stopped() -> None:
                # EasyEffects rewrites its in-memory state on shutdown (Flatpak
                # 8.3 included).  Apply after it has stopped but before it
                # starts again so the new bypass and output values are what it
                # loads.
                for path in _apply_bridge_config(config, output_device=target):
                    if path not in changed:
                        changed.append(path)

            restarted = _restart_easyeffects(
                restart=True,
                apply=apply_while_stopped,
            )
        else:
            restarted = False

    wired = (
        wire_bridge_output(target, timeout=wire_timeout)
        if wire
        else False
    )
    return BridgeResult(
        backup=backup,
        changed=tuple(changed),
        restarted=restarted,
        wired=wired,
    )


def disable_bridge(
    *,
    config_dir: Path | str | None = None,
    backup_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    now: datetime | None = None,
    restart: bool = True,
) -> BridgeResult:
    """Block SonicFX output again and bypass both bass plugins.

    The backup is kept for manual recovery, but disabling edits only the keys
    the bridge owns so later EasyEffects tweaks are preserved.
    """
    config = _config_dir(config_dir)
    main = config / "easyeffectsrc"
    if not main.is_file():
        raise EasyEffectsError(f"EasyEffects configuration not found: {main}")
    backup = _snapshot(config, backup_root=backup_root, state_dir=state_dir, now=now)
    changed: list[Path] = []

    text = _read(main)
    blocklist = _get_list(text, "StreamOutputs", "blocklist")
    if OUTPUT_STREAM not in blocklist:
        updated = _set_list(
            text, "StreamOutputs", "blocklist", [*blocklist, OUTPUT_STREAM]
        )
        if updated != text:
            _write(main, updated)
            changed.append(main)

    for filename, section in (
        ("bassEnhancerrc", _ENHANCER_SECTION),
        ("bassLoudnessrc", _LOUDNESS_SECTION),
    ):
        path = config / filename
        if not path.is_file():
            continue
        original = _read(path)
        updated = _set_key(original, section, "bypass", "true")
        if updated != original:
            _write(path, updated)
            changed.append(path)

    return BridgeResult(
        backup=backup,
        changed=tuple(changed),
        restarted=_restart_easyeffects(restart=restart),
    )


def list_bridge_backups(
    backup_root: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> tuple[Path, ...]:
    """Newest EasyEffects bridge snapshot first."""
    root = (
        Path(backup_root)
        if backup_root is not None
        else default_backup_root(_state_dir(state_dir))
    )
    if not root.is_dir():
        return ()
    found: list[Path] = []
    for path in root.iterdir():
        if not path.is_dir() or not path.name.startswith("easyeffects-bridge-"):
            continue
        manifest = path / "manifest.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("kind") == BRIDGE_KIND:
            found.append(path)
    return tuple(sorted(found, reverse=True))


def restore_bridge(
    backup_dir: Path | str,
    *,
    config_dir: Path | str | None = None,
    restart: bool = True,
) -> tuple[Path, ...]:
    """Copy a snapshot back into the EasyEffects configuration directory."""
    source = Path(backup_dir)
    manifest = source / "manifest.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EasyEffectsError(f"not an EasyEffects bridge backup: {source}") from exc
    if data.get("kind") != BRIDGE_KIND:
        raise EasyEffectsError(f"unexpected backup kind: {data.get('kind')!r}")
    target = _config_dir(config_dir)
    restored: list[Path] = []
    for name in data.get("files", ()):
        if (
            not isinstance(name, str)
            or not name.endswith("rc")
            or Path(name).name != name
        ):
            continue
        origin = source / name
        if not origin.is_file():
            raise EasyEffectsError(f"backup file is missing: {origin}")
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target / name)
        restored.append(target / name)
    _restart_easyeffects(restart=restart)
    return tuple(restored)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enable or restore the SonicFX → EasyEffects serial bridge."
    )
    parser.add_argument("--config-dir", type=Path, default=None)
    parser.add_argument("--backup-root", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument(
        "--output-device",
        default=None,
        help="physical PipeWire sink EasyEffects must play through",
    )
    parser.add_argument("--enable", action="store_true")
    parser.add_argument("--disable", action="store_true")
    parser.add_argument("--list", action="store_true", help="list bridge snapshots")
    parser.add_argument("--restore", type=Path, metavar="DIR")
    parser.add_argument("--no-restart", action="store_true")
    args = parser.parse_args(argv)

    restart = not args.no_restart
    try:
        if args.enable:
            result = enable_bridge(
                config_dir=args.config_dir,
                output_device=args.output_device,
                backup_root=args.backup_root,
                state_dir=args.state_dir,
                restart=restart,
            )
            print(f"bridge enabled; backup: {result.backup}")
            for path in result.changed:
                print(f"updated {path}")
            if result.restarted:
                print("EasyEffects restarted")
        elif args.disable:
            result = disable_bridge(
                config_dir=args.config_dir,
                backup_root=args.backup_root,
                state_dir=args.state_dir,
                restart=restart,
            )
            print(f"bridge disabled; backup: {result.backup}")
            if result.restarted:
                print("EasyEffects restarted")
        elif args.list:
            backups = list_bridge_backups(args.backup_root, args.state_dir)
            if not backups:
                print("no EasyEffects bridge backups found")
            for path in backups:
                print(path)
        elif args.restore is not None:
            restored = restore_bridge(
                args.restore, config_dir=args.config_dir, restart=restart
            )
            for path in restored:
                print(f"restored {path}")
        else:
            print(
                "bridge enabled"
                if is_enabled(config_dir=args.config_dir)
                else "bridge disabled"
            )
    except EasyEffectsError as exc:
        print(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
