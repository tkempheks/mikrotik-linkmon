# linkmon — continuous link-quality monitoring for MikroTik RouterOS

linkmon turns a MikroTik router into a 24/7 link-quality recorder. It pings a few targets continuously
(about one packet per second each), runs TCP-handshake and DNS checks, and writes one compact summary line
per probe per cycle to a rotating log file. Copy the files off the router, run one Python script, and you get
a self-contained HTML report: loss and latency graphs, an incident list, and per-target statistics.

It is built for the case where a customer reports intermittent drops and the only tool at hand is the
router itself. A one-off `/ping count=10000` covers under three hours, needs someone to start and read it,
and can't say *when* the loss happened. linkmon runs indefinitely, timestamps every minute, and shows whether
loss hit **every** target at once (the shared link) or only one destination.

![Report overview (simulated sample data)](docs/report-overview.png)

**[Open the live sample report](https://tkempheks.github.io/mikrotik-linkmon/sample-report.html)**: it was built from **simulated** data with two outages, an evening of link-wide loss and one target-only problem. Hover the charts, drag to zoom, or click an incident.

## What it measures

| Probe type | How | Recorded per cycle |
|---|---|---|
| `icmp` | 55 pings, 1 s apart, every 60 s | sent, received, loss %, RTT min/avg/max, jitter, std-dev |
| `tcp-conn` | one TCP handshake every 30 s | success/failure, connect time |
| `dns` | one lookup every 60 s against a chosen resolver | success/failure, answer |

Up/down state changes are also logged as separate event lines.

## Impact on the router

linkmon uses RouterOS's own **Netwatch** engine to do the probing, so there is no long-running script and no
polling loop. A small recorder script runs once per probe cycle, for a few milliseconds.

Measured on a hAP ac³ (RouterOS 7.25.2, 4-core ARM, 256 MB) with the default five probes:

| | |
|---|---|
| CPU | ~0.3 % (profiled; not distinguishable from idle) |
| RAM | ~1 MB |
| Probe traffic | 3 pings/s plus a TCP handshake every 30 s and a DNS query every 60 s, under 1 kbit/s in total |
| Log volume | ~6 lines/min, ~1.2 MB/day; default retention 10 × 5 000 lines ≈ 5.8 days ≈ 7 MB |

The installer refuses to run if the configured disk logs would use more than half of the free flash. If flash
wear or space is a concern, log to `memory` (RAM only) or to a `remote` syslog server instead.

linkmon logs with the `script,debug` topics. RouterOS's default logging rules don't record `debug`, so
the normal system log is not flooded. Only linkmon's own rule picks the lines up. The lines are still visible
under **Log** in Winbox, so filter on `linkmon` (or hide it) when you read the log.

## Requirements

* RouterOS **7.4 or newer** (Netwatch `icmp` / `tcp-conn` / `dns` probe types and `test-script`). Tested on 7.25.2.
* A correct clock: enable NTP (`/system ntp client set enabled=yes servers=pool.ntp.org`), or the report's
  timeline will be wrong.
* Python 3.8+ on the machine that builds the report. Standard library only, nothing to install.

## Install

1. Download [`linkmon.rsc`](linkmon.rsc) and edit the **CONFIG** block at the top:
   * **Probes:** for an access link, put one target on each side of the link you suspect. For example, use the
     customer's CPE/WAN address *and* two or three internet targets. Loss on the CPE probe alone points at
     the access link. Loss on every target with the CPE clean points upstream.
   * **Output:** `disk` (default), `memory` or `remote`.
2. Upload it to the router (Winbox → Files, drag and drop, or `scp linkmon.rsc admin@router:/`).
3. In a terminal on the router:

   ```
   /import linkmon.rsc
   ```

   Re-importing is safe: it removes the previous linkmon objects first, so you can change the config and
   import again.

Everything linkmon creates carries the comment `linkmon`: the Netwatch entries, the `linkmon-record` script,
one logging action and one logging rule.

> **Routers with a `flash/` folder** (some older or small-flash models): anything outside `flash/` is lost
> on reboot. Set `lmDiskFile "flash/linkmon"` on these.

## Collect the data and build the report

The log files are `linkmon.0.txt`, `linkmon.1.txt` and so on, under **Files**. Download them (Winbox:
drag them out of Files) or:

```
echo "get linkmon.*.txt" | sftp admin@router
```

This fetches every file in one go and asks for the password once. Plain `scp` with a wildcard does **not** work,
because RouterOS's SCP server doesn't expand `*`. Use scp only for a single named file, for example
`scp -O admin@router:/linkmon.0.txt .`

Then:

```
python tools/linkmon_report.py linkmon.*.txt -o report.html --title "Customer 1234 – link quality"
```

Open `report.html` in any browser. It works offline and the data is embedded, so you can email or attach it.

Options:

* `--loss-threshold 2`: a cycle with at least this % loss counts as bad (default 2 %, about one lost ping in 55).
* `--csv samples.csv`: also export every sample as CSV.

The parser looks for `linkmon v1` anywhere in a line. Syslog files or a saved `/log print` work as input too,
and duplicate lines are removed.

### What the report shows

* **Summary tiles:** overall packet loss, number of incidents, full outages and their duration.
* **Incidents:** runs of bad cycles, merged across targets and graded:
  * **Critical:** every ping target unreachable.
  * **Serious:** loss on every target at once (link-wide).
  * **Warning:** loss on some targets only, or a TCP/DNS check failed.

  Click an incident to zoom the charts to it.
* **Charts:** packet loss per cycle (one row per target), average RTT, TCP connect time and service-check
  failures. All charts share one time axis with a synced crosshair. Hover for exact values, and drag
  across any chart to zoom.
* **Per-target summary:** for whatever time range is selected.

## Uninstall

```
/import linkmon-uninstall.rsc
```

This removes everything linkmon created except its log files. Delete those from Files when you no longer need them.

## Log line format

```
linkmon v1 t=2026-12-11T09:51:07 p=google k=icmp h=8.8.8.8 ev=test s=up sent=55 recv=38 loss=30.9 min=24.886 avg=27.000 max=30.868 jit=5.982 sd=1.456
linkmon v1 t=2026-12-11T09:51:13 p=cf-https k=tcp-conn h=1.1.1.1 ev=test s=down port=443 ct=-
linkmon v1 t=2026-12-11T09:52:12 p=dns-google k=dns h=www.google.com ev=test s=up srv=8.8.8.8 ip=142.251.152.119
linkmon v1 t=2026-12-11T09:53:07 p=quad9 k=icmp h=9.9.9.9 ev=up s=up
```

`t` is the router's local clock and times are in ms. `-` means no value: no replies in that cycle, or a
failed check. Each `icmp` line summarises the cycle that ended at `t`.

## Licence

MIT. See [LICENSE](LICENSE).
