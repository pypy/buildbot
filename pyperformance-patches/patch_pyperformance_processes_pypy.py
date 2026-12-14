"""
Add --processes and --values options to `pyperformance run` and pass them
on to pyperf.

pyperformance forwards --warmups to pyperf, but not --processes, so the
number of runs (worker processes) per benchmark is fixed at pyperf's default,
6 on a JIT.  Only a new run restarts the JIT, and with --same-loops the
values of one run already cover the warmup, so the extra runs mostly cost
time.  --processes and --values are pyperf's own names.

Note that pyperf's --fast overrides both.
"""
import glob
import os
import sys

DIRS = [
    "./pyperformance_venv/lib/*/site-packages/pyperformance",
]

seen = {}
for pattern in DIRS:
    for path in glob.glob(pattern):
        seen[os.path.realpath(path)] = path
dirs = list(seen.values())

if not dirs:
    print("ERROR: pyperformance package not found - patch failed")
    sys.exit(1)

MARKER = "# PyPy: --processes"

OLD_CLI = """    cmd.add_argument(
        "--warmups",
        type=int,
        default=None,
        help="number of skipped values per run used to warmup the benchmark",
    )
"""
NEW_CLI = OLD_CLI + """    # PyPy: --processes
    cmd.add_argument(
        "--processes",
        type=int,
        default=None,
        help="number of processes (pyperf runs) per benchmark",
    )
    cmd.add_argument(
        "--values",
        type=int,
        default=None,
        help="number of values per process",
    )
"""

OLD_RUN = """    if options.warmups is not None:
        opts.append("--warmups=%s" % options.warmups)
"""
NEW_RUN = OLD_RUN + """    # PyPy: --processes
    if getattr(options, "processes", None) is not None:
        opts.append("--processes=%s" % options.processes)
    if getattr(options, "values", None) is not None:
        opts.append("--values=%s" % options.values)
"""

REPLACEMENTS = [
    ("cli.py", OLD_CLI, NEW_CLI),
    ("run.py", OLD_RUN, NEW_RUN),
]

failed = False
for d in dirs:
    new_texts = []
    for name, old, new in REPLACEMENTS:
        path = os.path.join(d, name)
        txt = open(path).read()
        if MARKER in txt:
            print("NOTE: %s already patched" % path)
            continue
        if txt.count(old) != 1:
            print("ERROR: %s pattern not found - version mismatch?" % path)
            failed = True
            break
        txt = txt.replace(old, new)
        compile(txt, path, "exec")
        new_texts.append((path, txt))
    else:
        # write only when both files matched
        for path, txt in new_texts:
            open(path, "w").write(txt)
            print("Patched %s" % path)

if failed:
    sys.exit(1)
