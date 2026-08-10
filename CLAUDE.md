# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Ghosthand is an **MCP server** (stdio transport) exposing ten Windows desktop-control
tools: screenshot, mouse, keyboard. Published as `GhosthandMCP`.

The single most important structural fact: **this process never calls a model.** The MCP
client (Claude Desktop / Claude Code) runs inference under the user's own subscription
and calls these tools locally, so there is no API spend. There is also **no agent loop
and no safety layer here** — the client is the only gate. Only `pyautogui.FAILSAFE`
(top-left corner slam) aborts mid-action.

**`run_sequence` is the one deliberate exception to "one call, one action."** It runs up
to `MAX_SEQUENCE_STEPS` (12) actions under a single client approval, which is a real
weakening of the safety story and was accepted knowingly: the round trip to the model,
not the click, is what makes a task slow, so batching predictable steps is the only way
to cut wall-clock time without touching inference. The exposure is bounded three ways —
the step cap, an immediate stop at the first step that does not happen, and the client
still seeing every step in the call before approving it. Do not raise the cap to buy
speed; past a dozen steps the model is guessing at an interface it has not looked at.

Do not add a confirmation layer, risk classifier, or abort hotkey. Relying entirely on
the client is a deliberate decision, not an oversight.

Shell access and file editing are deliberately **not** exposed as tools. This server does
computer control and nothing else.

## Commands

```powershell
python -m pip install -e .        # required — see below
python -m pytest -v               # full suite (100 tests, no display needed)
python -m pytest tests/test_screen.py -v
python -m pytest tests/test_screen.py::test_annotate_passes_through_when_no_point -v
python -m pytest -k clipboard -v
```

The editable install is not optional. It puts `ghosthand` on the Python path and creates
the `ghosthand` console script, so the client can launch the server from any working
directory. Without it the client starts the server, the import fails, and it **connects
while exposing zero tools** — which reads as a broken server rather than a missing
install. If you change `pyproject.toml`'s entry points or package list, re-run it.

After reinstalling, the user must re-register the server:

```powershell
claude mcp remove ghosthand
claude mcp add ghosthand -- ghosthand
```

No linter or formatter is configured.

## Architecture

Six modules under `ghosthand/`. The parts that need more than one file to understand:

**Coordinate space is scaled, and converted in exactly one place.** Screenshots are
downscaled (`GHOSTHAND_MAX_EDGE`, default 1280) before being handed to the model, so the
coordinates Claude returns are *not* physical pixels. `Screen.to_screen` and
`Screen.to_model` in `screen.py` are the only places scale arithmetic is allowed to
happen. `actions.py` converts on the way in; `server.py` converts again for the overlay.
Duplicating that maths anywhere else is how clicks start landing in the wrong place.

**A region capture moves the origin, and the offset is the whole safety story.**
`Screen.capture(region=...)` returns a crop whose top-left is no longer the screen's,
so every coordinate read off that image is short by `Frame.origin_x/origin_y`. The
model is told the offset in the same text block as the image, because it has no other
way to know. `clamp_region` is pure and never raises: a crop is a speed optimisation,
and it must never become the reason a click fails, so a nonsense region collapses to a
pixel at the nearest edge rather than throwing.

**Actions return the screen they produced, and that is where the speed came from.**
Measured on the Control Panel demo: ~5.7 s per MCP call, of which this server's own
work is ~80 ms to capture and ~250 ms to click — about 3%. Nothing that makes the
server faster can matter; only calling the model fewer times can. Fusing the frame into
each action removed one full round trip per step (28 calls to 14 on that demo), which is
why `SERVER_INSTRUCTIONS` now tells Claude in as many words *not* to call `screenshot`
after an action. That sentence is load-bearing: without it the model asks for the
picture it was just handed and the saving evaporates.

**An unchanged screen is reported, not resent.** `_last_capture` holds `(region, digest)`
and suppresses a byte-identical repeat. It is keyed by region on purpose — a crop and a
full frame hash differently while showing the same desktop, and comparing across the two
would claim "unchanged" for a picture the model has never actually seen.

**DPI awareness must run before anything measures the screen.** Without
`enable_dpi_awareness()`, Windows reports scaled logical pixels (e.g. 1638×1024) while
`mss` captures physical ones (2048×1280), and every click is off. `main()` calls it
first, and `Screen.__init__` calls it again defensively.

**Two threads.** The MCP handler runs on FastMCP's thread; Tk must be created and driven
from one thread of its own. `CursorOverlayService` (`overlay.py`) owns a hidden Tk root on
a daemon thread and drains a `queue.Queue` from an `after()` pump. Every public method is
safe to call from the MCP thread. `glide_to` **blocks** the caller until the marker
arrives — deliberately, so the click cannot fire while the marker is still travelling —
with a bounded wait so a wedged Tk thread cannot stall a tool call.

**The marker proves it is invisible to capture rather than assuming it.** A marker Claude
could see would put a phantom cursor in every screenshot. `verify_capture_exclusion` does
a *differential* test: capture with exclusion on, capture with it off, and require the
difference. An absolute "are there accent pixels?" test gives false positives from warm
desktop colours and false negatives from a marker that never rendered. If exclusion
cannot be proven, the service degrades to doing nothing.

**The status badge exists because the server cannot answer "are you done?".**
`StatusBadge` (top-right, capture-excluded like the marker) reports `acting`
while a tool call runs and `thinking` between calls. It rides on the marker's
exclusion verdict rather than being verified separately: same API, same
process, and an unexcluded badge would caption Claude's own actions into every
screenshot Claude then reads.

**The two cues keep different clocks, and that is the whole design.** The
marker points at one click and is stale seconds later, so `MARKER_IDLE_SECONDS`
retires it at 8 s. The badge answers "still on this task?", which stays true
across the long gaps where Claude is thinking or busy elsewhere — retiring it
on the marker's clock made it blink out mid-task, and a *missing* badge reads
as "finished". So `STATUS_IDLE_SECONDS` is 180 s and is only a backstop: the
real signal is the `finish` tool, which `SERVER_INSTRUCTIONS` tells Claude to
call when the task is done. That call is the one piece of knowledge in this
file; everything else here is inferred from silence.

`server._status()` is a context manager that drops back to `thinking` in a
`finally`, so the badge never sits claiming to be mid-click after a failure.

**The Tk interpreter must stay reachable only from the thread that owns it.**
Three separate things break this, and each aborts the process with
`Tcl_AsyncDelete: async handler deleted by the wrong thread`:

- `tk.Tk()` records the first root in the process as the module global
  `tkinter._default_root`. Ours is built on the overlay thread, so leaving it
  there hands the *main* thread — where interpreter finalisation runs — a
  reference to an interpreter it does not own. `_run` clears it; every widget
  here passes its master explicitly, so nothing needs the default.
- `destroy()` alone is not enough. The Python wrappers survive it, and whichever
  thread later collects them runs Tkinter teardown *there*, so the stop handler
  drops `_overlay` and `_badge` itself and returns immediately — anything after
  it would touch a destroyed root, and asking for the next `after()` is itself
  a TclError.
- **`stop()` must not join the Tk thread.** Blocking the caller while that
  thread dismantles its own interpreter reproduced the abort every time;
  posting the command and returning is the measured-clean path.

An abort *replaces the process exit code*, so a run where every check passed
still reports failure — which is how this cost several rounds to pin down.

**Caption placement is measured, not hardcoded.** The badge's caption sits at
`bbox(title)[2] + 10`, because the rendered width of "GHOSTHAND" depends on the
font Windows resolves, and a fixed offset drew the caption on top of the title.
`StressTest`-style visual checks are the only way to catch this: the badge is
excluded from capture, so it can ship looking broken and no screenshot will
show it. Turn exclusion off, capture, turn it back on.

**Screenshots are JPEG, and the two settings are load-bearing.** `q95` with
`subsampling=0` measured 36.9 dB PSNR on high-gradient pixels against the lossless
encode of the identical resize — past the ~33.5 dB that the usual 40 dB whole-frame
"visually lossless" figure works out to on edges alone. PIL's default chroma
subsampling below q95 is 4:2:0 and costs a further 6.8 dB on coloured text, which
is most of a desktop. Do not lower either without re-running
`StressTest/stress.py pipeline`; it separates filter error from codec error, which
is the only way to see which knob is actually paying.

**`pyautogui.PAUSE` is 0, and the one delay that matters is explicit.** pyautogui
sleeps `PAUSE` after every call it exposes, including the final click that nothing
waits on. `MOVE_SETTLE_SECONDS` is applied after a pointer move so hover-activated
controls register before the press. `PASTE_SETTLE_SECONDS` reads 0.20 rather than
0.15 for the same reason: pyautogui's own pause used to run after the Ctrl+V, so
0.20 is the window that was always really in effect.

**Text entry pastes, it does not type.** `_type_text` in `actions.py` saves the clipboard,
pastes with Ctrl+V, and restores it. Per-character synthetic keystrokes race the target's
message pump — a capital needs shift held across the keystroke, and `Milk` came out as
`milk`. Typing survives only as a fallback for a locked clipboard.

**The glide is paced by the Windows timer tick, not by its own arithmetic.**
`CursorOverlay.glide_to` animates with chained Tk `after()` calls, and Windows
schedules timers on a ~15.6 ms tick that `after` rounds up to. Anything from 16 to
31 ms costs the same two ticks, so the original `DEFAULT_DURATION_MS = 300` over 12
steps asked for `after(25)` and produced a **405 ms** glide, not 300 — and every
click blocked on it. `FRAME_INTERVAL_MS` caps the per-frame interval at one tick,
which is also why it must stay at 15 rather than 16: when another process raises
the system timer resolution to 1 ms, 15 still lands at ~15 ms while 16 swings
between 16 and 31. Retune the animation by measuring, never by arithmetic —
`StressTest/stress.py overlay` prints the real table.

**Input into a more privileged window is discarded, not refused.** Windows UIPI
drops synthetic input aimed at a higher-integrity window; `SendInput` returns
success and `pyautogui.click` returns normally, so without `privilege.py` the tool
reports a click that never landed and Claude reasons on from a false premise.
`Executor` consults its `guard` before moving the pointer and returns the reason
instead. `privilege.explain_block` holds the decision as a pure function so it is
testable without a window at a particular privilege level. Nothing here elevates:
a running process cannot raise its own integrity level, and a new process could
not inherit the stdio pipe that is the MCP connection.

**Modifiers are held by the executor, not expressed as key combos.** Ctrl+click is
a mouse action with a key held across it, which `press_key` cannot express — it
releases before the click is issued. `Executor._holding` presses, yields, and
releases in reverse order inside a `finally`, because a modifier left down
silently reinterprets every later keystroke with nothing on screen to explain why.

**`SERVER_INSTRUCTIONS` in `server.py` is a product surface, not a comment.** It is the
closest thing MCP has to a system prompt, and it deliberately pushes Claude toward
clicking visible controls instead of pressing keyboard shortcuts — a run driven by
accelerators shows the user nothing, which defeats the on-screen marker. Editing that
string changes behaviour as much as editing code does.

## Windows / ctypes rules

These have each caused a real bug in this repo:

- **Always set `argtypes` and `restype`** on any ctypes function taking or returning a
  handle. Without them, 64-bit handles are silently truncated to 32 bits. This bit three
  separate times (`clipboard.py`, `overlay.py`).
- **`WS_EX_LAYERED` without `SetLayeredWindowAttributes` is an invisible window.** It maps,
  it reports `IsWindowVisible == True`, it has a correct rectangle, and it paints nothing.
  See `make_opaque`. Changing extended styles can also drop those attributes, so re-apply.
- **`SetWindowDisplayAffinity` needs a genuine top-level HWND.** Tk's `winfo_id()` returns
  a *child*, which is rejected with `ERROR_INVALID_PARAMETER` (87). Use `toplevel_hwnd`.
- **Overlay code never raises.** A viewing aid must not be able to fail a tool call; the
  functions in `overlay.py` swallow exceptions and report failure through return values.

## Vestigial code from the previous build

This project began as a GUI app that called the Anthropic API directly. That app has been
deleted. Three things it left behind are still in the tree with no production caller:

- `screen.annotate` — drew a crosshair into the old timeline view. Tests only.
- `note_agent_move` / `seconds_since_agent_move` / `reset_agent_move` in `actions.py` —
  fed a corner watcher in a `safety.py` that no longer exists.
- the `cursor_position` action in `Executor.run` — no MCP tool wraps it.

Their comments and docstrings still reference a timeline, a status panel, and `safety.py`.
Treat those references as historical; don't go looking for the files.

## Testing

Tests must not require a display — the on-screen marker and the live MCP handshake are
verified by hand. That constraint is why the tricky logic is factored into pure functions
(`glide_path`, `clamp_to_screen`, `compute_scale`, `exclusion_confirmed`) that can be
tested without Tk or a monitor.

## Local-only notes

`docs/superpowers/specs/` is gitignored and holds the two design specs for the cursor
overlay and the MCP server — the record of *why* things work this way. They carry local
paths, which is why they are not published.
