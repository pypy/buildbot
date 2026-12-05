"""
Make pyperformance --same-loops pin every benchmark.

pyperformance (#327) looks the loops up by manifest name and hands one
--loops=N to each benchmark script, while the reference file is keyed by
result name.  Two kinds of benchmark slip through and silently recalibrate:

- scripts that report several results (base64, logging, scimark, ...):
  split them into one manifest entry per result, each selecting its
  sub-benchmark through extra_opts.  The result names do not change, so
  the history stays continuous.
- results named differently from their manifest entry (argparse ->
  many_optionals, networkx -> shortest_path, ...): record the manifest
  entry in each result's metadata as 'pyperformance_benchmark', and look
  the loops up by it.  Reference files without it fall back to the result
  name, as before.

A benchmark still missing from the reference is reported in the log
instead of being recalibrated silently.

Not PyPy-specific, but only JITBenchmark runs with --same-loops.
"""
import glob
import os
import sys

MARKER = "pypy-buildbot: same-loops"

ROOTS = [
    "./*/lib/*/site-packages/pyperformance",
    "./*/*/lib/*/site-packages/pyperformance",
]

# script -> [(manifest entry, extra_opts)], one entry per result
SPLITS = {
    "base64": [(n, n) for n in (
        "base64_small", "base64_large", "urlsafe_base64_small",
        "base32_small", "base32_large", "base16_small", "base16_large",
        "ascii85_small", "ascii85_large", "base85_small", "base85_large")],
    "concurrent_imap": [("concurrent_imap_mp_pool", "mp_pool"),
                        ("concurrent_imap_thread_pool", "thread_pool")],
    "deepcopy": [("deepcopy", "deepcopy"), ("deepcopy_reduce", "reduce"),
                 ("deepcopy_memo", "memo")],
    "genshi": [("genshi_%s" % n, n) for n in ("text", "xml")],
    "logging": [("logging_%s" % n, n) for n in ("format", "silent", "simple")],
    "pprint": [("pprint_%s" % n, n) for n in ("safe_repr", "pformat")],
    "scimark": [("scimark_%s" % n, n) for n in (
        "fft", "lu", "monte_carlo", "sor", "sparse_mat_mult")],
    "sympy": [("sympy_%s" % n, n) for n in ("expand", "integrate", "str", "sum")],
    # the result is xml_etree_pure_python_<n> without the C accelerator
    "xml_etree": [("xml_etree_%s" % n, n) for n in (
        "generate", "iterparse", "parse", "process")],
}

ADD_CMDLINE_ARGS = '''
def add_cmdline_args(cmd, args):
    # %s
    if args.benchmark:
        cmd.append(args.benchmark)
''' % MARKER

# Scripts without a sub-benchmark argument: (old __main__ block, new one).
# The new blocks keep the result names and their order.
SCRIPTS = {
    "base64": ('''if __name__ == "__main__":
    runner = pyperf.Runner()
    runner.metadata['description'] = "Benchmark base64 module encoding/decoding"

    runner.bench_time_func('base64_small', bench_b64_small)
    runner.bench_time_func('base64_large', bench_b64_large)

    runner.bench_time_func('urlsafe_base64_small', bench_urlsafe_b64_small)

    runner.bench_time_func('base32_small', bench_b32_small)
    runner.bench_time_func('base32_large', bench_b32_large)

    runner.bench_time_func('base16_small', bench_b16_small)
    runner.bench_time_func('base16_large', bench_b16_large)

    runner.bench_time_func('ascii85_small', bench_a85_small)
    runner.bench_time_func('ascii85_large', bench_a85_large)

    runner.bench_time_func('base85_small', bench_b85_small)
    runner.bench_time_func('base85_large', bench_b85_large)
''', ADD_CMDLINE_ARGS + '''

BENCHMARKS = {
    'base64_small': bench_b64_small,
    'base64_large': bench_b64_large,
    'urlsafe_base64_small': bench_urlsafe_b64_small,
    'base32_small': bench_b32_small,
    'base32_large': bench_b32_large,
    'base16_small': bench_b16_small,
    'base16_large': bench_b16_large,
    'ascii85_small': bench_a85_small,
    'ascii85_large': bench_a85_large,
    'base85_small': bench_b85_small,
    'base85_large': bench_b85_large,
}


if __name__ == "__main__":
    runner = pyperf.Runner(add_cmdline_args=add_cmdline_args)
    runner.metadata['description'] = "Benchmark base64 module encoding/decoding"
    runner.argparser.add_argument("benchmark", nargs='?', choices=BENCHMARKS)

    args = runner.parse_args()
    for name, func in BENCHMARKS.items():
        if args.benchmark in (None, name):
            runner.bench_time_func(name, func)
'''),
    "concurrent_imap": ('''if __name__ == "__main__":
    runner = pyperf.Runner()
    runner.metadata["description"] = "concurrent model communication benchmark"
    count = 1000
    chunk = 10
    num_core = 2
    runner.bench_func("bench_mp_pool", bench_mp_pool, num_core, count, chunk)
    runner.bench_func("bench_thread_pool", bench_thread_pool, num_core, count, chunk)''',
        ADD_CMDLINE_ARGS + '''

if __name__ == "__main__":
    runner = pyperf.Runner(add_cmdline_args=add_cmdline_args)
    runner.metadata["description"] = "concurrent model communication benchmark"
    runner.argparser.add_argument("benchmark", nargs='?',
                                  choices=("mp_pool", "thread_pool"))
    args = runner.parse_args()
    count = 1000
    chunk = 10
    num_core = 2
    if args.benchmark in (None, "mp_pool"):
        runner.bench_func("bench_mp_pool", bench_mp_pool, num_core, count, chunk)
    if args.benchmark in (None, "thread_pool"):
        runner.bench_func("bench_thread_pool", bench_thread_pool, num_core, count, chunk)'''),
    "deepcopy": ('''if __name__ == "__main__":
    runner = pyperf.Runner()
    runner.metadata['description'] = "deepcopy benchmark"

    runner.bench_time_func('deepcopy', benchmark)
    runner.bench_time_func('deepcopy_reduce', benchmark_reduce)
    runner.bench_time_func('deepcopy_memo', benchmark_memo)
''', ADD_CMDLINE_ARGS + '''

if __name__ == "__main__":
    runner = pyperf.Runner(add_cmdline_args=add_cmdline_args)
    runner.metadata['description'] = "deepcopy benchmark"
    runner.argparser.add_argument("benchmark", nargs='?',
                                  choices=("deepcopy", "reduce", "memo"))
    args = runner.parse_args()

    if args.benchmark in (None, "deepcopy"):
        runner.bench_time_func('deepcopy', benchmark)
    if args.benchmark in (None, "reduce"):
        runner.bench_time_func('deepcopy_reduce', benchmark_reduce)
    if args.benchmark in (None, "memo"):
        runner.bench_time_func('deepcopy_memo', benchmark_memo)
'''),
    "pprint": ('''if __name__ == '__main__':
    runner = pyperf.Runner()
    runner.metadata['description'] = 'pprint benchmark'

    if hasattr(p, '_safe_repr'):
        runner.bench_func('pprint_safe_repr', p._safe_repr,
                          printable, {}, None, 0)
    runner.bench_func('pprint_pformat', p.pformat, printable)
''', ADD_CMDLINE_ARGS + '''

if __name__ == '__main__':
    runner = pyperf.Runner(add_cmdline_args=add_cmdline_args)
    runner.metadata['description'] = 'pprint benchmark'
    runner.argparser.add_argument("benchmark", nargs='?',
                                  choices=("safe_repr", "pformat"))
    args = runner.parse_args()

    if args.benchmark in (None, "safe_repr") and hasattr(p, '_safe_repr'):
        runner.bench_func('pprint_safe_repr', p._safe_repr,
                          printable, {}, None, 0)
    if args.benchmark in (None, "pformat"):
        runner.bench_func('pprint_pformat', p.pformat, printable)
'''),
}

# pyperformance/run.py: (old, new)
RUN_PY = [
    ('''                res.update_metadata(
                    {"performance_version": version, "tags": bench.tags}
                )''',
     '''                res.update_metadata(
                    {"performance_version": version, "tags": bench.tags,
                     # %s: the entry --same-loops looks up
                     "pyperformance_benchmark": bench.name}
                )''' % MARKER),
    ('''    loops = {}
    for benchmark in data["benchmarks"]:
        metadata = benchmark.get("metadata", data["metadata"])
        name = metadata["name"]
        if name.endswith("_none"):
            name = name[: -len("_none")]
        if "loops" in metadata:
            loops[name] = metadata["loops"]
''',
     '''    loops = {}
    for benchmark in data["benchmarks"]:
        # %s: the suite metadata holds what all benchmarks
        # share, and the manifest entry that produced a result is what
        # run_benchmarks() looks up; files without it only have the result
        # name
        metadata = dict(data.get("metadata", {}))
        metadata.update(benchmark.get("metadata", {}))
        name = metadata.get("pyperformance_benchmark")
        if not name:
            name = metadata["name"]
            if name.endswith("_none"):
                name = name[: -len("_none")]
        if "loops" in metadata:
            loops[name] = metadata["loops"]
''' % MARKER),
    ('''        if name in loops:
            pyperf_opts = [*base_pyperf_opts, f"--loops={loops[name]}"]
        else:
            pyperf_opts = base_pyperf_opts''',
     '''        if name in loops:
            pyperf_opts = [*base_pyperf_opts, f"--loops={loops[name]}"]
        else:
            if loops:
                # %s
                print(f"WARNING: {name} is not in the --same-loops file: "
                      "calibrating its loops")
            pyperf_opts = base_pyperf_opts''' % MARKER),
]

failed = False


def error(msg):
    global failed
    print("ERROR: " + msg)
    failed = True


def replace(path, old, new):
    with open(path) as f:
        txt = f.read()
    if new in txt:
        return False
    if txt.count(old) != 1:
        error("%s: expected text not found - version mismatch?" % path)
        return False
    with open(path, "w") as f:
        f.write(txt.replace(old, new))
    return True


def patch_manifest(path):
    with open(path) as f:
        lines = f.read().split("\n")
    if any(MARKER in line for line in lines):
        return False
    out = []
    found = set()
    for line in lines:
        name = line.split("\t")[0]
        if line.strip() == "[benchmarks]":
            out.append(line)
            continue
        if name in SPLITS and line.split() == [name, "<local>"]:
            found.add(name)
            out.append("# %s: %s split into one entry per result"
                       % (MARKER, name))
            for entry, _ in SPLITS[name]:
                out.append("%s\t<local:%s>" % (entry, name))
            continue
        out.append(line)
    for name in sorted(set(SPLITS) - found):
        error("%s: no '%s\t<local>' entry - version mismatch?" % (path, name))
    with open(path, "w") as f:
        f.write("\n".join(out))
    return True


roots = {}
for pattern in ROOTS:
    for path in glob.glob(pattern):
        if os.path.isfile(os.path.join(path, "run.py")):
            roots[os.path.realpath(path)] = path
if not roots:
    print("ERROR: pyperformance not found - patch failed")
    sys.exit(1)

for root in roots.values():
    changed = [replace(os.path.join(root, "run.py"), old, new)
               for old, new in RUN_PY]
    if any(changed):
        print("Patched %s/run.py" % root)
    benchdir = os.path.join(root, "data-files", "benchmarks")
    for name, (old, new) in SCRIPTS.items():
        if replace(os.path.join(benchdir, "bm_" + name, "run_benchmark.py"),
                   old, new):
            print("Patched bm_%s/run_benchmark.py" % name)
    for name, entries in SPLITS.items():
        for entry, opt in entries:
            path = os.path.join(benchdir, "bm_" + name, "bm_%s.toml" % entry)
            with open(path, "w") as f:
                f.write('# %s\n[tool.pyperformance]\nname = "%s"\n'
                        'extra_opts = ["%s"]\n' % (MARKER, entry, opt))
    if patch_manifest(os.path.join(benchdir, "MANIFEST")):
        print("Patched %s/MANIFEST" % benchdir)

if failed:
    sys.exit(1)
