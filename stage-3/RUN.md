# Exposure Stage 3

Stage 3 is an independent Python standard-library service. It persists state in SQLite under `/data`, serves the local operations dashboard, and makes no outbound runtime requests.

From the repository root, build and start it with a persistent volume:

```sh
docker build -t exposure-stage3 ./stage-3
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage3-data:/data exposure-stage3
```

The API is at `http://localhost:8080`. Use `GET /health` for readiness and `GET /dashboard` for the operations dashboard. Fleet information remains hidden until a valid ops token is entered.

Run the project-owned tests from `stage-3/` with Python 3.11 or newer:

```sh
python -m unittest -v test_app.py
```

Check the dashboard token gate and the 50-request summary workload against a running service:

```sh
STAGE3_BASE_URL=http://localhost:8080 python dashboard_check.py
STAGE3_BASE_URL=http://localhost:8080 python concurrency_check.py
```

To verify idempotency across an abrupt container restart, use a named volume and run both phases from `stage-3/`:

```sh
docker run -d --name exposure-stage3-restart -e PORT=8080 -p 8080:8080 -v exposure-stage3-data:/data exposure-stage3
STAGE3_BASE_URL=http://localhost:8080 python restart_check.py seed
docker kill --signal=KILL exposure-stage3-restart
docker start exposure-stage3-restart
STAGE3_BASE_URL=http://localhost:8080 python restart_check.py replay
docker rm -f exposure-stage3-restart
```

Both phases should print the same `201` release response, including `"requires": []`. The database volume remains mounted while the container process is killed.

`POST /_test/import` accepts Stage 1, Stage 2, and Stage 3 export envelopes. A Stage 2 import sets the earliest supported `as_of` day to the highest day recorded by that imported document.
