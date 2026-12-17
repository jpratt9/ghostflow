"""Keep clip_fixer's stealth Chrome open on a gflow profile for gflow to attach to.

gflow's own environment doesn't carry clip_fixer's requirements, so gflow starts this file,
detached, under the Python that does (GFLOW_CLI_STEALTH_PYTHON, python3 by default), with
clip_fixer at GFLOW_CLI_CLIP_FIXER (~/dev/clip_fixer by default):

    python3 stealth_launcher.py <profile_dir> --state <file> [--idle <s>] [--visible]
        [--proxy-server <url>]

Once Chrome is up it writes <file>: {"launcher_pid", "browser_pid", "cdp", "page_cdp",
"visible", "proxy"}. page_cdp holds the CDP commands clip_fixer's stealth setup sends to its
first tab (the stealth JS, the visibility and screenX/Y patches), for gflow to send to every
tab it opens. Each gflow process using the browser keeps a file named for its pid in
<file>.users: Chrome stays open while one of them is alive and quits once none has been for
--idle seconds (0: as soon as the last one leaves), when Chrome itself exits, or on SIGTERM.
This file must not import gflow_cli: it runs outside gflow's environment.
"""

# pyright: basic
# Basic, not strict: this runs under clip_fixer's Python, against its untyped scraper package.

import json
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# The window's x and y unless --visible: headed, as Google turns headless away, but out of sight.
OFF_SCREEN = -30000
# Chrome puts a window launched wholly off every screen back on one, so it's moved off once up, as
# dialstream's stealth browser does (scrape/stealth_browser.OFF_SCREEN_X): macOS keeps a sliver of
# it on the leftmost screen's edge.
OFF_SCREEN_X = -10000
CHECK_EVERY_S = 5.0

# Regenerable Chromium caches that grow without bound across Flow runs (notably Flow's
# SceneEditorStorage video-frame blobs in IndexedDB, observed at 22+ GB). Never list
# Cookies, Network/Cookies, Login Data, Preferences, Local State, Web Data, or Local Storage.
_PROFILE_ROOT_CACHE_DIRS: tuple[str, ...] = (
    "BrowserMetrics",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "GrShaderCache",
    "ShaderCache",
)
_DEFAULT_CACHE_DIRS: tuple[str, ...] = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "Media Cache",
    "File System",
    "blob_storage",
    "Service Worker/CacheStorage",
    "Service Worker/ScriptCache",
)
_FLOW_INDEXEDDB_PREFIXES: tuple[str, ...] = (
    "https_flow.google.com_",
    "https_labs.google_",
)
_MACOS_EXTERNAL_CACHE_DIRS: tuple[str, ...] = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "Media Cache",
)


class _CdpRecorder:
    """Takes the driver's place to capture the commands clip_fixer's stealth setup sends to a
    tab."""

    def __init__(self) -> None:
        self.calls: list[list[Any]] = []

    def execute_cdp_cmd(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append([method, params])
        return {}


def _alive_on_windows(pid: int) -> bool:
    """Whether `pid` is running, asked of Windows itself: there os.kill(pid, 0) isn't a check but
    TerminateProcess, which ended the very process it asked about (JohnsThinkpad, 2026-11-20)."""
    import ctypes  # noqa: PLC0415 - Windows only

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # type: ignore[attr-defined]  # ACCESS_DENIED: running
    try:
        code = ctypes.c_ulong()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel32.CloseHandle(handle)  # 259: STILL_ACTIVE


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        return _alive_on_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _close(driver: Any, browser_pid: int | None) -> None:
    """Chrome closed as a person closes it, then waited for, so it writes Google's newest cookies to
    the profile first: driver.quit() ends it with os.kill, which is TerminateProcess on Windows, and
    the stale cookies the next start sent signed the profile out (JohnsThinkpad, 2026-11-20)."""
    try:
        driver.execute_cdp_cmd("Browser.close", {})
    except Exception:  # noqa: BLE001, S110 - the link drops as Chrome goes; quit() kills it if it didn't
        pass
    deadline = time.monotonic() + 15
    while browser_pid and _alive(browser_pid) and time.monotonic() < deadline:
        time.sleep(0.5)


def _users(users_dir: Path) -> list[int]:
    """The pids in `users_dir` still running; the files of any that aren't are removed."""
    alive: list[int] = []
    for entry in users_dir.glob("*"):
        if entry.name.isdigit() and _alive(int(entry.name)):
            alive.append(int(entry.name))
        else:
            entry.unlink(missing_ok=True)
    return alive


def wait_while_used(
    users_dir: Path,
    idle: float,
    browser_pid: int | None,
    stopped: list[bool],
    *,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> str:
    """Wait while the browser is wanted, then say why it no longer is: "stopped" (SIGTERM),
    "chrome" (Chrome exited) or "idle" (no user alive in `users_dir` for `idle` seconds)."""
    last_used = now()
    while True:
        if stopped:
            return "stopped"
        if browser_pid and not _alive(browser_pid):
            return "chrome"
        if _users(users_dir):
            last_used = now()
        elif now() - last_used >= idle:
            return "idle"
        sleep(CHECK_EVERY_S)


def _write_state(state: Path, info: dict[str, Any]) -> None:
    """Write the state file whole, through a temp file, so nobody reads half of it."""
    written = state.with_name(f"{state.name}.{os.getpid()}.tmp")
    written.write_text(json.dumps(info))
    written.replace(state)


def _forget_state(state: Path) -> None:
    """Remove the state file if it is still this launcher's: before Chrome goes, so nobody
    attaches to it on the way out."""
    try:
        if json.loads(state.read_text()).get("launcher_pid") == os.getpid():
            state.unlink()
    except (OSError, ValueError):
        pass


def _profile_in_use(profile_dir: Path) -> bool:
    """Best-effort check that no live Chrome process currently holds `profile_dir`."""
    if sys.platform == "win32":
        lock = profile_dir / "lockfile"
        if not lock.exists():
            return False
        try:
            with lock.open("r+b"):
                return False
        except PermissionError:
            return True
        except OSError:
            return False
    lock = profile_dir / "SingletonLock"
    if not lock.is_symlink():
        return False
    try:
        target = os.readlink(lock)
    except OSError:
        return False
    _, sep, raw_pid = target.rpartition("-")
    return bool(sep and raw_pid.isdigit() and _alive(int(raw_pid)))


def _macos_cache_dir(profile_dir: Path, *, home: Path | None = None) -> Path | None:
    """Chromium's sibling ~/Library/Caches/<rel> dir for a macOS Application Support profile."""
    if sys.platform != "darwin":
        return None
    base_home = home or Path.home()
    app_support = (base_home / "Library" / "Application Support").resolve()
    try:
        rel = profile_dir.resolve().relative_to(app_support)
    except (OSError, ValueError):
        return None
    return base_home / "Library" / "Caches" / rel


def _remove_tree(path: Path) -> int:
    """Delete `path` in a single pass, returning bytes unlinked and skipping locked entries."""
    if not path.exists() and not path.is_symlink():
        return 0
    if path.is_symlink() or path.is_file():
        try:
            size = path.lstat().st_size
            path.unlink()
            return size
        except OSError:
            return 0
    reclaimed = 0
    for root, dirs, files in os.walk(path, topdown=False):
        root_path = Path(root)
        for name in files:
            file_path = root_path / name
            try:
                size = file_path.lstat().st_size
                file_path.unlink()
                reclaimed += size
            except OSError:
                pass
        for name in dirs:
            dir_path = root_path / name
            try:
                if dir_path.is_symlink():
                    dir_path.unlink()
                else:
                    dir_path.rmdir()
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError:
        pass
    return reclaimed


def prune_profile_caches(profile_dir: Path, *, home: Path | None = None) -> int:
    """Prune regenerable Chromium media/disk caches from `profile_dir` when Chrome is not using it.

    Preserves all authentication state (Cookies, Network/Cookies, Login Data, Preferences,
    Secure Preferences, Local State, Web Data, Local Storage, and non-Flow IndexedDB origins).
    Returns the number of bytes reclaimed.
    """
    if not profile_dir.is_dir() or _profile_in_use(profile_dir):
        return 0
    targets: list[Path] = [profile_dir / name for name in _PROFILE_ROOT_CACHE_DIRS]
    default_dir = profile_dir / "Default"
    if default_dir.is_dir():
        targets.extend(default_dir / rel for rel in _DEFAULT_CACHE_DIRS)
        idb_dir = default_dir / "IndexedDB"
        if idb_dir.is_dir():
            try:
                for entry in idb_dir.iterdir():
                    if entry.name.startswith(_FLOW_INDEXEDDB_PREFIXES):
                        targets.append(entry)
            except OSError:
                pass
    cache_root = _macos_cache_dir(profile_dir, home=home)
    if cache_root is not None:
        cache_default = cache_root / "Default"
        if cache_default.is_dir():
            targets.extend(cache_default / name for name in _MACOS_EXTERNAL_CACHE_DIRS)
    return sum(_remove_tree(target) for target in targets)


def main() -> None:
    profile_dir, options = sys.argv[1], sys.argv[2:]

    def option(name: str, default: str | None = None) -> str | None:
        return options[options.index(name) + 1] if name in options else default

    visible, proxy = "--visible" in options, option("--proxy-server")
    state, idle = Path(str(option("--state"))), float(str(option("--idle", "0")))
    users_dir = Path(f"{state}.users")
    sys.stdout = sys.stderr  # clip_fixer's prints go to the log
    stopped: list[bool] = []
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stopped.append(True))
    work_dir = tempfile.mkdtemp(prefix="gflow_stealth_")
    try:
        # SeleniumBase writes its downloaded_files/ lock files into the working directory.
        os.chdir(work_dir)
        sys.path.insert(
            0, os.environ.get("GFLOW_CLI_CLIP_FIXER", str(Path.home() / "dev" / "clip_fixer"))
        )
        from scraper import browser_setup, config  # pyright: ignore[reportMissingImports]

        # A site with no VPN or proxy entry, as dialstream's stealth browser picks.
        config.SITE_NAME = "bot_sannysoft"
        config.USE_INCOGNITO = False  # the profile keeps its Google sign-in
        config.VISIBLE_BROWSER = True  # never minimized: a minimized window takes no clicks
        browser_setup._get_profile_path = lambda: profile_dir
        browser_setup._download_dir = os.path.join(work_dir, "downloads")  # not clip_fixer's NAS
        os.makedirs(browser_setup._download_dir)
        if not visible:
            width = config.get_hardware_profile()["screen"]["width"]
            browser_setup._get_macos_top_right_screen_frame = lambda: (
                OFF_SCREEN,
                OFF_SCREEN,
                width,
                0,
            )
        chrome_args = config.get_chrome_args
        # gflow's sign-in sealed the profile's cookies with the basic store and mock keychain
        # (Playwright's flags).
        extra_args = ["--password-store=basic", "--use-mock-keychain"]
        if proxy:
            extra_args.append(f"--proxy-server={proxy}")
        config.get_chrome_args = lambda: [*chrome_args(), *extra_args]

        profile_path = Path(profile_dir)
        pruned_before = prune_profile_caches(profile_path)
        if pruned_before:
            print(  # noqa: T201 - stdout is its log
                f"Pruned {pruned_before / 1_000_000:.1f} MB of Chromium caches before launch"
            )
        driver = browser_setup.setup_driver()
        browser_pid: int | None = getattr(driver, "browser_pid", None)
        try:
            if not visible:
                driver.set_window_rect(x=OFF_SCREEN_X, y=0)
            recorder = _CdpRecorder()
            browser_setup._apply_additional_stealth_cdp(recorder)
            info = {
                "launcher_pid": os.getpid(),
                # Windows: a venv's python.exe is a stub that runs the real one as its child, so
                # the pid whoever started this has is this process's parent's
                "parent_pid": os.getppid(),
                "browser_pid": browser_pid,
                "cdp": driver.capabilities["goog:chromeOptions"]["debuggerAddress"],
                "page_cdp": [call for call in recorder.calls if not call[0].startswith("Browser.")],
                "visible": visible,
                "proxy": proxy,
            }
            users_dir.mkdir(parents=True, exist_ok=True)
            _write_state(state, info)
            reason = wait_while_used(users_dir, idle, browser_pid, stopped)
            print(f"Stealth Chrome closing: {reason}")  # noqa: T201 - stdout is its log
        finally:
            _forget_state(state)
            _close(driver, browser_pid)
            driver.quit()
            if not (browser_pid and _alive(browser_pid)):
                pruned_after = prune_profile_caches(profile_path)
                if pruned_after:
                    print(  # noqa: T201 - stdout is its log
                        f"Pruned {pruned_after / 1_000_000:.1f} MB of Chromium caches after close"
                    )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
