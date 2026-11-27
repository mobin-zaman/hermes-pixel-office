# Brief: render external coding-agent CLIs as distinct characters in Pixel Office

Repo: /home/hermes/.hermes/plugins/pixel-office (you are already there).
Files you may edit: `__init__.py`, `web/index.html`. Nothing else. Do NOT touch `web/sw.js`,
`plugin.yaml`, `check_live.py`, `demo_feed.py`, `graft/`.
Do NOT run a browser, do NOT take screenshots, do NOT restart pm2 — the parent verifies.
Python: use `/usr/local/lib/hermes-agent/venv/bin/python` only if you must import-check.

## Part A — backend (`__init__.py`)

Add a process scanner that returns agent dicts shaped like the existing ones from `build_state`.

1. Module-level state, thread-safe (the server is `ThreadingHTTPServer`):
   ```python
   _cli_prev: Dict[int, tuple] = {}   # pid -> (ticks, monotonic)
   _cli_cache: tuple = (0.0, [])      # (ts, result)
   _cli_lock = threading.Lock()
   ```
2. `def _scan_cli_agents(now: float) -> List[Dict[str, Any]]`, cached for 1s.
   - Iterate `/proc/<pid>` entries where `pid.isdigit()`. Read `cmdline` first (bytes, split on
     `\0`) — cheap and the only read needed for most pids. Wrap EVERY per-pid read in
     `try/except (OSError, ValueError)`; wrap the whole function body in `except Exception: return []`
     so a scan can never 500 `/state`.
   - Skip our own `os.getpid()` and anything whose argv contains `--type=` or `crashpad`.
3. Tool table — match on argv[0] basename or (node/bun wrapper case) argv[1]. NEVER match bare
   substrings anywhere in the argv line.

   | tool | match |
   |---|---|
   | freebuff | basename `freebuff` |
   | agy | basename `agy` |
   | opencode | basename matches `^\.?opencode(\.exe)?$` |
   | kilo | basename `kilo` or `kilocode` |
   | codex | basename `codex`, or basename in (`node`,`bun`) and argv[1] ends `/codex` or `/codex.js` |
   | copilot | basename `copilot`, or argv[0:3] == (`gh`,`copilot`,…), or node and `@github/copilot/` in argv[1] |
   | claude | basename `claude`, or node and argv[1] ends `/claude` or contains `@anthropic-ai/claude-code/` |

   Hard exclusions (check these BEFORE the table, they are the false positives):
   - any argv containing `copilot-sdk`, `copilot-runtime`, `prebuilds/`, `/extensions/`,
     `code-server` → NOT a CLI agent (the VS Code copilot extension must never appear).
   - argv[0] basename in {`grep`,`rg`,`vim`,`nvim`,`cat`,`less`,`more`,`tail`,`head`,`git`,`ssh`,
     `bash`,`sh`,`zsh`,`tmux`,`python`,`python3`,`docker`,`node`,`bun`} is only acceptable for the
     documented node/bun wrapper cases above.
   - If another already-matched process is this pid's parent (`PPid` from `/proc/<pid>/stat`)
     and matched the SAME tool, skip this pid (wrapper + runtime = one character).
4. Per matched pid, read `/proc/<pid>/stat` (parse the tail after the LAST `)`; fields:
   `state`=1st, `ppid`=2nd, `utime`=12th, `stime`=13th, `starttime`=20th of that tail), and
   `os.readlink('/proc/<pid>/cwd')`.
   - `ticks = utime + stime`; `cpu_pct = (ticks - prev_ticks) / os.sysconf('SC_CLK_TCK') / dt * 100`
     using the previously stored `(ticks, monotonic)` for that pid; first sighting → no delta.
   - `status = "working"` when `cpu_pct >= 2` or `state == "R"`, else `"idle"`. Keep `working` for a
     5s grace window per pid so 1.5s polling never flickers. Prune `_cli_prev` entries whose pid
     vanished.
   - `start_wall = now - (uptime - starttime/CLK_TCK)` where `uptime` comes from `/proc/uptime`
     (read once per scan). Use it for `first_seen`.
5. Agent dict per process (fields must match the existing shape so the frontend keeps working):
   ```python
   {"id": f"cli:{tool}:{pid}:{starttime}",   # stable across polls; starttime defeats pid reuse
    "label": f"{tool} · {os.path.basename(cwd) or cwd}",   # cap 26 chars via _short
    "kind": "cli", "tool_of": tool,
    "status": status, "tool": "", "activity": tool,
    "detail": f"{cwd} (pid {pid}, up {uptime_str})",
    "platform": "", "model": "", "topic": "",
    "live": {"think":"", "say":"", "steps":[], "last_ts":0.0, "result":"",
             "think_ts":0.0, "result_tool":"", "result_ts":0.0},
    "last_tool": {"tool":"", "detail":"", "ts":0.0},
    "first_seen": start_wall, "updated_at": now}
   ```
   Dedupe by `(tool, cwd)` keeping the highest uptime pid, so one repo = one character.
6. In `build_state()`: after the stale-sweep loop builds `visible`, do
   `visible.extend(_scan_cli_agents(now))`, then change the sort key to
   `(a["kind"] == "cli", a["kind"] != "main", a.get("first_seen", 0))`.
   Existing main/subagent order must be unchanged. Never write to `events.jsonl`.

## Part B — frontend (`web/index.html`)

7. ONE new function `drawCli(a, fx, fy, seated)`, called at the TOP of `drawChar` when
   `a.kind === "cli"` (`if(a.kind==="cli"){drawCli(...);return;}`).
   All CLI characters are ROBOTS — flat/boxy head, no hair, visible antennae or visor — so they
   cannot be mistaken for a human Hermes agent. Use the existing `px(x,y,w,h,col)` helper and the
   existing `frame` tick (already wall-clock derived — do NOT add a new counter). Body colour per
   tool, plus ONE silhouette cue each:
   - `claude` → `#d87f4f` orange body, antenna with a blinking tip
   - `copilot` → `#7fa8d8` blue body, wide visor bar across the face
   - `codex` → `#5fce7a` green body, `>_` chest glyph (2 px blocks)
   - `opencode` → `#b0b0c0` grey body, square head with corner brackets
   - `kilo` → `#c9a227` yellow body, pointed hat (3-row triangle)
   - `agy` → `#9b6fd8` purple body, triangular head
   - `freebuff` → `#d84f6f` red wide body, headband stripe
   - fallback: `#8f86a8` grey robot
   Same bob/walk behaviour as `drawChar` (reuse `seated` and the `still` rule), and give a
   `status==="working"` CLI a small blinking LED on its head so activity is visible from far away.
8. `label(a,x,y)`: for `a.kind === "cli"` the badge colour is the tool colour and the placard shows
   `label` (already `tool · repo`) + status line. Keep the existing 17-char wrap and row pitch — do
   not make the block taller. Do not let a CLI label exceed the existing 2 lines.
9. `card(a)` in the detail panel: the `m` line currently joins `platform · model · ago`. For CLI
   agents show `"cli · " + a.tool_of` instead of platform/model, and in the `.now` line show
   `a.activity` (the tool name) — the existing `nowLine` already falls through to `a.activity`.
   Keep `pEsc` escaping everywhere.
10. Existing behaviour must not regress: no change to `/state` field names, no change to the poll
    interval, no change to `render._cost` throttling, no change to `stepChars` walk maths.

## Self-check before you report
```bash
cd /home/hermes/.hermes/plugins/pixel-office
/usr/local/lib/hermes-agent/venv/bin/python - <<'PY'
import importlib.util, os, sys, types
hh = os.path.expanduser("~/.hermes")
stub = types.ModuleType("hermes_constants"); stub.get_hermes_home = lambda: __import__("pathlib").Path(hh)
sys.modules["hermes_constants"] = stub
s = importlib.util.spec_from_file_location("po", "__init__.py"); m = importlib.util.module_from_spec(s)
s.loader.exec_module(m)
a = m._scan_cli_agents(__import__("time").time())
print(len(a)); [print(x["tool_of"], x["kind"], x["status"], x["label"]) for x in a]
assert all(x["kind"] == "cli" and x["id"].startswith("cli:") for x in a)
assert not any("copilot-runtime" in x["detail"] for x in a), "extension leaked"
PY
python3 -c "import re,sys;src=open('web/index.html').read();print('drawCli' in src, src.count('drawCli'))"
```
Report: the exact diff summary, the self-check output, and anything you could not verify.
