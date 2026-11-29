"""
HY-8 Full Automation (Generalized): Open -> Run Analysis -> Export Report -> Save
======================================================================================
Auto-detects the HY-8 installation (any version, Program Files or Program
Files (x86)) instead of relying on a hardcoded path, then runs the full
export pipeline.

Usage:
    python hy8_full_export.py PATH_TO_PROJECT.hy8 [OUTPUT_NAME_NO_EXT]
    python hy8_full_export.py --find-only        (just report detected installs, don't run)

Example:
    python hy8_full_export.py PROJECT.hy8 Crossing1_Report
"""

import sys
import os
import re
import time
from pathlib import Path

try:
    from pywinauto import Application
    from pywinauto.application import Application as PwaApp
except ImportError:
    print("pywinauto not installed. Run: pip install -r requirements.txt")
    sys.exit(1)

try:
    import win32gui
    import win32process
except ImportError:
    print("pywin32 not installed. pip install -r requirements.txt")
    sys.exit(1)


# ---------------------------------------------------------------------------
# HY-8 install auto-detection
# ---------------------------------------------------------------------------

def find_hy8_installs():
    """
    Search common Program Files locations for HY-8 install folders and
    return a list of (version_tuple, exe_path) sorted newest-first.

    Looks for folders matching 'HY-8*' and an .exe inside starting with
    'hy8' or 'HY8' (case-insensitive), e.g. hy8.exe, HY864.exe, HY880.exe.
    """
    candidates = []
    program_dirs = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        p = os.environ.get(env_var)
        if p and Path(p).exists():
            program_dirs.append(Path(p))

    # de-duplicate while preserving order
    seen = set()
    unique_dirs = []
    for d in program_dirs:
        if str(d).lower() not in seen:
            seen.add(str(d).lower())
            unique_dirs.append(d)

    for base in unique_dirs:
        try:
            for entry in base.iterdir():
                if entry.is_dir() and entry.name.upper().startswith("HY-8"):
                    # extract version numbers from folder name, e.g. "HY-8 7.60" -> (7, 60)
                    m = re.search(r"(\d+)\.(\d+)", entry.name)
                    version = (int(m.group(1)), int(m.group(2))) if m else (0, 0)

                    # find the exe inside
                    exe_path = None
                    try:
                        for f in entry.iterdir():
                            if f.is_file() and f.suffix.lower() == ".exe" and \
                               f.stem.lower().startswith("hy8"):
                                exe_path = f
                                break
                    except PermissionError:
                        continue

                    if exe_path:
                        candidates.append((version, exe_path))
        except PermissionError:
            continue

    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates


def resolve_hy8_exe(explicit_path=None):
    """
    Return the Path to the HY-8 executable to use.
    Priority: explicit_path arg > HY8_EXE_PATH env var > auto-detected
    newest install > hardcoded common fallback paths (last resort, for
    environments like MCP-server child processes that may not inherit
    the full user/session environment needed for auto-detection).
    """
    if explicit_path:
        p = Path(explicit_path)
        if p.exists():
            return p
        print(f"WARNING: explicit path '{explicit_path}' not found, falling back to auto-detect.")

    env_override = os.environ.get("HY8_EXE_PATH")
    if env_override:
        p = Path(env_override)
        if p.exists():
            print(f"Using HY8_EXE_PATH env override: {p}")
            return p
        print(f"WARNING: HY8_EXE_PATH='{env_override}' not found, falling back to auto-detect.")

    installs = find_hy8_installs()
    if installs:
        if len(installs) > 1:
            print("Multiple HY-8 installs detected:")
            for version, path in installs:
                print(f"  - v{version[0]}.{version[1]}: {path}")
            print(f"Using newest: v{installs[0][0][0]}.{installs[0][0][1]}")
        return installs[0][1]

    # Last-resort hardcoded fallback paths, for process contexts (e.g. an
    # MCP server child process) that may not inherit the environment
    # variables (ProgramFiles etc.) needed for auto-detection.
    fallback_paths = [
        r"C:\Program Files (x86)\HY-8 7.60\hy8.exe",
        r"C:\Program Files\HY-8 7.60\hy8.exe",
        r"C:\Program Files (x86)\HY-8 7.80\HY864.exe",
        r"C:\Program Files\HY-8 7.80\HY864.exe",
    ]
    for fp in fallback_paths:
        p = Path(fp)
        if p.exists():
            print(f"Using hardcoded fallback path: {p}")
            return p

    return None


# ---------------------------------------------------------------------------
# Save dialog helper
# ---------------------------------------------------------------------------

def find_dialog_windows(owner_pid=None):
    """
    Return list of (hwnd, title) for all visible top-level windows with
    class #32770 (standard Windows Save/Open dialog class).

    owner_pid: if given, only returns dialogs that BELONG to that
    process ID - essential for running multiple HY-8 instances in
    parallel safely, so one instance's automation never accidentally
    grabs another instance's dialog window.
    """
    results = []

    def callback(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            cls = win32gui.GetClassName(hwnd)
            if cls == "#32770":
                if owner_pid is not None:
                    _, found_pid = win32process.GetWindowThreadProcessId(hwnd)
                    if found_pid != owner_pid:
                        return True
                title = win32gui.GetWindowText(hwnd)
                results.append((hwnd, title))
        return True

    win32gui.EnumWindows(callback, None)
    return results


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--find-only":
        installs = find_hy8_installs()
        if not installs:
            print("No HY-8 installation found in Program Files or Program Files (x86).")
        else:
            print("Detected HY-8 installations:")
            for version, path in installs:
                print(f"  v{version[0]}.{version[1]}: {path}")
        sys.exit(0)

    if len(sys.argv) < 2:
        print("Usage: python hy8_full_export.py <path_to_project.hy8> [output_name_no_ext]")
        print("       python hy8_full_export.py --find-only")
        sys.exit(1)

    hy8_project = sys.argv[1]
    proj_path = Path(hy8_project)
    if not proj_path.exists():
        print(f"ERROR: project file not found: {hy8_project}")
        sys.exit(1)

    output_name = sys.argv[2] if len(sys.argv) >= 3 else proj_path.stem + "_Report"

    exe_path = resolve_hy8_exe()
    if exe_path is None:
        print("ERROR: could not auto-detect a HY-8 installation.")
        print("Set the HY8_EXE_PATH environment variable to the full path of the .exe, e.g.:")
        print(r'  set HY8_EXE_PATH=C:\Program Files (x86)\HY-8 7.60\hy8.exe')
        sys.exit(1)

    print(f"Using HY-8 executable: {exe_path}")

    cmd = f'"{exe_path}" "{proj_path}"'
    print(f"Launching: {cmd}")
    app = Application(backend="uia").start(cmd)

    print("Waiting for main window to appear...")
    time.sleep(5)

    main_win = app.top_window()
    main_win.wait("visible", timeout=20)
    print(f"Main window title: {main_win.window_text()}")

    print("\nClicking Run Analysis...")
    run_btn = main_win.child_window(title="Run Analysis", control_type="Button")
    run_btn.wait("visible enabled", timeout=10)
    run_btn.click_input()

    print("Waiting for Summary dialog...")
    time.sleep(6)

    main_win = app.top_window()
    main_win.wait("visible", timeout=20)

    dialogs_before = set(h for h, t in find_dialog_windows())

    print("\nClicking Export Report...")
    export_btn = main_win.child_window(title="Export Report", control_type="Button")
    export_btn.wait("visible enabled", timeout=10)
    export_btn.click_input()

    print("Waiting for the Save dialog...")
    found_hwnd = None
    deadline = time.time() + 15
    while time.time() < deadline:
        for hwnd, title in find_dialog_windows():
            if hwnd not in dialogs_before:
                found_hwnd = hwnd
                break
        if found_hwnd:
            break
        time.sleep(0.1)

    if found_hwnd is None:
        print("ERROR: Save dialog did not appear within 15s.")
        sys.exit(1)

    print(f"Save dialog found (hwnd={found_hwnd}). Typing filename: {output_name}")

    # Use the FULL path (not just the bare filename) so the save location
    # is unambiguous regardless of the dialog's current-folder context -
    # matters especially when launched from a non-interactive process
    # (e.g. an MCP server), where the default folder can end up being
    # something unexpected like C:\Windows\System32.
    full_output_path = str(proj_path.parent / output_name)

    dlg_app = PwaApp(backend="uia").connect(handle=found_hwnd)
    dlg_win = dlg_app.window(handle=found_hwnd)
    dlg_win.wait("visible", timeout=10)

    filename_edit = dlg_win.child_window(auto_id="1001", control_type="Edit")
    filename_edit.wait("visible enabled", timeout=10)
    filename_edit.set_edit_text(full_output_path)

    time.sleep(0.5)

    save_btn = dlg_win.child_window(auto_id="1", title="Save", control_type="Button")
    save_btn.wait("visible enabled", timeout=10)
    print("Clicking Save...")
    save_btn.click_input()

    time.sleep(2)

    expected_pdf = proj_path.parent / f"{output_name}.pdf"
    print(f"\nDone. Expected output file: {expected_pdf}")
    if expected_pdf.exists():
        print(f"CONFIRMED: file exists ({expected_pdf.stat().st_size} bytes)")
    else:
        print("WARNING: file not found at expected path yet — check manually.")


if __name__ == "__main__":
    main()
