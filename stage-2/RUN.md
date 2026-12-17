# Exposure Stage 2

This is an independent Python standard-library service with a self-hosted dashboard. It persists state in SQLite under `/data` and makes no outbound requests at runtime.

From the repository root, build and start the service with a persistent volume:

```sh
docker build -t exposure-stage2 ./stage-2
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage2-data:/data exposure-stage2
```

The API is at `http://localhost:8080`; `GET /health` is the readiness check and `GET /dashboard` serves the operations dashboard. Enter an ops token to reveal fleet information.

Run the project-owned tests from `stage-2/` with Python 3.11 or newer:

```sh
python -m unittest -v test_app.py
```

Check the unauthenticated dashboard privacy gate against a running service:

```sh
STAGE2_BASE_URL=http://localhost:8080 python dashboard_check.py
```

For the 50-request summary workload, run a disposable container with the specified resource limits and execute from `stage-2/`:

```sh
docker run --rm --cpus=2 --memory=3g -e PORT=8080 -p 8080:8080 exposure-stage2
STAGE2_BASE_URL=http://localhost:8080 python concurrency_check.py
```

To verify that the idempotency record survives an abrupt container restart, start a container with a named volume, then run the seed phase, restart the same container, and run the replay phase from `stage-2/`:

```sh
docker run -d --name exposure-stage2-restart -e PORT=8080 -p 8080:8080 -v exposure-stage2-data:/data exposure-stage2
STAGE2_BASE_URL=http://localhost:8080 python restart_check.py seed
docker kill --signal=KILL exposure-stage2-restart
docker start exposure-stage2-restart
STAGE2_BASE_URL=http://localhost:8080 python restart_check.py replay
docker rm -f exposure-stage2-restart
```

Both phases should print the same `201` release response. The Docker volume retains the database while the process is killed.
