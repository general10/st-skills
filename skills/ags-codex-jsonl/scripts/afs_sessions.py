"""Run independent Codex CLI app-server sessions on managed devices."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from http import HTTPStatus
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlencode, urlsplit

ImageCase = Literal["t2i", "image", "image_gen", "image_generation", "text2image", "imagegen"]
IMAGE_CASES = frozenset(get_args(ImageCase))
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
BOUND_PROXY_PATTERN = re.compile(r"(?:http|socks5h)://127\.0\.0\.1:\d{1,5}")
RESULTS = "answers.jsonl"
BY_ID = "by_id"
MANIFEST = "summary.json"
TOTAL_MAX_SESSIONS_FIELD = "total_max_sessions"
TOKEN_USAGE = "token_usage"
TOKEN_FIELDS = {
    "totalTokens": "total_tokens",
    "inputTokens": "input_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "outputTokens": "output_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
}
DEFAULT_SLOT_MAX_SESSIONS = 5
CAPACITY: Literal["capacity"] = "capacity"
MAX_CAPACITY_RETRIES = 10
MAX_SLOT_REPLACEMENTS = 10
NonRetryableError = Literal["unauthorized", "usageLimitExceeded", "badRequest"]
NON_RETRYABLE_ERRORS = frozenset(get_args(NonRetryableError))
SLOT_UNCONFIRMED: Literal["slot_unconfirmed"] = "slot_unconfirmed"
SELF = "/api/codex-managed/self"
DEVICE_HEAD = "/api/codex-managed/device/auth/head"
INACTIVE_SETUP = "verified_inactive_setup"
PROTECTED_ACCOUNTS = "protected_account_tags"
SETUP_UNBOUND = "setup_unbound"
COORDINATED_SETUP_RETRY = "coordinated_setup_retry"
RELEASE_ROOT = "/managed/releases/"
RELEASE_MANIFEST = RELEASE_ROOT + "manifest.json"
INSTALLER_PATH = RELEASE_ROOT + "config.sh"
INSTALL_MANIFEST_PHASE = "下载发布清单"
SERVICE_RETRY_SECONDS = 10
NO_SLOT: Literal["no_healthy_slot"] = "no_healthy_slot"
MANAGED_BINARY = "codex-managed"
MIN_PORT_RELEASE = (0, 1, 20)
PORT_FILE = "local-proxy-port"
ProxyMode = Literal["relay", "direct"]
PROXY_MODES = get_args(ProxyMode)
DEFAULT_PROXY_MODE: ProxyMode = "relay"
PROXY_MODE_OPTION = "--proxy-mode"
Failure = Literal["capacity", "models_timeout", "auth", "proxy", "account_unavailable", "transport"]
MODELS_TIMEOUT: Failure = "models_timeout"
AUTH_FAILURE: Failure = "auth"
PROXY_FAILURE: Failure = "proxy"
ACCOUNT_UNAVAILABLE: Failure = "account_unavailable"
TRANSPORT: Failure = "transport"
TRANSIENT_LIMIT = 2
RELEASE_ABNORMAL: Literal["abnormal"] = "abnormal"
READ_ONLY = "read-only"
NO_APPROVAL = "never"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def pool_fetch(task, path, *, limit=2 * 1024 * 1024, device_token=None):
    if device_token is not None and (not device_token or path.partition("?")[0] != DEVICE_HEAD):
        raise ValueError("Invalid device verification request")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    req = urllib.request.Request(
        task["platform"].rstrip("/") + path,
        headers={"Authorization": "Bearer " + (device_token if device_token is not None else task["api_key"])},
    )
    # Only GETs to the official configuration and self-service endpoints.
    for attempt in range(3):
        try:
            with opener.open(req, timeout=45) as response:
                if response.status != 200:
                    raise ValueError("Unexpected platform status")
                return response.read(limit)
        except OSError as exc:
            if attempt == 2 or getattr(exc, "code", 500) < 500:
                raise
            time.sleep(SERVICE_RETRY_SECONDS if getattr(exc, "code", None) == HTTPStatus.SERVICE_UNAVAILABLE else 2)
    raise OSError("Pool unavailable")


def owned(task):
    data = json.loads(pool_fetch(task, SELF))["data"]
    if not data["enabled"] or not isinstance(data["items"], list):
        raise ValueError("Invalid pool response")
    return len(data["items"])


def fetch_installer(task, audit):
    """Authenticate the installer for this fresh HOME, never stage a cached client."""
    manifest = json.loads(pool_fetch(task, RELEASE_MANIFEST))
    meta = manifest["installer"]
    script = pool_fetch(task, INSTALLER_PATH)
    if len(script) != meta["size"] or hashlib.sha256(script).hexdigest() != meta["sha256"]:
        raise ValueError("Installer checksum mismatch")
    version = manifest["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
        raise ValueError("Invalid managed release")
    if task.get("port") and tuple(map(int, version.split("."))) < MIN_PORT_RELEASE:
        raise ValueError("Managed installer lacks pre-registration port support")
    audit["managed_version"] = version
    audit["installer_sha256"] = meta["sha256"]
    return script


def installation_failure(notes, home):
    steps = re.findall(r"^\[(\d+)\] ([^\n]*)", notes, re.MULTILINE)
    final = steps[-1] if steps else ("0", "")
    log = home / ".local/state/codex-managed/runtime/runtime.log"
    if log.is_file():
        notes += log.read_bytes()[-8192:].decode("utf-8", "replace")
    # Only return known status markers. No verbatim installer or runtime logs.
    keys = (
        INSTALL_MANIFEST_PHASE,
        "manifest",
        "组件",
        "探测",
        "安装运行时",
        "读取或创建",
        "恢复本绑定",
        "启动客户端",
        "激活绑定",
        "安装 codex-managed",
    )
    markers = (
        "timeout",
        "connection refused",
        "TLS",
        "runtime did not become ready",
        "initial platform heartbeat failed",
        "activation relay",
        "activation request",
        "activation credential",
        "SOCKS",
        "denied",
        "gateway",
        "proxy",
        "permission",
        "GOST",
        "proxy listening",
        "not ready",
        "403",
        "502",
        "503",
        "504",
        "401",
        "429",
        "daemon",
        "failed to start",
        "未完成",
        "候选",
        "检测失败",
        "握手",
        "冲突",
        "线路",
        "连接失败",
        "失败",
    )
    diagnostics = re.findall(r"platform (\d{3}): ([A-Z][A-Z_0-9]{1,63})", notes)
    labels = (
        "dns_failed",
        "connection_failed",
        "tls_verification_failed",
        "registration",
        "register",
        "assignments/claim",
        "proxy mode",
        "代理端口",
        "未受当前守护",
        "临时不可用",
        "认证",
        "未分配",
        "超时",
        "不可用",
        "not available",
        "already",
        "in use",
        "context deadline",
        "heartbeat",
        "invalid platform response",
        "配置已损坏",
        "device limit",
        "device identity",
        "invalid binding",
    )
    tail = notes.split("[" + final[0] + "]")[-1].lower()
    return {
        "platform_codes": diagnostics[-3:],
        "diagnostic": [k for k in labels if k in tail],
        "step": int(final[0]),
        "phase": next((k for k in keys if k in final[1]), "other"),
        "markers": [k for k in markers if k.lower() in notes.lower()],
    }


def account_tag(task, identity):
    if not identity:
        raise ValueError("Missing managed identity")
    return hashlib.sha256((task["job"] + identity).encode()).hexdigest()[:16]


def protected_account(task, info):
    return account_tag(task, info["account_id"]) in task.get(PROTECTED_ACCOUNTS, ())


def record_identity(task, audit, info):
    # Setup can fail after registration but before the first CLI session.
    # Use the same job-scoped pseudonyms for both paths.
    for field in ("account", "device", "upstream"):
        audit[field + "_tag"] = account_tag(task, info.get(field + "_id"))


def setup_binding(task, info):
    """The self view counts every device but only lists online identities."""
    if protected_account(task, info):
        return None
    data = json.loads(pool_fetch(task, SELF))["data"]
    rows = [row for row in data["items"] if row["account_id"] == info["account_id"]]
    if data.get("enabled") is not True or len(rows) != 1 or rows[0]["device_count"] != 1:
        return None
    return rows[0]


def inactive_setup(row, epoch):
    return (
        row is not None and row.get("state") == "provisioning"
        and type(epoch) is int and epoch > 0 and row.get("binding_epoch") == epoch
        and row.get("online_device_count") == 0 and row.get("offline_device_count") == 1
        and row.get("devices") == []
        and row["last_seen_at"] is None and row["last_activity_at"] is None
    )


def verify_setup_release(task, state, audit):
    """Never infer ownership from an empty online list or a new account alone."""
    info = json.loads((state / "config.json").read_bytes())
    row = setup_binding(task, info)
    if row is None:
        return False
    if row["devices"]:
        if len(row["devices"]) != 1 or row["devices"][0]["device_id"] != info["device_id"]:
            return False
    else:
        if not task.get(COORDINATED_SETUP_RETRY) or not inactive_setup(row, info.get("binding_epoch")):
            return False
        identity = json.loads((state / "identity.json").read_bytes())
        if (
            info["platform"].rstrip("/") != task["platform"].rstrip("/")
            or identity["device_id"] != info["device_id"]
            or not identity["registration_id"] or not identity["device_token"]
            or identity["api_key_id"] != info["api_key_id"] or not info["api_key_id"]
        ):
            return False
        # No owner_handoff or long poll. The server validates the bearer against
        # this exact account, device and epoch. Never pass the token via argv.
        binding = {k: info[k] for k in ("account_id", "device_id", "binding_epoch")}
        response = json.loads(pool_fetch(
            task, DEVICE_HEAD + "?" + urlencode(binding), device_token=identity["device_token"]
        ))
        head = response.get("data") or {}
        if response.get("ok") is not True or not head.get("session_id"):
            return False
        if info.get("session_id") and info["session_id"] != head["session_id"]:
            return False
        if not inactive_setup(setup_binding(task, info), info["binding_epoch"]):
            return False
        audit[INACTIVE_SETUP] = True
        # A missing first heartbeat, a proxy startup delay or a transport
        # timeout alone must not put a healthy account into cooldown.
        if audit.get("reason") not in (ACCOUNT_UNAVAILABLE, AUTH_FAILURE):
            audit.pop("abnormal", None)
            audit.pop("reason", None)
    record_identity(task, audit, info)
    return True


def exclusive_device(task, audit):
    data = json.loads(pool_fetch(task, SELF))["data"]
    if not data.get("enabled") or len(data["items"]) != 1:
        return False
    row = data["items"][0]
    return (
        row["device_count"] == 1
        and len(row["devices"]) == 1
        and account_tag(task, row["account_id"]) == audit["account_tag"]
        and account_tag(task, row["devices"][0]["device_id"]) == audit["device_tag"]
    )


def set_fresh_port(home, port):
    """Provision the 0.1.20 local-port file in a brand-new HOME before config.sh claims a device."""
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid managed port")
    state = home / ".local/state" / MANAGED_BINARY
    state.mkdir(mode=0o700, parents=True, exist_ok=False)
    with (state / PORT_FILE).open("x") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(f"{port}\n")


@contextmanager
def device(task, audit):
    # A fresh batch exclusively owns its disposable device. Never auto-release
    # an existing assignment (release also affects other bound devices).
    mode = task.get("proxy_mode", DEFAULT_PROXY_MODE)
    if mode not in PROXY_MODES:
        raise ValueError("Unknown managed proxy mode")
    slot = task.get("slot")
    if not slot and owned(task):
        raise ValueError("This mode requires an unused test key")
    if slot:
        audit[SETUP_UNBOUND] = True
    with tempfile.TemporaryDirectory(prefix="batch-home-") as folder:
        home = Path(folder)
        env = {
            "PATH": os.environ["PATH"],
            "HOME": folder,
            "LANG": "C.UTF-8",
            "CODEX_HOME": str(home / ".codex"),
        }
        key = home / "pool.key"
        install = home / "config.sh"
        client = home / ".local/bin/codex-managed"
        audit["stage"] = "install"
        install.write_bytes(fetch_installer(task, audit))
        import afs_runtime as programs

        audit["stage"] = "install_cli"
        cli_binary = programs.prepare_cli(task, home, audit)
        shared = task.get(programs.SHARED, {})
        if shared:
            audit[programs.SHARED] = sorted(shared)
        audit["stage"] = "install"
        if task.get("port") is not None:
            set_fresh_port(home, task["port"])
        with key.open("x") as f:
            key.chmod(0o600)
            f.write(task["api_key"])
        try:
            audit["stage"] = "install"
            # The official installer verifies managed dependencies. It never receives
            # prompts or the AFS directory as its working directory.
            try:
                command = [
                    "bash",
                    str(install),
                    "--platform",
                    task["platform"],
                    "--key-file",
                    str(key),
                    PROXY_MODE_OPTION,
                    mode,
                    "--local-codex",
                    str(cli_binary),
                ]
                installer_env = env
                if programs.MANAGED in shared:
                    # config.sh checks GOST's version and the client's size and
                    # manifest hash. Do not change PATH for the model sessions.
                    tools = shared[programs.MANAGED]
                    command.extend(["--local-gost", str(Path(tools) / programs.GOST_BINARY)])
                    installer_env = {**env, "PATH": tools + os.pathsep + env["PATH"]}
                audit.pop(SETUP_UNBOUND, None)
                for attempt in range(2):
                    installed = subprocess.run(
                        command,
                        env=installer_env,
                        cwd=home,
                        check=False,
                        timeout=min(1500, max(1, task["deadline"] - time.time())),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    audit["installer_exit"] = installed.returncode
                    if installed.returncode == 0:
                        audit.pop("abnormal", None)
                        audit.pop("reason", None)
                        break
                    if (
                        slot
                        and not task.get(COORDINATED_SETUP_RETRY)
                        and installed.returncode == 128 + signal.SIGSEGV
                        and not attempt
                        and not (home / ".local/state/codex-managed/identity.json").exists()
                        and time.time() + 120 < task["deadline"]
                    ):
                        # Only a local startup failure, with no device registration.
                        audit["startup_exit"] = installed.returncode
                        continue
                    notes = installed.stdout.decode("utf-8", "replace")
                    trace = installation_failure(notes, home)
                    if slot:
                        issue = diagnostic(notes.rsplit(f"[{trace['step']}]", 1)[-1])
                        if issue and issue != TRANSPORT:
                            audit.update(reason=issue, abnormal=True)
                    audit.setdefault("attempts", []).append(trace)
                    state = home / ".local/state" / MANAGED_BINARY
                    # The AGS coordinator schedules the next fresh attempt.
                    # Only reconcile the same identity in-place if a claim may
                    # have started but the client has no releasable config yet.
                    if task.get(COORDINATED_SETUP_RETRY) and (
                        (state / "config.json").exists() or not (state / "identity.json").exists()
                    ):
                        raise RuntimeError("Installation failed")
                    installer_tail = notes.rsplit(f"[{trace['step']}]", 1)[-1]
                    if (
                        not attempt
                        and trace["phase"] == INSTALL_MANIFEST_PHASE
                        and re.search(rf"curl: \(22\)[^\n]*\b{HTTPStatus.SERVICE_UNAVAILABLE.value}\b", installer_tail)
                        and not (state / "identity.json").exists()
                        and not (state / "config.json").exists()
                        and time.time() + SERVICE_RETRY_SECONDS < task["deadline"]
                    ):
                        time.sleep(SERVICE_RETRY_SECONDS)
                        continue
                    if (
                        attempt
                        or audit.get("abnormal")
                        or time.time() + 120 >= task["deadline"]
                        or (not slot and owned(task) > 1)
                        or not (home / ".local/state/codex-managed/identity.json").exists()
                        and not (home / ".local/state/codex-managed/config.json").exists()
                    ):
                        raise RuntimeError("Installation failed")
                    # The installer supports idempotent reconciliation in the same
                    # HOME. Do not discard a partially configured registration.
                    time.sleep(5)
            finally:
                key.unlink(missing_ok=True)
            audit["stage"] = "proxy"
            local_config = home / ".local/state" / MANAGED_BINARY / "config.json"
            config = json.loads(local_config.read_bytes())
            if slot and protected_account(task, config):
                raise RuntimeError("Account predates this batch")
            programs.stage_managed(task, client, audit)
            cli = Path(config["cli"])
            if not cli.is_absolute() or not cli.is_file():
                raise RuntimeError("Installer did not configure a native CLI")
            proxy = None
            for entry in (home / ".codex/.env").read_text().splitlines():
                if entry.startswith("ALL_PROXY="):
                    proxy = entry.partition("=")[2].strip("' \"")
            if not proxy or not BOUND_PROXY_PATTERN.fullmatch(proxy):
                raise ValueError("Missing managed proxy")
            if task.get("port") and urlsplit(proxy).port != task["port"]:
                raise RuntimeError("Slot proxy port mismatch")
            status = json.loads(
                subprocess.check_output(
                    [str(client), "proxy", "status"], cwd=home, env=env, stderr=subprocess.DEVNULL, timeout=15
                )
            )
            if (
                not isinstance(status, dict)
                or status.get("proxy_mode") != mode
                or status.get("switch_pending") is not False
                or status.get("running") is not True
                or status.get("ready") is not True
            ):
                raise RuntimeError("Managed proxy mode or readiness unconfirmed")
            audit["proxy_mode"] = mode
            cli_env = {
                **env,
                "ALL_PROXY": proxy,
                "HTTP_PROXY": proxy,
                "HTTPS_PROXY": proxy,
                "NO_PROXY": "127.0.0.1,localhost",
            }
            audit["cli"] = subprocess.check_output(
                [str(cli), "--version"], cwd=home, env=env, stderr=subprocess.DEVNULL, timeout=15, text=True
            ).strip()
            if slot or task.get("replace_capacity"):
                # Report only per-job pseudonyms, never credentials or account IDs.
                record_identity(task, audit, config)
                if not slot and not exclusive_device(task, audit):
                    raise RuntimeError("Expected an exclusive managed device")
            audit["stage"] = "sessions"
            yield {**{k: v for k, v in task.items() if k != "api_key"}, "cli": str(cli), "env": cli_env}
        finally:
            if not client.is_file():
                releases = home / ".local/share/codex-managed/releases"
                candidates = [
                    p
                    for p in releases.glob("*/codex-managed")
                    if p.is_file() and not p.is_symlink() and os.access(p, os.X_OK)
                ]
                if len(candidates) == 1:
                    client = candidates[0]
            if slot and "allow_release" not in audit:
                # Setup can stop before an account is bound or after a shared
                # assignment. Never issue an account-wide release on a guess.
                audit["allow_release"] = False
                state = home / ".local/state" / MANAGED_BINARY
                # The installer persists identity before registration and claim.
                # An identity without a config can still represent a live claim.
                if not (state / "identity.json").exists() and not (state / "config.json").exists():
                    audit[SETUP_UNBOUND] = True
                with suppress(ValueError, KeyError, TypeError, AttributeError, OSError):
                    audit["allow_release"] = verify_setup_release(task, state, audit)
            if not slot and task.get("replace_capacity"):
                audit["allow_release"] = False
                with suppress(ValueError, KeyError, OSError):
                    if "device_tag" not in audit:
                        info = json.loads((home / ".local/state/codex-managed/config.json").read_bytes())
                        record_identity(task, audit, info)
                    audit["allow_release"] = exclusive_device(task, audit)
            if client.is_file() and audit.get("allow_release", not slot):
                release_args = ["--type", RELEASE_ABNORMAL] if audit.get("abnormal") else []
                with suppress(subprocess.SubprocessError, OSError):
                    audit["release_exit"] = subprocess.run(
                        [str(client), "release", *release_args],
                        env=env,
                        cwd=home,
                        capture_output=True,
                        check=False,
                        timeout=90,
                    ).returncode
            audit["released"] = audit.get("release_exit") == 0 if slot else owned(task) == 0
            if not slot and audit.get("abnormal") and audit.get("release_exit") != 0:
                audit["released"] = False


def prepare(row, override):
    req = row["request"]
    model = override or req["model"]
    if not MODEL_PATTERN.fullmatch(model):
        raise ValueError("Invalid model")
    messages = req.get("messages")
    if messages is None:
        messages = [{"role": "user", "content": req["prompt"]}]
    instructions, parts = [], []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if message["role"] in ("system", "developer") and not parts:
            if any(p["type"] not in ("input_text", "text") for p in content):
                raise ValueError("Non-text instructions")
            instructions.extend(p["text"] for p in content)
            continue
        if message["role"] != "user":
            raise ValueError("Unexpected history")
        for item in content:
            if item["type"] in ("text", "input_text") and isinstance(item["text"], str):
                parts.append({"type": "text", "text": item["text"]})
            elif item["type"] in ("image_url", "input_image"):
                value = item["image_url"]
                url = value["url"] if isinstance(value, dict) else value
                detail = (value if isinstance(value, dict) else item).get("detail", "auto")
                prefix, _, encoded = url.partition(",")
                if not re.fullmatch(r"data:image/(?:png|jpeg|jpg|webp);base64", prefix):
                    raise ValueError("Expected an embedded image")
                image_ext(base64.b64decode(encoded, validate=True))
                parts.append({"type": "image", "url": url, "detail": detail})
            else:
                raise ValueError("Unknown content part")
    if not any(p.get("text") for p in parts):
        raise ValueError("Missing user text")
    if row.get("type") == "vlm" and not any(p["type"] == "image" for p in parts):
        raise ValueError("Missing user image")
    generate = row.get("type") in IMAGE_CASES or str(req.get("model", "")).startswith("gpt-image-")
    if generate:
        instructions.append("Generate the requested image using the built-in image generation tool.")
    return model, "\n".join(instructions), parts, generate


def image_ext(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB`\x82"):
        return "png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("Invalid image")


def store_image(output, result, item, task, work):
    if item.get("status") not in ("completed", "success"):
        return
    if item.get("result"):
        data = base64.b64decode(item["result"].split(",")[-1], validate=True)
    elif item.get("savedPath"):
        path = Path(item["savedPath"]).resolve(strict=True)
        root = Path(task["env"]["CODEX_HOME"]) / "generated_images" / result["thread_id"]
        if root not in path.parents and work not in path.parents:
            raise ValueError("Unexpected image path")
        data = path.read_bytes()
    else:
        return
    digest = hashlib.sha256(data).hexdigest()
    images = result["images"]
    if any(img["sha256"] == digest for img in images):
        return
    path = output / f"{result['line']:06d}-{len(images) + 1}.{image_ext(data)}"
    with path.open("xb") as stream:
        stream.write(data)
    images.append({"path": path.name, "bytes": len(data), "sha256": digest})


def diagnostic(message) -> Failure | None:
    """Only call on structured errors and process diagnostics, never user/answer text."""
    text = str(message).lower()
    if re.search(r"rate[ _-]?limit|usage[ _-]?limit|quota|bad[ _-]?request|invalid_request|\b429\b", text):
        return None
    if "failed to refresh available models: request timed out" in text:
        return MODELS_TIMEOUT
    if (
        "model_at_capacity" in text
        or "model_capacity" in text
        or re.search(r"\b(?:at capacity|capacity exceeded|no available capacity|over capacity)\b", text)
    ):
        return CAPACITY
    if "proxy authentication failed" in text:
        return PROXY_FAILURE
    if re.search(r"\b(?:status(?:[ _]?code)?|http)\b['\"]?\s*[:=]?\s*401\b", text) or any(
        word in text
        for word in (
            "unauthorized",
            "invalid_token",
            "auth_invalid",
            "auth_missing",
            "invalid_grant",
            "authentication_error",
            "token expired",
            "needs_reauth",
            "authentication failed",
            "invalid authentication",
            "token_expired",
            "token_revoked",
            "refresh_token_reused",
            "refresh token has already been used",
            "reauth_requested",
            "independent_login_required",
            "please sign out and sign in again",
        )
    ):
        return AUTH_FAILURE
    if any(
        word in text
        for word in (
            "proxy authentication required",
            "managed proxy unavailable",
            "proxy connection failed",
            "socks connect error",
            "proxyconnect tcp",
            "failed to connect to proxy",
            "proxy handshake failed",
            "proxy_unavailable",
            "managed runtime did not become ready",
            "managed runtime unavailable",
        )
    ):
        return PROXY_FAILURE
    if any(
        word in text
        for word in (
            "account_deactivated",
            "account_disabled",
            "account_suspended",
            "account_banned",
            "account suspended",
            "account disabled",
            "account is deactivated",
            "account_unavailable",
            "account revoked",
            "account has been disabled",
            "account banned",
            "account has been deactivated",
            "account has been suspended",
            "account is not active",
            "account is unavailable",
            "account_not_found",
            "account_restricted",
            "account_usage_abnormal",
        )
    ):
        return ACCOUNT_UNAVAILABLE
    if any(
        word in text
        for word in (
            "connection reset",
            "connection refused",
            "network is unreachable",
            "stream disconnected",
            "connection timeout",
            "request timed out",
            "streamconnectionfailed",
            "httpconnectionfailed",
            "streamdisconnected",
            "connection closed",
            "connection aborted",
            "operation timed out",
            "unexpected eof",
            "error sending request for url",
        )
    ):
        return TRANSPORT
    return None


def capacity_failure(result):
    """Require a terminal rejection, never just a diagnostic from an interrupted stream."""
    return (
        not result.get("ok")
        and result.get("error_kind") not in NON_RETRYABLE_ERRORS
        and (
            result.get("error") == CAPACITY
            or (
                result.get("error") in ("rpc_error", "turn_failed")
                and result.get("account_issue") == CAPACITY
            )
        )
    )


def capacity_rejection(result):
    """Partial output prevents a replay even if the account must be retired."""
    return capacity_failure(result) and not result.get("answer") and not result.get("images")


def retry_limit(result, normal_limit):
    if capacity_rejection(result):
        return MAX_CAPACITY_RETRIES
    if result.get("error") == CAPACITY or result.get("account_issue") == CAPACITY:
        return 0
    return normal_limit


def replacement_limit(task):
    limit = task.get("max_replacements", MAX_SLOT_REPLACEMENTS)
    if type(limit) is not int or not 0 <= limit <= MAX_SLOT_REPLACEMENTS:
        raise ValueError(f"max-replacements must be between 0 and {MAX_SLOT_REPLACEMENTS}")
    return limit


def account_failure(result, strikes):
    reason = result.get("account_issue")
    if capacity_failure(result):
        return CAPACITY, 0
    if reason == CAPACITY:
        return None, 0
    if reason and reason != TRANSPORT:
        return reason, 0
    if result.get("ok"):
        return None, 0
    if reason == TRANSPORT or (
        result.get("sent")
        and result.get("error") in ("TimeoutError", "EOFError", "BrokenPipeError", "missing_answer")
    ):
        return (TRANSPORT, 0) if strikes + 1 >= TRANSIENT_LIMIT else (None, strikes + 1)
    return None, strikes


class RpcError(ValueError):
    def __init__(self, error):
        self.issue = diagnostic(error)
        super().__init__("CLI RPC error")


def rpc(proc, method, params, request_id, on_event=None):
    payload = {"method": method, "params": params}
    if request_id is not None:
        payload["id"] = request_id
    proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
    proc.stdin.flush()
    if request_id is None:
        return None
    for line in proc.stdout:
        message = json.loads(line)
        if message.get("id") == request_id and "method" not in message:
            if "error" in message:
                raise RpcError(message["error"])
            return message["result"]
        if on_event is not None and "method" in message:
            on_event(message)
    raise EOFError(method)


def initialize_rpc(proc):
    rpc(
        proc,
        "initialize",
        {"clientInfo": {"name": "afs_batch", "version": "1.0.0"}, "capabilities": {"experimentalApi": True}},
        1,
    )
    rpc(proc, "initialized", {}, None)


def capture_usage(result, thread_id, event):
    params = event.get("params")
    if not isinstance(params, dict):
        return
    if event.get("method") == "thread/tokenUsage/updated" and params.get("threadId") == thread_id:
        usage = params.get("tokenUsage")
        total = usage.get("total") if isinstance(usage, dict) else None
        if isinstance(total, dict) and all(type(total.get(k)) is int and total[k] >= 0 for k in TOKEN_FIELDS):
            # Each process owns one ephemeral thread and one turn. Notifications
            # are cumulative snapshots; summing them would double count.
            result[TOKEN_USAGE] = {name: total[key] for key, name in TOKEN_FIELDS.items()}


def execute(proc, task, output, result, work, query):
    model, instructions, parts, generate = query
    result.update(
        model=model,
        input_images=sum(p["type"] == "image" for p in parts),
        images=[],
        sent=False,
        answer="",
        complete=False,
        generate=generate,
    )
    initialize_rpc(proc)
    options = {
        "cwd": str(work),
        "model": model,
        "approvalPolicy": NO_APPROVAL,
        "sandbox": READ_ONLY,
        "ephemeral": True,
        "experimentalRawEvents": generate,
    }
    if instructions:
        options["baseInstructions"] = instructions
    if generate:
        options["developerInstructions"] = (
            "The user requests an actual image. Invoke the built-in image generation tool using the prompt. "
            "Do not substitute a caption or prompt rewrite for the image. Do not use file or shell tools."
        )
    thread = rpc(proc, "thread/start", options, 2)
    tid = result["thread_id"] = thread["thread"]["id"]
    result["response_model"] = thread.get("model")
    if not tid or thread.get("model") != model:
        raise ValueError("Unexpected CLI model")
    result["sent"] = True

    def on_usage_event(event):
        capture_usage(result, tid, event)

    turn = rpc(proc, "turn/start", {"threadId": tid, "input": parts, "model": model}, 3, on_usage_event)["turn"]
    for line in proc.stdout:
        evt = json.loads(line)
        on_usage_event(evt)
        params = evt.get("params", {})
        if params.get("threadId") != tid:
            continue
        if evt.get("method") == "error" and not params.get("willRetry"):
            issue = diagnostic(params.get("error"))
            if issue:
                result["account_issue"] = issue
        if (
            generate
            and params.get("turnId") == turn["id"]
            and (params.get("item") or {}).get("type") == "image_generation_call"
        ):
            store_image(output, result, params["item"], task, work)
        if evt["method"] == "item/completed" and params.get("turnId") == turn["id"]:
            item = params["item"]
            if item["type"] == "agentMessage":
                result["answer"] += item["text"]
            elif item["type"] == "imageGeneration" and generate:
                store_image(output, result, item, task, work)
        elif evt["method"] == "turn/completed" and params["turn"]["id"] == turn["id"]:
            result["complete"] = params["turn"]["status"] == "completed"
            if not result["complete"]:
                error = params["turn"].get("error") or {}
                issue = diagnostic(error)
                if issue:
                    result["account_issue"] = issue
                if issue == CAPACITY and not result["answer"] and not result["images"]:
                    result["error"] = CAPACITY
                else:
                    result["error"] = "turn_failed"
                    tag = error.get("codexErrorInfo")
                    if isinstance(tag, dict):
                        tag = next(iter(tag), None)
                    if isinstance(tag, str) and re.fullmatch(r"[A-Za-z_]{1,50}", tag):
                        result["error_kind"] = tag
            elif not (result["images"] if generate else result["answer"]):
                result["error"] = "missing_image" if generate else "missing_answer"
            return
    raise EOFError("Incomplete turn")


def session(task, output, result, work, query):
    # Clean ephemeral HOME is initialized once by the official managed client.
    # CLI processes share its native login and proxy but never a thread or cwd.
    cmd = [task["cli"], "app-server", "--listen", "stdio://"]
    for option in (
        "features.shell_tool=false",
        "features.goals=false",
        "features.memories=false",
        "features.apps=false",
        "features.plugins=false",
        "features.multi_agent=false",
        'web_search="disabled"',
        "check_for_update_on_startup=false",
        "analytics.enabled=false",
        "features.image_generation=" + str(query[3]).lower(),
    ):
        cmd.extend(["-c", option])
    with subprocess.Popen(
        cmd,
        cwd=work,
        env=task["env"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        expired = threading.Event()

        def drain_diagnostics():
            for line in iter(lambda: proc.stderr.readline(65536), b""):
                text = line.decode("utf-8", "replace")
                if not re.search(r"(?i)\b(error|warn|failed|failure|fatal)\b", text):
                    continue
                issue = diagnostic(text)
                if issue and result.get("account_issue") in (None, TRANSPORT):
                    result["account_issue"] = issue

        diagnostic_reader = threading.Thread(target=drain_diagnostics, daemon=True)
        diagnostic_reader.start()

        def terminate():
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

        def on_timeout():
            expired.set()
            terminate()

        timer = threading.Timer(
            max(0.01, min(task.get("row_timeout", 600), task["deadline"] - time.time())), on_timeout
        )
        timer.start()
        try:
            execute(proc, task, output, result, work, query)
        except (EOFError, BrokenPipeError):
            if expired.is_set():
                raise TimeoutError("Row deadline reached") from None
            raise
        finally:
            timer.cancel()
            with suppress(BrokenPipeError):
                proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                terminate()
                proc.wait()
            diagnostic_reader.join(timeout=2)


def one(task, output, number, line):
    result = {"line": number, "started": time.time(), "ok": False}
    try:
        row = json.loads(line)
        result.update(id=row.get("id"), type=row.get("type"))
        result["request_model"] = row["request"].get("model")
        if time.time() >= task["deadline"]:
            raise TimeoutError
        override = task.get("model")
        if not override and not result["request_model"]:
            override = task.get("fallback_model")
        query = prepare(row, override)
        with tempfile.TemporaryDirectory(prefix="afs-session-") as folder:
            session(task, output, result, Path(folder), query)
        result["ok"] = "error" not in result
    except RpcError as exc:
        result["error"] = "rpc_error"
        if exc.issue:
            result["account_issue"] = exc.issue
    except (
        ValueError,
        TypeError,
        AttributeError,
        OSError,
        KeyError,
        EOFError,
        subprocess.SubprocessError,
    ) as exc:
        result["error"] = type(exc).__name__
    result["finished"] = time.time()
    return result


Incomplete = Literal[
    "TimeoutError", "EOFError", "turn_failed", "missing_image", "missing_answer", "BrokenPipeError"
]
INCOMPLETE = frozenset(get_args(Incomplete))


def attach_identity(result, line):
    # A slot can time out or stop before the CLI receives the question.
    if "id" not in result:
        with suppress(ValueError, AttributeError):
            row = json.loads(line)
            result.update(id=row.get("id"), type=row.get("type"))
    return result


def attempt_row(task, output, number, line, worker=None):
    """The initial call and retries occupy one worker, always using fresh CLI threads."""
    used = task.get("prior_attempts", {}).get(str(number), 0)
    maximum = task.get("max_retries", 0)
    if used > maximum:
        raise ValueError("No retry budget for this line")
    previous = None
    while True:
        result = (worker.attempt if worker else one)(task, output, number, line)
        if (
            previous is not None
            and result.get("sent") is False
            and not result.get("thread_id")
            and result.get("error") in (NO_SLOT, "TimeoutError")
        ):
            return previous
        attach_identity(result, line)
        used += 1
        result["attempt"] = used
        if previous is not None:
            result["previous"] = previous
        if (
            result["ok"]
            or (worker and worker.disabled)
            or (capacity_rejection(result) and not result.get("replacement_allowed"))
            or (result.get("error") not in INCOMPLETE and not result.get("replacement_allowed"))
            or result.get("images")
            or used > retry_limit(result, maximum)
            or time.time() >= task["deadline"]
            or (not result.get("replacement_allowed") and result.get("error_kind") in NON_RETRYABLE_ERRORS)
        ):
            return result
        previous = result


def session_limit(options, override=None):
    """One managed device per slot, or one shared device in legacy mode."""
    limit = options.get("slot_max_sessions", DEFAULT_SLOT_MAX_SESSIONS) if override is None else override
    if type(limit) is not int or limit < 1:
        raise ValueError("Session limit must be a positive integer")
    return limit


def records(task, path, output, selected=None, *, on_complete=None, admissions=None):
    # Bound submissions, too. Queuing the whole input keeps all base64 payloads alive.
    workers = task.get("workers", [None])
    per_device = session_limit(task)
    limit = max(1, (admissions.capacity if admissions is not None else len(workers)) * per_device)
    active = Counter()
    pending = {}
    next_index = 0
    with (
        tempfile.TemporaryDirectory(prefix="batch-order-") as folder,
        path.open("rb") as stream,
        ThreadPoolExecutor(max_workers=limit) as pool,
    ):
        # Retain out-of-order answers in private temporary files. A slow earlier
        # turn must not block submission to the remaining free slots.
        spool = Path(folder)
        rows = enumerate(
            (
                (n, line)
                for n, line in enumerate(stream, 1)
                if line.strip() and (selected is None or n in selected)
            )
        )
        queued = next(rows, None)
        while True:
            changed = None
            if admissions is not None:
                workers, changed = admissions.ready_state()
            # Give each device one row before filling its next position. Rebuild
            # capacity after completions so a disabled slot leaves no stale tickets.
            idle = deque(workers)
            while idle and queued is not None:
                worker = idle.popleft()
                if active[worker] >= per_device:
                    continue
                if worker is not None and (worker.disabled or getattr(worker, "draining", False)):
                    continue
                index, (number, line) = queued
                pending[pool.submit(attempt_row, task, output, number, line, worker)] = (index, worker)
                queued = next(rows, None)
                active[worker] += 1
                if active[worker] < per_device:
                    idle.append(worker)
            if not pending and (changed is None or queued is None):
                # No consumer left: preserve explicit unsent rows, never reuse an
                # uncertain assignment or silently execute as the coordinator.
                while queued is not None:
                    _, (number, line) = queued
                    record = {"line": number, "ok": False, "sent": False, "error": NO_SLOT}
                    attach_identity(record, line)
                    if on_complete is not None:
                        on_complete(record)
                    yield record
                    queued = next(rows, None)
                break
            wait_for = (*pending, changed) if changed is not None and queued is not None else pending
            done, _ = wait(wait_for, return_when=FIRST_COMPLETED)
            done.discard(changed)
            for future in done:
                index, worker = pending.pop(future)
                result = future.result()
                if on_complete is not None:
                    on_complete(result)
                (spool / str(index)).write_bytes(json.dumps(result).encode())
                active[worker] -= 1
            while (current := spool / str(next_index)).exists():
                yield json.loads(current.read_bytes())
                current.unlink()
                next_index += 1


def answer_file(root, result):
    """Treat the input ID as data, never as a relative path."""
    line = result["line"]
    if type(line) is not int or line < 1:
        raise ValueError("Invalid result line")
    identity = result.setdefault("id", None)
    stem = str(identity) if type(identity) in (str, int) else ""
    name = stem + ".json"
    if not stem or re.search(r"[/\\\x00-\x1f]", stem) or len(name.encode("utf-8")) > 255:
        return root / "_unmapped" / f"{line:06d}.json"
    path = root / name
    if path.exists():
        return root / "_duplicates" / f"{line:06d}" / name
    return path


def write_answer(root, record):
    """Atomically publish a final answer without changing the raw attempt history."""
    result = dict(record)
    result.pop("previous", None)
    path = answer_file(root, result)
    path.parent.mkdir(parents=True, exist_ok=True)
    answer = result.get("answer")
    if isinstance(answer, str) and answer.lstrip().startswith(("{", "[")):
        # Keep normal prose and malformed JSON verbatim. The JSONL
        # remains the exact original for structured answers as well.
        with suppress(ValueError, RecursionError):
            structured = json.loads(answer)
            json.dumps(structured, ensure_ascii=False, allow_nan=False).encode("utf-8")
            result["answer"] = structured
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as dest:
        json.dump(result, dest, ensure_ascii=False, allow_nan=False, indent=2)
        dest.write("\n")
        dest.flush()
        os.fsync(dest.fileno())
    Path(dest.name).replace(path)
    return path


def validate_total_sessions(summary):
    limit = summary.get(TOTAL_MAX_SESSIONS_FIELD)
    if type(limit) is not int or limit < 1:
        raise ValueError(f"Missing or invalid {TOTAL_MAX_SESSIONS_FIELD}")
    if max(summary.get("peak", 0), summary.get("all_attempts_peak", 0)) > limit:
        raise ValueError("Concurrent session limit exceeded")


def verify(output, expected, slot_max_sessions=None):
    seen = set()
    all_threads = set()
    errors, types = Counter(), Counter()
    intervals = []
    count = images = sent = 0
    digest = hashlib.sha256()
    with (output / RESULTS).open("rb") as stream:
        for line in stream:
            digest.update(line)
            result = json.loads(line)
            count += 1
            types[result.get("type") or "null"] += 1
            sent += int(result.get("sent", False))
            if not result["ok"]:
                errors[result["error"]] += 1
            if result.get("thread_id"):
                seen.add(result["thread_id"])
            attempt = result
            while attempt:
                if attempt.get("thread_id"):
                    if attempt["thread_id"] in all_threads:
                        raise ValueError("Reused CLI thread")
                    all_threads.add(attempt["thread_id"])
                    slot = attempt.get("slot")
                    if slot_max_sessions is not None and (type(slot) is not int or slot < 1):
                        raise ValueError("Missing session slot")
                    intervals.extend([(attempt["started"], 1, slot), (attempt["finished"], -1, slot)])
                attempt = attempt.get("previous")
            for img in result.get("images", []):
                raw = (output / img["path"]).read_bytes()
                if hashlib.sha256(raw).hexdigest() != img["sha256"]:
                    raise ValueError("Image digest mismatch")
                image_ext(raw)
                images += 1
    active = peak = 0
    by_slot, peaks = Counter(), Counter()
    for _, diff, slot in sorted(intervals, key=lambda item: item[:2]):
        active += diff
        peak = max(peak, active)
        if slot_max_sessions is not None:
            key = str(slot)
            by_slot[key] += diff
            peaks[key] = max(peaks[key], by_slot[key])
            if peaks[key] > slot_max_sessions:
                raise ValueError("Per-slot session limit exceeded")
    if count != expected:
        raise ValueError("Result count mismatch")
    return {
        "rows": count,
        "by_type": types,
        "failed": sum(errors.values()),
        "errors": errors,
        "sent": sent,
        "threads": len(seen),
        "peak": peak,
        **({"slot_peaks": dict(peaks)} if slot_max_sessions is not None else {}),
        "images": images,
        "answers_sha256": digest.hexdigest(),
    }


class ManagedWorker:
    """Stop new admissions and drain the current lease before switching accounts."""

    def __init__(self, task):
        self.task = task
        self.disabled = False
        self.current = None
        self.strikes = 0
        self.condition = threading.Condition()
        self.active = 0
        self.draining = False
        self.audit = {"attempts": 0, "replacements": 0}

    def can_replace(self):
        return (
            self.audit["replacements"] < replacement_limit(self.task) and time.time() < self.task["deadline"]
        )

    def failure_reason(self, result):
        reason, self.strikes = account_failure(result, self.strikes)
        return reason

    def begin(self):
        with self.condition:
            self.condition.wait_for(lambda: self.disabled or not self.draining)
            if self.disabled:
                return None
            if time.time() >= self.task["deadline"]:
                self.disabled = True
                self.condition.notify_all()
                return None
            if self.current is None:
                try:
                    self.acquire()
                except Exception:
                    # Fence this device before dropping the admission lock.
                    self.disabled = True
                    self.condition.notify_all()
                    raise
                if self.disabled:
                    return None
            self.active += 1
            return self.current

    def finish(self, lease, result):
        with self.condition:
            self.active -= 1
            if result.get("error") == SLOT_UNCONFIRMED:
                self.disabled = True
                self.condition.notify_all()
                return
            self.audit["attempts"] += 1
            reason = self.failure_reason(result)
            if reason:
                lease.setdefault("reason", reason)
            if not lease.get("reason") or self.disabled:
                return
            # Stop admission on this lease. The last in-flight call releases
            # exactly once, before any retry can acquire another account.
            self.draining = True
            if self.active:
                self.condition.wait_for(lambda: self.disabled or self.current is not lease)
            else:
                try:
                    self.retire(True)
                    if not self.can_replace():
                        self.disabled = True
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    EOFError,
                    subprocess.SubprocessError,
                ) as exc:
                    self.audit["error"] = type(exc).__name__
                    self.disabled = True
                finally:
                    self.strikes = 0
                    self.draining = False
                    self.condition.notify_all()
            if reason:
                result["replacement_allowed"] = not self.disabled
