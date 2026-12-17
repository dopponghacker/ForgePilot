# ForgePilot — Factory design and execution record

## 1. Objective

The factory is designed to deliver software from requirements with separate ownership of planning, implementation and verification. The goal is not simply to generate code, but to make the result reviewable: a candidate has a Git revision, the reviewer can challenge it, corrections have reproducible checks, and the final quality claim is tested by an external harness.

The official work was the Exposure track of the Starfield Labs Dark Factory Hackathon. The Toy track was an unscored rehearsal and is not included in the Exposure token totals below.

## 2. Seats and mandates

| Seat | Harness | Observed model | Reasoning effort configuration |
| --- | --- | --- | --- |
| Forge Coordinator | Codex | `gpt-6-luna` | High, explicitly selected |
| Forge Implementer | Codex | `gpt-6-luna` | High, inherited from Codex |
| Forge Reviewer | Codex | `gpt-6-luna` | High, inherited from Codex |

The model ID is from the three-session harness usage report. Effort configuration was checked in BAND after the run; the screenshots confirm the displayed configuration, not a per-request audit of every inference. All seats used the working directory `C:\ForgePilot\final-submission` and distinct Codex sessions.

Mandates: [Coordinator](mandates/forge-coordinator.md), [Implementer](mandates/forge-implementer.md), [Reviewer](mandates/forge-reviewer.md). The headers in the submission copies document the verified runtime information.

## 3. Factory workflow

```mermaid
flowchart TD
    H[Human releases current stage specification] --> C[Coordinator: plan and delegate]
    C --> I[Implementer: build, test, commit]
    I --> R[Reviewer: independently test exact revision]
    I --> V[Coordinator: integration verification]
    R --> Q{Defects or blocked checks?}
    Q -- Yes --> I
    Q -- No --> G[Coordinator: reconcile evidence]
    V --> G
    G --> E[Human: run official isolated harness]
    E --> P[Record result and preserve stage]
```

- **Planning:** Coordinator translates the released specification into task ownership, acceptance criteria and review handoffs through BAND Work.
- **Implementation:** Implementer owns source, Docker packaging and project tests for the current stage. Earlier stages are preserved.
- **Independent review:** Reviewer checks the exact candidate commit, runs independently chosen tests and reports reproducible defects rather than accepting an implementation-side summary.
- **Correction:** Implementer addresses findings, creates a new commit and requests re-review. A verdict on a superseded revision does not establish correctness of a new revision.
- **Delivery:** The coordinator checks integration and reconciles evidence. The operator then runs the official isolated harness as an external measurement.

The review gate is a collaboration protocol, not a claim that all defects are caught. Stage 4 demonstrates the difference between internal approval and external evaluation.

## 4. Operating environment and human involvement

BAND Desktop coordinated the seats on Windows; Codex ran in the shared Windows Git workspace. Docker Desktop provided a Linux container engine. The operator used WSL2 Ubuntu 24.04 and a Python 3.12 virtual environment to run the official harness. Both the implementation and external test evaluation were performed on the participant's machine.

The participant prepared the environment, mandates and repository, rehearsed the workflow on Toy, and released the Exposure specifications stage by stage. The recorded Exposure room has four human stage dispatches, in addition to participant setup events. The seats performed the engineering handoffs, implementation, corrections and verification. The participant ran the official harness and assembled the submission; an external ChatGPT assistant helped with setup guidance and submission documentation. The source delivery is preserved and the packaging does not implement a post-evaluation fix.

Only the authorized stage requirements were supplied for implementation, with earlier authorized stages available for regressions; the reviewers were instructed not to inspect or modify official evaluation tests or use existing domain-product implementation artifacts. The exported room is the primary record of the actual agent actions. Toy browser permission troubleshooting was human-assisted; it is not presented as part of the unattended Exposure engineering run.

Application containers were designed for offline runtime, with Python standard-library HTTP services and SQLite persistence. The agents reported using 2 CPU / 3 GiB resource checks, health checks, persistence and replay checks and 50-request summary workloads. The official harness was run in isolated mode independently of those internal tests.

## 5. Bad results caught and corrected

### Stage 1: a genuine export was rejected (D7)

The reviewer reported that a cached scan refused with `409 unknown_release`, followed by a successful release of the required version, produced a genuine export that could not be imported. The original scan correctly replayed its refusal before export, but importing the legitimate state incorrectly returned 422.

The coordinator recorded the defect and assigned correction. The implementer changed ordered import validation so the refusal was evaluated in its historical operation order rather than against the later release state. This preserved the earlier D6 forged-history rejection.

The corrected flow was verified as follows:

| Operation | Verified response |
| --- | --- |
| Scan before matching release | 409 |
| Publish matching release | 201 |
| Export state | 200 |
| Import genuine state | 204 |
| Retry original scan after import | 409 (cached response) |

The reviewer approved commit `38c83ed46cbbcdfabaf01376e3442596ad1715ae` after rechecking D1–D7. The BAND conversation on December 17 around 16:39–16:50 UTC shows the detection, correction and re-review.

### Stage 2: inconsistent token history (S2-D3)

An exported state could be forged so that the cached token-rotation request did not derive the imported active token state. Recomputing request and envelope hashes still allowed the impossible history to be imported.

There was a useful secondary review event: the coordinator first inverted the active and forged token labels in its report; the reviewer challenged that interpretation, and the coordinator corrected the record.

The implementer added ordered token-history validation. The reviewer verified that the forged import now returned 422 with state unchanged and that legitimate rotation histories continued to work. The exact approved revision was `168dbc8ac7571e6708be36661f24b6f925d7c460`.

### Stage 4: a stale approval could conceal an import flaw (S4-D2)

After importing a Stage 3 state, a forged successful scan dated before the imported history floor could be accepted in a replay envelope. The coordinator reproduced the bypass after the earlier Stage 4 candidate had been approved. The implementer added an imported request-sequence boundary, then challenged the reviewer when an approval still referred to superseded commit `25011d2`.

The reviewer subsequently tested the corrected revision `ccc6e2db3d2d9fb98a27218457bdcd2c3b90b0f2` and reported that the forged history returned 422 without changing state, while valid pre-import replay continued to work. This exact-commit approval followed the corrective handoff at approximately 21:27–21:29 UTC.

These cases are recorded in [room.json](room.json). They show genuine disagreement, defect correction and review of revised artifacts, not just a predetermined sequence of successful messages.

## 6. Delivery record and evaluation

| Stage | Last approved stage revision | Project-owned tests reported | Official shipped checks |
| --- | --- | ---: | ---: |
| 1 | `38c83ed46cbbcdfabaf01376e3442596ad1715ae` | 11/11 | 8/8 |
| 2 | `168dbc8ac7571e6708be36661f24b6f925d7c460` | 12/12 | 12/12 |
| 3 | `a538fe167369f14a0029b4c6b4274e08bec8737f` | 17/17 | 6/6 |
| 4 | `ccc6e2db3d2d9fb98a27218457bdcd2c3b90b0f2` | 25/25 | 5/6 |

Stage 1 had seven reported corrections/findings (D1–D7); Stage 2 had three (S2-D1–D3). Stage 3 received internal approval. Stage 4 received internal exact-commit approval but failed one external test.

The official final isolated working-tree evaluation on December 17 returned 31 of 32 checks passed (96.875% raw count) with no reported leaks or fabrications in the supplied report. Highest contiguous stage: 3. Claimed implementation stage: 4. The official report's separate share value was approximately 95.83%. These numbers concern the shipped checks and are not final hackathon scores.

**Unresolved external failure:** `test_a_small_quarter_with_revisions_adds_up` reported a day-4 patch plan with 1 of 18 slots used despite an allowed exposure-closing upgrade remaining. The root cause was not established. No claim is made that Stage 4 is fully passing. The preserved candidate is available for judging.

## 7. Cost and usage

Room: **ForgePilot - Dark Factory**. BAND displayed **$4.91** after the engineering run. This is the observed room estimate/display, not an independently verified invoice or a reconstructed per-token price.

The official `harness usage` command counted three Codex sessions associated with the Windows submission workspace. The unmodified token accounting output is in [usage.json](usage.json).

| Field | Recorded value |
| --- | ---: |
| Sessions | 3 |
| Model | `gpt-6-luna` |
| Input | 5,400,239 |
| Cache write | 0 |
| Cache read | 284,998,428 |
| Output | 1,047,476 |

The token fields are reported separately as produced by the harness; they should not be converted into a billing total without verified pricing and accounting definitions. The initial WSL usage scan matched no sessions because the agents used Windows paths; running the official command with Windows Python against the actual Windows workspace returned the three sessions above.

First recorded usage: December 17, 2026, 15:52:05.985 UTC. Last recorded usage: 21:30:38.608 UTC. Elapsed session span: approximately 5 hours 38 minutes. It includes pauses and is not a measure of continuous active model computation.

The cost screenshot also showed 51 BAND tasks done and four in progress. The exact-commit review record, rather than a universal task-completion badge, is the basis for the application delivery claim.

## 8. Reproducibility and limitations

- [README.md](README.md) describes how to build and run the preserved services and use the official evaluation harness. Each stage's RUN.md gives its own local verification commands.
- Earlier stages remain separately buildable for upgrade evaluation. Git revisions identify the reviewed artifacts; later submission-documentation commits do not replace those application revisions.
- The exported room is evidence of the actual collaboration. The supplied usage report records model usage without publishing raw Codex session transcripts.
- Exposure dashboard interactions were checked with mocked DOM scripts because full browser automation was unavailable. This is not claimed as real-browser end-to-end verification.
- Exact-commit human-readable records reduce false approval, but did not prevent the Stage 4 external planning failure.
- The shipped harness is only directional feedback; hidden test results and the judges' final assessment are unknown.
- This is a specific demonstration of a factory working on a staged challenge, not proof of autonomous success for arbitrary software projects.
