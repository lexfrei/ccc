#!/usr/bin/env python3
"""Pore morphometry for SEM images — the deterministic compute core.

This script does NOT try to recognise the image. Recognition (finding the scale
bar and its pixel length, deciding what to crop, the pore contrast polarity) is
the caller's job — a vision-capable agent handles it per image, because those
things vary wildly between instruments and are brittle to hardcode. Here we only
do the maths that cannot be eyeballed: segment with the given parameters, then
measure porosity, pore size/shape, lattice period, and ordering (psi6, Voronoi
coordination), and flag results that contradict physics.

All calibration and region inputs are EXPLICIT and required where it matters:

    pore_analysis.py img.png --scale-px 68.5 --scale-nm 200 \
        --bottom 71 --pore-polarity dark --outdir out

Exit codes: 0 = ok; 2 = trust check failed (numbers contradict physics —
caller should stop and confirm, not report them); 1 = usage/segmentation error.

Dependencies: numpy, scipy, scikit-image; matplotlib optional (histograms, maps).
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import TextIOWrapper
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, NoReturn, Protocol

import numpy as np
from numpy.typing import NDArray

# scipy ships no type information; what it returns gets its type in the functions that call it.
from scipy import ndimage as ndi  # type: ignore[import-untyped]
from scipy.signal import find_peaks  # type: ignore[import-untyped]
from scipy.spatial import Delaunay, Voronoi, cKDTree  # type: ignore[import-untyped]
from skimage import color, filters, io, measure, util

try:
    from scipy.spatial import QhullError
except ImportError:  # SciPy older than 1.8
    from scipy.spatial.qhull import QhullError  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from matplotlib.axes import Axes

TEXT_OUTPUTS: Final[tuple[str, ...]] = ("pore_report.txt", "pores.csv")
FIGURE_OUTPUTS: Final[tuple[str, ...]] = (
    "histograms.png",
    "overlay.png",
    "defect_map.png",
    "order_map.png",
)

RDF_PERIODS: Final[float] = 6
SHELL_GAP_PERIODS: Final[float] = 0.4
REJECTED_GRAY: Final[float] = 0.5
CORRELATION_PERIODS: Final[float] = 7.5

Polarity = Literal["dark", "light"]
FloatArray = NDArray[np.float64]
ComplexArray = NDArray[np.complex128]
IntArray = NDArray[np.int64]
LabelArray = NDArray[np.int32]
BoolArray = NDArray[np.bool_]


class Region(Protocol):
    """The part of scikit-image's RegionProperties this script reads; lengths are in pixels."""

    label: int
    area: float
    bbox: tuple[int, int, int, int]
    centroid: tuple[float, float]
    equivalent_diameter_area: float
    axis_major_length: float
    axis_minor_length: float
    eccentricity: float
    orientation: float


# scikit-image's functions carry no annotations, so the script reaches them only by these names.
# The dtype of a decoded file is whatever the file holds, hence the Any.
read_image: Callable[[str], NDArray[Any]] = io.imread
save_image: Callable[[str, NDArray[np.uint8]], None] = io.imsave
to_gray: Callable[[NDArray[Any]], NDArray[Any]] = color.rgb2gray
to_float: Callable[[NDArray[Any]], FloatArray] = util.img_as_float
to_ubyte: Callable[[FloatArray], NDArray[np.uint8]] = util.img_as_ubyte
otsu_threshold: Callable[[FloatArray], float] = filters.threshold_otsu
label_regions: Callable[[BoolArray], LabelArray] = measure.label
region_properties: Callable[[LabelArray], Sequence[Region]] = measure.regionprops
overlay_labels: Callable[..., FloatArray] = color.label2rgb


class AnalysisError(Exception):
    """The input or the options cannot produce a measurement."""


@dataclass(frozen=True)
class Options:
    image: str
    scale_px: float
    scale_nm: float
    top: int
    bottom: int
    left: int
    right: int
    polarity: Polarity
    threshold: float | None
    min_pore_px: int
    max_pore_px: int | None
    kp: float
    outdir: str
    figures: bool
    zones: bool

    @property
    def nm_per_px(self) -> float:
        return self.scale_nm / self.scale_px

    def accepts_area(self, area_px: float) -> bool:
        return area_px >= self.min_pore_px and (
            self.max_pore_px is None or area_px <= self.max_pore_px
        )


@dataclass(frozen=True)
class Pore:
    """One pore that lies fully inside the region; the centre is in pixels."""

    label: int
    center_x: float
    center_y: float
    diameter_nm: float
    major_nm: float
    minor_nm: float
    eccentricity: float
    orientation_deg: float
    area_nm2: float


class PairCorrelation(NamedTuple):
    r_px: FloatArray
    g: FloatArray
    peaks: IntArray


@dataclass(frozen=True)
class Ordering:
    hexagonal_percent: float
    local_psi6: float
    global_psi6: float
    correlation_nm: float | None
    searched_nm: float


@dataclass(frozen=True)
class Summary:
    height_px: int
    width_px: int
    nm_per_px: float
    threshold: float
    porosity_percent: float
    framed_pores: int
    pores_per_um2: float
    diameters_nm: FloatArray
    major_nm: FloatArray
    minor_nm: FloatArray
    eccentricities: FloatArray
    tilt: str
    centers_px: FloatArray
    spacings_nm: FloatArray
    period_nm: float
    wall_nm: float
    local_psi6: FloatArray
    coordination: IntArray
    ordering: Ordering | None
    pair_correlation: PairCorrelation | None
    voltage: float


class OptionParser(argparse.ArgumentParser):
    """argparse exits with 2 on a malformed command line; here 2 means a failed trust check."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def parse_options(argv: Sequence[str] | None) -> Options:
    parser = OptionParser(description="Pore morphometry compute core.")
    parser.add_argument("image")
    parser.add_argument(
        "--scale-px",
        type=float,
        required=True,
        help="Scale-bar length in pixels (measured by the caller).",
    )
    parser.add_argument(
        "--scale-nm", type=float, required=True, help="Scale-bar value in nanometres."
    )
    parser.add_argument("--top", type=int, default=0)
    parser.add_argument(
        "--bottom",
        type=int,
        default=0,
        help="Pixels to crop from the bottom (e.g. info panel).",
    )
    parser.add_argument("--left", type=int, default=0)
    parser.add_argument("--right", type=int, default=0)
    parser.add_argument(
        "--pore-polarity",
        choices=["dark", "light"],
        default="dark",
        help="Are pores darker or brighter than the matrix.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Manual brightness threshold [0-1]; default Otsu.",
    )
    parser.add_argument("--min-pore-px", type=int, default=10)
    parser.add_argument("--max-pore-px", type=int, default=None)
    parser.add_argument(
        "--kp",
        type=float,
        default=2.5,
        help="AAO interpore/voltage coefficient nm/V (default 2.5).",
    )
    parser.add_argument("--outdir", default=".")
    parser.add_argument("--no-figures", action="store_true")
    parser.add_argument("--zones", action="store_true")
    args = parser.parse_args(argv)

    options = Options(
        image=args.image,
        scale_px=args.scale_px,
        scale_nm=args.scale_nm,
        top=args.top,
        bottom=args.bottom,
        left=args.left,
        right=args.right,
        polarity=args.pore_polarity,
        threshold=args.threshold,
        min_pore_px=args.min_pore_px,
        max_pore_px=args.max_pore_px,
        kp=args.kp,
        outdir=args.outdir,
        figures=not args.no_figures,
        zones=args.zones,
    )
    for flag, value in (
        ("--scale-px", options.scale_px),
        ("--scale-nm", options.scale_nm),
        ("--kp", options.kp),
    ):
        if value <= 0:
            raise AnalysisError(f"{flag} must be positive.")
        if not math.isfinite(value):
            raise AnalysisError(f"{flag} must be a finite number.")
    for flag, margin in (
        ("--top", options.top),
        ("--bottom", options.bottom),
        ("--left", options.left),
        ("--right", options.right),
    ):
        if margin < 0:
            raise AnalysisError(f"{flag} must not be negative.")
    return options


def load_gray(path: str) -> FloatArray:
    """Load an image as float grayscale; integer pixels are scaled to [0, 1]."""
    try:
        image = read_image(path)
    except Exception as error:  # the decoders share no base class for a broken file
        reason = str(error).partition("\n")[0]
        raise AnalysisError(f"Cannot read the image {path}: {reason}") from error
    channels = image.shape[2] if image.ndim == 3 else 0
    if channels in (2, 4):
        image = image[:, :, :-1]
        channels -= 1
    if channels == 1:
        image = image[:, :, 0]
    elif channels == 3:
        image = to_gray(image)
    if image.ndim != 2:
        raise AnalysisError(
            f"Expected one greyscale or colour picture, got an array of shape {image.shape}."
        )
    return to_float(image)


def refuse_to_overwrite(options: Options) -> None:
    """Protect the input from every file these options can produce.

    Whether a map is really drawn depends on the pores and on matplotlib, so an input
    named like one is refused before the measurement, even if the map would be skipped.
    The output directory has to exist: a path through a missing one does not resolve.
    """
    image = os.path.expanduser(options.image)  # as the image reader does
    # scikit-image also reads URLs, which are not files that could be compared.
    if not os.path.exists(image):
        return
    for name in TEXT_OUTPUTS + (FIGURE_OUTPUTS if options.figures else ()):
        output = os.path.join(options.outdir, name)
        if os.path.exists(output) and os.path.samefile(image, output):
            raise AnalysisError(
                f"The input image is {output}, a file this command may overwrite; "
                "choose another --outdir."
            )


def crop_region(gray: FloatArray, top: int, bottom: int, left: int, right: int) -> FloatArray:
    """Crop the analysis region by pixel margins."""
    height, width = gray.shape
    row_end = height - bottom
    column_end = width - right
    if row_end <= top or column_end <= left:
        raise AnalysisError("Crop margins leave an empty region.")
    return gray[top:row_end, left:column_end]


def segment(
    work: FloatArray, polarity: Polarity, threshold: float | None
) -> tuple[LabelArray, float]:
    """Binarise pores and label them; also return the threshold that was used."""
    level = threshold if threshold is not None else otsu_threshold(work)
    mask: BoolArray = work < level if polarity == "dark" else work > level
    filled: BoolArray = ndi.binary_fill_holes(mask)
    return label_regions(filled), level


def measure_pores(
    regions: Sequence[Region], height: int, width: int, nm_per_px: float
) -> list[Pore]:
    """Per-pore geometry; excludes components touching the region edge."""
    pores = []
    for region in regions:
        min_row, min_col, max_row, max_col = region.bbox
        if min_row == 0 or min_col == 0 or max_row == height or max_col == width:
            continue
        pores.append(
            Pore(
                label=region.label,
                center_x=region.centroid[1],
                center_y=region.centroid[0],
                diameter_nm=region.equivalent_diameter_area * nm_per_px,
                major_nm=region.axis_major_length * nm_per_px,
                minor_nm=region.axis_minor_length * nm_per_px,
                eccentricity=region.eccentricity,
                orientation_deg=np.degrees(region.orientation),
                area_nm2=region.area * nm_per_px**2,
            )
        )
    return pores


def counting_frame(regions: Sequence[Region], height: int, width: int) -> int:
    """Number of pores that belong to the region by the unbiased counting frame.

    Gundersen's rule (J. Microsc. 111, 1977): a pore cut by the top or left edge
    counts, one that reaches the bottom or right edge does not. Of the frames
    that tile a surface each pore then belongs to one. A pore that ends exactly in
    the last row looks cut and is left out, so in H x W pixels count / area is low
    by about 1/H + 1/W, plus the cut pores whose visible part is below the size limit.
    """
    return sum(region.bbox[2] < height and region.bbox[3] < width for region in regions)


def neighbour_distances(points: FloatArray) -> FloatArray:
    """Distance from each point to its nearest neighbour; needs at least two points."""
    distances: FloatArray = cKDTree(points).query(points, k=2)[0]
    return distances[:, 1]


def pairs_within(points: FloatArray, radius: float) -> tuple[IntArray, FloatArray]:
    """Index pairs of points closer than radius, each pair once, and their distances."""
    pairs: IntArray = cKDTree(points).query_pairs(r=radius, output_type="ndarray")
    distances: FloatArray = np.linalg.norm(points[pairs[:, 0]] - points[pairs[:, 1]], axis=1)
    return pairs, distances


def psi6(points: FloatArray) -> tuple[FloatArray, ComplexArray]:
    """Per-point bond-orientational order |psi6| via Delaunay neighbours.

    Returns all-zero arrays (ordering unavailable) for fewer than 4 points or a
    degenerate/collinear set that Qhull cannot triangulate, rather than raising.
    """
    n = len(points)
    psi: ComplexArray = np.zeros(n, np.complex128)
    if n < 4:
        return np.zeros(n), psi
    try:
        simplices: NDArray[np.int32] = Delaunay(points).simplices
    except QhullError:
        return np.zeros(n), psi
    neighbours: list[set[np.int32]] = [set() for _ in range(n)]
    for simplex in simplices:
        for i in simplex:
            for j in simplex:
                if i != j:
                    neighbours[i].add(j)
    for i in range(n):
        nb = list(neighbours[i])
        angles = np.arctan2(points[nb, 1] - points[i, 1], points[nb, 0] - points[i, 0])
        psi[i] = np.mean(np.exp(6j * angles))
    return np.abs(psi), psi


def voronoi_coordination(points: FloatArray) -> IntArray:
    """Number of sides of each finite Voronoi cell (coordination number).

    Returns all -1 (no finite cell) for fewer than 4 points or a degenerate set
    Qhull cannot tessellate, rather than raising.
    """
    n = len(points)
    sides: IntArray = np.full(n, -1)
    if n < 4:
        return sides
    try:
        diagram = Voronoi(points)
    except QhullError:
        return sides
    cells: list[list[int]] = diagram.regions
    cell_of_point: IntArray = diagram.point_region
    for i, cell_index in enumerate(cell_of_point):
        cell = cells[cell_index]
        if -1 in cell or len(cell) == 0:
            continue
        sides[i] = len(cell)
    return sides


def closed_cells(coordination: IntArray) -> BoolArray:
    """The pores that ordering averages run over: those whose Voronoi cell is finite."""
    closed: BoolArray = coordination > 0
    return closed


def pair_correlation(
    points: FloatArray, shape: tuple[float, float], rmax_px: float, nbins: int = 120
) -> PairCorrelation | None:
    """Radial distribution function g(r) = A / N^2 * <pairs (i != j) at r> / (2 pi r dr).

    A is the region area. N^2 / A * pi r dr is the number of distinct pairs that
    uncorrelated points would put into a shell, so g(r) is 1 for them. Every pore
    counts as a centre and every shell as a full ring: there is no edge
    correction, and in a region H x W the estimate is low by the fraction
    2r(H + W) / (pi H W) - r^2 / (pi H W) for r up to the shorter side.

    Distinct from the orientational g6(r) in correlation_length(). g(r) peaks at
    successive coordination shells; the number of resolved peaks measures how
    far translational order persists. rmax_px is RDF_PERIODS interpore distances.
    A peak is a shell when it exceeds 1 by three standard deviations of the pair
    count that uncorrelated points would give in that bin.

    Bins are centred on multiples of rmax_px / nbins. The interpore distance is one
    of them and is also the distance of a real pair, so as a bin border it would
    let rounding decide where the first shell lands.
    """
    n = len(points)
    if n < 2:
        return None
    height, width = shape
    half_bin = rmax_px / nbins / 2
    pairs, distances = pairs_within(points, rmax_px + half_bin)
    if len(pairs) == 0:
        return None
    hist, edges = np.histogram(distances, bins=nbins, range=(half_bin, rmax_px + half_bin))
    r = (edges[:-1] + edges[1:]) / 2
    rho = n / (height * width)
    with np.errstate(divide="ignore", invalid="ignore"):
        g = hist / (rho * n * np.pi * r * (edges[1] - edges[0]))
        g = np.nan_to_num(g)
        noise = 1 / np.sqrt(rho * n * np.pi * r * (edges[1] - edges[0]))
    # Shells of equal height compete for one place; without rounding the last bit picks the winner.
    peaks: IntArray = find_peaks(
        np.round(g, 9),
        height=1 + 3 * noise,
        distance=max(1, nbins * SHELL_GAP_PERIODS / RDF_PERIODS),
    )[0]
    return PairCorrelation(r, g, peaks)


def correlation_length(points: FloatArray, psi: ComplexArray, a0_px: float) -> float | None:
    """Orientational correlation length (where g6 drops below 1/e), in px."""
    if len(points) < 4 or not np.any(psi):
        return None
    pairs, distances = pairs_within(points, CORRELATION_PERIODS * a0_px)
    if len(pairs) == 0:
        return None
    correlation = np.real(psi[pairs[:, 0]] * np.conj(psi[pairs[:, 1]]))
    bins = np.arange(CORRELATION_PERIODS * 2 + 1) * (a0_px * 0.5)
    bin_of_pair = np.digitize(distances, bins)
    centers: FloatArray = (bins[:-1] + bins[1:]) / 2
    for k in range(1, len(bins)):
        in_bin = bin_of_pair == k
        if in_bin.any() and correlation[in_bin].mean() < 1 / np.e:
            return float(centers[k - 1])
    return None


def searched_distance(points: FloatArray, a0_px: float) -> float:
    """Largest pair distance correlation_length() looks at; needs at least one pair."""
    distances = pairs_within(points, CORRELATION_PERIODS * a0_px)[1]
    return float(distances.max())


def tilt_verdict(eccentricities: FloatArray, orientations_deg: FloatArray) -> str:
    # For near-circular blobs the orientation is numerical noise, so nothing follows from it.
    if eccentricities.mean() < 0.35:
        return "pores near-circular — axis orientation not meaningful, no tilt inference"
    doubled = np.radians(orientations_deg * 2)
    resultant = np.hypot(np.mean(np.cos(doubled)), np.mean(np.sin(doubled)))
    if resultant < 0.5:
        return "random -> real pore shape, not sample tilt"
    return f"aligned (R={resultant:.2f}) -> possible sample tilt/astigmatism"


def summarise(labels: LabelArray, threshold: float, options: Options) -> tuple[list[Pore], Summary]:
    height, width = labels.shape
    nm_per_px = options.nm_per_px
    accepted = [r for r in region_properties(labels) if options.accepts_area(r.area)]
    pores = measure_pores(accepted, height, width, nm_per_px)
    if not pores:
        raise AnalysisError("No pores found — check polarity/threshold/crop or calibration.")

    area_um2 = (height * width) * (nm_per_px / 1000) ** 2
    pore_pixels = np.isin(labels, [region.label for region in accepted]).sum()
    framed = counting_frame(accepted, height, width)
    if len(pores) < 2:
        raise AnalysisError("Too few pores for lattice statistics (need >= 2).")

    diameters = np.array([pore.diameter_nm for pore in pores])
    eccentricities = np.array([pore.eccentricity for pore in pores])
    centers = np.array([[pore.center_x, pore.center_y] for pore in pores])
    spacings = neighbour_distances(centers) * nm_per_px
    period = float(np.median(spacings))
    period_px = period / nm_per_px

    local_psi6, psi = psi6(centers)
    coordination = voronoi_coordination(centers)
    closed = closed_cells(coordination)
    # psi6 and Voronoi return zeros and -1 for a degenerate point set.
    ordering = None
    if np.any(psi) and closed.any():
        xi_px = correlation_length(centers, psi, period_px)
        ordering = Ordering(
            hexagonal_percent=100.0 * (coordination[closed] == 6).mean(),
            local_psi6=local_psi6[closed].mean(),
            global_psi6=abs(psi[closed].mean()),
            correlation_nm=None if xi_px is None else xi_px * nm_per_px,
            searched_nm=searched_distance(centers, period_px) * nm_per_px,
        )

    return pores, Summary(
        height_px=height,
        width_px=width,
        nm_per_px=nm_per_px,
        threshold=threshold,
        porosity_percent=100.0 * pore_pixels / labels.size,
        framed_pores=framed,
        pores_per_um2=framed / area_um2,
        diameters_nm=diameters,
        major_nm=np.array([pore.major_nm for pore in pores]),
        minor_nm=np.array([pore.minor_nm for pore in pores]),
        eccentricities=eccentricities,
        tilt=tilt_verdict(eccentricities, np.array([pore.orientation_deg for pore in pores])),
        centers_px=centers,
        spacings_nm=spacings,
        period_nm=period,
        wall_nm=period - float(np.median(diameters)),
        local_psi6=local_psi6,
        coordination=coordination,
        ordering=ordering,
        pair_correlation=pair_correlation(centers, (height, width), RDF_PERIODS * period_px),
        voltage=period / options.kp,
    )


def trust_warnings(summary: Summary) -> list[str]:
    """Results that contradict physics or themselves."""
    d = summary.diameters_nm
    period = summary.period_nm
    porosity = summary.porosity_percent
    warnings = []
    if period < 50:
        warnings.append(
            f"Interpore distance {period:.0f} nm is below the ~50 nm physical "
            "floor for self-organised AAO — calibration is very likely WRONG. "
            "Re-check the scale-bar pixel length."
        )
    if period > 600:
        warnings.append(
            f"Interpore distance {period:.0f} nm is unusually large — verify the scale bar."
        )
    if d.std() / d.mean() > 0.5:
        warnings.append(
            f"Diameter spread is very broad (CV {100 * d.std() / d.mean():.0f} %) — "
            "usually means non-pore objects were segmented (debris, merged "
            "pores, panel not cropped). Inspect the overlay; tune crop / "
            "--min-pore-px / polarity."
        )
    if porosity > 60 or porosity < 2:
        warnings.append(
            f"Porosity {porosity:.0f} % is outside the plausible "
            "2-60 % range — check segmentation and calibration."
        )
    if period < float(np.median(d)):
        warnings.append(
            f"Interpore distance ({period:.0f} nm) below pore diameter "
            f"({np.median(d):.0f} nm) — geometrically impossible; segmentation "
            "or calibration is broken."
        )
    return warnings


def ordering_lines(summary: Summary) -> list[str]:
    ordering = summary.ordering
    if ordering is None:
        return ["  unavailable — degenerate/too-few pore centroids"]
    period = summary.period_nm
    xi = ordering.correlation_nm
    reach = (
        f"{xi:.0f} nm (~{xi / period:.1f} periods)"
        if xi
        else f"> {ordering.searched_nm:.0f} nm (no drop up to the largest distance searched)"
    )
    return [
        f"  hexagonal (6 nb): {ordering.hexagonal_percent:.0f} %",
        f"  local |psi6|:     {ordering.local_psi6:.2f} (1=perfect hexagon)",
        f"  global |<psi6>|:  {ordering.global_psi6:.2f}",
        f"  orient. corr. xi: {reach}",
    ]


def shell_lines(gr: PairCorrelation | None, nm_per_px: float) -> list[str]:
    if gr is None:
        return []
    shells = ", ".join(f"{gr.r_px[p] * nm_per_px:.0f}" for p in gr.peaks[:4])
    where = f" at {shells} nm" if gr.peaks.size else ""
    return [f"  g(r) shells:      {len(gr.peaks)} resolved{where}"]


def zone_lines(summary: Summary) -> list[str]:
    x = summary.centers_px[:, 0]
    width = summary.width_px
    closed = closed_cells(summary.coordination)
    lines = ["-" * 60, "Ordering by horizontal third (|psi6| / hex%):"]
    for name, start, end in (
        ("left", 0, width / 3),
        ("center", width / 3, 2 * width / 3),
        ("right", 2 * width / 3, width),
    ):
        zone = (x >= start) & (x < end) & closed
        coordination = summary.coordination[zone]
        if coordination.size:
            lines.append(
                f"  {name:7s}: {summary.local_psi6[zone].mean():.2f} / "
                f"{100 * (coordination == 6).mean():.0f} %"
            )
    return lines


def format_report(summary: Summary, options: Options, warnings: Sequence[str]) -> str:
    nm_per_px = summary.nm_per_px
    d = summary.diameters_nm
    spacings = summary.spacings_nm
    period = summary.period_nm
    double_rule = "=" * 60
    rule = "-" * 60
    lines = [
        double_rule,
        "PORE ANALYSIS",
        double_rule,
        f"Calibration:        {nm_per_px:.4f} nm/px "
        f"({options.scale_nm:g} nm = {options.scale_px:g} px)",
        f"Field of view:      {summary.width_px * nm_per_px / 1000:.2f} x "
        f"{summary.height_px * nm_per_px / 1000:.2f} um  (analysed region)",
        f"Segmentation:       {options.polarity} pores, threshold {summary.threshold:.3f}",
        rule,
        f"Porosity:           {summary.porosity_percent:.1f} %",
        f"Pore count:         {len(d)} (pores cut by any edge excluded; same set as pores.csv)",
        f"Pore density:       {summary.pores_per_um2:.1f} pores/um^2 "
        f"({summary.framed_pores} pores: "
        "cut by top/left edge included, bottom/right excluded)",
        rule,
        "Pore diameter (equivalent circle):",
        f"  mean +/- sd:      {d.mean():.1f} +/- {d.std():.1f} nm",
        f"  median:           {np.median(d):.1f} nm",
        f"  P10 / P90:        {np.percentile(d, 10):.1f} / {np.percentile(d, 90):.1f} nm",
        "Pore shape (ellipse):",
        f"  major / minor:    {summary.major_nm.mean():.1f} / {summary.minor_nm.mean():.1f} nm",
        f"  eccentricity:     {summary.eccentricities.mean():.2f}",
        f"  axis orientation: {summary.tilt}",
        rule,
        "Lattice:",
        f"  interpore dist.:  {period:.0f} nm (CV {spacings.std() / spacings.mean() * 100:.0f} %)",
        f"  wall thickness:   {summary.wall_nm:.0f} nm",
        "Ordering (hexagonal % and psi6 over pores with a closed Voronoi cell):",
        *ordering_lines(summary),
        *shell_lines(summary.pair_correlation, nm_per_px),
        rule,
        "Process (AAO inference):",
        f"  est. voltage:     ~{summary.voltage:.0f} V "
        f"(interpore {period:.0f} nm / {options.kp:g} nm/V)",
        "  note: current is a process response, NOT in the image; only "
        "voltage follows from geometry.",
        rule,
        "Limits (NOT from a top-view image): membrane thickness, pore "
        "depth/aspect, barrier layer (need cross-section); composition "
        "(need EDX/XPS).",
    ]
    if options.zones and summary.ordering is not None:
        lines += zone_lines(summary)
    if warnings:
        lines += [
            double_rule,
            "!! TRUST CHECK FAILED — results may be invalid, confirm before use:",
            *(f"  - {warning}" for warning in warnings),
        ]
    lines.append(double_rule)
    return "\n".join(lines)


def write_csv(path: str, pores: Sequence[Pore]) -> None:
    with open(path, "w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(
            ["id", "diameter_nm", "major_axis_nm", "minor_axis_nm", "eccentricity", "area_nm2"]
        )
        for number, pore in enumerate(pores, 1):
            writer.writerow(
                [
                    number,
                    f"{pore.diameter_nm:.2f}",
                    f"{pore.major_nm:.2f}",
                    f"{pore.minor_nm:.2f}",
                    f"{pore.eccentricity:.3f}",
                    f"{pore.area_nm2:.1f}",
                ]
            )


def write_overlay(work: FloatArray, labels: LabelArray, pores: Sequence[Pore], outdir: str) -> None:
    """Fill the measured pores with colour and outline the other segmented regions in grey."""
    measured: BoolArray = np.isin(labels, [pore.label for pore in pores])
    overlay = overlay_labels(np.where(measured, labels, 0), image=work, bg_label=0, alpha=0.4)
    rejected = (labels > 0) & ~measured
    overlay[rejected & ~ndi.binary_erosion(rejected)] = REJECTED_GRAY
    save_image(os.path.join(outdir, "overlay.png"), to_ubyte(np.clip(overlay, 0, 1)))


def write_figures(work: FloatArray, summary: Summary, outdir: str) -> None:
    """Histograms, g(r), defect map, |psi6| order map."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    def finish(name: str) -> None:
        plt.tight_layout()
        plt.savefig(os.path.join(outdir, name), dpi=110)
        plt.close()

    def histogram(ax: Axes, values: FloatArray, color: str, xlabel: str, title: str) -> None:
        middle = np.median(values)
        ax.hist(values, bins=25, color=color, edgecolor="k", alpha=0.85)
        ax.axvline(middle, color="r", ls="--", label=f"median {middle:.0f} nm")
        ax.set_xlabel(xlabel)
        ax.set_ylabel("Count")
        ax.legend()
        ax.set_title(title)

    nm_per_px = summary.nm_per_px
    diameters = summary.diameters_nm
    gr = summary.pair_correlation
    cols = 2 if gr is None else 3
    axes: Sequence[Axes] = plt.subplots(1, cols, figsize=(5.5 * cols, 4))[1]
    histogram(axes[0], diameters, "#33aa77", "Pore diameter, nm", f"Diameter (N={len(diameters)})")
    histogram(
        axes[1],
        summary.spacings_nm,
        "#3377bb",
        "Interpore distance, nm",
        "Nearest-neighbour distance",
    )
    if gr is not None:
        axes[2].plot(gr.r_px * nm_per_px, gr.g, "-")
        axes[2].axhline(1, color="gray", ls=":")
        axes[2].plot(gr.r_px[gr.peaks] * nm_per_px, gr.g[gr.peaks], "rv")
        axes[2].set_xlabel("r, nm")
        axes[2].set_ylabel("g(r)")
        axes[2].set_title("Pair correlation g(r)")
    finish("histograms.png")

    if summary.ordering is None:
        return

    x, y = summary.centers_px[:, 0], summary.centers_px[:, 1]
    _, ax = plt.subplots(figsize=(10, 7))
    ax.imshow(work, cmap="gray")
    for sides, colour in (
        (5, "#2255ff"),
        (6, "#888888"),
        (7, "#ff2222"),
        (4, "#00cccc"),
        (8, "#ffaa00"),
    ):
        match = summary.coordination == sides
        if match.any():
            label = f"{sides} nb ({match.sum()})"
            ax.scatter(x[match], y[match], s=14, c=colour, label=label, edgecolors="none")
    ax.legend(loc="upper right", framealpha=0.9, fontsize=9)
    ax.set_title("Coordination map: grey=6 (hex), blue=5 / red=7 = defects")
    ax.axis("off")
    finish("defect_map.png")

    _, ax = plt.subplots(figsize=(10, 7))
    points = ax.scatter(
        x * nm_per_px / 1000,
        (summary.height_px - y) * nm_per_px / 1000,
        c=summary.local_psi6,
        cmap="RdYlGn",
        s=16,
        vmin=0.3,
        vmax=1,
    )
    ax.set_aspect("equal")
    ax.set_xlabel("um")
    ax.set_ylabel("um")
    ax.set_title("Local orientational order |psi6| (green = hexagonal)")
    plt.colorbar(points, ax=ax, fraction=0.046)
    finish("order_map.png")


def run(options: Options) -> int:
    gray = load_gray(options.image)
    try:
        os.makedirs(options.outdir, exist_ok=True)
    except OSError as error:
        raise AnalysisError(f"Cannot create the output directory: {error}") from error
    refuse_to_overwrite(options)
    work = crop_region(gray, options.top, options.bottom, options.left, options.right)
    if options.threshold is None and not np.isfinite(work).all():
        raise AnalysisError(
            "The region contains pixels that are not finite numbers, so no threshold can be "
            "derived from it; crop them out or give --threshold."
        )
    labels, threshold = segment(work, options.polarity, options.threshold)
    pores, summary = summarise(labels, threshold, options)

    warnings = trust_warnings(summary)
    report = format_report(summary, options, warnings)
    print(report)
    with open(os.path.join(options.outdir, "pore_report.txt"), "w", encoding="utf-8") as file:
        file.write(report + "\n")
    write_csv(os.path.join(options.outdir, "pores.csv"), pores)
    if options.figures:
        write_overlay(work, labels, pores, options.outdir)
        try:
            write_figures(work, summary, options.outdir)
        except ImportError:
            print(
                "matplotlib not installed — skipping the histograms and the maps.", file=sys.stderr
            )
    print(f"\nOutputs in: {os.path.abspath(options.outdir)}")
    return 2 if warnings else 0


def main(argv: Sequence[str] | None = None) -> int:
    # The report has characters some terminal encodings lack; losing one must not lose the run.
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        return run(parse_options(argv))
    except AnalysisError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
