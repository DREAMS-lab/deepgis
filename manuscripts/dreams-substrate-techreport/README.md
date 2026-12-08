# DREAMS substrate technical report

IEEE-style technical report (`IEEEtran`, journal mode) on the robot side of the system whose
operations side is the [DeepGIS report](../deepgis-techreport/): one registry of robots, one set
of typed commands, a language bridge and a mission supervisor per robot, and autonomy that stays
on the vehicle's side of a slow network. It covers the digital twin worlds the substrate serves,
what each robot accepts, the one supervisor contract that four programs implement and the skill
registries of four worlds, a rover that maps and explores on a sentence, the port of that
rover's stack to a smaller machine, and how one sentence is planned for two robots.

The observations are from 5 December 2026. The two lunar worlds added afterwards are listed in
the worlds table but described in their own documents: the
[Moonfall report](https://github.com/Earth-Innovation-Hub/digital-twins/tree/main/papers/moonfall-techreport)
and the
[lunar south pole twin](https://github.com/Earth-Innovation-Hub/digital-twins/tree/main/lunar_south_pole).
Machines are named by role and network addresses are omitted.

- `dreams_substrate_techreport.tex` – source (bibliography inline, diagrams in TikZ)
- `dreams_substrate_techreport.pdf` – built copy (8 December 2026, 10 pages)
- `figures/` – the two rover displays

Build from this directory with two `pdflatex` passes.
