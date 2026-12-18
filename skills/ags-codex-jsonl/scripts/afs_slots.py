"""One coordinator, one long-lived unprivileged process per managed user."""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Literal

import afs_sessions as core

DEFAULT_PORT_BASE = 18100
Operation = Literal["configure", "row", "release"]
INIT: Operation = "configure"
ROW: Operation = "row"
CLOSE: Operation = "release"


def check_options(task):
    n = task["slots"]
    base = task.get("slot_port_base", DEFAULT_PORT_BASE)
    if type(n) is not int or n < 1:
        raise ValueError("Slots must be a positive integer")
    core.session_limit(task)
    if type(base) is not int or not 1024 <= base <= 65536 - n:
        raise ValueError("Invalid slot port range")
    core.replacement_limit(task)


def answer_row(runtime, number, raw):
    try:
        with tempfile.TemporaryDirectory() as folder:
            result = core.one(runtime, Path(folder), number, raw)
            check_failed_session(runtime, result)
            images = [
                base64.b64encode((Path(folder) / img["path"]).read_bytes()).decode()
                for img in result.get("images", ())
            ]
        reply = {"number": number, "result": result, "images": images}
    except Exception:  # noqa: BLE001 - an uncertain submission must never be replayed
        reply = {"number": number, "error": core.SLOT_UNCONFIRMED}
    return reply


def check_failed_session(runtime, result):
    # An RPC may fail before turn/start. Prefer the manager's binding and
    # runtime evidence to guessing from an unfamiliar CLI message.
    if result["ok"] or result.get("account_issue") not in (None, core.TRANSPORT):
        return
    if result.get("sent") or result.get("error") in ("rpc_error", "EOFError", "BrokenPipeError"):
        problem = runtime_problem(runtime)
        if problem:
            result["account_issue"] = problem


def runtime_problem(runtime):
    env = runtime["env"]
    client = Path(env["HOME"]) / ".local/bin" / core.MANAGED_BINARY
    try:
        state = json.loads(
            subprocess.check_output([str(client), "status"], env=env, stderr=subprocess.DEVNULL, timeout=10)
        )
    except (ValueError, OSError, subprocess.SubprocessError):
        return core.TRANSPORT
    if not isinstance(state, dict):
        return core.TRANSPORT
    if state.get("status") in (
        "auth_invalid",
        "auth_missing",
        "needs_reauth",
        "identity_conflict",
        "mode_conflict",
        "account_deleted",
    ) or state.get("paused") in ("REAUTH_REQUESTED", "INDEPENDENT_LOGIN_REQUIRED"):
        return core.AUTH_FAILURE
    health = state.get("usage_health")
    if isinstance(health, dict) and health.get("abnormal") is True:
        return core.ACCOUNT_UNAVAILABLE
    status = state.get("runtime")
    if isinstance(status, dict) and (status.get("ready") is False or status.get("running") is False):
        return core.PROXY_FAILURE
    return None


def snapshot(task, required=0):
    data = json.loads(core.pool_fetch(task, core.SELF))["data"]
    if not data["enabled"]:
        raise RuntimeError("Pool disabled")
    limit = data.get("policy", {}).get("max_accounts")
    if required and type(limit) is int and limit - len(data["items"]) < required:
        raise ValueError("Insufficient remaining key capacity for requested slots")
    return {core.account_tag(task, row["account_id"]): row for row in data["items"]}


class AccountSlot(core.ManagedWorker):
    """Shared exclusive-account lifecycle for a sandbox or a Linux user."""

    def exchange(self, request, timeout):
        raise NotImplementedError

    def retry_initialization(self, lease):
        if not lease.get("abnormal") or not self.confirm_setup_release(lease):
            raise RuntimeError("Slot setup failed")
        if self.can_replace():
            return True
        self.disabled = True
        self.audit["error"] = "setup_replacements_exhausted"
        return False

    def confirm_setup_release(self, lease):
        tag = lease.get("account_tag")
        if (
            not lease.get("released")
            or not tag
            or tag in self.task.get(core.PROTECTED_ACCOUNTS, ())
            or not lease.get("upstream_tag")
            or tag in snapshot(self.task)
        ):
            return False
        # No model work took place on an unactivated device. A single-account
        # pool may return it again, but an already-used upstream stays fenced.
        if not lease.get(core.INACTIVE_SETUP) or lease.get("abnormal"):
            with self.lock:
                self.used.add(lease["upstream_tag"])
        return True

    def acquire(self):
        if time.time() >= self.task["deadline"]:
            raise TimeoutError
        config = {
            k: self.task[k]
            for k in (
                "platform", "api_key", "job", "deadline", "model", "row_timeout", "proxy_mode",
                core.PROTECTED_ACCOUNTS,
            )
            if k in self.task
        }
        while True:
            reply = self.exchange(
                {"op": INIT, "config": config}, self.task["deadline"] - time.time() + 120
            )
            lease = reply["audit"]
            self.audit["leases"].append(lease)
            claims = sum(not item.get(core.SETUP_UNBOUND) for item in self.audit["leases"])
            self.audit["replacements"] = max(0, claims - 1)
            with self.lock:
                if reply.get("ready"):
                    self.current = lease
                    assigned = snapshot(self.task).get(lease["account_tag"])
                    if not self.exclusive(assigned):
                        raise RuntimeError("Slot account is not exclusive")
                    if lease["upstream_tag"] not in self.used:
                        self.used.add(lease["upstream_tag"])
                        return
                    # An exclusive but duplicate upstream cannot serve work.
                    self.release_current(False)
            if not self.retry_initialization(lease):
                return

    def exclusive(self, row):
        return (
            row is not None
            and self.current["account_tag"] not in self.task.get(core.PROTECTED_ACCOUNTS, ())
            and row["device_count"] == 1
            and len(row["devices"]) == 1
            and core.account_tag(self.task, row["devices"][0]["device_id"]) == self.current["device_tag"]
        )

    def retire(self, abnormal):
        with self.lock:
            self.release_current(abnormal)

    def release_current(self, abnormal):
        """Caller holds the batch lock during rotation, or only this drained slot at shutdown."""
        lease = self.current
        tag = lease["account_tag"]
        if not self.exclusive(snapshot(self.task).get(tag)):
            self.disabled = True
            raise RuntimeError("Ownership changed before release")
        # Consume the lease before publishing CLOSE. A lost rotation receipt
        # must not schedule a second release during final cleanup.
        self.current = None
        try:
            reply = self.exchange({"op": CLOSE, "abnormal": abnormal}, 160)
            receipt = reply["audit"]
            if (
                reply.get("error")
                or not isinstance(receipt, dict)
                or receipt.get("account_tag") != tag
                or receipt.get("device_tag") != lease["device_tag"]
            ):
                raise RuntimeError("Unexpected release receipt")
            lease.update(receipt)
            if receipt.get("released") is not True or tag in snapshot(self.task):
                raise RuntimeError("Unconfirmed release")
        except Exception as exc:
            self.audit["release_error"] = type(exc).__name__
            self.disabled = True
            raise

    def materialize(self, reply, number, output, account_tag):
        answer = reply["result"]
        if answer["line"] != number or reply["number"] != number:
            raise ValueError("Mismatched row")
        answer.update(slot=self.number, account_tag=account_tag, images=[])
        for data in reply["images"]:
            core.store_image(output, answer, {"status": "completed", "result": data}, self.task, output)
        return answer

    def attempt(self, task, output, number, line):
        failed = {"line": number, "slot": self.number, "ok": False}
        lease = None
        result = {**failed, "error": core.SLOT_UNCONFIRMED}
        try:
            lease = self.begin()
            if lease is None:
                error = "TimeoutError" if time.time() >= task["deadline"] else core.NO_SLOT
                return {**failed, "sent": False, "error": error}
            reply = self.submit_row(number, line["input"])
            if reply.get("deferred") or reply.get(core.INPUT_REJECTED):
                error = core.DEFERRED if reply.get("deferred") else core.INPUT_REJECTED
                result = {**failed, "error": error, "sent": False}
            elif core.PICKUP in reply:
                result = {
                    **reply["timing"],
                    "line": number, "ok": True, "slot": self.number, "account_tag": lease["account_tag"],
                    core.PICKUP: reply[core.PICKUP], "_epoch": reply["epoch"],
                }
            else:
                materialized = self.materialize(reply, number, output, lease["account_tag"])
                result = {**materialized, "_pause_reason": reply["pause_reason"]}
        except (KeyError, OSError, ValueError, EOFError, RuntimeError, subprocess.SubprocessError) as exc:
            with self.condition:
                self.disabled = True
                self.audit["error"] = type(exc).__name__
                self.condition.notify_all()
        finally:
            if lease is not None:
                self.finish(lease, result)
        return result
