# cc-helper

**An unofficial helper for the [Claude Code](https://code.claude.com/docs) CLI.** It fills gaps the CLI leaves:

- **A session manager in your browser.** `cch ui` shows every session sorted into groups, with search, the full conversation, the files it edited, and buttons to resume, rename, regroup or trash.
- **A summary and a fitting title for every session.** `cch summarize` has Claude read each conversation and say what it was about, what got done and what's still open.
- **Every session in one picker.** `claude -r` only lists sessions started in the current folder. `cch` lists all of them, with real titles and a preview, and resumes each one in the folder it was started in.
- **Review what a session changed.** See every file a session edited, with each edit shown as a diff. This works without git and is still accurate after you commit.
- **Readable transcripts.** Turn any session into clean Markdown, without the tool noise, to read or share.
- **Screenshots for prompts.** Grab part of the screen and get a path you can paste straight into Claude.
- **Storage cleanup.** See how much disk your sessions use, move old ones to a trash folder, and restore them.

It's plain Python that uses only the standard library: `cch.py`, plus `cch_ui.py` for the browser page. It reads Claude Code's local session files. Only `cch summarize` sends anything anywhere: conversation text, to Claude, through your own `claude` command.

> Not made by or affiliated with Anthropic. "Claude" and "Claude Code" are Anthropic's trademarks.

## Install

You need Linux, Python 3.10 or newer, a recent [fzf](https://github.com/junegunn/fzf) (tested with 0.75), and [ripgrep](https://github.com/BurntSushi/ripgrep).

```sh
uv tool install git+https://github.com/C0deRatoR/cc-helper
# or: pipx install git+https://github.com/C0deRatoR/cc-helper
```

You can also copy `cch.py` anywhere on your `PATH` as `cch`, with `cch_ui.py` next to it if you want `cch ui`.

Optional, for specific commands:

| Command | Needs |
|---|---|
| `cch menu` | rofi, or any dmenu-style menu such as wofi, fuzzel or dmenu |
| `cch shot` | Wayland: grim, slurp, wl-copy. X11: maim, xclip |
| notifications | notify-send |

## Usage

```
cch                 picker over every session from every folder; Enter resumes it here
cch menu            the same list in rofi (or any dmenu-style menu); opens a new terminal
cch toggle          open or close the picker in its own terminal window (bind it to a hotkey)
cch ui [PORT]       session manager in your browser (default port 7377; --no-open to skip the browser)
cch rename ID       give a session a name; `claude -r NAME` finds it too
cch delete ID       move a session to the trash
cch summarize [--rename] [--force] [ID...]
                    a summary and a fitting title for each session, by `claude -p`
                    (default: every session without a current summary); --rename applies the title
cch summarize --auto  the same for a timer: see "Summarize new sessions automatically"
cch diff [ID]       files a session edited, each edit as a diff (default: latest session here)
cch read ID         the conversation as Markdown in your pager
cch export ID       the same Markdown on stdout
cch shot            screenshot a region and copy its path, to paste into a prompt
cch du              disk used by sessions, per project
cch prune DAYS      move sessions untouched for DAYS days to the trash
cch restore ID      bring a session back from the trash
cch purge DAYS      delete for good what has been in the trash for DAYS days (0: all of it)
```

### Keys in the picker

| Key | Action |
|---|---|
| Enter | resume the session |
| ctrl-f | switch between searching titles and searching inside whole conversations |
| ctrl-e | review the session's edits: each file with its diffs; Enter opens it in `$EDITOR` |
| ctrl-o | read the conversation in `$PAGER` (default `less -R`, or `more` if less isn't installed) |
| ctrl-r | rename the session |
| ctrl-d | move the session to the trash |
| Esc | quit |

Session titles use the name you set with `claude -n` or `cch rename` first, then Claude's own title, then your first prompt.

### The session manager (`cch ui`)

`cch ui` starts a small server on `127.0.0.1` and opens the page in your browser. Ctrl-C stops it.

- **Groups** come from titles. A session named `Hiring · Fix import` is in the group *Hiring*. A title without ` · ` falls into its project folder's group. Because a group is part of the name, `claude -r` and the picker show it too.
- **Move sessions** between groups with *Move to group*, by dragging them onto a group, or by ticking several and using the bar at the top. Double-click a group to rename it. Renaming it to an existing group's name merges the two.
- **Resume in terminal** opens the session in a new terminal window, in the folder it was started in (see `CCH_TERMINAL`). *Copy resume command* gives you the `cd … && claude --resume …` line instead.
- **Search inside** searches whole conversations rather than titles and summaries.
- **Summaries** show under each session. *Summarize* writes one for the open session, and *Use title* renames it to the title the summary suggests.
- Keys: `/` search, `j`/`k` move, `Enter` resume, `r` rename, `g` move to group, `x` select, `Delete` trash.

To keep it running, use a systemd user service. Tie it to the desktop session, not `default.target`: *Resume in terminal* opens a window, which needs the display variables the session provides. Save this as `~/.config/systemd/user/cch-ui.service`:

```ini
[Unit]
Description=cch ui: Claude Code session manager on http://127.0.0.1:7377
PartOf=graphical-session.target
After=graphical-session.target

[Service]
ExecStart=%h/.local/bin/cch ui 7377 --no-open
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
```

Then run `systemctl --user enable --now cch-ui` and bookmark http://127.0.0.1:7377/. After you update cch, run `systemctl --user restart cch-ui`.

The server only answers requests addressed to `127.0.0.1` or `localhost`, and changes need a token that only the served page has. Other web pages can't read your sessions or change them.

### Summaries (`cch summarize`)

`cch summarize` sends each session's conversation to Claude through `claude -p` and stores a short title, a summary of 1 to 3 sentences, and the group the session fits best in `~/.local/share/cc-helper/summaries.json`. With no IDs it does every session that has no summary yet, or that has grown since its summary. `--force` redoes all of them. `--rename` also renames each session to its title. A session already in a group stays there. One without a group joins the group Claude picked: Claude is shown your existing groups, and it names a new one only if none fits.

- It sends what `cch export` shows: what you typed, what Claude said, and one line per tool call. Tool output is left out. A long session sends its first 30,000 and last 90,000 characters.
- `claude` runs with no tools, no settings, no MCP servers and no saved session, so a conversation can't make it do anything, and summarizing doesn't add new sessions. Up to 4 run at once.
- The default model is Haiku. Set `CCH_SUMMARY_MODEL` to use another, for example `sonnet`.

#### Summarize new sessions automatically

`cch summarize --auto` handles sessions that have been quiet for 30 minutes and have no current summary. It leaves open sessions alone, so it doesn't summarize them again every time they grow. A new session gets a summary, is renamed after its work, and joins the group it fits best. A session that already had a summary and has grown since gets a new summary, but keeps its name, in case you chose that name yourself.

Run it every 30 minutes with a systemd user timer. Save `~/.config/systemd/user/cch-summarize.service`:

```ini
[Unit]
Description=cch: summarize Claude Code sessions quiet for 30 minutes

[Service]
Type=oneshot
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/cch purge 14
ExecStart=%h/.local/bin/cch summarize --auto
TimeoutStartSec=30min
```

and `~/.config/systemd/user/cch-summarize.timer`:

```ini
[Unit]
Description=cch: summarize quiet Claude Code sessions every 30 minutes

[Timer]
OnBootSec=10min
OnUnitActiveSec=30min

[Install]
WantedBy=timers.target
```

The first `ExecStart` also deletes for good what has been in the trash for 14 days. Leave it out to keep the trash. Then run `systemctl --user enable --now cch-summarize.timer`. To see what it did, run `journalctl --user -u cch-summarize`. `claude` must be on the `PATH` the service sets, and signed in.

## Configuration

Configuration is through environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `CCH_TERMINAL` | `xdg-terminal-exec` | Terminal used to open new windows, for example `kitty`, `foot`, `alacritty -e` or `wezterm start --` |
| `CCH_TOGGLE_TERMINAL` | `$CCH_TERMINAL` | Terminal used by `cch toggle`, for example `kitty --start-as=fullscreen` |
| `CCH_CLAUDE_ARGS` | *(none)* | Extra flags for `claude` when resuming, for example `--model opus` |
| `CCH_SUMMARY_MODEL` | `haiku` | Model `cch summarize` uses |
| `CCH_MENU` | `rofi -dmenu -i -p Claude` | Menu for `cch menu`, for example `wofi --dmenu` or `fuzzel --dmenu` |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Where Claude Code keeps its data (Claude Code reads this too) |

## Hotkeys

Window managers usually don't read your shell's rc files. Set the variables inline, as below, or in `~/.config/environment.d/`. Use the full path to `cch` if `~/.local/bin` isn't on the window manager's `PATH`.

**Hyprland** (`hyprland.conf`):

```
bind = SUPER, O, exec, env CCH_TERMINAL=kitty cch menu
bind = SUPER SHIFT, O, exec, env CCH_TOGGLE_TERMINAL="kitty --start-as=fullscreen" cch toggle
bind = SUPER ALT, O, exec, cch shot
```

**Sway / i3**:

```
bindsym $mod+o exec env CCH_TERMINAL=foot cch menu
bindsym $mod+Shift+o exec cch toggle
bindsym $mod+Mod1+o exec cch shot
```

How `cch toggle` works: it opens the picker in a new terminal window, and running it again closes that window. To open it full screen, use a terminal flag (kitty: `--start-as=fullscreen`) or a window rule in your window manager.

## How it works

- **Where sessions come from:** Claude Code stores each session as `~/.claude/projects/<folder>/<session-id>.jsonl`. This format is undocumented and can change in any Claude Code update. The tests cover every part `cch` relies on, so a format change shows up as a failing test.
- **Speed:** the session list is cached in `~/.cache/cc-helper/`, and only changed sessions are read again. In practice that's about 0.04 s for 100+ sessions totalling over 600 MB.
- **Diffs** are built from the session's own Edit and Write calls, and failed calls are skipped. A Write shows the whole file as added, because the session doesn't record what it overwrote.
- **Full-text search** runs over the raw files, so text from tool output can match too.
- **Renaming** writes the same records `claude -n` does.
- **Writes:** `cch` only writes to session files when you rename one, or move one to a group, which is a rename. A rename keeps the file's modified time, so the list order stays the same. A session that was cut off mid-line gets the rename on a new line of its own. Everything else reads them, or moves them as a whole.

## Trash

`delete` and `prune` never delete anything, only `purge` does. They move sessions, together with their `<id>/` folders, to `~/.local/share/cc-helper/trash/`. Sessions changed in the last 2 minutes are refused, because they may still be open. Bring one back with `cch restore ID`. To free the space for good:

```sh
rm -r ~/.local/share/cc-helper/trash
```

## Development

```sh
python -m unittest
```

## License

GPL-3.0-or-later, see `LICENSE`.
