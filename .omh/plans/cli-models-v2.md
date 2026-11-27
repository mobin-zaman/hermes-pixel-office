# Brief v2: fix the freebuff model reader, then do the FRONTEND half (not started)

Repo: /home/hermes/work/pixel-office-wt-models — you are in this worktree.
`__init__.py` already has `_cli_model_info` / `_cli_model` working for 6 of 7 tools.
`web/index.html` has NOT been changed yet — that is the main job now.
Edit ONLY those two files. Do not touch `sw.js`, `plugin.yaml`, `.omh/`.

## Part A — ONE backend bug (freebuff returns a log artifact)

Current output: `freebuff -> 'base3-free-catalog'` (wrong — that is an SDK agent
template name from a `[send-message]` runConfig line, not a model).

The readable model lives on **`Start agent <name> step <N>`** log lines in
`data.model`, e.g.:
```json
{"data": {"iteration": 1, "runId": "...", "model": "z-ai/glm-5.3-flash", ...},
 "msg": "Start agent base3-free-glm-5-3-flash step 1 (uzf7ok0vjcc - Prompt: You"}
```
Verified values in real logs: `z-ai/glm-5.3-flash`, `openai/gpt-5.6-luna`.
Also present but UNUSABLE (do not emit these): opaque catalog ids
`m-096e75164d`, `m-7e20df6765`, the encrypted token `fbm1.AAEAAU…`, and agent
template names `base3-free-catalog`.

FIX the `elif tool == "freebuff":` branch: scan the newest log **backwards**, and
accept a value only when ALL of these hold — take the first that passes:
- the line's JSON has `data.model` (parse with `json.loads`, skip unparseable),
- the value contains a `/` (a `provider/model` slug) OR matches
  `^[a-z0-9][a-z0-9._-]{2,}$` and is NOT in {`base3-free-catalog`} and does not
  start with `m-` or `fbm1`,
- it is not longer than 34 chars.
Stop at the first accepted value. Return `""` if nothing passes — an empty model
is correct and must never be replaced by a guess.

Self-check must print `freebuff -> 'z-ai/glm-5.3-flash'` or `''` for
`/home/hermes/work/hermes-log-viewer` — never `base3-free-catalog`, never `m-…`,
never `fbm1…`.

## Part B — the FRONTEND (main job)

Context: Hermes agents' placards show name / status / model / topic. CLI agents
currently show only 2 lines (name + status) because `label()` returns early for
`isCli`. They must now show the model too, and a richer state.

1. **`label(a,x,y)`** — for `a.kind==="cli"`, draw THREE lines, all ≤17 chars,
   inside the existing budget. Row pitch is 32 cells; the sprite occupies
   `y..y+14` and the label block currently runs `y+18.5 .. y+24.5`. Replace the
   early `if(isCli)return;` with a CLI-specific 3-line block:
   - line 1: the existing wrapped name (`tool · repo`), unchanged
   - line 2: `a.model` in `#7fa8d8` (the colour non-CLI agents use for model),
     clipped to 17 chars — **skip this line entirely when `a.model` is falsy**
   - line 3: the state line, in the state colour (below)
   Keep the non-CLI path byte-identical.
2. **State line for CLI** — build from `a.state_detail` and `a.idle_s`:
   ```js
   const idl = (a.idle_s||0) >= 900
     ? ((a.idle_s>=3600) ? Math.round(a.idle_s/3600)+"h" : Math.round(a.idle_s/60)+"m")
     : "";
   const stTxt = a.state_detail==="blocked" ? "blocked · quota"
               : a.state_detail==="stale"   ? "stale "+idl
               : a.status + (idl ? " "+idl : "");
   ```
   Clip to 16 chars like the existing `st.slice(0,16)`.
3. **Colour** — add to `STCOL`: `blocked:"#d84f6f"`, `stale:"#948aa8"`. Use
   `STCOL[a.state_detail] || STCOL[a.status]` for the CLI state line and for the
   panel/spotlight status chip, so all three surfaces agree. Do not change
   `STCOL` entries for existing statuses.
4. **`card(a)`** — CLI `m` line becomes
   `["cli · "+tool_of, model, ago].filter(Boolean).join(" · ")`; the chip shows
   `a.state_detail || a.status`.
5. **`renderSpot`** — its chip row shows `a.model`; for CLI it must show the
   model when present, and the state chip must use `state_detail`.

## Constraints
- No new timers, no `Date.now()` sampling, no changes to poll interval, the 1s
  scan cache, the sort key, `stepChars`, or `render._cost` throttling.
- Do not change `status` values (`working`/`idle`) — only add `state_detail`.
- `ctx.globalAlpha` restored on every exit path in any draw code you touch.
- Never print the `fbm1` token anywhere.

## Self-check (all must pass)
```bash
cd /home/hermes/work/pixel-office-wt-models
/usr/local/lib/hermes-agent/venv/bin/python - <<'PY'
import importlib.util, os, sys, types, time, pathlib
hh=pathlib.Path(os.path.expanduser("~/.hermes"))
s0=types.ModuleType("hermes_constants"); s0.get_hermes_home=lambda: hh
sys.modules["hermes_constants"]=s0
s=importlib.util.spec_from_file_location("po","__init__.py"); m=importlib.util.module_from_spec(s)
s.loader.exec_module(m)
fb=m._cli_model("freebuff","/home/hermes/work/hermes-log-viewer")
print("freebuff ->", repr(fb))
assert fb not in ("base3-free-catalog",) and not fb.startswith(("m-","fbm1")), fb
for t,c in [("codex","/home/hermes"),("opencode","/home/hermes/work/websites/greenerdots.com"),
            ("copilot","/home/hermes"),("claude","/home/hermes/work/CBIg3"),
            ("agy","/home/hermes"),("kilo","/home/hermes")]:
    print(t,"->",repr(m._cli_model(t,c)))
a=m._scan_cli_agents(time.time())
print("agents:",len(a))
for x in a: print(" ", x["tool_of"], x["status"], x["state_detail"], "idle_s=%s"%x["idle_s"], "model=%r"%x["model"])
assert all("state_detail" in x and "idle_s" in x and "model" in x for x in a)
PY
node -e 'const fs=require("fs");const h=fs.readFileSync("web/index.html","utf8");
fs.writeFileSync("/tmp/po.js",[...h.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)][1][1]);' \
  && node --check /tmp/po.js && echo JS_OK
grep -c 'state_detail' web/index.html
```
Report: the self-check output verbatim, the diff summary, and anything unverified.
