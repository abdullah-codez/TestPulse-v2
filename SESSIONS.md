# Running the 5 sessions (for you, not for Claude Code)

Unzip into the root of `TestPulse-v2` so that `CLAUDE.md` sits at the repo root, then commit.
Start one fresh Claude Code session per milestone. Begin each session in **plan mode**, read
its plan, approve it, then let it build.

## Model per session

| Session | Milestone | Model |
|---|---|---|
| 1 | M1 Foundations + Prepare | Sonnet 5.5, medium effort |
| 2 | M2 Rule Book + Plan | Sonnet 5.5, medium effort |
| 3 | M3 Protect tests (largest) | Sonnet 5.5, high effort |
| 4 | M4 Bug-hunting + eval | Sonnet 5.5, high effort |
| 5 | M5 Ladder, report, FastAPI, MCP, verify_change | Sonnet 5.5, high effort |
| after each | Review | Opus 5.5 (prompt below) |

## Session prompt (change the milestone file)

```
Read CLAUDE.md, docs/PROGRESS.md, docs/ARCHITECTURE.md and docs/milestones/M1_foundations_prepare.md.
Open the docs/CONTRACTS.md sections that the milestone file points to. Make a short plan
mapped to the milestone's acceptance checklist, then implement it: Must tasks first, then
Should, Stretch only if time remains. Stop when the acceptance checklist passes, update
docs/PROGRESS.md, and commit.
```

For M1, add: `Also read docs/V1_REUSE.md and clone v1 as it says.`

Milestone files:

1. `docs/milestones/M1_foundations_prepare.md`
2. `docs/milestones/M2_rulebook_plan.md`
3. `docs/milestones/M3_protect_tests.md`
4. `docs/milestones/M4_bug_hunting.md`
5. `docs/milestones/M5_evidence_report_change.md`

## If a session runs out of context or time

Start a new session with:

```
Continue milestone M<n>. Read CLAUDE.md, docs/PROGRESS.md and docs/milestones/M<n>_*.md.
Check `git log` and the acceptance checklist to see what is done, then finish the rest.
```

Ask it to update PROGRESS.md before you stop any session.

## Before each session

- `.env` filled in (DeepSeek key, Jina key, model per role).
- Docker Desktop running (from M1 on; required for the live runs in M3–M5).
- The previous milestone committed and `PROGRESS.md` updated.

## Review after each session (about 10 minutes, Opus)

```
Review the work for docs/milestones/M<n>_*.md against its acceptance checklist and the rules
in CLAUDE.md. List only real problems (bugs, broken rules, missing Must tasks), most severe
first. Do not rewrite code.
```

Fix what it finds in a short follow-up, then move on.
