from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from codex_mgr.config import HOME_POINTER_FILE, Settings, read_home_pointer, save_home_pointer

SKILL_DIR_NAME = "codex-manager"
DEFAULT_TARGETS: tuple[str, ...] = ("antigravity", "codex")
ALL_TARGETS: tuple[str, ...] = ("antigravity", "codex", "claude", "cursor")


def _target_skill_dir(target: str, home_dir: Path) -> Path:
    mapping = {
        "antigravity": home_dir / ".agents" / "skills" / SKILL_DIR_NAME,
        "codex": home_dir / ".codex" / "skills" / SKILL_DIR_NAME,
        "claude": home_dir / ".claude" / "skills" / SKILL_DIR_NAME,
        "cursor": home_dir / ".cursor" / "skills" / SKILL_DIR_NAME,
    }
    if target not in mapping:
        raise ValueError(f"Unknown skill target: {target!r}")
    return mapping[target]


def find_skill_source(settings: Settings, explicit_source: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit_source is not None:
        candidates.append(Path(explicit_source).expanduser().resolve())
    env_src = os.environ.get("CODEX_MGR_SKILL_SOURCE", "").strip()
    if env_src:
        candidates.append(Path(env_src).expanduser().resolve())
    candidates.append(settings.root_dir / "skill" / "SKILL.md")
    candidates.append(settings.root_dir / "runtime" / "app" / "skill" / "SKILL.md")
    # Package root: src/codex_mgr/installer.py -> repo or runtime/app
    pkg_parent = Path(__file__).resolve().parents[2]
    candidates.append(pkg_parent / "skill" / "SKILL.md")
    candidates.append(pkg_parent.parent / "skill" / "SKILL.md")

    for path in candidates:
        if path.is_file():
            return path
    return None


def _resolve_cli_binary(settings: Settings) -> Path | None:
    exe_sibling = Path(sys.executable).resolve().parent / "codex-mgr"
    if exe_sibling.is_file() and os.access(exe_sibling, os.X_OK):
        return exe_sibling
    candidates = [
        settings.root_dir / ".venv" / "bin" / "codex-mgr",
        settings.root_dir / "runtime" / "app" / ".venv" / "bin" / "codex-mgr",
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


def _is_in_path(bin_dir: Path) -> bool:
    raw = os.environ.get("PATH", "")
    target = str(bin_dir.resolve())
    for part in raw.split(os.pathsep):
        if not part.strip():
            continue
        try:
            if str(Path(part).expanduser().resolve()) == target:
                return True
        except OSError:
            continue
    return False


def get_setup_status(
    settings: Settings,
    *,
    home_dir: Path | None = None,
    pointer_file: Path | None = None,
) -> dict[str, Any]:
    home = (home_dir or Path.home()).resolve()
    ptr = pointer_file or (home / ".config" / "codex-mgr" / "home" if home_dir else HOME_POINTER_FILE)
    bin_dir = home / ".local" / "bin"
    cli_wrapper = bin_dir / "codex-mgr"
    skill_src = find_skill_source(settings)
    saved_home = read_home_pointer(ptr)

    skills_status: dict[str, dict[str, Any]] = {}
    for target in ALL_TARGETS:
        tdir = _target_skill_dir(target, home)
        skill_file = tdir / "SKILL.md"
        skills_status[target] = {
            "installed": skill_file.is_file(),
            "path": str(skill_file),
            "is_symlink": tdir.is_symlink(),
        }

    return {
        "root_dir": str(settings.root_dir),
        "home_pointer": str(saved_home) if saved_home else None,
        "cli_installed": cli_wrapper.is_file() and os.access(cli_wrapper, os.X_OK),
        "cli_path": str(cli_wrapper),
        "cli_in_path": _is_in_path(bin_dir),
        "skill_source_found": skill_src is not None,
        "skills": skills_status,
    }


def install_cli_and_skills(
    settings: Settings,
    *,
    targets: list[str] | tuple[str, ...] | None = None,
    install_cli: bool = True,
    home_dir: Path | None = None,
    pointer_file: Path | None = None,
    skill_source: Path | None = None,
    cli_binary: Path | None = None,
) -> dict[str, Any]:
    """Install global `~/.local/bin/codex-mgr` wrapper, `~/.config/codex-mgr/home`, and agent SKILL.md files."""
    home = (home_dir or Path.home()).resolve()
    ptr = pointer_file or (home / ".config" / "codex-mgr" / "home" if home_dir else HOME_POINTER_FILE)
    existing_home = read_home_pointer(ptr)
    standalone_app_support = (home / "Library" / "Application Support" / "CodexManager").resolve()
    # Never overwrite an existing standalone Application Support home pointer when running `skill install` from a repo checkout
    if (
        existing_home is not None
        and existing_home.resolve() == standalone_app_support
        and (standalone_app_support / "data" / "vault.db").is_file()
        and settings.root_dir.resolve() != standalone_app_support
    ):
        effective_home = existing_home.resolve()
    else:
        effective_home = settings.root_dir.resolve()
        save_home_pointer(effective_home, ptr)

    warnings: list[str] = []
    cli_wrapper_path = home / ".local" / "bin" / "codex-mgr"
    cli_installed = False

    if install_cli:
        resolved_bin = cli_binary or _resolve_cli_binary(settings)
        if resolved_bin is None:
            warnings.append("Не найден исполняемый бинарник codex-mgr внутри .venv — CLI-обёртка не создана.")
        else:
            cli_wrapper_path.parent.mkdir(parents=True, exist_ok=True)
            wrapper_script = (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"export CODEX_MGR_HOME=\"${{CODEX_MGR_HOME:-{shlex.quote(str(effective_home))}}}\"\n"
                f"exec {shlex.quote(str(resolved_bin))} \"$@\"\n"
            )
            tmp = cli_wrapper_path.with_name("codex-mgr.tmp")
            tmp.write_text(wrapper_script, encoding="utf-8")
            os.chmod(tmp, 0o755)
            os.replace(tmp, cli_wrapper_path)
            os.chmod(cli_wrapper_path, 0o755)
            cli_installed = True

    src_skill = find_skill_source(settings, skill_source)
    if src_skill is None:
        raise FileNotFoundError("Не найден исходный файл skill/SKILL.md для установки скилла.")

    chosen_targets: list[str]
    if targets is not None:
        chosen_targets = [t.strip().lower() for t in targets if t.strip()]
    else:
        chosen_targets = list(DEFAULT_TARGETS)
        # Auto-include Claude / Cursor if user already uses them on this machine
        for opt_target, parent_dir in (("claude", home / ".claude"), ("cursor", home / ".cursor")):
            if parent_dir.is_dir():
                chosen_targets.append(opt_target)

    installed_skills: dict[str, str] = {}
    for target in chosen_targets:
        tdir = _target_skill_dir(target, home)
        dest_file = tdir / "SKILL.md"
        # Preserve an existing symlink that already points straight to the exact skill source directory
        if tdir.is_symlink():
            try:
                if tdir.resolve() == src_skill.parent.resolve():
                    installed_skills[target] = str(dest_file)
                    continue
            except OSError:
                pass
            tdir.unlink()

        tdir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_skill, dest_file)
        os.chmod(dest_file, 0o644)
        installed_skills[target] = str(dest_file)

    in_path = _is_in_path(cli_wrapper_path.parent)
    if cli_installed and not in_path:
        warnings.append(
            "Добавьте ~/.local/bin в PATH (например: export PATH=\"$HOME/.local/bin:$PATH\" в ~/.zshrc), "
            "чтобы запускать `codex-mgr` из любого терминала."
        )

    return {
        "ok": True,
        "root_dir": str(settings.root_dir),
        "home_pointer": str(ptr),
        "cli_installed": cli_installed,
        "cli_path": str(cli_wrapper_path),
        "cli_in_path": in_path,
        "installed_skills": installed_skills,
        "warnings": warnings,
    }
