# Lunar crater catalogues

Read by `deepgis_xr/apps/web/craters.py` for the Moon viewer's craters layer and the
check of SAM 3 crater outlines. Each row is one crater: centre longitude and latitude
(planetocentric degrees, east positive, -180 to 180) and rim diameter in km.

| File | Craters | Coverage | Source |
|---|---|---|---|
| `moon_lola_large_craters.csv` | 5,185 | 20 km and larger, whole Moon | Head, J. W., Fassett, C. I., Kadish, S. J., Smith, D. E., Zuber, M. T., Neumann, G. A., Mazarico, E. (2010). Global distribution of large lunar craters: implications for resurfacing and impactor populations. *Science* 329, 1504-1507. doi:10.1126/science.1195050 (supplementary `lolalargelunarcratercatalog.zip`) |
| `moon_lroc_5to20km_craters.csv` | 19,335 | 5 to 20 km, 60 S to 60 N | Povilaitis, R. Z., Robinson, M. S., van der Bogert, C. H., Hiesinger, H., Meyer, H. M., Ostrach, L. R. (2017). Crater density differences: exploring regional resurfacing, secondary crater populations, and crater saturation equilibrium on the Moon. *Planetary and Space Science*. doi:10.1016/j.pss.2017.05.006 (LROC RDR `SHAPEFILE_LROC_5TO20KM_CRATERS_*`, centre and diameter fields) |

Both files came over from the original DeepGIS (`webclient/static/` on the
`legacy/deepgis_life` branch of DREAMS-lab/deepgis, 2020) unchanged apart from
their names. The LROC file holds the four equatorial parts of that database; its
two polar parts (60 to 90 N and S) were never imported, so poleward of 60 degrees
only craters of 20 km and larger are on record here.
