"""Counters of a remote stand host and of the given processes, as JSON on stdout.

  hostsnap.py [--cgroup DIR] PID...

Per process: CPU ticks in total and per thread, VmRSS, VmHWM and the Rss of smaps_rollup. Per
CPU: busy ticks (user, nice, system, irq, softirq, steal). With --cgroup, its cpu.stat.
"""

import json
import os
import sys


def ticks(stat):
    rest = stat.rsplit(")", 1)[1].split()
    return int(rest[11]) + int(rest[12])


def process(pid):
    out = {"ticks": ticks(open(f"/proc/{pid}/stat").read()), "threads": {}}
    for tid in os.listdir(f"/proc/{pid}/task"):
        try:
            stat = open(f"/proc/{pid}/task/{tid}/stat").read()
        except OSError:
            continue
        out["threads"][stat[stat.index("(") + 1:stat.rindex(")")] + "#" + tid] = ticks(stat)
    for line in open(f"/proc/{pid}/status"):
        key, _, value = line.partition(":")
        if key in ("VmRSS", "VmHWM"):
            out[key] = int(value.split()[0])
    for line in open(f"/proc/{pid}/smaps_rollup"):
        if line.startswith("Rss:"):
            out["Rss"] = int(line.split()[1])
    return out


def main(argv):
    cgroup = None
    if argv[:1] == ["--cgroup"]:
        cgroup, argv = argv[1], argv[2:]
    out = {"hz": os.sysconf("SC_CLK_TCK"), "procs": {}, "cpu": {}}
    for pid in argv:
        try:
            out["procs"][pid] = process(pid)
        except OSError as error:
            out["procs"][pid] = {"error": str(error)}
    for line in open("/proc/stat"):
        if line.startswith("cpu"):
            fields = line.split()
            v = list(map(int, fields[1:]))
            out["cpu"][fields[0]] = v[0] + v[1] + v[2] + v[5] + v[6] + v[7]
    if cgroup:
        try:
            out["cgroup"] = {k: int(v) for k, v in (l.split() for l in open(f"{cgroup}/cpu.stat"))}
        except OSError:
            pass
    print(json.dumps(out))


if __name__ == "__main__":
    main(sys.argv[1:])
