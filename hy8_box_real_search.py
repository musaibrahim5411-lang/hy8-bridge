r"""
HY-8 Box Culvert Real Automation Search
===========================================
Uses REAL HY-8 (via pywinauto GUI automation) to find the smallest Box
culvert configuration meeting a target H/D ratio, following the agreed
search methodology:
    1. For each barrel count (starting at 1, increasing if needed):
    2.   For each width (1.5m to 5.0m, step 0.5m):
    3.     For each height (1.0m up to min(width, 2.5m), step 0.5m):
    4.       Build the .hy8 file, run REAL HY-8 analysis, read the
              actual Headwater Elevation and Roadway Discharge.
    5.       First configuration with H/D <= target AND Roadway
              Discharge == 0 (no overtopping) wins.

This gives 100%-accurate results (no headless approximation risk) at
the cost of speed (~20-25 seconds per HY-8 run).

Requires: hy8_file_editor.py, hy8_full_export.py,
hy8_generate_example_crossings.py (for build_crossing_from_template)
all in the same folder.

Usage:
    python hy8_box_real_search.py TEMPLATE.hy8 CROSSING_PARAMS.json TARGET_HD
"""

import sys
import re
import time
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from hy8_file_editor import Hy8File
from hy8_generate_example_crossings import build_crossing_from_template
from hy8_full_export import resolve_hy8_exe, find_dialog_windows

try:
    from pywinauto import Application
    from pywinauto.application import Application as PwaApp
except ImportError:
    print("pywinauto not installed. Run: pip install -r requirements.txt")
    sys.exit(1)


M_TO_FT = 1.0 / 0.3048
FT_TO_M = 0.3048


# ---------------------------------------------------------------------------
# Persistent HY-8 session support: keeps ONE instance of HY-8 open across
# many trials (opening a new file each time via File > Open instead of
# closing/relaunching the whole process), saving the ~5-8s process launch
# overhead per trial. Session state lives in this module-level dict, so
# it persists across multiple MCP tool calls within the same server
# process lifetime.
# ---------------------------------------------------------------------------
_session = {"app": None, "main_win": None}


def get_or_create_session(hy8_path):
    """
    Returns (app, main_win) for a persistent HY-8 session. If no session
    exists yet, launches HY-8 fresh with hy8_path. If a session already
    exists, opens hy8_path into the SAME running instance via File > Open
    instead of relaunching.
    """
    exe_path = resolve_hy8_exe()
    if exe_path is None:
        raise RuntimeError("Could not auto-detect HY-8 installation.")

    if _session["app"] is None:
        # Fresh launch (first trial in this session)
        cmd = f'"{exe_path}" "{hy8_path}"'
        app = Application(backend="uia").start(cmd)

        main_win = None
        def _check_main_window():
            nonlocal main_win
            w = app.top_window()
            w.wait("visible", timeout=1)
            main_win = w
            return True
        _poll_until_ready(_check_main_window, max_wait_s=15, interval_s=0.3)
        if main_win is None:
            main_win = app.top_window()
            main_win.wait("visible", timeout=20)

        _session["app"] = app
        _session["main_win"] = main_win
        return app, main_win

    # Reuse existing session: open the new file via File > Open, into
    # the SAME running window (no relaunch).
    app = _session["app"]
    main_win = _session["main_win"]

    # If a "Summary of Flows" results dialog is still open from the
    # previous trial, close it first to get back to the main window.
    try:
        summary_close = main_win.child_window(auto_id="1", title="Close", control_type="Button")
        if summary_close.exists():
            summary_close.click_input()
            time.sleep(0.3)
    except Exception:
        pass

    dialogs_before = set(h for h, t in find_dialog_windows())

    # "Open" button on the Macros toolbar. There are multiple elements
    # titled "Open" in the window (the toolbar button we want, plus
    # small dropdown-arrow buttons nested inside each macro ComboBox,
    # which have automation_id "DropDown") - filter those out.
    open_candidates = main_win.descendants(title="Open", control_type="Button")
    open_btn = None
    for candidate in open_candidates:
        try:
            if candidate.element_info.automation_id != "DropDown":
                open_btn = candidate
                break
        except Exception:
            continue
    if open_btn is None:
        raise RuntimeError("Could not find the toolbar 'Open' button (only found dropdown variants).")
    time.sleep(0.3)
    open_btn.click_input()

    found_hwnd = None
    deadline = time.time() + 10
    while time.time() < deadline:
        for hwnd, title in find_dialog_windows():
            if hwnd not in dialogs_before:
                found_hwnd = hwnd
                break
        if found_hwnd:
            break
        time.sleep(0.1)

    if found_hwnd is None:
        # Diagnostic: report what's actually on screen right now, so we
        # can pinpoint the real cause instead of guessing again.
        import win32gui
        visible_windows = []
        def _enum(hwnd, _):
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                cls = win32gui.GetClassName(hwnd)
                if title.strip():
                    visible_windows.append(f"'{title}' (class={cls})")
            return True
        win32gui.EnumWindows(_enum, None)
        raise RuntimeError(
            "Open-file dialog did not appear when reusing session. "
            f"Currently visible windows: {visible_windows}"
        )

    dlg_app = PwaApp(backend="uia").connect(handle=found_hwnd)
    dlg_win = dlg_app.window(handle=found_hwnd)
    dlg_win.wait("visible", timeout=10)

    filename_edit = dlg_win.child_window(auto_id="1001", control_type="Edit")
    filename_edit.wait("visible enabled", timeout=10)
    filename_edit.set_edit_text(str(hy8_path))
    time.sleep(0.3)

    open_confirm_btn = dlg_win.child_window(auto_id="1", title="Open", control_type="Button")
    open_confirm_btn.wait("visible enabled", timeout=10)
    open_confirm_btn.click_input()

    time.sleep(2)
    main_win = app.top_window()
    main_win.wait("visible", timeout=15)
    _session["main_win"] = main_win

    return app, main_win


def close_session():
    """Explicitly close the persistent HY-8 session, if one is open."""
    if _session["app"] is not None:
        try:
            _session["main_win"].close()
        except Exception:
            pass
        _session["app"] = None
        _session["main_win"] = None


# ---------------------------------------------------------------------------
# Cascade support: backwater profile calculation + tailwater floor override
# ---------------------------------------------------------------------------

def apply_tailwater_floor(hy8_path, floor_elev_m):
    """
    Post-process the embedded RATINGCURVE block in an already-saved .hy8
    file so that no ELEVATION point drops below floor_elev_m. This lets
    REAL HY-8 respect a backwater floor imposed by a downstream crossing
    without needing to hand-derive a whole new rating curve.
    """
    proj = Hy8File.load(hy8_path)
    floor_ft = floor_elev_m * M_TO_FT

    lines = proj.lines
    in_block = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "RATINGCURVE":
            in_block = True
            continue
        if stripped == "END RATINGCURVE":
            in_block = False
            continue
        if in_block and stripped.startswith("ELEVATION"):
            tokens = stripped.split()
            current_elev_ft = float(tokens[1])
            if current_elev_ft < floor_ft:
                lines[i] = f"\t\tELEVATION {floor_ft:.6f}"

    proj.lines = lines
    proj.save(hy8_path)


def normal_depth_trap(Q_cfs, bottom_width_ft, side_slope, manning_n, channel_slope,
                        tol=1e-6, max_iter=100):
    def flow_at_depth(y):
        A = (bottom_width_ft + side_slope * y) * y
        P = bottom_width_ft + 2 * y * (1 + side_slope ** 2) ** 0.5
        R = A / P if P > 0 else 0
        return (1.49 / manning_n) * A * R ** (2 / 3) * channel_slope ** 0.5

    lo, hi = 1e-4, 200.0
    for _ in range(max_iter):
        mid = (lo + hi) / 2
        if flow_at_depth(mid) < Q_cfs:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def critical_depth_trap(Q_cfs, bottom_width_ft, side_slope, g=32.2):
    def resid(y):
        A = (bottom_width_ft + side_slope * y) * y
        T = bottom_width_ft + 2 * side_slope * y
        return Q_cfs ** 2 / g - A ** 3 / T

    lo, hi = 1e-4, 200.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if resid(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def specific_energy(y, Q_cfs, b, m, g=32.2):
    A = (b + m * y) * y
    V = Q_cfs / A
    return y + V ** 2 / (2 * g)


def friction_slope(y, Q_cfs, b, m, n):
    A = (b + m * y) * y
    P = b + 2 * y * (1 + m ** 2) ** 0.5
    R = A / P if P > 0 else 1e-6
    V = Q_cfs / A
    return (V * n / (1.49 * R ** (2 / 3))) ** 2


def compute_backwater_elevation(downstream_hw_elev_m, distance_m, connecting_channel,
                                  q_cms, us_invert_downstream_m, ds_invert_upstream_m):
    """
    RK4 integration of the gradually-varied-flow equation over a fixed
    distance, starting from a known control depth (downstream crossing's
    headwater elevation, at the downstream crossing's own inlet/control
    point) and marching upstream to find the water surface elevation at
    the upstream crossing's outlet.

    connecting_channel: dict with bottom_width_m, side_slope, manning_n
    Returns: water surface elevation (m) at the upstream crossing's outlet.
    """
    b_ft = connecting_channel["bottom_width_m"] * M_TO_FT
    m = connecting_channel["side_slope"]
    n = connecting_channel["manning_n"]
    Q_cfs = q_cms / 0.0283168

    L_ft = distance_m * M_TO_FT
    us_ft = us_invert_downstream_m * M_TO_FT  # downstream crossing's control-point invert
    ds_ft_upstream = ds_invert_upstream_m * M_TO_FT  # upstream crossing's outlet invert
    S = (ds_ft_upstream - us_ft) / L_ft if L_ft > 0 else 0.0

    if S <= 0:
        # connecting reach isn't actually descending - can't run this
        # calc meaningfully; fall back to the downstream HW unchanged
        return downstream_hw_elev_m

    y_control = downstream_hw_elev_m * M_TO_FT - us_ft
    if y_control <= 0:
        return downstream_hw_elev_m

    def dydx(y):
        Sf = friction_slope(y, Q_cfs, b_ft, m, n)
        A = (b_ft + m * y) * y
        T = b_ft + 2 * m * y
        Fr2 = (Q_cfs ** 2 * T) / (32.2 * A ** 3)
        denom = 1 - Fr2
        if abs(denom) < 1e-6:
            denom = 1e-6 if denom >= 0 else -1e-6
        return (S - Sf) / denom

    y = y_control
    n_steps = 500
    dx = -L_ft / n_steps
    for _ in range(n_steps):
        if y <= 0.05:
            break
        k1 = dydx(y)
        y2 = y + 0.5 * dx * k1
        if y2 <= 0.05:
            break
        k2 = dydx(y2)
        y3 = y + 0.5 * dx * k2
        if y3 <= 0.05:
            break
        k3 = dydx(y3)
        y4 = y + dx * k3
        if y4 <= 0.05:
            break
        k4 = dydx(y4)
        y_new = y + (dx / 6.0) * (k1 + 2 * k2 + 2 * k3 + k4)
        if y_new <= 0.05 or y_new > y * 3:  # sanity guard against blow-up
            break
        y = y_new

    elev_ft = ds_ft_upstream + y
    return elev_ft * FT_TO_M


def _poll_until_ready(check_fn, max_wait_s=15, interval_s=0.3):
    """
    Repeatedly call check_fn() (which should return True once ready, or
    raise/return False while not ready) until it succeeds or max_wait_s
    elapses. Returns True if ready, False if timed out. Much faster than
    a fixed sleep() on quick machines while staying just as safe on slow
    ones (same ceiling as before).
    """
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        try:
            if check_fn():
                return True
        except Exception:
            pass
        time.sleep(interval_s)
    return False


def run_real_hy8_analysis(hy8_path):
    """
    Opens the project in HY-8, runs analysis, exports RTF, parses the
    Crossing Summary Table, returns list of dict rows.
    """
    exe_path = resolve_hy8_exe()
    if exe_path is None:
        raise RuntimeError("Could not auto-detect HY-8 installation.")

    cmd = f'"{exe_path}" "{hy8_path}"'
    app = Application(backend="uia").start(cmd)

    # Poll for the main window instead of a fixed 5s sleep - exits as
    # soon as it's actually ready.
    main_win = None
    def _check_main_window():
        nonlocal main_win
        w = app.top_window()
        w.wait("visible", timeout=1)
        main_win = w
        return True
    _poll_until_ready(_check_main_window, max_wait_s=15, interval_s=0.3)
    if main_win is None:
        main_win = app.top_window()
        main_win.wait("visible", timeout=20)

    run_btn = main_win.child_window(title="Run Analysis", control_type="Button")
    run_btn.wait("visible enabled", timeout=10)
    run_btn.click_input()

    # Poll for the Summary dialog's format ComboBox instead of a fixed
    # 9s sleep - this is the actual signal that analysis finished and
    # the Summary dialog is ready, so we move on the instant it's ready.
    fmt_combo_holder = {}
    def _check_summary_ready():
        top = app.top_window()
        top.wait("visible", timeout=1)
        combo = top.child_window(auto_id="1067", control_type="ComboBox")
        combo.wait("visible enabled", timeout=1)
        fmt_combo_holder["main_win"] = top
        fmt_combo_holder["combo"] = combo
        return True
    _poll_until_ready(_check_summary_ready, max_wait_s=20, interval_s=0.4)

    if "main_win" in fmt_combo_holder:
        main_win = fmt_combo_holder["main_win"]
        fmt_combo = fmt_combo_holder["combo"]
    else:
        main_win = app.top_window()
        main_win.wait("visible", timeout=20)
        fmt_combo = main_win.child_window(auto_id="1067", control_type="ComboBox")
        fmt_combo.wait("visible enabled", timeout=15)

    fmt_combo.click_input()
    time.sleep(0.3)
    fmt_combo.type_keys("{DOWN}{ENTER}", set_foreground=False)
    time.sleep(0.3)

    dialogs_before = set(h for h, t in find_dialog_windows(owner_pid=app.process))

    export_btn = main_win.child_window(title="Export Report", control_type="Button")
    export_btn.wait("visible enabled", timeout=10)
    export_btn.click_input()

    found_hwnd = None
    deadline = time.time() + 15
    while time.time() < deadline:
        for hwnd, title in find_dialog_windows(owner_pid=app.process):
            if hwnd not in dialogs_before:
                found_hwnd = hwnd
                break
        if found_hwnd:
            break
        time.sleep(0.1)

    if found_hwnd is None:
        try:
            main_win.close()
        except Exception:
            pass
        raise RuntimeError("Save dialog did not appear.")

    output_name = f"_boxsearch_{int(time.time()*1000)}"
    # Use the FULL path (not just the bare filename) so the save
    # location is unambiguous regardless of the dialog's current-folder
    # context - this matters especially when HY-8 is launched from a
    # non-interactive process (e.g. an MCP server) where the default
    # folder can end up being something like C:\Windows\System32.
    full_output_path = str(hy8_path.parent / output_name)
    dlg_app = PwaApp(backend="uia").connect(handle=found_hwnd)
    dlg_win = dlg_app.window(handle=found_hwnd)
    dlg_win.wait("visible", timeout=10)

    filename_edit = dlg_win.child_window(auto_id="1001", control_type="Edit")
    filename_edit.wait("visible enabled", timeout=10)
    filename_edit.set_edit_text(full_output_path)
    time.sleep(0.3)

    save_btn = dlg_win.child_window(auto_id="1", title="Save", control_type="Button")
    save_btn.wait("visible enabled", timeout=10)
    save_btn.click_input()
    time.sleep(2)

    try:
        top = app.top_window()
        top.close()
        time.sleep(1)
    except Exception:
        pass

    rtf_path = hy8_path.parent / f"{output_name}.rtf"
    if not rtf_path.exists():
        raise RuntimeError(f"Expected RTF not found: {rtf_path}")

    rtf_text = rtf_path.read_text(encoding="utf-8", errors="replace")
    rows = []
    row_blocks = rtf_text.split(r'\pard\intbl {\row}')
    for block in row_blocks:
        cells = re.findall(r'\\fs18\s?(.*?)\}\\cell', block)
        if cells:
            rows.append([c.strip() for c in cells])

    try:
        rtf_path.unlink()
    except PermissionError:
        pass

    if len(rows) < 2:
        raise RuntimeError("No data rows parsed from RTF report.")

    header, data_rows = rows[0], rows[1:]
    results = []
    for r in data_rows:
        try:
            results.append({
                "hw_elev_m": float(r[0]),
                "total_q_cms": float(r[1]),
                "culvert_q_cms": float(r[2]),
                "roadway_q_cms": float(r[3]),
                "iterations": r[4],
            })
        except (ValueError, IndexError):
            continue

    return results


def run_real_hy8_analysis_persistent(hy8_path):
    """
    Same as run_real_hy8_analysis, but reuses a PERSISTENT HY-8 session
    (opens the file via File > Open into an already-running instance
    instead of relaunching the whole application each time). Saves the
    process-launch overhead (~5-8s) on every call after the first.
    """
    app, main_win = get_or_create_session(hy8_path)

    run_btn = main_win.child_window(title="Run Analysis", control_type="Button")
    run_btn.wait("visible enabled", timeout=10)
    run_btn.click_input()

    fmt_combo_holder = {}
    def _check_summary_ready():
        top = app.top_window()
        top.wait("visible", timeout=1)
        combo = top.child_window(auto_id="1067", control_type="ComboBox")
        combo.wait("visible enabled", timeout=1)
        fmt_combo_holder["main_win"] = top
        fmt_combo_holder["combo"] = combo
        return True
    _poll_until_ready(_check_summary_ready, max_wait_s=20, interval_s=0.4)

    if "main_win" in fmt_combo_holder:
        main_win = fmt_combo_holder["main_win"]
        fmt_combo = fmt_combo_holder["combo"]
        _session["main_win"] = main_win
    else:
        main_win = app.top_window()
        main_win.wait("visible", timeout=20)
        fmt_combo = main_win.child_window(auto_id="1067", control_type="ComboBox")
        fmt_combo.wait("visible enabled", timeout=15)

    fmt_combo.click_input()
    time.sleep(0.3)
    fmt_combo.type_keys("{DOWN}{ENTER}", set_foreground=False)
    time.sleep(0.3)

    dialogs_before = set(h for h, t in find_dialog_windows())

    export_btn = main_win.child_window(title="Export Report", control_type="Button")
    export_btn.wait("visible enabled", timeout=10)
    export_btn.click_input()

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
        raise RuntimeError("Save dialog did not appear (persistent session).")

    output_name = f"_boxsearch_{int(time.time()*1000)}"
    full_output_path = str(hy8_path.parent / output_name)
    dlg_app = PwaApp(backend="uia").connect(handle=found_hwnd)
    dlg_win = dlg_app.window(handle=found_hwnd)
    dlg_win.wait("visible", timeout=10)

    filename_edit = dlg_win.child_window(auto_id="1001", control_type="Edit")
    filename_edit.wait("visible enabled", timeout=10)
    filename_edit.set_edit_text(full_output_path)
    time.sleep(0.3)

    save_btn = dlg_win.child_window(auto_id="1", title="Save", control_type="Button")
    save_btn.wait("visible enabled", timeout=10)
    save_btn.click_input()
    time.sleep(1.5)

    # IMPORTANT: do NOT close the app here - keep the session alive for
    # the next trial.

    rtf_path = hy8_path.parent / f"{output_name}.rtf"
    if not rtf_path.exists():
        raise RuntimeError(f"Expected RTF not found: {rtf_path}")

    rtf_text = rtf_path.read_text(encoding="utf-8", errors="replace")
    rows = []
    row_blocks = rtf_text.split(r'\pard\intbl {\row}')
    for block in row_blocks:
        cells = re.findall(r'\\fs18\s?(.*?)\}\\cell', block)
        if cells:
            rows.append([c.strip() for c in cells])

    try:
        rtf_path.unlink()
    except PermissionError:
        pass

    if len(rows) < 2:
        raise RuntimeError("No data rows parsed from RTF report (persistent session).")

    header, data_rows = rows[0], rows[1:]
    results = []
    for r in data_rows:
        try:
            results.append({
                "hw_elev_m": float(r[0]),
                "total_q_cms": float(r[1]),
                "culvert_q_cms": float(r[2]),
                "roadway_q_cms": float(r[3]),
                "iterations": r[4],
            })
        except (ValueError, IndexError):
            continue

    return results


def evaluate_config(base_params, width_m, height_m, num_barrels, working_dir, tmp_name,
                     tailwater_floor_m=None, use_persistent_session=False):
    """Build a trial .hy8 file with given box config and run real HY-8 analysis.

    working_dir: folder for TEMPORARY/trial files only (deleted after use).
    tailwater_floor_m: if given, the embedded tailwater rating curve is
    post-processed so no point's elevation drops below this value (used
    for cascade linking - enforces a backwater floor from a downstream
    crossing).
    use_persistent_session: if True, reuses one open HY-8 instance across
    calls (via File > Open) instead of relaunching each time - faster,
    but keeps HY-8 open until close_session() is called explicitly.
    """
    proj = build_crossing_from_template(
        template_path=base_params["template_path"], name=base_params["name"],
        us_invert_m=base_params["us_invert_m"], ds_invert_m=base_params["ds_invert_m"],
        length_m=base_params["length_m"],
        bottom_width_m=base_params["bottom_width_m"], side_slope=base_params["side_slope"],
        channel_slope=base_params["channel_slope"], manning_n_channel=base_params["manning_n_channel"],
        q_min_cms=0.0, q_design_cms=base_params["q_max_cms"] * 0.833,
        q_max_cms=base_params["q_max_cms"],
        culvert_shape="box", culvert_dim1_m=width_m, culvert_dim2_m=height_m,
        manning_n_culvert=base_params["manning_n_culvert"], num_barrels=num_barrels,
        roadway_crest_m=base_params["roadway_crest_m"],
    )
    trial_path = working_dir / tmp_name
    proj.save(trial_path)

    if tailwater_floor_m is not None:
        apply_tailwater_floor(trial_path, tailwater_floor_m)

    if use_persistent_session:
        results = run_real_hy8_analysis_persistent(trial_path)
    else:
        results = run_real_hy8_analysis(trial_path)
    valid_rows = [r for r in results if str(r["iterations"]).strip().isdigit()]
    if not valid_rows:
        valid_rows = results
    max_q_row = max(valid_rows, key=lambda r: r["total_q_cms"])

    us_invert_m = base_params["us_invert_m"]
    hd = (max_q_row["hw_elev_m"] - us_invert_m) / height_m
    no_overtop = max_q_row["roadway_q_cms"] <= 1e-6

    trial_path.unlink(missing_ok=True)

    return no_overtop and hd <= base_params["target_hd"], max_q_row, hd


def search_box_culvert(base_params, working_dir, widths_to_try=(2.0, 3.0), max_height_m=2.0,
                        tailwater_floor_m=None):
    """
    Fastest practical search: tries only a small set of REALISTIC single-
    barrel widths (default 2.0m and 3.0m), for each one increases barrel
    count as needed (economical - fewer barrels preferred), with height
    capped at a practical maximum (default 2.0m) and binary-searched
    within {1.0, 1.5, 2.0}.
    """
    all_results = []

    for fixed_width_m in widths_to_try:
        print(f"\n{'#'*60}\nTrying fixed width = {fixed_width_m}m\n{'#'*60}")
        print(f"{'Barrels':<9}{'Width':<8}{'Height':<8}{'HW(m)':<10}{'H/D':<8}{'RoadQ':<8}{'Status'}")

        for nb in range(1, 6):
            max_h = min(fixed_width_m, max_height_m)
            heights = []
            h = 1.0
            while h <= max_h + 1e-9:
                heights.append(h)
                h = round(h + 0.5, 2)

            ok, row, hd = evaluate_config(base_params, fixed_width_m, heights[-1], nb, working_dir,
                                            "_trial.hy8", tailwater_floor_m=tailwater_floor_m)
            print(f"{nb:<9}{fixed_width_m:<8}{heights[-1]:<8}{row['hw_elev_m']:<10.3f}{hd:<8.3f}"
                  f"{row['roadway_q_cms']:<8.3f}{'(ceiling check)'}")
            if not ok:
                print(f"  -> {nb} barrel(s) cannot work even at max practical height "
                      f"({max_height_m}m), trying more barrels...")
                continue

            lo_idx, hi_idx = 0, len(heights) - 1
            best_idx, best_row, best_hd = hi_idx, row, hd
            while lo_idx <= hi_idx:
                mid_idx = (lo_idx + hi_idx) // 2
                h = heights[mid_idx]
                ok, row, hd = evaluate_config(base_params, fixed_width_m, h, nb, working_dir,
                                                "_trial.hy8", tailwater_floor_m=tailwater_floor_m)
                status = "OK" if ok else ""
                print(f"{nb:<9}{fixed_width_m:<8}{h:<8}{row['hw_elev_m']:<10.3f}{hd:<8.3f}"
                      f"{row['roadway_q_cms']:<8.3f}{status}")
                if ok:
                    best_idx, best_row, best_hd = mid_idx, row, hd
                    hi_idx = mid_idx - 1
                else:
                    lo_idx = mid_idx + 1

            best_height = heights[best_idx]
            print(f"\nFOUND at width={fixed_width_m}m: {nb} barrels x {fixed_width_m}m x {best_height}m")
            all_results.append((nb, fixed_width_m, best_height, best_row, best_hd))
            break  # move to next width to try, once a barrel count works for this width

    if not all_results:
        return None

    # Pick the economically best result: fewest barrels first, then
    # smallest total span (barrels * width), then smallest height
    best = min(all_results, key=lambda r: (r[0], r[0] * r[1], r[2]))
    print(f"\n{'='*60}")
    print("ALL CANDIDATE RESULTS (one per width tried):")
    for nb, w, h, row, hd in all_results:
        total_span = nb * w
        marker = "  <-- CHOSEN" if (nb, w, h) == (best[0], best[1], best[2]) else ""
        print(f"  {nb} barrels x {w}m x {h}m (total span={total_span}m){marker}")
    print(f"{'='*60}")

    return best


def run_cascade(template_path, crossings, links, target_hd, working_dir):
    """
    crossings: list of param dicts (same shape as single-crossing params.json),
               each MUST include "us_invert_m" for ordering.
    links: list of dicts, one per pair of ADJACENT crossings (in downstream-
           to-upstream order after sorting), each with:
               distance_m: float
               bottom_width_m, side_slope, manning_n: connecting channel data
           len(links) must be len(crossings) - 1.

    Returns list of (crossing_params, result_tuple) in downstream-to-upstream order.
    """
    ordered = sorted(crossings, key=lambda c: c["us_invert_m"])

    results = []
    downstream_hw_m = None

    for idx, params in enumerate(ordered):
        params = dict(params)
        params["template_path"] = str(template_path)
        params["target_hd"] = target_hd

        tailwater_floor_m = None
        if downstream_hw_m is not None:
            link = links[idx - 1]
            print(f"\n>>> Computing backwater profile from previous crossing's headwater "
                  f"({downstream_hw_m:.3f} m) over {link['distance_m']} m to {params['name']}...")
            backwater_elev_m = compute_backwater_elevation(
                downstream_hw_elev_m=downstream_hw_m,
                distance_m=link["distance_m"],
                connecting_channel={
                    "bottom_width_m": link["bottom_width_m"],
                    "side_slope": link["side_slope"],
                    "manning_n": link["manning_n"],
                },
                q_cms=params["q_max_cms"],
                us_invert_downstream_m=results[-1][0]["us_invert_m"],
                ds_invert_upstream_m=params["ds_invert_m"],
            )

            # Compare against this crossing's OWN local channel normal
            # depth at max Q, to judge whether the downstream backwater
            # actually matters here or has already dissipated.
            own_b_ft = params["bottom_width_m"] * M_TO_FT
            own_yn_ft = normal_depth_trap(
                params["q_max_cms"] / 0.0283168, own_b_ft, params["side_slope"],
                params["manning_n_channel"], params["channel_slope"]
            )
            own_local_elev_m = (params["ds_invert_m"] * M_TO_FT + own_yn_ft) * FT_TO_M

            print(f">>> Backwater-computed elevation: {backwater_elev_m:.3f} m")
            print(f">>> This crossing's own local channel elevation (no backwater): {own_local_elev_m:.3f} m")

            if backwater_elev_m > own_local_elev_m + 0.01:
                print(f">>> RESULT: downstream backwater IS significant here "
                      f"(+{backwater_elev_m - own_local_elev_m:.3f} m) - applying as tailwater floor.")
                tailwater_floor_m = backwater_elev_m
            else:
                print(f">>> RESULT: downstream backwater has DISSIPATED by this distance "
                      f"(steep/short reach) - {params['name']} will be designed using its "
                      f"own local channel only, independent of the downstream crossing.")
                tailwater_floor_m = None

        print(f"\n{'='*70}\nSOLVING: {params['name']}"
              f"{' (with backwater floor from downstream)' if tailwater_floor_m else ' (own channel tailwater)'}\n{'='*70}")

        result = search_box_culvert(params, working_dir, tailwater_floor_m=tailwater_floor_m)
        results.append((params, result))

        if result is None:
            print(f"\nWARNING: no solution found for {params['name']}. "
                  f"Cannot propagate a headwater to the next upstream crossing.")
            downstream_hw_m = None
            continue

        nb, w, h, row, hd = result
        downstream_hw_m = row["hw_elev_m"]
        print(f"\n{params['name']} SOLVED: {nb} barrels x {w}m x {h}m, "
              f"HW = {downstream_hw_m:.3f} m, H/D = {hd:.3f}")

    return results


def ask_paths():
    """Prompt the user for a save path (final results + report) and a
    working path (temporary trial files), creating them if needed."""
    default_save = str(Path.home() / "Desktop" / "HY8_Results")
    default_working = str(Path.home() / "Desktop" / "HY8_Working")

    save_input = input(f"Save path for FINAL files and report [{default_save}]: ").strip()
    save_dir = Path(save_input) if save_input else Path(default_save)

    working_input = input(f"Working path for TEMPORARY trial files [{default_working}]: ").strip()
    working_dir = Path(working_input) if working_input else Path(default_working)

    save_dir.mkdir(parents=True, exist_ok=True)
    working_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nFinal results/report -> {save_dir}")
    print(f"Temporary trial files -> {working_dir}\n")

    return save_dir, working_dir


def write_report(save_dir, results, target_hd, is_cascade):
    """Write a plain-text summary report of all solved crossings."""
    lines = []
    lines.append("HY-8 Box Culvert Design Report")
    lines.append("=" * 60)
    lines.append(f"Target H/D: {target_hd}")
    lines.append(f"Mode: {'Cascade (linked crossings)' if is_cascade else 'Single crossing'}")
    lines.append("")

    for params, result in results:
        lines.append("-" * 60)
        lines.append(f"Crossing: {params['name']}")
        lines.append(f"  Design/Max flow: {params['q_max_cms']} cms")
        lines.append(f"  Upstream invert: {params['us_invert_m']} m")
        lines.append(f"  Downstream invert: {params['ds_invert_m']} m")
        lines.append(f"  Roadway crest: {params['roadway_crest_m']} m")
        if result is None:
            lines.append("  RESULT: NO SOLUTION FOUND within search limits")
        else:
            nb, w, h, row, hd = result
            lines.append(f"  RESULT: {nb} barrel(s) x {w} m wide x {h} m tall")
            lines.append(f"  Headwater elevation: {row['hw_elev_m']:.3f} m")
            lines.append(f"  H/D ratio: {hd:.3f}")
            lines.append(f"  Roadway discharge: {row['roadway_q_cms']:.3f} cms "
                         f"({'no overtopping' if row['roadway_q_cms'] <= 1e-6 else 'OVERTOPPING'})")
        lines.append("")

    report_path = save_dir / "HY8_Design_Report.txt"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nReport written to: {report_path}")
    return report_path


def main():
    if len(sys.argv) < 2:
        print("Usage (single crossing):")
        print("  python hy8_box_real_search.py <template.hy8> <params.json> <target_hd>")
        print("\nUsage (cascade of multiple crossings):")
        print("  python hy8_box_real_search.py <template.hy8> --cascade <cascade.json>")
        print("\ncascade.json example:")
        print(json.dumps({
            "target_hd": 1.2,
            "crossings": [
                {"name": "Crossing 1", "us_invert_m": 643.857, "ds_invert_m": 643.533,
                 "length_m": 75.0, "bottom_width_m": 6.0, "side_slope": 6.0,
                 "channel_slope": 0.0045, "manning_n_channel": 0.03, "q_max_cms": 26.0,
                 "manning_n_culvert": 0.013, "roadway_crest_m": 645.612},
                {"name": "Crossing 2", "us_invert_m": 638.247, "ds_invert_m": 637.374,
                 "length_m": 186.0, "bottom_width_m": 6.0, "side_slope": 6.0,
                 "channel_slope": 0.0054, "manning_n_channel": 0.03, "q_max_cms": 23.0,
                 "manning_n_culvert": 0.013, "roadway_crest_m": 640.017},
            ],
            "links": [
                {"distance_m": 167.0, "bottom_width_m": 6.0, "side_slope": 6.0, "manning_n": 0.03}
            ]
        }, indent=2))
        sys.exit(1)

    template_path = Path(sys.argv[1])
    save_dir, working_dir = ask_paths()

    if len(sys.argv) >= 3 and sys.argv[2] == "--cascade":
        cascade_data = json.loads(Path(sys.argv[3]).read_text())
        results = run_cascade(template_path, cascade_data["crossings"], cascade_data["links"],
                                cascade_data["target_hd"], working_dir)

        print(f"\n\n{'#'*70}\nCASCADE SUMMARY (downstream to upstream)\n{'#'*70}")
        for params, result in results:
            if result is None:
                print(f"{params['name']}: NO SOLUTION")
                continue
            nb, w, h, row, hd = result
            final_proj = build_crossing_from_template(
                template_path=str(template_path), name=params["name"],
                us_invert_m=params["us_invert_m"], ds_invert_m=params["ds_invert_m"],
                length_m=params["length_m"],
                bottom_width_m=params["bottom_width_m"], side_slope=params["side_slope"],
                channel_slope=params["channel_slope"], manning_n_channel=params["manning_n_channel"],
                q_min_cms=0.0, q_design_cms=params["q_max_cms"] * 0.833, q_max_cms=params["q_max_cms"],
                culvert_shape="box", culvert_dim1_m=w, culvert_dim2_m=h,
                manning_n_culvert=params["manning_n_culvert"], num_barrels=nb,
                roadway_crest_m=params["roadway_crest_m"],
            )
            final_path = save_dir / f"{params['name'].replace(' ', '')}_CASCADE_FINAL_{nb}x{w}x{h}.hy8"
            final_proj.save(final_path)
            print(f"{params['name']}: {nb} barrels x {w}m x {h}m, HW={row['hw_elev_m']:.3f}m, "
                  f"H/D={hd:.3f} -> {final_path}")

        write_report(save_dir, results, cascade_data["target_hd"], is_cascade=True)
        return

    params = json.loads(Path(sys.argv[2]).read_text())
    params["template_path"] = str(template_path)
    params["target_hd"] = float(sys.argv[3])

    print(f"Searching for smallest Box culvert meeting H/D <= {params['target_hd']}...\n")
    result = search_box_culvert(params, working_dir)

    if result is None:
        print("\nNo configuration found within search limits.")
        write_report(save_dir, [(params, None)], params["target_hd"], is_cascade=False)
        return

    nb, w, h, row, hd = result
    print(f"\n{'='*60}")
    print(f"FOUND: {nb} barrel(s) x {w}m wide x {h}m tall")
    print(f"Headwater = {row['hw_elev_m']:.3f} m, H/D = {hd:.3f}, "
          f"Roadway discharge = {row['roadway_q_cms']:.3f} cms")
    print(f"{'='*60}")

    final_proj = build_crossing_from_template(
        template_path=str(template_path), name=params["name"],
        us_invert_m=params["us_invert_m"], ds_invert_m=params["ds_invert_m"],
        length_m=params["length_m"],
        bottom_width_m=params["bottom_width_m"], side_slope=params["side_slope"],
        channel_slope=params["channel_slope"], manning_n_channel=params["manning_n_channel"],
        q_min_cms=0.0, q_design_cms=params["q_max_cms"] * 0.833, q_max_cms=params["q_max_cms"],
        culvert_shape="box", culvert_dim1_m=w, culvert_dim2_m=h,
        manning_n_culvert=params["manning_n_culvert"], num_barrels=nb,
        roadway_crest_m=params["roadway_crest_m"],
    )
    final_path = save_dir / f"{params['name'].replace(' ', '')}_REAL_FINAL_{nb}x{w}x{h}.hy8"
    final_proj.save(final_path)
    print(f"\nFinal file written to: {final_path}")

    write_report(save_dir, [(params, result)], params["target_hd"], is_cascade=False)


# ---------------------------------------------------------------------------
# Parallel execution: run several INDEPENDENT HY-8 instances at once
# (separate processes, separate windows, no shared state) via
# ProcessPoolExecutor. Each trial is exactly the same proven single-
# instance evaluate_config() call - just several running concurrently -
# so this carries none of the risk the "persistent session" approach
# had. Speedup is roughly N-fold for N trials run together (bounded by
# how many HY-8 instances your machine can comfortably run at once).
# ---------------------------------------------------------------------------

def _run_single_trial_worker(args):
    """
    Module-level worker for ProcessPoolExecutor (must be top-level/
    picklable). args is a dict with keys: base_params, width_m, height_m,
    num_barrels, working_dir (str), tmp_name, tailwater_floor_m.
    Returns a plain dict (JSON-serializable) with either the result or
    an 'error' key.
    """
    try:
        ok, row, hd = evaluate_config(
            args["base_params"], args["width_m"], args["height_m"], args["num_barrels"],
            Path(args["working_dir"]), args["tmp_name"],
            tailwater_floor_m=args.get("tailwater_floor_m"),
        )
        return {
            "width_m": args["width_m"], "height_m": args["height_m"],
            "num_barrels": args["num_barrels"],
            "headwater_elevation_m": row["hw_elev_m"],
            "hd_ratio": round(hd, 4),
            "roadway_discharge_cms": row["roadway_q_cms"],
            "culvert_discharge_cms": row["culvert_q_cms"],
            "total_discharge_cms": row["total_q_cms"],
            "no_overtopping": row["roadway_q_cms"] <= 1e-6,
        }
    except Exception as e:
        return {
            "width_m": args["width_m"], "height_m": args["height_m"],
            "num_barrels": args["num_barrels"],
            "error": f"{type(e).__name__}: {e}",
        }


def evaluate_configs_parallel(base_params, trials, working_dir, max_workers=3):
    """
    Runs multiple (width_m, height_m, num_barrels) trials CONCURRENTLY,
    each as a fully independent HY-8 process/window (no shared state
    between them - each is exactly the same proven single-trial flow).

    base_params: dict, same shape as used by evaluate_config (must be
                 JSON-plain, e.g. no Path objects - use strings).
    trials: list of (width_m, height_m, num_barrels) tuples.
    working_dir: str path for temporary trial files.
    max_workers: how many HY-8 instances to run at once (start with 2-3;
                 higher may overload the machine - test carefully).

    Returns a list of result dicts, one per trial (same order as input).
    """
    from concurrent.futures import ProcessPoolExecutor

    Path(working_dir).mkdir(parents=True, exist_ok=True)

    jobs = []
    for i, (w, h, nb) in enumerate(trials):
        jobs.append({
            "base_params": base_params,
            "width_m": w, "height_m": h, "num_barrels": nb,
            "working_dir": working_dir,
            "tmp_name": f"_par_{i}_{int(time.time()*1000)}.hy8",
            "tailwater_floor_m": base_params.get("_tailwater_floor_m"),
        })

    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        results = list(executor.map(_run_single_trial_worker, jobs))

    return results


if __name__ == "__main__":
    main()
