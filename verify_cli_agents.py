"""Verify the external-CLI-agent feature without restarting anything.

Run with: /usr/local/lib/hermes-agent/venv/bin/python verify_cli_agents.py
Loads a FRESH module import of the plugin so the pre-restart file contents are
what get tested (pm2 restart comes after this passes).
"""
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

hh = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
if "hermes_constants" not in sys.modules:
    stub = types.ModuleType("hermes_constants")
    stub.get_hermes_home = lambda: hh
    sys.modules["hermes_constants"] = stub

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("po_verify", HERE / "__init__.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

ok = True


def check(label, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + label + ((" — " + extra) if extra else ""))
    if not cond:
        ok = False


# 1. scanner runs, is cheap, and never raises
t0 = time.perf_counter()
cli = m._scan_cli_agents(time.time())
ms = (time.perf_counter() - t0) * 1000
check("scanner returns a list", isinstance(cli, list), f"{ms:.1f}ms cold")
check("scanner under 120ms cold", ms < 120, f"{ms:.1f}ms")

# 2. shape + kind
shapes_ok = all(
    a.get("kind") == "cli"
    and str(a.get("id", "")).startswith("cli:")
    and a.get("tool_of")
    and "label" in a and "status" in a and "live" in a
    for a in cli
)
check("every cli agent has cli: id + tool_of + normal fields", shapes_ok,
      f"{len(cli)} found")

# 2b. every cli agent carries the model + richer-state fields (may be "" / idle)
check("every cli agent has model + state_detail + idle_s",
      all("model" in a and "state_detail" in a and "idle_s" in a for a in cli),
      str([(a.get("tool_of"), a.get("model")) for a in cli]))
check("no opaque freebuff token in any model",
      not any(str(a.get("model", "")).startswith("fbm1") or "base3-free-catalog" in str(a.get("model", ""))
              for a in cli))

# 3. no VS Code copilot extension leak
leak = [a for a in cli if "copilot-runtime" in str(a.get("detail", ""))
        or "copilot-sdk" in str(a.get("detail", ""))]
check("VS Code copilot extension excluded", not leak, str(leak[:1]))

# 3b. exclusion is on the executable path only (argv[:2]), so a real CLI
#     working inside a directory named "extensions" is NOT dropped.
def _excluded(argv):
    return any(x in a for a in argv[:2] for x in m._CLI_EXCLUDE)


check("real codex in an 'extensions' dir survives", not _excluded(
    ["/home/hermes/.local/bin/codex", "-C", "/srv/extensions/api"]))
check("VS Code copilot runtime is excluded", _excluded(
    ["/home/hermes/.local/lib/code-server/lib/vscode/node_modules/"
     "@github/copilot-sdk-linux-x64/prebuilds/linux-x64/copilot-runtime"]))

# 4. no duplicate (tool, cwd)
keys = [(a["tool_of"], a.get("detail", "").split(" (pid")[0]) for a in cli]
check("no duplicate tool+cwd characters", len(keys) == len(set(keys)))

# 5. id stability across folds
cli2 = m._scan_cli_agents(time.time())
ids1 = sorted(a["id"] for a in cli)
ids2 = sorted(a["id"] for a in cli2)
check("ids stable across polls", ids1 == ids2, f"{ids1} vs {ids2}")

# 6. full fold still works and merges cli agents
state = m.build_state()
check("build_state returns agents+recent",
      isinstance(state.get("agents"), list) and "recent" in state)
kinds = [a["kind"] for a in state["agents"]]
check("cli agents merged into /state", "cli" in kinds or not cli,
      f"kinds={kinds}")
main_idx = [i for i, k in enumerate(kinds) if k != "cli"]
cli_idx = [i for i, k in enumerate(kinds) if k == "cli"]
check("cli agents sort after hermes agents",
      not main_idx or not cli_idx or min(cli_idx) > max(main_idx),
      f"main={main_idx} cli={cli_idx}")
# existing fields untouched
sample = state["agents"][0] if state["agents"] else {}
check("agent dict keeps core fields",
      all(k in sample for k in ("id", "label", "kind", "status", "tool",
                                "detail", "platform", "model", "topic",
                                "live", "last_tool", "updated_at")),
      str(sorted(sample.keys())[:8]))

# 7. events.jsonl untouched by the scanner
ev = hh / "pixel-office" / "events.jsonl"
before = ev.stat().st_mtime if ev.exists() else 0
m._scan_cli_agents(time.time())
after = ev.stat().st_mtime if ev.exists() else 0
check("scanner writes nothing to events.jsonl", before == after)

# 8. frontend has the drawCli hook and no stray counter
html = (HERE / "web" / "index.html").read_text(encoding="utf-8")
check("frontend defines drawCli", "drawCli" in html, f"{html.count('drawCli')} refs")
check("drawChar delegates cli agents",
      'kind==="cli"' in html or "kind === \"cli\"" in html)
check("no new frame counter added",
      html.count("frame = (performance.now()") == 1)

print("\n" + ("ALL CHECKS PASSED" if ok else "FAILURES ABOVE"))
sys.exit(0 if ok else 1)
