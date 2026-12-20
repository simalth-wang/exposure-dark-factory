# Exposure Stage 4

Python 3.12 standard library only; no build step or third-party packages. Extends Stage 3
(which extends Stage 1-2: ecosystems `plain`, `wren`, `heron`, `crane`, per-ecosystem version
order, slot-sharing plans, yanks, freezes, requirements/top-level `via`, `as_of` reads) with
advisory amendments and withdrawals, `since` on exploit flags, exposures over time with late
scans and accepted risk (`POST /acceptances`), and reads of the past as known (`known` with
`as_of`). The dashboard at `GET /dashboard` loads nothing from any other host.

## Run

    docker build -t exposure-stage-4 .
    docker run -d --name exposure-stage-4 -e PORT=8080 -p 8080:8080 --mount type=volume,src=exposure-data,dst=/data exposure-stage-4

State is kept in `/data/exposure.db` (SQLite, WAL, fsync on commit) and survives container
restarts and kills.

Without Docker:

    PORT=8080 DATA_DIR=./data python3 app.py

The service answers `GET /health` with `200 {"status":"ok"}` once ready. `GET /dashboard`
serves the operations dashboard page (no token needed to load the page; the page asks for the
ops token to read the fleet).
