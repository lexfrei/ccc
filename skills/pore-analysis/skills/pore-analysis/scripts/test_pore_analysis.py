"""Tests for pore_analysis.py.

Pins the contracts that are easy to break: the radial distribution g(r) is a
real translational metric distinct from the orientational correlation length;
degenerate/collinear centroid sets that Qhull cannot tessellate degrade to
empty ordering instead of raising; the tilt verdict does not fire on
near-circular pores where orientation is numerical noise; and the end-to-end
exit-code contract holds (0 ok / 2 trust-check failed).
"""

from __future__ import annotations

import io
import runpy
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pore_analysis as pa
import pytest
from numpy.typing import NDArray
from skimage import draw

SCRIPT: str = str(Path(pa.__file__))

disk_pixels: Callable[..., tuple[NDArray[np.int64], NDArray[np.int64]]] = draw.disk


def hex_points(nx: int = 12, ny: int = 12, a: float = 20.0) -> pa.FloatArray:
    """Ideal hexagonal lattice of points."""
    pts = []
    for j in range(ny):
        for i in range(nx):
            pts.append((i * a + (j % 2) * a / 2, j * a * np.sqrt(3) / 2))
    return np.array(pts, dtype=float)


def make_image(
    path: str, a_px: int = 24, r_px: int = 6, nx: int = 22, ny: int = 22, margin: int = 20
) -> tuple[int, int]:
    """Synthetic SEM-like image: dark circular pores on a hexagonal lattice."""
    h = int(margin * 2 + (ny - 1) * a_px * np.sqrt(3) / 2) + r_px
    w = margin * 2 + nx * a_px + r_px
    img = np.full((h, w), 0.8)
    for j in range(ny):
        for i in range(nx):
            x = margin + i * a_px + (j % 2) * a_px / 2
            y = margin + j * a_px * np.sqrt(3) / 2
            rr, cc = disk_pixels((y, x), r_px, shape=img.shape)
            img[rr, cc] = 0.05
    pa.save_image(path, pa.to_ubyte(img))
    return w, h


# --- ordering: hexagonal lattice scores near 1 ----------------------------- #
def test_psi6_hexagonal_is_ordered() -> None:
    pts = hex_points()
    local6, _ = pa.psi6(pts)
    # Interior points (away from the boundary) should be near-perfect hexagons.
    cx, cy = pts[:, 0].mean(), pts[:, 1].mean()
    interior = (np.abs(pts[:, 0] - cx) < 60) & (np.abs(pts[:, 1] - cy) < 60)
    assert local6[interior].mean() > 0.9


# --- QhullError hardening: degenerate sets must not crash ------------------ #
def test_psi6_collinear_does_not_crash() -> None:
    pts = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [4, 0]], dtype=float)
    local6, psi = pa.psi6(pts)  # would raise QhullError before the fix
    assert local6.shape == (5,)
    assert not np.any(psi)


def test_voronoi_collinear_does_not_crash() -> None:
    pts = np.array([[0, 0], [1, 0], [2, 0], [3, 0], [4, 0]], dtype=float)
    coord = pa.voronoi_coordination(pts)  # would raise QhullError before
    assert coord.shape == (5,)
    assert np.all(coord == -1)


def test_geometry_few_points() -> None:
    pts = np.array([[0.0, 0.0], [1.0, 1.0]])
    assert not np.any(pa.psi6(pts)[0])
    assert np.all(pa.voronoi_coordination(pts) == -1)


# --- g(r) is a real radial distribution, distinct from g6 ------------------ #
def test_pair_correlation_first_peak_at_lattice_constant() -> None:
    a = 20.0
    pts = hex_points(a=a)
    span = pts.max(axis=0) - pts.min(axis=0)
    gr = pa.pair_correlation(pts, (span[1] + a, span[0] + a), 6 * a)
    assert gr is not None
    r, _, peaks = gr
    assert peaks.size >= 1
    first_peak_r = r[peaks[0]]
    assert abs(first_peak_r - a) < 0.25 * a  # first shell at the lattice const


def test_gr_and_correlation_length_are_distinct_quantities() -> None:
    pts = hex_points(a=20.0)
    gr = pa.pair_correlation(pts, (260, 260), 120)
    _, psi = pa.psi6(pts)
    xi = pa.correlation_length(pts, psi, 20.0)
    # g(r) returns (r, g, peaks) — translational; correlation_length returns a
    # scalar/None — orientational. They are not the same object or type.
    assert isinstance(gr, tuple) and len(gr) == 3
    assert xi is None or np.isscalar(xi)


def test_correlation_length_guards_degenerate() -> None:
    pts = np.array([[0, 0], [1, 0], [2, 0]], dtype=float)
    assert pa.correlation_length(pts, np.zeros(3, complex), 1.0) is None


# --- end-to-end: clean image, exit 0, no tilt claim on round pores --------- #
def run_main(image: Path, out: Path, *options: str, scale_px: str = "50") -> int:
    return pa.main(
        [str(image), "--scale-px", scale_px, "--scale-nm", "200", "--outdir", str(out), *options]
    )


def test_main_clean_image_exit0(tmp_path: Path) -> None:
    img = tmp_path / "clean.png"
    make_image(str(img))
    out = tmp_path / "out"
    rc = run_main(img, out, "--no-figures")
    assert rc == 0
    report = (out / "pore_report.txt").read_text(encoding="utf-8")
    # Round pores: tilt must NOT be inferred from orientation noise.
    assert "near-circular" in report
    assert "sample tilt" not in report.split("near-circular")[0][-200:]


def test_main_bad_scale_triggers_trust_check(tmp_path: Path) -> None:
    img = tmp_path / "bad.png"
    make_image(str(img))
    out = tmp_path / "out"
    # scale-px far too large -> interpore distance below the 50 nm floor.
    rc = run_main(img, out, "--no-figures", scale_px="200")
    assert rc == 2
    assert "TRUST CHECK FAILED" in (out / "pore_report.txt").read_text(encoding="utf-8")


def test_gr_reported_in_output(tmp_path: Path) -> None:
    img = tmp_path / "c.png"
    make_image(str(img))
    out = tmp_path / "out"
    run_main(img, out, "--no-figures")
    assert "g(r) shells:" in (out / "pore_report.txt").read_text(encoding="utf-8")


# --- one small image, measured end to end ---------------------------------- #
DISKS: tuple[tuple[int, int, int], ...] = (
    (22, 20, 7),
    (20, 58, 8),
    (24, 97, 6),
    (55, 40, 9),
    (57, 79, 7),
    (54, 115, 8),
    (90, 21, 6),
    (92, 60, 8),
    (88, 98, 9),
    (0, 75, 6),
)

REPORT: str = """\
============================================================
PORE ANALYSIS
============================================================
Calibration:        4.0000 nm/px (200 nm = 50 px)
Field of view:      0.54 x 0.46 um  (analysed region)
Segmentation:       dark pores, threshold 0.052
------------------------------------------------------------
Porosity:           10.6 %
Pore count:         9 (pores cut by any edge excluded; same set as pores.csv)
Pore density:       40.3 pores/um^2 (10 pores: cut by top/left edge included, bottom/right excluded)
------------------------------------------------------------
Pore diameter (equivalent circle):
  mean +/- sd:      59.3 +/- 8.6 nm
  median:           62.7 nm
  P10 / P90:        47.1 / 71.2 nm
Pore shape (ellipse):
  major / minor:    59.3 / 59.3 nm
  eccentricity:     0.00
  axis orientation: pores near-circular — axis orientation not meaningful, no tilt inference
------------------------------------------------------------
Lattice:
  interpore dist.:  152 nm (CV 4 %)
  wall thickness:   90 nm
Ordering (hexagonal % and psi6 over pores with a closed Voronoi cell):
  hexagonal (6 nb): 50 %
  local |psi6|:     0.97 (1=perfect hexagon)
  global |<psi6>|:  0.97
  orient. corr. xi: 419 nm (~2.8 periods)
  g(r) shells:      1 resolved at 160 nm
------------------------------------------------------------
Process (AAO inference):
  est. voltage:     ~61 V (interpore 152 nm / 2.5 nm/V)
  note: current is a process response, NOT in the image; only voltage follows from geometry.
------------------------------------------------------------
Limits (NOT from a top-view image): membrane thickness, pore depth/aspect, \
barrier layer (need cross-section); composition (need EDX/XPS).
------------------------------------------------------------
Ordering by horizontal third (|psi6| / hex%):
  left   : 0.98 / 0 %
  center : 0.97 / 100 %
============================================================
"""


def draw_disks(
    disks: Sequence[tuple[int, int, int]], height: int = 115, width: int = 135
) -> pa.FloatArray:
    """Dark disks (row, column, radius) on a bright matrix."""
    image = np.full((height, width), 0.8)
    for row, column, radius in disks:
        image[disk_pixels((row, column), radius, shape=image.shape)] = 0.05
    return image


@pytest.fixture
def small_image(tmp_path: Path) -> Path:
    path = tmp_path / "small.png"
    pa.save_image(str(path), pa.to_ubyte(draw_disks(DISKS)))
    return path


def save(path: Path, pixels: NDArray[Any]) -> Path:
    pa.save_image(str(path), pixels)
    return path


def test_report_and_csv_are_pinned(
    small_image: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    assert run_main(small_image, out, "--no-figures", "--zones") == 0
    assert (out / "pore_report.txt").read_text(encoding="utf-8") == REPORT
    assert capsys.readouterr().out == f"{REPORT}\nOutputs in: {out}\n"
    # Rows follow the top-left pixel of each pore; the disk cut by the top edge has none.
    assert (out / "pores.csv").read_bytes().decode().split("\r\n") == [
        "id,diameter_nm,major_axis_nm,minor_axis_nm,eccentricity,area_nm2",
        "1,62.70,62.70,62.70,0.000,3088.0",
        "2,54.35,54.30,54.30,0.000,2320.0",
        "3,47.12,47.14,47.14,0.000,1744.0",
        "4,71.22,71.24,71.24,0.000,3984.0",
        "5,62.70,62.70,62.70,0.000,3088.0",
        "6,54.35,54.30,54.30,0.000,2320.0",
        "7,71.22,71.24,71.24,0.000,3984.0",
        "8,47.12,47.14,47.14,0.000,1744.0",
        "9,62.70,62.70,62.70,0.000,3088.0",
        "",
    ]
    assert sorted(path.name for path in out.iterdir()) == ["pore_report.txt", "pores.csv"]


def test_figures_are_written(small_image: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert run_main(small_image, out) == 0
    assert {path.name for path in out.glob("*.png")} == {
        "histograms.png",
        "overlay.png",
        "defect_map.png",
        "order_map.png",
    }
    assert pa.read_image(str(out / "overlay.png")).shape == (115, 135, 3)


@pytest.mark.parametrize(
    ("shift", "whole"), [(0, 81), (3, 81), (6, 100), (10, 100), (13, 100), (19, 81)]
)
def test_density_of_a_lattice_is_exact(shift: int, whole: int) -> None:
    # A square lattice with a period of 20 px has one pore per 400 px, so a 200 x 200 region
    # holds 100. The shifts 14 to 16 are left out: at 14 a pore ends in the last row, at 15 and 16
    # a cut one shows less than the 10 px size limit.
    # At 4 nm/px the density is 100 / 0.8^2 = 156.25 per um^2.
    centers = [
        (row, column, 6)
        for row in range(shift - 20, 240, 20)
        for column in range(shift - 20, 240, 20)
    ]
    labels, threshold = pa.segment(draw_disks(centers, 200, 200), "dark", None)
    options = pa.parse_options(["image.png", "--scale-px", "50", "--scale-nm", "200"])
    pores, summary = pa.summarise(labels, threshold, options)
    assert summary.framed_pores == 100
    assert summary.pores_per_um2 == pytest.approx(156.25)
    assert len(pores) == whole


def test_overlay_fills_measured_pores_and_outlines_the_rest(tmp_path: Path) -> None:
    # The matrix is black, so a pixel is coloured only where the overlay paints it.
    work = np.zeros((60, 90))
    labels = np.zeros((60, 90), np.int32)
    labels[20:30, 20:30] = 1
    labels[40:50, 0:10] = 2  # cut by the left edge
    labels[20:22, 60:62] = 3  # 4 px, below --min-pore-px
    regions = [region for region in pa.region_properties(labels) if region.area >= 10]
    pores = pa.measure_pores(regions, 60, 90, 1.0)
    assert [pore.label for pore in pores] == [1]
    pa.write_overlay(work, labels, pores, str(tmp_path))
    overlay = pa.read_image(str(tmp_path / "overlay.png"))
    is_gray = np.ptp(overlay, axis=2) == 0
    assert not is_gray[20:30, 20:30].any()
    assert is_gray[labels != 1].all()
    painted = np.zeros((60, 90), bool)
    painted[40:50, 0:10] = True
    painted[41:49, 1:9] = False
    painted[20:22, 60:62] = True
    np.testing.assert_array_equal(np.isin(overlay[..., 0], [127, 128]) & is_gray, painted)


def test_two_pores_have_no_ordering_and_no_maps(tmp_path: Path) -> None:
    image = save(tmp_path / "two.png", pa.to_ubyte(draw_disks([(50, 40, 9), (50, 80, 9)])))
    out = tmp_path / "out"
    run_main(image, out, "--zones")
    report = (out / "pore_report.txt").read_text(encoding="utf-8")
    assert "  unavailable — degenerate/too-few pore centroids" in report
    assert "Ordering by horizontal third" not in report
    assert {path.name for path in out.glob("*.png")} == {"histograms.png", "overlay.png"}


def test_figures_without_pair_correlation(small_image: Path, tmp_path: Path) -> None:
    options = pa.parse_options([str(small_image), "--scale-px", "50", "--scale-nm", "200"])
    work = pa.load_gray(str(small_image))
    labels, threshold = pa.segment(work, "dark", None)
    _, summary = pa.summarise(labels, threshold, options)
    lonely = replace(summary, pair_correlation=None, ordering=None)
    pa.write_figures(work, lonely, str(tmp_path))
    assert (tmp_path / "histograms.png").exists()
    assert "g(r)" not in pa.format_report(lonely, options, [])


def test_missing_matplotlib_keeps_the_numbers_and_the_overlay(
    small_image: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "matplotlib", None)
    out = tmp_path / "out"
    assert run_main(small_image, out) == 0
    assert (
        capsys.readouterr().err
        == "matplotlib not installed — skipping the histograms and the maps.\n"
    )
    assert sorted(path.name for path in out.iterdir()) == [
        "overlay.png",
        "pore_report.txt",
        "pores.csv",
    ]


# --- refusals: exit 1 with one line on stderr ------------------------------ #
@pytest.mark.parametrize(
    ("disks", "options", "message"),
    [
        (DISKS, ["--scale-px", "0"], "--scale-px must be positive."),
        (DISKS, ["--scale-px", "nan"], "--scale-px must be a finite number."),
        (DISKS, ["--scale-nm", "-200"], "--scale-nm must be positive."),
        (DISKS, ["--scale-nm", "inf"], "--scale-nm must be a finite number."),
        (DISKS, ["--kp", "0"], "--kp must be positive."),
        (DISKS, ["--top", "-40"], "--top must not be negative."),
        (DISKS, ["--bottom", "-1"], "--bottom must not be negative."),
        (DISKS, ["--left", "-1"], "--left must not be negative."),
        (DISKS, ["--right", "-1"], "--right must not be negative."),
        (DISKS, ["--top", "115"], "Crop margins leave an empty region."),
        (DISKS, ["--left", "100", "--right", "35"], "Crop margins leave an empty region."),
        (
            DISKS,
            ["--max-pore-px", "5"],
            "No pores found — check polarity/threshold/crop or calibration.",
        ),
        (DISKS[:1], [], "Too few pores for lattice statistics (need >= 2)."),
    ],
)
def test_refusals(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    disks: Sequence[tuple[int, int, int]],
    options: list[str],
    message: str,
) -> None:
    image = save(tmp_path / "image.png", pa.to_ubyte(draw_disks(disks)))
    assert run_main(image, tmp_path / "out", *options) == 1
    assert capsys.readouterr().err == message + "\n"


def test_malformed_command_line_is_not_a_trust_failure(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        pa.main(["image.png", "--scale-px", "50"])
    assert stopped.value.code == 1
    assert "arguments are required: --scale-nm" in capsys.readouterr().err


def test_the_input_image_is_never_an_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = save(tmp_path / "overlay.png", pa.to_ubyte(draw_disks(DISKS)))
    before = image.read_bytes()
    assert run_main(image, tmp_path) == 1
    assert "may overwrite" in capsys.readouterr().err
    assert [path.name for path in tmp_path.iterdir()] == ["overlay.png"]
    assert image.read_bytes() == before


def test_the_input_is_recognised_by_its_bare_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = save(tmp_path / "overlay.png", pa.to_ubyte(draw_disks(DISKS)))
    before = image.read_bytes()
    monkeypatch.chdir(tmp_path)
    assert pa.main(["overlay.png", "--scale-px", "50", "--scale-nm", "200"]) == 1
    assert image.read_bytes() == before


@pytest.mark.parametrize(
    ("image", "outdir"), [("overlay.png", "new/.."), ("~/overlay.png", "."), ("link.png", ".")]
)
def test_the_input_is_recognised_behind_another_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, image: str, outdir: str
) -> None:
    original = save(tmp_path / "overlay.png", pa.to_ubyte(draw_disks(DISKS)))
    before = original.read_bytes()
    (tmp_path / "link.png").symlink_to(original)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert run_main(Path(image), Path(outdir)) == 1
    assert original.read_bytes() == before


def test_an_output_directory_that_is_a_file(
    small_image: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_main(small_image, small_image) == 1
    assert capsys.readouterr().err.startswith("Cannot create the output directory: ")


def test_an_input_that_is_not_replaced_is_accepted(tmp_path: Path) -> None:
    image = save(tmp_path / "overlay.png", pa.to_ubyte(draw_disks(DISKS)))
    before = image.read_bytes()
    assert run_main(image, tmp_path, "--no-figures") == 0
    assert image.read_bytes() == before


def test_a_url_can_be_measured_twice(small_image: Path, tmp_path: Path) -> None:
    arguments = [small_image.as_uri(), "--scale-px", "50", "--scale-nm", "200", "--no-figures"]
    for _ in range(2):
        assert pa.main([*arguments, "--outdir", str(tmp_path)]) == 0


# --- image input ----------------------------------------------------------- #
def test_colour_and_alpha_are_reduced_to_gray(tmp_path: Path) -> None:
    gray = pa.to_ubyte(draw_disks(DISKS))
    opaque = np.full_like(gray, 255)
    expected = pa.load_gray(str(save(tmp_path / "gray.png", gray)))
    rgb = pa.load_gray(str(save(tmp_path / "rgb.png", np.dstack([gray] * 3))))
    rgba = pa.load_gray(str(save(tmp_path / "rgba.png", np.dstack([gray] * 3 + [opaque]))))
    np.testing.assert_allclose(rgb, expected, rtol=1e-12)
    np.testing.assert_array_equal(rgba, rgb)


def test_gray_with_alpha_equals_gray(tmp_path: Path) -> None:
    gray = pa.to_ubyte(draw_disks(DISKS))
    expected = pa.load_gray(str(save(tmp_path / "gray.png", gray)))
    with_alpha = save(tmp_path / "alpha.png", np.dstack([gray, np.full_like(gray, 255)]))
    np.testing.assert_array_equal(pa.load_gray(str(with_alpha)), expected)


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("missing.png", None, "Cannot read the image"),
        ("text.png", b"not an image", "Cannot read the image"),
        ("cut.tif", b"II*\x00\x08\x00", "Cannot read the image"),
        ("broken.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, "Cannot read the image"),
    ],
)
def test_unreadable_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    content: bytes | None,
    message: str,
) -> None:
    path = tmp_path / name
    if content is not None:
        path.write_bytes(content)
    assert run_main(path, tmp_path / "out") == 1
    complaint = capsys.readouterr().err
    assert complaint.startswith(message)
    assert complaint.count("\n") == 1


@pytest.mark.parametrize(
    ("pixels", "message"),
    [
        (np.zeros((5, 40, 40), np.uint8), "Expected one greyscale or colour picture"),
        (np.full((40, 40), np.nan, np.float32), "The region contains pixels that are not finite"),
    ],
)
def test_unusable_pixels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pixels: NDArray[Any], message: str
) -> None:
    image = save(tmp_path / "image.tif", pixels)
    assert run_main(image, tmp_path / "out") == 1
    assert capsys.readouterr().err.startswith(message)


def test_nan_outside_the_measurement_does_not_stop_it(tmp_path: Path) -> None:
    pixels = draw_disks(DISKS).astype(np.float32)
    panel = np.full((10, pixels.shape[1]), np.nan, np.float32)
    image = save(tmp_path / "panel.tif", np.vstack([pixels, panel]))
    assert run_main(image, tmp_path / "cropped", "--no-figures", "--bottom", "10") == 0
    # With a given threshold a nan pixel is matrix, because no comparison with it is true.
    assert run_main(image, tmp_path / "manual", "--no-figures", "--threshold", "0.4") == 0


def test_crop_region_margins() -> None:
    pixels = np.arange(20.0).reshape(4, 5)
    np.testing.assert_array_equal(pa.crop_region(pixels, top=1, bottom=2, left=1, right=3), [[6.0]])


# --- segmentation ---------------------------------------------------------- #
def test_polarity_and_manual_threshold() -> None:
    dark = draw_disks(DISKS)
    dark_labels, otsu = pa.segment(dark, "dark", None)
    light_labels, manual = pa.segment(1 - dark, "light", 0.5)
    assert 0.05 < otsu < 0.8
    assert manual == 0.5
    np.testing.assert_array_equal(dark_labels, light_labels)
    assert dark_labels.max() == len(DISKS)


def test_a_bright_spot_inside_a_pore_belongs_to_it() -> None:
    image = draw_disks([(30, 30, 12)], 60, 60)
    solid = pa.segment(image, "dark", None)[0]
    image[28:33, 28:33] = 0.8
    np.testing.assert_array_equal(pa.segment(image, "dark", None)[0], solid)


def test_axes_of_an_ellipse() -> None:
    rows, columns = np.mgrid[:60, :60]
    ellipse = ((rows - 30) / 12) ** 2 + ((columns - 30) / 6) ** 2 < 1
    regions = pa.region_properties(pa.label_regions(ellipse))
    (pore,) = pa.measure_pores(regions, 60, 60, 2.0)
    # Semi-axes 12 and 6 px at 2 nm/px: 48 and 24 nm, sqrt(1 - 1/4) = 0.866, long axis upright.
    assert pore.major_nm == pytest.approx(48, abs=1)
    assert pore.minor_nm == pytest.approx(24, abs=1)
    # Axes within 1 nm keep their ratio within 0.469..0.532, hence 0.847..0.883.
    assert pore.eccentricity == pytest.approx(0.866, abs=0.02)
    assert pore.orientation_deg == pytest.approx(0, abs=1e-6)
    assert pore.area_nm2 == ellipse.sum() * 4


@pytest.mark.parametrize("edge", ["top", "bottom", "left", "right"])
def test_a_pore_touching_any_edge_is_not_measured(edge: str) -> None:
    labels = np.zeros((40, 40), np.int32)
    labels[{"top": slice(0, 5), "bottom": slice(35, 40)}.get(edge, slice(10, 15))] = 1
    columns = {"left": slice(0, 5), "right": slice(35, 40)}.get(edge, slice(10, 15))
    keep = np.zeros(40, bool)
    keep[columns] = True
    labels[:, ~keep] = 0
    assert pa.measure_pores(pa.region_properties(labels), 40, 40, 1.0) == []


def test_area_limits_are_inclusive(small_image: Path) -> None:
    limits = ["--min-pore-px", "10", "--max-pore-px", "20"]
    options = pa.parse_options([str(small_image), "--scale-px", "1", "--scale-nm", "1", *limits])
    assert [options.accepts_area(area) for area in (9, 10, 20, 21)] == [False, True, True, False]


# --- ordering metrics ------------------------------------------------------ #
def test_voronoi_coordination_of_a_hexagon() -> None:
    angles = np.radians([0, 60, 120, 180, 240, 300])
    ring = np.column_stack([np.cos(angles), np.sin(angles)])
    points = np.vstack([[0.0, 0.0], ring])
    assert pa.voronoi_coordination(points).tolist() == [6, -1, -1, -1, -1, -1, -1]


def test_psi6_averages_skip_the_rim() -> None:
    # A cross: only the centre has a closed cell. Its neighbours lie at 0, 90, 180 and 270
    # degrees, so psi6 = (1 - 1 + 1 - 1) / 4 = 0. An arm sees the centre and two other arms at
    # 180, 135 and 225 degrees: |1 + i - i| / 3 = 1/3. All five pores would average 4/15.
    image = draw_disks([(60, 60, 6), (30, 60, 6), (90, 60, 6), (60, 30, 6), (60, 90, 6)], 120, 120)
    labels, threshold = pa.segment(image, "dark", None)
    options = pa.parse_options(["image.png", "--scale-px", "1", "--scale-nm", "4"])
    _, summary = pa.summarise(labels, threshold, options)
    assert np.count_nonzero(pa.closed_cells(summary.coordination)) == 1
    assert summary.local_psi6.mean() == pytest.approx(4 / 15)
    assert summary.ordering is not None
    assert summary.ordering.local_psi6 == pytest.approx(0, abs=1e-12)
    assert summary.ordering.global_psi6 == pytest.approx(0, abs=1e-12)
    assert summary.ordering.hexagonal_percent == 0


def test_perfect_patch_gives_one_for_every_closed_cell() -> None:
    points = hex_points(9, 9)
    local, _ = pa.psi6(points)
    interior = [j * 9 + i for j in range(2, 7) for i in range(2, 7)]
    assert pa.closed_cells(pa.voronoi_coordination(points))[interior].all()
    np.testing.assert_allclose(local[interior], 1, atol=1e-9)


def test_pair_correlation_needs_a_pair() -> None:
    assert pa.pair_correlation(np.zeros((1, 2)), (10, 10), 5.0) is None
    assert pa.pair_correlation(np.array([[0.0, 0.0], [9.0, 0.0]]), (10, 10), 5.0) is None


def test_uncorrelated_points_average_one() -> None:
    n, side, rmax = 4000, 1000.0, 20.0
    points = np.random.default_rng(11).random((n, 2)) * side
    gr = pa.pair_correlation(points, (side, side), rmax)
    assert gr is not None
    # Weighting each shell by its radius turns the mean into pairs found / pairs expected.
    # The bins cover 1/12 to 20 + 1/12 px, so 4000^2 / 1000^2 * pi * 403.33 / 2 = 10137 pairs
    # are expected and one sigma is 1 / sqrt(10137).
    mean = np.average(gr.g, weights=gr.r_px)
    # The missing edge correction, 4r / (pi L) - r^2 / (pi L^2), averaged with weight r.
    edge_loss = 4 * (2 / 3 * rmax) / (np.pi * side) - (rmax**2 / 2) / (np.pi * side**2)
    assert abs(mean - (1 - edge_loss)) < 3 / np.sqrt(10137)


def test_pair_correlation_of_one_pair_by_hand() -> None:
    gr = pa.pair_correlation(np.array([[0.0, 0.0], [3.2, 0.0]]), (10, 10), 4.0, nbins=4)
    assert gr is not None
    np.testing.assert_allclose(gr.r_px, [1, 2, 3, 4])
    # One pair in the shell 2.5..3.5: 1 / (2^2 / 100 * pi * 3 * 1) = 2.6526.
    np.testing.assert_allclose(gr.g, [0, 0, 2.6526, 0], atol=1e-4)


def test_no_drop_reports_only_the_distance_searched(small_image: Path) -> None:
    square = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]])
    assert pa.searched_distance(square, 1.0) == pytest.approx(np.sqrt(2))
    row = np.column_stack([np.arange(20.0), np.zeros(20)])
    assert pa.searched_distance(row, 1.0) == 7.0

    options = pa.parse_options([str(small_image), "--scale-px", "50", "--scale-nm", "200"])
    labels, threshold = pa.segment(pa.load_gray(str(small_image)), "dark", None)
    _, summary = pa.summarise(labels, threshold, options)
    assert summary.ordering is not None
    # The farthest pair is (22, 20) and (88, 98): hypot(66, 78) = 102.18 px, 408.7 nm.
    no_drop = replace(summary, ordering=replace(summary.ordering, correlation_nm=None))
    assert "> 409 nm (no drop up to the largest distance searched)" in pa.format_report(
        no_drop, options, []
    )


def jittered_lattice(jitter: float, seed: int) -> pa.FloatArray:
    points = hex_points(20, 20, 24.0)
    return points + np.random.default_rng(seed).normal(0, jitter, points.shape)


@pytest.mark.parametrize(
    ("points", "shells"),
    [
        (np.random.default_rng(7).random((400, 2)) * [480, 416], 0),
        (jittered_lattice(3.0, 7), 4),
        (jittered_lattice(0.6, 7), 6),
    ],
    ids=["random", "3 px jitter", "0.6 px jitter"],
)
def test_noise_is_not_a_shell(points: pa.FloatArray, shells: int) -> None:
    gr = pa.pair_correlation(points, (416, 480), 6 * 24.0)
    assert gr is not None
    assert len(gr.peaks) == shells


@pytest.mark.parametrize("rounding", [1 - 1e-12, 1, 1 + 1e-12])
def test_first_shell_of_a_perfect_lattice_is_the_lattice_constant(rounding: float) -> None:
    gr = pa.pair_correlation(hex_points(20, 20, 24.0) * rounding, (416, 480), 6 * 24.0)
    assert gr is not None
    assert gr.r_px[gr.peaks[0]] == pytest.approx(24.0)


@pytest.mark.parametrize("scale", [1, 19 / 7, 25 / 7, 5])
def test_equal_shells_do_not_depend_on_rounding(scale: float) -> None:
    # Separate pairs far apart: 7 at a distance of 35 bins and 8 at 40 give equal heights,
    # because 7 / 35 = 8 / 40, and only one of two peaks this close is kept.
    points = separate_pairs([35.0] * 7 + [40.0] * 8)
    gr = pa.pair_correlation(points * scale, (1000 * scale, 15000 * scale), 120 * scale)
    assert gr is not None
    np.testing.assert_allclose(gr.r_px[gr.peaks] / scale, [40.0])


def test_the_last_bin_is_complete() -> None:
    # Bins are 1 px wide and centred on whole numbers, so 120.4 belongs to the last one.
    gr = pa.pair_correlation(np.array([[0.0, 0.0], [120.4, 0.0]]), (200, 200), 120.0)
    assert gr is not None
    assert np.flatnonzero(gr.g).tolist() == [119]


def separate_pairs(distances: Sequence[float]) -> pa.FloatArray:
    """Pairs of points with the given distances, too far from each other to interact."""
    starts = np.array([[1000.0 * i, 0.0] for i in range(len(distances))])
    return np.vstack([starts, starts + np.column_stack([distances, np.zeros(len(distances))])])


@pytest.mark.parametrize(("pairs", "shells"), [(125, 0), (135, 1)])
def test_a_shell_stands_three_sigma_above_one(pairs: int, shells: int) -> None:
    # The area is chosen so that uncorrelated points put 100 pairs into the bin at 40, where
    # one sigma is 10 pairs: 125 pairs are 2.5 sigma above the expectation, 135 are 3.5.
    distance = 40.0
    area = (2 * pairs) ** 2 * np.pi * distance / 100
    gr = pa.pair_correlation(separate_pairs([distance] * pairs), (1, area), 120.0)
    assert gr is not None
    assert len(gr.peaks) == shells


@pytest.mark.parametrize(("second", "shells"), [(42, 1), (43, 2)])
def test_shells_are_eight_bins_apart(second: float, shells: int) -> None:
    # 0.4 of an interpore distance is 8 of the 120 bins that cover 6 of them.
    points = separate_pairs([35.0] * 8 + [second] * 7)
    gr = pa.pair_correlation(points, (1000, 15000), 120.0)
    assert gr is not None
    assert len(gr.peaks) == shells


def test_correlation_length_boundaries() -> None:
    square = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]])
    assert pa.correlation_length(square, np.ones(4, complex), 0.1) is None
    assert pa.correlation_length(square, np.ones(4, complex), 1.0) is None
    # Distances 1 and sqrt(2) share the bin [1.0, 1.5), whose centre is 1.25.
    assert pa.correlation_length(square, np.array([1, -1, -1, 1], complex), 1.0) == 1.25


@pytest.mark.parametrize(
    ("eccentricity", "orientations", "verdict"),
    [
        (0.34, [10.0, 10.0], "pores near-circular"),
        (0.35, [10.0, 10.0], "aligned (R=1.00)"),
        (0.80, [0.0, 90.0], "random"),
        # Two axes at an angle t give R = cos(t): 0.52 at 59 degrees, 0.48 at 61.
        (0.80, [0.0, 59.0], "aligned (R=0.52)"),
        (0.80, [0.0, 61.0], "random"),
    ],
)
def test_tilt_verdict(eccentricity: float, orientations: list[float], verdict: str) -> None:
    eccentricities = np.full(len(orientations), eccentricity)
    assert pa.tilt_verdict(eccentricities, np.array(orientations)).startswith(verdict)


def test_trust_warnings(small_image: Path) -> None:
    options = pa.parse_options([str(small_image), "--scale-px", "50", "--scale-nm", "200"])
    labels, threshold = pa.segment(pa.load_gray(str(small_image)), "dark", None)
    _, summary = pa.summarise(labels, threshold, options)

    def starts(changed: pa.Summary) -> list[str]:
        return [text[:24] for text in pa.trust_warnings(changed)]

    assert starts(summary) == []
    assert starts(replace(summary, period_nm=601.0)) == ["Interpore distance 601 n"]
    assert starts(replace(summary, porosity_percent=60.5)) == ["Porosity 60 % is outside"]
    assert starts(replace(summary, porosity_percent=1.9)) == ["Porosity 2 % is outside "]
    # Diameters 1 and x have a spread of (x - 1) / (x + 1): 0.5 at x = 3.
    assert starts(replace(summary, diameters_nm=np.array([10.0, 29.9]))) == []
    assert starts(replace(summary, diameters_nm=np.array([10.0, 30.1]))) == [
        "Diameter spread is very "
    ]
    assert starts(replace(summary, porosity_percent=2.0)) == []
    assert starts(replace(summary, porosity_percent=60.0)) == []
    assert starts(replace(summary, diameters_nm=np.array([10.0, 10.0, 100.0]))) == [
        "Diameter spread is very "
    ]
    assert starts(replace(summary, period_nm=49.0)) == [
        "Interpore distance 49 nm",
        "Interpore distance (49 n",
    ]


def test_zone_without_a_closed_cell_is_left_out(small_image: Path) -> None:
    options = pa.parse_options([str(small_image), "--scale-px", "50", "--scale-nm", "200"])
    labels, threshold = pa.segment(pa.load_gray(str(small_image)), "dark", None)
    _, summary = pa.summarise(labels, threshold, options)
    only_left = np.where(summary.centers_px[:, 0] < 45, 6, -1)
    lines = pa.zone_lines(replace(summary, coordination=only_left))
    assert [line.split(":")[0].strip() for line in lines[2:]] == ["left"]


def test_report_survives_a_narrow_terminal_encoding(
    small_image: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(terminal, encoding="latin-1"))
    assert run_main(small_image, tmp_path, "--no-figures") == 0
    sys.stdout.flush()
    assert b"near-circular \\u2014 axis" in terminal.getvalue()
    assert "near-circular — axis" in (tmp_path / "pore_report.txt").read_text(encoding="utf-8")


def test_output_can_go_to_a_plain_text_buffer(
    small_image: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)
    assert run_main(small_image, tmp_path, "--no-figures") == 0
    assert buffer.getvalue().startswith(REPORT[:60])


# --- the file as a program, and on an old SciPy ---------------------------- #
def test_runs_as_a_program(small_image: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", [SCRIPT, str(small_image), "--scale-px=0", "--scale-nm=1"])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(SCRIPT, run_name="__main__")
    assert stopped.value.code == 1


def test_qhull_error_from_its_old_location(monkeypatch: pytest.MonkeyPatch) -> None:
    class OldQhullError(RuntimeError):
        pass

    old_module = ModuleType("scipy.spatial.qhull")
    monkeypatch.setattr(old_module, "QhullError", OldQhullError, raising=False)
    monkeypatch.setitem(sys.modules, "scipy.spatial.qhull", old_module)
    monkeypatch.delattr("scipy.spatial.QhullError")
    assert runpy.run_path(SCRIPT, run_name="old_scipy")["QhullError"] is OldQhullError


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
