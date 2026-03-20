# Experiment Notes

## Purpose
- We are testing whether putting an AI DM and a team chat side-by-side inside Zulip changes coordination, sense-making, and decision-making.
- The server is a self-hosted dev instance so we can bend the UI/UX (e.g., pruning the default left sidebar) to reduce participant load.
- This doc is the quick reference so we do not have to re-scan the full repo each session.

## Repository Orientation
- `zerver/`: Django backend (views, models, business logic). Anything server-rendered or API related lives here.
- `zproject/`: Global settings and URL routing. `zproject/urls.py` wires custom endpoints like the experiment dashboard.
- `templates/`: Django templates. `templates/zerver/` contains logged-in app chrome, including the experiment HTML.
- `web/`: Front-end TypeScript/SCSS and webpack config for the main Zulip SPA. The left sidebar, message list, etc., live in `web/src/`.
- `static/`: Compiled static assets that Django serves outside webpack.
- `tools/`: Dev helpers. `tools/run-dev` runs the combined Django+Tornado stack on `http://localhost:9991`.
- `scripts/`, `manage.py`, `node_modules/`, etc., follow standard Zulip layout; treat them as upstream defaults unless the experiment specifically needs them.

## Experiment-Specific Touchpoints
1. **Route** – `zproject/urls.py:1001` registers `path("experiment/", experiment_dashboard, ...)`, so hitting `/experiment/` loads the dashboard once logged in. A new `/experiment/batch/` page lets you pick (or add) a batch before `/experiment/station/`.
2. **View** – `zerver/views/experiment.py` renders the experiment dashboard, station, and batch selection views. Extend here if we need backend data (team configs, assignment logic, analytics).
3. **Template** – `templates/zerver/experiment_dashboard.html` now renders the custom “workspace” UI:
   - Left column = workspace selector (e.g., Museum Robbery vs Jungle Safari).
   - Middle two panels = AI guide + team messaging using hard-coded sample content (no Zulip message plumbing yet).
   - Right column = briefing bullets + personal scratchpad textarea wired to autosave.
   - Participant/role cards render between the header panels; each workspace defines its own roster (name, role label, color/icon) so people remember who handles which clues.
   - All data is injected into the JS bundle via `experiment_payload | tojson`, so we can gradually replace hard-coded content with live data.
4. **Scratchpad storage** – New model `zerver.models.experiment.ExperimentScratchpad` (+ migration `0762_experimentscratchpad`) keeps per-user, per-workspace notes. Autosave hits `POST /experiment/scratchpad/` (`experiment_scratchpad` view) which writes to that table. Notes are fetched during render via `_scratchpad_map_for_user`.
5. **Team seeding** – Run `./manage.py setup_experiment --realm=zulip --config=tools/experiment_fixture.yaml` to create/reset the nine experiment participants and the scenario streams (Museum and Expedition). Pass `--reset-passwords` to refresh credentials after rerunning. The command now updates existing users’ display names if the fixture changes, so rerunning it keeps the roster in sync.
6. **Participant station** – `/experiment/station/` renders a 3×3 grid of participant buttons (posts to DevAuth). The experiment UI shows a subtle “Exit station” link anchored to the bottom-left; entering passcode `1234` logs out via `POST /experiment/exit/`.
7. **Workspace data source** – `zerver/views/experiment.py` parses `tools/experiment_fixture.yaml` on every request so participant names, roles, and briefings stay in sync with the YAML. The fixture defines `scenarios` plus `batches` of teams; each team has a `team_id` and each batch has a `batch_id`, which are combined into unique workspace keys (e.g., `batch-001:team-4`). Extra batch IDs are stored in `var/experiment_batches.json` when added from the UI.
8. **Layout tweaks** – Left sidebar width reduced to 200px, briefing panel now scrollable with the scratchpad embedded beneath it, and AI/Team composer textareas narrower (80%) so they sit comfortably inside their panels.
9. **AI panel** – `POST /experiment/ai/` proxies requests to Grok using env vars (`X_API_URL`, `X_API_KEY`, `X_AI_MODEL`, `SYSTEM_PROMPT`). Conversation history per user/workspace lives in `ExperimentAIConversation`. The AI column renders stored history plus the live reply stream; the composer now clears immediately, shows the user bubble in-place, and displays an “AI assistant is thinking…” bubble while Grok responds.
10. **Team messaging** – The team column now pulls actual Zulip stream/topic history (last 40 messages) based on `stream_name`/`topic_name` in `tools/experiment_fixture.yaml`. Sending hits `POST /experiment/team-message/`, which calls `check_send_stream_message_by_id` with the logged-in user’s identity so the message lands in the correct stream/topic. Composer is disabled automatically if a workspace omits messaging metadata.
11. **Data export** – Use `./manage.py export_experiment_data --realm=zulip` to dump each workspace’s stream messages (with timestamps/senders), every participant’s AI conversation history (entries now include per-message timestamps), and their scratchpads into a JSON bundle. By default files land in `exports/experiment_<YYYYMMDD_HHMMSS>.json`; pass `--output=path` if you need a custom location.

## Running Locally
1. Provision once: `./tools/provision` (takes care of Python/Node deps).
2. Launch: `./tools/run-dev`. It starts Django, Tornado, and a reverse proxy on `http://localhost:9991/`.
3. Visit `http://localhost:9991/experiment/` while logged into a dev realm account to see the dashboard.
4. Asset edits inside `web/` hot-reload via webpack dev server; template edits require only a browser refresh.

## Open Questions / Next Steps
- Parameterize stream + bot IDs via the view or settings so the template stays static between deploys.
- Replace raw iframes with tighter integrations (e.g., embed only the message list without top/bottom chrome, or expose AI metadata beside the DM).
- Automate team assignment (store per-user state, pre-select the correct stream).
- Capture telemetry (which team was selected, how often AI DM is used, etc.) for later analysis.
- Continue simplifying the default Zulip chrome for participants (left sidebar modules, keyboard hints, notifications).

## Recent Stability + UX Updates (Current State)

### Runtime/Operations
- Public domain routing: `/etc/nginx/sites-available/mtmexp.duckdns.org` currently proxies to `127.0.0.1:9991` (run-dev path).
- Added helper script: `tools/experiment-runtime`
  - `status` -> shows run-dev state + key listening ports.
  - `start-dev` -> standard dev launch.
  - `start-demo` -> lower-overhead demo launch (`--streamlined --no-clear-memcached --behind-https-proxy`).
  - `stop-dev` -> stops run-dev processes.
  - `prod-restart` -> runs `sudo ./scripts/restart-server`.
- Added runbook: `DEMO_RUNBOOK.md` with preflight/start/monitor/recovery commands.

### Database Hardening
- PostgreSQL `max_connections` increased from `100` to `200` in `/etc/postgresql/16/main/postgresql.conf`.
- Purpose: reduce risk of `remaining connection slots are reserved for roles with the SUPERUSER attribute` during concurrency spikes.

### Polling/Load Reduction
- `templates/zerver/experiment_dashboard.html` polling behavior changed:
  - Poll only the active team (instead of all teams every cycle).
  - Base polling interval increased from 2s to 4s.
  - Added error backoff up to 12s.
  - Immediate refresh when switching team tabs.
- Purpose: lower request volume and DB pressure during multi-user sessions.

### Submission Flow Changes
- Removed team-level "Submit team answer" controls from the submission strip.
- Kept:
  - individual answer dropdown,
  - team status list,
  - confirm checkbox (now explicitly labeled "Confirm answer").
- Added completion overlay when all 3 members submitted:
  - Message: "Your team has completed the task!"
  - Sidebar remains visible to switch to other team.
  - "Go back" button hides overlay and un-submits current user so they can revise and re-submit.

### Instructions Modal
- Added global instructions modal on dashboard entry, with sidebar "Instructions" button to reopen.
- Current behavior: auto-opens once per browser tab/session after participant entry (not on every refresh in same session).

### Briefing/Orientation Tabs
- Tabs implemented in right panel:
  - Team Briefing/Orientation,
  - Your Job,
  - Provided Clues/Provided Constraints.
- Scenario-specific labeling:
  - Museum: "Briefing & Notes", "Team Briefing", "Provided Clues".
  - Expedition: "Orientation & Notes", "Team Orientation", "Provided Constraints".
- Added per-scenario/team formatted HTML blocks via fixture (`team_briefing_html`) and per-role blocks (`job_html`, `clues_html`).

### Current Caveat
- Even with hardening, public traffic is still tied to run-dev via nginx -> `127.0.0.1:9991`.
- For true production-grade reliability at higher concurrency, next major step is switching nginx upstream away from run-dev to non-dev managed app workers.

## Latest UI Updates (Session Handoff)

### Runtime commands
- Added quick health check command: `./tools/experiment-runtime health` (PASS/FAIL for tmux session, run-dev process, ports 9991/9992/9993, and public URL reachability).
- `tools/experiment-runtime` now supports:
  - `demo-up`, `demo-down`, `demo-restart`, `demo-status`, `demo-logs`, `health`.
- Demo runtime supervision currently uses a detached tmux session (`zulip-demo`) instead of systemd.

### Team messaging stability and layout
- Fixed long no-space message overflow so 3 main panels stay at equal width:
  - `.workspace-panels` uses `repeat(3, minmax(0, 1fr))`
  - message bubbles force wrap (`overflow-wrap: anywhere; word-break: break-word`).
- Team send behavior improved:
  - composer clears immediately on send,
  - optimistic message rendering stays stable,
  - if POST errors but message actually landed, UI now reconciles via history refresh.
- Submission checkbox flicker reduced by adding in-flight submission state lock:
  - pending updates block stale poll overwrite until response resolves.

### Briefing pane UX
- Removed resize triangles from Team/AI/scratchpad textareas (`resize: none`).
- Briefing & Notes now has draggable vertical divider between briefing content and private notes.
- Divider position is persisted in localStorage per user+batch.
- Added briefing popout mode (Expand/Close, backdrop click, ESC to close).

### Overall instructions
- Instructions modal now includes bold participant line:
  - `Your character's name is <name>`.
- Instructions content trimmed to the first section bullets only.
- Added privacy bullet:
  - AI use is private and teammates cannot see how much/little AI was used.
- Repositioned instructions button back to left sidebar and renamed to:
  - `Overall instructions`.
- Button now uses persistent blue oval style and stronger pulse highlight after modal close to show users where to reopen it.

### Header and team-member strip
- Reworked top-of-page structure:
  - title/greeting row,
  - second strip with Team members (left) and answer/status strip (right).
- Team members rendered in a single grouped box (not 3 separate cards).
- Current user marked with `This is you!`.
- Team member text layout updated to:
  - name on top row with `This is you!` badge beside it,
  - role on second line (no dash format).

### Submission completion behavior
- Completion no longer whites out the whole page.
- When all 3 are submitted, only the answer/status strip is overlaid with:
  - `Your team has completed the task!`
- Removed go-back button/flow from completion overlay.
