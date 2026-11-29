r"""
Generate 3 Example Crossings FROM A REAL TEMPLATE (for Cascade Testing)
===========================================================================
Unlike a from-scratch generator (which can accidentally omit required
.hy8 sections and produce a file HY-8 can't load), this script starts
from a REAL, WORKING .hy8 file you provide and only overrides the
specific fields needed to vary each example crossing:
  - CHANNELGEOMETRY (bottom width, side slope, channel slope, Manning n,
    downstream invert elevation)
  - DISCHARGERANGE (min/design/max flow)
  - INVERTDATA (upstream/downstream invert elevations, length)
  - BARRELDATA / NUMBEROFBARRELS (culvert size)
  - ROADWAYSECDATA (roadway crest elevation, for overtopping checks)
  - The embedded RATINGCURVE block (recomputed via Manning's equation
    for the NEW channel geometry, so it stays physically consistent)

Everything else (scour data, energy dissipation blocks, GUIDs, notes,
etc.) is preserved EXACTLY as in your template - guaranteeing HY-8 can
open the result, since it's structurally identical to a file HY-8 itself
already wrote.

Usage:
    python hy8_generate_example_crossings.py TEMPLATE.hy8 [output_dir]

Example:
    python hy8_generate_example_crossings.py "C:\path\to\template.hy8" test_crossings
"""

import sys
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from hy8_file_editor import Hy8File

FT_TO_M = 0.3048
M_TO_FT = 1.0 / 0.3048


def manning_normal_depth_trapezoidal(Q_cfs, bottom_width_ft, side_slope, manning_n, channel_slope,
                                       tol=1e-6, max_iter=100):
    def flow_at_depth(y):
        A = (bottom_width_ft + side_slope * y) * y
        P = bottom_width_ft + 2 * y * math.sqrt(1 + side_slope ** 2)
        R = A / P if P > 0 else 0
        return (1.49 / manning_n) * A * R ** (2 / 3) * channel_slope ** 0.5

    lo, hi = 1e-4, 100.0
    for _ in range(max_iter):
        mid = (lo + hi) / 2
        Q_mid = flow_at_depth(mid)
        if abs(Q_mid - Q_cfs) < tol:
            return mid
        if Q_mid < Q_cfs:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def replace_rating_curve_block(proj, ds_invert_ft, bottom_width_ft, side_slope,
                                 manning_n, channel_slope, q_points_cfs):
    lines = proj.lines
    start_idx = None
    end_idx = None
    for i, line in enumerate(lines):
        if line.strip() == "RATINGCURVE" and start_idx is None:
            start_idx = i
        elif line.strip() == "END RATINGCURVE" and start_idx is not None:
            end_idx = i
            break

    if start_idx is None or end_idx is None:
        raise RuntimeError("Could not find RATINGCURVE...END RATINGCURVE block in template.")

    new_block = ["\t\tRATINGCURVE", f"\t\tNUMPOINTS {len(q_points_cfs)}"]
    for Q in q_points_cfs:
        if Q <= 0:
            depth, vel = 0.0, 0.0
        else:
            depth = manning_normal_depth_trapezoidal(Q, bottom_width_ft, side_slope,
                                                       manning_n, channel_slope)
            A = (bottom_width_ft + side_slope * depth) * depth
            vel = Q / A if A > 0 else 0.0
        elev = ds_invert_ft + depth
        new_block.append(f"\t\tFLOW {Q:.6f}")
        new_block.append(f"\t\tELEVATION {elev:.6f}")
        new_block.append(f"\t\tVELOCITY {vel:.6f}")
    new_block.append("\t\tEND RATINGCURVE")

    proj.lines = lines[:start_idx] + new_block + lines[end_idx + 1:]


def build_crossing_from_template(template_path, name,
                                   us_invert_m, ds_invert_m, length_m,
                                   bottom_width_m, side_slope, channel_slope, manning_n_channel,
                                   q_min_cms, q_design_cms, q_max_cms,
                                   culvert_shape, culvert_dim1_m, culvert_dim2_m, manning_n_culvert,
                                   num_barrels, roadway_crest_m):
    proj = Hy8File.load(template_path)

    us_invert_ft = us_invert_m * M_TO_FT
    ds_invert_ft = ds_invert_m * M_TO_FT
    length_ft = length_m * M_TO_FT
    bottom_width_ft = bottom_width_m * M_TO_FT

    q_min_cfs = q_min_cms / 0.0283168
    q_design_cfs = q_design_cms / 0.0283168
    q_max_cfs = q_max_cms / 0.0283168

    proj.set_field("CHANNELGEOMETRY",
                    [bottom_width_ft, side_slope, channel_slope, manning_n_channel, ds_invert_ft])

    proj.set_field("DISCHARGERANGE", [q_min_cfs, q_design_cfs, q_max_cfs])

    old_barrel = proj.get_field("BARRELDATA")
    manning_bottom = float(old_barrel[3])
    if culvert_shape == "circular":
        d_ft = culvert_dim1_m * M_TO_FT
        proj.set_field("BARRELDATA", [d_ft, d_ft, manning_n_culvert, manning_bottom])
    else:
        w_ft = culvert_dim1_m * M_TO_FT
        h_ft = culvert_dim2_m * M_TO_FT
        proj.set_field("BARRELDATA", [w_ft, h_ft, manning_n_culvert, manning_bottom])

    proj.set_field("NUMBEROFBARRELS", [num_barrels])

    proj.set_field("INVERTDATA", [0.0, us_invert_ft, length_ft, ds_invert_ft])

    roadway_crest_ft = roadway_crest_m * M_TO_FT
    proj.set_field("ROADWAYSECDATA", [0.0, roadway_crest_ft])
    matches = proj.find_keyword_lines("ROADWAYSECDATA")
    idx = matches[0][0]
    if idx + 1 < len(proj.lines):
        next_line = proj.lines[idx + 1]
        tokens = next_line.split()
        if len(tokens) == 2:
            station = tokens[0]
            proj.lines[idx + 1] = f"                     {station}  {roadway_crest_ft:.6f}"

    q_points = [q_max_cfs * f for f in
                [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.833, 0.9, 1.0]]
    replace_rating_curve_block(proj, ds_invert_ft, bottom_width_ft, side_slope,
                                 manning_n_channel, channel_slope, q_points)

    return proj


def main():
    if len(sys.argv) < 2:
        print("Usage: python hy8_generate_example_crossings.py <template.hy8> [output_dir]")
        sys.exit(1)

    template_path = Path(sys.argv[1])
    if not template_path.exists():
        print(f"ERROR: template file not found: {template_path}")
        sys.exit(1)

    outdir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(".")
    outdir.mkdir(parents=True, exist_ok=True)

    configs = [
        dict(name="Crossing1", us_invert_m=310.0, ds_invert_m=309.85, length_m=20.0,
             bottom_width_m=5.0, side_slope=1.5, channel_slope=0.0075, manning_n_channel=0.045,
             q_min_cms=0.0, q_design_cms=12.0, q_max_cms=15.0,
             culvert_shape="circular", culvert_dim1_m=1.5, culvert_dim2_m=None,
             manning_n_culvert=0.012, num_barrels=1, roadway_crest_m=315.0),

        dict(name="Crossing2", us_invert_m=305.0, ds_invert_m=304.70, length_m=25.0,
             bottom_width_m=9.0, side_slope=2.0, channel_slope=0.0050, manning_n_channel=0.040,
             q_min_cms=0.0, q_design_cms=22.0, q_max_cms=28.0,
             culvert_shape="box", culvert_dim1_m=3.0, culvert_dim2_m=2.0,
             manning_n_culvert=0.013, num_barrels=1, roadway_crest_m=310.5),

        dict(name="Crossing3", us_invert_m=298.0, ds_invert_m=297.60, length_m=30.0,
             bottom_width_m=7.0, side_slope=1.5, channel_slope=0.0025, manning_n_channel=0.050,
             q_min_cms=0.0, q_design_cms=25.0, q_max_cms=30.0,
             culvert_shape="circular", culvert_dim1_m=2.3, culvert_dim2_m=None,
             manning_n_culvert=0.012, num_barrels=2, roadway_crest_m=307.0),
    ]

    for cfg in configs:
        name = cfg.pop("name")
        proj = build_crossing_from_template(template_path, name, **cfg)
        out_path = outdir / f"{name}.hy8"
        proj.save(out_path)
        print(f"Wrote {out_path}")

    print("\nGenerated from template:", template_path)
    print("These files preserve ALL required .hy8 sections from your real "
          "project - HY-8 should load them normally.")


if __name__ == "__main__":
    main()
