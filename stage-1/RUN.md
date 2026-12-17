# Exposure Stage 1

This service uses only the Python standard library. It keeps its state in SQLite and needs a writable `/data` directory. The volume below survives container replacement and abrupt process termination.

From the repository root, build and start it with:

```sh
docker build -t exposure-stage1 ./stage-1
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage1-data:/data exposure-stage1
```

The API is available at `http://localhost:8080`; `GET /health` is the readiness check. The service does not make runtime network requests.

To run the project-owned checks from `stage-1/` with Python 3.11 or newer:

```sh
python -m unittest -v test_app.py
```

To exercise the 50-request summary workload against a disposable running instance, start the
container with the resource limits used for verification and run this from `stage-1/`:

```sh
docker run --rm --cpus=2 --memory=3g -e PORT=8080 -p 8080:8080 exposure-stage1
STAGE1_BASE_URL=http://localhost:8080 python concurrency_check.py
```

The concurrency check uses the test reset endpoint, so run it only against a disposable instance.
