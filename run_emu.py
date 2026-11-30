"""Full emulator check of both editors, several replays at once.

    python run_emu.py              SA (SMOOTH=1 and 0) + VC, every .rep of the user folders
    python run_emu.py sa           SA only (vc: VC only)
    python run_emu.py -j 4         4 runs at a time (default: CPU count - 1)
    python run_emu.py --rep X.rep  also this replay (e.g. a long one, for both SA modes)

Each run is sa|vc/tools/emu_editor.py on one replay; the DLL must be built
(build.py) first. Exit code 1 if any run fails."""
import os, sys, time, subprocess, argparse
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(os.path.expanduser("~"), "Documents")
USER = {"sa": os.path.join(DOCS, "GTA San Andreas User Files"), "vc": os.path.join(DOCS, "GTA Vice City User Files")}


def jobs(which, extra):
    out = []
    for v in which:
        reps = sorted(os.path.join(USER[v], f) for f in os.listdir(USER[v]) if f.lower().endswith(".rep"))
        if v == "sa":
            reps += extra
            out += [(v, r, sm) for sm in ("1", "0") for r in reps]
        else:
            out += [(v, r, None) for r in reps]
    return out


def run(job):
    v, rep, sm = job
    env = dict(os.environ)
    if sm is not None: env["EMU_SMOOTH"] = sm
    t = time.time()
    p = subprocess.run([sys.executable, "emu_editor.py", rep], cwd=os.path.join(HERE, v, "tools"), env=env,
                       capture_output=True, text=True, errors="replace")
    lines = (p.stdout + p.stderr).splitlines()
    res = next((l for l in reversed(lines) if l.startswith("RESULT:")), None)
    bad = [l.strip() for l in lines if l.lstrip().startswith("FAIL ")]
    if res is None: bad += lines[-5:]             # crashed: the end of the traceback
    return job, res == "RESULT: PASS", bad, time.time() - t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("which", nargs="?", choices=("sa", "vc", "all"), default="all")
    ap.add_argument("-j", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--rep", action="append", default=[])
    a = ap.parse_args()
    todo = jobs(("sa", "vc") if a.which == "all" else (a.which,), [os.path.abspath(r) for r in a.rep])
    t0, fails = time.time(), 0
    print("%d runs, %d at a time" % (len(todo), a.j), flush=True)
    with ThreadPoolExecutor(a.j) as ex:
        for (v, rep, sm), ok, bad, dt in ex.map(run, todo):
            name = "%s%s %s" % (v.upper(), "" if sm is None else " SMOOTH=" + sm, os.path.basename(rep))
            print("%-4s %-60s %4.0fs" % ("PASS" if ok else "FAIL", name, dt), flush=True)
            for l in bad: print("       " + l)
            fails += not ok
    print("%d / %d passed in %.0fs" % (len(todo) - fails, len(todo), time.time() - t0))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
