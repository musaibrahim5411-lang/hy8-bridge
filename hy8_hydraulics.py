r"""
HDS-5 Culvert Hydraulics (Headless) - Generalized
=====================================================
Pure-Python implementation of FHWA HDS-5 inlet-control and outlet-control
equations, generalized across culvert SHAPE (circular / rectangular box),
MATERIAL (concrete / CMP), and INLET EDGE configuration. No GUI
automation, no HY-8 required to run - only used to VERIFY the final
chosen design once, manually, in HY-8.

All internal calculations use English units (feet, cfs) since that's what
HY-8's .hy8 files store internally, then convert to/from meters at the
boundaries so you can work in metric like the rest of the project.

Reference: FHWA Hydraulic Design of Highway Culverts (HDS No. 5), 2012,
Table F.3 (reproduced below as INLET_COEFFICIENTS).

CAVEATS (be aware before relying on results for final design):
  - This is a solid engineering approximation, not a byte-for-byte
    reproduction of HY-8's internal solver. Validated against a real
    HY-8 result for a circular concrete/square-edge-headwall case to
    within ~1 cm of headwater elevation - expect similar-order accuracy
    for other well-defined shape/material/inlet combinations below, but
    ALWAYS open the FINAL chosen design in HY-8 once and run its own
    analysis to confirm before using the result for construction.
  - You must specify shape/material/inlet edge explicitly (see
    list_valid_combinations()) rather than relying on this module to
    guess from the .hy8 file's numeric codes, since those codes have
    only been empirically confirmed for one combination so far.
"""

import math

FT_TO_M = 0.3048
M_TO_FT = 1.0 / 0.3048
G_FT = 32.2  # ft/s^2

# ---------------------------------------------------------------------------
# HDS-5 Table F.3: Inlet control regression coefficients (Equation Form 1).
# Ke = entrance loss coefficient (HDS-5 Table 12 / standard reference
# values), needed for outlet control.
# ---------------------------------------------------------------------------
INLET_COEFFICIENTS = {
    # (shape, material, inlet_edge): (K, M, c, Y, Ke)
    ("circular", "concrete", "square_edge_headwall"):  (0.0098, 2.0,  0.0398, 0.67, 0.5),
    ("circular", "concrete", "groove_end_headwall"):   (0.0018, 2.0,  0.0292, 0.74, 0.2),
    ("circular", "concrete", "groove_end_projecting"): (0.0045, 2.0,  0.0317, 0.69, 0.2),
    ("circular", "cmp",      "headwall"):              (0.0078, 2.0,  0.0379, 0.69, 0.5),
    ("circular", "cmp",      "mitered_to_slope"):      (0.0210, 1.33, 0.0463, 0.75, 0.7),
    ("circular", "cmp",      "projecting"):            (0.0340, 1.5,  0.0553, 0.54, 0.9),
    ("box",      "concrete", "wingwall_30_75"):        (0.026,  1.0,  0.0385, 0.81, 0.4),
    ("box",      "concrete", "wingwall_90_15"):        (0.061,  0.75, 0.0400, 0.80, 0.5),
    ("box",      "concrete", "wingwall_0"):            (0.061,  0.75, 0.0423, 0.82, 0.5),
    ("box",      "cmp",      "headwall_90"):           (0.0083, 2.0,  0.0379, 0.69, 0.5),
    ("box",      "cmp",      "thick_wall_projecting"): (0.0145, 1.75, 0.0419, 0.64, 0.9),
    ("box",      "cmp",      "thin_wall_projecting"):  (0.0340, 1.5,  0.0496, 0.57, 0.9),
}


def list_valid_combinations():
    """Print all valid (shape, material, inlet_edge) keys for reference."""
    for key in sorted(INLET_COEFFICIENTS.keys()):
        print(f"  shape={key[0]:<10} material={key[1]:<9} inlet_edge={key[2]}")


def get_coefficients(shape, material, inlet_edge):
    key = (shape.lower(), material.lower(), inlet_edge.lower())
    if key not in INLET_COEFFICIENTS:
        raise KeyError(
            f"No HDS-5 coefficients for shape='{shape}', material='{material}', "
            f"inlet_edge='{inlet_edge}'. Valid combinations:\n" +
            "\n".join(f"  {k}" for k in sorted(INLET_COEFFICIENTS.keys()))
        )
    K, M, c, Y, Ke = INLET_COEFFICIENTS[key]
    return K, M, c, Y, Ke


# ---------------------------------------------------------------------------
# Shape-specific geometry. dim1/dim2 meaning depends on shape:
#   circular: dim1 = diameter (ft), dim2 unused
#   box:      dim1 = span/width (ft), dim2 = rise/height (ft)
# ---------------------------------------------------------------------------

def full_flow_area(shape, dim1, dim2=None):
    if shape == "circular":
        return math.pi * dim1 ** 2 / 4.0
    elif shape == "box":
        return dim1 * dim2
    else:
        raise ValueError(f"Unsupported shape: {shape}")


def full_flow_hydraulic_radius(shape, dim1, dim2=None):
    if shape == "circular":
        return dim1 / 4.0
    elif shape == "box":
        A = dim1 * dim2
        P = 2 * (dim1 + dim2)
        return A / P
    else:
        raise ValueError(f"Unsupported shape: {shape}")


def characteristic_dimension(shape, dim1, dim2=None):
    """The 'D' used in HW/D ratio and in Q/(A*D^0.5): diameter for
    circular, RISE (vertical dimension) for box culverts per HDS-5."""
    if shape == "circular":
        return dim1
    elif shape == "box":
        return dim2  # rise
    else:
        raise ValueError(f"Unsupported shape: {shape}")


def critical_depth(shape, Q, dim1, dim2=None, tol=1e-6, max_iter=100):
    """Solve for critical depth (ft) via Q^2/g = A^3/T (bisection)."""
    D_char = characteristic_dimension(shape, dim1, dim2)

    def area_topwidth(d):
        if shape == "circular":
            D = dim1
            d = min(max(d, 1e-6), D - 1e-9)
            theta = 2 * math.acos(1 - 2 * d / D)
            A = (D ** 2 / 8) * (theta - math.sin(theta))
            T = D * math.sin(theta / 2)
            T = max(T, 1e-6)
            return A, T
        elif shape == "box":
            width = dim1
            d = min(max(d, 1e-6), dim2 - 1e-9)
            A = width * d
            T = width
            return A, T
        else:
            raise ValueError(f"Unsupported shape: {shape}")

    lo, hi = 1e-6, D_char - 1e-9
    for _ in range(max_iter):
        mid = (lo + hi) / 2
        A, T = area_topwidth(mid)
        lhs = Q ** 2 / G_FT
        rhs = A ** 3 / T
        if abs(lhs - rhs) < tol:
            return mid
        if rhs < lhs:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def inlet_control_hw_over_d(shape, material, inlet_edge, Q_per_barrel, dim1, dim2, S):
    """
    HDS-5 Form 1 inlet control, generalized across shape/material/inlet.
    Returns HW/D (dimensionless). Q_per_barrel in cfs, dims in ft,
    S in ft/ft.
    """
    K, M, c, Y, _ke = get_coefficients(shape, material, inlet_edge)

    D = characteristic_dimension(shape, dim1, dim2)
    A = full_flow_area(shape, dim1, dim2)
    ratio = Q_per_barrel / (A * D ** 0.5)

    mitered = "mitered" in inlet_edge.lower()
    slope_term = 0.7 * S if mitered else -0.5 * S

    def hc_over_ac(dc):
        if shape == "circular":
            theta = 2 * math.acos(1 - 2 * dc / dim1)
            Ac = (dim1 ** 2 / 8) * (theta - math.sin(theta))
        else:
            Ac = dim1 * dc
        Vc = Q_per_barrel / Ac
        return dc + Vc ** 2 / (2 * G_FT)

    if ratio <= 3.5:
        dc = critical_depth(shape, Q_per_barrel, dim1, dim2)
        Hc = hc_over_ac(dc)
        hw_over_d = Hc / D + K * ratio ** M + slope_term
    elif ratio >= 4.0:
        hw_over_d = c * ratio ** 2 + Y + slope_term
    else:
        dc = critical_depth(shape, Q_per_barrel, dim1, dim2)
        Hc = hc_over_ac(dc)
        hw_unsub = Hc / D + K * 3.5 ** M + slope_term
        hw_sub = c * 4.0 ** 2 + Y + slope_term
        frac = (ratio - 3.5) / (4.0 - 3.5)
        hw_over_d = hw_unsub + frac * (hw_sub - hw_unsub)

    return hw_over_d


def outlet_control_hw(shape, Q_per_barrel, dim1, dim2, length_ft, manning_n, ke,
                       tailwater_depth_ft, us_invert_ft, ds_invert_ft):
    """
    Classic HDS-5 outlet-control energy balance (barrel flowing full):
        HW = H + ho - L*So
    Returns headwater depth above the INLET invert (ft).
    """
    A = full_flow_area(shape, dim1, dim2)
    R = full_flow_hydraulic_radius(shape, dim1, dim2)
    V = Q_per_barrel / A

    H = (1 + ke + 29 * manning_n ** 2 * length_ft / R ** 1.333) * V ** 2 / (2 * G_FT)

    dc = critical_depth(shape, Q_per_barrel, dim1, dim2)
    D = characteristic_dimension(shape, dim1, dim2)
    ho = max(tailwater_depth_ft, (dc + D) / 2.0)

    So = (us_invert_ft - ds_invert_ft) / length_ft if length_ft > 0 else 0.0

    hw = H + ho - length_ft * So
    return hw


def governing_headwater_elevation(shape, material, inlet_edge, Q_total_cfs, num_barrels,
                                    dim1_ft, dim2_ft, length_ft, manning_n,
                                    us_invert_ft, ds_invert_ft, tailwater_elev_ft,
                                    ke_override=None):
    """
    Compute the governing (controlling) headwater ELEVATION (ft) for the
    crossing at a given total discharge, splitting flow equally among
    num_barrels identical parallel barrels.

    Returns (hw_elevation_ft, controlling_type).
    """
    _K, _M, _c, _Y, ke_default = get_coefficients(shape, material, inlet_edge)
    ke = ke_override if ke_override is not None else ke_default

    Q_per_barrel = Q_total_cfs / num_barrels
    D = characteristic_dimension(shape, dim1_ft, dim2_ft)
    S = (us_invert_ft - ds_invert_ft) / length_ft if length_ft > 0 else 0.0

    hw_over_d_inlet = inlet_control_hw_over_d(
        shape, material, inlet_edge, Q_per_barrel, dim1_ft, dim2_ft, S
    )
    hw_inlet_elev = us_invert_ft + hw_over_d_inlet * D

    tw_depth = max(tailwater_elev_ft - ds_invert_ft, 0.0)
    hw_outlet_depth = outlet_control_hw(
        shape, Q_per_barrel, dim1_ft, dim2_ft, length_ft, manning_n, ke, tw_depth,
        us_invert_ft, ds_invert_ft
    )
    hw_outlet_elev = us_invert_ft + hw_outlet_depth

    if hw_inlet_elev >= hw_outlet_elev:
        return hw_inlet_elev, "inlet"
    else:
        return hw_outlet_elev, "outlet"


def interpolate_tailwater(tw_curve_ft_cfs, Q_cfs):
    """
    tw_curve_ft_cfs: list of (elevation_ft, flow_cfs, velocity_fps) tuples
                     as parsed from the project's RATINGCURVE block,
                     sorted by flow.
    Returns interpolated tailwater elevation (ft) for the given Q (cfs).
    """
    points = sorted(tw_curve_ft_cfs, key=lambda p: p[1])
    flows = [p[1] for p in points]
    elevs = [p[0] for p in points]

    if Q_cfs <= flows[0]:
        return elevs[0]
    if Q_cfs >= flows[-1]:
        return elevs[-1]

    for i in range(len(flows) - 1):
        if flows[i] <= Q_cfs <= flows[i + 1]:
            f0, f1 = flows[i], flows[i + 1]
            e0, e1 = elevs[i], elevs[i + 1]
            if f1 == f0:
                return e0
            frac = (Q_cfs - f0) / (f1 - f0)
            return e0 + frac * (e1 - e0)

    return elevs[-1]
