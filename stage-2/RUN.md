# Exposure Stage 2

Python 3.12 standard library only; no build step or third-party packages. Extends Stage 1 with
ecosystems (`plain`, `wren`, `heron`, `crane`) and per-ecosystem version order, slot-sharing
plans, yanks, freezes, stage-1 export import, and the browser dashboard at `GET /dashboard`.
The dashboard loads nothing from any other host.

## Run

    docker build -t exposure-stage-2 .
    docker run -d --name exposure-stage-2 -e PORT=8080 -p 8080:8080 --mount type=volume,src=exposure-data,dst=/data exposure-stage-2

State is kept in `/data/exposure.db` (SQLite, WAL, fsync on commit) and survives container
restarts and kills.

Without Docker:

    PORT=8080 DATA_DIR=./data python3 app.py

The service answers `GET /health` with `200 {"status":"ok"}` once ready. `GET /dashboard`
serves the operations dashboard page (no token needed to load the page; the page asks for the
ops token to read the fleet).
