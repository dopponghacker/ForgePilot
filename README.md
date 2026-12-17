# ForgePilot — Autonomous Software Factory

**Starfield Labs Dark Factory Hackathon 2026 · Exposure track**

ForgePilot is a three-agent software engineering factory built around BAND and Codex. It turns a staged specification into a Dockerized service through task delegation, implementation, independent review, defect correction and reproducible delivery. The factory is the project; Exposure, a software vulnerability and patch-planning service, is the application it produced for the official challenge.

## Results at a glance

| Measure | Recorded result |
| --- | --- |
| Highest contiguous stage passed on shipped checks | **3** |
| Stage 4 implementation | Delivered; **5/6** shipped checks passed |
| All shipped checks, raw count | **31/32 (96.875%)** |
| BAND room-displayed cost | **$4.91** (not independently verified billing) |
| Agent sessions counted | 3 |
| Model | `gpt-6-luna` |
| Output tokens | 1,047,476 |
| Agent session span, December 17, 2026 (UTC) | Approximately 5 h 38 min |
| Toy practice track (unscored) | All four stages passed |

These are the recorded local results, not the judges' final score. The official Exposure harness supplies only a portion of the judging tests.

## The factory

| Seat | Responsibility |
| --- | --- |
| [Forge Coordinator](mandates/forge-coordinator.md) | Reads specifications, plans work, delegates tasks, verifies integration and coordinates delivery. |
| [Forge Implementer](mandates/forge-implementer.md) | Builds services and project-owned tests, commits candidates and corrects confirmed defects. |
| [Forge Reviewer](mandates/forge-reviewer.md) | Independently checks exact revisions, reproduces failures and verifies corrections. |

The three seats collaborate through the BAND room rather than a single agent performing all roles. See [FACTORY.md](FACTORY.md) for the workflow, actual handoffs, cost and limitations. The [room export](room.json) contains the recorded collaboration, and [usage.json](usage.json) contains the official token-accounting output.

## What the factory shipped

The Exposure service tracks deployed software versions, published advisories, open exposures and patch plans. It does not scan or patch real machines.

| Stage | Scope | Official shipped checks | Run instructions |
| --- | --- | ---: | --- |
| 1 | Releases, advisories, scans, exposure tracking, summaries and upgrade plans | 8/8 | [RUN.md](stage-1/RUN.md) |
| 2 | Dashboard, persistence, token rotation and upgrade compatibility | 12/12 | [RUN.md](stage-2/RUN.md) |
| 3 | Dependency constraints, exposure provenance, joint upgrade plans and historical reads | 6/6 | [RUN.md](stage-3/RUN.md) |
| 4 | Advisory revisions, late scans, historical knowledge, risk acceptance and failed upgrades | 5/6 | [RUN.md](stage-4/RUN.md) |

Each stage is a standalone Docker build context. Earlier stage directories are retained to support upgrade evaluation.

### Known Stage 4 failure

The shipped harness test `test_a_small_quarter_with_revisions_adds_up` failed because the plan on day 4 used only 1 of 18 available slots despite a further allowed upgrade that would close an exposure. The root cause has not been established. The autonomous Stage 4 implementation is preserved as delivered, rather than silently modifying it after evaluation.

The harness reported `highest_contiguous: 3`, `claimed_stage: "4"`, and `share: 0.9583333333333334`. This last value is the harness's separate reported metric, not the raw 31/32 test ratio.

## Run locally

Prerequisites: Docker with a Linux container engine. For project-owned checks, Python 3.11 or newer. The evaluation environment used WSL2 Ubuntu 24.04, Python 3.12 and Docker Desktop.

From the repository root, start the highest fully passing implementation (Stage 3):

```sh
docker build -t exposure-stage3 ./stage-3
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage3-data:/data exposure-stage3
```

In another terminal:

```sh
curl http://localhost:8080/health
```

Open http://localhost:8080/dashboard for the operations dashboard. Fleet information requires a valid operations token. Use the official specification's test credentials in a disposable evaluation environment; do not supply production secrets.

To try the Stage 4 candidate instead, stop Stage 3 first and run:

```sh
docker build -t exposure-stage4 ./stage-4
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-stage4-data:/data exposure-stage4
```

The services use Python's standard library and SQLite storage under `/data`. Their documented runtime requires no outbound network requests. Named volumes preserve state between container runs. Follow each stage's RUN.md for exact checks, resource limits and restart procedures. Use disposable databases for test reset/import endpoints.

## Verify the result

### Project-owned checks

From the repository root in a POSIX shell:

```sh
cd stage-3
python -m unittest -v test_app.py
```

Repeat from the desired stage's directory. Project-owned checks are separate from the official harness checks.

### Official harness

Obtain the official challenge materials through the [event page](https://starfieldlabs.ai/ai-hackathons/dark-factory-hackathon) and set up the supplied harness according to its instructions. Run from the challenge-materials directory, substituting the absolute path to a clean clone of this repository:

```sh
python -m harness run --track exposure --repo /path/to/ForgePilot --stage 4 --mode isolated --out /path/to/new-report-directory
```

Choose a new output directory for each run. Use the shipped harness's `check --help` and run its submission validation before submitting. Do not alter evaluation tests or use their source as implementation guidance.

## Repository map

```text
README.md
FACTORY.md
mandates/
  forge-coordinator.md
  forge-implementer.md
  forge-reviewer.md
room.json
usage.json
stage-1/
stage-2/
stage-3/
stage-4/
```

Each stage contains its source, Dockerfile and RUN.md, plus its project-owned verification scripts.

The last agent-delivered application revision is `ccc6e2db3d2d9fb98a27218457bdcd2c3b90b0f2`. Submission packaging may add documentation without changing that application source.

## Limitations

- Stage 4 did not fully pass the shipped official tests.
- The full hidden evaluation is not available, so passing the shipped checks does not establish final judging success.
- Exposure dashboard interaction checks used a mocked DOM where full browser automation was unavailable.
- The BAND cost display is reported as observed; it is not proof of the total amount billed.

See [FACTORY.md](FACTORY.md) for the actual defect-detection and correction history.
