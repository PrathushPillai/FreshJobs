"""Run the whole test suite in parallel: test files split into N groups, one pytest process each (2026-12-22).

The suite takes ~11 minutes in one process on a 16-core laptop; tests use an in-memory database per process, so
groups don't share state. Files are balanced by their last measured time (`.test_times.json` next to this
script, written after each run), else by size. Exit code 0 only when every group passes.

    .venv/Scripts/python.exe scripts/test_fast.py [-n 8] [pytest args...]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMES = Path(__file__).with_name(".test_times.json")


def main() -> int:
    args = sys.argv[1:]
    n = 8
    if "-n" in args:
        i = args.index("-n")
        n = int(args[i + 1])
        del args[i:i + 2]
    files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.py"))
    known = json.loads(TIMES.read_text()) if TIMES.exists() else {}
    weight = {f: known.get(f) or (ROOT / f).stat().st_size / 3000 for f in files}
    groups: list[list[str]] = [[] for _ in range(n)]
    loads = [0.0] * n
    for f in sorted(files, key=lambda f: -weight[f]):  # longest first, onto the lightest group
        k = loads.index(min(loads))
        groups[k].append(f)
        loads[k] += weight[f]
    start = time.monotonic()
    procs = []
    for g in groups:
        if g:
            cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--durations=0",
                   "--durations-min=0", *args, *g]
            procs.append((g, subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                              text=True, encoding="utf-8", errors="replace")))
    failed, passed, times = 0, 0, dict(known)
    for g, p in procs:
        out, _ = p.communicate()
        per_file: dict[str, float] = {}
        for m in re.finditer(r"^([\d.]+)s \w+\s+(tests[/\\][^:]+\.py)::", out, re.M):
            f = m.group(2).replace("\\", "/")
            per_file[f] = per_file.get(f, 0.0) + float(m.group(1))
        times.update(per_file)
        summary = [line for line in out.splitlines() if re.search(r"\d+ (passed|failed|error)", line)]
        passed += sum(int(x) for x in re.findall(r"(\d+) passed", summary[-1] if summary else ""))
        if p.returncode != 0:
            failed += 1
            tail = [line for line in out.splitlines() if line.startswith(("FAILED", "ERROR", "E "))][:30]
            print("\n".join(tail) or out[-3000:])
    TIMES.write_text(json.dumps(times, indent=0, sort_keys=True))
    took = time.monotonic() - start
    print(f"{passed} passed in {len(procs)} groups, {took:.0f} s" + (f"; {failed} group(s) FAILED" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
