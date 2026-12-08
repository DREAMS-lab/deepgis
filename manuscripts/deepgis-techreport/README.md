# DeepGIS technical report

IEEE-style technical report on DeepGIS (`IEEEtran`, journal mode): the viewer, the AI pilot,
viewport perception, the spatiotemporal world model, the world sample that a robot asks for
at its own position, live vehicles and digital twins (including
PDDL planning for two twins and SPAR-generated domains, per-robot command sets, and the twin
learning loop), and the WebXR cockpit. It presents DeepGIS as a geospatial mission operations system for field science
and exploration, and `sec:lunar` sets out what carries over to lunar surface operations and what
does not. Tempe measurements (store census, land use, detector repeatability, rover
readings, sampling maps, and the fused map) are in the companion experiments report
(`../tempe-experiments-techreport/`), not
here. The world-model formalism in `sec:world` matches the deployed factor graph: a
14-dimensional category posterior, per-image looks, and the fitted detection model. A
signed-in superuser can rebuild it with
`POST /label/api/manuscripts/build/` and `{"manuscript": "deepgis-techreport"}`
(CSRF token required). The builder compiles in a container with shell escape and
network disabled.

The robot side of the same system is in the companion
[substrate report](../dreams-substrate-techreport/).

- `deepgis_techreport.tex` – source (bibliography inline, diagrams in TikZ)
- `deepgis_techreport.pdf` – built copy (8 December 2026, 13 pages)
- `figures/` – figures specific to the report; the others come from `docs/images/`

Build from this directory with two `pdflatex` passes. With Docker:

```bash
docker run --rm -v "$(git rev-parse --show-toplevel)":/w -w /w/manuscripts/deepgis-techreport \
  texlive/texlive:latest-small sh -c \
  'tlmgr install ieeetran preprint courier pgf booktabs cite >/dev/null;
   pdflatex deepgis_techreport.tex && pdflatex deepgis_techreport.tex'
```
