#!/usr/bin/env python3
"""linkmon_report.py - turn linkmon log files into a single self-contained HTML report.

Usage:
    python linkmon_report.py linkmon.*.txt -o report.html
    python linkmon_report.py exported-log.txt --title "Customer 1234 - Dec 2026"
    python linkmon_report.py linkmon.*.txt --csv samples.csv

Input: any text containing linkmon lines - the router's linkmon.N.txt disk-log
files, a saved `/log print` export, or a syslog file. Lines are found by the
"linkmon v1" marker, so other content is ignored and duplicates are removed.

Only the Python 3.8+ standard library is needed. The report has no external
dependencies and opens offline in any browser.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import glob
import html
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

LINE_RE = re.compile(r"linkmon v1 (.*)$")
KV_RE = re.compile(r"(\w+)=(\S*)")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_ts(s: str) -> datetime | None:
    """t= is <date>T<time>. RouterOS 7.10+ dates are ISO; older ones are mmm/dd/yyyy."""
    try:
        d, t = s.split("T", 1)
        if "/" in d:
            mon, day, year = d.split("/")
            d = f"{int(year):04d}-{MONTHS[mon.lower()]:02d}-{int(day):02d}"
        return datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M:%S")
    except (ValueError, KeyError):
        return None


def num(v: str | None) -> float | None:
    if v is None or v in ("", "-"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def read_records(paths: list[str]) -> list[dict]:
    seen: set[str] = set()
    recs: list[dict] = []
    for p in paths:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                m = LINE_RE.search(raw.rstrip())
                if not m:
                    continue
                body = m.group(1)
                if body in seen:
                    continue
                seen.add(body)
                kv = dict(KV_RE.findall(body))
                ts = parse_ts(kv.get("t", ""))
                if ts is None or "p" not in kv:
                    continue
                kv["_ts"] = ts
                recs.append(kv)
    recs.sort(key=lambda r: r["_ts"])
    return recs


def build_model(recs: list[dict], loss_threshold: float) -> dict:
    probes: dict[str, dict] = {}
    for r in recs:
        name = r["p"]
        pr = probes.setdefault(name, {
            "name": name, "kind": r.get("k", "?"), "host": r.get("h", "?"),
            "samples": [], "events": []})
        ts = calendar.timegm(r["_ts"].timetuple())  # router wall-clock, tz-free
        ev = r.get("ev", "test")
        if ev != "test":
            pr["events"].append([ts, ev])
            continue
        up = 1 if r.get("s") == "up" else 0
        if pr["kind"] == "icmp":
            sent, recv = num(r.get("sent")), num(r.get("recv"))
            if not sent:
                continue  # a probe that hasn't completed a cycle yet
            pr["samples"].append([ts, up, num(r.get("loss")), num(r.get("avg")),
                                  num(r.get("min")), num(r.get("max")),
                                  num(r.get("jit")), int(sent), int(recv or 0)])
        elif pr["kind"] == "tcp-conn":
            pr["port"] = r.get("port")
            pr["samples"].append([ts, up, num(r.get("ct"))])
        else:
            pr["samples"].append([ts, up, r.get("ip", "-")])

    order = sorted(probes.values(), key=lambda p: ({"icmp": 0, "tcp-conn": 1}.get(p["kind"], 2), p["name"]))
    for i, p in enumerate(order):
        p["slot"] = i % 8
        p["summary"] = summarise(p, loss_threshold)
        p["episodes"] = episodes(p, loss_threshold)
    return {"probes": order, "incidents": incidents(order)}


def pct(n: float, d: float) -> float | None:
    return round(100.0 * n / d, 3) if d else None


def percentile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 3)


def summarise(p: dict, thr: float) -> dict:
    s = p["samples"]
    out = {"n": len(s), "up_pct": pct(sum(x[1] for x in s), len(s))}
    if p["kind"] == "icmp":
        sent = sum(x[7] for x in s)
        recv = sum(x[8] for x in s)
        avgs = [x[3] for x in s if x[3] is not None]
        out.update(sent=sent, lost=sent - recv, loss_pct=pct(sent - recv, sent),
                   clean_pct=pct(sum(1 for x in s if (x[2] or 0) == 0), len(s)),
                   bad_cycles=sum(1 for x in s if (x[2] or 0) >= thr),
                   worst_loss=max((x[2] or 0 for x in s), default=None),
                   rtt_avg=round(sum(avgs) / len(avgs), 3) if avgs else None,
                   rtt_p95=percentile(avgs, 0.95),
                   rtt_max=max((x[5] for x in s if x[5] is not None), default=None))
    elif p["kind"] == "tcp-conn":
        ct = [x[2] for x in s if x[2] is not None]
        out.update(fails=sum(1 for x in s if not x[1]),
                   ct_avg=round(sum(ct) / len(ct), 3) if ct else None,
                   ct_p95=percentile(ct, 0.95), ct_max=max(ct, default=None))
    else:
        out.update(fails=sum(1 for x in s if not x[1]))
    return out


def typical_gap(s: list) -> int:
    if len(s) < 2:
        return 60
    gaps = sorted(b[0] - a[0] for a, b in zip(s, s[1:]))
    return max(1, gaps[len(gaps) // 2])


def episodes(p: dict, thr: float) -> list:
    """Runs of consecutive bad cycles: [start, end, peak_loss, cycles]. Each sample
    covers the interval leading up to its timestamp."""
    s = p["samples"]
    gap = typical_gap(s)
    eps: list = []
    cur = None
    for x in s:
        if p["kind"] == "icmp":
            bad, sev = (x[2] or 0) >= thr or not x[1], (x[2] if x[2] is not None else 100.0)
        else:
            bad, sev = not x[1], 100.0
        if bad:
            start = x[0] - gap
            if cur and start <= cur[1] + gap // 2:
                cur[1] = x[0]
                cur[2] = max(cur[2], sev)
                cur[3] += 1
            else:
                cur = [start, x[0], sev, 1]
                eps.append(cur)
    return eps


def incidents(probes: list) -> list:
    """Merge per-probe episodes that overlap in time into incidents."""
    spans = [(e[0], e[1], e[2], p["name"], p["kind"]) for p in probes for e in p["episodes"]]
    spans.sort()
    out: list = []
    for st, en, peak, name, kind in spans:
        if out and st <= out[-1]["end"]:
            inc = out[-1]
            inc["end"] = max(inc["end"], en)
            inc["peak"][name] = max(inc["peak"].get(name, 0), peak)
        else:
            out.append({"start": st, "end": en, "peak": {name: peak}})
    icmp_names = {p["name"] for p in probes if p["kind"] == "icmp"}
    for inc in out:
        hit_icmp = icmp_names & inc["peak"].keys()
        all_icmp = bool(icmp_names) and hit_icmp == icmp_names
        full = all_icmp and all(inc["peak"][n] >= 100 for n in icmp_names)
        if full:
            inc["severity"], inc["what"] = "critical", "Outage: every ping target unreachable"
        elif all_icmp:
            inc["severity"], inc["what"] = "serious", "Loss on every ping target (link-wide)"
        elif hit_icmp:
            inc["severity"], inc["what"] = "warning", "Loss on some targets only"
        else:
            inc["severity"], inc["what"] = "warning", "Service check failed (TCP/DNS)"
    return out


def write_csv(model: dict, path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["time", "probe", "type", "host", "status", "loss_pct", "rtt_avg_ms",
                    "rtt_min_ms", "rtt_max_ms", "jitter_ms", "sent", "received",
                    "tcp_connect_ms", "dns_ip"])
        for p in model["probes"]:
            for x in p["samples"]:
                t = (datetime(1970, 1, 1) + timedelta(seconds=x[0])).isoformat(sep=" ")
                st = "up" if x[1] else "down"
                if p["kind"] == "icmp":
                    w.writerow([t, p["name"], "icmp", p["host"], st, *x[2:7], x[7], x[8], "", ""])
                elif p["kind"] == "tcp-conn":
                    w.writerow([t, p["name"], "tcp", f'{p["host"]}:{p.get("port")}', st,
                                "", "", "", "", "", "", "", x[2], ""])
                else:
                    w.writerow([t, p["name"], "dns", p["host"], st,
                                "", "", "", "", "", "", "", "", x[2]])


def render(model: dict, title: str, sources: list[str], thr: float) -> str:
    # Timestamps are router wall-clock seconds (no timezone); the page formats
    # them with UTC getters so they display exactly as the router logged them.
    payload = json.dumps({"probes": model["probes"], "incidents": model["incidents"],
                          "lossThreshold": thr}, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    tpl = (Path(__file__).with_name("report_template.html")).read_text(encoding="utf-8")
    gen = datetime.now().strftime("%Y-%m-%d %H:%M")
    return (tpl.replace("__TITLE__", html.escape(title))
               .replace("__GENERATED__", html.escape(gen))
               .replace("__SOURCES__", html.escape(", ".join(Path(s).name for s in sources)))
               .replace("__DATA__", payload))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+", help="linkmon log files (globs ok)")
    ap.add_argument("-o", "--output", default="linkmon-report.html")
    ap.add_argument("--title", default="Link quality report")
    ap.add_argument("--loss-threshold", type=float, default=2.0,
                    help="a ping cycle with at least this %% loss counts as bad (default 2)")
    ap.add_argument("--csv", help="also write every sample to this CSV file")
    a = ap.parse_args()

    paths: list[str] = []
    for f in a.files:
        paths.extend(sorted(glob.glob(f)) or [f])
    missing = [p for p in paths if not Path(p).is_file()]
    if missing:
        print("not found: " + ", ".join(missing), file=sys.stderr)
        return 2
    recs = read_records(paths)
    if not recs:
        print("no linkmon lines found in the input", file=sys.stderr)
        return 1
    model = build_model(recs, a.loss_threshold)
    Path(a.output).write_text(render(model, a.title, paths, a.loss_threshold), encoding="utf-8")
    if a.csv:
        write_csv(model, a.csv)
    first, last = recs[0]["_ts"], recs[-1]["_ts"]
    print(f"{len(recs)} records, {len(model['probes'])} probes, {first} -> {last}, "
          f"{len(model['incidents'])} incidents -> {a.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
