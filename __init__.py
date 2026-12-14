"""pixel-office plugin — a pixel-art virtual office for Hermes agents.

Every Hermes agent (main sessions AND delegate_task subagents) shows up as
an animated pixel character sitting at a desk in a tiny office, rendered in
your browser at http://127.0.0.1:8113 (port configurable).

Design:

* Hooks are pure observers — they never block, veto, or transform anything.
  Each hook appends one JSON line to ``~/.hermes/pixel-office/events.jsonl``.
  Appends are O(1) and wrapped in try/except, so the agent loop never pays
  more than a few microseconds.

* A daemon HTTP server thread is started lazily on the first event. It
  serves the office page and ``/state``, which folds the event log into a
  current-agents snapshot. Because state is derived from the shared event
  file (not process memory), agents from OTHER Hermes processes (gateway +
  CLI at once, cron sessions) appear in the same office. If the port is
  already bound, another Hermes process is serving — we just keep appending
  events and skip serving.

* The event log is trimmed when it exceeds ~512 KB (keeps the newest half),
  so it never grows unbounded.

Configuration (all optional, config.yaml):

    plugins:
      entries:
        pixel-office:
          port: 8113        # HTTP port for the office page
          enabled: true

Nothing here touches the conversation, the prompt cache, or tool results.
"""

from __future__ import annotations

import glob
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8113
_MAX_LOG_BYTES = 512 * 1024
# An agent with no events for this long is swept from the office.
_STALE_SECONDS = 30 * 60
# Real-time tool-call feed length (newest N tool_start events surfaced in /state).
_RECENT_FEED = 12
# How many recent transcript rows form one agent's live "what is it doing/
# thinking" tail, and how long that tail is cached (state.db is 700MB+; the
# index makes a per-agent query ~25ms, the TTL keeps several open tabs from
# re-querying the same session on every poll).
_LIVE_ROWS = 8
_LIVE_TTL = 1.0

_lock = threading.Lock()
_server_started = False
_port: int = DEFAULT_PORT
# Approval hooks don't carry session_id (only a gateway session_key), so we
# attribute them to the most recent session that fired a tool in this
# process — approvals always happen inside a tool dispatch.
_last_session_id: str = ""

# External coding-agent CLIs rendered as office characters. The scanner is
# cached because /state polls at ~1.5 s and walking all of /proc is wasted work
# at that rate. _cli_prev is pid -> (ticks, monotonic) for CPU deltas;
# _cli_work is pid -> monotonic of the last time it looked busy (5 s grace so
# the working/idle badge never flickers between polls).
_cli_prev: Dict[int, tuple] = {}
_cli_work: Dict[int, float] = {}
_cli_cache: tuple = (0.0, [])
_cli_lock = threading.Lock()
# (tool, cwd) -> (ts, model, blocked) for the on-disk model readers below.
# 30 s TTL: /state polls every 1.5 s and one of these stores is a 190 MB sqlite.
_cli_model_cache: Dict[tuple, tuple] = {}
_CLI_MODEL_TTL = 30.0

# Docker Hermes containers surfaced as office characters (model-only view).
_DOCKER_HERMES = ("arafat-hermes", "nirjhor-hermes", "experimental-hermes")
_docker_hermes_cache: tuple = (0.0, [])
_docker_hermes_lock = threading.Lock()
_DOCKER_HERMES_TTL = 15.0


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _office_dir() -> Path:
    d = get_hermes_home() / "pixel-office"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _events_path() -> Path:
    return _office_dir() / "events.jsonl"


# ---------------------------------------------------------------------------
# Event publishing (hook side — must be cheap and never raise)
# ---------------------------------------------------------------------------

def _publish(event: Dict[str, Any]) -> None:
    try:
        event.setdefault("ts", time.time())
        event.setdefault("pid", os.getpid())
        line = json.dumps(event, ensure_ascii=False, default=str)
        path = _events_path()
        with _lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            _maybe_trim(path)
        _ensure_server()
    except Exception as exc:  # observers must never break the loop — but say so
        logger.warning("pixel-office: failed to record event (%s: %s)",
                       type(exc).__name__, exc)


def _maybe_trim(path: Path) -> None:
    try:
        if path.stat().st_size <= _MAX_LOG_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        keep = lines[len(lines) // 2:]
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception:
        logger.debug("pixel-office trim failed", exc_info=True)


# ---------------------------------------------------------------------------
# State folding (server side)
# ---------------------------------------------------------------------------

def _read_events() -> List[Dict[str, Any]]:
    path = _events_path()
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        logger.debug("pixel-office read failed", exc_info=True)
    return out


def _agent_key(ev: Dict[str, Any]) -> Optional[str]:
    sid = ev.get("session_id") or ev.get("child_session_id")
    if sid:
        return str(sid)
    # Fall back to pid so events without a session id still get a character.
    pid = ev.get("pid")
    return f"pid-{pid}" if pid else None


# Model label for a session, read from state.db (best-effort, cached).
# sessions.model holds the *routed* alias (e.g. "auto/best-reasoning") which
# may not match the model actually answering; session_model_usage holds the
# real per-call models. We show both when they differ.
_model_cache: Dict[str, Any] = {}
_MODEL_TTL = 10.0


def _model_for(sid: str) -> str:
    """Best-effort short model label, TTL-cached so a mid-session model
    switch lands within a few polls without re-querying every fold."""
    now = time.time()
    hit = _model_cache.get(sid)
    if hit and now - hit[0] < _MODEL_TTL:
        return hit[1]
    label = ""
    try:
        con = _db()
        row = con.execute(
            "SELECT model FROM sessions WHERE id = ?", (sid,)
        ).fetchone()
        routed = (row[0] if row else "") or ""
        if routed:
            label = routed
        if "auto/" in routed:
            used = [
                r[0]
                for r in con.execute(
                    "SELECT model FROM session_model_usage "
                    "WHERE session_id = ? AND model NOT LIKE 'auto/%' "
                    "ORDER BY (input_tokens + output_tokens) DESC LIMIT 1",
                    (sid,),
                )
            ]
            if used:
                label = f"{routed}→{used[0]}"
    except Exception:
        label = ""
    # Cache misses too: a pid-<n> key has no sessions row, and caching only
    # hits made it re-query on every event of every fold.
    _model_cache[sid] = (now, label)
    return label


def _host_allowed(host: str) -> bool:
    """Reject requests whose Host header isn't ours.

    The office serves the agent's own transcripts (reasoning, tool output) on
    127.0.0.1. Without this, any web page the user visits could DNS-rebind
    to 127.0.0.1:8113 and read /state. Browsers treat a rebound request as
    same-origin, so only a Host check stops it.
    """
    h = (host or "").strip().lower()
    if not h:
        return True  # HTTP/1.0 client with no Host header
    if h.startswith("["):                       # [::1]:8113
        h = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:                     # host:port
        h = h.split(":", 1)[0]
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    return (
        h == socket.gethostname()
        or h.endswith((".ts.net", ".local", ".lan", ".home.arpa"))
    )


def _short(text: Any, n: int = 60) -> str:
    s = str(text or "").strip().replace("\n", " ")
    return s[: n - 1] + "…" if len(s) > n else s


def _tail(text: Any, n: int = 60) -> str:
    """Last *n* chars, flattened — for text where the newest end is the
    interesting part (a reasoning block that grew as the turn ran)."""
    s = str(text or "").strip().replace("\n", " ")
    return ("…" + s[-n:]) if len(s) > n else s


# One read-only state.db connection per serving thread, reused across folds.
# A fresh sqlite3.connect() on this DB costs ~1.1 ms (1.3 GB file + WAL
# metadata); the fold used to open one PER EVENT (hundreds), which is what
# made /state take ~400 ms and get slower as events.jsonl grew.
_db_local = threading.local()


def _db() -> sqlite3.Connection:
    """Thread-local read-only state.db handle (open once, reuse)."""
    con = getattr(_db_local, "con", None)
    if con is None:
        con = sqlite3.connect(
            f"file:{get_hermes_home()}/state.db?mode=ro", uri=True, timeout=2
        )
        _db_local.con = con
    return con


# Human-meaningful identifier for a session, read from the canonical
# state.db (best-effort, cached in-process). The office folds state every
# ~1.5 s, but a session's title/platform rarely change, so cache keyed by id.
_meta_cache: Dict[str, Any] = {}


def _session_meta(sid: str) -> Optional[Dict[str, Any]]:
    """Best-effort {source, title, title_source} for a session, cached. Misses
    re-query next poll so a title deriving right after first-seen is caught."""
    if sid in _meta_cache:
        return _meta_cache[sid]
    meta: Optional[Dict[str, Any]] = None
    try:
        row = _db().execute(
            "SELECT source, title, title_source FROM sessions WHERE id = ?",
            (sid,),
        ).fetchone()
        if row:
            meta = {
                "source": row[0] or "",
                "title": row[1] or "",
                "title_source": row[2] or "",
            }
    except Exception:
        meta = None
    if meta:  # only cache real rows; misses re-query next poll
        _meta_cache[sid] = meta
    return meta


def _main_label(ev: Dict[str, Any], key: str) -> str:
    """Human label for a main agent: the session's own title, falling back to
    platform+id. Subagents keep their goal label (see _short(child_goal))."""
    meta = _session_meta(key) or {}
    title = (meta.get("title") or "").strip()
    if title:
        return title
    plat = ev.get("platform") or meta.get("source") or ""
    prefix = (plat or "hermes").lower()
    return f"{prefix} {key[-6:]}"


def _main_topic(key: str) -> str:
    """LLM-derived session topic ('what am I working on'), '' until derived."""
    meta = _session_meta(key) or {}
    if meta.get("title_source") == "llm" and meta.get("title"):
        return _short(meta["title"], 30)
    return ""


_live_cache: Dict[str, Any] = {}


def _live_for(sid: str) -> Dict[str, Any]:
    """Live transcript tail for one session: what it is thinking, saying, and
    the last few tool steps — read straight from state.db.

    state.db is written per message (reasoning included) as the turn runs, so
    this IS the real-time signal: no plugin stream hook, no reasoning-delta
    opt-in, and it works for sessions in every other Hermes process, subagents
    included. Best-effort: any failure yields an empty tail, never an error.
    """
    now = time.time()
    hit = _live_cache.get(sid)
    if hit and now - hit[0] < _LIVE_TTL:
        return hit[1]
    out: Dict[str, Any] = {
        "think": "", "say": "", "steps": [], "last_ts": 0.0, "result": "",
        "think_ts": 0.0, "result_tool": "", "result_ts": 0.0,
    }
    steps: List[Dict[str, Any]] = []
    try:
        # reasoning/content tails (negative substr) so the newest thought
        # and the newest tool OUTPUT are what we show, not a middle chunk.
        rows = _db().execute(
            "SELECT role, tool_name, substr(content,1,700), "
            "substr(coalesce(nullif(reasoning_content,''), reasoning, ''),-1200), "
            "substr(coalesce(content,''),-700), "
            "timestamp FROM messages WHERE session_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (sid, _LIVE_ROWS),
        ).fetchall()
    except Exception:
        return out
    # Best-effort contract: a malformed row must not raise through build_state
    # (which would 500 /state and blank the office).
    try:
        for role, tool, content, reasoning, tail, ts in rows:  # newest first
            ts = float(ts or 0)
            out["last_ts"] = max(out["last_ts"], ts)
            body = str(content or "").strip()
            # A user row ends the turn: any reasoning BELOW it belongs to an
            # older turn, so it must not be shown as the current thought.
            if role == "user":
                break
            think = _tail(reasoning, 900)
            if think and not out["think"]:
                out["think"] = think
                out["think_ts"] = ts
                steps.append({"t": "think", "p": _tail(reasoning, 260), "ts": ts})
            if role == "tool":
                if not out["result"]:
                    out["result"] = _tail(tail, 600)
                    out["result_tool"] = str(tool or "tool")
                    out["result_ts"] = ts
                steps.append({
                    "t": "tool", "n": str(tool or "tool"),
                    "p": _short(body.splitlines()[0] if body else "", 150), "ts": ts,
                })
            elif role == "assistant" and body:
                if not out["say"]:
                    out["say"] = _short(body, 700)
                steps.append({"t": "say", "p": _short(body, 260), "ts": ts})
    except Exception:
        logger.debug("pixel-office: live row parse failed for %s", sid, exc_info=True)
    out["steps"] = steps[:6]
    _live_cache[sid] = (now, out)
    if len(_live_cache) > 200:  # ponytail: blunt cap; a long-lived server only
        _live_cache.clear()     # ever needs the handful of live sessions.
    return out


# Tool table for external coding-agent CLIs. Matching is on argv[0]'s basename
# (or argv[1] for node/bun wrappers) — never a bare substring of the whole
# argv, which is what made the VS Code copilot extension look like an agent.
_CLI_BLACKLIST = {
    "grep", "rg", "vim", "nvim", "cat", "less", "more", "tail", "head", "git",
    "ssh", "bash", "sh", "zsh", "tmux", "python", "python3", "docker", "node",
    "bun",
}
_CLI_EXCLUDE = ("copilot-sdk", "copilot-runtime", "prebuilds/", "/extensions/",
                "code-server")
_OPENCODE_RE = re.compile(r"^\.?opencode(\.exe)?$")


def _cli_tool(argv: List[str]) -> str:
    """Return the tool name for an argv, or '' if it is not a known CLI."""
    if not argv:
        return ""
    b0 = os.path.basename(argv[0])
    b1 = argv[1] if len(argv) > 1 else ""
    if b0 in _CLI_BLACKLIST and b0 not in ("node", "bun"):
        return ""
    if b0 == "freebuff":
        return "freebuff"
    if b0 == "agy":
        return "agy"
    if _OPENCODE_RE.match(b0):
        return "opencode"
    if b0 in ("kilo", "kilocode"):
        return "kilo"
    if b0 == "codex":
        return "codex"
    if b0 in ("node", "bun"):
        if b1.endswith("/codex") or b1.endswith("/codex.js"):
            return "codex"
    if b0 == "copilot":
        return "copilot"
    if b0 == "gh" and len(argv) >= 3 and argv[1] == "copilot":
        return "copilot"
    if b0 == "node" and "@github/copilot/" in b1:
        return "copilot"
    if b0 == "claude":
        return "claude"
    if b0 == "node" and (
        b1.endswith("/claude") or "@anthropic-ai/claude-code/" in b1
    ):
        return "claude"
    return ""


def _sample_text(path: str, head: int = 131072, tail: int = 262144) -> str:
    """Head + tail of a (possibly large) text file, so a model id near the
    top and the newest lines at the bottom are both visible without reading
    a multi-MB transcript whole."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size <= head + tail:
                raw = fh.read()
            else:
                first = fh.read(head)
                fh.seek(size - tail)
                raw = first + b"\n" + fh.read()
        return raw.decode("utf-8", "replace")
    except Exception:
        return ""


def _cli_model_info(tool: str, cwd: str) -> tuple:
    """Best-effort (model, blocked) for a CLI's own on-disk store.

    Never raises. Cached per (tool, cwd) for 30 s because these are disk reads
    (opencode.db is ~190 MB). ``blocked`` is True when the store reports quota
    exhaustion (agy RESOURCE_EXHAUSTED).
    """
    key = (tool, cwd)
    now = time.time()
    hit = _cli_model_cache.get(key)
    if hit and now - hit[0] < _CLI_MODEL_TTL:
        return hit[1], hit[2]
    model = ""
    blocked = False
    try:
        if tool == "codex":
            cfg = Path.home() / ".codex" / "config.toml"
            if cfg.exists():
                m = re.search(
                    r'(?m)^model\s*=\s*"([^"]+)"',
                    cfg.read_text(encoding="utf-8", errors="replace"),
                )
                if m:
                    model = m.group(1)
            if not model:
                files = glob.glob(str(
                    Path.home() / ".codex" / "sessions" / "*" / "*" / "*"
                    / "*.jsonl"))
                if files:
                    txt = _sample_text(max(files, key=os.path.getmtime))
                    for m in reversed(list(re.finditer(
                            r'"model"\s*:\s*"([^"]+)"', txt))):
                        val = m.group(1)
                        if val and not val.startswith("<"):
                            model = val
                            break
        elif tool == "opencode":
            db = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
            if db.exists():
                con = sqlite3.connect(
                    f"file:{db}?mode=ro", uri=True, timeout=2)
                try:
                    row = con.execute(
                        "select data from message where session_id="
                        "(select id from session where directory=? "
                        "order by rowid desc limit 1) "
                        "order by time_created desc limit 1", (cwd,)).fetchone()
                    if not row:
                        row = con.execute(
                            "select data from message "
                            "order by time_created desc limit 1").fetchone()
                finally:
                    con.close()
                if row and row[0]:
                    data = json.loads(row[0])
                    prov = str(data.get("providerID") or "")
                    mdl = str(data.get("modelID") or data.get("model") or "")
                    if mdl:
                        model = f"{prov}/{mdl}" if prov else mdl
        elif tool == "copilot":
            db = Path.home() / ".copilot" / "session-store.db"
            if db.exists():
                con = sqlite3.connect(
                    f"file:{db}?mode=ro", uri=True, timeout=2)
                try:
                    row = con.execute(
                        "select a.model from assistant_usage_events a "
                        "join sessions s on s.id=a.session_id "
                        "where s.cwd=? order by a.created_at desc limit 1",
                        (cwd,)).fetchone()
                    if not row:
                        row = con.execute(
                            "select model from assistant_usage_events "
                            "order by created_at desc limit 1").fetchone()
                finally:
                    con.close()
                if row and row[0]:
                    model = str(row[0])
        elif tool == "claude":
            slug = cwd.replace("/", "-")
            d = Path.home() / ".claude" / "projects" / slug
            files = glob.glob(str(d / "*.jsonl"))
            if files:
                txt = _sample_text(max(files, key=os.path.getmtime))
                for m in re.finditer(r'"model"\s*:\s*"([^"]+)"', txt):
                    val = m.group(1)
                    if val and not val.startswith("<"):
                        model = val
                        break
        elif tool == "agy":
            d = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
            files = glob.glob(str(d / "*.db"))
            if files:
                db = max(files, key=os.path.getmtime)
                con = sqlite3.connect(
                    f"file:{db}?mode=ro", uri=True, timeout=2)
                try:
                    blobs = []
                    for table in ("gen_metadata", "executor_metadata"):
                        try:
                            for (data,) in con.execute(
                                    f"select data from {table}"):
                                s = (data.decode("utf-8", "replace")
                                     if isinstance(data, (bytes, bytearray))
                                     else str(data or ""))
                                blobs.append((table, s))
                        except Exception:
                            continue
                finally:
                    con.close()
                if any("RESOURCE_EXHAUSTED" in s for _, s in blobs):
                    blocked = True
                # The active model sits in the settings header after the
                # catalog of tiered options; the last candidate in the head of
                # gen_metadata is the selected one.
                pat = re.compile(
                    r'(?:gemini|claude|gpt|deepseek|qwen)[\w./:\-]{2,}')
                for table in ("gen_metadata", "executor_metadata"):
                    cands = [m.group(0)
                             for t, s in blobs if t == table
                             for m in pat.finditer(s[:8192])]
                    if cands:
                        model = cands[-1]
                        break
        elif tool == "kilo":
            for name in ("kilo.jsonc", "kilo.json"):
                p = Path.home() / ".config" / "kilo" / name
                if p.exists():
                    m = re.search(
                        r'"model"\s*:\s*"([^"]+)"',
                        p.read_text(encoding="utf-8", errors="replace"),
                    )
                    if m:
                        model = m.group(1)
                        break
        elif tool == "freebuff":
            repo = os.path.basename(cwd.rstrip("/")) or cwd
            d = Path.home() / ".config" / "manicode" / "projects" / repo / "chats"
            files = glob.glob(str(d / "*" / "log.jsonl"))
            if files:
                txt = _sample_text(max(files, key=os.path.getmtime))
                # The readable id rides on "Start agent <name> step <N>" lines as
                # data.model, e.g. z-ai/glm-5.3-flash. Opaque catalog ids
                # (m-…), the fbm1 token and SDK template names are not models.
                for line in reversed(txt.splitlines()):
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    data = rec.get("data") if isinstance(rec, dict) else None
                    if not isinstance(data, dict):
                        continue
                    val = data.get("model")
                    if not isinstance(val, str):
                        continue
                    val = val.strip()
                    if not val or len(val) > 34:
                        continue
                    if val.lower().startswith(("m-", "fbm1")):
                        continue
                    if val in {"base3-free-catalog"}:
                        continue
                    if "/" not in val and not re.match(
                            r"^[a-z0-9][a-z0-9._-]{2,}$", val):
                        continue
                    model = val
                    break
    except Exception:
        model = ""
        blocked = False
    model = (model or "").strip()[:34]
    _cli_model_cache[key] = (now, model, blocked)
    return model, blocked


def _cli_model(tool: str, cwd: str) -> str:
    """Model id for a CLI from its own store, '' on any failure."""
    try:
        return _cli_model_info(tool, cwd)[0]
    except Exception:
        return ""


def _proc_stat(pid: int) -> Dict[str, Any]:
    """Parse the fields we need from /proc/<pid>/stat (tail after last ')')."""
    with open(f"/proc/{pid}/stat", "rb") as fh:
        raw = fh.read().decode("utf-8", "replace")
    tail = raw[raw.rfind(")") + 2:].split()
    return {
        "state": tail[0],
        "ppid": int(tail[1]),
        "ticks": int(tail[11]) + int(tail[12]),
        "starttime": int(tail[19]),
    }


def _dur_str(secs: float) -> str:
    secs = int(max(0, secs))
    d, secs = divmod(secs, 86400)
    h, secs = divmod(secs, 3600)
    m, s = divmod(secs, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def _docker_hermes_info(container: str) -> Dict[str, Any]:
    """Read-only: model + active instance count from dockerized Hermes. No writes."""
    info = {"model": "", "active": False, "last_ts": 0.0, "active_count": 0, "sessions": []}
    try:
        py = (
            "import json,sqlite3,re,glob,os,time\n"
            "now=time.time(); cutoff=now-300\n"
            "m=''\n"
            "try:\n"
            " t=open('/opt/data/config.yaml',encoding='utf-8',errors='replace').read()\n"
            " bm=re.search(r'(?m)^model:\\s*\\n(?:[ \\t].*\\n)*?[ \\t]+default:\\s*([^\\n#]+)',t)\n"
            " if bm: m=bm.group(1).strip().strip(\'\"\')\n"
            " if not m:\n"
            "  bm=re.search(r'(?m)^\\s*default:\\s*([^\\n#]+)',t); m=bm.group(1).strip().strip(\'\"\') if bm else ''\n"
            "except Exception:\n pass\n"
            "ts=0; active_n=0; sess=[]\n"
            "try:\n"
            " con=sqlite3.connect('file:/opt/data/state.db?mode=ro',uri=True,timeout=2)\n"
            " r=con.execute('select max(timestamp) from messages').fetchone()\n"
            " ts=float((r[0] if r else 0) or 0)\n"
            " r2=con.execute('select session_id, max(timestamp) from messages where timestamp>=? group by session_id order by 2 desc limit 6',(cutoff,)).fetchall()\n"
            " sess=[{'sid':str(x[0]),'ts':float(x[1] or 0)} for x in r2]\n"
            " active_n=len(sess)\n"
            " con.close()\n"
            "except Exception:\n"
            " pass\n"
            "if not ts:\n"
            " try:\n"
            "  cands=glob.glob('/opt/data/state/sessions/*.json')+['/opt/data/state.db']\n"
            "  ts=max((os.path.getmtime(p) for p in cands if os.path.exists(p)), default=0)\n"
            " except Exception:\n"
            "  pass\n"
            "if ts>=cutoff and active_n<=0: active_n=1\n"
            "print(json.dumps({'model':m,'last_ts':ts,'active_count':active_n,'sessions':sess}))\n"
        )
        r = subprocess.run(
            ["docker", "exec", container, "python3", "-c", py],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and (r.stdout or "").strip():
            line = (r.stdout or "").strip().splitlines()[-1]
            data = json.loads(line)
            info["model"] = str(data.get("model") or "")[:60]
            ts = float(data.get("last_ts") or 0)
            info["last_ts"] = ts
            info["active_count"] = max(0, int(data.get("active_count") or 0))
            sess = data.get("sessions")
            if isinstance(sess, list):
                info["sessions"] = [s for s in sess if isinstance(s, dict) and s.get("sid")][:6]
            info["active"] = info["active_count"] > 0 or (ts > 0 and (time.time() - ts) < 300)
        if not info["model"]:
            r2 = subprocess.run(
                ["docker", "exec", container, "sh", "-lc",
                 "awk '/^model:/{f=1} f&&/default:/{gsub(/^[ \t]+default:[ \t]*/,\"\"); gsub(/[\"\047]/,\"\"); print; exit}' /opt/data/config.yaml"],
                capture_output=True, text=True, timeout=8,
            )
            m = (r2.stdout or "").strip().splitlines()[-1].strip() if r2.returncode == 0 and r2.stdout else ""
            if m:
                info["model"] = m[:60]
    except Exception:
        pass
    return info


def _scan_docker_hermes(now: float) -> List[Dict[str, Any]]:
    """Surface selected Docker Hermes containers as distinct model-only agents."""
    global _docker_hermes_cache
    try:
        with _docker_hermes_lock:
            ts, cached = _docker_hermes_cache
            if now - ts < _DOCKER_HERMES_TTL:
                return cached
            out: List[Dict[str, Any]] = []
            try:
                ps = subprocess.run(
                    ["docker", "inspect", "-f", "{{.State.Running}}", *_DOCKER_HERMES],
                    capture_output=True, text=True, timeout=8,
                )
            except Exception:
                _docker_hermes_cache = (now, [])
                return []
            rows = (ps.stdout or "").splitlines()
            for i, name in enumerate(_DOCKER_HERMES):
                running = i < len(rows) and rows[i].strip().lower() == "true"
                if not running:
                    continue
                info = _docker_hermes_info(name)
                label = name.replace("-hermes", "")  # arafat / nirjhor / experimental
                active = bool(info.get("active"))
                last_ts = float(info.get("last_ts") or 0)
                # ponytail: idle long enough -> disappear (user asked; 20m = "significant")
                if not active and (not last_ts or (time.time() - last_ts) > 20 * 60):
                    continue
                count = max(1, int(info.get("active_count") or 1)) if active else 0
                entry = {
                    "id": f"docker:{name}",
                    "label": label,
                    "kind": "hermes",
                    "status": "working" if active else "idle",
                    "tool": "",
                    "activity": "typing" if active else "",
                    "detail": name,
                    "platform": "docker",
                    "model": info.get("model") or "?",
                    "topic": f"{count} active instance{'s' if count != 1 else ''}" if active else "idle",
                    "live": {
                        "think": "", "say": "", "steps": [], "last_ts": last_ts,
                        "result": "", "think_ts": 0.0, "result_tool": "", "result_ts": 0.0,
                    },
                    "last_tool": {"tool": "", "detail": "", "ts": 0.0},
                    "first_seen": now,
                    "updated_at": last_ts or now,
                    "instance_count": count,
                }
                # One desk PER active session, like the host Hermes agents, instead
                # of one avatar claiming "N instances" (user asked 2026-12-15).
                sessions = info.get("sessions") or []
                if active and sessions:
                    for n, s in enumerate(sessions, 1):
                        sid = str(s.get("sid") or "")
                        e = dict(entry)
                        e["id"] = f"docker:{name}:{sid}"
                        e["label"] = f"{label} {n}" if len(sessions) > 1 else label
                        e["topic"] = f"session {sid[-6:]}"
                        e["instance_count"] = 1
                        e["updated_at"] = float(s.get("ts") or 0) or entry["updated_at"]
                        out.append(e)
                else:
                    out.append(entry)
            _docker_hermes_cache = (now, out)
            return out
    except Exception:
        return []


def _scan_cli_agents(now: float) -> List[Dict[str, Any]]:
    """Scan /proc for external coding-agent CLIs, cached for 1 s.

    Never raises: /state must keep serving even if /proc is unreadable mid-scan.
    """
    global _cli_cache
    try:
        with _cli_lock:
            ts, cached = _cli_cache
            if now - ts < 1.0:
                return cached
            mono = time.monotonic()
            try:
                with open("/proc/uptime", "r", encoding="utf-8") as fh:
                    uptime = float(fh.read().split()[0])
            except (OSError, ValueError):
                uptime = 0.0
            clk = os.sysconf("SC_CLK_TCK")
            me = os.getpid()
            pids = set()
            # Pass 1: cmdline only (cheap). Collect candidate pids per tool.
            matched: Dict[int, str] = {}
            for name in os.listdir("/proc"):
                if not name.isdigit():
                    continue
                pid = int(name)
                pids.add(pid)
                if pid == me:
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as fh:
                        raw = fh.read()
                    argv = [p.decode("utf-8", "replace") for p in raw.split(b"\0")]
                    if argv and argv[-1] == "":
                        argv.pop()
                    if not argv:
                        continue
                    if any("--type=" in a or "crashpad" in a for a in argv):
                        continue
                    # The extension/helper exclusion is a check on the
                    # EXECUTABLE path (argv[0], or argv[1] for a node wrapper),
                    # never on the user's arguments — `codex -C /srv/extensions/api`
                    # is a real agent working in a directory that happens to be
                    # named like one.
                    if any(x in a for a in argv[:2] for x in _CLI_EXCLUDE):
                        continue
                    tool = _cli_tool(argv)
                    if tool:
                        matched[pid] = tool
                except (OSError, ValueError):
                    continue
            # Pass 2: stat (ppid/ticks/starttime) + cwd for matches only.
            candidates: List[Dict[str, Any]] = []
            for pid, tool in matched.items():
                try:
                    st = _proc_stat(pid)
                    if st["ppid"] in matched and matched[st["ppid"]] == tool:
                        continue  # wrapper + runtime = one character
                    cwd = os.readlink(f"/proc/{pid}/cwd")
                except (OSError, ValueError, IndexError):
                    continue
                age = max(0.0, uptime - st["starttime"] / clk)
                prev = _cli_prev.get(pid)
                if prev is not None and mono > prev[1]:
                    cpu = (st["ticks"] - prev[0]) / clk / (mono - prev[1]) * 100
                else:
                    cpu = 0.0
                _cli_prev[pid] = (st["ticks"], mono)
                busy = cpu >= 2 or st["state"] == "R"
                if busy:
                    _cli_work[pid] = mono
                elif mono - _cli_work.get(pid, -1e9) <= 5:
                    busy = True
                status = "working" if busy else "idle"
                model, blocked = _cli_model_info(tool, cwd)
                last_work = _cli_work.get(pid)
                idle_s = int(max(0.0, mono - last_work)) if last_work is not None \
                    else int(age)
                if blocked:
                    state_detail = "blocked"
                elif idle_s >= 900:
                    state_detail = "stale"
                else:
                    state_detail = status
                detail = f"{cwd} (pid {pid}, up {_dur_str(age)})"
                if model:
                    detail += f", {model}"
                start_wall = now - age
                candidates.append({
                    "id": f"cli:{tool}:{pid}:{st['starttime']}",
                    "label": _short(
                        f"{tool} · {os.path.basename(cwd) or cwd}", 26),
                    "kind": "cli",
                    "tool_of": tool,
                    "status": status,
                    "state_detail": state_detail,
                    "idle_s": idle_s,
                    "tool": "",
                    "activity": tool,
                    "detail": detail,
                    "platform": "",
                    "model": model,
                    "topic": "",
                    "live": {
                        "think": "", "say": "", "steps": [], "last_ts": 0.0,
                        "result": "", "think_ts": 0.0, "result_tool": "",
                        "result_ts": 0.0,
                    },
                    "last_tool": {"tool": "", "detail": "", "ts": 0.0},
                    "first_seen": start_wall,
                    "updated_at": now,
                    "_age": age,
                    "_cwd": cwd,
                })
            # Prune state for pids that vanished.
            for pid in list(_cli_prev):
                if pid not in pids:
                    _cli_prev.pop(pid, None)
                    _cli_work.pop(pid, None)
            # One repo = one character: keep the longest-running pid.
            best: Dict[tuple, Dict[str, Any]] = {}
            for a in candidates:
                key = (a["tool_of"], a["_cwd"])
                cur = best.get(key)
                if cur is None or a["_age"] > cur["_age"]:
                    best[key] = a
            out = []
            for a in best.values():
                a.pop("_age", None)
                a.pop("_cwd", None)
                out.append(a)
            _cli_cache = (now, out)
            return out
    except Exception:
        return []


def build_state() -> Dict[str, Any]:
    """Fold the event log into {agents: [...], recent: [...]} for the frontend."""
    agents: Dict[str, Dict[str, Any]] = {}
    # Live tool-call feed: newest-first, newest appended as events are walked.
    recent: List[Dict[str, Any]] = []
    # key → the tick entry for that agent's in-flight call, so tool_end can
    # stamp the outcome (ok/error + duration) onto the same tick.
    inflight: Dict[str, Dict[str, Any]] = {}
    now = time.time()

    def ensure(key: str, ev: Dict[str, Any]) -> Dict[str, Any]:
        a = agents.get(key)
        if a is None:
            a = {
                "id": key,
                "label": f"agent {key[-6:]}",
                "kind": "main",
                "status": "idle",
                "tool": "",
                "activity": "",
                "detail": "",
                "platform": ev.get("platform") or "",
                "model": "",
                "topic": "",
                "live": {},
                "last_tool": {"tool": "", "detail": "", "ts": 0.0},
                "first_seen": ev.get("ts", now),
                "updated_at": ev.get("ts", now),
            }
            agents[key] = a
        a["updated_at"] = ev.get("ts", a["updated_at"])
        if not a.get("model"):
            a["model"] = _model_for(key)
        return a

    for ev in _read_events():
        kind = ev.get("event")
        key = _agent_key(ev)
        if not key:
            continue

        if kind == "session_start":
            a = ensure(key, ev)
            a["status"] = "idle"
            plat = ev.get("platform") or ""
            a["label"] = _main_label(ev, key)
            a["detail"] = "session started"
        elif kind == "tool_start":
            # Single tool_start branch: re-derive async labels AND set live
            # status/tool from the call, then feed the real-time tick.
            a = ensure(key, ev)
            if a.get("kind") == "main":
                a["label"] = _main_label(ev, key)
                a["topic"] = _main_topic(key)
            tool = str(ev.get("tool_name") or "")
            a["status"] = "working"
            a["tool"] = tool
            a["activity"] = str(ev.get("activity") or "working")
            a["detail"] = _short(ev.get("preview"), 400)
            # Remember the last call even after tool_end clears a["tool"], so the
            # spotlight can still say what the agent last ran.
            a["last_tool"] = {
                "tool": tool,
                "detail": a["detail"],
                "ts": float(ev.get("ts", now)),
            }
            entry = {
                "id": key,
                "label": a.get("label") or _main_label(ev, key),
                "tool": tool,
                "activity": a["activity"],
                "preview": a["detail"],
                "ts": ev.get("ts", now),
            }
            recent.append(entry)
            inflight[key] = entry
        elif kind == "session_end":
            if key in agents:
                agents[key]["status"] = "gone"
                agents[key]["updated_at"] = ev.get("ts", now)
        elif kind == "subagent_start":
            child = ev.get("child_session_id")
            if child:
                ck = str(child)
                ev2 = dict(ev)
                ev2["session_id"] = ck
                a = ensure(ck, ev2)
                a["kind"] = "subagent"
                a["label"] = _short(ev.get("child_goal"), 26) or f"sub {ck[-6:]}"
                a["status"] = "working"
                a["detail"] = _short(ev.get("child_goal"))
                a["parent"] = str(ev.get("parent_session_id") or "")
        elif kind == "subagent_stop":
            child = ev.get("child_session_id")
            if child and str(child) in agents:
                agents[str(child)]["status"] = "done"
                agents[str(child)]["updated_at"] = ev.get("ts", now)
        elif kind == "tool_end":
            a = ensure(key, ev)
            a["status"] = "thinking"
            a["tool"] = ""
            ok = ev.get("status") != "error"
            e = inflight.pop(key, None)
            if e is not None:  # stamp the outcome onto its tick
                e["status"] = "ok" if ok else "error"
                e["dur"] = ev.get("duration_ms")
            if not ok:
                a["detail"] = f"⚠ {_short(ev.get('error_message'), 40)}"
            else:
                a["detail"] = ""
        elif kind == "approval_request":
            a = ensure(key, ev)
            a["status"] = "waiting"
            a["tool"] = ""
            a["detail"] = _short(ev.get("command"), 400) or "needs approval"
        elif kind == "approval_response":
            a = ensure(key, ev)
            choice = str(ev.get("choice") or "")
            if choice in ("deny", "timeout"):
                a["status"] = "thinking"
                a["detail"] = f"approval: {choice}"
            else:
                a["status"] = "working"
                a["detail"] = ""

    # Sweep stale + long-gone agents.
    visible = []
    for a in agents.values():
        age = now - float(a.get("updated_at") or 0)
        if a["status"] == "gone" and age > 20:
            continue
        if a["status"] == "done" and age > 120:
            continue
        if age > _STALE_SECONDS:
            continue
        # Agents quiet for a bit are "idle", not eternally "thinking".
        if a["status"] in ("working", "thinking") and age > 300:
            a["status"] = "idle"
            # A tool that never got a tool_end (killed process, lost event)
            # would otherwise keep claiming the agent is running it.
            a["tool"] = ""
            a["detail"] = ""
            a["activity"] = ""
        # ponytail: topic re-derive on every fold; O(agents) DB lookups per
        # ~1.5s poll, fine at dashboard scale — per-agent cache absorbs it.
        if a.get("kind") == "main":
            a["model"] = _model_for(a["id"]) or a.get("model") or ""
            a["topic"] = _main_topic(a["id"])
        a["live"] = _live_for(a["id"])
        visible.append(a)

    visible.extend(_scan_cli_agents(now))
    visible.extend(_scan_docker_hermes(now))
    visible.sort(key=lambda a: (0 if a["kind"] == "main" else 1 if a["kind"] == "hermes" else 2,
                                a.get("first_seen", 0)))
    # Newest-first, capped; trim previews late so the tick doesn't carry
    # bytes from a brief live preview that was later truncated.
    if recent:
        recent.reverse()
        recent = recent[:_RECENT_FEED]
    return {"agents": visible, "recent": recent, "ts": now}


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

def _resolve_port() -> int:
    try:
        from hermes_cli.config import cfg_get, load_config

        p = cfg_get(load_config(), "plugins", "entries", "pixel-office", "port")
        if p:
            return int(p)
    except Exception:
        pass
    return DEFAULT_PORT


def _ensure_server() -> None:
    global _server_started
    if _server_started:
        return
    with _lock:
        if _server_started:
            return
        _server_started = True
    t = threading.Thread(target=_serve, name="pixel-office-http", daemon=True)
    t.start()


def _serve() -> None:
    global _port
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    _port = _resolve_port()
    html_path = Path(__file__).resolve().parent / "web" / "index.html"
    web_dir = html_path.parent

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # silence stdout
            pass

        def do_GET(self) -> None:
            try:
                # Only serve requests addressed to us — blocks DNS rebinding
                # (a web page rebinding to 127.0.0.1 would otherwise be able
                # to read the agent's reasoning and tool output).
                host = self.headers.get("Host", "")
                if not _host_allowed(host):
                    body = b"forbidden host"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.split("?")[0] in ("/", "/index.html"):
                    body = html_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    # The page is JS-rendered, so an intermediate cache holding
                    # a stale copy looks like "the office never updates"
                    # after a plugin upgrade. Serve always-fresh.
                    self.send_header("Cache-Control", "no-store")
                elif self.path.split("?")[0] == "/manifest.json":
                    body = (web_dir / "manifest.json").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/manifest+json")
                    self.send_header("Cache-Control", "no-store")
                elif self.path.split("?")[0] == "/sw.js":
                    body = (web_dir / "sw.js").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript")
                    self.send_header("Cache-Control", "no-store")
                elif self.path.split("?")[0] in ("/icon-512.png", "/icon-maskable-512.png"):
                    body = (web_dir / self.path.lstrip("/")).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Cache-Control", "max-age=604800")
                elif self.path.split("?")[0] == "/state":
                    body = json.dumps(build_state()).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                else:
                    self.send_response(404)
                    body = b"not found"
                    self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                logger.debug("pixel-office request failed", exc_info=True)

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", _port), Handler)
    except OSError as exc:
        # Port already bound. Probe it: a healthy pixel-office answers /state
        # with JSON containing "agents". Anything else is a foreign squatter
        # (another app, or a ghost VS Code port-forward) — say so LOUDLY,
        # because to the user it looks like "office unreachable".
        verdict = _probe_port(_port)
        if verdict == "office":
            logger.info(
                "pixel-office: port %s already serving a healthy office "
                "(another Hermes process) — this process will feed events only",
                _port,
            )
        else:
            logger.warning(
                "pixel-office: could NOT bind 127.0.0.1:%s (%s) and the "
                "current listener does not answer like a pixel-office "
                "(probe: %s). Another app or a stale VS Code port-forward is "
                "squatting the port. Fix: free the port, or set "
                "plugins.entries.pixel-office.port in config.yaml and update "
                "the extension's hermesPixelOffice.stateUrl to match.",
                _port, exc, verdict,
            )
        return
    logger.info("pixel-office serving at http://127.0.0.1:%s", _port)
    try:
        srv.serve_forever()
    except Exception:
        logger.debug("pixel-office server exited", exc_info=True)


def _probe_port(port: int) -> str:
    """Classify whatever is listening on *port*: 'office', 'foreign', or 'dead'."""
    try:
        import urllib.request

        req = urllib.request.Request(f"http://127.0.0.1:{port}/state")
        with urllib.request.urlopen(req, timeout=2) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
        return "office" if '"agents"' in body else "foreign"
    except Exception as exc:
        return f"dead/{type(exc).__name__}"


# ---------------------------------------------------------------------------
# Hook callbacks — all **kwargs so core payload changes never break us
# ---------------------------------------------------------------------------

# Tool name → activity shown in the office (drives the character animation).
_ACTIVITY = {
    "write_file": "typing", "patch": "typing", "skill_manage": "typing",
    "read_file": "reading", "search_files": "reading", "skill_view": "reading",
    "web_search": "browsing", "web_extract": "browsing",
    "browser_navigate": "browsing", "browser_click": "browsing",
    "browser_snapshot": "browsing", "browser_vision": "browsing",
    "terminal": "running", "execute_code": "running", "process": "running",
    "delegate_task": "delegating",
}


def _activity_for(tool: str) -> str:
    return _ACTIVITY.get(str(tool or ""), "working")


def _on_session_start(**kw: Any) -> None:
    _publish({
        "event": "session_start",
        "session_id": kw.get("session_id"),
        "platform": kw.get("platform"),
    })


def _on_session_end(**kw: Any) -> None:
    _publish({"event": "session_end", "session_id": kw.get("session_id")})


def _pre_tool_call(**kw: Any) -> None:
    global _last_session_id
    sid = kw.get("session_id") or ""
    if sid:
        _last_session_id = str(sid)
    args = kw.get("args") or {}
    preview = ""
    if isinstance(args, dict):
        for k in ("command", "path", "query", "url", "goal", "pattern", "prompt"):
            if args.get(k):
                preview = str(args[k])
                break
    tool = kw.get("tool_name")
    _publish({
        "event": "tool_start",
        "session_id": sid,
        "tool_name": tool,
        "activity": _activity_for(tool),
        # 400 chars: the office spotlight shows the real command/path in full,
        # and the canvas still wraps to a few short lines. Log trim keeps the
        # file small.
        "preview": _short(preview, 400),
    })
    return None  # observer — never blocks


def _post_tool_call(**kw: Any) -> None:
    _publish({
        "event": "tool_end",
        "session_id": kw.get("session_id"),
        "tool_name": kw.get("tool_name"),
        "status": kw.get("status") or "ok",
        "error_message": kw.get("error_message"),
        "duration_ms": kw.get("duration_ms"),
    })


def _subagent_start(**kw: Any) -> None:
    _publish({
        "event": "subagent_start",
        "parent_session_id": kw.get("parent_session_id"),
        "child_session_id": kw.get("child_session_id"),
        "child_role": kw.get("child_role"),
        "child_goal": kw.get("child_goal"),
    })


def _subagent_stop(**kw: Any) -> None:
    _publish({
        "event": "subagent_stop",
        "child_session_id": kw.get("child_session_id"),
    })


def _pre_approval_request(**kw: Any) -> None:
    _publish({
        "event": "approval_request",
        "session_id": _last_session_id,
        "command": kw.get("command") or kw.get("description"),
        "surface": kw.get("surface"),
    })


def _post_approval_response(**kw: Any) -> None:
    _publish({
        "event": "approval_response",
        "session_id": _last_session_id,
        "choice": kw.get("choice"),
    })


def register(ctx: Any) -> None:
    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    ctx.register_hook("post_tool_call", _post_tool_call)
    ctx.register_hook("subagent_start", _subagent_start)
    ctx.register_hook("subagent_stop", _subagent_stop)
    ctx.register_hook("pre_approval_request", _pre_approval_request)
    ctx.register_hook("post_approval_response", _post_approval_response)
    logger.info(
        "pixel-office registered — office at http://127.0.0.1:%s once events flow",
        _resolve_port(),
    )
