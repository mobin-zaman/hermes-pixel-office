# Brief v3: make the CLI robot avatars unambiguous — fix the concrete defects

Repo: /home/hermes/work/pixel-office-wt-cli — you are in this worktree.
Edit ONLY `web/index.html`. Do not touch `__init__.py`, `sw.js`, `plugin.yaml`.
Do NOT run a browser or take screenshots. The parent renders and judges.

`drawCli()` already has per-tool bodies/heads. It was rendered at 10x and reviewed.
These are the CONFIRMED defects, in priority order. Fix all of them.

## D1 — every head looks DETACHED (highest priority)
The neck is a single 1-cell column of `dark` (#2a2438) against a dark checkerboard
floor, so heads read as floating. In `drawCli`, six of the seven tools show
`px(x+N,y+..,1,1,dark)` between head and shoulders.
FIX: no tool may use a 1-cell dark neck. Every head must meet the shoulders
through a **2-cell-wide collar drawn in `metal`** PLUS at least 1 row where the
head's own colour touches the shoulder colour directly. Concretely: draw
`px(x+3,y+H,2,1,metal)` (a 2-wide collar) where `H` is the head's bottom row,
and make the head's lowest row 2 cell wider than the collar. Visually the head
must be *seated in* the body, never hovering.

## D2 — codex's chest glyph looks like stray pixels
`>_` is drawn as disconnected 1px blocks and reads as a glitch/artefact.
FIX: draw it as a **solid 2-row panel**: a 4x1 `glow` bar at chest height with
one 2x1 notch cut out at the right end, and no isolated single pixels anywhere.
Remove `px(x+6,y+6,1,1,ledCol)` if it collides with that panel; the LED moves to
the head instead (see D4).

## D3 — agy, opencode and the fallback are too similar
All three are "boxy head + two black eyes + wide body". Silhouette alone does not
separate them.
FIX — differentiate by EYE TREATMENT and head geometry, not colour:
- `agy`: triangular head, **NO eyes at all** (a solid gem/wedge with the purple
  glow band). Reads as a crystal, not a face.
- `opencode`: wide slab head with **ONE wide 3x1 eye bar** (not two sockets).
- fallback (`unknown`): square head with **two 1x1 eyes**, and give it a visible
  2-cell antenna so even the fallback is not a copy of agy.
- `kilo`: keep the cone hat but make the brim **7 cells wide** (1 wider than now)
  and the apex 2 cells taller so it reads as a hat, not a crown. Eyes stay two dots.
- `copilot`: the visor currently has no eyes and reads as a blank bar. Give it a
  **3-cell pale visor strip with two dark notches inside it** so it reads as a
  face behind glass.
- `claude`: keep the tall narrow head + asterisk antenna (this one reviewed well),
  just apply D1's collar.
- `freebuff`: keep the wide shoulders + headband (also reviewed well); apply D1.

## D4 — status must be readable from across the room
Give every CLI a **2x2 status block on the head** (not the chest): `#5fce7a` when
`status==="working"` with a `(frame>>2)%2` blink, `#3a3a48` when idle. 2x2 so it
survives the S=3 cell size instead of vanishing like a 1px dot.

## Constraints (unchanged, do not regress)
- Shared robot grammar: no hair, no skin tone, angular edges, lit chest panel.
- `still = idle|done|gone`; `bob = !still && (t%2)` with `t = frame>>4`. No new
  counters, no `Date.now()`.
- `ctx.globalAlpha` restored to 1 on every exit path.
- All drawing inside `x-1 .. x+9`, `y-2 .. y+14`. Row pitch is 32 cells: the
  placard starts at `y+18.5`, so nothing below `y+17`.
- `deskScreen()`, `label()`, `card()` changes from v2 stay as they are.

## Self-check
```bash
cd /home/hermes/work/pixel-office-wt-cli
node -e 'const fs=require("fs");const h=fs.readFileSync("web/index.html","utf8");
fs.writeFileSync("/tmp/po.js",[...h.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)][1][1]);' \
  && node --check /tmp/po.js && echo JS_OK
/usr/local/lib/hermes-agent/venv/bin/python verify_cli_agents.py | tail -3
grep -c '1,1,dark)' web/index.html
```
Report: each defect D1-D4 with the exact line you changed, the self-check output,
and confirm no `1,1,dark)` remains as a neck.
