# GhosthandMCP

An MCP server that lets Claude drive your Windows mouse, keyboard, and screen.
macOS and Linux support is experimental and untested — see [Platforms](#platforms).

Claude Desktop and Claude Code run the model under **your existing Claude
subscription** and call this server's tools locally. This process never calls
the Anthropic API, so it costs no API credits.

A small marker follows Claude's clicks on your screen so you can watch it work.
Claude cannot see that marker — it is excluded from the screenshots.

> Not affiliated with or endorsed by Anthropic. "Claude" is a trademark of
> Anthropic; it appears here only to describe what this server works with.

## Requirements

- Windows 10 (2004 or later) or Windows 11 — or, experimentally, macOS or Linux
  (see [Platforms](#platforms))
- Python 3.10 or later
- Claude Desktop or Claude Code, signed in

## Install

```powershell
python -m pip install ghosthand
```

That is the whole install. It puts a `ghosthand` command on your PATH, which is
what your MCP client launches — so there is no clone to keep, and no working
directory to get right.

`comtypes` comes with it. That is what `find` uses to read controls without
taking a screenshot, and it is the main reason to prefer this server over one
that reads pixels. If it is ever missing the server still starts and still
registers every tool; `find` reports itself unavailable and everything falls
back to screenshots.

To work on the source instead, see [Development](#development).

## Platforms

**Windows is the platform this was built and tested on.** Everything in this
README describes Windows.

**macOS and Linux are experimental and untested.** The server installs, starts
and registers every tool there, and its test suite passes on Linux, but nobody
has yet driven a real Mac or Linux desktop with it. Expect rough edges, and
please open an issue with what you find.

What works on all three: `get_screen_info`, `screenshot`, `click`, `move_mouse`, `drag`,
`scroll`, `press_key`, `type_text`, `run_sequence`, `wait` and `finish`.

What is Windows-only for now, and what happens instead:

| Feature | Elsewhere |
|---|---|
| `find`, `read`, `set_value` (UI Automation) | Report themselves unavailable; Claude works from screenshots, which still work everywhere. |
| On-screen marker and status badge | Off. Clicks still happen; you just do not see a marker. |
| Bringing your Claude window back on `finish` | Off; focus stays where the task left it. |
| Elevated-window detection | Not needed — there is no UIPI. |

**macOS:** grant your MCP client (Claude, or the terminal running Claude Code)
**Accessibility** and **Screen Recording** in System Settings → Privacy &
Security. Without Accessibility, clicks and keystrokes are silently discarded;
without Screen Recording, screenshots show only the wallpaper.
`get_screen_info` tells Claude which of the two is missing. Shortcuts use
`cmd`, and `type_text` pastes with Cmd+V.

**Linux:** an **X11** session is needed. Wayland refuses synthetic input and
screen capture to ordinary programs, so under Wayland clicks may do nothing
and screenshots may be blank; `get_screen_info` warns when it detects one.
Install `xclip` or `xsel` (or `wl-clipboard`) so `type_text` can paste; without
one it falls back to typing character by character. If the server fails to
start with an Xauthority error, `touch ~/.Xauthority` fixes it.

## Connect it

### Claude Desktop

Edit `%APPDATA%\Claude\claude_desktop_config.json`, using the full path to
wherever you cloned it:

```json
{
  "mcpServers": {
    "ghosthand": {
      "command": "ghosthand"
    }
  }
}
```

Restart Claude Desktop. The tools appear under the connectors icon.

### Claude Code

```powershell
claude mcp add ghosthand -- ghosthand
```

Both use the `ghosthand` console script that `pip install -e .` puts on your
PATH, so neither needs a working directory. `python -m ghosthand` works too,
provided the package is installed.

The key you use here (`ghosthand`) becomes the tool prefix — `mcp__ghosthand__click`.

## Use it

Ask for what you want in plain language:

> Open Notepad and type a shopping list for pancakes.

Claude takes a screenshot, decides where to click, and works through the task.
Your client asks you to approve each tool call the first time.

## Tools

| Tool | What it does |
|---|---|
| `get_screen_info` | Reports the coordinate space Claude should use |
| `find` | Finds controls by name, without a screenshot; returns handles |
| `read` | Reads one control's current value |
| `set_value` | Sets a value directly — drop-downs, sliders, checkboxes |
| `screenshot` | Captures the screen, or a region of it |
| `click` | Clicks a control by handle, or a point — left, right or middle; single, double or triple; optional held modifiers |
| `move_mouse` | Moves the pointer without clicking |
| `drag` | Presses, drags, releases; optional held modifiers |
| `scroll` | Scrolls under a point — up, down, left or right |
| `type_text` | Enters text into a named field, or whatever has focus |
| `press_key` | Presses a key or combination |
| `wait` | Pauses, capped at 5 seconds |
| `finish` | Clears the on-screen badge when the task is done |
| `run_sequence` | Runs up to 12 predictable actions in one call |

**Looking does not have to mean taking a picture.** `find("Save")` reads the controls
applications already publish for accessibility and returns them as text with handles:

```
e1  [Button] 'Save' in 'Toolbar'  (412, 96)
```

Claude then clicks the handle — `click(target="e1")` — instead of estimating a coordinate
off an image. Measured on this machine, a cold scan of Control Panel costs **22 ms and a
few hundred bytes**, against **66 ms and 240 KB** for the screenshot it replaces, and it
removes misclicks caused by misreading a picture.

It still moves the real mouse and still shows you the marker. Ghosthand could invoke
controls invisibly through the same interface and chose not to: a run you cannot see
happening is not what this is for.

Some windows publish nothing — games, drawing canvases, and older toolkits paint their own
controls. `find` says so, and Claude falls back to screenshots. That path is not going
away.

**Every action returns evidence of what it did.** If the change can be confirmed from the
accessibility tree you get a line of text; if it cannot, you get the picture automatically.
Either way Claude does not need to follow a click with a screenshot, which removes a whole
model round trip per step — and the round trip, not the click, is what you actually wait
for. On a real Control Panel task that took this server's share of the work from 28 calls
down to 14.

Two ways to make each call cheaper still:

- **Regions.** Any action or `screenshot` accepts `region: [x, y, width, height]` and
  sends only that rectangle. A dialog-sized 480×360 crop is 74 KB against 304 KB for
  the full screen, and about a sixth of the image tokens. The reply states the region's
  offset so coordinates still map back correctly.
- **Batching.** `run_sequence` takes several steps you can already predict — opening a
  menu and picking a known item, working a dropdown — and runs them under one call. It
  stops at the first step that does not happen and tells you which, so a wrong guess
  costs the rest of the batch and nothing else.

Note that `run_sequence` means one approval in your client covers every step in it. It
is capped at 12 steps for that reason, and your client shows you the whole list before
you approve it.

Shell access and file editing are deliberately **not** included. This server
does computer control and nothing else; pair it with the filesystem MCP server
if you want file access.

## Knowing when it is working

A small badge appears in the **top-right** of your screen on Ghosthand's first
action and stays there for the whole task, so you are never left wondering
whether it is still working or finished:

- **Bright dot, naming the action** — an action is executing right now
  (`clicking (480, 300)`, `typing "shopping list"`)
- **Dim dot, "thinking…"** — nothing is executing; Claude is deciding what to
  do next, reading something, or running something else
- **Gone** — the task is over

The badge deliberately survives long pauses. This server is never told a task
has ended — the pause where Claude decides the next click looks exactly like
the pause after the last one — so it clears when Claude calls the `finish`
tool, with a three-minute backstop if that never comes. An earlier version
retired it after eight seconds of quiet and it blinked out mid-task, which is
worse than useless: a missing badge reads as "finished".

The cursor marker is separate and goes sooner, after eight seconds. It points
at one click and is stale almost immediately, so leaving it up would have the
same problem in reverse — an orange ring on your desktop aiming at something
that happened a minute ago.

Claude cannot see either of them — both are excluded from screenshots.

When Claude calls `finish`, Ghosthand also **brings your Claude window back to
the front** — the terminal running Claude Code, or Claude Desktop — so you land
on Claude's answer instead of the app it was driving. It finds that window from
its own process tree rather than guessing, and if it cannot find it, it leaves
focus where it is. Windows Terminal brings back the window, not a particular
tab. Set `GHOSTHAND_RETURN=0` to turn this off.

## Stopping it

**Your client is the safety gate.** It asks before each tool call, and denying
one stops that action.

The one thing that works mid-action: **slam the pointer into any corner of the
screen.** `pyautogui`'s failsafe aborts the action. All four corners are armed,
not just the top-left.

That cuts both ways, so it is worth knowing before your first run: the check
happens *before* the pointer moves, so a mouse already parked in a corner —
bottom-right, by the clock, is where most people leave one — aborts every
action without anything having travelled anywhere. Ghosthand says so in as many
words when it happens. Move the mouse off the corner and carry on.

Be aware that enabling "always allow" for these tools removes the per-call
prompt, and nothing in this server will stop a sequence once it starts.

## Settings

Environment variables, set in your client's MCP config:

| Variable | Default | Meaning |
|---|---|---|
| `GHOSTHAND_MAX_EDGE` | `1280` | Long edge of screenshots sent to Claude. Lower is faster and lighter on context; higher reads small text better. Capped at 2576. |
| `GHOSTHAND_CURSOR` | `1` | Set `0` to turn off the on-screen marker. |
| `GHOSTHAND_UIA` | `1` | Set `0` to turn off element lookup, so `find` is unavailable and everything uses screenshots. |
| `GHOSTHAND_RETURN` | `1` | Set `0` to stay put when Claude calls `finish`, instead of bringing your Claude window back to the front. |

Example:

```json
"env": { "GHOSTHAND_MAX_EDGE": "1024", "GHOSTHAND_CURSOR": "0" }
```

## How text entry works

`type_text` pastes through the clipboard rather than synthesising a key event
per character, and restores whatever you had copied afterwards.

Per-character typing races the target application: a capital needs shift held
across the keystroke, and if the app has not processed the shift keydown yet it
records the lowercase letter. In practice that turned `Milk` into `milk` and
dropped newlines outright. Pasting has no per-character events, so the race
cannot occur — and it handles text that cannot be typed at all through
synthetic keystrokes, such as accented characters, emoji and CJK.

If the clipboard is locked by another process, it falls back to typing.

## Elevated windows

Windows discards synthetic input aimed at a window owned by a more privileged
process — Task Manager, `regedit`, Device Manager, most installers. It does not
refuse it: the click reports success and nothing happens.

These tools detect that and say so instead, naming the window's privilege level
and yours. The fix is to start Claude Desktop or Claude Code **as
Administrator**, so this server inherits that privilege; a running process
cannot elevate itself, and a new one could not inherit the pipe this server
talks over.

The UAC consent dialog itself is still yours to click. It draws on a separate
secure desktop that nothing can screenshot or click, which is exactly the
control that stops software approving its own elevation.

## Known limitations

- **Primary monitor only.**
- **macOS and Linux are experimental and untested** — see [Platforms](#platforms).
- **`find` only sees what an application publishes.** Games, drawing canvases and some
  older toolkits implement no accessibility at all and are invisible to it; screenshots
  still work everywhere.
- **Inspecting Chrome with `find` switches Chrome into full accessibility mode**, which
  has a small ongoing cost to Chrome's own performance for as long as it stays on.
- **The marker turns itself off if it cannot be hidden from screen capture.**
  A marker Claude could see would put a cursor in every screenshot that is not
  really on your desktop, which is worse than no marker.
- **These are ordinary MCP tools, not the API's purpose-built computer-use
  tool.** Claude reads screenshots and produces coordinates either way, but
  reliability on fiddly interfaces may differ.
- **How far a task runs before you have to intervene is up to your client**,
  not this server.

## Development

```powershell
git clone https://github.com/WasimVorvoi/GhosthandMCP.git
cd GhosthandMCP
python -m pip install -e ".[dev]"
python -m pytest -v
```

The `-e` install matters for the same reason the plain install does: it puts
`ghosthand` on your Python path so your MCP client can launch it from any
directory. Without it the client starts the server, the import fails, and it
connects while exposing **zero tools** — which looks like a broken server
rather than a missing install. Edits to the source then take effect straight
away; it is not a copy.

None of the tests require an interactive desktop; the on-screen marker and
the live MCP handshake are verified manually. On Linux, importing pyautogui
needs an X server, so CI runs the suite under `xvfb-run`.

## Licence

MIT — see [LICENSE](LICENSE).
