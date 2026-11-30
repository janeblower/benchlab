"""Markdown reports of a result directory, and comparison of two perf runs."""

import json
import pathlib
import re

PERF_COLUMNS = [
    ("TCP↑ Gb/s", "tcp-up", "gbps", "{:.2f}"),
    ("TCP↓ Gb/s", "tcp-down", "gbps", "{:.2f}"),
    ("TCP×1 Gb/s", "tcp-single", "gbps", "{:.2f}"),
    ("TLS-in↑ Gb/s", "tls-up", "gbps", "{:.2f}"),
    ("TLS-in↓ Gb/s", "tls-down", "gbps", "{:.2f}"),
    ("gw kTLS tx", "ktls", "gw_tx", "{:.0f}"),
    ("gw kTLS rx", "ktls", "gw_rx", "{:.0f}"),
    ("srv kTLS tx", "ktls", "server_tx", "{:.0f}"),
    ("srv kTLS rx", "ktls", "server_rx", "{:.0f}"),
    ("UDP Gb/s ≤5% loss", "udp", "gbps", "{:.2f}"),
    ("UDP flood Gb/s", "udp", "flood_gbps", "{:.2f}"),
    ("UDP flood loss %", "udp", "flood_loss_pct", "{:.1f}"),
    ("gw CPU s/GB↑", "tcp-up", "gw_cpu_s_per_gb", "{:.2f}"),
    ("srv CPU s/GB↑", "tcp-up", "server_cpu_s_per_gb", "{:.2f}"),
    ("gw CPU s/GB↓", "tcp-down", "gw_cpu_s_per_gb", "{:.2f}"),
    ("conn+echo p50 ms", "latency", "connect_echo_p50_ms", "{:.2f}"),
    ("echo p99 ms", "latency", "echo_p99_ms", "{:.3f}"),
    ("gw idle RSS MiB", "idle", "gw_kib", "{:.1f}", 1 / 1024),
    ("srv idle RSS MiB", "idle", "server_kib", "{:.1f}", 1 / 1024),
    ("gw peak RSS MiB", "rss", "gw_peak_kib", "{:.1f}", 1 / 1024),
    ("srv peak RSS MiB", "rss", "server_peak_kib", "{:.1f}", 1 / 1024),
    ("gw RSS after load MiB", "rss", "gw_after_kib", "{:.1f}", 1 / 1024),
    ("srv RSS after load MiB", "rss", "server_after_kib", "{:.1f}", 1 / 1024),
    ("gw KiB/conn", "memory", "gw_kib_per_conn", "{:.2f}"),
    ("srv KiB/conn", "memory", "server_kib_per_conn", "{:.2f}"),
    ("gw start ms", "startup", "gw_ms", "{:.0f}"),
]
HIGHER_IS_BETTER = {"gbps", "flood_gbps", "gw_tx", "gw_rx", "server_tx", "server_rx"}
ARROWS = {"up": "↑", "down": "↓"}


def remote_main_streams(settings):
    """The stream count whose CPU, retransmits and shard balance the tables show."""
    return 4 if 4 in settings["streams"] else max(settings["streams"])


def remote_columns(settings):
    """(title, short title, test, key, format, scale) of a remote run's tables."""
    dirs = [t[4:] for t in settings["tests"] if t.startswith("tcp-")]
    main = remote_main_streams(settings)
    cols = [(f"P{p}{ARROWS[d]} Gb/s", f"P{p}{d[:2]}", f"p{p}-{d}", "gbps", "{:.2f}", 1)
            for p in settings["streams"] for d in dirs]
    for d in dirs:
        a, test, s = ARROWS[d], f"p{main}-{d}", d[:2]
        cols += [(f"gw CPU s/GB{a}", f"gw{s}", test, "gw_proc_cpu_s_per_gb", "{:.2f}", 1),
                 (f"srv CPU s/GB{a}", f"srv{s}", test, "server_proc_cpu_s_per_gb", "{:.2f}", 1),
                 (f"gw host s/GB{a}", f"hgw{s}", test, "gw_host_cpu_s_per_gb", "{:.2f}", 1),
                 (f"srv host s/GB{a}", f"hsrv{s}", test, "server_host_cpu_s_per_gb", "{:.2f}", 1),
                 (f"retr{a}", f"retr{s}", test, "retransmits", "{:.0f}", 1),
                 (f"gw shard max/mean{a}", f"shgw{s}", test, "gw_shard_spread", "{:.2f}", 1),
                 (f"srv shard max/mean{a}", f"shsrv{s}", test, "server_shard_spread", "{:.2f}", 1),
                 (f"gw throttled{a}", f"thgw{s}", test, "gw_throttled_share", "{:.0%}", 1),
                 (f"srv throttled{a}", f"thsrv{s}", test, "server_throttled_share", "{:.0%}", 1)]
    mib = 1 / 1024
    cols += [("gw idle RSS MiB", "idleGw", "idle", "gw_kib", "{:.1f}", mib),
             ("srv idle RSS MiB", "idleSrv", "idle", "server_kib", "{:.1f}", mib),
             ("gw peak RSS MiB", "gwMiB", "rss", "gw_peak_kib", "{:.1f}", mib),
             ("srv peak RSS MiB", "srvMiB", "rss", "server_peak_kib", "{:.1f}", mib),
             ("gw RSS after load MiB", "gwAfter", "rss", "gw_after_kib", "{:.1f}", mib),
             ("srv RSS after load MiB", "srvAfter", "rss", "server_after_kib", "{:.1f}", mib)]
    if "memory" in settings["tests"]:
        cols += [("gw RSS held MiB", "gwHeld", "memory", "gw_held_kib", "{:.1f}", mib),
                 ("srv RSS held MiB", "srvHeld", "memory", "server_held_kib", "{:.1f}", mib),
                 ("gw KiB/conn", "gwK/c", "memory", "gw_kib_per_conn", "{:.1f}", 1),
                 ("srv KiB/conn", "srvK/c", "memory", "server_kib_per_conn", "{:.1f}", 1)]
    if "udp" in settings["tests"]:
        cols += [(f"P{main} UDP Gb/s ≤5% loss", "udp", "udp", "gbps", "{:.2f}", 1),
                 ("gw CPU s/GB UDP", "gwudp", "udp", "gw_proc_cpu_s_per_gb", "{:.2f}", 1),
                 ("srv CPU s/GB UDP", "srvudp", "udp", "server_proc_cpu_s_per_gb", "{:.2f}", 1)]
    if "latency" in settings["tests"]:
        cols += [("conn+echo p50 ms", "conn-ms", "latency", "connect_echo_p50_ms", "{:.2f}", 1),
                 ("echo p99 ms", "echo99", "latency", "echo_p99_ms", "{:.3f}", 1)]
    if "conns" in settings["tests"]:
        cols += [("conn/s", "conn/s", "conns", "per_s", "{:.0f}", 1),
                 ("gw CPU us/conn", "gwus/c", "conns", "gw_cpu_us_per_conn", "{:.0f}", 1),
                 ("srv CPU us/conn", "srvus/c", "conns", "server_cpu_us_per_conn", "{:.0f}", 1)]
    return cols


def columns(result):
    """(title, test, key, format, scale) of the per-case tables."""
    s = result["settings"]
    if s.get("remote"):
        return [(c[0], c[2], c[3], c[4], c[5]) for c in remote_columns(s)]
    return [c if len(c) > 4 else (*c, 1.0) for c in PERF_COLUMNS]


def summary_test(result):
    s = result["settings"]
    if not s.get("remote"):
        return "tcp-up", "TCP upload"
    d = s["tests"][0][4:]
    main = remote_main_streams(s)
    return f"p{main}-{d}", f"P{main} {'upload' if d == 'up' else 'download'}"


def metric(core_entry, test, key):
    try:
        return core_entry["metrics"][test][key]
    except (KeyError, TypeError):
        return None


def fmt(summary, pattern, scale=1.0):
    if not summary:
        return "—"
    text = pattern.format(summary["median"] * scale)
    if summary.get("noisy"):
        text += "~"
    return text


def perf_markdown(result):
    lines = [f"# Performance — {result['started']}", "", environment_md(result), ""]
    if result["settings"].get("remote"):
        lines += ["Median of runs; `~` marks a metric whose run-to-run spread (CV) is above 10%. A case is "
                  "measured per CPU budget (`case@budget`). CPU s/GB is the proxy process's CPU time per GB "
                  "received, host s/GB that of the whole host (load generators included); both, the "
                  "retransmits and the shard balance are of the "
                  f"P{remote_main_streams(result['settings'])} tests. Percentages in the summary are relative "
                  "to `ours`.", ""]
    else:
        lines += ["Median of runs; `~` marks a metric whose run-to-run spread (CV) is above 10%. "
                  "CPU s/GB is the CPU time of the side's CPUs (process and softirq) per GB received. "
                  "Percentages in the summary are relative to `ours`.", ""]
    perf = result["perf"]
    cores = result["settings"]["cores"]
    test, title = summary_test(result)
    lines += [f"## Summary: {title}, Gb/s", "", "| case | " + " | ".join(cores) + " |",
              "|---|" + "---|" * len(cores)]
    for case_id, entry in perf.items():
        base = metric(entry["cores"].get("ours", {}), test, "gbps")
        cells = []
        for name in cores:
            c = entry["cores"].get(name, {})
            if c.get("status") == "n/a":
                cells.append("N/A")
            elif c.get("status") == "fail":
                cells.append("FAIL")
            else:
                s = metric(c, test, "gbps")
                text = fmt(s, "{:.2f}")
                if s and base and name != "ours":
                    text += f" ({s['median'] / base['median'] * 100:.0f}%)"
                cells.append(text)
        lines.append(f"| `{case_id}` | " + " | ".join(cells) + " |")
    lines.append("")
    for case_id, entry in perf.items():
        lines += [f"## `{case_id}`", ""]
        present = [c for c in columns(result)
                   if any(metric(entry["cores"].get(n, {}), c[1], c[2]) for n in cores)]
        lines.append("| core | " + " | ".join(c[0] for c in present) + " |")
        lines.append("|---|" + "---|" * len(present))
        notes = []
        for name in cores:
            c = entry["cores"].get(name)
            if not c:
                continue
            if c["status"] != "ok":
                lines.append(f"| {name} | **{c['status'].upper()}** " + "| " * (len(present) - 1) + "|")
                notes.append(f"- {name}: {c.get('reason', '')}")
                continue
            cells = [fmt(metric(c, col[1], col[2]), col[3], col[4]) for col in present]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
            if c.get("memory_error"):
                notes.append(f"- {name}: memory hold failed: {c['memory_error']}")
        lines += [""] + notes + ([""] if notes else [])
    return "\n".join(lines)


def compat_markdown(result):
    lines = [f"# Compatibility — {result['started']}", "", environment_md(result), ""]
    ratio = result["settings"].get("compat_ratio")
    lines += [f"A pair (client core → server core) is **PASS** when TCP flows arrive intact (SHA-256), "
              f"UDP datagrams echo back unchanged, and the pair's throughput (the lower of upload and "
              f"download) reaches {ratio * 100:.0f}% of the slower of the two cores' own pairs under the "
              f"same conditions. **SLOW** means it works but below that, **FAIL** that it does not "
              f"work, **N/A** that a core does not support the case.", ""]
    cores = result["settings"]["cores"]
    for netem, by_case in result["compat"].items():
        counts = {}
        problems = []
        for case_id, entry in by_case.items():
            for key, cell in entry["pairs"].items():
                a, b = key.split("->")
                if a == b:
                    continue
                counts[cell["verdict"]] = counts.get(cell["verdict"], 0) + 1
                if cell["verdict"] in ("FAIL", "SLOW"):
                    problems.append(f"- `{case_id}` {a} → {b}: **{cell['verdict']}** "
                                    + (f"{cell['gbps']:.3f} Gb/s vs {cell.get('reference_gbps', 0):.3f} "
                                       if cell["verdict"] == "SLOW" else "")
                                    + (cell.get("reason") or ""))
        lines += [f"## Preset `{netem}`", "", f"Netem: `{result['settings']['netem_specs'].get(netem) or 'unshaped'}`",
                  "", "Cross pairs: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), ""]
        if problems:
            lines += ["Problems:", ""] + problems + [""]
        for case_id, entry in by_case.items():
            lines += [f"### `{case_id}`", "", "| client ↓ / server → | " + " | ".join(cores) + " |",
                      "|---|" + "---|" * len(cores)]
            for a in cores:
                cells = []
                for b in cores:
                    cell = entry["pairs"].get(f"{a}->{b}", {})
                    v = cell.get("verdict", "—")
                    if "gbps" in cell:
                        v += f" {cell['gbps']:.2f}"
                    cells.append(v)
                lines.append(f"| **{a}** | " + " | ".join(cells) + " |")
            lines.append("")
    return "\n".join(lines)


TABLE_COLUMNS = [
    ("up", "tcp-up", "gbps", "{:.2f}", 1), ("down", "tcp-down", "gbps", "{:.2f}", 1),
    ("x1", "tcp-single", "gbps", "{:.2f}", 1), ("tls-up", "tls-up", "gbps", "{:.2f}", 1),
    ("tls-dn", "tls-down", "gbps", "{:.2f}", 1), ("ktls", "ktls", "gw_tx", "{:.0f}", 1), ("udp", "udp", "gbps", "{:.2f}", 1),
    ("gwcpu", "tcp-up", "gw_cpu_s_per_gb", "{:.2f}", 1), ("srvcpu", "tcp-up", "server_cpu_s_per_gb", "{:.2f}", 1),
    ("conn-ms", "latency", "connect_echo_p50_ms", "{:.2f}", 1), ("echo99", "latency", "echo_p99_ms", "{:.2f}", 1),
    ("idleMiB", "idle", "gw_kib", "{:.1f}", 1 / 1024), ("gwMiB", "rss", "gw_peak_kib", "{:.0f}", 1 / 1024), ("srvMiB", "rss", "server_peak_kib", "{:.0f}", 1 / 1024),
    ("gwAfter", "rss", "gw_after_kib", "{:.1f}", 1 / 1024), ("srvAfter", "rss", "server_after_kib", "{:.1f}", 1 / 1024),
    ("gwK/c", "memory", "gw_kib_per_conn", "{:.1f}", 1), ("srvK/c", "memory", "server_kib_per_conn", "{:.1f}", 1),
]


def perf_table(result):
    """The whole perf result as one plain table: a row per case and core, medians only."""
    perf = result.get("perf") or {}
    cores = result["settings"]["cores"]
    table = TABLE_COLUMNS
    if result["settings"].get("remote"):
        table = [(c[1], c[2], c[3], c[4], c[5]) for c in remote_columns(result["settings"])]
    test, _ = summary_test(result)
    present = [c for c in table
               if any(metric(e["cores"].get(n, {}), c[1], c[2]) for e in perf.values() for n in cores)]
    rows = [["case", "core"] + [c[0] for c in present] + ["note"]]
    for case_id, entry in perf.items():
        base = metric(entry["cores"].get("ours", {}), test, "gbps")
        for name in cores:
            c = entry["cores"].get(name)
            if not c:
                continue
            if c["status"] != "ok":
                note = "N/A" if c["status"] == "n/a" else "FAIL " + (c.get("reason") or "")[:70]
                rows.append([case_id, name] + [""] * len(present) + [note])
                continue
            cells = [fmt(metric(c, col[1], col[2]), col[3], col[4]).replace("—", "-") for col in present]
            up = metric(c, test, "gbps")
            note = f"{up['median'] / base['median'] * 100:.0f}% of ours" if up and base and name != "ours" else ""
            if c.get("memory_error"):
                note = (note + " memory hold failed").strip()
            rows.append([case_id, name] + cells + [note])
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    lines = ["  ".join([f"{r[0]:<{widths[0]}}", f"{r[1]:<{widths[1]}}"]
                       + [f"{v:>{w}}" for v, w in zip(r[2:-1], widths[2:])] + [r[-1]]).rstrip() for r in rows]
    if result["settings"].get("remote"):
        legend = ("Gb/s per stream count and direction: P1up P1do ...; at the main stream count: process CPU s/GB "
                  "gwup srvup gwdo srvdo, host-wide hgw*/hsrv*, retransmits retr*, busiest/mean shard shgw*/shsrv*, "
                  "share of quota periods throttled thgw*/thsrv*; "
                  "RSS MiB: idle, peak, a few seconds after the load, with the memory test's connections "
                  "held gwHeld/srvHeld (KiB per connection gwK/c srvK/c); udp: goodput at <=5% loss; "
                  "conn-ms: connect+echo p50, echo99: echo p99; ~ spread above 10%")
        return "\n".join(lines + [legend])
    legend = ("Gb/s: up down x1 tls-up tls-dn (TLS-shaped data inside) udp; ktls: sends the gateway's kernel took over; CPU s/GB of upload: gwcpu srvcpu; ms: conn-ms (connect+echo p50) echo99; "
              "RSS: idleMiB (gateway before any load), peak gwMiB srvMiB and a few seconds after the load gwAfter srvAfter; per held connection: gwK/c srvK/c; ~ spread above 10%")
    return "\n".join(lines + [legend])


def compat_table(result):
    """Counts of the cross pairs per preset and every pair that is not PASS."""
    lines = []
    for netem, by_case in (result.get("compat") or {}).items():
        counts, problems = {}, []
        for case_id, entry in by_case.items():
            for key, cell in entry["pairs"].items():
                a, b = key.split("->")
                if cell["verdict"] == "N/A":
                    counts["N/A"] = counts.get("N/A", 0) + (a != b)
                    continue
                if a != b:
                    counts[cell["verdict"]] = counts.get(cell["verdict"], 0) + 1
                if cell["verdict"] != "PASS":
                    speed = (f" {cell['gbps']:.3f} of {cell.get('reference_gbps', 0):.3f} Gb/s"
                             if cell["verdict"] == "SLOW" else "")
                    problems.append(f"  {cell['verdict']:5} {case_id} {a}->{b}{speed} {(cell.get('reason') or '')[:90]}".rstrip())
        lines.append(f"{netem}: {len(by_case)} cases, cross pairs: "
                     + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
        lines += problems
    return "\n".join(lines)


def tables(result):
    return "\n\n".join(t for t in (perf_table(result) if result.get("perf") else "",
                                    compat_table(result) if result.get("compat") else "") if t)


def environment_md(result):
    rows = [f"- `{name}`: {info['version']} (`{info['path']}`)" for name, info in result["cores"].items()]
    s = result["settings"]
    if s.get("remote"):
        for role, h in s["remote"].items():
            rows.append(f"- {role} host: {h['cpus']} CPUs ({h['model']}), kernel {h['kernel']}; proxy on physical "
                        f"cores {','.join(map(str, h['cores']))}, load generators, IRQs and RPS on {h['load']}")
        # Results from before the key had only the veth layout.
        topology = s.get("topology", "veth")
        rows.append(f"- topology {topology}: " + ("both legs of the proxy cross the NIC, iperf3 on the client host"
                                                   if topology == "nic" else "the sink behind veth on the server host"))
        rows.append(f"- {s['runs']} runs; budgets {', '.join(s['budgets'])}; iperf3 streams "
                    f"{', '.join(map(str, s['streams']))}, {s['seconds']} s after {s['omit']} s omitted, "
                    f"{s['pause']} s between tests, {s['warmup_seconds']} s warm-up; `NxF`: N physical cores and one "
                    "cgroup per host with cpu.max of N*F CPUs, 10 ms period")
        rows.append(f"- command: `{s['command']}`")
        return "\n".join(rows)
    rows.append(f"- profile `{s['profile']}`, CPUs gw {s['cpus']['gw']}, server {s['cpus']['server']}, "
                f"peers {s['cpus']['peers']}; kernel {result['host']['kernel']}")
    if s.get("cpu_quota"):
        throttled = ", ".join(f"{side} throttled in {t['throttled_share']:.0%} of periods"
                              for side, t in (s.get("cpu_throttling") or {}).items())
        rows.append(f"- CPU quota {s['cpu_quota']} CPU per proxy (cpu.max, 10 ms period)"
                    + (f"; {throttled}" if throttled else ""))
    rows.append(f"- command: `{s['command']}`")
    return "\n".join(rows)


def write(result, outdir):
    outdir = pathlib.Path(outdir)
    (outdir / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    written = []
    if result.get("perf"):
        (outdir / "perf.md").write_text(perf_markdown(result) + "\n")
        written.append(outdir / "perf.md")
    if result.get("compat"):
        (outdir / "compat.md").write_text(compat_markdown(result) + "\n")
        written.append(outdir / "compat.md")
    return written


NOISE_MEDIAN, NOISE_P90 = 1.0, 4.0


def p90(core_entry, test, key):
    values = sorted(s[test][key] for s in core_entry.get("samples") or []
                    if isinstance(s.get(test), dict) and isinstance(s[test].get(key), (int, float)))
    return values[max(0, -(-len(values) * 9 // 10) - 1)] if values else None


def diff(a, b):
    """How the medians of run B differ from run A, per case, core and column. A change is noise
    when the median moves by at most NOISE_MEDIAN % and the p90 of the samples by at most
    NOISE_P90 %."""
    rows = []
    for case_id, entry_b in b.get("perf", {}).items():
        entry_a = a.get("perf", {}).get(case_id)
        if not entry_a:
            continue
        for name, cb in entry_b["cores"].items():
            ca = entry_a["cores"].get(name)
            if not ca or ca.get("status") != "ok" or cb.get("status") != "ok":
                continue
            for title, test, key, _, scale in columns(b):
                ma, mb = metric(ca, test, key), metric(cb, test, key)
                if not ma or not mb or not ma["median"]:
                    continue
                delta = (mb["median"] - ma["median"]) / abs(ma["median"]) * 100
                qa, qb = p90(ca, test, key), p90(cb, test, key)
                dq = (qb - qa) / abs(qa) * 100 if qa and qb is not None else 0.0
                rows.append({"case": case_id, "core": name, "title": title, "test": test, "key": key,
                             "a": ma["median"] * scale, "b": mb["median"] * scale, "delta": delta,
                             "better": delta > 0 if key in HIGHER_IS_BETTER else delta < 0,
                             "noise": abs(delta) <= NOISE_MEDIAN and abs(dq) <= NOISE_P90})
    return rows


def compare(dir_a, dir_b):
    """Prints how the medians of run B differ from run A, per case and core."""
    a = json.loads((pathlib.Path(dir_a) / "result.json").read_text())
    b = json.loads((pathlib.Path(dir_b) / "result.json").read_text())
    print(f"A: {dir_a} ({a['started']})\nB: {dir_b} ({b['started']})\n")
    last = None
    for r in diff(a, b):
        if r["case"] != last:
            print(r["case"])
            last = r["case"]
        mark = "" if r["noise"] else "+" if r["better"] else "-"
        print(f"  {r['core']:9} {r['title']:18} {r['a']:10.3f} -> {r['b']:10.3f}  {r['delta']:+6.1f}% {mark}")


def ours_rev(result):
    """The commit of ours: ref@commit of a build, cores/ours/<commit>/ of a kept binary, else the
    binary's name."""
    version = (result.get("cores", {}).get("ours") or {}).get("version", "")
    m = re.search(r"@([0-9a-f]{7,40})\b", version) or re.search(r"/cores/ours/([0-9a-f]{7,40})/", version)
    if m:
        return m[1][:7]
    return pathlib.Path(version.split(":", 1)[1]).name if version.startswith("custom:") else version or None


def stand_of(result):
    return result.get("stand") or ("remote" if result["settings"].get("remote") else "local")


def cells(result):
    """A row per case, CPU budget, core and stream count: up/down Gb/s, CPU s/GB and peak RSS
    of both sides, the number of samples and their spread (CV)."""
    s = result["settings"]
    streams = [(p, f"p{p}-up", f"p{p}-down") for p in s["streams"]] if s.get("remote") else \
        [(s.get("clients"), "tcp-up", "tcp-down")]
    out = []
    for entry in (result.get("perf") or {}).values():
        for core, c in entry["cores"].items():
            for count, up, down in streams:
                cell = {"case": entry["case"]["id"], "core": core, "budget": (entry.get("budget") or {}).get("name"),
                        "streams": count, "status": c["status"]}
                if c["status"] != "ok":
                    out.append({**cell, "reason": c.get("reason")})
                    continue

                def med(test, key, scale=1.0):
                    m = metric(c, test, key)
                    return round(m["median"] * scale, 4) if m else None
                cpu = {side: med(up, f"{prefix}_proc_cpu_s_per_gb") or med(up, f"{prefix}_cpu_s_per_gb")
                       for side, prefix in (("client", "gw"), ("server", "server"))}
                first = metric(c, up, "gbps") or {}
                out.append({**cell, "up_gbps": med(up, "gbps"), "down_gbps": med(down, "gbps"), "cpu_s_per_gb": cpu,
                            "rss_mib": {"client": med("rss", "gw_peak_kib", 1 / 1024),
                                        "server": med("rss", "server_peak_kib", 1 / 1024)},
                            "samples": first.get("n"), "spread": round(first["cv"], 4) if "cv" in first else None})
    return out


def ahead_of(rows, base="ours"):
    """Per rival core: the share (%) of cells where `base` uploads at least as fast."""
    by = {}
    for r in rows:
        if r.get("up_gbps") is not None:
            by.setdefault((r["case"], r["budget"], r["streams"]), {})[r["core"]] = r["up_gbps"]
    wins = {}
    for cores in by.values():
        if base not in cores:
            continue
        for name, value in cores.items():
            if name != base:
                wins.setdefault(name, []).append(cores[base] >= value)
    return {name: round(100 * sum(w) / len(w)) for name, w in wins.items()}


def compat_cells(result):
    return [{"netem": netem, "case": case_id, "client": key.split("->")[0], "server": key.split("->")[1],
             "verdict": cell["verdict"], "gbps": cell.get("gbps"), "reason": cell.get("reason")}
            for netem, by_case in (result.get("compat") or {}).items()
            for case_id, entry in by_case.items() for key, cell in entry["pairs"].items()]


def regressions(baseline, result, limit, core="ours"):
    """Throughput and CPU of `core` that got worse than in `baseline` by more than limit %."""
    return [{k: r[k] for k in ("case", "core", "title", "a", "b", "delta")} for r in diff(baseline, result)
            if r["core"] == core and (r["key"] == "gbps" or r["key"].endswith("cpu_s_per_gb") and "host" not in r["key"])
            and not r["better"] and not r["noise"] and abs(r["delta"]) > limit]


SUMMARY_SETTINGS = ("profile", "runs", "warmup", "seconds", "omit", "clients", "streams", "budgets", "tests",
                    "cores", "cases", "netem", "command")


def summary(result, outdir, baseline=None, limit=5.0):
    """The --json document of a run (schema 1) and the exit code it calls for: 1 when the run
    was interrupted or a core failed, 4 when a compat pair failed, 3 on a regression against
    `baseline`, else 0."""
    rows = cells(result)
    pairs = compat_cells(result)
    regressed = regressions(baseline, result, limit) if baseline else []
    failed = [f"{r['case']}@{r['budget']} {r['core']}" if r["budget"] else f"{r['case']} {r['core']}"
              for r in rows if r["status"] == "fail"]
    incompatible = [f"{p['case']} {p['client']}->{p['server']} @{p['netem']}" for p in pairs if p["verdict"] == "FAIL"]
    s = result["settings"]
    doc = {"schema": 1, "run": pathlib.Path(outdir).name, "dir": str(outdir), "stand": stand_of(result),
           "ours": ours_rev(result), "started": result.get("started"), "finished": result.get("finished"),
           "interrupted": bool(result.get("interrupted")),
           "settings": {k: s[k] for k in SUMMARY_SETTINGS if k in s}, "env": result.get("env"),
           "cells": rows, "compat": pairs,
           "verdict": {"failed": sorted(set(failed)), "incompatible": incompatible, "regressions": regressed,
                       "ahead_of": ahead_of(rows)}}
    code = 1 if doc["interrupted"] or failed else 4 if incompatible else 3 if regressed else 0
    doc["exit"] = code
    return doc, code


def csv_text(doc):
    """The cells of a summary as CSV."""
    head = ["case", "budget", "core", "streams", "status", "up_gbps", "down_gbps", "cpu_client", "cpu_server",
            "rss_client_mib", "rss_server_mib", "samples", "spread"]
    lines = [",".join(head)]
    for r in doc["cells"]:
        values = [r["case"], r.get("budget"), r["core"], r["streams"], r["status"], r.get("up_gbps"),
                  r.get("down_gbps"), (r.get("cpu_s_per_gb") or {}).get("client"),
                  (r.get("cpu_s_per_gb") or {}).get("server"), (r.get("rss_mib") or {}).get("client"),
                  (r.get("rss_mib") or {}).get("server"), r.get("samples"), r.get("spread")]
        lines.append(",".join("" if v is None else str(v) for v in values))
    return "\n".join(lines) + "\n"
