"""cch ui: a local web page for managing Claude Code sessions.

Groups come from titles: "Group · what it was" puts a session in "Group"; a title without
" · " falls into its project folder's group. Moving a session to a group is a rename, so
`claude -r` and the fzf picker show the same names.

The server listens on 127.0.0.1 only. Requests must name that host (so a web page can't reach
it through DNS rebinding) and every write carries a token that only the served page knows.
"""

import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import cch

SEP = cch.SEP
PORT = 7377
MAX_TITLE = 200


def split_title(row: dict) -> tuple[str, str]:
    """(group, name) of a session."""
    return cch.split_title(row)[:2]


def session_json(row: dict, known: dict[str, dict]) -> dict:
    group, name = split_title(row)
    entry = known.get(row["id"]) or {}
    return {"id": row["id"], "title": " ".join(row["title"].split()), "group": group, "name": name,
            "cwd": row["cwd"], "project": cch.project(row["cwd"]), "mtime": row["mtime"], "size": row["size"],
            "folderExists": Path(row["cwd"]).is_dir(), "summary": entry.get("summary", ""),
            "suggested": cch.suggested_title(row, entry) if entry else "", "summaryCurrent": cch.summary_is_current(row, known)}


def edits_json(row: dict) -> list[dict]:
    by_file: dict[str, list[dict]] = {}
    for change in cch.edits(row):
        by_file.setdefault(change["file"], []).append(change)
    prefix = row["cwd"] + os.sep
    return [{"file": f, "rel": f[len(prefix):] if f.startswith(prefix) else f, "count": len(changes),
             "diff": cch.render_diff(changes, color=False)} for f, changes in by_file.items()]


def clean_name(value: object) -> str:
    if not isinstance(value, str) or not (name := " ".join(value.split())):
        raise ValueError("a name is required")
    if len(name) > MAX_TITLE:
        raise ValueError(f"names are at most {MAX_TITLE} characters")
    return name


class Handler(BaseHTTPRequestHandler):
    token = ""  # set by serve()
    hosts: set[str] = set()

    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass

    def send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, data: object, status: int = 200) -> None:
        self.send(status, json.dumps(data).encode(), "application/json")

    def fail(self, status: int, message: str) -> None:
        self.reply({"error": message}, status)

    def allowed(self) -> bool:
        if self.headers.get("Host") not in self.hosts:
            self.fail(403, "wrong host")
            return False
        return True

    def do_GET(self) -> None:
        if not self.allowed():
            return
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/")]
        try:
            if url.path == "/":
                self.send(200, PAGE.replace("__TOKEN__", self.token).encode(), "text/html; charset=utf-8")
            elif parts == ["api", "sessions"]:
                rows, known = cch.index(), cch.summaries()
                self.reply({"sessions": [session_json(r, known) for r in rows],
                            "bytes": sum(r["size"] for r in rows), "now": time.time()})
            elif parts == ["api", "search"]:
                text = parse_qs(url.query).get("q", [""])[0]
                self.reply({"ids": [r["id"] for r in cch.grep(text)]})
            elif len(parts) == 3 and parts[:2] == ["api", "transcript"]:
                self.reply({"markdown": cch.export(cch.find(parts[2]))})
            elif len(parts) == 3 and parts[:2] == ["api", "edits"]:
                self.reply({"files": edits_json(cch.find(parts[2]))})
            else:
                self.fail(404, "not found")
        except SystemExit as e:  # cch's own messages: no such session, rg missing
            self.fail(404 if "no session" in str(e) or "not a session" in str(e) else 400,
                      str(e).removeprefix("cch: "))

    def do_POST(self) -> None:
        if not self.allowed():
            return
        if not secrets.compare_digest(self.headers.get("X-CCH-Token", ""), self.token):
            self.fail(403, "missing token; reload the page")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(min(length, 1 << 16)) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self.fail(400, "bad request body")
            return
        action = self.path.strip("/").removeprefix("api/")
        ids = body.get("ids") if isinstance(body.get("ids"), list) else [body.get("id")]
        if not ids or not all(isinstance(i, str) for i in ids):
            self.fail(400, "a session id is required")
            return
        try:
            rows = [cch.find(i) for i in ids]
        except SystemExit as e:
            self.fail(404, str(e).removeprefix("cch: "))
            return
        try:
            if action == "rename":
                cch.rename(rows[0], clean_name(body.get("name")))
            elif action == "group":  # move sessions into a group, keeping their names
                group = clean_name(body.get("group"))
                if SEP.strip() in group:
                    raise ValueError("a group name can't contain ·")
                for row in rows:
                    cch.rename(row, f"{group}{SEP}{split_title(row)[1]}"[:MAX_TITLE])
            elif action == "trash":
                skipped = []
                for row in rows:
                    try:
                        cch.trash(row)
                    except ValueError as e:
                        skipped.append(f"{split_title(row)[1][:50]}: {e}")
                if skipped:
                    raise ValueError("not moved: " + "; ".join(skipped))
            elif action == "summarize":  # takes a while: claude -p reads the whole conversation
                entry = cch.summarize(rows[0])
                if body.get("rename"):
                    cch.apply_title(rows[0], entry)
            elif action == "retitle":  # use the stored suggestion
                entry = cch.summaries().get(rows[0]["id"])
                if not entry:
                    raise ValueError("summarize this session first")
                cch.apply_title(rows[0], entry)
            elif action == "resume":
                cch.open_window(rows[0])
            else:
                self.fail(404, "unknown action")
                return
        except ValueError as e:
            self.fail(400, str(e))
            return
        except SystemExit as e:  # cch reports a missing terminal or folder this way
            self.fail(400, str(e).removeprefix("cch: "))
            return
        self.reply({"ok": True})


def serve(port: int = PORT, open_browser: bool = True) -> None:
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:  # port taken (another cch ui?): take any free one
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    Handler.token = secrets.token_urlsafe(24)
    Handler.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    url = f"http://127.0.0.1:{port}/"
    print(f"cch ui on {url}  (ctrl-c stops it)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Sessions · cch</title>
<link rel="icon" href="data:,">
<style>
:root {
  --bg: #f6f5f2; --panel: #ffffff; --line: #e4e1da; --text: #1d1c1a; --muted: #6f6b63;
  --accent: #b4532a; --accent-soft: #f6e6dc; --sel: #efece6; --danger: #b3261e; --ok: #2f6f3e;
  --mono: ui-monospace, "JetBrains Mono", "SF Mono", Menlo, monospace;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #161514; --panel: #1e1d1b; --line: #2f2d2a; --text: #ebe8e2; --muted: #9a958c;
          --accent: #e08a5f; --accent-soft: #3a2a21; --sel: #2a2825; --danger: #f2867e; --ok: #7cc48d; }
}
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; background: var(--bg); color: var(--text);
       display: grid; grid-template-columns: 230px minmax(340px, 1fr) minmax(420px, 1.35fr); grid-template-rows: auto minmax(0, 1fr); }
header { grid-column: 1 / -1; display: flex; align-items: center; gap: 14px; padding: 10px 16px;
         border-bottom: 1px solid var(--line); background: var(--panel); }
header h1 { font-size: 15px; margin: 0; font-weight: 650; letter-spacing: -0.01em; }
header .stats { color: var(--muted); font-size: 12.5px; }
.search { flex: 1; display: flex; gap: 8px; max-width: 560px; margin-left: auto; }
input[type=search], input[type=text] { flex: 1; font: inherit; padding: 7px 10px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--bg); color: var(--text); outline: none; }
input:focus { border-color: var(--accent); }
button { font: inherit; font-size: 13px; padding: 6px 11px; border-radius: 8px; border: 1px solid var(--line);
         background: var(--panel); color: var(--text); cursor: pointer; white-space: nowrap; }
button:hover { border-color: var(--muted); }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.danger { color: var(--danger); }
button.on { background: var(--accent-soft); border-color: var(--accent); }
button:disabled { opacity: .5; cursor: default; }
nav { border-right: 1px solid var(--line); overflow: auto; padding: 10px 8px; }
nav .g { display: flex; justify-content: space-between; align-items: center; padding: 6px 10px; border-radius: 7px;
         cursor: pointer; user-select: none; }
nav .g:hover { background: var(--sel); }
nav .g.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
nav .g .n { color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
nav .g.drop { outline: 2px dashed var(--accent); }
nav h2 { font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 14px 10px 6px; font-weight: 600; }
#list { overflow: auto; border-right: 1px solid var(--line); }
.bulk { position: sticky; top: 0; z-index: 1; display: none; gap: 8px; align-items: center; padding: 8px 12px;
        background: var(--accent-soft); border-bottom: 1px solid var(--line); }
.bulk.show { display: flex; }
.row { display: grid; grid-template-columns: 18px 1fr auto; gap: 10px; padding: 9px 12px; border-bottom: 1px solid var(--line);
       cursor: pointer; align-items: start; }
.row:hover { background: var(--sel); }
.row.active { background: var(--sel); box-shadow: inset 3px 0 var(--accent); }
.row input { margin-top: 3px; accent-color: var(--accent); }
.row .t { font-weight: 550; overflow: hidden; text-overflow: ellipsis; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.row .m { color: var(--muted); font-size: 12px; margin-top: 2px; }
.row .a { color: var(--muted); font-size: 12px; text-align: right; font-variant-numeric: tabular-nums; }
.row .s { color: var(--muted); font-size: 12.5px; margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.summary { margin-top: 12px; padding: 10px 12px; border-radius: 10px; background: var(--bg); border: 1px solid var(--line); font-size: 13.5px; }
.summary .none { color: var(--muted); }
.summary .old { color: var(--muted); font-size: 12px; }
.summary .sbtns { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.summary .sbtns button { font-size: 12.5px; padding: 4px 9px; }
.chip { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 5px; background: var(--sel); color: var(--muted); margin-right: 6px; }
.empty { padding: 40px 20px; text-align: center; color: var(--muted); }
#detail { overflow: auto; display: flex; flex-direction: column; min-width: 0; }
.dhead { padding: 16px 20px 12px; border-bottom: 1px solid var(--line); background: var(--panel); position: sticky; top: 0; z-index: 1; }
.dhead h2 { margin: 0 0 6px; font-size: 17px; letter-spacing: -0.01em; cursor: text; }
.dhead h2:hover { text-decoration: underline dotted var(--muted); }
.meta { color: var(--muted); font-size: 12.5px; display: flex; flex-wrap: wrap; gap: 4px 14px; }
.meta code { font-family: var(--mono); font-size: 11.5px; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.tabs { display: flex; gap: 4px; margin-top: 14px; }
.tabs button { border: none; background: none; padding: 6px 10px; border-radius: 6px; color: var(--muted); }
.tabs button.on { background: var(--sel); color: var(--text); font-weight: 600; }
.body { padding: 8px 22px 60px; }
.msg { margin: 14px 0; }
.who { font-size: 11px; text-transform: uppercase; letter-spacing: .07em; font-weight: 700; margin-bottom: 4px; }
.who.you { color: var(--accent); } .who.claude { color: var(--muted); }
.msg.you .txt { background: var(--accent-soft); padding: 8px 12px; border-radius: 10px; }
.txt p { margin: 6px 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.tool { font-family: var(--mono); font-size: 12px; color: var(--muted); margin: 2px 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
pre { font-family: var(--mono); font-size: 12px; background: var(--sel); padding: 10px 12px; border-radius: 8px; overflow: auto; }
code { font-family: var(--mono); font-size: .92em; }
.file { border: 1px solid var(--line); border-radius: 10px; margin: 12px 0; overflow: hidden; }
.txt table { border-collapse: collapse; margin: 8px 0; font-size: 13px; display: block; overflow-x: auto; }
.txt th, .txt td { border: 1px solid var(--line); padding: 4px 8px; text-align: left; vertical-align: top; }
.txt th { background: var(--sel); }
.file summary { padding: 8px 12px; cursor: pointer; font-family: var(--mono); font-size: 12.5px; background: var(--panel); }
.file pre { margin: 0; border-radius: 0; }
.add { color: var(--ok); } .del { color: var(--danger); } .hunk { color: var(--accent); }
#toast { position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%); background: var(--text); color: var(--bg);
         padding: 9px 16px; border-radius: 9px; font-size: 13px; opacity: 0; transition: opacity .2s; pointer-events: none; max-width: 80vw; }
#toast.show { opacity: 1; }
#toast.err { background: var(--danger); color: #fff; }
dialog { border: 1px solid var(--line); border-radius: 12px; background: var(--panel); color: var(--text); padding: 18px; width: min(460px, 90vw); }
dialog::backdrop { background: rgb(0 0 0 / .35); }
dialog h3 { margin: 0 0 10px; font-size: 15px; }
dialog .row2 { display: flex; gap: 8px; justify-content: flex-end; margin-top: 14px; }
datalist { display: none; }
kbd { font-family: var(--mono); font-size: 11px; border: 1px solid var(--line); border-radius: 4px; padding: 0 4px; }
.hint { color: var(--muted); font-size: 12px; padding: 10px 12px; }
</style>
</head>
<body>
<header>
  <h1>Claude Code sessions</h1>
  <span class="stats" id="stats"></span>
  <div class="search">
    <input type="search" id="q" placeholder="Filter titles and summaries…  ( / )" autocomplete="off">
    <button id="deep" title="Search inside whole conversations">Search inside</button>
  </div>
</header>
<nav id="groups"></nav>
<section id="list"></section>
<section id="detail"><div class="empty">Pick a session.<br><br><kbd>j</kbd> <kbd>k</kbd> move · <kbd>Enter</kbd> resume · <kbd>r</kbd> rename · <kbd>g</kbd> group · <kbd>Del</kbd> trash</div></section>
<div id="toast"></div>
<dialog id="dlg"><form method="dialog">
  <h3 id="dlgTitle"></h3>
  <input type="text" id="dlgInput" list="groupNames" autocomplete="off">
  <datalist id="groupNames"></datalist>
  <div class="hint" id="dlgHint" style="padding:6px 0 0"></div>
  <div class="row2"><button value="cancel" formnovalidate>Cancel</button><button value="ok" class="primary" id="dlgOk">Save</button></div>
</form></dialog>
<script>
const TOKEN = "__TOKEN__";
const SEP = " · ";
const S = { summarizing: new Set(), sessions: [], group: "All", q: "", deep: null, current: null, tab: "chat", picked: new Set(), now: 0 };
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, body) {
  const opts = body ? { method: "POST", headers: { "Content-Type": "application/json", "X-CCH-Token": TOKEN }, body: JSON.stringify(body) } : {};
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
function toast(text, err) {
  const t = $("#toast"); t.textContent = text; t.className = "show" + (err ? " err" : "");
  clearTimeout(toast.t); toast.t = setTimeout(() => (t.className = ""), err ? 5000 : 2200);
}
function age(mtime) {
  const s = Math.max(0, S.now - mtime);
  if (s < 60) return "now";
  for (const [u, n] of [["d", 86400], ["h", 3600], ["m", 60]]) if (s >= n) return Math.floor(s / n) + u;
}
function size(n) { for (const u of ["B", "K", "M", "G"]) { if (n < 1024 || u === "G") return u === "B" ? n + "B" : n.toFixed(1) + u; n /= 1024; } }
const when = (m) => new Date(m * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

async function load(keep) {
  try {
    const d = await api("/api/sessions");
    S.sessions = d.sessions; S.now = d.now;
    $("#stats").textContent = `${d.sessions.length} sessions · ${size(d.bytes)}`;
    if (!keep) S.picked.clear();
    for (const id of [...S.picked]) if (!S.sessions.some((s) => s.id === id)) S.picked.delete(id);
    render();
    if (S.current && !S.sessions.some((s) => s.id === S.current)) { S.current = null; $("#detail").innerHTML = '<div class="empty">Session moved to the trash.</div>'; }
    else if (S.current) renderHead();
  } catch (e) { toast(e.message, true); }
}

function groups() {
  const m = new Map();
  for (const s of S.sessions) m.set(s.group, (m.get(s.group) || 0) + 1);
  return [...m.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}
function visible() {
  const q = S.q.toLowerCase();
  return S.sessions.filter((s) =>
    (S.group === "All" || s.group === S.group) &&
    (S.deep ? S.deep.has(s.id) : !q || s.title.toLowerCase().includes(q) || s.project.toLowerCase().includes(q) || s.summary.toLowerCase().includes(q)));
}

function render() {
  const gs = groups();
  if (S.group !== "All" && !gs.some(([g]) => g === S.group)) S.group = "All";
  $("#groupNames").innerHTML = gs.map(([g]) => `<option value="${esc(g)}">`).join("");
  $("#groups").innerHTML = `<div class="g ${S.group === "All" ? "active" : ""}" data-g="All"><span>All sessions</span><span class="n">${S.sessions.length}</span></div><h2>Groups</h2>` +
    gs.map(([g, n]) => `<div class="g ${S.group === g ? "active" : ""}" data-g="${esc(g)}" title="Double-click to rename the group"><span>${esc(g === "~" ? "Home (~)" : g)}</span><span class="n">${n}</span></div>`).join("");
  const rows = visible();
  const picked = S.picked.size;
  $("#list").innerHTML = `<div class="bulk ${picked ? "show" : ""}"><b>${picked} selected</b><button data-bulk="group">Move to group…</button><button data-bulk="trash" class="danger">Trash</button><button data-bulk="clear">Clear</button></div>` +
    (rows.length ? rows.map((s) => `<div class="row ${s.id === S.current ? "active" : ""}" data-id="${s.id}" draggable="true">
      <input type="checkbox" ${S.picked.has(s.id) ? "checked" : ""} aria-label="Select">
      <div><div class="t">${esc(s.name)}</div><div class="m">${S.group === "All" ? `<span class="chip">${esc(s.group)}</span>` : ""}${esc(s.project)}${s.folderExists ? "" : " · folder gone"}</div>${s.summary ? `<div class="s" title="${esc(s.summary)}">${esc(s.summary)}</div>` : ""}</div>
      <div class="a">${age(s.mtime)}<br>${size(s.size)}</div></div>`).join("")
      : `<div class="empty">${S.deep ? "No conversation mentions that." : "Nothing matches."}</div>`);
}

function cur() { return S.sessions.find((s) => s.id === S.current); }
function renderSummary() {
  const s = cur(), box = $("#summary"); if (!s || !box) return;
  const busy = S.summarizing.has(s.id);
  const retitle = s.suggested && s.suggested !== s.title;
  box.innerHTML = (s.summary ? esc(s.summary) + (s.summaryCurrent ? "" : ' <span class="old">(the session has grown since)</span>')
      : '<span class="none">No summary yet.</span>') +
    `<div class="sbtns"><button id="summ" ${busy ? "disabled" : ""}>${busy ? "Summarizing…" : s.summary ? "Summarize again" : "Summarize"}</button>` +
    (retitle ? `<button id="retitle" title="Rename to the suggested title">Use title: ${esc(s.suggested.startsWith(s.group + SEP) ? s.suggested.slice(s.group.length + SEP.length) : s.suggested)}</button>` : "") + "</div>";
}
function renderHead() {
  const s = cur(); if (!s) return;
  const head = $(".dhead"); if (!head) return;
  renderSummary();
  head.querySelector("h2").textContent = s.name;
  head.querySelector(".meta").innerHTML = `<span><span class="chip">${esc(s.group)}</span></span><span>${esc(s.cwd)}</span><span>${when(s.mtime)}</span><span>${size(s.size)}</span><span><code>${s.id}</code></span>`;
}
async function show(id) {
  S.current = id; S.tab = S.tab || "chat"; render();
  const s = cur(); if (!s) return;
  $("#detail").innerHTML = `<div class="dhead"><h2 id="title" title="Click to rename"></h2><div class="meta"></div>
    <div class="summary" id="summary"></div>
    <div class="actions"><button class="primary" id="resume" ${s.folderExists ? "" : "disabled title=\"Folder is gone\""}>Resume in terminal</button>
    <button id="copy">Copy resume command</button><button id="ren">Rename</button><button id="grp">Move to group</button><button class="danger" id="del">Trash</button></div>
    <div class="tabs"><button data-tab="chat">Conversation</button><button data-tab="edits">Files edited</button></div></div><div class="body" id="body"><div class="empty">Loading…</div></div>`;
  renderHead(); tab(S.tab);
}
async function tab(name) {
  S.tab = name; const id = S.current;
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  const body = $("#body"); body.innerHTML = '<div class="empty">Loading…</div>';
  try {
    if (name === "chat") { const d = await api(`/api/transcript/${id}`); if (S.current === id) body.innerHTML = chat(d.markdown); }
    else { const d = await api(`/api/edits/${id}`); if (S.current === id) body.innerHTML = edits(d.files); }
  } catch (e) { body.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}

// The transcript arrives as cch's Markdown export; split it back into turns.
function chat(md) {
  const turns = []; let t = null;
  for (const line of md.split("\n").slice(3)) {
    if (line === "## You" || line === "## Claude") { t = { who: line === "## You" ? "you" : "claude", lines: [] }; turns.push(t); }
    else if (t) t.lines.push(line);
  }
  if (!turns.length) return '<div class="empty">No messages.</div>';
  return turns.map((t) => `<div class="msg ${t.who}"><div class="who ${t.who}">${t.who === "you" ? "You" : "Claude"}</div><div class="txt">${prose(t.lines)}</div></div>`).join("");
}
function prose(lines) {
  const out = []; let para = [], code = null;
  const flush = () => {
    if (para.table) out.push(table(para));
    else if (para.length) out.push(`<p>${inline(para.join("\n").trim())}</p>`);
    para = [];
  };
  for (const l of lines) {
    if (code !== null) { if (l.startsWith("```")) { out.push(`<pre>${esc(code.join("\n"))}</pre>`); code = null; } else code.push(l); continue; }
    if (l.startsWith("```")) { flush(); code = []; }
    else if (/^> \S/.test(l)) { flush(); out.push(`<div class="tool">${esc(l.slice(2))}</div>`); }
    else if (/^\|.*\|\s*$/.test(l)) { if (!para.table) { flush(); para.table = true; } para.push(l); }
    else if (!l.trim() || para.table) { flush(); if (l.trim()) para.push(l); }
    else para.push(l);
  }
  if (code) out.push(`<pre>${esc(code.join("\n"))}</pre>`);
  flush();
  return out.join("");
}
function table(lines) {
  const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
  const rows = lines.filter((l) => !/^\|[\s:|-]+\|\s*$/.test(l)).map(cells);
  const [head, ...rest] = rows;
  return `<table><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr>${rest.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</table>`;
}
function inline(s) {
  return esc(s).replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
}
function edits(files) {
  if (!files.length) return '<div class="empty">This session didn\'t edit any files.</div>';
  return files.map((f) => `<details class="file"><summary>${esc(f.rel)} <span style="color:var(--muted)">· ${f.count} edit${f.count > 1 ? "s" : ""}</span></summary><pre>${
    f.diff.split("\n").map((l) => { const c = l[0] === "+" ? "add" : l[0] === "-" ? "del" : l[0] === "@" ? "hunk" : ""; return c ? `<span class="${c}">${esc(l)}</span>` : esc(l); }).join("\n")}</pre></details>`).join("");
}

function ask(title, value, hint) {
  return new Promise((resolve) => {
    const d = $("#dlg"); $("#dlgTitle").textContent = title; $("#dlgHint").textContent = hint || "";
    const input = $("#dlgInput"); input.value = value;
    d.returnValue = ""; d.showModal(); input.select();
    d.onclose = () => resolve(d.returnValue === "ok" ? input.value.trim() : null);
  });
}
async function act(path, body, done) {
  try { await api(path, body); if (done) toast(done); await load(true); return true; }
  catch (e) { toast(e.message, true); await load(true); return false; }
}
async function summarize(id) {
  S.summarizing.add(id); renderSummary();
  toast("Summarizing… claude is reading the conversation");
  try { await api("/api/summarize", { id }); toast("Summary ready"); }
  catch (e) { toast(e.message, true); }
  S.summarizing.delete(id); await load(true);
}
async function rename() {
  const s = cur(); if (!s) return;
  const name = await ask("Rename session", s.name, `Stays in “${s.group}”. claude -r finds the new name too.`);
  if (name && name !== s.name) {
    const title = s.title.includes(SEP) ? `${s.group}${SEP}${name}` : name;
    await act("/api/rename", { id: s.id, name: title }, "Renamed");
  }
}
async function moveTo(ids) {
  if (!ids.length) return;
  const first = S.sessions.find((s) => s.id === ids[0]);
  const g = await ask(ids.length > 1 ? `Move ${ids.length} sessions to group` : "Move to group", first ? first.group : "", "Pick an existing group or type a new one.");
  if (g) { if (await act("/api/group", { ids, group: g }, `Moved to ${g}`)) S.picked.clear(); render(); }
}
async function trash(ids) {
  if (!ids.length) return;
  const what = ids.length > 1 ? `${ids.length} sessions` : `“${(S.sessions.find((s) => s.id === ids[0]) || {}).name}”`;
  if (!confirm(`Move ${what} to the trash?\n\nNothing is deleted: \`cch restore ID\` brings a session back.`)) return;
  if (await act("/api/trash", { ids }, "Moved to the trash")) S.picked.clear();
  render();
}
async function renameGroup(g) {
  const ids = S.sessions.filter((s) => s.group === g).map((s) => s.id);
  const name = await ask(`Rename group “${g}”`, g, `All ${ids.length} sessions move. Type an existing group's name to merge the two.`);
  if (name && name !== g && (await act("/api/group", { ids, group: name }, `Group is now ${name}`))) { S.group = name; render(); }
}

document.addEventListener("click", (e) => {
  const g = e.target.closest(".g");
  if (g) { S.group = g.dataset.g; render(); return; }
  const box = e.target.closest(".row input");
  if (box) { const id = box.closest(".row").dataset.id; box.checked ? S.picked.add(id) : S.picked.delete(id); render(); return; }
  const row = e.target.closest(".row");
  if (row) { show(row.dataset.id); return; }
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.tab) tab(b.dataset.tab);
  else if (b.dataset.bulk === "clear") { S.picked.clear(); render(); }
  else if (b.dataset.bulk === "group") moveTo([...S.picked]);
  else if (b.dataset.bulk === "trash") trash([...S.picked]);
  else if (b.id === "resume") act("/api/resume", { id: S.current }, "Opening a terminal…");
  else if (b.id === "copy") { const s = cur(); navigator.clipboard.writeText(`cd ${JSON.stringify(s.cwd)} && claude --resume ${s.id}`).then(() => toast("Copied"), () => toast("Clipboard blocked", true)); }
  else if (b.id === "ren") rename();
  else if (b.id === "summ") summarize(S.current);
  else if (b.id === "retitle") act("/api/retitle", { id: S.current }, "Renamed");
  else if (b.id === "grp") moveTo([S.current]);
  else if (b.id === "del") trash([S.current]);
  else if (b.id === "deep") { if (S.deep) { S.deep = null; b.classList.remove("on"); render(); } else deepSearch(); }
});
document.addEventListener("dblclick", (e) => { const g = e.target.closest(".g"); if (g && g.dataset.g !== "All") renameGroup(g.dataset.g); });
document.addEventListener("click", (e) => { if (e.target.id === "title") rename(); });

// Drag sessions onto a group to move them there.
document.addEventListener("dragstart", (e) => { const r = e.target.closest(".row"); if (r) e.dataTransfer.setData("text/plain", r.dataset.id); });
document.addEventListener("dragover", (e) => { const g = e.target.closest(".g"); if (g && g.dataset.g !== "All") { e.preventDefault(); g.classList.add("drop"); } });
document.addEventListener("dragleave", (e) => { const g = e.target.closest(".g"); if (g) g.classList.remove("drop"); });
document.addEventListener("drop", (e) => {
  const g = e.target.closest(".g"); if (!g || g.dataset.g === "All") return;
  e.preventDefault(); g.classList.remove("drop");
  const id = e.dataTransfer.getData("text/plain");
  const ids = S.picked.has(id) ? [...S.picked] : [id];
  act("/api/group", { ids, group: g.dataset.g }, `Moved to ${g.dataset.g}`).then((ok) => { if (ok) S.picked.clear(); render(); });
});

let typing;
$("#q").addEventListener("input", (e) => {
  S.q = e.target.value;
  if (S.deep) { clearTimeout(typing); typing = setTimeout(deepSearch, 350); } else render();
});
async function deepSearch() {
  $("#deep").classList.add("on");
  if (!S.q.trim()) { S.deep = new Set(S.sessions.map((s) => s.id)); render(); return; }
  try { const d = await api(`/api/search?q=${encodeURIComponent(S.q)}`); if ($("#deep").classList.contains("on")) { S.deep = new Set(d.ids); render(); } }
  catch (e) { toast(e.message, true); }
}
document.addEventListener("keydown", (e) => {
  if ($("#dlg").open || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.matches("input")) { if (e.key === "Escape") e.target.blur(); return; }
  const rows = visible(); const i = rows.findIndex((s) => s.id === S.current);
  if (e.key === "/") { e.preventDefault(); $("#q").focus(); }
  else if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); if (rows[i + 1]) { show(rows[i + 1].id); document.querySelector(".row.active")?.scrollIntoView({ block: "nearest" }); } }
  else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); if (i > 0) { show(rows[i - 1].id); document.querySelector(".row.active")?.scrollIntoView({ block: "nearest" }); } }
  else if (e.key === "Enter" && S.current) act("/api/resume", { id: S.current }, "Opening a terminal…");
  else if (e.key === "r" && S.current) rename();
  else if (e.key === "g" && S.current) moveTo(S.picked.size ? [...S.picked] : [S.current]);
  else if (e.key === "Delete" && (S.picked.size || S.current)) trash(S.picked.size ? [...S.picked] : [S.current]);
  else if (e.key === "x" && S.current) { S.picked.has(S.current) ? S.picked.delete(S.current) : S.picked.add(S.current); render(); }
});
window.addEventListener("focus", () => load(true));
load();
</script>
</body>
</html>
"""
