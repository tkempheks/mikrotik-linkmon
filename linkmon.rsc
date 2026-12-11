# linkmon - lightweight link-quality monitor for MikroTik RouterOS v7
# https://github.com/tkempheks/mikrotik-linkmon  (MIT licence)
#
# What it does
#   Uses the built-in Netwatch engine to probe a few targets continuously
#   (ICMP at 1 packet/s, plus optional TCP-connect and DNS checks) and writes
#   one compact summary line per probe per test cycle to a rotating log file.
#   Pull the files off the router and run tools/linkmon_report.py to get an
#   HTML report with graphs and an outage list.
#
# Install
#   1. Edit the CONFIG block below (targets, intervals, log storage).
#   2. Upload this file to the router (Winbox Files, or scp).
#   3. /import linkmon.rsc
#   Re-importing is safe: it removes the previous linkmon objects first.
#
# Remove
#   /import linkmon-uninstall.rsc
#
# Requires RouterOS 7.x with Netwatch probe types (icmp / tcp-conn / dns)
# and test-script support (7.4 or later; tested on 7.25.2).

{
# ============================== CONFIG ======================================
# Each probe: name (unique, no spaces), type (icmp | tcp-conn | dns), host,
# plus type-specific keys.
#   icmp     : nothing extra. Sends lmPingCount pings lmPingGap apart every
#              lmIcmpInterval - by default 55 pings across each minute.
#   tcp-conn : port. One TCP handshake every lmTcpInterval.
#   dns      : server (resolver IP) - host is the name to resolve.
# Tip: include one target on your own network edge (the customer CPE, or the
# next hop) and two or three on the internet, so a report can show WHERE the
# loss starts.
:local lmProbes {
  {name="cloudflare";  type="icmp";     host="1.1.1.1"};
  {name="google";      type="icmp";     host="8.8.8.8"};
  {name="quad9";       type="icmp";     host="9.9.9.9"};
  {name="cf-https";    type="tcp-conn"; host="1.1.1.1"; port=443};
  {name="dns-google";  type="dns";      host="www.google.com"; server="8.8.8.8"}
}

# ICMP sampling. lmPingCount * lmPingGap must stay below lmIcmpInterval.
:local lmIcmpInterval 60s
:local lmPingCount 55
:local lmPingGap 1s
:local lmPingSize 64

# TCP / DNS sampling (one attempt per interval each).
:local lmTcpInterval 30s
:local lmDnsInterval 60s

# Where results go:
#   disk   - rotating text files on the router (survives reboot). Default.
#            ~145 bytes per line. The 5 default probes write ~6 lines/min,
#            ~8 600 lines/day, ~1.2 MB/day. Defaults below keep 10 x 5 000
#            lines = ~5.8 days in ~7 MB, oldest file rotated out first.
#   memory - RAM only, no flash writes. Lost on reboot; ~150 bytes RAM per line.
#   remote - send to a syslog server (set lmRemote).
:local lmTarget "disk"
:local lmDiskFile "linkmon"
:local lmDiskLines 5000
:local lmDiskFiles 10
:local lmMemLines 20000
:local lmRemote "0.0.0.0"
# ============================ END CONFIG ====================================

:local tag "linkmon"
:if ($lmTarget = "disk") do={
  :local need ($lmDiskLines * $lmDiskFiles * 145)
  :local free [/system resource get free-hdd-space]
  :if ($need > ($free / 2)) do={
    :put ("linkmon: STOPPED - disk logs could use " . ($need / 1048576) . " MiB but only " \
      . ($free / 1048576) . " MiB of flash is free. Lower lmDiskLines/lmDiskFiles, or use memory/remote.")
    :error "linkmon: not enough free flash"
  }
}
:put "linkmon: removing any previous install"
/tool netwatch remove [find where comment=$tag]
/system logging remove [find where comment=$tag]
/system logging action remove [find where comment=$tag]
/system script remove [find where name="linkmon-record"]

:put "linkmon: installing recorder script"
/system script add name="linkmon-record" comment=$tag dont-require-permissions=yes \
  policy=read,write,test source={
# Called by Netwatch with: probe=<netwatch name> [ev=test|up|down]
# Emits one line: linkmon v1 t=<date>T<time> p=<probe> k=<type> h=<host> ev=<ev> s=<status> ...
:local evn "test"
:if ([:typeof $ev] = "str") do={ :set evn $ev }
:local id [/tool netwatch find where name=$probe]
:if ([:len $id] = 0) do={ :return "" }
:local d [/tool netwatch get ($id->0)]
:local ms do={
  :if ([:typeof $1] != "time") do={ :return "-" }
  :local us ([:tonsec $1] / 1000)
  :local fr [:tostr ($us % 1000)]
  :while ([:len $fr] < 3) do={ :set fr ("0" . $fr) }
  :return (($us / 1000) . "." . $fr)
}
:local k ($d->"type")
:local line ("linkmon v1 t=" . [/system clock get date] . "T" . [/system clock get time] \
  . " p=" . $probe . " k=" . $k . " h=" . ($d->"host") . " ev=" . $evn ." s=" . ($d->"status"))
# up/down events are short markers; the stats for that cycle are on the
# matching ev=test line.
:if ($evn != "test") do={ :log debug $line; :return "" }
:if ($k = "icmp") do={
  # Netwatch reports loss-percent in tenths of a percent (872 = 87.2%).
  :local lp [:tonum ($d->"loss-percent")]
  :local loss "-"
  :if ([:typeof $lp] = "num") do={ :set loss (($lp / 10) . "." . ($lp % 10)) }
  :local recv [:tonum ($d->"response-count")]
  :set line ($line . " sent=" . ($d->"sent-count") . " recv=" . ($d->"response-count") . " loss=" . $loss)
  :if ($recv > 0) do={
    :set line ($line . " min=" . [$ms ($d->"rtt-min")] \
      . " avg=" . [$ms ($d->"rtt-avg")] . " max=" . [$ms ($d->"rtt-max")] \
      . " jit=" . [$ms ($d->"rtt-jitter")] . " sd=" . [$ms ($d->"rtt-stdev")])
  } else={
    # No replies: Netwatch keeps the previous cycle's RTTs, so don't repeat them.
    :set line ($line . " min=- avg=- max=- jit=- sd=-")
  }
}
:if ($k = "tcp-conn") do={
  :local ct "-"
  :if (($d->"status") = "up") do={ :set ct [$ms ($d->"tcp-connect-time")] }
  :set line ($line . " port=" . ($d->"port") . " ct=" . $ct)
}
:if ($k = "dns") do={
  :local ip ($d->"ip")
  :if ([:typeof $ip] = "nothing" or ($d->"status") != "up") do={ :set ip "-" }
  :set line ($line . " srv=" . ($d->"dns-server") . " ip=" . $ip)
}
:log debug $line
}

:put "linkmon: configuring logging"
:if ($lmTarget = "memory") do={
  /system logging action add name=$tag comment=$tag target=memory memory-lines=$lmMemLines
} else={
  :if ($lmTarget = "remote") do={
    /system logging action add name=$tag comment=$tag target=remote remote=$lmRemote
  } else={
    /system logging action add name=$tag comment=$tag target=disk disk-file-name=$lmDiskFile \
      disk-lines-per-file=$lmDiskLines disk-file-count=$lmDiskFiles disk-stop-on-full=no
  }
}
# Lines are logged with topics script,debug. RouterOS's default rules do not
# log debug, so linkmon never floods the normal log - only this rule sees it.
/system logging add topics=script,debug regex="^linkmon " action=$tag comment=$tag

:put "linkmon: adding probes"
:foreach p in=$lmProbes do={
  :local n ($p->"name")
  :local call (":local f [:parse [/system script get linkmon-record source]]; \$f probe=\"" . $n . "\"")
  :local t ($p->"type")
  :if ($t = "icmp") do={
    /tool netwatch add name=$n comment=$tag type=icmp host=($p->"host") \
      interval=$lmIcmpInterval packet-count=$lmPingCount packet-interval=$lmPingGap \
      packet-size=$lmPingSize test-script=$call \
      up-script=($call . " ev=\"up\"") down-script=($call . " ev=\"down\"")
  }
  :if ($t = "tcp-conn") do={
    /tool netwatch add name=$n comment=$tag type=tcp-conn host=($p->"host") port=($p->"port") \
      interval=$lmTcpInterval test-script=$call \
      up-script=($call . " ev=\"up\"") down-script=($call . " ev=\"down\"")
  }
  :if ($t = "dns") do={
    /tool netwatch add name=$n comment=$tag type=dns host=($p->"host") dns-server=($p->"server") \
      interval=$lmDnsInterval test-script=$call \
      up-script=($call . " ev=\"up\"") down-script=($call . " ev=\"down\"")
  }
  :put ("  + " . $n . " (" . $t . " " . ($p->"host") . ")")
}

:log info ("linkmon installed: " . [:len $lmProbes] . " probes, output=" . $lmTarget)
:put "linkmon: done. Results appear in the log target after the first test cycle."
}
