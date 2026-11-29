r"""
hy8-bridge: MCP server exposing the headless HY-8 hydraulics toolkit
=========================================================================
Wraps hy8_file_editor.py, hy8_hydraulics.py, hy8_headless_optimize.py, and
hy8_cascade_optimize.py as MCP tools, so Claude can call them directly
from the conversation instead of you running Python scripts by hand.

Matches the same local-MCP-server pattern as icm-bridge / hechms-bridge:
a Python process exposing tool functions over MCP, registered in your
Claude Desktop config.

Setup:
    1. Keep all the hy8_*.py files from this folder together in the
       SAME folder as this file.
    2. pip install -r requirements.txt  (ideally in a dedicated venv)
    3. Add to your Claude Desktop config (see bottom of this docstring
       for the JSON snippet).
    4. Restart Claude Desktop. The tools below become available as
       mcp__<server-id>__<tool_name>.

Tools exposed:
    hy8_get_field            - read any keyword's value from a .hy8 file
    hy8_set_field             - write a new value for a keyword, save as new file
    hy8_optimize_single       - headless single-crossing size optimization
    hy8_optimize_cascade      - headless multi-crossing cascade optimization
    hy8_list_shape_options    - list valid shape/material/inlet_edge combos

Claude Desktop config snippet (adjust paths to match your machine):
{
  "mcpServers": {
    "hy8-bridge": {
      "command": "C:\\path\\to\\venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\hy8-bridge\\hy8_mcp_server.py"]
    }
  }
}
"""

import sys
import os
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from hy8_file_editor import Hy8File
import hy8_hydraulics as hyd
from hy8_headless_optimize import (
    load_project_params, evaluate_size, snap_to_standard, write_final_design,
    optimize_headless,
)
from hy8_cascade_optimize import optimize_cascade
from hy8_box_real_search import evaluate_config as _evaluate_box_real_config
from hy8_box_real_search import close_session as _close_hy8_session
from hy8_box_real_search import evaluate_configs_parallel as _evaluate_configs_parallel

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    print("MCP package not installed. Run: pip install -r requirements.txt",
          file=sys.stderr)
    sys.exit(1)


mcp = FastMCP("hy8-bridge")


@mcp.tool()
def hy8_get_field(path: str, keyword: str, occurrence: int = 0) -> str:
    """
    Read the raw value tokens for a given keyword from a .hy8 project
    file (e.g. keyword='BARRELDATA'). Values are returned as stored in
    the file (feet/cfs internally, regardless of the project's display
    units).
    """
    proj = Hy8File.load(path)
    values = proj.get_field(keyword, occurrence)
    return json.dumps({"keyword": keyword, "values": values})


@mcp.tool()
def hy8_set_field(path: str, keyword: str, values: list, output_path: str,
                    occurrence: int = 0) -> str:
    """
    Set a keyword's values in a .hy8 file and save the result as a NEW
    file at output_path (never overwrites the input). Values should be
    given in the file's native units (feet/cfs).
    """
    proj = Hy8File.load(path)
    proj.set_field(keyword, values, occurrence)
    proj.save(output_path)
    return json.dumps({"status": "ok", "output_path": output_path})


@mcp.tool()
def hy8_list_shape_options() -> str:
    """
    List every valid (shape, material, inlet_edge) combination supported
    by the headless HDS-5 hydraulics engine.
    """
    combos = []
    for (shape, material, inlet_edge), (K, M, c, Y, Ke) in sorted(hyd.INLET_COEFFICIENTS.items()):
        combos.append({
            "shape": shape, "material": material, "inlet_edge": inlet_edge,
            "entrance_loss_coefficient_ke": Ke,
        })
    return json.dumps(combos, indent=2)


def _optimize_box_wrapper(path, target_hd, material, inlet_edge, min_h_m, max_h_m, box_width_m):
    params = load_project_params(path)
    us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M
    lo, hi = min_h_m, max_h_m
    best_val, best_hd = None, None
    for _ in range(40):
        mid_m = (lo + hi) / 2.0
        dim1_ft, dim2_ft = box_width_m * hyd.M_TO_FT, mid_m * hyd.M_TO_FT
        hw_elev_ft, controlling, overtops = evaluate_size(params, "box", material, inlet_edge, dim1_ft, dim2_ft)
        hw_elev_m = hw_elev_ft * hyd.FT_TO_M
        hd_ratio = (hw_elev_m - us_invert_m) / mid_m
        meets = (hd_ratio <= target_hd) and not overtops
        if meets:
            best_val, best_hd = mid_m, hd_ratio
            hi = mid_m
        else:
            lo = mid_m
        if (hi - lo) < 0.001:
            break
    return best_val, best_hd, params


@mcp.tool()
def hy8_build_crossing(template_path: str, output_path: str,
                         shape: str, material: str, inlet_edge: str,
                         bottom_width_m: float, side_slope: float, channel_slope: float,
                         manning_n_channel: float, q_max_cms: float,
                         us_invert_m: float, ds_invert_m: float, length_m: float,
                         roadway_crest_m: float, manning_n_culvert: float,
                         num_barrels: int = 1, box_width_m: float = None,
                         q_min_cms: float = 0.0, q_design_cms: float = None) -> str:
    """
    Build a complete, HY-8-loadable .hy8 crossing file from a REAL template
    project (preserves all required sections: scour, energy dissipation,
    GUIDs, etc.) while overriding the channel/discharge/culvert/roadway
    data with the values given here. Also recomputes the embedded tailwater
    rating curve via Manning's equation for the new channel geometry, so
    the result stays physically consistent.

    shape: "circular" or "box". box_width_m required if shape="box"
           (the fixed span; the culvert HEIGHT is what optimizers solve for).
    q_design_cms: defaults to q_max_cms * 0.833 if not given (matches
                  typical design/max flow ratio).

    Use this to turn user-provided crossing data (channel geometry,
    discharge, culvert size/shape, invert elevations, roadway crest) into
    a real .hy8 file, then pass the output_path into hy8_optimize_single
    or hy8_optimize_cascade.
    """
    sys.path.insert(0, str(Path(__file__).parent))
    from hy8_generate_example_crossings import build_crossing_from_template

    if shape == "box" and box_width_m is None:
        return json.dumps({"error": "box_width_m is required when shape='box'"})

    if q_design_cms is None:
        q_design_cms = q_max_cms * 0.833

    # culvert_dim1/dim2 are placeholders here (a starting guess); the
    # optimizer tools overwrite BARRELDATA with the solved size afterward.
    if shape == "circular":
        culvert_dim1_m, culvert_dim2_m = 1.0, None
    else:
        culvert_dim1_m, culvert_dim2_m = box_width_m, 1.0

    proj = build_crossing_from_template(
        template_path=template_path, name="Crossing 1",
        us_invert_m=us_invert_m, ds_invert_m=ds_invert_m, length_m=length_m,
        bottom_width_m=bottom_width_m, side_slope=side_slope,
        channel_slope=channel_slope, manning_n_channel=manning_n_channel,
        q_min_cms=q_min_cms, q_design_cms=q_design_cms, q_max_cms=q_max_cms,
        culvert_shape=shape, culvert_dim1_m=culvert_dim1_m, culvert_dim2_m=culvert_dim2_m,
        manning_n_culvert=manning_n_culvert, num_barrels=num_barrels,
        roadway_crest_m=roadway_crest_m,
    )
    proj.save(output_path)

    return json.dumps({"status": "ok", "output_path": output_path})


@mcp.tool()
def hy8_optimize_single(path: str, target_hd: float, shape: str = "circular",
                          material: str = "concrete", inlet_edge: str = "square_edge_headwall",
                          min_size_m: float = 0.3, max_size_m: float = 5.0,
                          box_width_m: float = None) -> str:
    """
    Headless optimization for ONE culvert crossing: finds the smallest
    standard commercial size (diameter for circular, height for box with
    fixed box_width_m) whose H/D ratio at design/max discharge meets
    target_hd, using pure HDS-5 hydraulic equations (no HY-8 GUI
    automation - runs in milliseconds).

    Writes the final winning design as a new .hy8 file next to the
    input and returns its path along with the resulting H/D and
    headwater elevation. Open that ONE output file in HY-8 and run its
    analysis once to visually confirm before treating it as final.

    shape: "circular" or "box"
    box_width_m: REQUIRED if shape="box"
    """
    if shape == "box" and box_width_m is None:
        return json.dumps({"error": "box_width_m is required when shape='box'"})

    if shape == "circular":
        best_val, best_hd, params = optimize_headless(
            path, target_hd, shape, material, inlet_edge, min_size_m, max_size_m
        )
    else:
        best_val, best_hd, params = _optimize_box_wrapper(
            path, target_hd, material, inlet_edge, min_size_m, max_size_m, box_width_m
        )

    if best_val is None:
        return json.dumps({
            "status": "no_solution",
            "message": f"No size in [{min_size_m}, {max_size_m}] m meets target H/D "
                       f"<= {target_hd} (or roadway overtops). Try widening the range."
        })

    standard_val = snap_to_standard(best_val, shape)
    out_path = write_final_design(path, shape, standard_val, box_width_m)

    if shape == "circular":
        dim1_ft, dim2_ft = standard_val * hyd.M_TO_FT, None
    else:
        dim1_ft, dim2_ft = box_width_m * hyd.M_TO_FT, standard_val * hyd.M_TO_FT

    hw_elev_ft, controlling, overtops = evaluate_size(params, shape, material, inlet_edge, dim1_ft, dim2_ft)
    us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M
    hd_at_standard = (hw_elev_ft * hyd.FT_TO_M - us_invert_m) / standard_val

    return json.dumps({
        "status": "ok",
        "continuous_min_size_m": round(best_val, 4),
        "standard_size_m": standard_val,
        "hd_ratio_at_standard_size": round(hd_at_standard, 4),
        "headwater_elevation_m": round(hw_elev_ft * hyd.FT_TO_M, 4),
        "controlling_condition": controlling,
        "overtopping": overtops,
        "output_file": str(out_path),
        "note": "Open this file in HY-8 once and run its analysis to confirm before final use.",
    })


@mcp.tool()
def hy8_optimize_cascade(crossings: list, target_hd: float) -> str:
    """
    Headless optimization for a SERIES of culvert crossings in cascade:
    orders them downstream-first (by upstream invert elevation), designs
    the most-downstream crossing using its own channel tailwater curve,
    then for each crossing moving upstream uses the previously-solved
    (downstream) crossing's headwater elevation as a floor on this
    crossing's tailwater.

    crossings: a list of crossing definition objects, each with keys:
        path, shape ("circular"|"box"), material, inlet,
        min_size_m, max_size_m, us_invert_m, box_width_m (only if shape="box")
    """
    results = optimize_cascade(crossings, target_hd)

    output = []
    for c, r in zip(crossings, results):
        if r is None:
            output.append({"path": c["path"], "status": "no_solution"})
        else:
            output.append({
                "path": c["path"],
                "status": "ok",
                "standard_size_m": r["standard_size_m"],
                "hd_ratio": round(r["hd_ratio"], 4),
                "headwater_elevation_m": round(r["hw_elevation_m"], 4),
                "output_file": str(r["output_file"]),
            })

    return json.dumps(output, indent=2)


@mcp.tool()
def hy8_evaluate_box_config(template_path: str, name: str, us_invert_m: float, ds_invert_m: float,
                              length_m: float, bottom_width_m: float, side_slope: float,
                              channel_slope: float, manning_n_channel: float, q_max_cms: float,
                              manning_n_culvert: float, roadway_crest_m: float,
                              width_m: float, height_m: float, num_barrels: int,
                              working_dir: str, tailwater_floor_m: float = None) -> str:
    """
    Runs ONE real HY-8 GUI automation trial for a Box culvert with the
    given exact configuration (width, height, barrel count) and returns
    the REAL result (headwater elevation, H/D, roadway overtopping
    discharge) read directly from HY-8's own analysis.

    Takes ~20-25 seconds (opens and closes HY-8 once). Call this
    REPEATEDLY with different width/height/num_barrels values - Claude
    orchestrates the search (e.g. binary search or linear interpolation
    between two known points) by calling this tool multiple times in a
    row, so no long-running blocking automation runs on the MCP server
    (avoiding timeout risk) and no CMD/terminal use is needed on your end.

    tailwater_floor_m: optional, used for cascade linking - forces the
    embedded tailwater rating curve to never show an elevation below
    this value (e.g. a downstream crossing's backwater-adjusted headwater).

    working_dir: folder for the temporary trial .hy8/.rtf files (created
    if it doesn't exist).
    """
    base_params = {
        "template_path": template_path, "name": name,
        "us_invert_m": us_invert_m, "ds_invert_m": ds_invert_m, "length_m": length_m,
        "bottom_width_m": bottom_width_m, "side_slope": side_slope,
        "channel_slope": channel_slope, "manning_n_channel": manning_n_channel,
        "q_max_cms": q_max_cms, "manning_n_culvert": manning_n_culvert,
        "roadway_crest_m": roadway_crest_m,
        "target_hd": 999,  # placeholder - Claude compares hd/overtopping itself; this
                            # is only needed because evaluate_config() references it
                            # internally for a pass/fail flag we don't use here.
    }
    wdir = Path(working_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    tmp_name = f"_eval_{int(width_m*100)}_{int(height_m*100)}_{num_barrels}.hy8"
    ok, row, hd = _evaluate_box_real_config(
        base_params, width_m, height_m, num_barrels, wdir, tmp_name,
        tailwater_floor_m=tailwater_floor_m
    )

    return json.dumps({
        "meets_target": None,  # caller (Claude) compares hd/roadway_q against its own target_hd
        "width_m": width_m, "height_m": height_m, "num_barrels": num_barrels,
        "headwater_elevation_m": row["hw_elev_m"],
        "hd_ratio": round(hd, 4),
        "roadway_discharge_cms": row["roadway_q_cms"],
        "culvert_discharge_cms": row["culvert_q_cms"],
        "total_discharge_cms": row["total_q_cms"],
        "no_overtopping": row["roadway_q_cms"] <= 1e-6,
    }, indent=2)


@mcp.tool()
def hy8_evaluate_box_config_fast(template_path: str, name: str, us_invert_m: float, ds_invert_m: float,
                              length_m: float, bottom_width_m: float, side_slope: float,
                              channel_slope: float, manning_n_channel: float, q_max_cms: float,
                              manning_n_culvert: float, roadway_crest_m: float,
                              width_m: float, height_m: float, num_barrels: int,
                              working_dir: str, tailwater_floor_m: float = None) -> str:
    """
    FASTER variant of hy8_evaluate_box_config: reuses ONE persistent HY-8
    instance across calls (opens each new trial via File > Open instead
    of relaunching the whole application), saving the process-launch
    overhead on every call after the first.

    Call this REPEATEDLY just like hy8_evaluate_box_config, in the same
    orchestration pattern (Claude decides the next width/height/barrels
    to try based on previous results). When you're done with a batch of
    trials, call hy8_close_session() to close HY-8 and free it up (e.g.
    before switching to a different crossing/project, or when finished).

    Same parameters and return format as hy8_evaluate_box_config.
    """
    base_params = {
        "template_path": template_path, "name": name,
        "us_invert_m": us_invert_m, "ds_invert_m": ds_invert_m, "length_m": length_m,
        "bottom_width_m": bottom_width_m, "side_slope": side_slope,
        "channel_slope": channel_slope, "manning_n_channel": manning_n_channel,
        "q_max_cms": q_max_cms, "manning_n_culvert": manning_n_culvert,
        "roadway_crest_m": roadway_crest_m,
        "target_hd": 999,
    }
    wdir = Path(working_dir)
    wdir.mkdir(parents=True, exist_ok=True)

    tmp_name = f"_eval_{int(width_m*100)}_{int(height_m*100)}_{num_barrels}.hy8"
    ok, row, hd = _evaluate_box_real_config(
        base_params, width_m, height_m, num_barrels, wdir, tmp_name,
        tailwater_floor_m=tailwater_floor_m, use_persistent_session=True
    )

    return json.dumps({
        "meets_target": None,
        "width_m": width_m, "height_m": height_m, "num_barrels": num_barrels,
        "headwater_elevation_m": row["hw_elev_m"],
        "hd_ratio": round(hd, 4),
        "roadway_discharge_cms": row["roadway_q_cms"],
        "culvert_discharge_cms": row["culvert_q_cms"],
        "total_discharge_cms": row["total_q_cms"],
        "no_overtopping": row["roadway_q_cms"] <= 1e-6,
    }, indent=2)


@mcp.tool()
def hy8_close_session() -> str:
    """
    Closes the persistent HY-8 session opened by
    hy8_evaluate_box_config_fast, if one is open. Call this when done
    with a batch of fast trials (e.g. before moving to a different
    crossing, or at the end of a design session) to free up HY-8.
    """
    _close_hy8_session()
    return json.dumps({"status": "ok", "message": "Session closed (if one was open)."})


@mcp.tool()
def hy8_evaluate_box_configs_parallel(template_path: str, name: str, us_invert_m: float,
                              ds_invert_m: float, length_m: float, bottom_width_m: float,
                              side_slope: float, channel_slope: float, manning_n_channel: float,
                              q_max_cms: float, manning_n_culvert: float, roadway_crest_m: float,
                              trials: list, working_dir: str, max_workers: int = 3,
                              tailwater_floor_m: float = None) -> str:
    """
    Runs MULTIPLE Box culvert trials CONCURRENTLY (each a fully
    independent, real HY-8 GUI automation instance - separate process
    and window, no shared state), instead of one at a time. Roughly
    N-fold faster than calling hy8_evaluate_box_config N times in a row,
    bounded by how many HY-8 instances your machine can run smoothly at
    once (start with max_workers=2 or 3).

    trials: a list of [width_m, height_m, num_barrels] triples to test,
    e.g. [[2.0, 2.0, 3], [2.0, 2.0, 4], [2.0, 2.0, 5]] to test 3, 4, and
    5 barrels all at once.

    Takes roughly as long as the SLOWEST individual trial (all trials in
    a batch run at the same time), not the sum of all of them. If you
    have more trials than max_workers, they're processed in waves.

    Returns a list of results, one per trial (same order as input),
    each with the same fields as hy8_evaluate_box_config.
    """
    base_params = {
        "template_path": template_path, "name": name,
        "us_invert_m": us_invert_m, "ds_invert_m": ds_invert_m, "length_m": length_m,
        "bottom_width_m": bottom_width_m, "side_slope": side_slope,
        "channel_slope": channel_slope, "manning_n_channel": manning_n_channel,
        "q_max_cms": q_max_cms, "manning_n_culvert": manning_n_culvert,
        "roadway_crest_m": roadway_crest_m,
        "target_hd": 999,
        "_tailwater_floor_m": tailwater_floor_m,
    }

    trial_tuples = [(t[0], t[1], t[2]) for t in trials]

    results = _evaluate_configs_parallel(base_params, trial_tuples, working_dir,
                                           max_workers=max_workers)

    return json.dumps(results, indent=2)


@mcp.tool()
def hy8_debug_environment() -> str:
    """
    Diagnostic tool: reports exactly what the hy8-bridge server process
    sees - which file resolve_hy8_exe() actually loads from, what it
    returns, and relevant environment info. Use this to debug
    'Could not auto-detect HY-8 installation' errors.
    """
    import hy8_full_export as hfe_module

    info = {
        "hy8_full_export_file_loaded_from": hfe_module.__file__,
        "sys_path_first_5": sys.path[:5],
        "HY8_EXE_PATH_env_var": os.environ.get("HY8_EXE_PATH"),
        "ProgramFiles_env_var": os.environ.get("ProgramFiles"),
        "ProgramFilesx86_env_var": os.environ.get("ProgramFiles(x86)"),
        "python_executable": sys.executable,
    }

    try:
        resolved = hfe_module.resolve_hy8_exe()
        info["resolve_hy8_exe_result"] = str(resolved) if resolved else None
    except Exception as e:
        info["resolve_hy8_exe_error"] = f"{type(e).__name__}: {e}"

    try:
        installs = hfe_module.find_hy8_installs()
        info["find_hy8_installs_result"] = [(f"{v[0]}.{v[1]}", str(p)) for v, p in installs]
    except Exception as e:
        info["find_hy8_installs_error"] = f"{type(e).__name__}: {e}"

    return json.dumps(info, indent=2)


if __name__ == "__main__":
    mcp.run()
