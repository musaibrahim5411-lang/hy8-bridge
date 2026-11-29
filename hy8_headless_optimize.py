r"""
HY-8 Headless Diameter/Size Optimizer (Generalized)
=======================================================
Reads a .hy8 project file directly, runs the HDS-5 hydraulic equations in
pure Python (no HY-8 automation, no opening the software), and finds the
smallest standard culvert size meeting your target H/D ratio at the
design/max discharge. Only writes the FINAL winning .hy8 file - you open
that ONE file in HY-8 yourself to confirm.

Supports circular and rectangular box culverts, concrete or CMP, various
inlet edge configurations. You MUST specify shape/material/inlet-edge
explicitly (run with --list-shapes to see all valid combinations) since
these aren't reliably auto-detectable from the .hy8 file's numeric codes.

Requires: hy8_file_editor.py, hy8_hydraulics.py (same folder).

Usage (circular):
    python hy8_headless_optimize.py PROJECT.hy8 TARGET_HD \
        --shape circular --material concrete --inlet square_edge_headwall \
        [--min-d 0.3] [--max-d 5.0]

Usage (box - fixed width, solving for height):
    python hy8_headless_optimize.py PROJECT.hy8 TARGET_HD \
        --shape box --material concrete --inlet wingwall_90_15 \
        --box-width 3.0 [--min-d 0.3] [--max-d 4.0]

    (For box culverts, --min-d/--max-d bound the RISE/height being solved
    for; --box-width sets the fixed span.)

List valid shape/material/inlet combinations:
    python hy8_headless_optimize.py --list-shapes
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from hy8_file_editor import Hy8File
import hy8_hydraulics as hyd

STANDARD_DIAMETERS_M = [
    0.3, 0.375, 0.45, 0.6, 0.75, 0.9, 1.05, 1.2, 1.35, 1.5,
    1.65, 1.8, 2.1, 2.4, 2.7, 3.0, 3.3, 3.6, 4.0, 4.5, 5.0,
]

STANDARD_BOX_HEIGHTS_M = [
    0.6, 0.75, 0.9, 1.05, 1.2, 1.35, 1.5, 1.65, 1.8, 2.1, 2.4, 2.7, 3.0, 3.3, 3.6,
]


def snap_to_standard(value_m, shape):
    table = STANDARD_DIAMETERS_M if shape == "circular" else STANDARD_BOX_HEIGHTS_M
    for d in table:
        if d >= value_m:
            return d
    return table[-1]


def parse_tw_rating_curve(proj):
    """
    Parse the DETAILED tailwater rating curve from the raw .hy8 lines -
    the tab-indented block:
        RATINGCURVE
        NUMPOINTS n
        FLOW <value>
        ELEVATION <value>
        VELOCITY <value>
        ...
        END RATINGCURVE
    This covers the FULL design discharge range and is what actually
    governs tailwater during analysis (NOT the shorter "TWRATINGCURVE"
    summary table elsewhere in the file).
    Returns a list of (elevation_ft, flow_cfs, velocity_fps) tuples.
    """
    lines = proj.lines
    points = []
    in_block = False
    pending = {}
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped == "RATINGCURVE":
            in_block = True
            pending = {}
            continue
        if stripped == "END RATINGCURVE":
            in_block = False
            continue
        if not in_block:
            continue
        if stripped.startswith("NUMPOINTS"):
            continue
        if stripped.startswith("FLOW"):
            pending["flow"] = float(stripped.split()[1])
        elif stripped.startswith("ELEVATION"):
            pending["elevation"] = float(stripped.split()[1])
        elif stripped.startswith("VELOCITY"):
            pending["velocity"] = float(stripped.split()[1])
            if "flow" in pending and "elevation" in pending:
                points.append((pending["elevation"], pending["flow"], pending["velocity"]))
            pending = {}

    if not points:
        raise RuntimeError(
            "Could not find a 'RATINGCURVE ... END RATINGCURVE' block in the "
            "project file. Check the .hy8 file structure."
        )
    return points


def load_project_params(hy8_path):
    """Extract all hydraulic parameters needed from the .hy8 file (feet/cfs)."""
    proj = Hy8File.load(hy8_path)

    invert = proj.get_field("INVERTDATA")
    us_invert_ft = float(invert[1])
    length_ft = float(invert[2])
    ds_invert_ft = float(invert[3])

    barrel = proj.get_field("BARRELDATA")
    manning_n = float(barrel[2])

    num_barrels = int(proj.get_field("NUMBEROFBARRELS")[0])

    discharge_range = proj.get_field("DISCHARGERANGE")
    q_max_cfs = float(discharge_range[2])  # [min, design, max]

    roadway_crest = None
    try:
        roadway_data = proj.get_field("ROADWAYSECDATA")
        if len(roadway_data) >= 2:
            roadway_crest = float(roadway_data[1])
    except KeyError:
        pass

    tw_curve = parse_tw_rating_curve(proj)

    return {
        "us_invert_ft": us_invert_ft,
        "ds_invert_ft": ds_invert_ft,
        "length_ft": length_ft,
        "manning_n": manning_n,
        "num_barrels": num_barrels,
        "q_max_cfs": q_max_cfs,
        "tw_curve": tw_curve,
        "roadway_crest_ft": roadway_crest,
    }


def evaluate_size(params, shape, material, inlet_edge, dim1_ft, dim2_ft):
    tw_elev_ft = hyd.interpolate_tailwater(params["tw_curve"], params["q_max_cfs"])

    hw_elev_ft, controlling = hyd.governing_headwater_elevation(
        shape=shape, material=material, inlet_edge=inlet_edge,
        Q_total_cfs=params["q_max_cfs"],
        num_barrels=params["num_barrels"],
        dim1_ft=dim1_ft, dim2_ft=dim2_ft,
        length_ft=params["length_ft"],
        manning_n=params["manning_n"],
        us_invert_ft=params["us_invert_ft"],
        ds_invert_ft=params["ds_invert_ft"],
        tailwater_elev_ft=tw_elev_ft,
    )

    overtops = params["roadway_crest_ft"] is not None and hw_elev_ft > params["roadway_crest_ft"]
    return hw_elev_ft, controlling, overtops


def optimize_headless(hy8_path, target_hd, shape, material, inlet_edge,
                       min_val_m, max_val_m, box_width_m=None,
                       max_iterations=40, tolerance_m=0.001):
    params = load_project_params(hy8_path)
    us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M

    lo, hi = min_val_m, max_val_m
    best_val, best_hd = None, None

    print(f"{'Iter':<5}{'Size (m)':<10}{'HW elev (m)':<14}{'H/D':<10}{'Controls':<10}{'Overtop?'}")

    for i in range(max_iterations):
        mid_m = (lo + hi) / 2.0

        if shape == "circular":
            dim1_ft, dim2_ft = mid_m * hyd.M_TO_FT, None
        else:  # box: mid_m is the RISE (height); width is fixed
            dim1_ft, dim2_ft = box_width_m * hyd.M_TO_FT, mid_m * hyd.M_TO_FT

        hw_elev_ft, controlling, overtops = evaluate_size(
            params, shape, material, inlet_edge, dim1_ft, dim2_ft
        )
        hw_elev_m = hw_elev_ft * hyd.FT_TO_M
        hd_ratio = (hw_elev_m - us_invert_m) / mid_m

        print(f"{i+1:<5}{mid_m:<10.4f}{hw_elev_m:<14.4f}{hd_ratio:<10.4f}{controlling:<10}{overtops}")

        meets_target = (hd_ratio <= target_hd) and not overtops
        if meets_target:
            best_val, best_hd = mid_m, hd_ratio
            hi = mid_m
        else:
            lo = mid_m

        if (hi - lo) < tolerance_m:
            break

    return best_val, best_hd, params


def write_final_design(hy8_path, shape, value_m, box_width_m=None):
    proj = Hy8File.load(hy8_path)
    old_barrel = proj.get_field("BARRELDATA")
    manning_top = float(old_barrel[2])
    manning_bottom = float(old_barrel[3])

    if shape == "circular":
        d_ft = value_m * hyd.M_TO_FT
        proj.set_field("BARRELDATA", [d_ft, d_ft, manning_top, manning_bottom])
        suffix = f"{value_m:.2f}m_dia"
    else:
        width_ft = box_width_m * hyd.M_TO_FT
        height_ft = value_m * hyd.M_TO_FT
        proj.set_field("BARRELDATA", [width_ft, height_ft, manning_top, manning_bottom])
        suffix = f"{box_width_m:.2f}x{value_m:.2f}m"

    out_path = Path(hy8_path).parent / f"{Path(hy8_path).stem}_OPTIMIZED_{suffix}.hy8"
    proj.save(out_path)
    return out_path


def main():
    args = sys.argv[1:]

    if "--list-shapes" in args:
        print("Valid shape/material/inlet_edge combinations:")
        hyd.list_valid_combinations()
        return

    if len(args) < 2:
        print(__doc__)
        sys.exit(1)

    hy8_path = Path(args[0])
    target_hd = float(args[1])

    def get_opt(name, default=None, cast=str):
        if name in args:
            idx = args.index(name)
            return cast(args[idx + 1])
        return default

    shape = get_opt("--shape", "circular").lower()
    material = get_opt("--material", "concrete").lower()
    inlet_edge = get_opt("--inlet", "square_edge_headwall").lower()
    min_d = get_opt("--min-d", 0.3, float)
    max_d = get_opt("--max-d", 5.0, float)
    box_width_m = get_opt("--box-width", None, float)

    if shape == "box" and box_width_m is None:
        print("ERROR: --box-width required when --shape box")
        sys.exit(1)

    if not hy8_path.exists():
        print(f"ERROR: project file not found: {hy8_path}")
        sys.exit(1)

    try:
        hyd.get_coefficients(shape, material, inlet_edge)
    except KeyError as e:
        print(str(e))
        sys.exit(1)

    print(f"Headless optimization for: {hy8_path}")
    print(f"Shape={shape}, Material={material}, Inlet={inlet_edge}")
    print(f"Target H/D <= {target_hd}, search range [{min_d}, {max_d}] m\n")

    best_val, best_hd, params = optimize_headless(
        hy8_path, target_hd, shape, material, inlet_edge, min_d, max_d, box_width_m
    )

    if best_val is None:
        print("\nWARNING: no size in range satisfies target H/D (and no overtopping). "
              "Try widening the search range.")
        return

    standard_val = snap_to_standard(best_val, shape)
    print(f"\n{'='*70}")
    print(f"RESULT: minimum continuous size = {best_val:.4f} m (H/D = {best_hd:.4f})")
    print(f"Nearest standard commercial size >= that: {standard_val} m")
    print(f"{'='*70}")

    if shape == "circular":
        dim1_ft, dim2_ft = standard_val * hyd.M_TO_FT, None
    else:
        dim1_ft, dim2_ft = box_width_m * hyd.M_TO_FT, standard_val * hyd.M_TO_FT

    hw_elev_ft_std, controlling_std, overtops_std = evaluate_size(
        params, shape, material, inlet_edge, dim1_ft, dim2_ft
    )
    us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M
    hd_std = (hw_elev_ft_std * hyd.FT_TO_M - us_invert_m) / standard_val
    print(f"\nAt standard size {standard_val} m: H/D = {hd_std:.4f}, "
          f"controlling = {controlling_std}, overtopping = {overtops_std}")

    out_path = write_final_design(hy8_path, shape, standard_val, box_width_m)
    print(f"\nFinal design written to:\n  {out_path}")
    print("\nOpen this ONE file in HY-8 and click Run Analysis to confirm the result "
          "before using it for anything final.")


if __name__ == "__main__":
    main()
