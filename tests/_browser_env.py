import os
import signal
import shutil
import subprocess
from pathlib import Path


def find_chromium():
    candidates = [
        os.environ.get("MUSE2API_CHROMIUM"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
        shutil.which("chrome"),
    ]
    if os.name == "nt":
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(variable)
            if base:
                candidates.append(str(Path(base) / "Google/Chrome/Application/chrome.exe"))
                candidates.append(str(Path(base) / "Microsoft/Edge/Application/msedge.exe"))
    return next((str(Path(path)) for path in candidates if path and Path(path).is_file()), None)


def stop_process_tree(proc, timeout=10):
    if os.name == "nt":
        # Even if the root chrome.exe already exited via Browser.close, orphaned
        # children can still hold chrome.log and profile files open on Windows.
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        user_data_dirs = set()
        for item in proc.args if isinstance(proc.args, (list, tuple)) else []:
            if isinstance(item, str) and item.startswith("--user-data-dir="):
                user_data_dirs.add(os.path.abspath(item.split("=", 1)[1]))
        if user_data_dirs:
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if ps:
                clauses = " -or ".join(
                    f"$_.CommandLine.Contains('{d.replace(chr(39), chr(39) * 2)}')"
                    for d in sorted(user_data_dirs)
                )
                script = (
                    "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='chromium.exe' OR Name='msedge.exe'\" "
                    f"-ErrorAction SilentlyContinue | Where-Object {{ $_.CommandLine -and ({clauses}) }} "
                    "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                )
                subprocess.run(
                    [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False, timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        if proc.poll() is None:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        return
    if proc.poll() is not None:
        return
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
