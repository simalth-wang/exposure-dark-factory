# Exposure Stage 1

Python 3.12 standard library only; no build step or third-party packages.

## Run

    docker build -t exposure-stage-1 .
    docker run -d --name exposure-stage-1 -e PORT=8080 -p 8080:8080 --mount type=volume,src=exposure-data,dst=/data exposure-stage-1

State is kept in `/data/exposure.db` (SQLite, WAL, fsync on commit) and survives container restarts and kills.

Without Docker:

    PORT=8080 DATA_DIR=./data python3 app.py

The service answers `GET /health` with `200 {"status":"ok"}` once ready.
