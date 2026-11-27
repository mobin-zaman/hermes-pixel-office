# Brief: make the external-CLI robot avatars MUCH more distinctive

Repo: /home/hermes/work/pixel-office-wt-cli (you are already there — this is the
feat/cli-agents worktree; do NOT touch /home/hermes/.hermes/plugins/pixel-office).
Edit ONLY `web/index.html`. Do not touch `__init__.py`, `sw.js`, or anything else.
Do NOT run a browser or take screenshots — the parent verifies visually.

## Problem
`drawCli()` exists and works, but the user says the robots are "not distinctive
enough". The reason is measurable: at the TV/phone scale the sprite cell `S` is
3 device px, so every cue drawn with 1 cell (corner brackets, a 1-row headband, a
thin visor) is a 3-pixel dot — invisible next to a human sprite. All 7 tools also
share the same 6-wide body + 4x3 box head, so only the colour differs.

## What to change (geometry facts — these are measured, trust them)
- A sprite is drawn with `px(x, y, w, h, col)` where units are GRID CELLS, and the
  8-wide human character occupies `x .. x+8` horizontally and `y .. y+13`
  vertically (`drawChar`). Feet at `y+13`.
- `drawDesk(x,y)` draws a 16-wide desk with its monitor at `x+10,y+4` (6x5) and
  the lit screen at `x+11,y+5` (4x3), painted by `deskScreen(x,y,a)`.
- The placard `label(a,x,y)` starts at `y+18.5`. So there are ~4 free rows below
  the feet and the sprite MAY extend ABOVE `y` (the row pitch is 32 cells, so
  starting at `y-3` is safe when a CLI is in a row by itself — but be careful:
  a row-mate's label could sit there. Keep upward growth to **y-2 max**).
- Row pitch is 32 cells: desk at `seat.y`, next row's desk at `seat.y+32`.
  Do NOT make any CLI block taller than y-2 .. y+17.

## Required design
Rewrite `drawCli(a, fx, fy, seated)` (keep the name and the call site in
`drawChar`) so that each tool has BOTH a different body mass AND a different head
SILHOUETTE of at least 4 rows — the silhouette, not the colour, is what has to be
recognisable at S=3.

Keep the shared robot grammar (this is what makes them read as machines, not
people): no hair, no skin tone, a rigid 1-cell-wide neck gap, square/angular
edges, and a lit chest panel with a 1-cell status LED.

Per tool — body + head, in cells:

| tool | body | head silhouette | extra cue |
|---|---|---|---|
| `codex` | 6 wide, chest panel with `>_` glyph | 6x4 square monitor-head | single wide scanning eye bar that sweeps left↔right with `(frame>>3)%6` |
| `copilot` | 6 wide, narrow | 6x3 wide visor-head, visor 1 row lighter | two 1x2 "wing" ears at the sides of the head |
| `claude` | 5 wide, tapered | 4x5 TALL narrow head, rounded by insetting the top and bottom rows by 1 | 3-cell asterisk antenna above (a plus/cross of 1px blocks, blinking tip) |
| `opencode` | 7 wide, squat | 8x2 WIDE FLAT slab head sitting almost on the shoulders | two 1x1 square eye sockets, 2 cells apart |
| `agy` | 6 wide | 5-row triangular head: 1px apex at y-2, widening 1→3→5 | purple glow band at the head's base |
| `kilo` | 6 wide | 4x3 head PLUS a 5-row cone hat above it (apex above the head) | hat brim 1 row wider than the head |
| `freebuff` | 8 wide with bulky 2-row shoulders | small 4x3 head sunk between the shoulders | bright headband stripe across the head, 1 row |
| fallback | 6 wide | 6x4 box head | plain chest LED |

Rules for all of them:
- Same bob rule as today: `still = idle|done|gone`, `bob = !still && (t%2)` with
  `t = frame>>4`. Same walk legs block. Do not add a new counter or timer.
- `status==="working"` → the chest LED and (where present) the antenna tip blink;
  `idle` → LED dim/off. Use `frame`, never `Date.now()`.
- Seated props: keep it simple — a CLI at a desk may show a 1-cell hand pixel on
  the desk, no book/pointing animation.
- `ctx.globalAlpha` must be restored to 1 on every exit path (a `gone` CLI at
  0.35 alpha is correct; forgetting the reset tints the rest of the scene).
- Nothing may draw outside `x-1 .. x+9` and `y-2 .. y+14`.

## Also change (same file)
1. `deskScreen(x,y,a)` — for `a.kind === "cli"` paint the 4x3 monitor in the
   tool's colour (a dim version) with a 1-2 cell bright mark, so the DESK itself
   identifies the tool from across the room. Keep every existing branch for
   non-CLI agents byte-identical in behaviour.
2. `label(a,x,y)` — for CLI agents, keep the placard at exactly 2 lines max
   (existing `wrap(displayName,17,2)`), but make the tool token bold-looking by
   drawing the status line in the tool colour (it already is) and prepending a
   1-char marker so it survives colourblind viewing: `▣` before the tool name on
   the first placard line. Do not increase the block height.
3. Add `CLI_MARK = {codex:">", copilot:"◇", claude:"✳", opencode:"▤", agy:"▲", kilo:"▲", freebuff:"▮"}`
   ONLY if you use it; do not add unused constants.

## Self-check before reporting
```bash
cd /home/hermes/work/pixel-office-wt-cli
node -e '
const fs=require("fs");const h=fs.readFileSync("web/index.html","utf8");
const m=h.match(/<script>([\s\S]*)<\/script>/);fs.writeFileSync("/tmp/po.js",m[1]);
' && node --check /tmp/po.js && echo JS_OK
grep -c 'px(' web/index.html
/usr/local/lib/hermes-agent/venv/bin/python verify_cli_agents.py | tail -4
```
Also confirm by reading your own code that no `px()` call in `drawCli` uses a
width/height that would push past `x+9` or `y+14`.

Report: diff summary, JS_OK/verify output, and a table of what is visually
different per tool.
