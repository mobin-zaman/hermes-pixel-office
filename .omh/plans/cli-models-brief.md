# Brief: show each CLI agent's MODEL and live STATE in the office

Repo: /home/hermes/work/pixel-office-wt-models — you are in this worktree.
Edit ONLY `__init__.py` and `web/index.html`. Do not touch `sw.js`, `plugin.yaml`,
`verify_cli_agents.py` (you may append assertions), or `.omh/`.
Do NOT run a browser, do NOT restart pm2. The parent verifies end to end.

## Problem
Hermes agents show `model` (from state.db) and `status` on the placard, panel and
spotlight. CLI agents currently show `model: ""` — so you can see freebuff is
idle but not what it's running on. Add a model label per CLI, read from that
tool's own on-disk store, plus a richer state than just working/idle.

## The model sources — ALREADY PROBED, these paths and shapes are verified
Implement `_cli_model(tool, cwd) -> str`, best-effort, returns `""` on any
failure. Cache per `(tool, cwd)` with a 30s TTL (`_cli_model_cache`), because
these are disk reads (one is a 190MB sqlite) and /state polls every 1.5s.

| tool | source | how to read |
|---|---|---|
| `codex` | `~/.codex/config.toml` | regex the first `^model\s*=\s*"([^"]+)"` (currently `gpt-6-luna`). Fall back to the newest `~/.codex/sessions/*/*/*/*.jsonl` line containing `"model"`. |
| `opencode` | `~/.local/share/opencode/opencode.db` | sqlite RO; `select data from message where session_id=(select id from session where directory=? order by rowid desc limit 1) order by time_created desc limit 1`, parse JSON for `providerID`+`model` → `providerID/model` (currently `commandcode/deepseek/deepseek-v4.1-flash`). Match `directory` against the CLI's cwd; if no row, fall back to newest session overall. |
| `copilot` | `~/.copilot/session-store.db` | sqlite RO; `select model from assistant_usage_events order by created_at desc limit 1` (currently `claude-sonnet-5.5`). Prefer the row whose `session_id` maps to a `sessions.cwd` matching the CLI cwd, else newest. |
| `claude` | `~/.claude/projects/<slug>/*.jsonl` | newest jsonl by mtime; first match of `"model"\s*:\s*"([^"]+)"` (currently `claude-opus-5-5`). The `<slug>` is the cwd with `/`→`-`. |
| `agy` | `~/.gemini/antigravity-cli/conversations/*.db` | newest db by mtime; scan `gen_metadata.data`/`executor_metadata.data` for `"model(?:Id|Name|_name)"` (currently `gemini-4-hydrogen-high`). When that scan finds a `RESOURCE_EXHAUSTED` status string, ALSO set state to `blocked` (see below). |
| `kilo` | `~/.config/kilo/kilo.jsonc` then `kilo.json` | `"model"\s*:\s*"([^"]+)"` (currently `kilo/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free`). |
| `freebuff` | `~/.config/manicode/projects/<repo>/chats/*/log.jsonl` newest by mtime | **Do NOT surface the `model` field — it is an encrypted/opaque token (`fbm1.AAEAAU…`), not a readable id.** Instead read the newest `[freebuff-catalog]`/mode log line if it names a readable model; otherwise `""`. Never print the fbm1 token. |

Rules:
- NEVER raise. Every reader wrapped, whole function `try/except -> ""`.
- sqlite: `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)` — never write.
- Keep the total added work bounded: the 30s per-tool-per-cwd cache is the guard.
  Do not scan a whole projects tree; take `max(glob, key=getmtime)`.
- Truncate to 34 chars for the wire.

## Richer state (keep `status` values compatible)
Keep `status` exactly `working` / `idle` (existing colour maps, bob rule and sound
triggers depend on it). ADD a separate field `state_detail`:
- `"blocked"` when the model source reports quota exhaustion (agy RESOURCE_EXHAUSTED).
- `"stale"` when `idle_s >= 900` (15 min) — the 28h-dead-freebuff case.
- `"working"` / `"idle"` otherwise (mirror of status).
Also add `"idle_s"` (int seconds) — from `_cli_work[pid]` if present, else process age.
Change `detail` to include the model when known:
`f"{cwd} (pid {pid}, up {dur})"` → append `, {model}` when model is truthy.

## Frontend (`web/index.html`)
1. `label(a,x,y)`: CLI placards currently draw only 2 lines (name + status) and
   `return` before the model line. Change so CLI shows THREE lines within the
   existing budget: `tool · repo` (as now), then `model` in `#7fa8d8` (same
   colour/position non-CLI agents use), then status. Keep every line ≤17 chars
   and the block inside y+18.5..y+24 — the row pitch is 32 cells so there is room
   for one more 3-cell line. If `model` is empty, keep today's 2-line layout.
2. Status line for CLI: `a.state_detail==="blocked"?"blocked · quota" :
   a.state_detail==="stale"?"stale "+idleDur : a.status + (idleDur?...)`.
   Use the same `idle_s` duration helper the existing code would use; cap at 16 chars.
3. Colour: `blocked` → `#d84f6f`, `stale` → `#948aa8`, else the existing map.
   Add these two keys to `STCOL` so the panel/spotlight chips match.
4. `card(a)`: the `m` line for CLI becomes `"cli · "+tool_of+" · "+model` when
   model is present, and the status chip shows `state_detail`.

## Self-check (must pass before you report)
```bash
cd /home/hermes/work/pixel-office-wt-models
/usr/local/lib/hermes-agent/venv/bin/python - <<'PY'
import importlib.util, os, sys, types, time, pathlib
hh=pathlib.Path(os.path.expanduser("~/.hermes"))
s0=types.ModuleType("hermes_constants"); s0.get_hermes_home=lambda: hh
sys.modules["hermes_constants"]=s0
s=importlib.util.spec_from_file_location("po","__init__.py"); m=importlib.util.module_from_spec(s)
s.loader.exec_module(m)
for tool, cwd in [("codex","/home/hermes"),("opencode","/home/hermes/work/websites/greenerdots.com"),
                  ("copilot","/home/hermes"),("claude","/home/hermes/work/CBIg3"),
                  ("agy","/home/hermes"),("kilo","/home/hermes")]:
    print(tool, "->", repr(m._cli_model(tool, cwd)))
print("freebuff ->", repr(m._cli_model("freebuff","/home/hermes/work/hermes-log-viewer")))
assert "fbm1" not in str(m._cli_model("freebuff","/home/hermes/work/hermes-log-viewer")), "opaque freebuff token leaked"
a=m._scan_cli_agents(time.time())
assert all("state_detail" in x and "idle_s" in x for x in a) or not a
print("OK", len(a))
PY
node -e 'const fs=require("fs");const h=fs.readFileSync("web/index.html","utf8");
fs.writeFileSync("/tmp/po.js",[...h.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)][1][1]);' \
  && node --check /tmp/po.js && echo JS_OK
```
Report: the `_cli_model` output per tool (verbatim), JS_OK, and the diff summary.
State plainly which tools returned "" and why.
