r"""The 12-15 hot-resize deadlock: the serialization and the watchdogs, pinned.

The incident (t_723ca6e4 comment 12-15 12:44): the Admiral mid-Starfield,
NR+FG live, a Boost rung changed mid-frame -> the render worker went into an
uninterruptible D3D/NGX wait, Stop-Process was ineffective, and its topmost
fullscreen picture held the whole desktop's input until a tree-kill.

The race, found by reading the fork at 18e96fc: the RNSZ handler (the live
resize) releases the NGX feature and the textures while the Frame Generation
presenter - a thread of its own (frame_generation.inl) - still holds
references to them. StopFgPresentation() was called from the present, bypass
and format-change paths, but never from RNSZ.

What this test pins, in the order the fix was built:

LEG 1 - the serialization (native source contract):
* the RNSZ size-change path calls StopFgPresentation() BEFORE the fence
  drain and the release of the feature/textures - a rung change mid-frame
  waits for the pipeline instead of racing it;
* no low-level input hook (WH_KEYBOARD_LL / SetWindowsHookEx) exists
  anywhere in the program's own code - the input-relevant surface of a
  wedged worker is its picture, and that is what the watchdogs take down.
  If a hook is ever added, this test fails on purpose: the wedge-holder
  risk it carries must be reviewed against the 12-15 incident first.

LEG 2 - the watchdogs:
* the worker stamps a loop phase/beat around every message (phase 1 =
  processing, phase 0 = waiting for the next - a silent CLIENT is phase 0,
  never a false stall) and an independent thread hides the picture past
  NS_WORKER_STALL_MS and self-terminates the worker past
  NS_WORKER_STALL_KILL_MS;
* the launcher's heartbeat accounting (app/worker_watchdog.py): the silence
  age is N missed heartbeat slots, and a worker that is alive but could not
  be reaped gets the STAND DOWN verdict - never a second worker piled onto
  its GPU;
* the pipeline enforces the verdict: shutdown_worker reports whether the
  worker was actually reaped, restart_worker raises WorkerUnreapedError on
  an unreaped worker (and marks it so a later shutdown does not burn the
  20 s cascade again), and starts a new worker only when the old one is
  gone. The pipeline section needs the Windows runtime (ctypes.windll) and
  skips itself elsewhere; the pure-logic and source-contract sections run
  anywhere.

Run:  runtime\python.exe tests\test_hotresize_deadlock.py
"""
import re
import sys
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "app"))  # the modules live in app/

import worker_watchdog  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


# --- Leg 1 + the worker side: the native source contract -------------------
# Pure file reads: the serialization and the watchdogs live in C++ that only
# compiles on Windows, so their PRESENCE and ORDER are pinned here and their
# behaviour is compiled + run by the suite's Windows stages.
print("[native source contract]")
CPP = (BASE / "native" / "dlss5-feed-host64.cpp").read_text(encoding="utf-8-sig")

# 1. RNSZ serialization: StopFgPresentation() between the resize log and the
#    first release - the presenter is joined before any resource dies.
i_log = CPP.find('Log("[video] RNSZ: work')
i_stop = CPP.find("StopFgPresentation();", i_log)
i_release = CPP.find("SafeReleaseFeature(h.feature);", i_log)
check("RNSZ: the resize log is found", i_log > 0)
check("RNSZ: StopFgPresentation() follows the resize log",
      i_stop > i_log, "no StopFgPresentation after the RNSZ log")
check("RNSZ: StopFgPresentation() precedes the feature release",
      0 < i_stop < i_release,
      "the presenter must be stopped BEFORE the resources are released "
      "(the 12-15 wedge: releasing under a live presenter)")
check("RNSZ: the release is within reach of the resize (bounded region)",
      0 < i_release - i_log < 4000)

# 2. The stall watchdog: globals, budgets, stamps, hide, self-terminate.
check("worker: the loop phase/beat/stall globals are declared",
      all(s in CPP for s in ("static std::atomic<int>           g_loop_phase{0};",
                             "static std::atomic<ULONGLONG>     g_loop_beat{0};",
                             "static std::atomic<bool>          g_stall_hidden{false};")))
check("worker: the stall budgets are env-pinned",
      "NS_WORKER_STALL_MS" in CPP and "NS_WORKER_STALL_KILL_MS" in CPP)
i_phase0 = CPP.find("g_loop_phase = 0;")
i_read = CPP.find("ReadVideoMessage(v, fh, color, mv, rc, sc, wc, mc, dc, gc,")
i_phase1 = CPP.find("g_loop_phase = 1;")
check("worker: phase 0 is stamped before the read (waiting is never a stall)",
      0 < i_phase0 < i_read)
check("worker: phase 1 is stamped after the read (the beat starts with the work)",
      i_read < i_phase1 < i_phase1 + 200)
check("worker: the stall watchdog hides the picture (ShowWindow SW_HIDE on the stall path)",
      "the picture is hidden (worker-stall watchdog" in CPP)
check("worker: the stall watchdog self-terminates the worker past the kill budget",
      "TerminateProcess(GetCurrentProcess(), 42);" in CPP
      and "ending the worker (stall-kill budget" in CPP)
check("worker: a recovered loop un-hides through the stall flag",
      "g_stall_hidden.exchange(false)" in CPP
      and "the render loop is alive again" in CPP)

# 3. The hook question, pinned: the program registers no low-level input
#    hooks of its own. (Third-party injectors - RTSS and friends - are named
#    by app/foreign_hooks.py and are not ours to pin.)
hook_hits = []
for pattern in ("WH_KEYBOARD_LL", "SetWindowsHookEx", "CallNextHookEx"):
    for path in sorted((BASE / "app").glob("*.py")) + [BASE / "main.py"] \
            + sorted((BASE / "native").glob("*.cpp")) \
            + sorted((BASE / "native").glob("*.inl")):
        if pattern in path.read_text(encoding="utf-8", errors="replace"):
            hook_hits.append(f"{path.name}: {pattern}")
check("hooks: no low-level input hook in the program's own code",
      not hook_hits, "; ".join(hook_hits) +
      " - a hook added here must be reviewed against the 12-15 wedge-holder risk")

# --- Leg 2: the launcher's heartbeat accounting (pure logic) ----------------
print("[worker_watchdog]")
check("heartbeat budget matches the frame loop's recv slot (5 s)",
      worker_watchdog.HEARTBEAT_BUDGET_S == 5.0)
check("one missed heartbeat is enough to stand a wedged worker down",
      worker_watchdog.STAND_DOWN_AFTER_MISSED == 1)
check("no silence: nothing missed", worker_watchdog.missed_heartbeats(0.0) == 0)
check("negative silence: nothing missed", worker_watchdog.missed_heartbeats(-3.0) == 0)
check("under one full slot: still one missed (the slot being waited out)",
      worker_watchdog.missed_heartbeats(4.9) == 1)
check("exactly one slot: one missed", worker_watchdog.missed_heartbeats(5.0) == 1)
check("2.5 slots: two missed", worker_watchdog.missed_heartbeats(12.4) == 2)
check("dead worker: RESTART (replacing a dead process is the normal path)",
      worker_watchdog.wedge_verdict(False, True) == worker_watchdog.RESTART
      and worker_watchdog.wedge_verdict(False, False) == worker_watchdog.RESTART)
check("alive but reaped by the cascade: RESTART (it answered terminate())",
      worker_watchdog.wedge_verdict(True, True) == worker_watchdog.RESTART)
check("alive and unreapable: STAND_DOWN (never pile a second worker on its GPU)",
      worker_watchdog.wedge_verdict(True, False) == worker_watchdog.STAND_DOWN)
note = worker_watchdog.silence_note(12.4, worker_watchdog.STAND_DOWN)
check("the log line carries the age, the count and the verdict",
      "12.4s" in note and "2 missed heartbeats" in note and "standing down" in note)

# --- Leg 2: the pipeline enforces the verdict (Windows runtime only) --------
print("[pipeline enforcement]")
if sys.platform != "win32":
    print("  SKIP  the pipeline section needs the Windows runtime "
          "(ctypes.windll via power/pipeline); it runs in the Windows suite.")
else:
    import threading  # noqa: E402

    import pipeline  # noqa: E402

    # shutdown_worker: the marked worker returns False at once - the 20 s
    # cascade is not burned a second time by the stand-down path.
    marked = SimpleNamespace(poll=lambda: None, stdin=None, _ns_unreaped=True)
    stop = threading.Event()
    check("shutdown_worker: a marked (unreaped) worker returns False at once",
          pipeline.shutdown_worker(marked, stop) is False and stop.is_set())

    # shutdown_worker: an already-dead worker is reaped (True), as before.
    dead = SimpleNamespace(poll=lambda: 0, stdin=None)
    check("shutdown_worker: a dead worker reads as reaped",
          pipeline.shutdown_worker(dead) is True)

    # restart_worker: an unreapable worker raises and NO new worker starts -
    # the pile-up the 12-15 lockup recorded, refused at the source.
    started: list = []
    orig_shutdown, orig_start, orig_idle = (pipeline.shutdown_worker,
                                            pipeline.start_worker,
                                            pipeline.idle_sleep)
    try:
        pipeline.shutdown_worker = lambda worker, stop_=None: False
        pipeline.start_worker = lambda *a, **kw: started.append((a, kw)) or "NEW"
        pipeline.idle_sleep = lambda s: None
        wedged = SimpleNamespace(poll=lambda: None, stdin=None)
        try:
            pipeline.restart_worker(wedged, {}, 3840, 1080, 10)
            check("restart_worker: an unreapable worker raises", False,
                  "no exception - the pile-up went through")
        except pipeline.WorkerUnreapedError:
            check("restart_worker: an unreapable worker raises WorkerUnreapedError",
                  True)
        check("restart_worker: no second worker was started on the wedged GPU",
              not started)
        check("restart_worker: the worker is marked so a later shutdown skips the cascade",
              getattr(wedged, "_ns_unreaped", False) is True)

        # And the normal path is untouched: a reaped worker still restarts.
        pipeline.shutdown_worker = lambda worker, stop_=None: True
        fresh = pipeline.restart_worker(SimpleNamespace(poll=lambda: 0, stdin=None),
                                        {}, 3840, 1080, 10)
        check("restart_worker: a reaped worker still restarts",
              fresh == "NEW" and len(started) == 1)
    finally:
        pipeline.shutdown_worker = orig_shutdown
        pipeline.start_worker = orig_start
        pipeline.idle_sleep = orig_idle

if FAILURES:
    print(f"\nFAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
    sys.exit(1)
print("\nAll checks passed.")
