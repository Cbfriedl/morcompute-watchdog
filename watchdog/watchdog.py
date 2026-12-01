#!/usr/bin/env python3
"""
External dead-man's switch for the Morpheus provider.

Runs on GitHub Actions (or any host that is NOT the provider box). Its whole
purpose is to detect the failure the on-box monitor structurally cannot report:
the box being dead.

It deliberately holds NO credential belonging to the provider host:
  * it reads public chain state via a public RPC
  * it probes the provider's public port the way a customer would
  * the only secret is the ntfy topic, supplied via env (Actions secret)

Because Actions runners are ephemeral there is no persistent state, so this
alerts on every failing run rather than edge-triggering. For "the box is
dead", repeated alerts are the correct behaviour.

Exit code: 0 unless the node is actually broken (unreachable, inactive, or the
chain unreadable), so a red Actions run always means an outage. Low headroom is
a warning: it alerts via ntfy but never fails the run.
"""

import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone

DIAMOND = "0x6aBE1d282f72B474E54527D93b979A4f64d3030a"
SEL_GET_PROVIDER = "0x55f21eb7"
SEL_IS_ACTIVE = "0x63ef175d"
WEI = 10 ** 18

PROVIDER = os.environ.get("PROVIDER_ADDRESS", "").strip()
ENDPOINT = os.environ.get("PROVIDER_ENDPOINT", "").strip()   # host:port
RPCS = [r.strip() for r in os.environ.get(
    "WATCHDOG_RPCS",
    "https://mainnet.base.org,https://base.drpc.org,https://base.publicnode.com"
).split(",") if r.strip()]
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
# Headroom only matters when it would run out within this many days; the
# percentage of stake is irrelevant. Operator 12-01: auto-restake on the box
# stakes more below 1 day at the 10-day rate, so warn only within 1 day of
# that (2 days). The workflow sets it; keep both in step with auto-restake.json.
HEADROOM_OK_DAYS = float(os.environ.get("HEADROOM_OK_DAYS", "2"))
TCP_TIMEOUT = float(os.environ.get("TCP_TIMEOUT", "12"))

problems = []
warnings = []
notes = []


def notify(title, message, priority="urgent", tags="rotating_light"):
    if not NTFY_TOPIC:
        sys.stderr.write("NTFY_TOPIC unset; cannot notify\n")
        return
    subprocess.run(
        ["curl", "-s", "-S", "--max-time", "20",
         "-H", "Title: %s" % title,
         "-H", "Priority: %s" % priority,
         "-H", "Tags: %s" % tags,
         "-d", message,
         "%s/%s" % (NTFY_SERVER, NTFY_TOPIC)],
        capture_output=True)


def rpc(method, params):
    """Try each RPC in turn. Only a failure of ALL of them counts as an
    outage — otherwise one flaky public endpoint would page us at 3am."""
    last = None
    for url in RPCS:
        try:
            payload = json.dumps({"jsonrpc": "2.0", "id": 1,
                                  "method": method, "params": params})
            p = subprocess.run(
                ["curl", "-s", "--max-time", "25", "-X", "POST", url,
                 "-H", "content-type: application/json", "--data-binary", "@-"],
                input=payload.encode(), capture_output=True)
            r = json.loads(p.stdout)
            if "error" in r:
                raise RuntimeError(str(r["error"])[:150])
            return r["result"]
        except Exception as e:
            last = "%s: %s" % (url, str(e)[:120])
    raise RuntimeError("all RPCs failed; last=%s" % last)


def words(h):
    h = h[2:] if h.startswith("0x") else h
    return [h[i:i + 64] for i in range(0, len(h), 64)]


def check_tcp(hostport):
    """Probe the provider port exactly as a customer's client would."""
    if ":" not in hostport:
        return False, "malformed endpoint %r" % hostport
    host, _, port = hostport.rpartition(":")
    t0 = time.time()
    try:
        with socket.create_connection((host, int(port)), timeout=TCP_TIMEOUT):
            return True, "connected in %.0f ms" % ((time.time() - t0) * 1000)
    except Exception as e:
        return False, str(e)[:120]


def main():
    if not PROVIDER:
        sys.stderr.write("PROVIDER_ADDRESS unset\n")
        return 2

    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    addr = PROVIDER.lower().replace("0x", "").rjust(64, "0")

    # ---- chain state --------------------------------------------------
    endpoint = ENDPOINT
    headroom_mor = earned_mor = None
    try:
        w = words(rpc("eth_call", [{"to": DIAMOND,
                                    "data": SEL_GET_PROVIDER + addr}, "latest"]))
        b = int(w[0], 16) // 32
        eb = b + int(w[b], 16) // 32
        n = int(w[eb], 16)
        onchain_ep = bytes.fromhex(
            "".join(w[eb + 1: eb + 1 + (n + 31) // 32])[: n * 2]
        ).decode("utf8", "replace")
        stake = int(w[b + 1], 16)
        earned = int(w[b + 4], 16)
        deleted = bool(int(w[b + 5], 16))
        active = bool(int(rpc("eth_call", [{"to": DIAMOND,
                                            "data": SEL_IS_ACTIVE + addr},
                                           "latest"]), 16))

        headroom = stake - earned
        headroom_mor, earned_mor = headroom / WEI, earned / WEI
        pct = (100.0 * headroom / stake) if stake else 0.0
        notes.append("stake %.2f MOR | earned %.2f | headroom %.2f (%.1f%%) | "
                     "active=%s | endpoint=%s"
                     % (stake / WEI, earned / WEI, headroom / WEI, pct,
                        active, onchain_ep))

        # Prefer the on-chain endpoint over any hardcoded value: that is the
        # address customers will actually dial.
        if onchain_ep:
            endpoint = onchain_ep

        if deleted or not active:
            problems.append("PROVIDER NOT ACTIVE on-chain (isDeleted=%s active=%s). "
                            "If unintended, treat as key compromise."
                            % (deleted, active))
    except Exception as e:
        problems.append("Cannot read chain state from any RPC: %s" % str(e)[:200])

    # ---- external liveness -------------------------------------------
    # This is the check the on-box monitor cannot perform for itself.
    tcp_ok = False
    if endpoint:
        ok, detail = check_tcp(endpoint)
        tcp_ok = ok
        notes.append("tcp %s: %s" % (endpoint, detail))
        if not ok:
            problems.append("Provider endpoint %s is UNREACHABLE from the public "
                            "internet (%s). Box, container, or network is down — "
                            "customers cannot open sessions." % (endpoint, detail))
    else:
        problems.append("No provider endpoint known (chain read failed and "
                        "PROVIDER_ENDPOINT unset) — cannot probe liveness.")

    # ---- record the probe so the dashboard can show real uptime -------
    # A browser cannot TCP-probe the node, so availability has to come from
    # here. We keep a rolling window and commit it back to the repo; the
    # dashboard reads it as a static file.
    hist_path = os.environ.get("STATUS_FILE", "status.json")
    try:
        try:
            with open(hist_path) as f:
                hist = json.load(f)
        except Exception:
            hist = {"checks": []}
        checks = hist.get("checks") or []
        checks.append({"t": int(time.time()),
                       "ok": 1 if (endpoint and tcp_ok) else 0})
        # 7 days at one probe per 13 min ~= 776 entries
        checks = checks[-800:]
        now_ts = int(time.time())
        # Earned samples give the earning rate for the headroom runway.
        earned_hist = hist.get("earned") or []
        if earned_mor is not None:
            earned_hist.append({"t": now_ts, "mor": round(earned_mor, 4)})
        earned_hist = [e for e in earned_hist if now_ts - e["t"] <= 8 * 86400]
        def uptime_pct(window):
            sel = [c for c in checks if now_ts - c["t"] <= window]
            return round(100.0 * sum(c["ok"] for c in sel) / len(sel), 2) if sel else None
        hist = {
            "updated": stamp,
            "endpoint": endpoint,
            "last_ok": bool(checks[-1]["ok"]),
            "uptime_24h": uptime_pct(86400),
            "uptime_7d": uptime_pct(7 * 86400),
            "checks_total": len(checks),
            "first_check": checks[0]["t"],
            "checks": checks,
            "earned": earned_hist,
        }
        with open(hist_path, "w") as f:
            json.dump(hist, f, separators=(",", ":"))
        notes.append("uptime 24h=%s%% 7d=%s%% over %d checks"
                     % (hist["uptime_24h"], hist["uptime_7d"], len(checks)))
    except Exception as e:
        sys.stderr.write("could not update status file: %s\n" % e)
        earned_hist = []

    # ---- headroom runway (warning only) -------------------------------
    # Rate from the OLDEST sample at least 6 h old in the kept history (up to
    # 8 days), close to the 10-day rate auto-restake uses. The old ~24 h
    # window swung 2-3x with one buyer and pushed 119 false alarms (operator
    # 12-01). A drop in earned means a new reward period, so samples before it
    # are skipped. Too little history means no verdict, never an alert.
    if headroom_mor is not None:
        now_ts = int(time.time())
        base = None
        for e in earned_hist:
            age = now_ts - e["t"]
            if e["mor"] > earned_mor + 0.01:
                base = None
            elif 6 * 3600 <= age <= 8 * 86400 and base is None:
                base = e
        if base:
            rate = (earned_mor - base["mor"]) * 86400 / (now_ts - base["t"])
            if rate > 0:
                days = headroom_mor / rate
                notes.append("headroom runway %.1f days at %.2f MOR/day"
                             % (days, rate))
                if days < HEADROOM_OK_DAYS:
                    warnings.append(
                        "Headroom %.2f MOR lasts %.1f days at %.2f MOR/day "
                        "(under %.0f). Sessions stop paying at 0 — top up "
                        "before then." % (headroom_mor, days, rate,
                                          HEADROOM_OK_DAYS))

    # ---- report -------------------------------------------------------
    body = "%s\n\n%s" % (stamp, "\n".join(notes))
    print(body)
    if warnings and not problems:
        print("\nWARNINGS:\n" + "\n".join(warnings))
        notify("Morpheus watchdog: headroom",
               "\n\n".join(warnings) + "\n\n---\n" + body,
               priority="high", tags="warning")
        return 0
    if problems:
        problems.extend(warnings)
        msg = "\n\n".join(problems) + "\n\n---\n" + body
        print("\nPROBLEMS:\n" + "\n".join(problems), file=sys.stderr)
        notify("Morpheus watchdog: %d problem(s)" % len(problems), msg)
        return 1

    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
