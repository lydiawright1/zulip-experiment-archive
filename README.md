# Zulip Experiment Archive

This repository is an **archive** of a self-hosted Zulip instance that was modified to run a behavioral research experiment studying how AI assistance affects team coordination, sensemaking, and decision-making.

It is no longer actively developed. The experiment has been extracted into a clean standalone app:
👉 **Active repo: `mtmexp`** (see your GitHub for the current version)

---

## What this was

A fork of [Zulip](https://github.com/zulip/zulip) (open-source team chat) with custom experiment code layered on top. Participants used it to complete collaborative tasks — either with or without an AI assistant available — while researchers measured how the AI presence affected group behavior.

## Experiment-specific files added to Zulip

| File/Folder | Purpose |
|---|---|
| `zerver/views/experiment.py` | All experiment views: dashboard, station, AI proxy, team messaging, submission, survey |
| `zerver/models/experiment.py` | Custom DB models: scratchpad, AI conversation, submission, reactions |
| `zerver/lib/experiment_config.py` | YAML fixture loader |
| `tools/experiment_fixture.yaml` | Source of truth for participants, scenarios, teams, batches |
| `templates/zerver/experiment_*.html` | Dashboard, station, survey, and other experiment screens |
| `zerver/migrations/0762–0765` | DB migrations for experiment models |
| `zerver/management/commands/setup_experiment.py` | Seeds users and streams from fixture |
| `zerver/management/commands/export_experiment_data.py` | Exports messages, AI history, scratchpads to JSON |
| `tools/experiment-runtime` | Shell helper for starting/stopping the dev server |
| `tools/experiment-healthcheck` | PASS/FAIL health checks |
| `EXPERIMENT_NOTES.md` | Full living doc of experiment architecture and decisions |
| `DEMO_RUNBOOK.md` | Pre-flight and recovery commands for experiment day |

## Why it was replaced

Zulip is a large, complex stack (Django + Tornado + webpack + PostgreSQL + memcached + Redis). Running it just to serve the experiment was heavy and fragile. The standalone `mtmexp` app does everything the experiment needs in a fraction of the code, with no Zulip dependencies.

## Scenarios

Two collaborative tasks:
1. **Museum Investigation** — 3-person team reconstructing the disappearance of the Iphigenia Codex. Each member holds different clues (vehicles, camera footage, artifact containers). Answer = 3-letter code.
2. **Group Expedition Planning** — 3-person team planning a 6-day trip. Each member is responsible for a different planning domain. Answer = 3-letter code.

Teams were assigned one of three AI conditions: `pro` (encouraged to use AI), `anti` (discouraged), or `none` (no AI panel).

## Do not use this for new development

See the `mtmexp` repository for the active codebase.
