import json
import os
import platform
import re
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from bandori_core.app_info import APP_NAME, APP_REPOSITORY, APP_VERSION, MAIN_EXECUTABLE
from bandori_core.release_layout import EXECUTABLES, PRIVATE_ENTRIES, RETIRED_PROGRAMS
from bandori_core.process_utils import app_base_dir, hidden_subprocess_kwargs, log_swallowed


# A previous installation may still have its Python pet or Qt menu open.
_PROCESS_NAMES = (*EXECUTABLES, *RETIRED_PROGRAMS)
_PORTABLE_UPDATE_PROTECTED_FILES = (*PRIVATE_ENTRIES, "models")
_MANAGED_FILES_MANIFEST = ".bandoripet-managed-files"
_UPDATE_DISK_MARGIN_BYTES = 256 * 1024 * 1024


@dataclass
class UpdateInfo:
    channel: str
    current_version: str = APP_VERSION
    latest_version: str = ""
    update_available: bool = False
    can_update: bool = False
    action: str = ""
    summary: str = ""
    detail: str = ""
    release_url: str = ""
    download_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    asset_sha256: str = ""
    commits_behind: int = 0
    commits_ahead: int = 0


@dataclass
class UpdateResult:
    success: bool
    message: str
    requires_restart: bool = False
    exits_app: bool = False


def detect_update_channel() -> str:
    base_dir = app_base_dir()
    if not getattr(sys, "frozen", False):
        return "source" if _is_git_repo(base_dir) else "source_unmanaged"
    if sys.platform == "darwin":
        return "macos_app"
    if sys.platform.startswith("linux"):
        return "linux_portable"
    if sys.platform == "win32":
        install_type = _detect_windows_install_type(base_dir)
        if install_type:
            return install_type
    return "portable"


def check_for_updates() -> UpdateInfo:
    channel = detect_update_channel()
    if channel == "source":
        return _check_git_update(app_base_dir())
    if channel == "source_unmanaged":
        return UpdateInfo(
            channel=channel,
            summary="This source folder is not a Git repository.",
            detail="Download a fresh release package, or use git clone to enable one-click source updates.",
        )
    return _check_release_update(channel)


def apply_update(info: UpdateInfo) -> UpdateResult:
    if info.action == "git_pull":
        return _apply_git_update(app_base_dir())
    if info.action == "portable_zip":
        archive_path = _download_asset(
            info.download_url,
            info.asset_name,
            info.asset_size,
            info.asset_sha256,
        )
        _launch_portable_zip_updater(archive_path, _normalize_sha256(info.asset_sha256))
        return UpdateResult(
            True,
            "The updater has started. BandoriPet will close, copy the new files, and restart.",
            requires_restart=True,
            exits_app=True,
        )
    if info.action == "install_msi":
        installer_path = _download_asset(
            info.download_url,
            info.asset_name,
            info.asset_size,
            info.asset_sha256,
        )
        _launch_msi_updater(installer_path, _normalize_sha256(info.asset_sha256))
        return UpdateResult(
            True,
            "The installer has started. BandoriPet will close and reopen after installation.",
            requires_restart=True,
            exits_app=True,
        )
    if info.action == "install_inno":
        installer_path = _download_asset(
            info.download_url,
            info.asset_name,
            info.asset_size,
            info.asset_sha256,
        )
        _launch_inno_updater(installer_path, _normalize_sha256(info.asset_sha256))
        return UpdateResult(
            True,
            "The installer has started. BandoriPet will close and reopen after installation.",
            requires_restart=True,
            exits_app=True,
        )
    if info.action == "install_macos":
        package_path = _download_asset(
            info.download_url,
            info.asset_name,
            info.asset_size,
            info.asset_sha256,
        )
        _launch_macos_updater(package_path, _normalize_sha256(info.asset_sha256))
        return UpdateResult(
            True,
            "The macOS updater has started. BandoriPet will close, replace the app, and restart.",
            requires_restart=True,
            exits_app=True,
        )
    if info.action == "install_linux":
        archive_path = _download_asset(
            info.download_url,
            info.asset_name,
            info.asset_size,
            info.asset_sha256,
        )
        _launch_linux_zip_updater(archive_path, _normalize_sha256(info.asset_sha256))
        return UpdateResult(
            True,
            "The Linux updater has started. BandoriPet will close, replace the application files, and restart.",
            requires_restart=True,
            exits_app=True,
        )
    raise RuntimeError("No update action is available for this release.")


def _git_env() -> dict:
    env = os.environ.copy()
    # The update check runs in a hidden, console-less subprocess. Without these,
    # git can block forever waiting for credential or terminal input (for example
    # when the remote was switched to a private fork or cached credentials have
    # expired), which makes the version check hang until it times out instead of
    # failing fast with a useful message.
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GCM_INTERACTIVE", "Never")
    env.setdefault("GIT_ASKPASS", "")
    env.setdefault("SSH_ASKPASS", "")
    return env


def _run_git(args: list[str], cwd: Path, timeout: int = 60) -> str:
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Git was not found in PATH.")
    try:
        proc = subprocess.run(
            [git, *args],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_git_env(),
            **hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"git {args[0]} timed out after {timeout}s. "
            "Check your network connection or proxy settings."
        ) from exc
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "git command failed").strip()
        raise RuntimeError(message)
    return proc.stdout.strip()


def _is_git_repo(path: Path) -> bool:
    try:
        _run_git(["rev-parse", "--is-inside-work-tree"], path, timeout=10)
        return True
    except Exception:
        return False


def _ref_exists(cwd: Path, ref: str) -> bool:
    try:
        _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd, timeout=10)
        return True
    except Exception:
        return False


def _git_upstream(cwd: Path) -> str:
    try:
        upstream = _run_git(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            cwd,
            timeout=10,
        )
        # An upstream that tracks a local branch (no remote prefix) cannot tell us
        # whether the remote has new commits, so fall through to the remote refs.
        if upstream and "/" in upstream:
            return upstream
    except Exception as exc:
        log_swallowed("app_update.resolve_upstream", exc)

    branch = _run_git(["branch", "--show-current"], cwd, timeout=10)
    if branch and _ref_exists(cwd, f"origin/{branch}"):
        return f"origin/{branch}"

    try:
        head = _run_git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd, timeout=10)
        if head and _ref_exists(cwd, head):
            return head
    except Exception as exc:
        log_swallowed("app_update.resolve_origin_head", exc)

    raise RuntimeError(
        "No remote-tracking branch was found for this Git checkout. "
        "Set an upstream with: git branch --set-upstream-to=origin/<branch>"
    )


def _check_git_update(cwd: Path) -> UpdateInfo:
    upstream = _git_upstream(cwd)
    remote = upstream.split("/", 1)[0] if "/" in upstream else "origin"
    _run_git(["fetch", "--tags", "--prune", remote], cwd, timeout=120)

    counts = _run_git(["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], cwd, timeout=30)
    parts = counts.split()
    if len(parts) != 2:
        raise RuntimeError(f"Git returned an unexpected revision count: {counts!r}")
    commits_ahead, commits_behind = (int(part) for part in parts)
    current_commit = _run_git(["rev-parse", "--short", "HEAD"], cwd, timeout=10)
    latest_commit = _run_git(["rev-parse", "--short", upstream], cwd, timeout=10)
    dirty = bool(_run_git(["status", "--porcelain", "--untracked-files=no"], cwd, timeout=10))
    update_available = commits_behind > 0

    detail = ""
    can_update = update_available and not dirty and commits_ahead == 0
    if dirty and update_available:
        detail = "Tracked files have local changes. Commit, stash, or discard them before one-click update."
    elif commits_ahead and update_available:
        detail = (
            f"This checkout and {upstream} have diverged "
            f"({commits_ahead} local, {commits_behind} remote commit(s)). "
            "Resolve the branch manually before updating."
        )
    elif update_available:
        detail = f"{commits_behind} new commit(s) are available from {upstream}."
    elif commits_ahead:
        detail = f"This checkout is {commits_ahead} commit(s) ahead of {upstream}; no remote update is available."

    return UpdateInfo(
        channel="source",
        latest_version=f"{upstream}@{latest_commit}",
        update_available=update_available,
        can_update=can_update,
        action="git_pull" if can_update else "",
        summary=f"Current commit {current_commit}; latest {latest_commit}.",
        detail=detail,
        commits_behind=commits_behind,
        commits_ahead=commits_ahead,
    )


def _apply_git_update(cwd: Path) -> UpdateResult:
    upstream = _git_upstream(cwd)
    remote = upstream.split("/", 1)[0] if "/" in upstream else "origin"
    branch = upstream.split("/", 1)[1] if "/" in upstream else upstream
    old_commit = _run_git(["rev-parse", "HEAD"], cwd, timeout=10)
    dirty = bool(_run_git(["status", "--porcelain", "--untracked-files=no"], cwd, timeout=10))
    if dirty:
        raise RuntimeError(
            "Tracked files changed after the update check. Commit, stash, or discard them before updating."
        )
    _run_git(["pull", "--ff-only", remote, branch], cwd, timeout=180)
    new_commit = None
    try:
        new_commit = _run_git(["rev-parse", "HEAD"], cwd, timeout=10)

        requirements = cwd / "requirements.txt"
        requirements_changed = bool(
            old_commit != new_commit
            and _run_git(
                ["diff", "--name-only", old_commit, new_commit, "--", "requirements.txt"],
                cwd,
                timeout=30,
            )
        )
        if requirements.exists() and requirements_changed:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "-r",
                    str(requirements),
                ],
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=True,
                **hidden_subprocess_kwargs(),
            )
    except Exception as exc:
        try:
            if not new_commit or _run_git(["rev-parse", "HEAD"], cwd, timeout=10) != new_commit:
                raise RuntimeError("Checkout changed while dependencies were being installed")
            # A failed dependency install must not discard edits made during it.
            _run_git(["reset", "--keep", old_commit], cwd, timeout=60)
        except Exception as rollback_exc:
            raise RuntimeError(
                "The source update failed and the previous commit could not be restored. "
                f"Update error: {exc}; rollback error: {rollback_exc}"
            ) from exc
        raise RuntimeError(
            "The source update failed, so the code was restored to the previous commit. "
            "The Python environment may have been partially modified; reinstall the previous requirements if needed. "
            f"Original error: {exc}"
        ) from exc

    return UpdateResult(
        True,
        "Source checkout updated. Rebuild native applications and bindings before restarting BandoriPet.",
        requires_restart=True,
    )


def _check_release_update(channel: str) -> UpdateInfo:
    """Offline settings transport. The Rust owner shares release policy with this binding."""
    from bandori_core import _pet_update

    inputs = dict(channel=channel, platform=_platform_token(), arch=_current_arch(),
                  current=APP_VERSION, latest=_fetch_latest_release())

    def evaluate():
        return json.loads(_pet_update.release_plan(json.dumps(inputs, ensure_ascii=False)))

    plan = evaluate()
    if plan["fetch_recent"]:
        try:
            inputs["recent"] = _fetch_recent_releases()
        except (RuntimeError, OSError, ValueError) as exc:
            log_swallowed("app_update.list_releases", exc)
        else:
            plan = evaluate()
    url = plan["checksum_url"]
    if url:
        req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
        try:
            with _open_url(req, timeout=20, purpose="downloading the update checksum") as resp:
                content = resp.read(1024 * 1024 + 1)
        except (RuntimeError, OSError):
            # The plan already disables installation until a matching digest exists.
            return UpdateInfo(**plan["info"])
        if len(content) <= 1024 * 1024:
            inputs["checksum"] = content.decode("utf-8", errors="replace")
            plan = evaluate()
    return UpdateInfo(**plan["info"])


def _fetch_latest_release() -> dict:
    url = f"https://api.github.com/repos/{APP_REPOSITORY}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        },
        method="GET",
    )
    try:
        with _open_url(req, timeout=20, purpose="checking for updates") as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"No GitHub Release was found for {APP_REPOSITORY}.") from exc
        raise


def _fetch_recent_releases() -> list[dict]:
    url = f"https://api.github.com/repos/{APP_REPOSITORY}/releases?per_page=30"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        },
        method="GET",
    )
    with _open_url(req, timeout=20, purpose="checking platform update packages") as resp:
        releases = json.loads(resp.read().decode("utf-8"))
    if not isinstance(releases, list):
        raise RuntimeError("GitHub returned an unexpected release list.")
    return releases


def _select_release_asset(assets: list[dict], channel: str) -> dict | None:
    from bandori_core import _pet_update

    index = _pet_update.select_asset(json.dumps(assets), channel, _platform_token(), _current_arch())
    return assets[index] if index is not None else None


def _asset_action(asset_name: str, channel: str) -> str:
    from bandori_core import _pet_update

    return _pet_update.asset_action(asset_name, channel)


def _platform_token() -> str:
    if sys.platform == "win32":
        return "win"
    if sys.platform == "darwin":
        return "mac"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform.lower()


def _current_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"amd64", "x86_64", "x64"}:
        return "amd64"
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    if machine in {"x86", "i386", "i686"}:
        return "x86"
    return machine


def _direct_url_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    ).open


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(cafile=certifi.where())
    except Exception as exc:
        log_swallowed("app_update.load_certifi", exc)
    return context


def _open_url(req: urllib.request.Request, timeout: int, purpose: str):
    proxies = urllib.request.getproxies()
    proxy_url = proxies.get("https") or proxies.get("http")
    context = _ssl_context()
    attempts = [
        (
            "configured network path",
            lambda request, timeout: urllib.request.urlopen(
                request,
                timeout=timeout,
                context=context,
            ),
        )
    ]
    if proxy_url:
        attempts.append(("direct connection", _direct_url_opener()))

    failures: list[str] = []
    for label, opener in attempts:
        try:
            return opener(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            failures.append(f"{label}: {exc}")

    proxy_hint = f" The configured proxy is {proxy_url}." if proxy_url else ""
    detail = "; ".join(failures)
    raise RuntimeError(
        f"Network error while {purpose}.{proxy_hint} "
        f"Check that the proxy is running or disable the stale system proxy, then retry. {detail}"
    )


def _normalize_sha256(value: str) -> str:
    from bandori_core import _pet_update

    return _pet_update.normalize_sha256(str(value or ""))


def _parse_checksum_file(content: str, asset_name: str) -> str:
    from bandori_core import _pet_update

    return _pet_update.parse_checksum_file(content, asset_name)


def _update_workspace() -> Path:
    """Do not share update scripts between users of the same temporary directory."""
    parent = Path(tempfile.gettempdir())
    name = "BandoriPetUpdate"
    if os.name == "posix" and parent.stat().st_mode & 0o022:
        name += f"-{os.geteuid()}"
    directory = parent / name
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    redirected = os.name == "nt" and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISDIR(info.st_mode) or redirected:
        raise RuntimeError("Refusing a redirected updater workspace")
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise RuntimeError("Refusing an updater workspace writable by other accounts")
    return directory


def _write_new_helper(path: Path, body: str, *, encoding="utf-8") -> None:
    with path.open("x", encoding=encoding, newline="\n") as stream:
        stream.write(body)


def _script_checksum(value: str) -> str:
    # Only canonical hex returned by pet-update can be embedded into a shell
    # program. The detached installer rechecks the file after the owner exits.
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("Invalid release SHA-256")
    return value


def _download_asset(
    url: str,
    asset_name: str,
    expected_size: int = 0,
    expected_sha256: str = "",
) -> Path:
    if not url:
        raise RuntimeError("Release asset URL is empty.")
    expected_digest = _normalize_sha256(expected_sha256)
    if not expected_digest:
        raise RuntimeError("Release asset SHA-256 checksum is missing or invalid.")
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", asset_name or "BandoriPet-update")
    download_dir = _update_workspace()
    if expected_size > 0:
        _ensure_update_space(
            download_dir,
            expected_size + _UPDATE_DISK_MARGIN_BYTES,
            "downloading the update",
        )
    target = download_dir / safe_name
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    from bandori_core import _pet_update

    writer = _pet_update.Download(target, max(0, expected_size), expected_digest)
    try:
        with _open_url(req, timeout=30, purpose="downloading the update") as resp:
            while chunk := resp.read(1024 * 1024):
                writer.append(chunk)
        writer.finish()
    finally:
        writer.abort()
    return target


def _ps_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _path_size(path: Path) -> int:
    path = Path(path)
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def _ensure_update_space(path: Path, required_bytes: int, purpose: str) -> None:
    free_bytes = shutil.disk_usage(Path(path)).free
    if free_bytes < max(0, int(required_bytes)):
        raise RuntimeError(
            f"Insufficient disk space for {purpose}: "
            f"requires about {required_bytes / (1024 ** 2):.0f} MiB free, "
            f"but only {free_bytes / (1024 ** 2):.0f} MiB is available."
        )


def _portable_archive_layout(archive_path: Path) -> tuple[int, set[str]]:
    if archive_path.suffix.lower() == ".7z":
        import py7zr

        with py7zr.SevenZipFile(archive_path, "r") as archive:
            files = [
                (item.filename, item.uncompressed, getattr(item, "is_symlink", False))
                for item in archive.list()
            ]
    else:
        with zipfile.ZipFile(archive_path, "r") as archive:
            files = [
                (item.filename, item.file_size, stat.S_ISLNK(item.external_attr >> 16))
                for item in archive.infolist()
            ]
    parts = []
    for filename, _, is_symlink in files:
        normalized = filename.replace("\\", "/")
        path = PurePosixPath(normalized)
        if (
            is_symlink
            or not normalized
            or normalized.startswith("/")
            or re.match(r"^[A-Za-z]:", normalized)
            or ".." in path.parts
            or not path.parts
            or any(any(ord(c) < 32 for c in part) for part in path.parts)
            or any(":" in part or part.endswith((" ", ".")) for part in path.parts)
        ):
            raise RuntimeError(f"Unsafe path in portable update archive: {filename!r}")
        parts.append(path.parts)
    unpacked_size = sum(max(0, int(size or 0)) for _, size, _ in files)
    first_parts = {item[0] for item in parts if item}
    wrapper = next(iter(first_parts)) if len(first_parts) == 1 else ""
    names = {
        item[1] if wrapper and len(item) > 1 else item[0]
        for item in parts
        if item and (not wrapper or len(item) > 1)
    }
    names = {name for name in names if name.casefold() not in _PORTABLE_UPDATE_PROTECTED_FILES}
    return unpacked_size, names


def _installed_managed_names(target_dir: Path) -> set[str]:
    manifest = Path(target_dir) / _MANAGED_FILES_MANIFEST
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return set()
    protected = set(_PORTABLE_UPDATE_PROTECTED_FILES)
    return {
        name
        for raw_name in lines
        if (name := raw_name.strip())
        and name not in {".", ".."}
        and Path(name).name == name
        and ":" not in name
        and not name.endswith(".")
        and name.casefold() not in protected
    }


def _check_portable_update_space(archive_path: Path, target_dir: Path) -> None:
    unpacked_size, names = _portable_archive_layout(archive_path)
    names.update(_installed_managed_names(target_dir))
    backup_size = sum(_path_size(target_dir / name) for name in names)
    temp_required = backup_size + (2 * unpacked_size) + _UPDATE_DISK_MARGIN_BYTES
    temp_dir = Path(tempfile.gettempdir())
    _ensure_update_space(temp_dir, temp_required, "staging and backing up the portable update")

    if temp_dir.resolve().anchor.lower() != target_dir.resolve().anchor.lower():
        existing_size = sum(_path_size(target_dir / name) for name in names)
        target_required = max(0, unpacked_size - existing_size) + _UPDATE_DISK_MARGIN_BYTES
        _ensure_update_space(target_dir, target_required, "installing the portable update")


def _extract_portable_7z(archive_path: Path) -> Path:
    import py7zr

    stage = Path(tempfile.mkdtemp(prefix="BandoriPetUpdate-"))
    try:
        with py7zr.SevenZipFile(archive_path, "r") as archive:
            archive.extractall(path=stage)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return stage


def _check_macos_package_space(package_path: Path) -> None:
    if package_path.suffix.lower() != ".zip":
        return
    with zipfile.ZipFile(package_path, "r") as archive:
        unpacked_size = sum(
            max(0, int(item.file_size))
            for item in archive.infolist()
            if not item.is_dir()
        )
    _ensure_update_space(
        Path(tempfile.gettempdir()),
        unpacked_size + _UPDATE_DISK_MARGIN_BYTES,
        "extracting the macOS update",
    )


def _write_update_script(name: str, body: str) -> Path:
    script_dir = _update_workspace()
    script_path = script_dir / f"{name}-{uuid.uuid4().hex}.ps1"
    # Windows PowerShell 5 treats UTF-8 without a BOM as the system code page.
    _write_new_helper(script_path, body, encoding="utf-8-sig")
    return script_path


def _updater_environment() -> dict[str, str]:
    # A restarted app must not reuse the retired host's IPC name, PID,
    # component authority or settings transport. Preserve custom user storage.
    return {
        key: value for key, value in os.environ.items()
        if key.upper() == "BANDORI_PET_DATA_DIR"
        or (not key.upper().startswith(("BANDORI_", "PYTHON", "PYO3_", "QT_", "QML_", "VIRTUAL_ENV"))
            and not key.upper().endswith(("_TOKEN", "_SECRET", "_API_KEY", "_PASSWORD")))
    }


def _launch_powershell_script(script_path: Path) -> None:
    if sys.platform != "win32":
        raise RuntimeError("Automatic packaged updates are currently supported on Windows only.")
    directory = _update_workspace()
    if (directory.is_symlink() or script_path.is_symlink() or script_path.resolve(strict=True).parent != directory.resolve()
            or not re.fullmatch(r"apply-(?:portable|msi|inno)-[0-9a-f]{32}\.ps1", script_path.name)):
        raise RuntimeError("Unexpected updater script")
    options = hidden_subprocess_kwargs()
    if os.environ.get("BANDORI_RUNTIME_API") == "1" and os.environ.get("BANDORI_PET_MAIN_PID"):
        # Only an approved packaged update outlives the private settings job.
        # Other children continue to inherit its kill-on-close behavior.
        options["creationflags"] = options.get("creationflags", 0) | subprocess.CREATE_BREAKAWAY_FROM_JOB
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(script_path),
        ],
        cwd=str(directory),
        env=_updater_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )


# A bundled application may have no PowerShell module search path. Use the
# platform's .NET stream API, also available in Windows PowerShell 5.
_WINDOWS_FILE_VERIFIER = """
function Assert-BandoriReleaseChecksum([string]$FilePath, [string]$Expected) {
    $stream = [IO.File]::OpenRead($FilePath)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '')
        } finally {
            $sha.Dispose()
        }
    } finally {
        $stream.Dispose()
    }
    if ($actual -ine $Expected) { throw 'Update archive changed after download.' }
}
"""


def _launch_portable_zip_updater(archive_path: Path, digest: str) -> None:
    digest = _script_checksum(digest)
    target_dir = app_base_dir()
    _check_portable_update_space(archive_path, target_dir)
    prepared_stage = (
        _extract_portable_7z(archive_path)
        if archive_path.suffix.lower() == ".7z"
        else None
    )
    app_exe = target_dir / MAIN_EXECUTABLE
    process_names = ", ".join(_ps_quote(name) for name in _PROCESS_NAMES)
    protected_files = ", ".join(_ps_quote(name) for name in _PORTABLE_UPDATE_PROTECTED_FILES)
    log_path = archive_path.with_suffix(".update.log")
    stage_expression = (
        _ps_quote(prepared_stage)
        if prepared_stage
        else "Join-Path ([IO.Path]::GetTempPath()) ('BandoriPetUpdate-' + [guid]::NewGuid().ToString())"
    )
    # PowerShell 5 may inherit a PowerShell 7 Archive module that calls an
    # unavailable .NET overload. The two-argument method works on both.
    extract_command = "" if prepared_stage else (
        "Add-Type -AssemblyName System.IO.Compression.FileSystem\n"
        "    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $stage)"
    )
    script = f"""
$ErrorActionPreference = 'Stop'
$zip = {_ps_quote(archive_path)}
$target = {_ps_quote(target_dir)}
$app = {_ps_quote(app_exe)}
$log = {_ps_quote(log_path)}
$processNames = @({process_names})
$protectedFiles = @({protected_files})
$manifestName = {_ps_quote(_MANAGED_FILES_MANIFEST)}
$stage = {stage_expression}
$backup = Join-Path ([IO.Path]::GetTempPath()) ('BandoriPetBackup-' + [guid]::NewGuid().ToString())
$replacementStarted = $false
$processesStopped = $false
$updateNames = @()
{_WINDOWS_FILE_VERIFIER}
try {{
    Assert-BandoriReleaseChecksum $zip '{digest}'
    New-Item -ItemType Directory -Path $stage -Force | Out-Null
    New-Item -ItemType Directory -Path $backup -Force | Out-Null
    {extract_command}
    $source = $stage
    $children = @(Get-ChildItem -LiteralPath $stage -Force)
    if ($children.Count -eq 1 -and $children[0].PSIsContainer) {{
        $source = $children[0].FullName
    }}
    if (-not (Test-Path -LiteralPath (Join-Path $source {_ps_quote(MAIN_EXECUTABLE)}) -PathType Leaf)) {{
        throw 'BandoriPet executable was not found in the portable update archive.'
    }}
    $updateItems = @(Get-ChildItem -LiteralPath $source -Force |
        Where-Object {{ -not ($protectedFiles -contains $_.Name) }})
    foreach ($item in $updateItems) {{
        $updateNames += $item.Name
        $existing = Join-Path $target $item.Name
        if (Test-Path -LiteralPath $existing) {{
            Copy-Item -LiteralPath $existing -Destination $backup -Recurse -Force
        }}
    }}
    $obsoleteNames = @()
    $newManifest = Join-Path $source $manifestName
    $oldManifest = Join-Path $target $manifestName
    if ((Test-Path -LiteralPath $newManifest -PathType Leaf) -and
        (Test-Path -LiteralPath $oldManifest -PathType Leaf)) {{
        $newManaged = @(Get-Content -LiteralPath $newManifest -Encoding utf8 |
            Where-Object {{ $_ -and ([IO.Path]::GetFileName($_) -eq $_) }})
        $oldManaged = @(Get-Content -LiteralPath $oldManifest -Encoding utf8 |
            Where-Object {{
                $_ -and ($_ -notmatch '[:. ]$|:') -and ([IO.Path]::GetFileName($_) -eq $_) -and
                (-not ($protectedFiles -contains $_))
            }})
        $obsoleteNames = @($oldManaged | Where-Object {{ $newManaged -notcontains $_ }})
        foreach ($name in $obsoleteNames) {{
            $updateNames += $name
            $existing = Join-Path $target $name
            if (Test-Path -LiteralPath $existing) {{
                Copy-Item -LiteralPath $existing -Destination $backup -Recurse -Force
            }}
        }}
    }}
    Start-Sleep -Seconds 1
    $targetPrefix = $target.TrimEnd([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    # Stop the Rust supervisor first so it cannot restart a retired child.
    Get-Process -ErrorAction SilentlyContinue |
        Where-Object {{
            $processNames -contains $_.ProcessName -and $_.Path -and
            $_.Path.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)
        }} |
        Sort-Object {{ $_.ProcessName -ne {_ps_quote(APP_NAME)} }} |
        Stop-Process -Force -ErrorAction SilentlyContinue
    $processesStopped = $true
    Start-Sleep -Seconds 2
    $replacementStarted = $true
    foreach ($name in $obsoleteNames) {{
        $existing = Join-Path $target $name
        if (Test-Path -LiteralPath $existing) {{
            Remove-Item -LiteralPath $existing -Recurse -Force
        }}
    }}
    foreach ($item in $updateItems) {{
        $existing = Join-Path $target $item.Name
        if (Test-Path -LiteralPath $existing) {{
            Remove-Item -LiteralPath $existing -Recurse -Force
        }}
        Copy-Item -LiteralPath $item.FullName -Destination $target -Recurse -Force
    }}
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    if ($processesStopped -and (Test-Path -LiteralPath $app)) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
}} catch {{
    $message = "BandoriPet update failed: $($_.Exception.Message)"
    $message | Out-File -LiteralPath $log -Append -Encoding utf8
    $rollbackFailed = $false
    if ($replacementStarted) {{
        foreach ($name in $updateNames) {{
            $current = Join-Path $target $name
            $saved = Join-Path $backup $name
            if (Test-Path -LiteralPath $current) {{
                Remove-Item -LiteralPath $current -Recurse -Force -ErrorAction SilentlyContinue
            }}
            if (Test-Path -LiteralPath $saved) {{
                try {{
                    Copy-Item -LiteralPath $saved -Destination $target -Recurse -Force
                }} catch {{
                    $rollbackFailed = $true
                    "Rollback failed for $name`: $($_.Exception.Message)" |
                        Out-File -LiteralPath $log -Append -Encoding utf8
                }}
            }}
        }}
    }}
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    if ($rollbackFailed) {{
        $message += "`nAutomatic rollback was incomplete. Backup retained at: $backup"
        $message | Out-File -LiteralPath $log -Append -Encoding utf8
    }} else {{
        Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
    }}
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($message, 'BandoriPet Update', 'OK', 'Error') | Out-Null
    if ($processesStopped -and (-not $rollbackFailed) -and (Test-Path -LiteralPath $app)) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
}}
"""
    try:
        _launch_powershell_script(_write_update_script("apply-portable", script))
    except Exception:
        if prepared_stage:
            shutil.rmtree(prepared_stage, ignore_errors=True)
        raise


def _launch_linux_zip_updater(archive_path: Path, digest: str) -> None:
    if not sys.platform.startswith("linux"):
        raise RuntimeError("The Linux updater can only run on Linux.")
    target_dir = app_base_dir()
    _check_portable_update_space(archive_path, target_dir)
    script_dir = _update_workspace()
    token = uuid.uuid4().hex
    script_path = script_dir / f"apply-linux-{token}.sh"
    log_path = script_dir / f"apply-linux-{token}.log"
    app_exe = target_dir / Path(MAIN_EXECUTABLE).stem
    process_names = " ".join(shlex.quote(Path(name).stem) for name in _PROCESS_NAMES)
    executable_names = " ".join(shlex.quote(name) for name in EXECUTABLES)
    protected_names = "|".join(shlex.quote(name) for name in _PORTABLE_UPDATE_PROTECTED_FILES)
    script = f"""#!/usr/bin/env bash
set -Eeuo pipefail
archive={shlex.quote(str(archive_path))}
target={shlex.quote(str(target_dir))}
app={shlex.quote(str(app_exe))}
log={shlex.quote(str(log_path))}
stage="$(mktemp -d "${{TMPDIR:-/tmp}}/BandoriPetUpdate.XXXXXX")"
backup="$(mktemp -d "${{TMPDIR:-/tmp}}/BandoriPetBackup.XXXXXX")"
success=0
processes_stopped=0
replacement_started=0
rollback_failed=0
declare -a update_names=()
declare -a obsolete_names=()

log_error() {{
    printf '%s\n' "$*" >>"$log"
}}

restart_app() {{
    [[ -x "$app" ]] || return 1
    nohup "$app" >/dev/null 2>&1 &
}}

cleanup() {{
    local status=$?
    trap - EXIT
    if [[ "$success" -eq 1 ]]; then
        rm -rf -- "$stage" "$backup"
        exit 0
    fi
    log_error "BandoriPet update failed with status $status."
    if [[ "$replacement_started" -eq 1 ]]; then
        local name current saved
        for name in "${{update_names[@]}}"; do
            current="$target/$name"
            saved="$backup/$name"
            rm -rf -- "$current" || true
            if [[ -e "$saved" ]]; then
                if ! cp -a -- "$saved" "$target/"; then
                    rollback_failed=1
                    log_error "Rollback failed for $name."
                fi
            fi
        done
    fi
    rm -rf -- "$stage"
    if [[ "$rollback_failed" -eq 0 ]]; then
        rm -rf -- "$backup"
    else
        log_error "Automatic rollback was incomplete. Backup retained at: $backup"
    fi
    if [[ "$processes_stopped" -eq 1 && "$rollback_failed" -eq 0 && -x "$app" ]]; then
        restart_app
    fi
    exit "$status"
}}
trap cleanup EXIT

checksum="$(sha256sum < "$archive")"
if [[ "${{checksum%% *}}" != "{_script_checksum(digest)}" ]]; then
    log_error "Update archive changed after download."
    exit 2
fi
if command -v unzip >/dev/null 2>&1; then
    unzip -q "$archive" -d "$stage"
elif command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xf "$archive" -C "$stage"
else
    log_error "Neither unzip nor bsdtar is available."
    exit 2
fi

source_dir="$stage"
mapfile -d '' top_entries < <(find "$stage" -mindepth 1 -maxdepth 1 -print0)
if [[ "${{#top_entries[@]}}" -eq 1 && -d "${{top_entries[0]}}" ]]; then
    source_dir="${{top_entries[0]}}"
fi
mapfile -d '' update_items < <(find "$source_dir" -mindepth 1 -maxdepth 1 -print0)
if [[ "${{#update_items[@]}}" -eq 0 ]]; then
    log_error "The Linux update archive is empty."
    exit 3
fi
if [[ ! -f "$source_dir/BandoriPet" ]]; then
    log_error "BandoriPet executable was not found in the Linux update archive."
    exit 4
fi

for item in "${{update_items[@]}}"; do
    name="$(basename "$item")"
    case "$name" in
        {protected_names}) continue ;;
    esac
    update_names+=("$name")
    existing="$target/$name"
    if [[ -e "$existing" ]]; then
        cp -a -- "$existing" "$backup/"
    fi
done

new_manifest="$source_dir/{_MANAGED_FILES_MANIFEST}"
old_manifest="$target/{_MANAGED_FILES_MANIFEST}"
if [[ -f "$new_manifest" && -f "$old_manifest" ]]; then
    mapfile -t new_managed < "$new_manifest"
    while IFS= read -r name || [[ -n "$name" ]]; do
        [[ -n "$name" && "$name" != "." && "$name" != ".." && "$name" != */* ]] || continue
        case "$name" in
            {protected_names}) continue ;;
        esac
        found=0
        for new_name in "${{new_managed[@]}}"; do
            if [[ "$new_name" == "$name" ]]; then
                found=1
                break
            fi
        done
        [[ "$found" -eq 0 ]] || continue
        obsolete_names+=("$name")
        update_names+=("$name")
        existing="$target/$name"
        if [[ -e "$existing" ]]; then
            cp -a -- "$existing" "$backup/"
        fi
    done < "$old_manifest"
fi

sleep 2
# Linux process names truncate at 15 bytes. Check the full filename and install path too.
for process_name in {process_names}; do
    while IFS= read -r pid; do
        [[ -n "$pid" ]] || continue
        executable="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
        [[ "${{executable##*/}}" == "$process_name" ]] || continue
        case "$executable" in
            "$target"/*) kill "$pid" >/dev/null 2>&1 || true ;;
        esac
    done < <(pgrep -x "${{process_name:0:15}}" 2>/dev/null || true)
done
processes_stopped=1
sleep 1
replacement_started=1

for name in "${{obsolete_names[@]}}"; do
    rm -rf -- "$target/$name"
done

for item in "${{update_items[@]}}"; do
    name="$(basename "$item")"
    case "$name" in
        {protected_names}) continue ;;
    esac
    rm -rf -- "$target/$name"
    cp -a -- "$item" "$target/"
done

for executable in {executable_names}; do
    [[ -f "$target/$executable" ]] && chmod +x "$target/$executable"
done
restart_app
success=1
"""
    _write_new_helper(script_path, script)
    script_path.chmod(0o700)
    subprocess.Popen(
        ["/bin/bash", str(script_path)],
        cwd=str(script_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_updater_environment(),
        start_new_session=True,
    )


def _launch_msi_updater(installer_path: Path, digest: str) -> None:
    target_dir = app_base_dir()
    app_exe = target_dir / MAIN_EXECUTABLE
    process_names = ", ".join(_ps_quote(name) for name in _PROCESS_NAMES)
    log_path = installer_path.with_suffix(".install.log")
    args = f'/i "{installer_path}" /passive /norestart /L*v "{log_path}"'
    script = f"""
$ErrorActionPreference = 'Stop'
$installer = {_ps_quote(installer_path)}
$target = {_ps_quote(target_dir)}
$app = {_ps_quote(app_exe)}
$log = {_ps_quote(log_path)}
$processNames = @({process_names})
{_WINDOWS_FILE_VERIFIER}
try {{
    Start-Sleep -Seconds 1
    Assert-BandoriReleaseChecksum $installer '{_script_checksum(digest)}'
    $targetPrefix = $target.TrimEnd([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    Get-Process -ErrorAction SilentlyContinue |
        Where-Object {{
            $processNames -contains $_.ProcessName -and $_.Path -and
            $_.Path.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)
        }} |
        Sort-Object {{ $_.ProcessName -ne {_ps_quote(APP_NAME)} }} |
        Stop-Process -Force -ErrorAction SilentlyContinue
    $installerProcess = Start-Process -FilePath 'msiexec.exe' -ArgumentList {_ps_quote(args)} -Verb RunAs -Wait -PassThru
    if (@(0, 1641, 3010) -notcontains $installerProcess.ExitCode) {{
        throw "MSI installer exited with code $($installerProcess.ExitCode)."
    }}
    if (Test-Path -LiteralPath $app) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
}} catch {{
    $message = "BandoriPet update failed: $($_.Exception.Message)`nInstaller log: $log"
    $message | Out-File -LiteralPath $log -Append -Encoding utf8
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($message, 'BandoriPet Update', 'OK', 'Error') | Out-Null
    if (Test-Path -LiteralPath $app) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
}}
"""
    _launch_powershell_script(_write_update_script("apply-msi", script))


def _launch_inno_updater(installer_path: Path, digest: str) -> None:
    target_dir = app_base_dir()
    app_exe = target_dir / MAIN_EXECUTABLE
    process_names = ", ".join(_ps_quote(name) for name in _PROCESS_NAMES)
    log_path = installer_path.with_suffix(".install.log")
    args = f'/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{log_path}"'
    script = f"""
$ErrorActionPreference = 'Stop'
$installer = {_ps_quote(installer_path)}
$target = {_ps_quote(target_dir)}
$app = {_ps_quote(app_exe)}
$log = {_ps_quote(log_path)}
$processNames = @({process_names})
{_WINDOWS_FILE_VERIFIER}
try {{
    Start-Sleep -Seconds 1
    Assert-BandoriReleaseChecksum $installer '{_script_checksum(digest)}'
    $targetPrefix = $target.TrimEnd([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    Get-Process -ErrorAction SilentlyContinue |
        Where-Object {{
            $processNames -contains $_.ProcessName -and $_.Path -and
            $_.Path.StartsWith($targetPrefix, [StringComparison]::OrdinalIgnoreCase)
        }} |
        Sort-Object {{ $_.ProcessName -ne {_ps_quote(APP_NAME)} }} |
        Stop-Process -Force -ErrorAction SilentlyContinue
    $startArgs = @{{
        FilePath = $installer
        ArgumentList = {_ps_quote(args)}
        Wait = $true
        PassThru = $true
    }}
    if ($target.StartsWith($env:ProgramFiles, [StringComparison]::OrdinalIgnoreCase)) {{
        $startArgs.Verb = 'RunAs'
    }}
    $installerProcess = Start-Process @startArgs
    if (@(0, 1641, 3010) -notcontains $installerProcess.ExitCode) {{
        throw "EXE installer exited with code $($installerProcess.ExitCode)."
    }}
    if (Test-Path -LiteralPath $app) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
}} catch {{
    $message = "BandoriPet update failed: $($_.Exception.Message)`nInstaller log: $log"
    $message | Out-File -LiteralPath $log -Append -Encoding utf8
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($message, 'BandoriPet Update', 'OK', 'Error') | Out-Null
    if (Test-Path -LiteralPath $app) {{
        Start-Process -FilePath $app -WorkingDirectory $target
    }}
}}
"""
    _launch_powershell_script(_write_update_script("apply-inno", script))


def _mac_app_bundle() -> Path:
    executable = Path(sys.executable).resolve()
    for candidate in (executable, *executable.parents):
        if candidate.suffix.lower() == ".app":
            return candidate
    raise RuntimeError("BandoriPet is not running from a macOS .app bundle.")


# The packaged app normally keeps data in ~/Library/Application Support.
# Older builds could write into Contents/MacOS or its Resources links. A
# failed copy, signature check or rename must leave the originals untouched.
_MACOS_LEGACY_DATA = r'''stage_user_data() {
    local source_root="$1" destination_root="$2"
    local layout folder item name destination size
    if [[ -n "${ZSH_VERSION:-}" ]]; then
        setopt local_options null_glob
    fi
    if [[ -n "$destination_root" ]]; then
        [[ ! -L "$destination_root/Contents" && ! -L "$destination_root/Contents/MacOS" \
           && ! -L "$destination_root/Contents/Resources" ]] || return 1
    fi
    for layout in MacOS Resources; do
        folder="$source_root/Contents/$layout"
        [[ ! -L "$source_root/Contents" && ! -L "$folder" ]] || return 1
        [[ -d "$folder" ]] || continue
        for item in "$folder"/config.json* "$folder"/data.db* "$folder"/models \
                    "$folder"/revue_starlight_models "$folder"/chat_attachments \
                    "$folder"/plugins "$folder"/plugin_data "$folder"/.runtime "$folder"/*.log; do
            [[ -e "$item" || -L "$item" ]] || continue
            name="${item##*/}"
            if [[ -L "$item" ]]; then
                if [[ "$layout/$name" == MacOS/models && "$(/usr/bin/readlink "$item")" == ../Resources/models ]]; then
                    [[ -d "$source_root/Contents/Resources/models" ]] || return 1
                    continue
                fi
                echo "Refusing to follow a link in legacy data." >&2
                return 1
            fi
            if [[ -z "$destination_root" ]]; then
                size="$(/usr/bin/du -sk "$item" | /usr/bin/awk '{print $1}')" || return 1
                required_kb=$((required_kb + size))
                continue
            fi
            destination="$destination_root/Contents/$layout/$name"
            if [[ -L "$destination" && "$layout/$name" == MacOS/models \
                  && "$(/usr/bin/readlink "$destination")" == ../Resources/models ]]; then
                destination="$destination_root/Contents/Resources/models"
            fi
            [[ ! -L "$destination" ]] || return 1
            if [[ -e "$destination" ]]; then
                # Only the empty placeholder for user models may already exist.
                [[ "$name" == models && -d "$destination" && -d "$item" ]] || return 1
                [[ -z "$(/bin/ls -A "$item")" ]] && continue
                [[ -z "$(/bin/ls -A "$destination")" ]] || return 1
                /bin/cp -pRP "$item/." "$destination/" || return 1
            else
                /bin/cp -pRP "$item" "$destination" || return 1
            fi
        done
    done
    return 0
}
'''


def _launch_macos_updater(package_path: Path, digest: str) -> None:
    if sys.platform != "darwin":
        raise RuntimeError("The macOS updater can only run on macOS.")

    _check_macos_package_space(package_path)
    target_app = _mac_app_bundle()
    script_dir = _update_workspace()
    token = uuid.uuid4().hex
    helper_path = script_dir / f"apply-macos-helper-{token}.sh"
    launcher_path = script_dir / f"apply-macos-{token}.sh"
    log_path = script_dir / f"apply-macos-{token}.log"
    process_names = " ".join(shlex.quote(name) for name in _PROCESS_NAMES)

    helper = f"""#!/bin/zsh
set -euo pipefail
package={shlex.quote(str(package_path))}
target={shlex.quote(str(target_app))}
work_dir="$(mktemp -d "${{TMPDIR:-/tmp}}/BandoriPetUpdate.XXXXXX")"
mount_dir=""
workspace="$(/usr/bin/mktemp -d "${{target}}.update-stage-XXXXXXXX")"
stage="$workspace/{APP_NAME}.app"
backup="$workspace/previous.app"
success=0
placed=0
target_existed=0
[[ -d "$target" ]] && target_existed=1

{_MACOS_LEGACY_DATA}

cleanup() {{
    local rc=$?
    trap - EXIT
    if [[ -n "$mount_dir" ]]; then
        /usr/bin/hdiutil detach "$mount_dir" -quiet >/dev/null 2>&1 || true
    fi
    /bin/rm -rf "$work_dir"
    if [[ "$success" -ne 1 ]]; then
        if [[ "$placed" -eq 1 && ( -d "$backup" || "$target_existed" -ne 1 ) ]]; then
            /bin/mv "$target" "$workspace/failed.app" || exit 1
        fi
        if [[ -d "$backup" ]]; then
            /bin/mv "$backup" "$target" || exit 1
        fi
    fi
    /bin/rm -rf "$workspace"
    return "$rc"
}}
trap cleanup EXIT

checksum="$(/usr/bin/shasum -a 256 < "$package")"
[[ "${{checksum%% *}}" == "{_script_checksum(digest)}" ]] || exit 2
case "$package" in
    *.dmg)
        mount_dir="$work_dir/mount"
        /bin/mkdir -p "$mount_dir"
        /usr/bin/hdiutil attach "$package" -nobrowse -readonly -mountpoint "$mount_dir" -quiet
        source_root="$mount_dir"
        ;;
    *.zip)
        source_root="$work_dir/archive"
        /bin/mkdir -p "$source_root"
        /usr/bin/ditto -x -k "$package" "$source_root"
        ;;
    *)
        echo "Unsupported macOS update package: $package" >&2
        exit 2
        ;;
esac

source_app="$(/usr/bin/find "$source_root" -maxdepth 3 -type d -name '{APP_NAME}.app' -print -quit)"
if [[ -z "$source_app" ]]; then
    echo "{APP_NAME}.app was not found in the update package." >&2
    exit 3
fi

[[ ! -L "$target" && ! -L "$source_app/Contents" && ! -L "$source_app/Contents/MacOS" \\
   && ! -L "$source_app/Contents/Resources" && ! -L "$source_app/Contents/Info.plist" ]] || exit 3
[[ -x "$source_app/Contents/MacOS/{APP_NAME}" && ! -L "$source_app/Contents/MacOS/{APP_NAME}" ]] || exit 3
[[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$source_app/Contents/Info.plist")" == com.bandori.pet.rev ]] || exit 3
[[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$source_app/Contents/Info.plist")" == {APP_NAME} ]] || exit 3
/usr/bin/codesign --verify --deep --strict "$source_app"
required_kb=$(( $(/usr/bin/du -sk "$source_app" | /usr/bin/awk '{{print $1}}') + 262144 ))
stage_user_data "$target" ""
available_kb=$(/bin/df -Pk "${{target:h}}" | /usr/bin/awk 'NR == 2 {{print $4}}')
if [[ -z "$available_kb" || "$available_kb" -lt "$required_kb" ]]; then
    echo "Insufficient disk space to stage the macOS update: need $required_kb KiB, available ${{available_kb:-unknown}} KiB." >&2
    exit 4
fi

for process_name in {process_names}; do
    while IFS= read -r pid; do
        [[ -n "$pid" ]] || continue
        executable="$(/bin/ps -p "$pid" -o comm= 2>/dev/null || true)"
        case "$executable" in
            "$target"/Contents/MacOS/*) /bin/kill "$pid" >/dev/null 2>&1 || true ;;
        esac
    done < <(/usr/bin/pgrep -x "$process_name" 2>/dev/null || true)
done
/bin/sleep 2

/usr/bin/ditto "$source_app" "$stage"
/usr/bin/xattr -dr com.apple.quarantine "$stage" >/dev/null 2>&1 || true
stage_user_data "$target" "$stage"
/usr/bin/codesign --force --deep --sign - "$stage"
/usr/bin/codesign --verify --deep --strict "$stage"
if [[ -d "$target" ]]; then
    /bin/mv "$target" "$backup"
fi
/bin/mv "$stage" "$target"
placed=1
/usr/bin/codesign --verify --deep --strict "$target"
success=1
"""
    launcher = f"""#!/bin/zsh
helper={shlex.quote(str(helper_path))}
target={shlex.quote(str(target_app))}
log={shlex.quote(str(log_path))}
/bin/sleep 2

if [[ -w "$target" && -w "${{target:h}}" ]]; then
    /bin/zsh "$helper" >>"$log" 2>&1
    status=$?
else
    /usr/bin/osascript - "$helper" "$log" <<'APPLESCRIPT'
on run argv
    set helperPath to item 1 of argv
    set logPath to item 2 of argv
    do shell script "/bin/zsh " & quoted form of helperPath & " >> " & quoted form of logPath & " 2>&1" with administrator privileges
end run
APPLESCRIPT
    status=$?
fi

if [[ "$status" -eq 0 ]]; then
    /usr/bin/open "$target"
else
    /usr/bin/osascript -e 'display alert "BandoriPet update failed" message "The app was restored. See the updater log for details: {str(log_path).replace(chr(34), '')}" as critical'
fi
"""
    _write_new_helper(helper_path, helper)
    _write_new_helper(launcher_path, launcher)
    helper_path.chmod(0o700)
    launcher_path.chmod(0o700)
    subprocess.Popen(
        ["/bin/zsh", str(launcher_path)],
        cwd=str(script_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_updater_environment(),
        start_new_session=True,
    )


def _detect_windows_install_type(base_dir: Path) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except Exception:
        return ""

    base = str(base_dir.resolve()).lower()
    marker_type = _registry_marker_install_type(winreg, base)
    if marker_type:
        return marker_type

    uninstall_paths = (
        r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    hives = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    for hive in hives:
        for root_path in uninstall_paths:
            try:
                with winreg.OpenKey(hive, root_path) as root:
                    subkey_count = winreg.QueryInfoKey(root)[0]
                    for index in range(subkey_count):
                        try:
                            subkey_name = winreg.EnumKey(root, index)
                            with winreg.OpenKey(root, subkey_name) as subkey:
                                display_name = _reg_value(winreg, subkey, "DisplayName")
                                if display_name and APP_NAME.lower() not in display_name.lower():
                                    continue
                                install_location = _reg_value(winreg, subkey, "InstallLocation")
                                display_icon = _reg_value(winreg, subkey, "DisplayIcon")
                                inno_app_path = _reg_value(winreg, subkey, "Inno Setup: App Path")
                                if not (
                                    _path_matches_base(install_location, base)
                                    or _path_matches_base(display_icon, base)
                                    or _path_matches_base(inno_app_path, base)
                                ):
                                    continue
                                return _registry_entry_install_type(winreg, subkey, subkey_name)
                        except OSError:
                            continue
            except OSError:
                continue
    return ""


def _registry_marker_install_type(winreg, base: str) -> str:
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"Software\{APP_NAME}") as key:
                install_dir = _reg_value(winreg, key, "InstallDir")
                if not install_dir or not _path_matches_base(install_dir, base):
                    continue
                install_type = _normalize_install_type(_reg_value(winreg, key, "InstallerType"))
                if install_type:
                    return install_type
        except OSError:
            continue
    return ""


def _registry_entry_install_type(winreg, subkey, subkey_name: str) -> str:
    install_type = _normalize_install_type(_reg_value(winreg, subkey, "InstallerType"))
    if install_type:
        return install_type

    uninstall = _reg_value(winreg, subkey, "UninstallString").lower()
    quiet_uninstall = _reg_value(winreg, subkey, "QuietUninstallString").lower()
    windows_installer = _reg_value(winreg, subkey, "WindowsInstaller")
    if windows_installer == "1" or "msiexec" in uninstall or "msiexec" in quiet_uninstall:
        return "msi"

    if _reg_value(winreg, subkey, "Inno Setup: App Path"):
        return "inno"
    if "unins" in uninstall and ".exe" in uninstall:
        return "inno"
    if re.fullmatch(r"\{[0-9a-fA-F-]{36}\}", subkey_name):
        return "msi"
    return "inno"


def _normalize_install_type(value: str) -> str:
    lower = (value or "").strip().lower()
    if lower in {"inno", "inno_setup", "inno setup", "exe"}:
        return "inno"
    if lower == "msi":
        return "msi"
    return ""


def _reg_value(winreg, key, name: str) -> str:
    try:
        value, _kind = winreg.QueryValueEx(key, name)
        return str(value or "")
    except OSError:
        return ""


def _path_matches_base(value: str, base: str) -> bool:
    if not value:
        return False
    match = re.search(r'"([^"]+)"', value)
    candidate = match.group(1) if match else value.split(",", 1)[0].strip()
    try:
        candidate_path = Path(candidate).resolve()
    except OSError:
        return False
    candidate_text = str(candidate_path).lower()
    return candidate_text == base or candidate_text.startswith(base + os.sep)
