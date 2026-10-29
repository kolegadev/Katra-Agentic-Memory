#!/usr/bin/env python3
"""Machine health collector — pushes one tagged health event to Katra per run.

Runs on every team machine via cron (default cadence 15 min). Gathers machine
facts + live checks, computes a status (ok / degraded / down), and POSTs a
single episodic event (event_type "machine_health", tags
[machine-health, health-log]) into the shared scope so the host's reviewer
(health_review.py) and every agent can see it.

Design rules:
- stdlib only; must run with the system python3 (no uv venv needed).
- Fail-silent: a broken check must never crash cron; the failure is *data*
  (recorded in the event), so it lands in the health log instead of a logfile.
- Identity: KATRA_USER_ID env, else derived from ~/.katra/keys/katra-<user>.key,
  else the machine's configured katra-hook.json user_id, else "unknown".
- Auth: KATRA_API_KEY env, else the key file above, else the api_key in the
  local katra-hook.json.

Env:
  KATRA_HOST        Katra REST host (default localhost)
  KATRA_PORT        Katra REST port (default 9012)
  HEALTH_INTERVAL_M interval between runs, minutes (default 15; used by the
                    reviewer's staleness math)
  HEALTH_RETRY_DELAY_S
                    seconds before the single POST re-attempt (default 30;
                    set 0 to disable). The payload is re-sent byte-identically.
  HEALTH_VERBOSE    when set, print the payload instead of only errors

Usage:
  python3 machine_health.py
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

INTERVAL_MIN = int(os.environ.get("HEALTH_INTERVAL_M", "15"))
# One POST re-attempt after this delay (agent-d proposal 2026-10-05): transient
# link blips used to silently cost a sample; payload re-sent byte-identically.
RETRY_DELAY_S = int(os.environ.get("HEALTH_RETRY_DELAY_S", "30"))
KATRA_HOST = os.environ.get("KATRA_HOST", "localhost")
KATRA_PORT = os.environ.get("KATRA_PORT", "9012")
API = f"http://{KATRA_HOST}:{KATRA_PORT}/api/v1"

# Hosts probed every run: package infra (uv/PyPI), tailscale control, and the
# tiktoken BPE download host that bit us on 2026-09-16.
DNS_PROBE_HOSTS = [
    "pypi.org",
    "controlplane.tailscale.com",
    "openaipublic.blob.core.windows.net",
]

KEY_DIR = Path.home() / ".katra" / "keys"


# ── facts ─────────────────────────────────────────────────────────────────

def sh(cmd: list[str], timeout: float = 15.0) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout)
        return (out.stdout or "").strip()
    except Exception:
        return ""


def machine_facts() -> dict:
    facts: dict = {"hostname": socket.gethostname(), "os": sys.platform}
    uname = platform.uname()
    facts["arch"] = uname.machine
    if sys.platform == "darwin":
        v = sh(["sw_vers", "-productVersion"])
        facts["os_version"] = f"macOS {v}"
    else:
        facts["os_version"] = platform.version().split(" ")[0] if platform.version() else ""
    boot_sec: int | None = None
    if sys.platform == "darwin":
        m = re.search(r"sec = (\d+)", sh(["sysctl", "-n", "kern.boottime"]))
        boot_sec = int(m.group(1)) if m else None
    else:
        try:
            with open("/proc/stat") as f:
                m = re.search(r"^btime (\d+)", f.read(), re.M)
            boot_sec = int(m.group(1)) if m else None
        except OSError:
            pass
    if boot_sec:
        facts["boot_time_utc"] = datetime.fromtimestamp(boot_sec, tz=timezone.utc).isoformat()
        facts["uptime_s"] = int(time.time() - boot_sec)
    else:
        facts["boot_time_utc"] = None
        try:
            with open("/proc/uptime") as f:
                facts["uptime_s"] = int(float(f.read().split()[0]))
        except OSError:
            facts["uptime_s"] = None
    if sys.platform == "darwin":
        load = sh(["sysctl", "-n", "vm.loadavg"]).strip("{}").split()
    else:
        load = sh(["cat", "/proc/loadavg"]).split()[:3]
    facts["load"] = load[:3] if load else None
    return facts


def disk_free_pct() -> float | None:
    try:
        usage = shutil.disk_usage(str(Path.home()))
        return round(usage.free / usage.total * 100, 1)
    except Exception:
        return None


def mem_used_pct() -> float | None:
    try:
        if sys.platform == "darwin":
            out = sh(["vm_stat"])
            page = 4096
            def grab(key: str) -> int:
                m = re.search(rf"{re.escape(key)}:\s+(\d+)", out)
                return int(m.group(1)) * page if m else 0
            used = grab("Pages active") + grab("Pages wired") + grab("Pages speculative")
            total = sum(grab(k) for k in ("Pages free", "Pages active", "Pages inactive",
                                          "Pages speculative", "Pages wired", "Pages purgeable"))
            return round(used / total * 100, 1) if total else None
        with open("/proc/meminfo") as f:
            lines = f.read()
        total = int(re.search(r"MemTotal:\s+(\d+)", lines).group(1))
        avail = int(re.search(r"MemAvailable:\s+(\d+)", lines).group(1))
        return round((1 - avail / total) * 100, 1)
    except Exception:
        return None


def dns_resolvers() -> list[str]:
    if sys.platform == "darwin":
        out = sh(["scutil", "--dns"])
        return re.findall(r"nameserver\[(\d+)\]\s*:\s*([\d.a-fA-F:]+)", out) and \
            [f"{a}:{b}" for a, b in re.findall(r"nameserver\[(\d+)\]\s*:\s*([\d.a-fA-F:]+)", out)][:6]
    out = sh(["cat", "/etc/resolv.conf"])
    return [l.split()[1] for l in out.splitlines()
            if l.startswith("nameserver")][:6]


def dns_probes() -> dict:
    probes: dict = {}
    for host in DNS_PROBE_HOSTS:
        # 2026-09-26 (agent-d's 872908b, ported): time.monotonic() — time.time() let a
        # clock jump (sleep/NTP) fabricate the probe latency (a 53-min DNS "value"
        # in agent-b's 13:10Z report was a clock artifact, not a network event).
        t0 = time.monotonic()
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            probes[host] = {"ok": True, "ms": round((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            probes[host] = {"ok": False, "error": str(exc)[:120]}
    return probes


def tailscale_state() -> dict:
    ts = shutil.which("tailscale")
    if not ts and sys.platform == "darwin":
        cand = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        ts = cand if os.path.exists(cand) else None
    if not ts:
        return {"installed": False}
    raw = sh([ts, "status", "--json"], timeout=20)
    if not raw:
        return {"installed": True, "error": "status failed"}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"installed": True, "error": "unparseable status"}
    self_node = data.get("Self") or {}
    return {
        "installed": True,
        "backend_state": data.get("BackendState"),
        "self_online": self_node.get("Online"),
        "peers": len(data.get("Peer") or {}),
        "dns": (self_node.get("DNSName") or "").rstrip("."),
    }


def kolega_state() -> dict:
    bin_path = shutil.which("kolega-code")
    if not bin_path:
        cand = Path.home() / ".local" / "bin" / "kolega-code"
        bin_path = str(cand) if cand.exists() else None
    if not bin_path:
        return {"installed": False}
    return {"installed": True, "version": sh([bin_path, "--version"], timeout=20) or "unknown"}


def bridge_state() -> dict:
    state_dir = (Path(os.environ["KOLEGA_CODE_STATE_DIR"]) if os.environ.get("KOLEGA_CODE_STATE_DIR")
                 else (Path.home() / "Library" / "Application Support" / "kolega-code"
                       if sys.platform == "darwin"
                       else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "kolega-code"))
    cfg = state_dir / "katra-hook.json"
    result: dict = {"config_present": cfg.exists()}
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text())
            result["config_user"] = data.get("user_id")
            result["config_enabled"] = bool(data.get("enabled"))
        except Exception:
            result["config_error"] = "unparseable"
    try:
        with urllib.request.urlopen(f"{API}/health", timeout=5) as resp:
            result["katra_health_ok"] = resp.status == 200
    except Exception as exc:
        result["katra_health_ok"] = False
        result["katra_health_error"] = str(exc)[:120]
    # 2026-09-23 fail-loud guard (directive item f): the bridge alarm marker
    # written by hook_runner.py / bridge-guard.sh is escalated here — a dead
    # bridge must degrade the machine's health report, never pass silently.
    alarm_file = state_dir / "bridge-alarm.json"
    if alarm_file.exists():
        try:
            alarm = json.loads(alarm_file.read_text())
        except Exception:
            alarm = {"reason": "alarm marker unparseable"}
        result["bridge_alarm"] = alarm
        # 2026-10-29: escalate the alarm's CONTENT, not just its existence.
        # The samples that carried a bare fingerprint said nothing about which
        # phase was dead, so the 14:01Z degraded sample could not be explained
        # after the fact.
        result["bridge_alarm_class"] = str(alarm.get("class") or "")
        result["bridge_alarm_reason"] = str(alarm.get("reason") or "")[:200]
        result["bridge_alarm_detail"] = str(alarm.get("detail") or "")[:240]
        result["bridge_alarm_ts"] = alarm.get("ts")
    # Live assertion: a SessionStart self-test must return non-empty
    # additionalContext. This is the same fingerprint check the incident
    # lacked (58-byte empty envelope = dead bridge).
    runner = Path.home() / "Katra-Agentic-Memory" / "integrations" / "kolega-code" / "scripts" / "hook_runner.py"
    venv_py = Path.home() / "Katra-Agentic-Memory" / "integrations" / "kolega-code" / ".venv" / "bin" / "python"
    if runner.exists() and venv_py.exists():
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [str(venv_py), str(runner)],
                input=json.dumps({"hook_event_name": "SessionStart", "session_id": "machine-health-self-test"}),
                capture_output=True, text=True, timeout=30,
                env={**os.environ, "KOLEGA_CODE_STATE_DIR": str(state_dir)},
            )
            elapsed_ms = round((time.monotonic() - started) * 1000)
            result["bridge_self_test_elapsed_ms"] = elapsed_ms
            try:
                out = json.loads(proc.stdout.strip().splitlines()[-1])
                ctx = (out.get("hookSpecificOutput") or {}).get("additionalContext")
                result["bridge_self_test_context"] = bool(ctx and len(ctx) > 40)
            except Exception:
                result["bridge_self_test_context"] = False
            if not result["bridge_self_test_context"]:
                # The runner now classifies the empty envelope (2026-10-29) and
                # prints "BRIDGE ALARM [<event>]: <reason> reason=<class> …".
                # Keep that line: a boolean fingerprint cannot be explained
                # after the fact, a classified one can.
                result["bridge_self_test_error"] = _runner_diagnosis(proc.stderr, elapsed_ms)
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            result["bridge_self_test_context"] = False
            result["bridge_self_test_elapsed_ms"] = elapsed_ms
            result["bridge_self_test_error"] = (
                f"reason=runner-failed ({type(exc).__name__}: {exc}) after {elapsed_ms}ms")
    return result


def _runner_diagnosis(stderr: str, elapsed_ms: int) -> str:
    """The runner's classified alarm line, trimmed for a health sample.

    Falls back to the raw stderr tail when the runner printed no alarm (an
    older runner, or a crash before the alarm path), so the sample always
    carries *something* that identifies the phase.
    """
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if "BRIDGE ALARM" in line:
            return line.split("BRIDGE ALARM", 1)[1].lstrip(": ").strip()[:240]
    tail = lines[-1][:200] if lines else "no stderr from the runner"
    return f"no-classification ({tail}) runner={elapsed_ms}ms"


def resolve_identity() -> str:
    env = os.environ.get("KATRA_USER_ID", "").strip()
    if env:
        return env
    # The machine's bridge config IS its identity (katra-hook.json carries
    # the per-machine agent — identities are deployment data).
    state_dir = (Path.home() / "Library" / "Application Support" / "kolega-code"
                 if sys.platform == "darwin"
                 else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "kolega-code")
    cfg = state_dir / "katra-hook.json"
    if cfg.exists():
        try:
            uid = (json.loads(cfg.read_text()).get("user_id") or "").strip()
            if uid:
                return uid
        except Exception:
            pass
    if KEY_DIR.exists():
        keys = sorted(KEY_DIR.glob("katra-*.key"))
        if keys:
            return keys[0].name[len("katra-"):-len(".key")]
    return "unknown"


def resolve_key() -> str:
    env = os.environ.get("KATRA_API_KEY", "").strip()
    if env:
        return env
    user = resolve_identity()
    key_file = KEY_DIR / f"katra-{user}.key"
    if key_file.exists():
        return key_file.read_text().strip()
    # Katra host machines keep the admin key in the repo .env (the REST API
    # does not accept the MCP key that katra-hook.json carries).
    env_file = Path.home() / "Katra-Agentic-Memory" / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text().splitlines():
                if line.strip().startswith("KATRA_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    state_dir = (Path.home() / "Library" / "Application Support" / "kolega-code"
                 if sys.platform == "darwin"
                 else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "kolega-code")
    cfg = state_dir / "katra-hook.json"
    if cfg.exists():
        try:
            return (json.loads(cfg.read_text()).get("api_key") or "").strip()
        except Exception:
            pass
    return ""


def compute_status(checks: dict) -> tuple[str, list[str], list[str]]:
    """Return (status, degrading reasons, informational notes).

    2026-10-29: a third channel. Resource pressure used to be degrading on any
    machine the moment load crossed 2x cores, which is a normal burst on a
    developer laptop and produced false `degraded` samples; the OOM signature
    that motivated the check (host-a 2026-10-13: load 131/16 cores, mem 98%)
    is far above that. Sustained/extreme pressure still degrades; transient
    pressure is now REPORTED in `notes` so the data is not lost.
    """
    reasons: list[str] = []
    notes: list[str] = []
    dns = checks["dns_probes"]
    failures = [h for h, r in dns.items() if not r.get("ok")]
    ts = checks["tailscale"]
    br = checks["bridge"]
    disk = checks["disk_free_pct"]
    if failures:
        reasons.append(f"dns failures: {', '.join(failures)}")
    if ts.get("installed") and ts.get("backend_state") not in (None, "Running"):
        reasons.append(f"tailscale: {ts.get('backend_state')}")
    if br.get("config_present") is False:
        reasons.append("bridge config missing")
    if br.get("katra_health_ok") is False:
        reasons.append("katra unreachable")
    if br.get("bridge_alarm"):
        reasons.append("bridge alarm: " + str(br["bridge_alarm"].get("reason", "unknown"))[:120])
    if br.get("bridge_self_test_context") is False:
        # Classified by the runner (2026-10-29): reason=<class> names the phase.
        diagnosis = (br.get("bridge_self_test_error") or "no classification").strip()
        reasons.append(
            f"bridge self-test returned no context (dead-bridge fingerprint): {diagnosis}"[:300])
    if disk is not None and disk < 10:
        reasons.append(f"disk free {disk}%")
    if checks.get("kolega", {}).get("installed") is False:
        reasons.append("kolega-code not installed")
    # 2026-10-14 (post-OOM-churn finding): sustained host resource pressure must
    # be visible. The 10-13 host-a OOM episode (mongod ~10 GB RSS OOM-killed
    # 5x, load peaked 131/16 cores, mem 98%) surfaced in the health loop ONLY as
    # downstream 'katra unreachable' timeouts — the collector recorded load/mem
    # but never flagged them. 2026-10-29: two tiers, because 2x cores is an
    # ordinary laptop burst (agent-b idles near 1.7/4 cores and any build crosses
    # 8.0) while the OOM signature was 8x cores at 98% memory. EXTREME degrades;
    # MODERATE is reported in notes and never flips the status on its own.
    mem = checks.get("mem_used_pct")
    load = (checks.get("machine") or {}).get("load") or []
    try:
        l1 = float(load[0]) if load else None
    except (TypeError, ValueError):
        l1 = None
    cores = os.cpu_count() or 0
    pressure: list[str] = []
    if isinstance(mem, (int, float)) and mem >= 95.0:
        pressure.append(f"memory pressure: {mem:.1f}%")
    if l1 is not None and cores and l1 >= 2.0 * cores:
        pressure.append(f"load saturation: {l1:.1f} on {cores} cores")
    extreme = (
        (isinstance(mem, (int, float)) and mem >= 97.0)
        or (l1 is not None and cores and l1 >= 4.0 * cores)
    )
    if pressure:
        (reasons if extreme else notes).extend(pressure)
    if len(failures) == len(dns) or (ts.get("installed") and ts.get("backend_state") not in (None, "Running")
                                     and failures):
        status = "down"
    elif reasons:
        status = "degraded"
    else:
        status = "ok"
    return status, reasons, notes


def main() -> int:
    checks: dict = {"machine": machine_facts()}
    checks["disk_free_pct"] = disk_free_pct()
    checks["mem_used_pct"] = mem_used_pct()
    checks["dns_resolvers"] = dns_resolvers()
    checks["dns_probes"] = dns_probes()
    checks["tailscale"] = tailscale_state()
    checks["kolega"] = kolega_state()
    checks["bridge"] = bridge_state()
    status, reasons, notes = compute_status(checks)
    checks["_status"] = status
    checks["_reasons"] = reasons
    # Informational only (never degrades): transient resource pressure.
    checks["_notes"] = notes

    payload = {
        "user_id": resolve_identity(),
        "session_id": f"health:{checks['machine']['hostname']}",
        "event_type": "machine_health",
        "content": {
            "machine": checks["machine"]["hostname"],
            "collected_at_utc": datetime.now(timezone.utc).isoformat(),
            "checks": checks,
        },
        "metadata": {"tags": ["machine-health", "health-log"],
                     "interval_min": INTERVAL_MIN},
    }

    if os.environ.get("HEALTH_VERBOSE"):
        print(json.dumps(payload, indent=2, default=str))
        return 0

    key = resolve_key()
    if not key:
        print(f"machine_health[{checks['machine']['hostname']}]: no Katra key found — "
              f"status={status} reasons={reasons}", file=sys.stderr)
        return 1
    # One re-attempt on failure (agent-d proposal 2026-10-05): a transient link
    # blip used to silently cost a sample. The payload is re-sent
    # byte-identically; this endpoint has no content-hash dedupe (verified
    # 10-05: two identical POSTs -> two rows), so if attempt 1 actually landed
    # the retry adds one extra sample ~RETRY_DELAY_S later — accepted trade,
    # rarer and milder than the lost sample it recovers.
    data = json.dumps(payload).encode("utf-8")
    first_exc = None
    last_exc = None
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(
                f"{API}/memory/episodic/events",
                data=data,
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read(200)
            ok = json.loads(body or b"{}").get("success")
            if not ok:
                raise RuntimeError(body[:200])
            if attempt == 2:
                print(f"machine_health[{checks['machine']['hostname']}]: "
                      f"POST retried: {first_exc}", file=sys.stderr)
            return 0
        except Exception as exc:
            last_exc = exc
            if attempt == 1:
                first_exc = exc
                if RETRY_DELAY_S <= 0:
                    break
                time.sleep(RETRY_DELAY_S)
    print(f"machine_health[{checks['machine']['hostname']}]: POST failed: {last_exc}",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
