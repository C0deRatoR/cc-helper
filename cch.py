#!/usr/bin/env python3
"""cch: an unofficial helper for the Claude Code CLI.

Sessions
  cch                 picker over every session from every folder; Enter resumes it here
  cch menu            the same list in rofi (or any dmenu-style menu); opens a new terminal
  cch toggle          open or close the picker in its own terminal window (bind it to a hotkey)
  cch ui [PORT]       session manager in your browser: groups, search, rename, resume, trash
  cch rename ID       give a session a name; `claude -r NAME` finds it too
  cch delete ID       move a session to the trash
Review
  cch diff [ID]       files a session edited, each edit as a diff (default: latest session here)
  cch read ID         the conversation as Markdown in your pager
  cch export ID       the same Markdown on stdout
Images
  cch shot            screenshot a region and copy its path, to paste into a prompt
Storage
  cch du              disk used by sessions, per project
  cch prune DAYS      move sessions untouched for DAYS days to the trash
  cch restore ID      bring a session back from the trash

Picker keys: enter resume, ctrl-f search inside conversations, ctrl-e edits, ctrl-o read,
ctrl-r rename, ctrl-d delete, esc quit.

Environment: CCH_TERMINAL (terminal to open, e.g. kitty or 'alacritty -e'; default
xdg-terminal-exec), CCH_TOGGLE_TERMINAL (terminal for `toggle`, e.g. 'kitty --start-as=fullscreen'),
CCH_CLAUDE_ARGS (extra flags for claude when resuming), CCH_MENU (default 'rofi -dmenu -i -p Claude').

Not made by Anthropic. Reads Claude Code's local session files; nothing leaves your machine.
"""

import difflib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

HOME = Path.home()
PROJECTS = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude")) / "projects"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "cc-helper"
CACHE = CACHE_DIR / "index.json"
SHOTS = CACHE_DIR / "shots"
TRASH = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local" / "share")) / "cc-helper" / "trash"
PIDFILE = Path(os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir())) / "cch-picker.pid"
RECENT_SECONDS = 120  # a session written this recently is probably still open: don't delete it
PREVIEW_BYTES = 1 << 20
DAY = 86400
# The same command however cch was installed (script, symlink or a uv/pipx entry point).
ME = [sys.executable, str(Path(__file__).resolve())]


# --- Sessions ----------------------------------------------------------------------------------

def parse(line: bytes) -> dict:
    """One record. A session killed mid-write leaves a cut-off line; Claude Code skips it, so do we."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return {}
    return record if isinstance(record, dict) else {}


def records(path: Path, *markers: bytes) -> Iterator[dict]:
    """Parsed records of a session file, only from lines containing one of the markers: a cheap
    bytes check first keeps 60 MB transcripts fast."""
    with path.open("rb") as f:
        for line in f:
            if any(m in line for m in markers) and (record := parse(line)):
                yield record


def blocks(record: dict) -> list[dict]:
    content = record.get("message", {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def scan(path: Path) -> dict:
    """Folder and best title of one session: a name set with -n or rename, Claude's own title,
    then the first prompt. Bytes are checked before parsing, and user lines only until the first
    prompt, because later ones carry the big tool results."""
    cwd = custom = name = ai = first = None
    with path.open("rb") as f:
        for line in f:
            if cwd is None and b'"cwd":"' in line:
                cwd = parse(line).get("cwd")
            if b'"type":"custom-title"' in line:
                custom = parse(line).get("customTitle") or custom
            elif b'"type":"agent-name"' in line:
                name = parse(line).get("agentName") or name
            elif b'"type":"ai-title"' in line:
                ai = parse(line).get("aiTitle") or ai
            elif first is None and b'"type":"user"' in line:
                first = prompt_text(parse(line))
    return {"cwd": cwd, "title": custom or name or ai or first or "(no prompt)"}


def prompt_text(record: dict) -> str | None:
    """What the person typed, or None for tool results, slash commands and injected context."""
    content = record.get("message", {}).get("content")
    if isinstance(content, list):  # a prompt sent with images is a list of blocks
        content = "\n".join(b.get("text", "") for b in blocks(record) if b.get("type") == "text")
    if record.get("isMeta") or not isinstance(content, str) or not content.strip() or content.startswith("<"):
        return None
    return content


def index() -> list[dict]:
    """All top-level sessions, newest first. Subagent transcripts live one folder deeper, so the
    */*.jsonl glob leaves them out. Only files whose mtime or size changed are read again."""
    try:
        cache = json.loads(CACHE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}
    fresh, rows = {}, []
    for path in PROJECTS.glob("*/*.jsonl"):
        st = path.stat()
        entry = cache.get(str(path))
        if not entry or entry["mtime"] != st.st_mtime or entry["size"] != st.st_size:
            entry = {"mtime": st.st_mtime, "size": st.st_size, **scan(path)}
        fresh[str(path)] = entry
        if entry["cwd"]:  # no cwd: the session never got a message, nothing to resume
            rows.append({"id": path.stem, "path": path, **entry})
    if fresh != cache:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(fresh))
    return sorted(rows, key=lambda r: r["mtime"], reverse=True)


def check_id(session_id: str) -> str:
    try:
        uuid.UUID(session_id)  # ids arrive as arguments; a UUID can't escape the projects folder
    except ValueError:
        raise SystemExit(f"cch: not a session id: {session_id}") from None
    return session_id


def find(session_id: str) -> dict:
    check_id(session_id)
    for row in index():
        if row["id"] == session_id:
            return row
    raise SystemExit(f"cch: no session {session_id}")


def latest_here() -> dict:
    here = os.getcwd()
    for row in index():
        if row["cwd"] == here:
            return row
    raise SystemExit(f"cch: no session started in {here}; pass a session id")


def age(mtime: float, now: float) -> str:
    s = max(0, int(now - mtime))
    for unit, size in (("d", DAY), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit}"
    return "now"


def project(cwd: str) -> str:
    return "~" if Path(cwd) == HOME else Path(cwd).name


def label(row: dict, now: float) -> str:
    title = " ".join(row["title"].split())[:90]
    return f"{project(row['cwd'])[:18]:<18}  {age(row['mtime'], now):>4}  {title}"


def lines(rows: list[dict]) -> list[str]:
    now = time.time()
    return [f"{r['id']}\t{label(r, now)}" for r in rows]


def grep(text: str) -> list[dict]:
    rows = index()
    if not text:
        return rows
    need("rg")
    found = subprocess.run(["rg", "-l", "-F", "-i", "--max-depth", "2", "-g", "*.jsonl", "--", text,
                            str(PROJECTS)], capture_output=True, text=True).stdout.splitlines()
    hits = set(found)
    return [r for r in rows if str(r["path"]) in hits]


def preview(row: dict, count: int = 8) -> str:
    """The last few things said in the session, from the file's tail only."""
    with row["path"].open("rb") as f:
        f.seek(max(0, row["path"].stat().st_size - PREVIEW_BYTES))
        tail = f.read().splitlines()[1:]  # the first line is likely cut in half
    said = []
    for line in tail:
        if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
            continue
        record = parse(line)
        if record.get("type") == "user" and (text := prompt_text(record)):
            said.append(f"you: {text}")
        elif record.get("type") == "assistant" and (text := said_text(record)):
            said.append(f"claude: {text}")
    body = "\n\n".join(s[:600] for s in said[-count:]) or "(no recent messages)"
    return f"{row['title']}\n{row['cwd']}\n{row['id']}\n\n{body}"


def said_text(record: dict) -> str:
    return "\n".join(b.get("text", "") for b in blocks(record) if b.get("type") == "text").strip()


def rename(row: dict, name: str) -> None:
    """Writes the same two records `claude -n NAME` writes, so claude -r shows the name too. The
    file keeps its modified time: a rename isn't activity, and lists sort by it."""
    before = row["path"].stat()
    new = [{"type": "custom-title", "customTitle": name, "sessionId": row["id"]},
           {"type": "agent-name", "agentName": name, "sessionId": row["id"]}]
    text = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in new).encode()
    with row["path"].open("a+b") as f:
        if f.seek(0, os.SEEK_END):  # a cut-off last line: start ours on a line of its own
            f.seek(-1, os.SEEK_END)
            text = (b"" if f.read(1) == b"\n" else b"\n") + text
        f.write(text)
    os.utime(row["path"], ns=(before.st_atime_ns, before.st_mtime_ns))


def trash(row: dict) -> Path:
    if time.time() - row["path"].stat().st_mtime < RECENT_SECONDS:
        raise ValueError("this session changed in the last 2 minutes; it may still be open")
    return move_session(row["path"], TRASH / row["path"].parent.name)


def restore(session_id: str) -> Path:
    check_id(session_id)
    found = list(TRASH.glob(f"*/{session_id}.jsonl"))
    if not found:
        raise SystemExit(f"cch: {session_id} is not in the trash")
    dest = PROJECTS / found[0].parent.name
    if (dest / found[0].name).exists():
        raise SystemExit(f"cch: {session_id} already exists in {dest}")
    return move_session(found[0], dest)


def move_session(path: Path, dest: Path) -> Path:
    """Moves a session file and its <id>/ folder (subagent transcripts, tool output) together."""
    dest.mkdir(parents=True, exist_ok=True)
    side = path.with_suffix("")
    if side.is_dir():
        shutil.move(str(side), str(dest / side.name))
    shutil.move(str(path), str(dest / path.name))
    return dest


# --- Opening sessions --------------------------------------------------------------------------

def need(*tools: str) -> None:
    missing = [t for t in tools if not shutil.which(t)]
    if missing:
        raise SystemExit(f"cch: needs {', '.join(missing)}; install it and try again")


def claude_command(session_id: str) -> list[str]:
    return ["claude", *shlex.split(os.environ.get("CCH_CLAUDE_ARGS", "")), "--resume", session_id]


def terminal(var: str = "CCH_TERMINAL") -> list[str]:
    if command := os.environ.get(var):
        return shlex.split(command)
    if var != "CCH_TERMINAL":
        return terminal()
    if shutil.which("xdg-terminal-exec"):
        return ["xdg-terminal-exec"]
    raise SystemExit("cch: set CCH_TERMINAL to your terminal, e.g. CCH_TERMINAL=kitty or "
                     "CCH_TERMINAL='alacritty -e'")


def launch(command: list[str], cwd: str | None = None) -> None:
    """Starts a window that outlives cch (menus and hotkeys exit right after)."""
    subprocess.Popen(command, cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def folder(row: dict) -> str:
    if not Path(row["cwd"]).is_dir():
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "cch", f"Folder is gone: {row['cwd']}"])
        raise SystemExit(f"cch: folder is gone: {row['cwd']}")
    return row["cwd"]


def open_here(row: dict) -> None:
    os.chdir(folder(row))
    command = claude_command(row["id"])
    os.execvp(command[0], command)


def open_window(row: dict) -> None:
    launch([*terminal(), *claude_command(row["id"])], cwd=folder(row))


def pick(spawn: bool) -> None:
    need("fzf")
    if spawn:  # the toggle's window: let the next `cch toggle` find and close it
        PIDFILE.write_text(str(os.getpid()))
        sys.stderr.write("\033]0;cch\a")  # window title, instead of "python3"
    me = shlex.join(ME)
    # One source for every reload: full-text hits in text mode, the whole list in title mode.
    source = f"[[ $FZF_PROMPT == 'text> ' ]] && {me} grep {{q}} || {me} list"
    result = subprocess.run(
        ["fzf", "--delimiter", "\t", "--with-nth", "2", "--no-sort", "--layout", "reverse",
         "--prompt", "title> ", "--with-shell", "bash -c",
         "--header", "enter resume · ctrl-f search inside · ctrl-e edits · ctrl-o read · "
                     "ctrl-r rename · ctrl-d delete · esc quit",
         "--preview", f"{me} preview {{1}}", "--preview-window", "right,50%,wrap",
         "--bind", "start:unbind(change)",
         "--bind", f"change:reload({me} grep {{q}})",
         # ~ delimits transform because the actions it echoes contain parentheses
         "--bind", "ctrl-f:transform~[[ $FZF_PROMPT == 'text> ' ]]"
                   " && echo 'change-prompt(title> )+unbind(change)+enable-search'"
                   " || echo 'change-prompt(text> )+rebind(change)+disable-search'~"
                   f"+reload({source})",
         "--bind", f"ctrl-e:execute({me} diff {{1}})",
         "--bind", f"ctrl-o:execute({me} read {{1}})",
         "--bind", f"ctrl-r:execute({me} rename {{1}})+reload({source})",
         "--bind", f"ctrl-d:execute({me} delete {{1}})+reload({source})"],
        input="\n".join(lines(index())), stdout=subprocess.PIPE, text=True)
    if result.returncode == 2:  # fzf itself failed; it already printed why
        raise SystemExit(2)
    if result.returncode != 0 or not result.stdout.strip():
        return
    row = find(result.stdout.split("\t", 1)[0])
    open_window(row) if spawn else open_here(row)


def menu() -> None:
    command = shlex.split(os.environ.get("CCH_MENU", "rofi -dmenu -i -p Claude"))
    need(command[0])
    now = time.time()
    # shortcut: two sessions with the same project, age and title open the newer one; rare enough.
    by_label: dict[str, dict] = {}
    for row in index():
        by_label.setdefault(label(row, now), row)
    choice = subprocess.run(command, input="\n".join(by_label), capture_output=True, text=True)
    if choice.returncode == 0 and (row := by_label.get(choice.stdout.strip("\n"))):
        open_window(row)


def picker_running() -> int | None:
    """PID of the toggle's picker, checked against /proc so a reused PID is never killed."""
    try:
        pid = int(PIDFILE.read_text())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ValueError):
        return None
    return pid if b"cch" in cmdline and b"pick" in cmdline else None


def toggle() -> None:
    if pid := picker_running():
        os.kill(pid, signal.SIGTERM)  # its terminal window closes with it
        PIDFILE.unlink(missing_ok=True)
        return
    launch([*terminal("CCH_TOGGLE_TERMINAL"), *ME, "pick", "--spawn"])


# --- Review: diffs and transcripts -------------------------------------------------------------

def edits(row: dict) -> list[dict]:
    """Every file change the session made, in order, from its Edit and Write calls. Calls whose
    result was an error changed nothing and are left out."""
    calls, failed = [], set()
    for record in records(row["path"], b'"type":"assistant"', b'"is_error":true'):
        for block in blocks(record):
            if block.get("type") == "tool_use" and block.get("name") in ("Edit", "Write"):
                calls.append(block)
            elif block.get("type") == "tool_result" and block.get("is_error"):
                failed.add(block.get("tool_use_id"))
    changes = []
    for call in calls:
        given = call.get("input") or {}
        if call.get("id") in failed or "file_path" not in given:
            continue
        if call["name"] == "Edit":
            changes.append({"file": given["file_path"], "tool": "Edit", "old": given.get("old_string", ""),
                            "new": given.get("new_string", "")})
        else:
            changes.append({"file": given["file_path"], "tool": "Write", "old": "", "new": given.get("content", "")})
    return changes


def render_diff(changes: list[dict], color: bool) -> str:
    paint = {"+": "\033[32m", "-": "\033[31m", "@": "\033[36m"} if color else {}
    out = []
    for n, change in enumerate(changes, 1):
        out.append(f"── {change['tool']} {n}/{len(changes)}" + (" (whole file)" if change["tool"] == "Write" else ""))
        diff = difflib.unified_diff(change["old"].splitlines(), change["new"].splitlines(), lineterm="", n=3)
        for line in list(diff)[2:]:  # drop the ---/+++ header; the file is already named
            start = paint.get(line[:1], "")
            out.append(f"{start}{line}\033[0m" if start else line)
        out.append("")
    return "\n".join(out)


def diff(row: dict, file: str | None) -> None:
    changes = edits(row)
    if file:
        print(render_diff([c for c in changes if c["file"] == file], color=True))
        return
    if not changes:
        raise SystemExit(f"cch: \"{row['title'][:60]}\" didn't edit any files")
    need("fzf")
    counts: dict[str, int] = {}
    for change in changes:
        counts[change["file"]] = counts.get(change["file"], 0) + 1
    shown = [f"{f}\t{os.path.relpath(f, row['cwd']) if f.startswith(row['cwd'] + os.sep) else f}  ({n})"
             for f, n in counts.items()]
    me = shlex.join(ME)
    choice = subprocess.run(
        ["fzf", "--delimiter", "\t", "--with-nth", "2", "--layout", "reverse", "--ansi",
         "--header", f"edits in: {row['title'][:60]} · enter open in $EDITOR · esc back",
         "--preview", f"{me} diff {row['id']} {{1}}", "--preview-window", "right,65%,wrap"],
        input="\n".join(shown), stdout=subprocess.PIPE, text=True)
    if choice.returncode == 0 and choice.stdout.strip():
        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
        need(editor[0])
        subprocess.run([*editor, choice.stdout.split("\t", 1)[0]])


def tool_line(block: dict) -> str:
    given = block.get("input") or {}
    detail = next((str(given[k]) for k in ("file_path", "command", "pattern", "url", "description", "query")
                   if k in given), "")
    return f"> {block.get('name', 'tool')} {' '.join(detail.split())[:100]}".rstrip()


def export(row: dict) -> str:
    """The conversation as Markdown: what you typed, what Claude said, one line per tool call."""
    out = [f"# {row['title']}", "", f"`{row['cwd']}` · session `{row['id']}`"]
    speaker = None
    for record in records(row["path"], b'"type":"user"', b'"type":"assistant"'):
        kind = record.get("type")
        if kind == "user" and (text := prompt_text(record)):
            out += ["", "## You", "", text]
            speaker = "you"
        elif kind == "assistant":
            for block in blocks(record):
                piece = block.get("text", "").strip() if block.get("type") == "text" else \
                    tool_line(block) if block.get("type") == "tool_use" else ""
                if not piece:
                    continue
                if speaker != "claude":  # one heading per turn; a turn spans many records
                    out += ["", "## Claude"]
                    speaker = "claude"
                out += ["", piece]
    return "\n".join(out) + "\n"


def read(row: dict) -> None:
    pager = shlex.split(os.environ.get("PAGER") or ("less -R" if shutil.which("less") else "more"))
    need(pager[0])
    subprocess.run(pager, input=export(row), text=True)


# --- Images ------------------------------------------------------------------------------------

def shot() -> None:
    """Screenshot a region and put its path on the clipboard; pasted into Claude, it reads the image."""
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / time.strftime("%Y%m%d-%H%M%S.png")
    if os.environ.get("WAYLAND_DISPLAY"):
        need("grim", "slurp", "wl-copy")
        region = subprocess.run(["slurp"], capture_output=True, text=True)
        if region.returncode != 0:  # selection cancelled
            return
        subprocess.run(["grim", "-g", region.stdout.strip(), str(path)], check=True)
        copy = ["wl-copy"]
    else:
        need("maim", "xclip")
        if subprocess.run(["maim", "-s", str(path)]).returncode != 0:
            return
        copy = ["xclip", "-selection", "clipboard"]
    subprocess.run(copy, input=str(path), text=True, check=True)
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "cch", f"Screenshot path copied: {path}"])
    print(path)


# --- Storage -----------------------------------------------------------------------------------

def size_of(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())


def human(n: float) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return ""


def usage() -> list[tuple[int, int, str]]:
    """(bytes, sessions, project) per project folder, biggest first."""
    names = {row["path"].parent: row["cwd"] for row in reversed(index())}  # newest cwd wins
    table = [(size_of(d), len(list(d.glob("*.jsonl"))), names.get(d, d.name))
             for d in PROJECTS.iterdir() if d.is_dir()]
    return sorted(table, reverse=True)


def old_sessions(days: float) -> list[dict]:
    cutoff = time.time() - days * DAY
    return [row for row in index() if row["mtime"] < cutoff]


def prune(days: float) -> None:
    rows = old_sessions(days)
    if not rows:
        print(f"No sessions untouched for {days:g} days.")
        return
    now = time.time()
    print("\n".join(label(r, now) for r in rows))
    total = human(sum(r["size"] for r in rows))
    if input(f"Move these {len(rows)} sessions ({total}) to the trash? [y/N] ").strip().lower() == "y":
        for row in rows:
            try:
                trash(row)
            except ValueError as e:
                print(f"Skipped {row['id']}: {e}")
        print(f"Moved to {TRASH}. `cch restore ID` brings one back.")


# --- Command line ------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    cmd, args = (argv[0], argv[1:]) if argv else ("pick", [])
    if cmd in ("-h", "--help", "help"):
        print(__doc__)
    elif cmd == "pick":
        pick(spawn="--spawn" in args)
    elif cmd == "list":
        print("\n".join(lines(index())))
    elif cmd == "grep":
        print("\n".join(lines(grep(" ".join(args)))))
    elif cmd == "preview" and args:
        print(preview(find(args[0])))
    elif cmd == "rename" and args:
        row = find(args[0])
        name = input(f"Rename \"{row['title'][:60]}\" to (empty cancels): ").strip()
        if name:
            rename(row, name)
    elif cmd == "delete" and args:
        row = find(args[0])
        if input(f"Move \"{row['title'][:60]}\" to the trash? [y/N] ").strip().lower() == "y":
            try:
                print(f"Moved to {trash(row)}")
            except ValueError as e:
                print(f"Not deleted: {e}")
            input("Press Enter")
    elif cmd == "menu":
        menu()
    elif cmd == "toggle":
        toggle()
    elif cmd == "ui":
        import cch_ui  # only this command needs the web page
        port = int(args[0]) if args and args[0].isdigit() else cch_ui.PORT
        cch_ui.serve(port, open_browser="--no-open" not in args)
    elif cmd == "diff":
        diff(find(args[0]) if args else latest_here(), args[1] if len(args) > 1 else None)
    elif cmd == "read" and args:
        read(find(args[0]))
    elif cmd == "export" and args:
        sys.stdout.write(export(find(args[0])))
    elif cmd == "shot":
        shot()
    elif cmd == "du":
        table = usage()
        for size, count, name in table:
            print(f"{human(size):>7}  {count:>4}  {name}")
        trashed = size_of(TRASH) if TRASH.exists() else 0
        print(f"{human(sum(t[0] for t in table)):>7}  {sum(t[1] for t in table):>4}  total"
              f"   (trash: {human(trashed)})")
    elif cmd == "prune" and args:
        try:
            days = float(args[0])
        except ValueError:
            raise SystemExit("cch: prune takes a number of days, e.g. cch prune 90") from None
        prune(days)
    elif cmd == "restore" and args:
        print(f"Restored to {restore(args[0])}")
    else:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
