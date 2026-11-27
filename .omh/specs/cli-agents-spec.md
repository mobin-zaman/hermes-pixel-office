# Pixel Office — show external coding-agent CLIs as characters

status: approved-for-execution

## Goal
The office already renders every Hermes session. It must ALSO render external
coding-agent CLI processes running on this host — `agy`, `gh copilot` / `copilot`,
`codex`, `freebuff`, `opencode` (and `kilo`, `claude` if present) — each as a
visually distinct character at its own desk, so "the thing I launched" is
visible alongside the Hermes agents.

## Constraints
- Observers only: reading `/proc` must never raise into `/state`, never block,
  and never change existing agent behaviour.
- No new dependencies. stdlib `/proc` scan only (Ponytail rung 3).
- Existing Hermes agents keep their current look and labels.
- HTML/CSS/JS edits are live on refresh; `__init__.py` edits need
  `pm2 restart pixel-office-server` (NOT `hermes-serve`).
- `events.jsonl` must not be written by the process scanner — it would thrash
  the log on every poll. Scan on demand inside `build_state`.

## Design (minimal)
1. `_scan_cli_agents()` in `__init__.py` — walks `/proc/[pid]`, matches the
   process argv[0]/argv against a per-tool table, reads `cwd`, `stat` start
   time and utime+stime, groups by `(tool, cwd)` keeping the highest-uptime pid,
   and returns agent dicts shaped like normal agents PLUS:
   - `kind: "cli"`
   - `tool_of`: `agy|codex|opencode|freebuff|kilo|copilot|claude`
   - `status`: `working` when the process consumed CPU recently, else `idle`
   - `activity`: the tool's own name (drives a distinct sprite)
2. `build_state()` appends those to `visible` and sorts them after `main`,
   before `subagent` is fine — simplest: the existing sort key becomes
   `(main=0, cli=1, subagent=2)`.
3. Frontend: `drawChar` gains a per-`tool_of` look — distinct body colour,
   head/hardware silhouette, and a name badge — so the difference is obvious at
   a glance without reading labels. Desk placard text shows tool + repo folder.
4. `/state` payload must stay backward-compatible: existing fields untouched.

## Acceptance
- `curl -s 127.0.0.1:8113/state | jq '.agents[]|select(.kind=="cli")'` shows the
  live freebuff process with `tool_of=="freebuff"` and its cwd basename.
- Existing agents unchanged (count of `kind=="main"` matches pre-change).
- `/state` latency stays single-digit-to-low-double-digit ms over loopback.
- A tool that exits disappears from `/state` within one poll.
- `check_live.py` still green.

## Forbidden
- No edits to `web/sw.js` caching rules.
- No restart of `hermes-serve`.
- No writes to `pixel-office/events.jsonl` from the scanner.
