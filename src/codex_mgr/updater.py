from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

import httpx

from codex_mgr import __version__
from codex_mgr.config import Settings
from codex_mgr.db import utc_now_iso
from codex_mgr.installer import ALL_TARGETS, _target_skill_dir

DEFAULT_UPDATE_REPO = "DmitryShon/codex-manager"
ALLOWED_DOWNLOAD_PREFIXES = (
    "https://github.com/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
)

_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


class UpdateError(RuntimeError):
    """Raised when checking or applying an update fails."""


def get_update_repo(override: str | None = None) -> str:
    raw = (override or os.environ.get("CODEX_MGR_UPDATE_REPO") or DEFAULT_UPDATE_REPO).strip()
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", raw):
        raise UpdateError(f"Некорректный формат репозитория обновлений: {raw!r}")
    return raw


def parse_semver(version_str: str | None) -> tuple[int, int, int]:
    if not version_str:
        return (0, 0, 0)
    m = _SEMVER_RE.match(str(version_str))
    if not m:
        return (0, 0, 0)
    return (
        int(m.group(1) or 0),
        int(m.group(2) or 0),
        int(m.group(3) or 0),
    )


def is_newer_version(latest: str | None, current: str | None = __version__) -> bool:
    return parse_semver(latest) > parse_semver(current)


def _is_running_from_git_checkout(settings: Settings) -> bool:
    return (settings.root_dir / ".git").exists()


def check_for_updates(
    settings: Settings | None = None,
    *,
    repo: str | None = None,
    current_version: str = __version__,
    client: httpx.Client | None = None,
    target_app: Path = Path("/Applications/CodexManager.app"),
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Query GitHub Releases API for the latest release and compare with current_version."""
    resolved_repo = get_update_repo(repo)
    url = f"https://api.github.com/repos/{resolved_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"codex-mgr/{current_version}",
    }
    own_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=True)
    try:
        resp = http.get(url, headers=headers)
        if resp.status_code == 404:
            return {
                "ok": True,
                "repo": resolved_repo,
                "current_version": current_version,
                "latest_version": current_version,
                "update_available": False,
                "release_url": f"https://github.com/{resolved_repo}/releases",
                "published_at": None,
                "release_notes": "",
                "dmg_url": None,
                "dmg_name": None,
                "dmg_size": None,
                "app_installed": target_app.exists(),
                "is_dev_checkout": _is_running_from_git_checkout(settings) if settings else False,
                "can_self_update": False,
                "checked_at": utc_now_iso(),
                "error": None,
            }
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return {
            "ok": False,
            "repo": resolved_repo,
            "current_version": current_version,
            "latest_version": None,
            "update_available": False,
            "release_url": f"https://github.com/{resolved_repo}/releases",
            "published_at": None,
            "release_notes": "",
            "dmg_url": None,
            "dmg_name": None,
            "dmg_size": None,
            "app_installed": target_app.exists(),
            "is_dev_checkout": _is_running_from_git_checkout(settings) if settings else False,
            "can_self_update": False,
            "checked_at": utc_now_iso(),
            "error": f"Не удалось проверить обновления на GitHub: {type(exc).__name__}",
        }
    finally:
        if own_client:
            http.close()

    tag_name = str(data.get("tag_name") or "").strip()
    latest_version = tag_name.lstrip("vV") or current_version
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []

    dmg_asset: dict[str, Any] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        if name.lower().endswith(".dmg"):
            dmg_asset = asset
            if "codexmanager" in name.lower():
                break

    dmg_url = str(dmg_asset.get("browser_download_url") or "") if dmg_asset else None
    dmg_name = str(dmg_asset.get("name") or "") if dmg_asset else None
    dmg_size = int(dmg_asset["size"]) if (dmg_asset and dmg_asset.get("size") is not None) else None

    update_available = is_newer_version(latest_version, current_version)
    is_dev = _is_running_from_git_checkout(settings) if settings else False
    can_self_update = bool(sys.platform == "darwin" and dmg_url)

    return {
        "ok": True,
        "repo": resolved_repo,
        "current_version": current_version,
        "latest_version": latest_version,
        "tag_name": tag_name or f"v{latest_version}",
        "update_available": update_available,
        "release_url": str(data.get("html_url") or f"https://github.com/{resolved_repo}/releases"),
        "published_at": data.get("published_at"),
        "release_notes": str(data.get("body") or ""),
        "dmg_url": dmg_url,
        "dmg_name": dmg_name,
        "dmg_size": dmg_size,
        "app_installed": target_app.exists(),
        "is_dev_checkout": is_dev,
        "can_self_update": can_self_update,
        "checked_at": utc_now_iso(),
        "error": None,
    }


def _sync_skill_content_to_targets(
    skill_text: str,
    *,
    home_dir: Path | None = None,
    targets: tuple[str, ...] = ALL_TARGETS,
) -> tuple[dict[str, str], list[str]]:
    home = (home_dir or Path.home()).resolve()
    updated: dict[str, str] = {}
    skipped: list[str] = []

    for target in targets:
        tdir = _target_skill_dir(target, home)
        skill_file = tdir / "SKILL.md"
        # Update already-installed targets + always ensure antigravity & codex
        should_install = skill_file.is_file() or target in ("antigravity", "codex")
        if not should_install:
            continue
        if tdir.is_symlink():
            # Preserve live git repo symlinks so we don't dirty a dev checkout unexpectedly
            try:
                resolved_parent = tdir.resolve().parent
                if (resolved_parent / ".git").exists():
                    skipped.append(target)
                    continue
            except OSError:
                pass
        tdir.mkdir(parents=True, exist_ok=True)
        tmp = skill_file.with_name("SKILL.md.tmp")
        tmp.write_text(skill_text, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, skill_file)
        os.chmod(skill_file, 0o644)
        updated[target] = str(skill_file)

    return updated, skipped


def update_skill_from_github(
    settings: Settings,
    *,
    repo: str | None = None,
    branch: str = "main",
    client: httpx.Client | None = None,
    home_dir: Path | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Download the latest skill/SKILL.md directly from GitHub and sync to installed AI agents."""
    resolved_repo = get_update_repo(repo)
    raw_url = f"https://raw.githubusercontent.com/{resolved_repo}/{branch}/skill/SKILL.md"
    own_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=True)
    try:
        resp = http.get(raw_url, headers={"User-Agent": f"codex-mgr/{__version__}"})
        resp.raise_for_status()
        text = resp.text
    except Exception as exc:
        raise UpdateError(f"Не удалось скачать SKILL.md с GitHub: {type(exc).__name__}") from None
    finally:
        if own_client:
            http.close()

    if not text.lstrip().startswith("---") or "name: codex-manager" not in text[:400]:
        raise UpdateError("Скачанный файл не прошёл проверку формата SKILL.md")

    updated, skipped = _sync_skill_content_to_targets(text, home_dir=home_dir)
    # Also refresh runtime copy if running standalone
    runtime_skill = settings.root_dir / "runtime" / "app" / "skill" / "SKILL.md"
    if runtime_skill.is_file():
        runtime_skill.write_text(text, encoding="utf-8")

    return {
        "ok": True,
        "repo": resolved_repo,
        "branch": branch,
        "source_url": raw_url,
        "updated_skills": updated,
        "skipped_dev_symlinks": skipped,
        "message": (
            f"Скилл обновлён для: {', '.join(updated.keys())}"
            if updated
            else "Скилл подключён через dev-симлинк (обновляется через git pull)"
        ),
    }


def _validate_download_url(dmg_url: str) -> str:
    clean = str(dmg_url or "").strip()
    if not any(clean.startswith(prefix) for prefix in ALLOWED_DOWNLOAD_PREFIXES):
        raise UpdateError(f"Неразрешённый источник скачивания DMG: {clean!r}")
    return clean


def _install_app_bundle_atomic(src_app: Path, target_app: Path) -> None:
    """Atomically replace target_app with src_app, rolling back on failure."""
    if not (src_app / "Contents" / "MacOS" / "CodexManager").is_file():
        raise UpdateError("Внутри DMG не найден исполняемый файл CodexManager.app")

    target_app.parent.mkdir(parents=True, exist_ok=True)
    staged = target_app.with_name(f".{target_app.name}.new")
    backup = target_app.with_name(f".{target_app.name}.old")

    shutil.rmtree(staged, ignore_errors=True)
    shutil.rmtree(backup, ignore_errors=True)

    # Prefer macOS ditto to preserve resource forks, permissions and codesign metadata
    if shutil.which("ditto"):
        rc = subprocess.run(["ditto", str(src_app), str(staged)], capture_output=True, text=True)
        if rc.returncode != 0:
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError(f"Не удалось скопировать новую версию в {target_app.parent}: {rc.stderr.strip()}")
    else:
        shutil.copytree(src_app, staged, symlinks=True)

    had_existing = target_app.exists()
    try:
        if had_existing:
            os.replace(target_app, backup) if target_app.is_file() else target_app.rename(backup)
        staged.rename(target_app)
    except Exception as exc:
        # Roll back if swap failed
        if had_existing and backup.exists() and not target_app.exists():
            try:
                backup.rename(target_app)
            except Exception:
                pass
        shutil.rmtree(staged, ignore_errors=True)
        raise UpdateError(
            f"Нет прав на замену {target_app} ({exc}). Убедитесь, что папка /Applications доступна для записи."
        ) from None

    shutil.rmtree(backup, ignore_errors=True)

    # Clear quarantine attribute best-effort so Gatekeeper never blocks relaunch
    if shutil.which("xattr"):
        subprocess.run(
            ["xattr", "-dr", "com.apple.quarantine", str(target_app)],
            capture_output=True,
            check=False,
        )


def _build_relaunch_shell_cmd(
    target_app: Path,
    *,
    server_pid: int,
    delay_sec: float = 1.2,
) -> str:
    quoted_app = shlex.quote(str(target_app))
    # 1. Give HTTP/SSE response time to reach the UI before tearing down.
    # 2. Gracefully quit CodexManager.app, wait until its PIDs exit, then SIGKILL stragglers.
    # 3. Stop the old backend server_pid (and wait for exit) so the relaunched app never
    #    attaches to a stale backend instance still listening on 127.0.0.1:8787.
    # 4. Launch the newly installed app bundle fresh (`open -n -a`).
    return (
        f"sleep {delay_sec:.1f}; "
        f"osascript -e 'tell application \"CodexManager\" to quit' >/dev/null 2>&1 || true; "
        f"pkill -TERM -x CodexManager >/dev/null 2>&1 || true; "
        f"kill -TERM {int(server_pid)} >/dev/null 2>&1 || true; "
        f"i=0; while [ $i -lt 30 ]; do "
        f"  pgrep -x CodexManager >/dev/null 2>&1 || kill -0 {int(server_pid)} >/dev/null 2>&1 || break; "
        f"  sleep 0.2; i=$((i+1)); "
        f"done; "
        f"pkill -KILL -x CodexManager >/dev/null 2>&1 || true; "
        f"kill -KILL {int(server_pid)} >/dev/null 2>&1 || true; "
        f"sleep 0.4; "
        f"env -u CODEX_MGR_HOME -u CODEX_MGR_PROJECT_DIR -u CODEX_MGR_SKILL_SOURCE open -n -a {quoted_app}"
    )


def schedule_app_relaunch(target_app: Path = Path("/Applications/CodexManager.app"), delay_sec: float = 1.2) -> None:
    """Spawn a detached helper that cleanly closes the running GUI + backend and launches the updated .app."""
    if sys.platform != "darwin":
        return
    cmd = _build_relaunch_shell_cmd(target_app, server_pid=os.getpid(), delay_sec=delay_sec)
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CODEX_MGR_HOME", "CODEX_MGR_PROJECT_DIR", "CODEX_MGR_SKILL_SOURCE")
    }
    subprocess.Popen(
        ["/bin/sh", "-c", cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=clean_env,
        start_new_session=True,
    )


def apply_dmg_update(
    settings: Settings,
    *,
    repo: str | None = None,
    dmg_url: str | None = None,
    target_app: Path = Path("/Applications/CodexManager.app"),
    relaunch: bool = True,
    client: httpx.Client | None = None,
    home_dir: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Download latest CodexManager.dmg from GitHub Releases, replace /Applications/CodexManager.app, sync skills, and optionally relaunch."""
    if sys.platform != "darwin":
        raise UpdateError("Автообновление .dmg поддерживается только на macOS.")

    def _progress(pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(pct, msg)

    _progress(5, "Проверка последнего релиза на GitHub...")
    info = check_for_updates(settings, repo=repo, client=client, target_app=target_app)
    resolved_dmg_url = _validate_download_url(dmg_url or info.get("dmg_url") or "")
    target_version = info.get("latest_version") or "latest"

    work_dir = Path(tempfile.mkdtemp(prefix="codexmgr-update-"))
    dmg_file = work_dir / "CodexManager.dmg"
    mount_point = work_dir / "mnt"
    mount_point.mkdir(parents=True, exist_ok=True)
    mounted = False

    try:
        _progress(20, f"Скачивание CodexManager v{target_version}...")
        own_client = client is None
        http = client or httpx.Client(timeout=120.0, follow_redirects=True)
        try:
            with http.stream("GET", resolved_dmg_url, headers={"User-Agent": f"codex-mgr/{__version__}"}) as resp:
                resp.raise_for_status()
                with dmg_file.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
        finally:
            if own_client:
                http.close()

        if dmg_file.stat().st_size < 10_000:
            raise UpdateError("Скачанный DMG-файл повреждён или слишком мал.")

        _progress(55, "Монтирование образа CodexManager.dmg...")
        attach = subprocess.run(
            [
                "hdiutil",
                "attach",
                str(dmg_file),
                "-nobrowse",
                "-readonly",
                "-mountpoint",
                str(mount_point),
            ],
            capture_output=True,
            text=True,
        )
        if attach.returncode != 0:
            raise UpdateError(f"Не удалось смонтировать DMG: {attach.stderr.strip() or attach.stdout.strip()}")
        mounted = True

        src_app = mount_point / "CodexManager.app"
        if not src_app.is_dir():
            raise UpdateError("Внутри образа DMG не найдена папка CodexManager.app")

        _progress(75, f"Установка новой версии в {target_app}...")
        _install_app_bundle_atomic(src_app, target_app)

        # Sync bundled SKILL.md from the newly installed .app to agent directories
        updated_skills: dict[str, str] = {}
        bundled_skill = target_app / "Contents" / "Resources" / "app" / "skill" / "SKILL.md"
        if bundled_skill.is_file():
            _progress(90, "Обновление скилла AI-агентов...")
            updated_skills, _ = _sync_skill_content_to_targets(
                bundled_skill.read_text(encoding="utf-8"),
                home_dir=home_dir,
            )

        if relaunch:
            _progress(98, "Перезапуск CodexManager...")
            schedule_app_relaunch(target_app)

        return {
            "ok": True,
            "installed_version": target_version,
            "target_app": str(target_app),
            "updated_skills": updated_skills,
            "relaunch_scheduled": bool(relaunch),
            "message": (
                f"Установлена версия v{target_version} в {target_app}."
                + (" Приложение перезапустится через 2 секунды." if relaunch else "")
            ),
        }
    finally:
        if mounted:
            subprocess.run(
                ["hdiutil", "detach", str(mount_point), "-force"],
                capture_output=True,
                check=False,
            )
        shutil.rmtree(work_dir, ignore_errors=True)
