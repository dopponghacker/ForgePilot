# Exposure Stage 4

Stage 4 is an independent Python standard-library service. It persists state in SQLite under `/data`, serves the local operations dashboard, and makes no outbound runtime requests.

Build and start it with a persistent volume:

```sh
docker build -t exposure-stage4 ./stage-4
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage4-data:/data exposure-stage4
```

The API is at `http://localhost:8080`. Use `GET /health` for readiness and `GET /dashboard` for the operations dashboard. Fleet information remains hidden until a valid ops token is entered.

Run the project-owned tests from `stage-4/` with Python 3.11 or newer:

```sh
python -m unittest -v test_app.py
```

Check the dashboard token gate and the 50-request summary workload against a running service:

```sh
STAGE4_BASE_URL=http://localhost:8080 python dashboard_check.py
STAGE4_BASE_URL=http://localhost:8080 python concurrency_check.py
```

To verify idempotency across an abrupt container restart, use a named volume and run both phases from `stage-4/`:

```sh
docker run -d --name exposure-stage4-restart -e PORT=8080 -p 8080:8080 -v exposure-stage4-data:/data exposure-stage4
STAGE4_BASE_URL=http://localhost:8080 python restart_check.py seed
docker kill --signal=KILL exposure-stage4-restart
docker start exposure-stage4-restart
STAGE4_BASE_URL=http://localhost:8080 python restart_check.py replay
docker rm -f exposure-stage4-restart
```

Both restart phases should print the same `201` release response, including `"requires": []`. The database volume remains mounted while the container process is killed.

`POST /_test/import` accepts Stage 1, Stage 2, and Stage 3 export envelopes. Historical reads honor the imported `as_of` floor and `known` boundaries from the imported history.
