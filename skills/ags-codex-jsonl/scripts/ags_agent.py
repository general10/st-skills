"""Small AGS sandbox agent. The SDK is used only by the local scheduler."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import afs_sessions as core
import afs_slots as slots

POOL_ENV = "CODEX_PERSONAL_KEY"
REQUEST = ".request"
RESPONSE = ".response"
RESULT = ".result"
MAX_INPUT_BLOCK = 512 * 1024
QUEUE_WAVES = 2
INBOX_SUFFIX = "-inputs"
READY = "ready"
POLL_INTERVAL = 0.25
DEPENDENCIES = ("bash", "python3", "curl", "tar", "gzip", "install")
WEEKLY_QUOTA = "weekly_quota"
WEEKLY_MINUTES = 7 * 24 * 60
QUOTA_SAMPLE_INTERVAL = 5 * 60
QUOTA_TIMEOUT = 12
QUOTA_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_QUOTA_BUCKET = "codex"


def reply(folder, token, record):
    body = json.dumps(record, ensure_ascii=False).encode()
    payload = hashlib.sha256(body).hexdigest().encode() + b"\n" + body
    temp = folder / (token + ".writing")
    temp.write_bytes(payload)
    temp.replace(folder / (token + RESPONSE))


def inbox(job):
    return f"ags-{job}{INBOX_SUFFIX}"


def read_input(folder, job, ref):
    """Only an authorized ticket can turn otherwise inert blocks into a row."""
    token = ref["token"]
    if not re.fullmatch("[a-f0-9]{32}", token) or not re.fullmatch("[a-f0-9]{1,32}", job):
        raise ValueError("Invalid input handle")
    root = folder.parent / inbox(job)
    compressed = b"".join((root / f"{token}.{n}").read_bytes() for n in range(ref["blocks"]))
    if hashlib.sha256(compressed).hexdigest() != ref["sha256"]:
        raise ValueError("Bad input digest")
    return gzip.decompress(compressed)


class SessionQueue:
    """One epoch per successful INIT. Never start queued work on a draining lease."""

    def __init__(self, folder, runtime, epoch, limit, stack):
        self.folder, self.runtime, self.epoch = folder, runtime, epoch
        self.lock = threading.Lock()
        self.paused = False
        self.strikes = 0
        self.pool = stack.enter_context(ThreadPoolExecutor(max_workers=limit))

    def respond(self, token, request):
        n = request["number"]
        with self.lock:
            if self.paused or request["epoch"] != self.epoch:
                reply(self.folder, token, {"number": n, "deferred": True})
                return
        try:
            raw = read_input(self.folder, self.runtime["job"], request["input"])
        except (OSError, EOFError, KeyError, ValueError, zlib.error):
            reply(self.folder, token, {"number": n, core.INPUT_REJECTED: True})
            return
        with self.lock:
            if self.paused:
                reply(self.folder, token, {"number": n, "deferred": True})
                return
        response = slots.answer_row(self.runtime, n, raw)
        result = response.get("result")
        with self.lock:
            if result is None:
                self.paused = True
            else:
                reason, self.strikes = core.account_failure(result, self.strikes)
                response["pause_reason"] = reason
                if reason:
                    self.paused = True
        if result and result["ok"]:
            # Only this small receipt is on the coordinator's dispatch path.
            # The full immutable response is collected independently by token.
            response["epoch"] = self.epoch
            reply(self.folder, token + RESULT, response)
            timing = {k: result[k] for k in ("thread_id", "started", "finished", "sent", "model",
                                             "response_model", core.TOKEN_USAGE) if k in result}
            response = {"number": n, "stored": True, "epoch": self.epoch, "timing": timing}
        reply(self.folder, token, response)


def preflight(task):
    if task.get("isolated_user") and pwd.getpwuid(os.geteuid()).pw_name != task["isolated_user"]:
        raise PermissionError("Sandbox user isolation unavailable")
    with socket.socket() as check:
        check.bind(("127.0.0.1", task["port"]))


def weekly_windows(response):
    buckets = response.get("rateLimitsByLimitId")
    fallback = response.get("rateLimits")
    if not isinstance(buckets, dict) or not buckets:
        buckets = {fallback.get("limitId") or DEFAULT_QUOTA_BUCKET: fallback} if isinstance(fallback, dict) else {}
    windows = {}
    for bucket, rates in buckets.items():
        if not isinstance(bucket, str) or not core.MODEL_PATTERN.fullmatch(bucket) or not isinstance(rates, dict):
            continue
        for name in ("primary", "secondary"):
            window = rates.get(name)
            if not isinstance(window, dict) or window.get("windowDurationMins") != WEEKLY_MINUTES:
                continue
            used, resets = window.get("usedPercent"), window.get("resetsAt")
            if type(used) is int and 0 <= used <= 100:
                windows[f"{bucket}:{name}"] = {"used_percent": used, "resets_at": resets if type(resets) is int else None}
    return windows


def provider_weekly_windows(response):
    def convert(rates):
        result = {}
        if isinstance(rates, dict):
            for name in ("primary", "secondary"):
                window = rates.get(f"{name}_window")
                if isinstance(window, dict) and window.get("limit_window_seconds") == WEEKLY_MINUTES * 60:
                    result[name] = {
                        "windowDurationMins": WEEKLY_MINUTES,
                        "usedPercent": window.get("used_percent"),
                        "resetsAt": window.get("reset_at"),
                    }
        return result

    buckets = {DEFAULT_QUOTA_BUCKET: convert(response.get("rate_limit"))}
    for rate in response.get("additional_rate_limits") or ():
        if isinstance(rate, dict):
            bucket = rate.get("limit_id") or rate.get("metered_feature")
            if isinstance(bucket, str) and bucket not in buckets:
                buckets[bucket] = convert(rate.get("rate_limit"))
    return weekly_windows({"rateLimitsByLimitId": buckets})


def coordinated_weekly_quota(runtime, home, config):
    # The app-server account API requires a native login. Coordinated mode uses
    # the managed token helper instead, with the same bound proxy as inference.
    proxy = runtime["env"].get("ALL_PROXY", "")
    account = config.get("upstream_id", "")
    if not core.BOUND_PROXY_PATTERN.fullmatch(proxy) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", account):
        raise ValueError("Missing managed quota identity")
    token = subprocess.check_output(
        [str(home / ".local/bin" / core.MANAGED_BINARY), "auth-token"],
        cwd=home, env=runtime["env"], stderr=subprocess.DEVNULL, timeout=5, text=True,
    ).strip()
    if not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,16384}={0,2}", token):
        raise ValueError("Invalid managed quota authorization")
    auth = f'header = "Authorization: Bearer {token}"\nheader = "ChatGPT-Account-Id: {account}"\n'
    result = subprocess.run(
        ["curl", "--disable", "--config", "-", "--fail", "--silent", "--max-time", str(QUOTA_TIMEOUT),
         "--max-filesize", "1048576", "--proto", "=https", "--proxy", proxy, QUOTA_USAGE_URL],
        input=auth, capture_output=True, text=True, check=True,
        cwd=home, env=runtime["env"], timeout=QUOTA_TIMEOUT + 2,
    )
    response = json.loads(result.stdout)
    if response.get("account_id") not in (None, account):
        raise ValueError("Unexpected quota account")
    return provider_weekly_windows(response)


def app_server_weekly_quota(runtime, home):
    cmd = [runtime["cli"], "app-server", "--listen", "stdio://", "-c", "analytics.enabled=false"]
    with subprocess.Popen(
        cmd, cwd=home, env=runtime["env"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        def terminate():
            with suppress(OSError):
                proc.kill()

        timer = threading.Timer(QUOTA_TIMEOUT, terminate)
        timer.start()
        try:
            core.initialize_rpc(proc)
            response = core.rpc(proc, "account/rateLimits/read", {"excludeResetCreditDetails": True}, 2)
            return weekly_windows(response)
        finally:
            timer.cancel()
            terminate()


def read_weekly_quota(runtime):
    """Read account usage through the slot's existing CLI login and bound proxy."""
    status = "unavailable"
    windows = {}
    try:
        home = Path(runtime["env"]["HOME"])
        config_file = home / ".local/state" / core.MANAGED_BINARY / "config.json"
        config = json.loads(config_file.read_bytes()) if config_file.is_file() else {}
        if config.get("auth_mode") == "coordinated" and not config.get("gateway"):
            windows = coordinated_weekly_quota(runtime, home, config)
        else:
            windows = app_server_weekly_quota(runtime, home)
        status = "measured" if windows else "no_weekly_window"
    except (AttributeError, KeyError, ValueError, TypeError, EOFError, OSError, subprocess.SubprocessError):
        # Usage data is optional; errors cannot prevent dispatch or release.
        pass
    return {"status": status, "observed_at": time.time(), "windows": windows}


def weekly_delta(before, after):
    def compare(first, last):
        if first is None or last is None or first["resets_at"] is None or last["resets_at"] is None:
            return "unavailable", None
        if first["resets_at"] != last["resets_at"] or last["used_percent"] < first["used_percent"]:
            return "window_changed", None
        return "measured", last["used_percent"] - first["used_percent"]

    starts, ends = before["windows"], after["windows"]
    deltas = {}
    for bucket in sorted(starts.keys() | ends.keys()):
        first, last = starts.get(bucket), ends.get(bucket)
        status, used = compare(first, last)
        deltas[bucket] = {
            "status": status,
            "start": first,
            "end": last,
            "used_percentage_points": used,
        }
    return deltas


@contextmanager
def track_weekly_quota(folder, runtime, audit):
    before = read_weekly_quota(runtime)
    quota = audit[WEEKLY_QUOTA] = {"before": before, "samples": []}
    previous = before
    stop = threading.Event()

    def publish():
        with suppress(OSError):
            reply(folder, WEEKLY_QUOTA, {"account_tag": audit.get("account_tag"), **quota})

    def sample():
        nonlocal previous
        target = time.monotonic() + QUOTA_SAMPLE_INTERVAL
        while not stop.wait(max(0, target - time.monotonic())):
            current = read_weekly_quota(runtime)
            quota["samples"].append({"snapshot": current, "deltas": weekly_delta(previous, current)})
            publish()
            previous = current
            target += QUOTA_SAMPLE_INTERVAL

    publish()
    poller = threading.Thread(target=sample, daemon=True)
    poller.start()
    try:
        yield
    finally:
        stop.set()
        poller.join()
        quota["after"] = read_weekly_quota(runtime)
        quota["last_interval"] = weekly_delta(previous, quota["after"])
        quota["deltas"] = weekly_delta(before, quota["after"])
        publish()


def serve(folder, personal_key, expires):
    if not all(shutil.which(tool) for tool in DEPENDENCIES):
        reply(folder, READY, {"error": "missing_dependencies"})
        return
    reply(folder, READY, {"ready": True})
    runtime = None
    audit = {}
    with ExitStack() as owned:
        while time.time() < expires:
            # Do not let a slow, older ticket starve behind a steady flow of arrivals.
            source = min(folder.glob("*" + REQUEST), key=lambda path: path.stat().st_mtime_ns, default=None)
            if source is None:
                time.sleep(POLL_INTERVAL)
                continue
            token = source.stem
            initializing = False
            try:
                expected, raw = source.read_bytes().split(b"\n", 1)
                if hashlib.sha256(raw).hexdigest().encode() != expected:
                    raise ValueError("Request digest mismatch")
                message = json.loads(raw)
                source.unlink()
                del raw
                action = message["op"]
                if action == slots.INIT and runtime is None:
                    initializing = True
                    audit = {core.SETUP_UNBOUND: True}
                    task = {**message["config"], "api_key": personal_key, "slot": message["slot"]}
                    task[core.COORDINATED_SETUP_RETRY] = True
                    preflight(task)
                    audit.clear()
                    runtime = owned.enter_context(core.device(task, audit))
                    owned.enter_context(track_weekly_quota(folder, runtime, audit))
                    queue = SessionQueue(folder, runtime, token, core.session_limit(task), owned)
                    reply(folder, token, {"ready": True, "audit": audit})
                elif action == slots.ROW and runtime is not None:
                    queue.pool.submit(queue.respond, token, message)
                elif action == slots.CLOSE and runtime is not None:
                    # The local owner has checked the binding. device() checks
                    # it again at exit. Workers drain before credentials go away.
                    audit["abnormal"] = message["abnormal"]
                    owned.close()
                    runtime = None
                    reply(folder, token, {"audit": audit})
                else:
                    raise ValueError("Unexpected request")
            except Exception as exc:  # noqa: BLE001 - redact untrusted installer and CLI errors at the sandbox boundary
                if initializing:
                    # Close the private HOME and any acquired device before
                    # acknowledging failure. Keep the agent for a fresh INIT.
                    owned.close()
                    runtime = None
                reply(folder, token, {"audit": audit, "error": type(exc).__name__})
                if runtime is None and not (audit.get(core.SETUP_UNBOUND) or audit.get("released")):
                    return


if __name__ == "__main__":
    os.umask(0o077)
    serve(Path(__file__).resolve().parent, os.environ.pop(POOL_ENV), float(sys.argv[1]))
