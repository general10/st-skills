"""Local JSONL queue for ephemeral AGS sandboxes, using E2B file and command APIs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import threading
import time
import tomllib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import afs_runtime as programs
import afs_sessions as core
import afs_slots as slots
import ags_agent as agent
import ags_pipeline as pipeline

HERE = Path(__file__).resolve().parent
SETTINGS = Path.home() / ".config" / "ags-codex-jsonl"
SDK_KEY = "E2B_API_KEY"
DOMAIN = "E2B_DOMAIN"
TEMPLATE = "AGS_TEMPLATE"
INPUT = "JSONL_PATH"
DEFAULT_TIMEOUT = 86400
DEFAULT_SANDBOXES = 1
DEFAULT_SLOTS_PER_SANDBOX = 5
SLOT_SETTING = "SLOTS"
DEFAULT_MODEL = "gpt-6.3-astra"
REQUIRED = (agent.POOL_ENV, SDK_KEY, DOMAIN, TEMPLATE, INPUT)
NUMERIC = {
    "SANDBOXES": DEFAULT_SANDBOXES,
    "SLOT_MAX_SESSIONS": core.MAX_SESSIONS_PER_ACCOUNT,
    "SLOT_PORT_BASE": slots.DEFAULT_PORT_BASE,
    "ROW_TIMEOUT": 600,
    "SANDBOX_TIMEOUT": DEFAULT_TIMEOUT,
    "MAX_RETRIES": 0,
    "MAX_REPLACEMENTS": core.MAX_SLOT_REPLACEMENTS,
}
OPTIONAL = ("PROXY_MODE", "OUTPUT_DIR", "MODEL", "CODEX_MANAGED_URL")
CONFIG_KEYS = frozenset((*REQUIRED, *NUMERIC, *OPTIONAL, SLOT_SETTING))
SDK_TIMEOUT = 90
MAX_INSTALL_SECONDS = 1800
MAX_INITIALIZATION_RETRIES = 10
PARALLEL_INSTALLERS = 4
FINAL_RELEASE = "final_release"
INITIALIZATION_RETRIES = "initialization_retries"
TIMING = "timing"
QUOTA_USAGE = "weekly_quota_usage"
TimingSource = Literal["coordinator", "local_file_times"]
QuotaStatus = Literal["measured", "unavailable", "reset_crossed", "usage_decreased", "reset_time_changed"]
QuotaBasis = Literal["measured", "estimated", "unavailable"]
SOURCES = ("afs_sessions.py", "afs_runtime.py", "afs_slots.py", "ags_agent.py")
IDS = "sandbox_ids.json"
CREATED_IDS = "created_sandbox_ids.json"
STATUS = "sandbox_status.json"
RECEIPTS = "parts"
NETWORK_USAGE = "network_usage"
NETWORK_SAMPLE_INTERVAL = 30
NETWORK_SAMPLE_TIMEOUT = 8


def atomic(path, data):
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())
    Path(f.name).replace(path)


@dataclass(frozen=True, repr=False)
class Credentials:
    pool: str
    sdk: str


def read_env(raw):
    """Parse literal KEY=VALUE lines. Never source a file or expand shell variables."""
    values = {}
    for number, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in CONFIG_KEYS or key in values:
            raise ValueError(f"Invalid or duplicate configuration entry on line {number}")
        if value.startswith(('"', "'")):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Missing end quote on line {number}")
            value = value[1:-1]
        values[key] = value
    return values


def load_config(path):
    path = path.expanduser().absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError("Select a local, regular configuration file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Select a local, regular configuration file")
        if info.st_size > 65536:
            raise ValueError("Configuration exceeds 64 KiB")
        try:
            raw = stream.read().decode("utf-8-sig")
            is_toml = path.suffix.lower() == ".toml"
            data = tomllib.loads(raw) if is_toml else read_env(raw)
        except (UnicodeError, tomllib.TOMLDecodeError):
            raise ValueError("Invalid configuration. Quote all string values in TOML.") from None
    if set(data) - CONFIG_KEYS:
        raise ValueError("Unrecognized configuration field. Check the supplied template.")
    missing = [k for k in REQUIRED if not isinstance(data.get(k), str) or not data[k].strip()]
    if missing:
        raise ValueError("Missing or empty fields: " + ", ".join(missing))
    for key in (*REQUIRED, *OPTIONAL):
        if key in data:
            if not isinstance(data[key], str) or any(c in data[key] for c in ("\n", "\r", "\x00")):
                raise ValueError(f"Invalid string for {key}")
            data[key] = data[key].strip()
    for key in (agent.POOL_ENV, SDK_KEY):
        if any(c.isspace() for c in data[key]):
            raise ValueError(f"Invalid {key}")
    options = {}
    for key, default in NUMERIC.items():
        number = data.get(key, default)
        if not is_toml and isinstance(number, str) and re.fullmatch(r"[0-9]+", number):
            number = int(number)
        if type(number) is not int:
            raise ValueError(f"{key} must be an integer")
        options[key.lower()] = number
    counts = data.get(SLOT_SETTING, DEFAULT_SLOTS_PER_SANDBOX)
    if not is_toml and isinstance(counts, str):
        try:
            counts = int(counts) if re.fullmatch(r"[0-9]+", counts) else json.loads(counts)
        except ValueError:
            raise ValueError("Invalid SLOTS setting") from None
    if isinstance(counts, list):
        if not counts or len(counts) != options["sandboxes"] or any(type(n) is not int or n < 1 for n in counts):
            raise ValueError("SLOTS must contain one positive integer per sandbox")
    elif type(counts) is not int or counts < 1:
        raise ValueError("SLOTS must be a positive integer or list")
    options["slots"] = counts
    core.session_limit(options)
    mode = data.get("PROXY_MODE", core.DEFAULT_PROXY_MODE)
    if mode not in core.PROXY_MODES:
        raise ValueError("Invalid PROXY_MODE")

    def local(value):
        location = Path(value).expanduser()
        return location if location.is_absolute() else path.parent / location

    settings = argparse.Namespace(
        **options,
        proxy_mode=mode,
        input=local(data[INPUT]),
        output=local(data["OUTPUT_DIR"]) if data.get("OUTPUT_DIR") else None,
        model=data.get("MODEL") or None,
        domain=domain_name(data[DOMAIN]),
        template=data[TEMPLATE],
        platform=platform_url(data.get("CODEX_MANAGED_URL")),
    )
    return settings, Credentials(data[agent.POOL_ENV], data[SDK_KEY])


def domain_name(value):
    if not value:
        raise ValueError("Missing E2B_DOMAIN")
    host = value.strip().removeprefix("https://").rstrip("/").lower()
    if (
        len(host) > 253
        or "." not in host
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split("."))
    ):
        raise ValueError("E2B_DOMAIN must be a DNS name without a path, credentials or port")
    return host


def platform_url(configured=None):
    file = SETTINGS / "platform.url"
    value = configured or (file.read_text().strip() if file.is_file() else "")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("Set CODEX_MANAGED_URL to a trusted HTTPS platform or configure ~/.config/ags-codex-jsonl/platform.url")
    return value.rstrip("/")


def inspect_input(path):
    if not path.is_file() or path.is_symlink() or path.suffix.lower() != ".jsonl":
        raise ValueError("Provide a local JSONL file")
    digest, count = hashlib.sha256(), 0
    with path.open("rb") as f:
        for line, raw in enumerate(f, 1):
            digest.update(raw)
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                raise ValueError(f"Invalid JSON on line {line}") from None
            if not isinstance(row, dict) or not isinstance(row.get("request"), dict):
                raise TypeError(f"Missing request object on line {line}")
            count += 1
    if not count:
        raise ValueError("Empty JSONL file")
    return count, digest.hexdigest()


def allocation(rows, requested, per_box):
    if isinstance(per_box, list):
        # Distribute scarce rows evenly, never exceeding any sandbox's capacity.
        if rows >= sum(per_box):
            return per_box.copy()
        sizes = [0] * min(rows, requested)
        pending = list(range(len(sizes)))
        while rows and pending:
            take = max(1, rows // len(pending))
            for i in pending:
                n = min(take, per_box[i] - sizes[i], rows)
                sizes[i] += n
                rows -= n
            pending = [i for i in pending if sizes[i] < per_box[i]]
        return sizes
    count = min(rows, requested * per_box)
    boxes = min(requested, count)
    return [count // boxes + int(i < count % boxes) for i in range(boxes)]


def network_counters(text):
    interfaces = {}
    for row in text.splitlines():
        name, sep, fields = row.partition(":")
        if sep and name.strip() != "lo":
            counters = fields.split()
            interfaces[name.strip()] = (int(counters[0]), int(counters[8]))
    if not interfaces:
        raise ValueError("No non-loopback network counters")
    return interfaces


def add_model_usage(summary, row):
    attempt = row
    while attempt:
        usage = attempt.get(core.TOKEN_USAGE)
        if usage is not None:
            model = attempt.get("response_model") or attempt.get("model") or "unknown"
            summary["total"].update(usage)
            summary["by_model"].setdefault(model, Counter()).update(usage)
            summary["attempts_with_usage"] += 1
        elif attempt.get("sent") is not False:
            # A lost receipt is not proof that no tokens were consumed.
            summary["attempts_without_usage"] += 1
        attempt = attempt.get("previous")


def timestamp(seconds):
    if seconds is not None:
        return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")
    return None


def duration(start, end):
    return round(end - start, 3) if start is not None and end is not None and end >= start else None


@dataclass
class BatchTiming:
    started: float = field(default_factory=time.time)
    clock: float = field(default_factory=time.monotonic)
    first_session: float | None = None
    last_session: float | None = None

    def observe(self, row):
        while row:
            if row.get("thread_id"):
                start, end = row["started"], row["finished"]
                self.first_session = start if self.first_session is None else min(start, self.first_session)
                self.last_session = end if self.last_session is None else max(end, self.last_session)
            row = row.get("previous")

    def report(self, finished=None, source: TimingSource = "coordinator"):
        elapsed = (
            duration(self.started, finished)
            if source == "local_file_times" else duration(self.clock, time.monotonic())
        )
        return {
            "source": source,
            "started_at": timestamp(self.started),
            "finished_at": timestamp(finished),
            "duration_seconds": elapsed,
            "first_session_at": timestamp(self.first_session),
            "last_session_at": timestamp(self.last_session),
            "session_span_seconds": duration(self.first_session, self.last_session),
        }


def weekly_usage(leases):
    """Keep the displayed change distinct from confirmed same-window usage."""
    result = []
    for lease in leases:
        samples = [lease.get("before") or {}]
        samples.extend(item["snapshot"] for item in lease.get("samples", ()))
        samples.append(lease.get("after") or {})
        times = [sample.get("observed_at") for sample in samples]
        start, end = times[0], times[-1]
        ordered = all(t is not None for t in times) and all(b >= a for a, b in pairwise(times))
        windows = {}
        for name in sorted({k for sample in samples for k in sample.get("windows", {})}):
            series = [sample.get("windows", {}).get(name, {}) for sample in samples]
            values = [point.get("used_percent") for point in series]
            resets = [point.get("resets_at") for point in series]
            status: QuotaStatus = "measured"
            basis: QuotaBasis = "unavailable"
            change = None
            if None in values or None in resets or not ordered:
                status = "unavailable"
            elif min(resets) <= end:
                status = "reset_crossed"
            elif any(last < first for first, last in pairwise(values)):
                status = "usage_decreased"
            else:
                # Future reset timestamps can drift by seconds. Treat only
                # small shifts (at most one sampling interval) as estimates.
                drift = max(resets) - min(resets)
                if drift:
                    status = "reset_time_changed"
                if drift <= agent.QUOTA_SAMPLE_INTERVAL:
                    basis = "estimated" if drift else "measured"
                    change = sum(last - first for first, last in pairwise(values))
            windows[name] = {
                "status": status,
                "basis": basis,
                "start_used_percent": values[0],
                "end_used_percent": values[-1],
                "used_percentage_points": change,
            }
        result.append({
            "slot": lease["slot"],
            "account_tag": lease.get("account_tag"),
            "started_at": timestamp(start),
            "finished_at": timestamp(end),
            "duration_seconds": duration(start, end),
            "sample_count": sum(bool(sample) for sample in samples),
            "periodic_samples": len(lease.get("samples", ())),
            "windows": windows,
        })
    return result


class Remote:
    """One SDK connection per sandbox. Only the sandbox API gets the E2B key."""

    def __init__(self, sandbox, sdk, opts):
        self.box, self.sdk, self.opts = sandbox, sdk, opts
        self.id = sandbox.sandbox_id
        self.connect_lock = threading.Lock()
        self.traffic_baseline = None
        self.shared = {}
        self.shared_lock = threading.Lock()
        self.depot = None

    def measure_traffic(self, *, baseline=False):
        result = self.box.commands.run(
            "cat /proc/net/dev", timeout=NETWORK_SAMPLE_TIMEOUT, request_timeout=NETWORK_SAMPLE_TIMEOUT
        )
        current = network_counters(result.stdout)
        if baseline:
            self.traffic_baseline = current
        first = self.traffic_baseline
        if first is None or first.keys() != current.keys():
            raise ValueError("No comparable interface baseline")
        deltas = [[end - start for start, end in zip(first[k], current[k])] for k in first]
        if any(value < 0 for delta in deltas for value in delta):
            raise ValueError("Network counter reset")
        return {
            "sampled_at": time.time(),
            "received_bytes": sum(pair[0] for pair in deltas),
            "sent_bytes": sum(pair[1] for pair in deltas),
        }

    def reconnect(self):
        with self.connect_lock:
            box = self.sdk.connect(self.id, **self.opts)
            if box.sandbox_id != self.id:
                raise RuntimeError("Unexpected sandbox identity")
            self.box = box

    def read_reply(self, path, user, timeout=SDK_TIMEOUT):
        payload = self.box.files.read(path, format="bytes", user=user, request_timeout=timeout)
        expected, raw = bytes(payload).split(b"\n", 1)
        if hashlib.sha256(raw).hexdigest().encode() != expected:
            raise ValueError("Reply checksum mismatch")
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise TypeError("Invalid sandbox response")
        return response

    def download(self, path, user, timeout, *, alternate=None):
        end = time.monotonic() + timeout
        errors = 0
        while time.monotonic() < end:
            try:
                if self.box.files.exists(path, user=user, request_timeout=SDK_TIMEOUT):
                    return self.read_reply(path, user)
                if alternate and self.box.files.exists(alternate, user=user, request_timeout=SDK_TIMEOUT):
                    return None  # Full result exists. Leave its transfer to the download pool.
                errors = 0
            except Exception as exc:
                errors += 1
                if errors > 2:
                    if alternate and self.box.files.exists(alternate, user=user, request_timeout=SDK_TIMEOUT):
                        return None
                    raise OSError("Cannot recover the original reply") from exc
                with suppress(Exception):
                    self.reconnect()
            time.sleep(min(2.0, max(agent.POLL_INTERVAL, timeout / 800)))
        raise TimeoutError("Sandbox response timed out")


class RetryInitialization(Exception):
    """An unbound slot can rejoin the startup queue after other slots."""


class MissingDependencies(RuntimeError):
    """A fresh registration cannot repair the sandbox image."""


class SandboxSlot(slots.AccountSlot):
    def __init__(self, task, remote, number, index, isolated, lock, used):
        super().__init__(task)
        self.remote, self.number, self.lock, self.used = remote, number, lock, used
        self.user = f"ags-slot-{index}" if isolated else None
        self.staging = {}
        self.port = task["slot_port_base"] + index - 1
        self.directory = f"/tmp/ags-{task['job']}-{number}"
        self.audit.update(slot=number, sandbox_id=remote.id, port=self.port, leases=[], ready=False)
        self.audit[INITIALIZATION_RETRIES] = 0
        self.process = None
        self.agent_ready = False
        self.retry_at = 0
        self.epoch = None

    def setup(self):
        # Capture one consistent view across concurrent installers.
        with self.remote.shared_lock:
            shared = self.remote.shared.copy()
        attempt = self.audit[INITIALIZATION_RETRIES]
        self.staging = {
            kind: f"/opt/ags-{self.task['job']}-{self.number}-{kind}-{attempt}"
            for kind in programs.COMPONENTS if self.user and kind not in shared
        }
        try:
            if not self.agent_ready:
                self.start_agent()
                self.agent_ready = True
            elif self.staging:
                user = shlex.quote(self.user)
                paths = " ".join(map(shlex.quote, self.staging.values()))
                self.remote.box.commands.run(
                    f"install -d -m 700 -o {user} -g $(id -gn {user}) {paths}", user="root", timeout=45
                )
        except MissingDependencies:
            raise
        except Exception as exc:  # noqa: BLE001 - no INIT has been submitted on this attempt
            self.audit.setdefault("startup_errors", []).append(type(exc).__name__)
            if not self.agent_ready:
                # An acknowledgement may be missing. Isolate any orphaned
                # bootstrap process from the next attempt's request directory.
                self.directory += f"-{attempt}"
                if self.user:
                    self.user = f"ags-retry-{self.number}-{attempt}"
            self.retry_initialization({core.SETUP_UNBOUND: True})
            return
        self.acquire()
        self.audit["ready"] = bool(self.current and not self.disabled)

    def retry_initialization(self, lease):
        if not lease.get(core.SETUP_UNBOUND) or lease.get("account_tag"):
            if not self.confirm_setup_release(lease):
                raise RuntimeError("Unconfirmed setup release")
            if not self.can_replace():
                self.disabled = True
                self.audit["error"] = "setup_replacements_exhausted"
                return False
        if self.audit[INITIALIZATION_RETRIES] >= MAX_INITIALIZATION_RETRIES:
            self.disabled = True
            self.audit["error"] = "initialization_retries_exhausted"
            return False
        if time.time() + core.SERVICE_RETRY_SECONDS >= self.task["deadline"]:
            raise TimeoutError
        self.audit[INITIALIZATION_RETRIES] += 1
        if not self.audit["ready"]:
            self.retry_at = time.monotonic() + core.SERVICE_RETRY_SECONDS
            raise RetryInitialization
        # A replacement after startup is already fenced by ManagedWorker.
        time.sleep(core.SERVICE_RETRY_SECONDS)
        return True

    def start_agent(self):
        # Only constants, validated numbers and a random job ID enter commands.
        box = self.remote.box
        directory = shlex.quote(self.directory)
        if self.user:
            user = shlex.quote(self.user)
            staging = " ".join(map(shlex.quote, self.staging.values()))
            box.commands.run(
                f"set -eu; useradd --create-home --shell /bin/bash -g {self.remote.depot.group} {user}; "
                f"install -d -m 700 -o {user} -g $(id -gn {user}) {staging} {directory}",
                user="root",
                timeout=45,
            )
        else:
            box.commands.run(f"umask 077; mkdir -m 700 {directory}", timeout=30)
        for name in SOURCES:
            box.files.write(
                f"{self.directory}/{name}",
                (HERE / name).read_bytes(),
                user=self.user,
                request_timeout=SDK_TIMEOUT,
            )
        cmd = f"umask 077; exec python3 -I -B {directory}/ags_agent.py {int(self.task['deadline'])}"
        self.process = box.commands.run(
            cmd,
            user=self.user,
            cwd=self.directory,
            background=True,
            envs={agent.POOL_ENV: self.task["api_key"]},
            timeout=self.task["sandbox_timeout"],
            request_timeout=SDK_TIMEOUT,
        )
        self.audit["pid"] = self.process.pid
        self.process.disconnect()
        ready = self.remote.download(f"{self.directory}/{agent.READY}{agent.RESPONSE}", self.user, 60)
        if not ready.get("ready"):
            raise MissingDependencies("Sandbox dependencies unavailable")

    def publish_programs(self, audit):
        # Seal only known paths. Never trust agent-supplied paths.
        ready = {k: v for k, v in self.staging.items() if k in audit.get(programs.STAGED, ())}
        self.staging.clear()
        if not ready:
            return
        paths = " ".join(map(shlex.quote, ready.values()))
        try:
            self.remote.box.commands.run(
                f"set -eu; chown -hR root:root {paths}; chmod -R a=rX {paths}", user="root", timeout=30
            )
        except Exception as exc:  # noqa: BLE001 - never expose unsealed paths to other users
            self.audit["publish_error"] = type(exc).__name__
            return
        with self.remote.shared_lock:
            self.remote.shared.update(ready)

    def submit_row(self, number, ref):
        # The sandbox may have one preceding wave, each with its own full timeout.
        span = agent.QUEUE_WAVES * self.task.get("row_timeout", 600)
        return self.exchange(
            {"op": slots.ROW, "number": number, "input": ref, "epoch": self.epoch},
            min(span, max(0, self.task["deadline"] - time.time())) + 45,
        )

    def collect(self, receipt, output):
        token = receipt[core.PICKUP]
        path = f"{self.directory}/{token}{agent.RESULT}{agent.RESPONSE}"
        response = self.remote.download(path, self.user, SDK_TIMEOUT * 3)
        if (response["epoch"] != receipt["_epoch"] or not response["result"]["ok"]
                or response["result"].get("id") != receipt.get("id")
                or ("thread_id" in receipt and response["result"].get("thread_id") != receipt["thread_id"])):
            raise ValueError("Unexpected detached response")
        row = self.materialize(response, receipt["line"], output, receipt["account_tag"])
        row["attempt"] = receipt["attempt"]
        if "previous" in receipt:
            row["previous"] = receipt["previous"]
        return row

    def remove_result(self, token):
        for suffix in (agent.RESULT, ""):
            path = f"{self.directory}/{token}{suffix}{agent.RESPONSE}"
            with suppress(Exception):
                self.remote.box.files.remove(path, user=self.user, request_timeout=SDK_TIMEOUT)

    def exchange(self, request, timeout):
        token = uuid4().hex
        stem = f"{self.directory}/{token}"
        if request["op"] == slots.INIT:
            config = {key: val for key, val in request["config"].items() if key != "api_key"}
            if self.user:
                with self.remote.shared_lock:
                    config[programs.SHARED] = self.remote.shared.copy()
                config[programs.STAGING] = self.staging.copy()
            config.update(
                port=self.port,
                isolated_user=self.user,
                slot_max_sessions=core.session_limit(self.task),
                fallback_model=DEFAULT_MODEL,
            )
            request = {"op": slots.INIT, "slot": self.number, "config": config}
            timeout = min(timeout, MAX_INSTALL_SECONDS)
        raw = json.dumps(request, separators=(",", ":")).encode()
        payload = hashlib.sha256(raw).hexdigest().encode() + b"\n" + raw
        files = self.remote.box.files
        options = {"user": self.user, "request_timeout": SDK_TIMEOUT}
        try:
            try:
                files.write(stem + ".partial", payload, **options)
            except Exception:
                # The agent cannot observe .partial. Until rename is attempted
                # it is safe to retry this row, without fencing a healthy account.
                if request["op"] != slots.ROW:
                    raise
                with suppress(Exception):
                    self.remote.reconnect()
                return {"number": request["number"], core.INPUT_REJECTED: True}
            # Renaming publishes exactly once. If the acknowledgement is lost,
            # reconnect and look for this token's reply, never resend the row.
            try:
                files.rename(stem + ".partial", stem + agent.REQUEST, **options)
            except Exception:  # noqa: BLE001 - rename may have succeeded, reconnect without submitting twice
                with suppress(Exception):
                    self.remote.reconnect()
            path = stem + agent.RESPONSE
            alternate = stem + agent.RESULT + agent.RESPONSE if request["op"] == slots.ROW else None
            response = self.remote.download(path, self.user, timeout, alternate=alternate)
            if response is None and alternate:
                return {"number": request["number"], core.PICKUP: token, "timing": {}, "epoch": request["epoch"]}
            if request["op"] == slots.INIT and response.get("ready"):
                self.epoch = token
            if request["op"] == slots.INIT and self.staging:
                self.publish_programs(response.get("audit", {}))
            if request["op"] == slots.ROW and response.get("number") != request["number"]:
                raise ValueError("Unexpected response number")
            if request["op"] == slots.ROW and response.get("stored"):
                if response.get("epoch") != request["epoch"]:
                    raise ValueError("Unexpected lease")
                response[core.PICKUP] = token
                return response
            with suppress(Exception):
                self.remote.box.files.remove(path, **options)
            return response
        except Exception as exc:  # noqa: BLE001 - normalize SDK exceptions without authenticated URLs
            if request["op"] == slots.ROW:
                self.audit.setdefault("unconfirmed_rows", []).append(
                    {"line": request["number"], "request_id": token, "error": type(exc).__name__}
                )
            raise OSError(f"Sandbox transfer failed ({type(exc).__name__})") from None

    def close(self):
        """Final cleanup only. No acquisition or replacement can follow the drain."""
        with self.condition:
            # A lost row can disable a draining slot before rotation. At this
            # point all request workers have joined; only active work blocks close.
            if self.active:
                raise RuntimeError("Slot is not drained")
            self.disabled = True
            if self.current is not None:
                self.release_current(bool(self.current.get("reason")))


class Batch:
    def __init__(self, sdk, opts, task, output, sizes):
        self.sdk, self.opts, self.task = sdk, opts, task
        self.sizes, self.output = sizes, output
        self.lock, self.state_lock, self.used = threading.Lock(), threading.RLock(), set()
        self.boxes, self.channels = {}, {}
        self.capacity = sum(sizes)
        self.ready = []
        self.depots = {}
        self.queue_done = threading.Event()
        self.live_quota = {}
        self.final_release = {}
        self.baseline = {}
        self.status = [{"index": i + 1, "stage": "pending", "slots": []} for i in range(len(sizes))]

    def persist(self):
        with self.state_lock:
            states = [
                {**info, "slots": [{**s, "leases": [lease.copy() for lease in s["leases"]]} for s in info["slots"]]}
                for info in self.status
            ]
            ready = [s["sandbox_id"] for s in states if s["stage"] == "ready"]
            atomic(self.output / IDS, ready)
            atomic(self.output / STATUS, {"requested": len(self.sizes), "sandboxes": states})

    def ready_state(self):
        with self.state_lock:
            return tuple(self.ready)

    def sample_traffic(self, info, remote, *, baseline=False, final=False):
        try:
            metrics = remote.measure_traffic(baseline=baseline)
            info[NETWORK_USAGE] = (
                {"status": "awaiting_sample"} if baseline else {**metrics, "status": "measured" if final else "partial"}
            )
        except Exception:  # noqa: BLE001 - optional metrics must not stop a sandbox or break cleanup
            metrics = info.get(NETWORK_USAGE, {})
            if baseline or "received_bytes" not in metrics:
                info[NETWORK_USAGE] = {"status": "unavailable"}

    def persist_traffic(self):
        atomic(self.output / f"{NETWORK_USAGE}.json", {
            **self.network_summary(),
            "sandboxes": {info["sandbox_id"]: info.get(NETWORK_USAGE, {}) for info in self.status if "sandbox_id" in info},
        })

    def persist_quota(self):
        atomic(self.output / f"{agent.WEEKLY_QUOTA}.json", self.quota_summary())

    def poll_usage(self, stop):
        while not stop.wait(NETWORK_SAMPLE_INTERVAL):
            for info in self.status:
                if stop.is_set():
                    return
                remote = self.boxes.get(info.get("sandbox_id"))
                if remote and remote.traffic_baseline is not None:
                    self.sample_traffic(info, remote)
            for channel in self.ready_state():
                if stop.is_set():
                    return
                try:
                    sample = channel.remote.read_reply(
                        f"{channel.directory}/{agent.WEEKLY_QUOTA}{agent.RESPONSE}",
                        channel.user, NETWORK_SAMPLE_TIMEOUT,
                    )
                    tag = sample.get("account_tag")
                    if tag:
                        self.live_quota[channel.number, tag] = {"slot": channel.number, **sample}
                except Exception:  # noqa: BLE001, S110 - keep prior samples without logging authenticated SDK errors
                    pass
            with suppress(OSError):
                self.persist_traffic()
                self.persist_quota()

    def network_summary(self):
        metrics = [info.get(NETWORK_USAGE, {}) for info in self.status if info.get("sandbox_id")]
        sampled = [item for item in metrics if "received_bytes" in item]
        return {
            "source": "sandbox_non_loopback_interfaces",
            "received_bytes": sum(item["received_bytes"] for item in sampled) if sampled else None,
            "sent_bytes": sum(item["sent_bytes"] for item in sampled) if sampled else None,
            "complete_sandboxes": sum(item.get("status") == "measured" for item in metrics),
            "partial_sandboxes": sum(item.get("status") == "partial" for item in metrics),
            "unavailable_sandboxes": len(metrics) - len(sampled),
        }

    def quota_summary(self):
        with self.state_lock:
            channels = tuple(sorted(self.channels.items()))
        leases = {
            (channel.number, lease.get("account_tag")): {
                "slot": channel.number, "account_tag": lease.get("account_tag"), **lease[agent.WEEKLY_QUOTA]
            }
            for _, channel in channels
            for lease in channel.audit["leases"]
            if agent.WEEKLY_QUOTA in lease
        }
        for identity, snapshot in self.live_quota.items():
            if "after" not in leases.get(identity, {}):
                leases[identity] = snapshot
        return list(leases.values())

    def open_box(self, index):
        info = self.status[index]
        try:
            box = self.sdk.create(
                template=self.task["template"], timeout=self.task["sandbox_timeout"], **self.opts
            )
            remote = Remote(box, self.sdk, self.opts)
            with self.state_lock:
                if not remote.id or remote.id in self.boxes:
                    raise RuntimeError("Duplicate sandbox ID")
                self.boxes[remote.id] = remote
                info.update(sandbox_id=remote.id, stage="created")
                atomic(self.output / CREATED_IDS, list(self.boxes))
                self.persist()
            self.sample_traffic(info, remote, baseline=True)
            depot = pipeline.Depot(remote, self.task["job"], self.sizes[index], SDK_TIMEOUT)
            remote.depot = depot
            with self.state_lock:
                self.depots[index] = depot
            offset = sum(self.sizes[:index])

            def initialize(n):
                with self.state_lock:
                    slot = self.channels.get(offset + n)
                    if slot is None:
                        slot = SandboxSlot(
                            self.task, remote, offset + n, n, self.sizes[index] > 1, self.lock, self.used
                        )
                        self.channels[slot.number] = slot
                        info["slots"].append(slot.audit)
                        if info["stage"] != "ready":
                            info["stage"] = "installing"
                        self.persist()
                retry = False
                try:
                    if slot.retry_at and self.queue_done.wait(max(0, slot.retry_at - time.monotonic())):
                        return False
                    slot.setup()
                except RetryInitialization:
                    retry = True
                except Exception as exc:  # noqa: BLE001 - only persist the diagnostic class
                    slot.disabled = True
                    slot.audit["error"] = type(exc).__name__
                with self.state_lock:
                    if slot.audit["ready"]:
                        info["stage"] = "ready"
                        self.ready.append(slot)
                    self.persist()
                return retry

            # Seed verified binaries once before starting the other isolated users.
            retry_first = initialize(1)
            with ThreadPoolExecutor(max_workers=min(self.sizes[index], PARALLEL_INSTALLERS)) as pool:
                pending = list(range(2, self.sizes[index] + 1))
                retries = [n for n, retry in zip(pending, pool.map(initialize, pending), strict=True) if retry]
                if retry_first:
                    retries.append(1)
                while retries and not self.queue_done.is_set():
                    retries = [n for n, retry in zip(retries, pool.map(initialize, retries), strict=True) if retry]
            info["stage"] = "ready" if any(s["ready"] for s in info["slots"]) else "failed"
        except Exception as exc:  # noqa: BLE001 - record partial startup failures while other sandboxes run
            info.update(stage="failed", error=type(exc).__name__)
        finally:
            self.persist()

    def start(self):
        # Keep only job-local tags and binding metadata. Pre-existing accounts
        # are ineligible for work or release, including on setup failure.
        initial = slots.snapshot(self.task, self.capacity)
        self.baseline = {
            tag: (row.get("binding_epoch"), row["device_count"]) for tag, row in initial.items()
        }
        self.task[core.PROTECTED_ACCOUNTS] = tuple(self.baseline)
        atomic(self.output / CREATED_IDS, [])
        self.persist()
        with ThreadPoolExecutor(max_workers=len(self.sizes)) as pool:
            list(pool.map(self.open_box, range(len(self.sizes))))

    def release_accounts(self):
        """After startup and dispatch join, different leases can close independently."""
        pending = [slot for slot in self.channels.values() if slot.current is not None]
        unstarted = {slot.number: slot for slot in pending}
        tags = Counter(slot.current.get("account_tag") for slot in pending)
        start = time.monotonic()
        running = peak = 0

        def release(slot):
            nonlocal running, peak
            began = time.monotonic()
            with self.state_lock:
                if unstarted.pop(slot.number, None) is None:
                    return
                running += 1
                peak = max(peak, running)
            try:
                tag = slot.current.get("account_tag")
                if not tag or tags[tag] != 1:
                    raise RuntimeError("Ambiguous final lease")
                slot.close()
            except Exception as exc:  # noqa: BLE001 - continue cleanup for every slot
                slot.audit["release_error"] = type(exc).__name__
            finally:
                slot.audit["final_release_seconds"] = duration(began, time.monotonic())
                with self.state_lock:
                    running -= 1

        if pending:
            try:
                with ThreadPoolExecutor(max_workers=len(pending)) as pool:
                    list(pool.map(release, pending))
            except (RuntimeError, OSError):
                # submit() may enqueue work before failing to create a thread.
                # Join the pool first and handle only never-started slots here.
                for slot in list(unstarted.values()):
                    release(slot)
        self.final_release = {
            "slots": len(pending),
            "peak": peak,
            "duration_seconds": duration(start, time.monotonic()),
            "unconfirmed_slots": sorted(
                slot.number for slot in self.channels.values() if slot.audit.get("release_error")
            ),
        }

    def close(self):
        self.release_accounts()
        for info in self.status:
            remote = self.boxes.get(info.get("sandbox_id"))
            if not remote:
                continue
            self.sample_traffic(info, remote, final=True)
            try:
                # The SDK returns False for an already absent sandbox.
                if remote.box.kill() not in (True, False):
                    raise RuntimeError("Provider cleanup unconfirmed")
                info["closed"] = True
            except Exception as exc:  # noqa: BLE001 - retain the ID if provider cleanup was not confirmed
                info.update(closed=False, cleanup_error=type(exc).__name__)
            info["initialization"] = info["stage"]
            info["stage"] = "closed" if info["closed"] else "cleanup_unconfirmed"
        self.persist()
        if not self.boxes:
            return not self.final_release["unconfirmed_slots"]
        try:
            remaining = slots.snapshot(self.task)
            # Older devices may expire independently. Flag unexplained new
            # bindings and additional devices without trying to release them.
            closed = all(s.get("closed", True) for s in self.status)
            return closed and not self.final_release["unconfirmed_slots"] and all(
                tag in self.baseline
                and row.get("binding_epoch") == self.baseline[tag][0]
                and row["device_count"] <= self.baseline[tag][1]
                for tag, row in remaining.items()
            )
        except Exception:  # noqa: BLE001 - a failed pool check never implies a release
            return False


def run_batch(sdk, opts, task, source, output, sizes, expected, digest):
    """Overlap staging and result collection with bounded remote inference."""
    timing = BatchTiming()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in (core.BY_ID, RECEIPTS):
        (output / name).mkdir(mode=0o700)
    per_slot = core.session_limit(task)
    summary = {
        "job": task["job"],
        "input": str(source),
        "input_sha256": digest,
        "expected": expected,
        "output": str(output),
        "domain": opts["domain"],
        "template": task["template"],
        "sandboxes": len(sizes),
        "slots": sum(sizes),
        "slots_per_sandbox": sizes,
        "slot_max_sessions": per_slot,
        core.TOTAL_MAX_SESSIONS_FIELD: sum(sizes) * per_slot,
        "max_retries": task["max_retries"],
        "max_replacements": task["max_replacements"],
        "rows": 0,
        "failed": 0,
        "pending": expected,
        "released": False,
        TIMING: timing.report(),
        QUOTA_USAGE: [],
        "model_usage": {"total": Counter(), "by_model": {}, "attempts_with_usage": 0, "attempts_without_usage": 0},
    }
    atomic(output / core.MANIFEST, summary)
    batch = Batch(sdk, opts, task, output, sizes)
    stop_sampling = threading.Event()
    sampler = None

    def update_capacity():
        workers = batch.ready_state()
        summary["ready_slots"] = len(workers)
        summary["sandbox_ids"] = sorted({worker.remote.id for worker in workers})
        summary["slots"] = len(workers)
        summary[core.TOTAL_MAX_SESSIONS_FIELD] = len(workers) * per_slot

    def first_ready():
        nonlocal sampler
        update_capacity()
        batch.persist_traffic()
        batch.persist_quota()
        sampler = threading.Thread(target=batch.poll_usage, args=(stop_sampling,), daemon=True)
        sampler.start()

    def dispatch(startup):
        summary[pipeline.PIPELINE] = {}
        with (output / core.RESULTS).open("xb") as log:

            def commit(row):
                part = output / RECEIPTS / f"{row['line']:09d}.json"
                if part.exists():
                    raise ValueError("Duplicate input line")
                atomic(part, row)
                core.write_answer(output / core.BY_ID, row)
                log.write(json.dumps(row, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                log.flush()
                os.fsync(log.fileno())
                summary["rows"] += 1
                summary["pending"] -= 1
                summary["failed"] += int(not row["ok"])
                timing.observe(row)
                summary[TIMING] = timing.report()
                add_model_usage(summary["model_usage"], row)
                update_capacity()
                atomic(output / core.MANIFEST, summary)
                print(f"Saved {summary['rows']}/{expected} (line {row['line']})", flush=True)

            pipeline.run(batch, startup, source, digest, commit, first_ready, summary[pipeline.PIPELINE])

    try:
        # Keep startup in scope until it has stopped, including when dispatch
        # or local result writes fail. Cleanup must see all created resources.
        with ThreadPoolExecutor(max_workers=1) as launcher:
            startup = launcher.submit(batch.start)
            try:
                dispatch(startup)
            finally:
                batch.queue_done.set()
            startup.result()
        update_capacity()
        summary.update(core.verify(output, expected, per_slot))
        core.validate_total_sessions(summary)
        if inspect_input(source) != (expected, digest):
            raise ValueError("The input file changed while the job was running")
    except Exception as exc:  # noqa: BLE001 - keep the local receipts if a provider operation fails
        summary["error"] = type(exc).__name__
    finally:
        stop_sampling.set()
        if sampler is not None:
            sampler.join()
        summary["released"] = batch.close()
        summary[FINAL_RELEASE] = batch.final_release
        summary["preexisting_accounts"] = len(batch.baseline)
        if not summary["released"]:
            summary["cleanup_error"] = "release_unconfirmed"
        summary["created"] = len(batch.boxes)
        summary["initialization_failed"] = sum(not s["ready"] for info in batch.status for s in info["slots"])
        summary[INITIALIZATION_RETRIES] = sum(
            s[INITIALIZATION_RETRIES] for info in batch.status for s in info["slots"]
        )
        summary["replacements"] = sum(s["replacements"] for info in batch.status for s in info["slots"])
        summary[agent.WEEKLY_QUOTA] = batch.quota_summary()
        summary[QUOTA_USAGE] = weekly_usage(summary[agent.WEEKLY_QUOTA])
        summary[TIMING] = timing.report(time.time())
        summary[NETWORK_USAGE] = batch.network_summary()
        atomic(output / core.MANIFEST, summary)
        batch.persist_traffic()
        batch.persist_quota()
    return summary


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Local TOML or KEY=VALUE configuration")
    parser.add_argument(
        "--check", action="store_true", help="Validate the plan locally without provider calls"
    )
    return parser.parse_args(argv)


def main(argv=None):
    os.umask(0o077)
    cli = arguments(argv)
    args, credentials = load_config(cli.config)
    source = args.input
    if not args.template or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", args.template):
        raise ValueError("Provide a valid AGS_TEMPLATE")
    if args.model and not core.MODEL_PATTERN.fullmatch(args.model):
        raise ValueError("Invalid model")
    if args.sandboxes < 1 or args.row_timeout < 1 or args.sandbox_timeout <= 180 or args.max_retries < 0:
        raise ValueError("Invalid sandbox count, timeout or retry count")
    uid = uuid4().hex
    task = {
        "job": uid,
        "template": args.template,
        "sandbox_timeout": args.sandbox_timeout,
        "deadline": time.time() + args.sandbox_timeout - 150,
        "model": args.model,
        "slots": max(args.slots) if isinstance(args.slots, list) else args.slots,
        "proxy_mode": args.proxy_mode,
        "slot_port_base": args.slot_port_base,
        "row_timeout": args.row_timeout,
        "slot_max_sessions": args.slot_max_sessions,
        "max_retries": args.max_retries,
        "max_replacements": args.max_replacements,
    }
    slots.check_options(task)
    expected, digest = inspect_input(source)
    sizes = allocation(expected, args.sandboxes, args.slots)
    destination = args.output or source.with_name(
        f"{source.stem}-answers-{time.strftime('%Y%m%d-%H%M%S')}-{uid[:6]}"
    )
    destination = destination.expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Choose a new local output directory")
    print(
        f"JSONL rows={expected}, sandboxes={len(sizes)}, slots={sizes}, "
        f"sessions_per_slot={args.slot_max_sessions}, total_limit={sum(sizes) * args.slot_max_sessions}",
        flush=True,
    )
    print(f"Output {destination}", flush=True)
    if cli.check:
        return 0
    if any(os.environ.get(k) for k in ("E2B_SANDBOX_URL", "E2B_API_URL")):
        raise ValueError("Remove conflicting E2B endpoint overrides before starting")
    from e2b_code_interpreter import Sandbox

    task["platform"] = args.platform
    task["api_key"] = credentials.pool
    opts = {"domain": args.domain, "api_key": credentials.sdk, "debug": False}
    report = run_batch(Sandbox, opts, task, source, destination, sizes, expected, digest)
    print(
        json.dumps(
            {k: report.get(k) for k in ("rows", "failed", "pending", "peak", "released", "error", "output")},
            ensure_ascii=False,
        )
    )
    return int(
        bool(
            report.get("error")
            or report["failed"]
            or report["pending"]
            or not report["released"]
            or report.get("initialization_failed")
            or report["created"] != len(sizes)
        )
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (TypeError, ValueError, FileNotFoundError) as exc:
        print(str(exc) if type(exc) is ValueError else type(exc).__name__, file=sys.stderr)
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001 - provider exceptions may contain sensitive URLs
        print(f"Batch failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
