# Tempe world-model experiments: technical report

IEEE-style technical report (`IEEEtran`, journal mode) on one session of read-only queries
against the DeepGIS world model for Tempe, Arizona, on 25 November 2026: land-use counts,
object sizes, SAM 3 repeatability across captures of the same imagery, a north-south transect,
the rover's field readings, and maps of coverage, zoom, uncertainty and categories that define
the arms and rewards of an adaptive sampling loop for `WorldSampler` and the rover. A later
section records the changes made to the store on 25--26 November: one count per image, and the
fused map published at `https://deepgis.org/world-model/zones/az/tempe` (`figures/fused_map.jpg`
is that page). A last section, from 26 November, replays the captures of one image as a test of
representation leakage (arXiv:2604.20887) and compares the road layer's topology with
OpenStreetMap. It is a companion to `../deepgis-techreport/`.

- `tempe_experiments_techreport.tex` – source (bibliography inline, bar charts in TikZ)
- `tempe_experiments_techreport.pdf` – built copy
- `figures/*.pdf` – map figures
- `figures/src/` – how the map figures were made
  - `maps_export.sh` – read-only SQL export of capture footprints, entity beliefs, belief
    history and rover readings to CSV. Rover positions leave the database only as metres about
    their own mean, never as coordinates. Run it on the host that runs the observations
    database.
  - `make_maps.py` – grids the export on 100 m cells, computes the rewards and the value
    model, and writes the figures (Python 3 with numpy, scipy, shapely 2 and matplotlib).
  - `trait_house.json` – the `trait_map` reply behind the Gaussian-process figure.
  - `leakage/` – the leakage and topology section. Run each script inside the DeepGIS web
    container with Django set up; all are read-only on the store.
    - `replay.py` – beliefs after each capture under both counting rules (`run_local_bp`
      with `write=False`), saved to `replay.npz`.
    - `leak.py` – causes of each change, the 100 m grid Laplacian split, and the Algorithm 1
      surrogate test; writes `leak.json`. `fig.py` draws `figures/leakage.pdf` from it.
    - `roads.py` – road Betti numbers against OpenStreetMap (osmnx, rasterio).
    - `a2.py` – assumption A2 on street-graph windows.

The rover figure is drawn against distance driven and not as a map, so that it does not locate
the rover.

Build from this directory with two `pdflatex` passes. With Docker:

```bash
docker run --rm -v "$(git rev-parse --show-toplevel)":/w -w /w/manuscripts/tempe-experiments-techreport \
  texlive/texlive:latest-small sh -c \
  'tlmgr install ieeetran preprint courier pgf booktabs cite >/dev/null;
   pdflatex tempe_experiments_techreport.tex && pdflatex tempe_experiments_techreport.tex'
```
