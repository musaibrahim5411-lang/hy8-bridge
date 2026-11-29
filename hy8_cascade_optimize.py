r"""
HY-8 Cascade Optimizer
==========================
Designs a SERIES of culvert crossings where each crossing's downstream
tailwater is influenced by the next crossing downstream. Works entirely
headless (pure HDS-5 hydraulics, no HY-8 automation) - only writes final
.hy8 files for you to verify manually.

Cascade logic:
  1. Sort crossings by invert elevation (lowest/most-downstream first).
  2. Optimize the most-downstream crossing using ITS OWN channel rating
     curve for tailwater (nothing downstream of it in this project).
  3. For each crossing moving upstream, use the PREVIOUS (downstream)
     crossing's computed headwater elevation as a FLOOR on this
     crossing's tailwater (tailwater = max(own channel curve, downstream
     crossing's headwater)) - i.e. if the downstream culvert backs up
     water higher than this channel's own normal-depth curve would
     otherwise show, that backwater governs instead.

Each crossing entry you provide needs:
    path, shape, material, inlet, min_size_m, max_size_m,
    box_width_m (only for shape="box")

Usage: import as a library and call optimize_cascade(crossings, target_hd),
or run this file directly against the example crossings for a demo:
    python hy8_cascade_optimize.py DIR_WITH_CROSSING_FILES TARGET_HD
(expects Crossing1.hy8/Crossing2.hy8/Crossing3.hy8-style files generated
by hy8_generate_example_crossings.py, with shape/material/inlet guessed
per the example setup - edit CROSSING_DEFS below for real projects.)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from hy8_file_editor import Hy8File
import hy8_hydraulics as hyd
from hy8_headless_optimize import (
    load_project_params, evaluate_size, snap_to_standard, write_final_design
)


def optimize_one_crossing(hy8_path, shape, material, inlet_edge, target_hd,
                            min_val_m, max_val_m, box_width_m=None,
                            tailwater_override_elev_m=None,
                            max_iterations=40, tolerance_m=0.001):
    """
    Same binary search as hy8_headless_optimize, but allows overriding
    the tailwater elevation used (e.g. with a downstream crossing's
    computed headwater) instead of always reading the crossing's own
    channel rating curve.

    Returns (best_size_m, best_hd, hw_elev_m_at_best, params).
    """
    params = load_project_params(hy8_path)
    us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M

    def tw_elev_ft_for(q_cfs):
        own_tw_ft = hyd.interpolate_tailwater(params["tw_curve"], q_cfs)
        if tailwater_override_elev_m is not None:
            override_ft = tailwater_override_elev_m * hyd.M_TO_FT
            return max(own_tw_ft, override_ft)
        return own_tw_ft

    lo, hi = min_val_m, max_val_m
    best_val, best_hd, best_hw_m = None, None, None

    for i in range(max_iterations):
        mid_m = (lo + hi) / 2.0

        if shape == "circular":
            dim1_ft, dim2_ft = mid_m * hyd.M_TO_FT, None
        else:
            dim1_ft, dim2_ft = box_width_m * hyd.M_TO_FT, mid_m * hyd.M_TO_FT

        tw_elev_ft = tw_elev_ft_for(params["q_max_cfs"])
        hw_elev_ft, controlling = hyd.governing_headwater_elevation(
            shape=shape, material=material, inlet_edge=inlet_edge,
            Q_total_cfs=params["q_max_cfs"], num_barrels=params["num_barrels"],
            dim1_ft=dim1_ft, dim2_ft=dim2_ft,
            length_ft=params["length_ft"], manning_n=params["manning_n"],
            us_invert_ft=params["us_invert_ft"], ds_invert_ft=params["ds_invert_ft"],
            tailwater_elev_ft=tw_elev_ft,
        )
        hw_elev_m = hw_elev_ft * hyd.FT_TO_M
        overtops = (params["roadway_crest_ft"] is not None and
                    hw_elev_ft > params["roadway_crest_ft"])

        hd_ratio = (hw_elev_m - us_invert_m) / mid_m
        meets_target = (hd_ratio <= target_hd) and not overtops

        if meets_target:
            best_val, best_hd, best_hw_m = mid_m, hd_ratio, hw_elev_m
            hi = mid_m
        else:
            lo = mid_m

        if (hi - lo) < tolerance_m:
            break

    return best_val, best_hd, best_hw_m, params


def optimize_cascade(crossings, target_hd):
    """
    crossings: list of dicts, each with keys:
        path, shape, material, inlet, min_size_m, max_size_m,
        box_width_m (optional, required if shape='box'),
        us_invert_m (used only to determine cascade order)

    Returns list of result dicts (same order as input, each with the
    optimized size, H/D, headwater elevation, and output file path).
    """
    # Sort downstream-first (lowest invert = most downstream)
    ordered = sorted(crossings, key=lambda c: c["us_invert_m"])

    results_by_path = {}
    downstream_hw_m = None  # headwater elevation of the previously-solved (more downstream) crossing

    print(f"{'Crossing':<14}{'Shape':<10}{'Size (m)':<12}{'H/D':<10}{'HW elev (m)':<14}{'TW source'}")

    for c in ordered:
        tw_source = "own channel" if downstream_hw_m is None else "downstream backwater (if higher)"

        best_val, best_hd, best_hw_m, params = optimize_one_crossing(
            c["path"], c["shape"], c["material"], c["inlet"], target_hd,
            c["min_size_m"], c["max_size_m"],
            box_width_m=c.get("box_width_m"),
            tailwater_override_elev_m=downstream_hw_m,
        )

        if best_val is None:
            print(f"{Path(c['path']).stem:<14}{c['shape']:<10}{'NO SOLUTION':<12}")
            results_by_path[c["path"]] = None
            downstream_hw_m = None  # can't propagate a valid value
            continue

        standard_val = snap_to_standard(best_val, c["shape"])
        # Re-evaluate at the standard (rounded-up) size for the value we
        # actually pass upstream and write to file
        if c["shape"] == "circular":
            dim1_ft, dim2_ft = standard_val * hyd.M_TO_FT, None
        else:
            dim1_ft, dim2_ft = c["box_width_m"] * hyd.M_TO_FT, standard_val * hyd.M_TO_FT

        tw_elev_ft = hyd.interpolate_tailwater(params["tw_curve"], params["q_max_cfs"])
        if downstream_hw_m is not None:
            tw_elev_ft = max(tw_elev_ft, downstream_hw_m * hyd.M_TO_FT)

        hw_elev_ft_std, controlling_std = hyd.governing_headwater_elevation(
            shape=c["shape"], material=c["material"], inlet_edge=c["inlet"],
            Q_total_cfs=params["q_max_cfs"], num_barrels=params["num_barrels"],
            dim1_ft=dim1_ft, dim2_ft=dim2_ft,
            length_ft=params["length_ft"], manning_n=params["manning_n"],
            us_invert_ft=params["us_invert_ft"], ds_invert_ft=params["ds_invert_ft"],
            tailwater_elev_ft=tw_elev_ft,
        )
        hw_elev_m_std = hw_elev_ft_std * hyd.FT_TO_M
        us_invert_m = params["us_invert_ft"] * hyd.FT_TO_M
        hd_std = (hw_elev_m_std - us_invert_m) / standard_val

        out_path = write_final_design(c["path"], c["shape"], standard_val, c.get("box_width_m"))

        print(f"{Path(c['path']).stem:<14}{c['shape']:<10}{standard_val:<12.3f}{hd_std:<10.4f}"
              f"{hw_elev_m_std:<14.4f}{tw_source}")

        results_by_path[c["path"]] = {
            "standard_size_m": standard_val,
            "hd_ratio": hd_std,
            "hw_elevation_m": hw_elev_m_std,
            "output_file": out_path,
        }

        # This crossing's headwater becomes the next (upstream) crossing's
        # tailwater floor
        downstream_hw_m = hw_elev_m_std

    return [results_by_path[c["path"]] for c in crossings]


def main():
    if len(sys.argv) < 3:
        print("Demo usage: python hy8_cascade_optimize.py <dir_with_Crossing1-3.hy8> <target_HD>")
        print("(For real projects, import optimize_cascade() and build the crossings list yourself.)")
        sys.exit(1)

    test_dir = Path(sys.argv[1])
    target_hd = float(sys.argv[2])

    # Matches hy8_generate_example_crossings.py output
    crossings = [
        {"path": str(test_dir / "Crossing1.hy8"), "shape": "circular", "material": "concrete",
         "inlet": "square_edge_headwall", "min_size_m": 0.3, "max_size_m": 3.0,
         "us_invert_m": 310.0},
        {"path": str(test_dir / "Crossing2.hy8"), "shape": "box", "material": "concrete",
         "inlet": "wingwall_90_15", "min_size_m": 0.5, "max_size_m": 4.0,
         "box_width_m": 3.0, "us_invert_m": 305.0},
        {"path": str(test_dir / "Crossing3.hy8"), "shape": "circular", "material": "concrete",
         "inlet": "square_edge_headwall", "min_size_m": 0.3, "max_size_m": 5.0,
         "us_invert_m": 298.0},
    ]

    print(f"Running cascade optimization (downstream-first) with target H/D <= {target_hd}\n")
    results = optimize_cascade(crossings, target_hd)

    print(f"\n{'='*70}")
    print("CASCADE RESULTS SUMMARY")
    print(f"{'='*70}")
    for c, r in zip(crossings, results):
        name = Path(c["path"]).stem
        if r is None:
            print(f"{name}: NO SOLUTION FOUND in search range")
        else:
            print(f"{name}: size={r['standard_size_m']:.3f} m, H/D={r['hd_ratio']:.4f}, "
                  f"HW elev={r['hw_elevation_m']:.4f} m -> {r['output_file']}")


if __name__ == "__main__":
    main()
