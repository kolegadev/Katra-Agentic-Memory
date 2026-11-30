#!/usr/bin/env python3
"""Machine-health reviewer — the host agent's daily custody loop over team machines.

Reads machine_health events from Katra (Mongo), assesses every known machine,
flags problems, and drives the incident-improvement loop (the operator's
private incident record, not published): machines that recovered inside the window get a
CARD DUE marker so the reviewing session closes the incident with a card.

Output:
- human report on stdout
- history appended to ~/.katra/inbox/health-reports.md
- when anything needs action: an "Attention: <local identity>" agent message
  AUTHORED BY the system identity (Katra) and posted to the shared scope
  (tagged machine-health-report) so the local inbox loop can fetch it: the
  loop's candidate query excludes events authored by its own identity, so a
  self-authored alert could never be dispatched (2026-09-26 incident) —
  author and recipient must differ, plus a needs-owner entry for anything
  that is the owner's call (hardware, tailnet-level, machines with no
  collector).

Usage:
    python3 health_review.py --hours 26 [--write-report] [--post-alert]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPORT_FILE = Path.home() / ".katra" / "inbox" / "health-reports.md"
NEEDS_OWNER = Path.home() / ".katra" / "inbox" / "needs-owner.md"
BOOT_FORENSICS = Path("/var/lib/boot-forensics/forensics.log")
API = "http://localhost:9012/api/v1"

# Machines the custody loop tracks (2026-10-15). A machine that produces ZERO
# samples in the window used to be invisible: the per-machine assessment only
# walks machines derived FROM the samples, so agent-b's full-silence stretch
# (~28 h, 10-14/15) produced a review with no PROBLEMS line at all — quieter
# than a partial-stale window, which is backwards. Roster machines with no
# samples now get a loud line. Override with HEALTH_MACHINES="a,b".
KNOWN_MACHINES = [m.strip() for m in
                  (os.environ.get("HEALTH_MACHINES", "host-a,client-mac.local") or "").split(",")
                  if m.strip()]

# Identity is deployment data. The alert is ADDRESSED to the local identity
# (KATRA_USER_ID) but AUTHORED by the system identity (Katra): the inbox
# candidate query excludes events authored by the consuming loop's own
# AGENT_ID ("not authored by me"), so a self-authored alert can never be
# dispatched to the loop it is meant for. 2026-09-19..26: every daily alert
# was undeliverable — self-authored while the identity was the local one,
# then (env-defaulted "katra") addressed to a name no loop's store query
# fetches. Author and recipient must differ for delivery; see
# the operator's private incident record, card health-alert-undeliverable.
LOCAL_ID = (os.environ.get("KATRA_USER_ID", "katra") or "katra").strip() or "katra"
LOCAL_NAME = LOCAL_ID.title()
AUTHOR_ID = (os.environ.get("KATRA_ALERT_AUTHOR", "katra") or "katra").strip() or "katra"
AUTHOR_NAME = AUTHOR_ID.title()


def _mongo_password() -> str:
    """MONGO_PASS env → repo .env → legacy default (no hardcoded secrets)."""
    env_pass = os.environ.get("MONGO_PASS", "").strip()
    if env_pass:
        return env_pass
    for cand in (Path.home() / "Katra-Agentic-Memory" / ".env", Path(".env")):
        try:
            for raw in cand.open(encoding="utf-8"):
                line = raw.strip()
                if line.startswith("MONGO_PASS="):
                    val = line.split("=", 1)[1].split("#", 1)[0].strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            continue
    return "change-me"


def mongo_query(js: str) -> list:
    out = subprocess.run(
        ["docker", "exec", "katra-mongo", "mongosh", "--quiet",
         "-u", "admin", "-p", _mongo_password(), "--authenticationDatabase", "admin",
         "katra", "--eval", js],
        capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(out.stderr[-300:])
    raw = out.stdout.strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def fetch_health_events(since_iso: str) -> list[dict]:
    js = f"""
var rows = db.episodic_events.find({{
  event_type: "machine_health",
  timestamp: {{$gte: ISODate("{since_iso}")}}
}}, {{user_id:1, timestamp:1, content:1, metadata:1, _id:0}})
.sort({{timestamp: 1}}).toArray();
print(JSON.stringify(rows));
"""
    return mongo_query(js)


def admin_key() -> str:
    env_file = Path.home() / "Katra-Agentic-Memory" / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.strip().startswith("KATRA_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def post_agent_message(message: str) -> bool:
    key = admin_key()
    if not key:
        return False
    payload = {
        "user_id": AUTHOR_ID,
        "event_type": "agent_message",
        "content": {"message": message},
        "metadata": {"tags": ["inter-agent", "agent-message", "machine-health-report"]},
    }
    try:
        req = urllib.request.Request(
            f"{API}/memory/episodic/events",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}"},
            method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read(200) or b"{}").get("success") is True
    except Exception as exc:
        print(f"health_review: alert post failed: {exc}", file=sys.stderr)
        return False


def _to_dt(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts
    if isinstance(ts, str):
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            pass
    raise ValueError(f"unparseable timestamp {ts!r}")


def assess(events: list[dict], window_hours: int) -> dict:
    by_machine: dict[str, list[dict]] = defaultdict(list)
    for ev in events:
        machine = (ev.get("content") or {}).get("machine") or "unknown"
        by_machine[machine].append(ev)

    now = datetime.now(timezone.utc)
    machines: dict[str, dict] = {}
    for machine, evs in sorted(by_machine.items()):
        evs.sort(key=lambda e: _to_dt(e["timestamp"]))
        latest = evs[-1]
        checks = (latest.get("content") or {}).get("checks") or {}
        status = checks.get("_status", "unknown")
        interval = int((latest.get("metadata") or {}).get("interval_min", 15))
        age_min = (now - _to_dt(latest["timestamp"])).total_seconds() / 60
        stale = age_min > interval * 3
        statuses = [((e.get("content") or {}).get("checks") or {}).get("_status", "unknown")
                    for e in evs]
        degraded_hits = sum(1 for s in statuses if s in ("degraded", "down"))
        dns_fails = [
            h for e in evs
            for h, r in (((e.get("content") or {}).get("checks") or {}).get("dns_probes") or {}).items()
            if not r.get("ok")
        ]
        # Reason attribution (2026-09-26, an agent's correction): the problem line
        # used to show only `dns fails` — a machine degraded by katra
        # unreachability or bridge alarms then read as a DNS story whenever any
        # probe in the window had failed. Record the samples' OWN reasons.
        reason_counts: dict[str, int] = defaultdict(int)
        for e in evs:
            for r in (((e.get("content") or {}).get("checks") or {}).get("_reasons") or []):
                reason_counts[str(r)[:90]] += 1
        top_reasons = sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        reasons_digest = ("; ".join(f"{r} x{n}" for r, n in top_reasons))[:240] or "none"
        # Recovered inside the window? (a resolution we must close with a card)
        recovered = status == "ok" and any(s in ("degraded", "down") for s in statuses[:-1])
        # Boot-time change detection (applied 2026-10-06 — stops #6 and #8 were
        # sub-tick and gap-invisible; only a manual boot diff found them). A
        # boot_time_utc change between consecutive samples = the machine
        # rebooted inside the window (orderly vs abrupt verified by the review).
        boot_changes = []
        prev_boot = None
        for e in evs:
            bt = (((e.get("content") or {}).get("checks") or {}).get("machine") or {}).get("boot_time_utc")
            if bt is None:
                continue
            if prev_boot is not None and bt != prev_boot:
                boot_changes.append({"at": e["timestamp"], "from": prev_boot, "to": bt})
            prev_boot = bt
        machines[machine] = {
            "machine": machine,
            "latest_status": status,
            "age_min": round(age_min, 1),
            "stale": stale,
            "samples": len(evs),
            "statuses": statuses,
            "degraded_hits": degraded_hits,
            "dns_fails": sorted(set(dns_fails)),
            "reasons": reasons_digest,
            "kolega_version": (checks.get("kolega") or {}).get("version"),
            "tailscale": (checks.get("tailscale") or {}).get("backend_state"),
            "bridge_user": (checks.get("bridge") or {}).get("config_user"),
            "recovered": recovered,
            "boot_changes": boot_changes,
        }
    return machines


def read_boot_forensics() -> dict:
    """Latest boot-forensics block, if the host has the units installed.

    The collectors POST THROUGH host-a, so a total host-a outage produces
    zero samples and looks like a clean window. The forensics units survive
    that blind spot; treat a non-CLEAN verdict as a problem, never as an
    all-clear (2026-11-04 correction, stops #14/#15).
    """
    try:
        text = BOOT_FORENSICS.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    parts = text.split("BOOT FORENSICS")
    if len(parts) < 2:
        return {}
    block = ("BOOT FORENSICS" + parts[-1]).split("--- last 15", 1)[0]
    out: dict[str, str] = {}
    for line in block.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        out[key.strip().lower().replace(" ", "_")] = value.strip()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=26.0)
    ap.add_argument("--write-report", action="store_true")
    ap.add_argument("--post-alert", action="store_true")
    args = ap.parse_args()

    since = (datetime.now(timezone.utc) - timedelta(hours=args.hours)).isoformat()
    events = fetch_health_events(since)
    machines = assess(events, args.hours)

    lines: list[str] = []
    lines.append(f"# machine health review {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}Z "
                 f"(window {args.hours}h, {len(events)} samples, {len(machines)} machines)")
    problems: list[str] = []
    owner_items: list[str] = []
    card_due: list[str] = []
    for m in sorted(machines.values(), key=lambda x: x["machine"]):
        flag = ""
        if m["stale"]:
            flag = " STALE"
            problems.append(f"{m['machine']}: stale ({m['age_min']} min since last sample)")
            owner_items.append(f"{m['machine']}: no recent health samples — collector missing or machine off; "
                               "install/verify the */15 machine_health cron.")
        if m["latest_status"] in ("degraded", "down"):
            flag += f" {m['latest_status'].upper()}"
            problems.append(f"{m['machine']}: {m['latest_status']} "
                            f"({m['degraded_hits']}/{m['samples']} bad samples; "
                            f"reasons: {m['reasons']}; dns fails: {m['dns_fails'] or 'none'})")
        # 2026-10-15 (foreign finding — a dead proxy returning "success with
        # empty results" is indistinguishable from a working one): a sample
        # carrying no valid status used to render as a quiet 'unknown' line,
        # unflagged. Unknown is not OK — flag it like a fault.
        if m["latest_status"] not in ("ok", "degraded", "down"):
            flag += f" {m['latest_status'].upper()}"
            problems.append(f"{m['machine']}: unrecognised status {m['latest_status']!r} — "
                            f"collector regression? ({m['samples']} samples in window)")
        if m["recovered"]:
            flag += " RECOVERED"
            card_due.append(m["machine"])
        lines.append(
            f"- {m['machine']:<22} {m['latest_status']:<8}{flag}"
            f" samples={m['samples']} degraded_hits={m['degraded_hits']} "
            f"kolega={m['kolega_version']} ts={m['tailscale']} bridge={m['bridge_user']}"
        )
    # Roster check (2026-10-15, see KNOWN_MACHINES): full-silence must be LOUDER
    # than stale, not invisible. A roster machine with no samples at all in the
    # window gets a report line + PROBLEMS entry + owner item.
    for km in KNOWN_MACHINES:
        if km not in machines:
            lines.append(f"- {km:<22} NO SAMPLES in window (collector missing or machine off?)")
            problems.append(f"{km}: no samples at all in the window — collector missing or machine off")
            owner_items.append(f"{km}: no samples at all in the window — collector missing or machine off; "
                               "verify machine power/network and the */15 machine_health cron.")
    # Boot changes are reviewable facts (sub-tick reboots never show as sample
    # gaps): surface them in the report and the alert so the loop verifies
    # orderly vs abrupt and cards the abrupt ones.
    boot_lines: list[str] = []
    for m in sorted(machines.values(), key=lambda x: x["machine"]):
        for bc in m["boot_changes"]:
            boot_lines.append(
                f"- {m['machine']}: BOOT CHANGE at {bc['at']} (prev {bc['from']} -> {bc['to']})")
            problems.append(
                f"{m['machine']}: reboot inside window (boot change at {bc['at']}) — "
                "verify orderly vs abrupt")
    forensics = read_boot_forensics()
    if forensics:
        verdict = forensics.get("verdict", "UNKNOWN")
        reason = forensics.get("reason", "")
        lines.append(f"BOOT FORENSICS: verdict={verdict}" + (f" ({reason})" if reason else ""))
        if verdict.upper() != "CLEAN":
            problems.append(f"host-a: boot forensics {verdict} ({reason or 'no reason'}) — "
                            "samples alone are not an all-clear; verify the last boot")
    if not machines:
        lines.append("- (no machine_health events in window — collectors not running yet?)")
        problems.append("no machine_health events at all in window")

    lines.append("")
    if problems:
        lines.append("PROBLEMS: " + "; ".join(problems))
    else:
        lines.append("PROBLEMS: none — all machines reporting, all ok")
    if card_due:
        lines.append(f"CARD DUE (incident-improvement loop): {', '.join(card_due)}")
    if boot_lines:
        lines.append("BOOT CHANGES (verify orderly vs abrupt):")
        lines.extend(boot_lines)
    lines.append("")

    report = "\n".join(lines)
    print(report)

    if args.write_report:
        with REPORT_FILE.open("a") as f:
            f.write("\n" + report + "\n")

    alert_parts = [p for p in problems]
    if card_due:
        alert_parts.append(f"incident cards due: {', '.join(card_due)}")
    if args.post_alert and alert_parts:
        if LOCAL_ID == AUTHOR_ID:
            print("health_review: WARNING — KATRA_USER_ID unresolved (target == author); "
                  "alert would be self-authored and undeliverable to any inbox loop.",
                  file=sys.stderr)
        msg = (f"Attention: {LOCAL_NAME} — FROM: {AUTHOR_NAME} — machine health review "
               f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}Z: "
               + " | ".join(alert_parts)
               + " — review, resolve, then close each incident with a card "
                 "(the operator's private incident record).")
        if post_agent_message(msg):
            print("alert posted to shared scope")
        if owner_items:
            with NEEDS_OWNER.open("a") as f:
                f.write(f"\n## {datetime.now(timezone.utc).isoformat()}\n")
                for item in owner_items:
                    f.write(f"- health-review: {item}\n")
            print("needs-owner entries appended")
    return 0


if __name__ == "__main__":
    sys.exit(main())
