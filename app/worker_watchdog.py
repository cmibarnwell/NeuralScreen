"""Worker heartbeat accounting and the wedge verdict (12-15 deadlock fix, leg 2).

The 12-15 desktop lockup had two halves. The first was a race inside the
worker: RNSZ (the live resize) released the NGX feature and the textures
while the Frame Generation presenter - a thread of its own - still held
references to them, and the driver went into an uninterruptible wait that
no kill could reach (fixed natively: the RNSZ handler stops the presenter
before it releases anything; see tests/test_hotresize_deadlock.py).

The second half was what the program did AFTER a worker wedged: the frame
loop's 5 s silence timeout treated a kernel-wedged worker like a dead one
and restarted it - piling a second worker onto a GPU whose first worker
could not even be killed. The restart_worker docstring has warned about
exactly that since 1.7.x: initialising a new process concurrently on the
same GPU hangs or kills it.

This module holds the decisions that close the second half, as pure
functions so they are testable without a worker, a window, or Windows:

* the heartbeat count - how many frame-reply slots the worker has missed
  (one slot is the frame loop's own recv budget, HEARTBEAT_BUDGET_S; the
  worker's stdout reader stamps WorkerReader.last_reply_at on every reply
  it hands back, so the age is read straight off the reader);
* the wedge verdict - RESTART when the worker is gone (a dead process is
  cheap to replace), STAND DOWN when it is alive but could not be reaped
  (that worker still owns the GPU, its topmost picture, and - on a wedged
  kernel wait - every kill the program has).

Standing down turns NR off and hides the overlay (_stand_down in main.py);
the worker-side stall watchdog (NS_WORKER_STALL_MS in the worker) takes the
picture down from the inside within its own budget. A hang therefore
degrades to "the overlay disappears" - never "the desktop locks": no path
here starts a second worker on a GPU that still holds an unreaped one.

The hook question, answered once: this program registers no low-level
input hooks (no keyboard or mouse LL hook of any kind) - the hotkeys are
RegisterHotKey bindings, per-thread and released with the process
(grep-verified, and tests/test_hotresize_deadlock.py pins that). The
input-relevant surface of a wedged worker is its topmost picture, and that
is what the stall watchdog hides and the kill budget terminates.
"""
from __future__ import annotations

#: One heartbeat slot: the frame loop's own recv budget (main.py waits 5 s
#: for a frame reply before it calls the worker silent). The worker's stall
#: watchdogs sit far above this on purpose - a missed frame slot is the
#: CLIENT's cue to look, not the worker's cue to hide.
HEARTBEAT_BUDGET_S = 5.0

#: A worker that has missed this many heartbeats AND could not be reaped is
#: stood down on the first sighting - there is no third strike for a process
#: that survives terminate() and kill().
STAND_DOWN_AFTER_MISSED = 1

#: The two verdicts of wedge_verdict, spelled once.
RESTART = "restart"
STAND_DOWN = "stand_down"


def missed_heartbeats(silence_s: float,
                      budget: float = HEARTBEAT_BUDGET_S) -> int:
    """How many heartbeat slots a silence of `silence_s` seconds spans.

    floor(silence / budget), at least 1 once any silence is reported: the
    slot currently being waited out is missed from its first instant, so a
    4.9 s silence (under one full budget) still reads as one missed
    heartbeat rather than zero.
    """
    if silence_s <= 0:
        return 0
    return max(1, int(silence_s // budget))


def wedge_verdict(worker_alive: bool, reaped: bool) -> str:
    """RESTART or STAND_DOWN, given what the shutdown cascade achieved.

    * worker gone (the pipe closed, poll() answered): RESTART - replacing a
      dead process is the normal path and always was.
    * worker alive but reaped by the cascade: RESTART - it answered
      terminate(), which is what a slow-but-killable worker does.
    * worker alive and NOT reaped (terminate() and kill() both left it
      standing - the signature of an uninterruptible D3D/NGX wait):
      STAND_DOWN. Starting a second worker on that GPU is the pile-up the
      12-15 lockup recorded; the caller hides the overlay and turns NR off
      instead, and the worker's own stall watchdog ends it from the inside.
    """
    if not worker_alive:
        return RESTART
    if reaped:
        return RESTART
    return STAND_DOWN


def silence_note(silence_s: float, verdict: str) -> str:
    """The log line for a silent worker: age, missed count, and the verdict."""
    missed = missed_heartbeats(silence_s)
    return (f"worker silent for {silence_s:.1f}s "
            f"({missed} missed heartbeat{'s' if missed != 1 else ''}) - "
            f"{'alive but unreapable: standing down, NR OFF' if verdict == STAND_DOWN else 'gone: restarting'}")