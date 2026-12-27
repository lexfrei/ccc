# pore-analysis

Measure porosity, pore size and shape, interpore distance and lattice ordering from one top-view SEM image of a porous film such as anodic aluminium oxide. The plugin ships one skill of the same name. Claude looks at the image and decides what a fixed detector cannot: the scale bar, the crop, the pore contrast. A Python script does the arithmetic with those decisions passed in as options.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install pore-analysis@claude-code-companions
```

The script needs Python with the packages in `skills/pore-analysis/scripts/requirements.txt`. matplotlib is optional: without it the histograms and the two maps are skipped, and the report, the CSV and `overlay.png` are still written.

## The skill

Invoke with `/pore-analysis:pore-analysis <image-path>`, or give Claude a top-view micrograph and ask for porosity, pore size or ordering. [SKILL.md](skills/pore-analysis/SKILL.md) holds the workflow: read the image, measure the scale bar, run the script, honour the trust check, look at the overlay, report.

The script also runs on its own. From the plugin directory:

```bash
python3 skills/pore-analysis/scripts/pore_analysis.py image.png --scale-px 68.5 --scale-nm 200 --bottom 71 --pore-polarity dark --outdir out
```

| File | Content |
| --- | --- |
| `pore_report.txt` | The report, also printed to stdout |
| `pores.csv` | One row per measured pore: equivalent-circle diameter, ellipse axes, eccentricity, area |
| `histograms.png` | Diameters, nearest-neighbour distances, g(r) |
| `overlay.png` | Segmented regions coloured over the image |
| `defect_map.png`, `order_map.png` | Voronoi coordination and local \|psi6\|; written only when ordering is available |

Exit code 0 means the numbers passed the trust check, 2 means they contradict physics or each other, 1 means there is nothing to report: a malformed command line, an unusable image, or no measurable pores.

## How it measures

- Pixels on the pore side of the threshold (Otsu unless `--threshold` is given) form the pores. Holes inside a pore are filled, and pixels that touch by a side or a corner belong to one pore.
- A region smaller than `--min-pore-px` (10 by default) or larger than `--max-pore-px` is dropped before anything is computed.
- Porosity is the share of the remaining pore pixels in the analysed region. It includes pores cut by the region edge. The pore density has its own rule, described below; the other pore statistics leave cut pores out.
- The interpore distance is the median distance from a pore centre to its nearest neighbour.
- psi6 uses the Delaunay neighbours of a pore, coordination the number of sides of its Voronoi cell.

## Known limits

- Pores that touch are measured as one pore: the script does not split them.
- The printed pore count and the pore density follow different rules, and the report names both. The count and `pores.csv` hold the pores that no edge cuts. The density uses the unbiased counting frame: pores cut by the top or left edge count, pores that reach the bottom or right edge do not. A cut pore whose visible part is smaller than `--min-pore-px` is missed, and a whole pore that ends exactly in the last row or column counts as cut, so on H by W pixels the density still reads low by about 1/H + 1/W.
- Before version 1.1.0 the density divided the uncut pores by the whole region area and read low. An old density cannot be converted without the image.
- Local psi6, global psi6 and the hexagonal percentage are averaged over the same pores: those whose Voronoi cell is closed. A pore near an uneven rim can have a closed cell and still a distant Delaunay neighbour, so the averages can stay slightly below 1 on a perfect lattice. The correlation length and `order_map.png` use every measured pore. Before version 1.1.0 psi6 was averaged over the rim as well, which made it read lower on ordered patterns; an old value has to be measured again.
- g(r) is 1 for uncorrelated points, but it has no correction for the region edge. In a region H by W it reads low by the fraction 2r(H + W)/(πHW) - r²/(πHW). On a square region that is about 10 % at r equal to 8 % of the side, and it grows with r. Compare heights of g(r) only below that distance. A second bias has the opposite sign: pores cut by the edge are not among the centres, but their strip counts in the area, so at these short distances g(r) reads high: on random points with pores of 12 px by about 5 % in a region of 480 px and by 12 % in one of 200 px.
- A peak of g(r) counts as a resolved shell when it exceeds 1 by three standard deviations of the pair count expected in its bin, and lies at least 0.4 interpore distances from a higher one. On a small image weak shells stay below that and are not counted, and random points still show a false shell now and then.
- Before version 1.1.0 every g(r) value was half of what it is now. Double an old curve to compare it with a new one. Shell counts from earlier versions are not comparable.
- The correlation length is looked up within 7.5 interpore distances, or up to the farthest pair on a smaller region. When no drop is seen, the report prints that distance as a lower bound. A single far pair is enough to set it.
- The first g(r) shell of a regular lattice falls exactly on the border of two histogram bins, so rounding decides which bin gets it, and turning the image can move a printed shell by one bin (a twentieth of the interpore distance).
- The Otsu threshold is the middle of a histogram bin, not its upper end. Pixels in the upper half of the last bin on the dark side count as bright; on generated noisy images this moved porosity by about 0.002 percentage points at most.
- `overlay.png` colours every segmented region, including those later rejected by `--min-pore-px`, `--max-pore-px` or for touching the edge.
- Files are written into `--outdir` over whatever has the same name there. Only the input image itself is protected: an input that lies in `--outdir` under the name of an output is refused, unless it was given as a URL. With `--no-figures` only the names of the report and the CSV count; without it every figure name does, even if that figure would be skipped. A run that stops with exit code 1 leaves files of an earlier run in place.
- Multi-page and animated files are refused, with one gap: a file of three or four greyscale pages cannot be told from one stored colour plane by plane, and is read as a single picture. An alpha channel is ignored. Pixels that are nan or infinite are refused inside the region unless `--threshold` is given; nan then counts as matrix.

## Development

The tests and the checks run through [uv](https://docs.astral.sh/uv/), from the plugin directory. The tests draw their own images and need no network. The checks pass pytest separately because `requirements.txt` lists only what the script needs.

```bash
uvx --with-requirements skills/pore-analysis/scripts/requirements.txt pytest skills/pore-analysis/scripts
uvx --with-requirements skills/pore-analysis/scripts/requirements.txt --with pytest python skills/pore-analysis/scripts/test_pore_analysis.py
uvx --with-requirements skills/pore-analysis/scripts/requirements.txt --with pytest mypy --strict skills/pore-analysis/scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN skills
uvx ruff format --isolated --line-length 100 --check skills
```

The versions in `requirements.txt` are not pinned. The suite passes on Python 3.8, 3.9, 3.10 and 3.13 with the newest packages each of them can install.
