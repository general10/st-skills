"""Exercise the SDK boundary and real sandbox agent without cloud resources."""

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import afs_runtime as programs
import afs_sessions as core
import afs_slots as slots
import ags_agent as agent
import ags_batch as ags
import pytest


def config_file(tmp_path, suffix=".toml"):
    source = tmp_path / "questions set.jsonl"
    source.write_text('{"id": "a", "request": {"prompt": "hello"}}\n' * 12)
    file = tmp_path / ("config" + suffix)
    values = {
        "CODEX_PERSONAL_KEY": "synthetic-pool=one",
        "E2B_API_KEY": "synthetic-ags#two",
        "E2B_DOMAIN": "ap-beijing.tencentags.com",
        "AGS_TEMPLATE": "codex-data-process",
        "JSONL_PATH": source.name,
        "CODEX_MANAGED_URL": "https://pool.invalid",
    }
    file.write_text(
        "# Example\n"
        + "".join(
            f"{key}={json.dumps(value) if suffix == '.toml' else value}\n" for key, value in values.items()
        )
    )
    file.chmod(0o600)
    return file


@pytest.mark.parametrize("suffix", [".toml", ".env"])
def test_options_and_domain(tmp_path, monkeypatch, capsys, suffix):
    config = config_file(tmp_path, suffix)
    config.chmod(0o644)
    for name in ags.REQUIRED:
        monkeypatch.setenv(name, "wrong")
    args, creds = ags.load_config(config)
    assert creds.pool == "synthetic-pool=one" and creds.sdk == "synthetic-ags#two"
    assert "synthetic" not in repr(creds) + repr(args)
    assert args.slot_max_sessions == 5 and args.sandboxes == 1 and args.slots == 5
    assert args.sandbox_timeout == 86400 and args.input == tmp_path / "questions set.jsonl"
    assert args.domain == "ap-beijing.tencentags.com" and args.template == "codex-data-process"
    assert ags.main(["--config", str(config), "--check"]) == 0
    preview = capsys.readouterr().out
    assert "total_limit=25" in preview and str(tmp_path / "questions set-answers-") in preview
    assert "synthetic" not in preview
    with config.open("a") as file:
        file.write('SANDBOXES=2\nSLOTS=3\nSLOT_MAX_SESSIONS=4\nOUTPUT_DIR="results"\n')
    assert ags.main(["--config", str(config), "--check"]) == 0
    preview = capsys.readouterr().out
    assert "total_limit=24" in preview and str(tmp_path / "results") in preview
    assert not (tmp_path / "results").exists()
    assert ags.allocation(4, 2, 3) == [2, 2]
    assert ags.allocation(1, 2, 3) == [1]


def test_invalid_domain():
    for bad in ("http://ags.example", "ags.example/path", "https://secret@ags.example", "a.test:8000", ""):
        with pytest.raises(ValueError):
            ags.domain_name(bad)
    assert ags.domain_name("https://ags.example/") == "ags.example"


def test_summary_tracks_elapsed_time_and_all_attempts():
    timing = ags.BatchTiming(started=100)
    timing.observe({"sent": False})
    assert timing.report()["session_span_seconds"] is None
    timing.observe({"thread_id": "b", "started": 130, "finished": 146,
                    "previous": {"thread_id": "a", "started": 110, "finished": 120}})
    timing.observe({"thread_id": "c", "started": 116, "finished": 143})
    report = timing.report(150, "local_file_times")
    assert report["duration_seconds"] == 50 and report["session_span_seconds"] == 36
    assert report["started_at"] < report["first_session_at"] < report["last_session_at"] < report["finished_at"]


@pytest.mark.parametrize(("values", "resets", "basis", "used"), [
    ([0, 0, 0], [5000, 5000, 5000], "measured", 0),
    ([0, 0, 0], [5000, 5019, 5018], "estimated", 0),
    ([7, 9, 12], [5000, 5019, 5019], "estimated", 5),
    ([7, 9, 12], [5000, 5000, 5000], "measured", 5),
    ([7, None, 12], [5000, 5000, 5000], "unavailable", None),
    ([7, 5, 12], [5000, 5000, 5000], "unavailable", None),
    ([7, 9, 12], [699, 701, 701], "unavailable", None),
    ([7, 9, 12], [5000, 605000, 605000], "unavailable", None),
])
def test_weekly_usage_across_all_samples(values, resets, basis, used):
    def sample(i):
        window = {"used_percent": values[i], "resets_at": resets[i]}
        return {"observed_at": 100 + 300 * i, "windows": {"week": window} if values[i] is not None else {}}

    lease = {"slot": 1, "account_tag": "tag", "before": sample(0), "after": sample(2),
             "samples": [{"snapshot": sample(1)}]}
    result, = ags.weekly_usage([lease])
    assert result["duration_seconds"] == 600 and result["sample_count"] == 3 and result["periodic_samples"] == 1
    metric = result["windows"]["week"]
    assert metric["basis"] == basis and metric["used_percentage_points"] == used
    if used is not None:
        assert type(metric["used_percentage_points"]) is int


@pytest.mark.parametrize("suffix", [".toml", ".env"])
def test_inputs_complete_and_no_secret_leak(tmp_path, monkeypatch, suffix):
    config = config_file(tmp_path, suffix)
    initial = config.read_text()
    for key in ags.REQUIRED:
        monkeypatch.setenv(key, "should-not-fallback")
        config.write_text("\n".join(s for s in initial.splitlines() if not s.startswith(key + "=")))
        with pytest.raises(ValueError, match=key) as exc:
            ags.load_config(config)
        assert "synthetic" not in str(exc.value)
    for malformed in ('E2B_API_KEY="private"', "SLOTS=0", "SLOTS=true", "SLOTT=4", 'PROXY_MODE="oops"'):
        config.write_text(initial + malformed + "\n")
        with pytest.raises(ValueError) as exc:
            ags.main(["--config", str(config), "--check"])
        assert "synthetic" not in str(exc.value)
    with pytest.raises(SystemExit):
        ags.arguments([])


def test_five_fields_use_admin_endpoint_and_config_relative_path(tmp_path, monkeypatch):
    config = config_file(tmp_path)
    config.write_text(config.read_text().split("CODEX_MANAGED_URL")[0])
    monkeypatch.setattr(ags, "SETTINGS", tmp_path)
    (tmp_path / "platform.url").write_text("https://trusted.invalid")
    monkeypatch.setenv("CODEX_MANAGED_URL", "https://other.invalid")
    settings, _ = ags.load_config(config)
    assert settings.platform == "https://trusted.invalid"
    assert settings.input.parent == config.parent


class Files:
    def __init__(self, root):
        self.root = root
        self.auth = {}
        self.interrupt = True

    def path(self, path, user):
        parent = Path(path).parent.name
        assert self.auth[parent] == user
        return self.root / parent / Path(path).name

    def exists(self, path, *, user, **opts):
        return self.path(path, user).exists()

    def read(self, path, *, user, format, **opts):
        assert format == "bytes"
        return self.path(path, user).read_bytes()

    def write(self, path, data, *, user, **opts):
        assert b"synthetic-pool" not in data and b"synthetic-ags" not in data
        self.path(path, user).write_bytes(data)

    def rename(self, source, destination, *, user, **opts):
        p = self.path(source, user)
        outgoing = json.loads(p.read_bytes().split(b"\n", 1)[1])
        if outgoing["op"] == slots.INIT:
            assert "api_key" not in outgoing["config"]
        p.rename(self.path(destination, user))
        if self.interrupt and outgoing["op"] == slots.ROW:
            self.interrupt = False
            raise ConnectionError("lost publication acknowledgement")

    def remove(self, path, *, user, **opts):
        self.path(path, user).unlink()


class FakeBox:
    def __init__(self, root, name):
        root.mkdir()
        self.sandbox_id = name
        self.files = Files(root)
        self.commands = self
        self.users = set()
        self.killed = False
        self.threads = []
        self.network_samples = 0
        self.published = []

    def run(self, cmd, **opts):
        assert "synthetic-pool" not in cmd and "synthetic-ags" not in cmd
        if cmd.startswith(("groupadd ", "mkdir -m 700 ")):
            folder = Path(cmd.split()[-1]).name
            self.files.auth[folder] = opts.get("user")
            (self.files.root / folder).mkdir()
            return
        if cmd.startswith("chgrp "):
            assert opts["user"] == "root" and "chmod 0440" in cmd
            return
        if cmd.startswith("rm -f -- "):
            pattern = Path(cmd.split()[-1])
            for chunk in (self.files.root / pattern.parent.name).glob(pattern.name):
                chunk.unlink(missing_ok=True)
            return
        if "chown -hR" in cmd:
            assert opts["user"] == "root" and "chmod -R a=rX" in cmd
            self.published.append(cmd)
            return
        if cmd.startswith("install -d"):
            assert opts["user"] == "root" and "/opt/ags-" in cmd
            return
        if cmd == "cat /proc/net/dev":
            self.network_samples += 1
            n = self.network_samples
            return SimpleNamespace(stdout=f"lo: {500 * n} 0 0 0 0 0 0 0 {500 * n}\neth0: {100 * n} 0 0 0 0 0 0 0 {40 * n}\n")
        if not opts.get("background"):
            folder = Path(cmd.split()[-1]).name
            user = cmd.split(" -o ")[1].split()[0] if "useradd" in cmd else None
            assert (opts.get("user") == "root") == bool(user)
            self.users.add(user)
            self.files.auth[folder] = user
            (self.files.root / folder).mkdir()
            return
        folder = Path(opts["cwd"]).name
        assert self.files.auth[folder] == opts.get("user")
        assert opts["envs"] == {agent.POOL_ENV: "synthetic-pool"}
        target = self.files.root / folder
        assert {f.name for f in target.iterdir()} == set(ags.SOURCES)
        thread = threading.Thread(
            target=agent.serve, args=(target, opts["envs"][agent.POOL_ENV], time.time() + 15), daemon=True
        )
        self.threads.append(thread)
        thread.start()
        return SimpleNamespace(pid=len(self.threads), disconnect=lambda: None)

    def kill(self):
        self.killed = True
        return True


class FakeSDK:
    def __init__(self, root):
        self.root = root
        self.boxes = {}
        self.connects = []
        self.lock = threading.Lock()

    def create(self, *, template, timeout, **opts):
        assert template == "from-input" and timeout == 86400
        assert opts == {"api_key": "synthetic-ags", "domain": "ags.example", "debug": False}
        with self.lock:
            name = f"fake-{len(self.boxes)}"
            result = FakeBox(self.root / name, name)
            self.boxes[name] = result
            return result

    def connect(self, identity, **opts):
        self.connects.append(identity)
        return self.boxes[identity]


def setup_fixture(tmp_path, monkeypatch, n):
    sdk = FakeSDK(tmp_path)
    source = tmp_path / "in.jsonl"
    source.write_text(
        "".join(
            json.dumps({"id": f"item_{x}", "type": "text", "request": {"prompt": "q"}}) + "\n"
            for x in range(1, n + 1)
        )
    )
    options = {"api_key": "synthetic-ags", "domain": "ags.example", "debug": False}
    task = {
        "api_key": "synthetic-pool",
        "job": "abc",
        "platform": "https://pool.invalid",
        "slot_max_sessions": 5,
        "template": "from-input",
        "deadline": time.time() + 30,
        "row_timeout": 5,
        "sandbox_timeout": 86400,
        "max_retries": 0,
        "max_replacements": 2,
        "slot_port_base": 18100,
    }
    state = SimpleNamespace(active={}, leases=[], released=[], invocations=[])
    monkeypatch.setattr(slots, "snapshot", lambda task, required=0: dict(state.active))
    monkeypatch.setattr(agent, "POLL_INTERVAL", 0.005)
    monkeypatch.setattr(agent, "preflight", lambda task: None)
    monkeypatch.setattr(agent, "DEPENDENCIES", ())

    @contextmanager
    def device(t, audit):
        assert t["api_key"] == "synthetic-pool" and t["slot_max_sessions"] == 5
        tag = str(len(state.leases) + 1)
        state.leases.append((t["slot"], t["port"]))
        audit.update(account_tag=tag, device_tag=core.account_tag(t, tag), upstream_tag=tag)
        state.active[tag] = {"device_count": 1, "devices": [{"device_id": tag}]}
        try:
            yield t
        finally:
            state.released.append((tag, audit.get("abnormal")))
            del state.active[tag]
            audit["released"] = True

    monkeypatch.setattr(core, "device", device)
    return sdk, options, task, source, state


@pytest.mark.parametrize("sizes", [[5], [2, 2], [8]])
def test_real_file_queue(tmp_path, monkeypatch, sizes):
    peak = sum(sizes) * 5
    rows = peak + 2
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, rows)
    barrier = threading.Barrier(peak, timeout=12)
    first_dispatched = threading.Event()
    setup = ags.SandboxSlot.setup

    def delayed_setup(slot):
        if slot.number != 1:
            assert first_dispatched.wait(timeout=5), "Later slots cannot be needed to dispatch the first row"
        setup(slot)

    monkeypatch.setattr(ags.SandboxSlot, "setup", delayed_setup)

    def one(runtime, out, n, raw):
        row = json.loads(raw)
        state.invocations.append(n)
        start = time.time()
        if runtime["slot"] == 1:
            first_dispatched.set()
        if n <= peak:
            barrier.wait()
        return {
            "line": n,
            "id": row["id"],
            "ok": True,
            "sent": True,
            "type": "text",
            "answer": '{"score":3}',
            "thread_id": f"thread_{n}",
            "started": start,
            "finished": time.time(),
        }

    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    result = ags.run_batch(sdk, opts, task, source, output, sizes, *ags.inspect_input(source))
    assert result["released"] and result["rows"] == rows and not result["failed"]
    assert result["timing"]["duration_seconds"] >= result["timing"]["session_span_seconds"] > 0
    assert result["timing"]["finished_at"] and "weekly_quota_usage" in result
    assert result["peak"] == result["total_max_sessions"] == peak
    assert set(result["slot_peaks"].values()) == {5}
    assert sorted(state.invocations) == list(range(1, rows + 1))
    assert len(state.leases) == len(state.released) == sum(sizes) and not state.active
    assert sorted(x[1] for x in state.leases) == sorted(18100 + i for size in sizes for i in range(size))
    assert all(box.killed and len(box.users) == sizes[0] for box in sdk.boxes.values())
    assert set(sdk.connects) == set(sdk.boxes)
    assert json.loads((output / ags.IDS).read_text()) == []
    assert set(json.loads((output / "created_sandbox_ids.json").read_text())) == set(sdk.boxes)
    assert len(list((output / core.BY_ID).glob("*.json"))) == rows
    assert json.loads((output / core.BY_ID / "item_2.json").read_text())["answer"] == {"score": 3}
    for f in output.rglob("*"):
        if f.is_file():
            assert b"synthetic-pool" not in f.read_bytes() and b"synthetic-ags" not in f.read_bytes()


def test_share_programs_once_per_sandbox_before_dispatch(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 4)
    original = core.device
    initialized = {}

    @contextmanager
    def device(config, audit):
        slot = config["slot"]
        shared, staging = config[programs.SHARED], config[programs.STAGING]
        initialized[slot] = (shared, staging)
        audit[programs.STAGED] = list(staging)
        with original(config, audit) as runtime:
            yield runtime

    def one(runtime, out, n, raw):
        assert any(box.published for box in sdk.boxes.values())
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "device", device)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [2, 2], *ags.inspect_input(source))
    assert not report["failed"] and report["released"] and len(state.released) == 4
    assert all(len(box.published) == 1 for box in sdk.boxes.values())
    for first in (1, 3):
        shared, staging = initialized[first]
        assert not shared and set(staging) == set(programs.COMPONENTS)
        assert initialized[first + 1] == (staging, {})
    assert initialized[1][1] != initialized[3][1]


def test_shared_cli_survives_failed_managed_install(tmp_path, monkeypatch):
    native = tmp_path / programs.NATIVE
    native.mkdir()
    calls = []

    def install(root):
        calls.append(root)
        cli = root / "bin/codex"
        cli.parent.mkdir()
        cli.write_text(f"#!/bin/sh\necho codex-cli {programs.VERSION}\n")
        cli.chmod(0o755)
        return programs.verify_cli(root)

    monkeypatch.setattr(programs, "install", install)
    seed = {programs.NATIVE: str(native)}
    audit = {}
    first = programs.prepare_cli({programs.STAGING: seed}, tmp_path, audit)
    assert audit[programs.STAGED] == [programs.NATIVE]
    for _ in range(4):
        assert programs.prepare_cli({programs.SHARED: seed}, tmp_path, {}) == first
    assert calls == [native]
    first.write_text("#!/bin/sh\necho wrong\n")
    with pytest.raises(ValueError, match="version"):
        programs.prepare_cli({programs.SHARED: seed}, tmp_path, {})


def test_publish_only_verified_program_files(tmp_path):
    release = tmp_path / "release"
    shared = tmp_path / "shared"
    release.mkdir()
    shared.mkdir()
    for name in (core.MANAGED_BINARY, "gost", "config.json", "auth.json", "pool.key"):
        (release / name).write_text(name)
    client = tmp_path / core.MANAGED_BINARY
    client.symlink_to(release / client.name)
    audit = {}
    programs.stage_managed({programs.STAGING: {programs.MANAGED: str(shared)}}, client, audit)
    assert audit[programs.STAGED] == [programs.MANAGED]
    assert {p.name for p in shared.iterdir()} == {core.MANAGED_BINARY, "gost"}
    assert all(p.read_text() == p.name and not p.is_symlink() for p in shared.iterdir())


def test_one_box_abnormal_replacement_and_incremental_download(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 2)
    output = tmp_path / "out"
    quota_samples = iter([10, 12, 7, 8])

    def quota(runtime):
        assert state.active  # Both samples are taken while a device owns the account.
        percent = next(quota_samples)
        resets = 2_000_000_000 if percent != 8 else 2_000_604_800
        response = {"rateLimitsByLimitId": {"codex": {"secondary": {
            "windowDurationMins": 10080, "usedPercent": percent, "resetsAt": resets,
        }}}}
        return {"status": "measured", "windows": agent.weekly_windows(response)}

    monkeypatch.setattr(agent, "read_weekly_quota", quota)

    def one(runtime, out, n, raw):
        state.invocations.append(n)
        denied = len(state.invocations) == 1
        t = time.time()
        return {
            "line": n,
            "id": json.loads(raw)["id"],
            "type": "text",
            "ok": not denied,
            "sent": True,
            "thread_id": str(len(state.invocations)),
            "model": "fixture",
            core.TOKEN_USAGE: {"total_tokens": 7 if denied else 13},
            "started": t,
            "finished": time.time(),
            **({"error": "capacity", "account_issue": "capacity"} if denied else {"answer": "OK"}),
        }

    monkeypatch.setattr(core, "one", one)
    task["slot_max_sessions"] = 1
    # Use this test's sequential queue while keeping the same fake device contract.
    first = core.device
    monkeypatch.setattr(core, "device", lambda t, a: first({**t, "slot_max_sessions": 5}, a))
    result = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    assert result["failed"] == 0 and result["released"] and result["replacements"] == 1
    # Preloaded rows are independent. Whichever one arrived first was
    # rejected before generation. Both must finish on the replacement.
    assert len(state.invocations) == 3 and sorted(state.invocations[1:]) == [1, 2]
    assert len(list((output / core.BY_ID).glob("*.json"))) == 2
    recovered = json.loads((output / ags.RECEIPTS / f"{state.invocations[0]:09d}.json").read_text())
    assert recovered["previous"]["error"] == core.CAPACITY and recovered["attempt"] == 2
    assert state.released == [("1", True), ("2", False)]
    assert next(iter(sdk.boxes.values())).users == {None}
    assert result["model_usage"]["by_model"] == {"fixture": {"total_tokens": 33}}
    first, second = result[agent.WEEKLY_QUOTA]
    assert first["deltas"]["codex:secondary"]["used_percentage_points"] == 2
    reset = second["deltas"]["codex:secondary"]
    assert reset["status"] == "window_changed" and reset["used_percentage_points"] is None
    assert result[ags.NETWORK_USAGE]["received_bytes"] == 100
    assert result[ags.NETWORK_USAGE]["sent_bytes"] == 40


@pytest.mark.parametrize("extra_binding", [False, True])
def test_existing_accounts_are_not_batch_leases(tmp_path, monkeypatch, extra_binding):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 1)
    original = {"binding_epoch": 4, "device_count": 1, "devices": []}
    state.active["before"] = original.copy()

    def one(runtime, out, n, raw):
        assert runtime[core.PROTECTED_ACCOUNTS] == ["before"]
        if extra_binding:
            state.active["before"]["device_count"] += 1
        return {"line": n, "id": json.loads(raw)["id"], "type": "text", "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert report["rows"] == 1 and not report["failed"] and report["preexisting_accounts"] == 1
    assert report["released"] is not extra_binding
    assert state.released == [("1", False)] and set(state.active) == {"before"}
    assert state.active["before"]["device_count"] == 1 + extra_binding


def test_insufficient_remaining_capacity_stops_before_creation(tmp_path, monkeypatch):
    with monkeypatch.context() as local:
        sdk, opts, task, source, _ = setup_fixture(tmp_path, local, 2)
    data = {"enabled": True, "policy": {"max_accounts": 2}, "items": [{"account_id": "other"}]}
    monkeypatch.setattr(core, "pool_fetch", lambda *_: json.dumps({"data": data}))
    assert len(slots.snapshot(task, required=1)) == 1
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [2], *ags.inspect_input(source))
    assert not sdk.boxes and report["error"] == "ValueError" and report["pending"] == 2
    assert report["released"]


def test_initialization_failure_closes_resources(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 2)
    monkeypatch.setattr(agent, "DEPENDENCIES", ("fake-not-available",))
    result = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [2], *ags.inspect_input(source))
    assert result["pending"] == 2 and result["error"] == "RuntimeError"
    assert result["timing"]["finished_at"] and result["timing"]["session_span_seconds"] is None
    assert result["initialization_failed"] == 2 and result["released"]
    assert not state.invocations and next(iter(sdk.boxes.values())).killed


def test_bootstrap_timeout_retries_before_first_claim(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 1)
    monkeypatch.setattr(core, "SERVICE_RETRY_SECONDS", 0)
    original = ags.SandboxSlot.start_agent
    directories = []

    def bootstrap(slot):
        directories.append(slot.directory)
        if len(directories) == 1:
            raise TimeoutError
        original(slot)

    def one(runtime, out, n, raw):
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(ags.SandboxSlot, "start_agent", bootstrap)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert report["initialization_retries"] == 1 and len(set(directories)) == 2
    assert report["rows"] == 1 and report["released"] and len(state.leases) == 1


@pytest.mark.parametrize("failures", [1, 10, 11])
def test_before_claim_retry_limit_and_fresh_agent_context(tmp_path, monkeypatch, failures):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 1)
    task["max_replacements"] = 0
    monkeypatch.setattr(core, "SERVICE_RETRY_SECONDS", 0)
    original = core.device
    calls = []

    @contextmanager
    def device(config, audit):
        calls.append(config["slot"])
        if len(calls) <= failures:
            audit[core.SETUP_UNBOUND] = True
            raise RuntimeError("CLI unavailable")
        with original(config, audit) as runtime:
            yield runtime

    def one(runtime, out, n, raw):
        state.invocations.append(n)
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "device", device)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert report["initialization_retries"] == min(failures, 10)
    assert calls == [1] * min(failures + 1, 11)
    assert report["replacements"] == 0 and report["released"] and report["created"] == 1
    assert state.invocations == ([1] if failures <= 10 else [])
    assert len(state.released) == len(state.invocations)
    assert report["pending"] == int(failures > 10)


@pytest.mark.parametrize("mode", ["released", "uncertain", "still_bound", "no_replacements"])
def test_setup_release_required_before_reinitialization(tmp_path, monkeypatch, mode):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 1)
    monkeypatch.setattr(core, "SERVICE_RETRY_SECONDS", 0)
    if mode == "no_replacements":
        task["max_replacements"] = 0
    original = core.device
    calls = []

    @contextmanager
    def device(config, audit):
        calls.append("init")
        if len(calls) == 1:
            audit.update(account_tag="old", upstream_tag="old", released=mode != "uncertain")
            if mode in ("uncertain", "still_bound"):
                state.active["old"] = {"device_count": 1, "devices": []}
            calls.append("release")
            raise RuntimeError("Proxy check failed")
        assert "old" not in state.active
        with original(config, audit) as runtime:
            yield runtime

    def one(runtime, out, n, raw):
        calls.append("row")
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "device", device)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert calls == ["init", "release"] + (["init", "row"] if mode == "released" else [])
    assert report["replacements"] == report["initialization_retries"] == int(mode == "released")
    assert report["released"] == (mode in ("released", "no_replacements"))
    assert report["pending"] == int(mode != "released")


def test_failed_initialization_yields_to_other_slots(tmp_path, monkeypatch):
    sdk, opts, task, source, _ = setup_fixture(tmp_path, monkeypatch, 2)
    monkeypatch.setattr(core, "SERVICE_RETRY_SECONDS", 0)
    original = core.device
    calls = []
    resumed = threading.Event()

    @contextmanager
    def device(config, audit):
        calls.append(config["slot"])
        if len(calls) == 1:
            audit[core.SETUP_UNBOUND] = True
            raise RuntimeError("Connection lost before registration")
        if len(calls) == 3:
            resumed.set()
        with original(config, audit) as runtime:
            yield runtime

    def one(runtime, out, n, raw):
        assert resumed.wait(3)
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "device", device)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [2], *ags.inspect_input(source))
    assert calls == [1, 2, 1]
    assert report["initialization_retries"] == 1 and report["initialization_failed"] == 0
    assert report["rows"] == 2 and not report["failed"] and report["released"]


def test_weekly_quota_publishes_periodic_increment(tmp_path, monkeypatch):
    published = threading.Event()
    bucket = "codex:secondary"
    windows = iter([24, 27, 28])
    original_reply = agent.reply

    def read_quota(runtime):
        return {"windows": {bucket: {"used_percent": next(windows), "resets_at": 2_000_000_000}}}

    def publish(folder, token, data):
        original_reply(folder, token, data)
        if data["samples"]:
            assert data["samples"][0]["deltas"][bucket]["used_percentage_points"] == 3
            published.set()

    monkeypatch.setattr(agent, "QUOTA_SAMPLE_INTERVAL", 0.1)
    monkeypatch.setattr(agent, "read_weekly_quota", read_quota)
    monkeypatch.setattr(agent, "reply", publish)
    audit = {"account_tag": "tag"}
    with agent.track_weekly_quota(tmp_path, {}, audit):
        assert published.wait(timeout=3)
    quota = json.loads((tmp_path / f"{agent.WEEKLY_QUOTA}{agent.RESPONSE}").read_bytes().split(b"\n", 1)[1])
    assert quota["account_tag"] == "tag"
    assert quota["last_interval"][bucket]["used_percentage_points"] == 1
    assert quota["deltas"][bucket]["used_percentage_points"] == 4


def test_coordinated_quota_uses_bound_proxy_without_token_in_arguments(tmp_path, monkeypatch):
    config = tmp_path / ".local/state/codex-managed/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"auth_mode": "coordinated", "upstream_id": "fixture"}))
    proxy = "http://127.0.0.1:18100"
    secret = "synthetic-bearer-token"
    calls = []

    def helper(args, **kwargs):
        assert args[-1] == "auth-token"
        return secret

    def get_usage(args, **kwargs):
        assert args[args.index("--proxy") + 1] == proxy
        assert args[-1] == "https://chatgpt.com/backend-api/wham/usage"
        assert secret not in " ".join(args) and secret in kwargs["input"]
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({"account_id": "fixture", "rate_limit": {
            "primary_window": {"limit_window_seconds": 18000, "used_percent": 77},
            "secondary_window": {"limit_window_seconds": 604800, "used_percent": 15, "reset_at": 2_000_000_000},
        }}))

    monkeypatch.setattr(agent.subprocess, "check_output", helper)
    monkeypatch.setattr(agent.subprocess, "run", get_usage)
    quota = agent.read_weekly_quota({"env": {"HOME": str(tmp_path), "ALL_PROXY": proxy}})
    assert len(calls) == 1 and quota["status"] == "measured"
    assert quota["windows"] == {"codex:secondary": {"used_percent": 15, "resets_at": 2_000_000_000}}
    assert secret not in json.dumps(quota)


def test_multi_slot_refuses_unisolated_user(monkeypatch):
    monkeypatch.setattr(agent.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="shared"))
    with pytest.raises(PermissionError):
        agent.preflight({"isolated_user": "ags-slot-1", "port": 18100})


def test_main_uses_single_toml_for_both_credentials(tmp_path, monkeypatch, capsys):
    import sys

    config = config_file(tmp_path)
    sandbox_type = object()
    monkeypatch.setitem(sys.modules, "e2b_code_interpreter", SimpleNamespace(Sandbox=sandbox_type))
    monkeypatch.delenv("E2B_API_URL", raising=False)
    monkeypatch.delenv("E2B_SANDBOX_URL", raising=False)
    monkeypatch.setenv("E2B_API_KEY", "wrong-old-key")
    monkeypatch.setenv("CODEX_PERSONAL_KEY", "wrong-old-pool")
    seen = []

    def capture(sdk, opts, task, source, destination, sizes, expected, digest):
        assert sdk is sandbox_type
        assert opts["domain"] == "ap-beijing.tencentags.com"
        assert opts["api_key"] == "synthetic-ags#two"
        assert task["api_key"] == "synthetic-pool=one"
        assert task["template"] == "codex-data-process"
        assert task["platform"] == "https://pool.invalid"
        assert source.parent == destination.parent == tmp_path and expected == 12
        assert sizes == [5] and task["slot_max_sessions"] == 5
        seen.append(source)
        return {"created": 1, "rows": expected, "released": True, "pending": 0, "failed": 0}

    monkeypatch.setattr(ags, "run_batch", capture)
    assert ags.main(["--config", str(config)]) == 0 and len(seen) == 1
    output = capsys.readouterr()
    assert "synthetic" not in output.out + output.err


def test_installed_entrypoint_offline_without_repo_or_sdk(tmp_path):
    import shutil
    import subprocess
    import sys

    folder = tmp_path / "read only skill"
    shutil.copytree(ags.HERE.parent, folder)
    home = tmp_path / "empty-home"
    home.mkdir()
    config = config_file(tmp_path)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "AGS_BATCH_PYTHON": sys.executable}
    args = ["bash", str(folder / "scripts/batch"), "--config", str(config), "--check"]
    result = subprocess.run(args, cwd=home, env=env, text=True, capture_output=True, check=True)
    assert "total_limit=25" in result.stdout and "synthetic" not in result.stdout + result.stderr
    assert not list(home.iterdir())
    config.write_text(config.read_text().split("CODEX_MANAGED_URL")[0])
    invalid = subprocess.run(args, cwd=home, env=env, text=True, capture_output=True, check=False)
    assert invalid.returncode == 2 and "CODEX_MANAGED_URL" in invalid.stderr
    default = home / ".config/ags-codex-jsonl/platform.url"
    default.parent.mkdir(parents=True)
    default.write_text("https://pool.invalid")
    subprocess.run(args, cwd=home, env=env, capture_output=True, check=True)


@pytest.mark.parametrize("mode", [
    "recover", "protected", "different_device", "wrong_epoch", "shared", "other_session",
    "wrong_platform", "seen", "activity", "active", "auth_refused", "missing_identity",
    "changed_after_proof", "release_error", "still_bound", "no_replacements", "heartbeat_timeout",
])
def test_inactive_provisioning_requires_device_proof_and_confirmed_release(tmp_path, monkeypatch, mode):
    from urllib.parse import parse_qs, urlsplit

    installed_device = core.device
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 1)
    if mode == "no_replacements":
        task["max_replacements"] = 0
    task["proxy_mode"] = "relay"
    tag = core.account_tag(task, "ours")
    row = {"account_id": "ours", "state": "provisioning", "device_count": 1, "online_device_count": 0,
               "offline_device_count": 1, "devices": [], "last_seen_at": None, "last_activity_at": None, "binding_epoch": 7}
    if mode == "protected":
        state.active[tag] = row
    elif mode == "wrong_epoch":
        row["binding_epoch"] += 1
    elif mode == "shared":
        row["device_count"] += 1
    elif mode == "seen":
        row["last_seen_at"] = "earlier"
    elif mode == "activity":
        row["last_activity_at"] = "earlier"
    elif mode == "active":
        row["state"] = "active"
    original_success = core.device
    calls, homes = [], []

    def fetch(config, path, *, device_token=None):
        if path == core.SELF:
            assert device_token is None
            return json.dumps({"data": {"enabled": True, "items": list(state.active.values())}})
        assert urlsplit(path).path == "/api/codex-managed/device/auth/head"
        assert parse_qs(urlsplit(path).query) == {
            "device_id": ["device"], "account_id": ["ours"], "binding_epoch": ["7"],
        }
        assert device_token == "device-proof"
        calls.append("verify")
        if mode == "auth_refused":
            raise OSError("service unavailable")
        if mode == "changed_after_proof":
            row["device_count"] = 2
        return json.dumps({"ok": True, "data": {"session_id": "other" if mode == "other_session" else "s"}})

    def install(cmd, *, cwd, **kwargs):
        if cmd[0] == "bash":
            homes.append(cwd)
            calls.append("install")
            loc = cwd / ".local/state/codex-managed"
            loc.mkdir(parents=True, exist_ok=True)
            if mode != "missing_identity":
                (loc / "identity.json").write_text(json.dumps({
                    "registration_id": "reg", "device_id": "other" if mode == "different_device" else "device",
                    "device_token": "device-proof", "api_key_id": "pool",
                }))
            (loc / "config.json").write_text(json.dumps({
                "platform": "https://other.invalid" if mode == "wrong_platform" else task["platform"],
                "session_id": "s", "device_id": "device", "api_key_id": "pool",
                "account_id": "ours", "upstream_id": "1", "binding_epoch": 7,
            }))
            client = cwd / ".local/share/codex-managed/releases/tag/codex-managed"
            client.parent.mkdir(parents=True)
            client.touch(mode=0o700)
            state.active[tag] = row
            if mode == "heartbeat_timeout":
                return SimpleNamespace(returncode=1, stdout=(
                    b"[9] startup\ninitial platform heartbeat failed: request timed out\n"
                    b"managed runtime did not become ready"
                ))
            return SimpleNamespace(returncode=1, stdout=b"[8] configure\nplatform unavailable")
        assert cmd[1:] == ["release"] and cwd == homes[0] and not (cwd / "pool.key").exists()
        calls.append("release")
        if mode not in ("release_error", "still_bound"):
            del state.active[tag]
        return SimpleNamespace(returncode=int(mode == "release_error"))

    @contextmanager
    def setup(config, audit):
        if not calls:
            with installed_device(config, audit):
                pytest.fail("An inactive device must not serve requests")
        else:
            assert tag not in state.active and not homes[0].exists()
            calls.append("retry")
            with original_success(config, audit) as runtime:
                yield runtime

    def answer(runtime, output, n, raw):
        calls.append("row")
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(core, "device", setup)
    monkeypatch.setattr(core, "fetch_installer", lambda *_: b"stub")
    monkeypatch.setattr(programs, "prepare_cli", lambda *args: Path("/fake/cli"))
    monkeypatch.setattr(core, "pool_fetch", fetch)
    monkeypatch.setattr(core.subprocess, "run", install)
    monkeypatch.setattr(core, "SERVICE_RETRY_SECONDS", 0)
    monkeypatch.setattr(core, "one", answer)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    recovered = mode in ("recover", "heartbeat_timeout")
    assert report["initialization_retries"] == int(recovered)
    assert report["rows"] == int(recovered)
    assert report["pending"] == int(not recovered)
    assert report["released"] == (recovered or mode in ("no_replacements", "protected"))
    if recovered:
        assert calls == ["install", "verify", "release", "retry", "row"]
        assert report["replacements"] == 1
        first = json.loads((output / ags.STATUS).read_bytes())["sandboxes"][0]["slots"][0]["leases"][0]
        assert first[core.INACTIVE_SETUP] and not first.get("abnormal") and first["released"]
    elif mode in ("release_error", "still_bound", "no_replacements"):
        assert calls == ["install", "verify", "release"]
    else:
        assert "release" not in calls and "retry" not in calls
    assert all(b"device-proof" not in p.read_bytes() for p in output.rglob("*") if p.is_file())


def test_bounded_prefetch_and_slow_collection_leave_model_slots_free(tmp_path, monkeypatch):
    """No result can download until all three waves of real agent tasks have started."""
    total, limit = 75, 25
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, total)
    staged = threading.Event()
    all_started = threading.Event()
    parallel_initialization = threading.Barrier(4, timeout=5)
    saturated = threading.Barrier(limit, timeout=7)
    setup = ags.SandboxSlot.setup
    write, read = Files.write, Files.read
    sent, held = set(), []
    lock = threading.Lock()

    def stage_first(slot):
        if slot.number == 1:
            assert staged.wait(4), "Preload must run before the first installer completes"
        else:
            parallel_initialization.wait()
        setup(slot)

    def upload(files, path, data, **opts):
        if agent.INBOX_SUFFIX in path:
            with lock:
                sent.add(path)
                if len(sent) == total:
                    staged.set()
        return write(files, path, data, **opts)

    def collect(files, path, **opts):
        if path.endswith(agent.RESULT + agent.RESPONSE):
            held.append(len(state.invocations))
            assert all_started.wait(7), "Downloading an answer consumed a model slot"
        return read(files, path, **opts)

    def one(runtime, out, n, raw):
        start = time.time()
        with lock:
            state.invocations.append(n)
            count = len(state.invocations)
            if count == total:
                all_started.set()
        if count <= limit:
            saturated.wait()
        time.sleep(0.02)
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "sent": True,
                "answer": "ok", "thread_id": str(n), "started": start, "finished": time.time()}

    monkeypatch.setattr(ags.SandboxSlot, "setup", stage_first)
    monkeypatch.setattr(Files, "write", upload)
    monkeypatch.setattr(Files, "read", collect)
    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [5], *ags.inspect_input(source))
    assert report["released"] and report["failed"] == report["pending"] == 0
    assert report["peak"] == limit and report["threads"] == total
    assert set(report["slot_peaks"].values()) == {5}
    assert report["pipeline"]["prefetched_before_ready"] > 0
    assert report["pipeline"]["peak_pending_downloads"] >= limit
    assert min(held) < total
    assert sorted(state.invocations) == list(range(1, total + 1))
    assert len(list((output / core.BY_ID).glob("*.json"))) == total
    assert not list((next(iter(sdk.boxes.values())).files.root / agent.inbox(task["job"])).iterdir())


@pytest.mark.parametrize("mode", ["timeout", "corrupt", "lost_receipt", "lost_body", "permanent_upload"])
def test_prefetch_faults_do_not_replay_model_or_disable_an_unrelated_row(tmp_path, monkeypatch, mode):
    import base64
    import random

    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 2)
    original = base64.b64encode(random.Random(1).randbytes(600_000)).decode()
    source.write_text(json.dumps({"id": "large", "request": {"prompt": original}}) + '\n\n'
                      + json.dumps({"id": "small", "request": {"prompt": "tiny"}}) + '\n')
    write, read = Files.write, Files.read
    errors = []
    sizes = []

    def upload(files, path, data, **opts):
        if agent.INBOX_SUFFIX in path:
            sizes.append(len(data))
            if len(data) == agent.MAX_INPUT_BLOCK:
                if mode == "permanent_upload" or (mode == "timeout" and not errors):
                    errors.append(path)
                    raise TimeoutError
                if mode == "corrupt" and not errors:
                    errors.append(path)
                    data = data[:-1]
        elif path.endswith(".partial"):
            assert len(data) < 2048
        return write(files, path, data, **opts)

    def collect(files, path, **opts):
        data = read(files, path, **opts)
        if path.endswith(agent.RESULT + agent.RESPONSE):
            if mode == "lost_receipt" and not errors:
                errors.append(path)
                raise ConnectionError
            if mode == "lost_body" and json.loads(data.split(b"\n", 1)[1])["number"] == 1:
                errors.append(path)
                return data[:-1]
        return data

    def one(runtime, out, n, raw):
        row = json.loads(raw)
        state.invocations.append(n)
        assert row["request"]["prompt"] == (original if n == 1 else "tiny")
        return {"line": n, "id": row["id"], "ok": True, "sent": True, "answer": "ok",
                "thread_id": str(n), "started": time.time() - 0.01, "finished": time.time()}

    monkeypatch.setattr(Files, "write", upload)
    monkeypatch.setattr(Files, "read", collect)
    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    assert report["released"] and not report["pending"] and report["rows"] == 2
    assert max(sizes) == agent.MAX_INPUT_BLOCK and errors
    first = json.loads((output / "by_id/large.json").read_text())
    assert json.loads((output / "by_id/small.json").read_text())["ok"]
    if mode == "permanent_upload":
        assert state.invocations == [3] and report["failed"] == 1
        assert first["sent"] is False and first["error"] == "input_upload_failed"
    else:
        assert sorted(state.invocations) == [1, 3]
        if mode == "lost_body":
            assert report["failed"] == 1 and first["error"] == "result_download_unconfirmed"
            assert first["sent"] and first[core.PICKUP]
        else:
            assert first["ok"] and not report["failed"]


def test_preloaded_rows_move_to_healthy_box_if_other_box_never_ready(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 12)
    original = ags.SandboxSlot.setup

    def setup(slot):
        if slot.number == 1:
            raise ags.MissingDependencies
        original(slot)

    def one(runtime, out, n, raw):
        assert runtime["slot"] == 2
        state.invocations.append(n)
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "sent": True, "answer": "ok"}

    monkeypatch.setattr(ags.SandboxSlot, "setup", setup)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1, 1], *ags.inspect_input(source))
    assert report["released"] and report["initialization_failed"] == 1
    assert sorted(state.invocations) == list(range(1, 13))
    assert report["rows"] == 12 and not report["failed"]


@pytest.mark.parametrize("mode", ["success_warning", "interrupted", "partial", "missing_marker", "bad_marker"])
def test_ticket_recovery_and_safe_retry(tmp_path, monkeypatch, mode):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 12)
    task["max_retries"] = 2
    task["deadline"] = time.time() + 12
    read, exists = Files.read, Files.exists

    def marker(files, path, user):
        p = files.path(path, user)
        return p.is_file() and b'"stored": true' in p.read_bytes()

    def read_result(files, path, **opts):
        if mode == "bad_marker" and marker(files, path, opts["user"]):
            raise OSError("unreadable receipt")
        return read(files, path, **opts)

    def has_file(files, path, **opts):
        if mode == "missing_marker" and marker(files, path, opts["user"]):
            return False
        return exists(files, path, **opts)

    def one(runtime, out, n, raw):
        state.invocations.append(n)
        result = {"line": n, "id": json.loads(raw)["id"], "ok": True, "sent": True, "answer": "yes",
                  "thread_id": f"test-{n}", "started": time.time(), "finished": time.time()}
        if n == 1:
            if mode == "success_warning":
                result["account_issue"] = core.AUTH_FAILURE
            if mode in ("partial", "interrupted"):
                result.update(ok=False, answer="partial" if mode == "partial" else "", error="EOFError")
        return result

    monkeypatch.setattr(Files, "exists", has_file)
    monkeypatch.setattr(Files, "read", read_result)
    monkeypatch.setattr(slots, "runtime_problem", lambda runtime: None)
    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    assert report["released"] and report["pending"] == 0 and report["threads"] == 12
    assert report["failed"] == int(mode in ("partial", "interrupted"))
    assert not report["replacements"] and not report["pipeline"]["deferred"]
    assert sorted(state.invocations) == list(range(1, 13))
    if mode == "partial":
        assert json.loads((output / "by_id/item_1.json").read_bytes())["answer"] == "partial"


def test_incremental_commit_while_another_model_is_active(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 2)
    output = tmp_path / "out"
    waiting = threading.Event()

    def one(runtime, out, n, raw):
        state.invocations.append(n)
        if n == 1:
            assert waiting.wait(5)
        else:
            waiting.set()
            deadline = time.time() + 5
            while time.time() < deadline and not (output / "by_id/item_1.json").is_file():
                time.sleep(0.01)
            assert (output / "by_id/item_1.json").is_file()
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "sent": True, "answer": "ok"}

    monkeypatch.setattr(core, "one", one)
    result = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    assert result["released"] and result["rows"] == 2 and not result["failed"]


def test_detached_images_duplicate_ids_and_private_tickets(tmp_path, monkeypatch):
    import hashlib

    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 3)
    source.write_text('{"id":"same","request":{"prompt":"sample"}}\n' * 3)
    payload = b"\x89PNG\r\n\x1a\n" + bytes(32) + b"IEND\xaeB`\x82"
    digest = hashlib.sha256(payload).hexdigest()

    def one(runtime, out, n, raw):
        state.invocations.append(n)
        (out / "fixture.png").write_bytes(payload)
        return {"line": n, "id": "same", "ok": True, "sent": True, "answer": "",
                "images": [{"path": "fixture.png"}], "thread_id": f"t-{n}",
                "started": time.time() - 0.001, "finished": time.time()}

    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [1], *ags.inspect_input(source))
    assert report["threads"] == report["rows"] == report["images"] == 3
    assert not report["failed"] and report["released"]
    records = [json.loads(p.read_bytes()) for p in (output / core.BY_ID).rglob("*.json")]
    assert sorted(r["line"] for r in records) == [1, 2, 3]
    for r in records:
        assert r["images"][0]["sha256"] == digest
        assert (output / r["images"][0]["path"]).read_bytes() == payload
        assert core.PICKUP not in r and "_epoch" not in r


@pytest.mark.parametrize("suffix", [".toml", ".env"])
@pytest.mark.parametrize(("boxes", "slots_value", "expected"), [
    (1, "8", [8]), (2, "[8, 3]", [8, 3]), (2, "[1, 20]", [1, 11]), (3, "[9, 2, 9]", [5, 2, 5]),
])
def test_per_box_capacity_above_five(tmp_path, capsys, suffix, boxes, slots_value, expected):
    path = config_file(tmp_path, suffix)
    with path.open("a") as f:
        f.write(f"SANDBOXES={boxes}\nSLOTS={slots_value}\nSLOT_MAX_SESSIONS=5\n")
    assert ags.main(["--config", str(path), "--check"]) == 0
    log = capsys.readouterr().out
    assert f"slots={expected}," in log
    assert f"sessions_per_slot=5, total_limit={sum(expected) * 5}" in log
    assert ags.allocation(1, 2, [3, 9]) == [1]


@pytest.mark.parametrize("setting", [
    "SLOT_MAX_SESSIONS=6", "SLOT_MAX_SESSIONS=0", "SLOT_MAX_SESSIONS=true",
    "SLOTS=[1, 2]", "SLOTS=[0]", "SLOTS=[]", "SLOTS=[false]", "SLOTS=[3.0]",
    "SLOTS=[8]\nSLOT_PORT_BASE=65530",
])
def test_reject_invalid_limits_before_cloud_access(tmp_path, setting):
    path = config_file(tmp_path)
    with path.open("a") as f:
        f.write(setting + "\n")
    with pytest.raises(ValueError):
        ags.main(["--config", str(path), "--check"])
    with pytest.raises(ValueError, match="SLOT_MAX_SESSIONS"):
        core.session_limit({"slot_max_sessions": 6})


@pytest.mark.parametrize("sizes", [[8], [6, 2], [1]])
def test_parallel_release_after_drain_before_kill(tmp_path, monkeypatch, sizes):
    n = sum(sizes)
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, n)
    output = tmp_path / "out"
    closing = threading.Barrier(n, timeout=5)
    lock = threading.Lock()
    checked = []
    quota_calls = {}
    original_kill = FakeBox.kill
    original_sample = ags.Batch.sample_traffic

    def one(runtime, out, number, raw):
        return {"line": number, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    def quota(runtime):
        slot = runtime["slot"]
        with lock:
            quota_calls[slot] = quota_calls.get(slot, 0) + 1
            final = quota_calls[slot] == 2
        if final:
            assert len(list((output / core.BY_ID).glob("*.json"))) == n
            assert len((output / core.RESULTS).read_bytes().splitlines()) == n
            closing.wait()  # A global lock or a five-worker cap will break the barrier.
        return {"observed_at": time.time(), "windows": {}, "status": "no_weekly_window"}

    def sample(batch, info, remote, **kwargs):
        if kwargs.get("final"):
            checked.append(("sample", len(state.released), len(state.active)))
        return original_sample(batch, info, remote, **kwargs)

    def kill(box):
        checked.append(("kill", len(state.released), len(state.active)))
        return original_kill(box)

    monkeypatch.setattr(ags.Batch, "sample_traffic", sample)
    monkeypatch.setattr(FakeBox, "kill", kill)
    monkeypatch.setattr(agent, "read_weekly_quota", quota)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, output, sizes, *ags.inspect_input(source))
    assert report["released"] and report["failed"] == 0
    assert checked == [("sample", n, 0), ("kill", n, 0)] * len(sizes)
    assert len({tag for tag, _ in state.released}) == n
    assert all(not abnormal for _, abnormal in state.released)
    assert len(report["weekly_quota_usage"]) == n
    assert all(q["sample_count"] == 2 for q in report["weekly_quota_usage"])
    stats = report["final_release"]
    assert stats["slots"] == stats["peak"] == n
    assert stats["unconfirmed_slots"] == []
    boxes = json.loads((output / ags.STATUS).read_bytes())["sandboxes"]
    assert all(0 <= s["final_release_seconds"] <= stats["duration_seconds"]
               for box in boxes for s in box["slots"])


@pytest.mark.parametrize("mode", ["lost", "mismatch", "shared", "still_bound", "unconfirmed"])
def test_release_error_isolated_and_preserves_other_leases(tmp_path, monkeypatch, mode):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 3)
    state.active["prior"] = {"binding_epoch": 7, "device_count": 1, "devices": []}
    original = ags.SandboxSlot.exchange
    original_close = ags.SandboxSlot.close
    calls = []

    def close(slot):
        if slot.number == 2 and mode == "shared":
            state.active[slot.current["account_tag"]]["device_count"] = 2
        return original_close(slot)

    def exchange(slot, request, timeout):
        if request["op"] != slots.CLOSE:
            return original(slot, request, timeout)
        calls.append(slot.number)
        response = original(slot, request, timeout)
        if slot.number == 2:
            if mode == "lost":
                raise OSError("Do not log transport details")
            if mode == "mismatch":
                response["audit"]["device_tag"] = "different"
            if mode == "unconfirmed":
                response["audit"]["released"] = False
            if mode == "still_bound":
                state.active[slot.current["account_tag"]] = {"device_count": 1, "devices": []}
        return response

    def one(runtime, out, number, raw):
        return {"line": number, "id": json.loads(raw)["id"], "ok": True, "answer": "OK"}

    monkeypatch.setattr(ags.SandboxSlot, "close", close)
    monkeypatch.setattr(ags.SandboxSlot, "exchange", exchange)
    monkeypatch.setattr(core, "one", one)
    output = tmp_path / "out"
    report = ags.run_batch(sdk, opts, task, source, output, [3], *ags.inspect_input(source))
    assert report["rows"] == 3 and not report["failed"]
    assert not report["released"] and report["cleanup_error"] == "release_unconfirmed"
    assert report["final_release"]["unconfirmed_slots"] == [2]
    assert sorted(calls) == ([1, 3] if mode == "shared" else [1, 2, 3])
    assert all(b.killed for b in sdk.boxes.values())
    assert state.active["prior"]["binding_epoch"] == 7
    raw = (output / ags.STATUS).read_text()
    assert "Do not log" not in raw
    assert [s["slot"] for s in json.loads(raw)["sandboxes"][0]["slots"] if s.get("release_error")] == [2]


def test_runtime_rotation_still_holds_shared_lock(monkeypatch):
    lock = threading.Lock()
    slot = ags.SandboxSlot({"slot_port_base": 18100, "job": "offline"}, SimpleNamespace(id="fake"),
                           1, 1, False, lock, set())
    calls = []
    monkeypatch.setattr(slot, "release_current", lambda abnormal: calls.append((lock.locked(), abnormal)))
    slot.retire(True)
    slot.current = {"reason": core.CAPACITY}
    slot.active = 1
    with pytest.raises(RuntimeError, match="drained"):
        slot.close()
    slot.active = 0
    slot.close()
    assert calls == [(True, True), (False, True)]


def test_self_snapshot_conflict_retries_only_get(monkeypatch):
    from contextlib import nullcontext
    from urllib.error import HTTPError

    requests = []
    task = {"api_key": "example", "platform": "https://pool.invalid"}

    def get(req, timeout):
        requests.append((req.get_method(), req.selector))
        if len(requests) == 1 or req.selector != core.SELF:
            raise HTTPError(req.full_url, 409, "conflict", {}, None)
        return nullcontext(SimpleNamespace(status=200, read=lambda limit: b"ok"))

    monkeypatch.setattr(core.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=get))
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    assert core.pool_fetch(task, core.SELF) == b"ok"
    with pytest.raises(HTTPError):
        core.pool_fetch(task, core.RELEASE_MANIFEST)
    assert requests == [("GET", core.SELF), ("GET", core.SELF), ("GET", core.RELEASE_MANIFEST)]


@pytest.mark.parametrize("mode", ["lost_before", "lost_after", "mismatched"])
def test_unconfirmed_rotation_never_republished_at_shutdown(tmp_path, monkeypatch, mode):
    sdk, opts, task, source, _ = setup_fixture(tmp_path, monkeypatch, 1)
    original = ags.SandboxSlot.exchange
    closes = []

    def one(runtime, out, n, raw):
        return {"line": n, "id": json.loads(raw)["id"], "ok": False, "sent": True,
                "error": core.CAPACITY, "account_issue": core.CAPACITY}

    def exchange(slot, request, timeout):
        if request["op"] != slots.CLOSE:
            return original(slot, request, timeout)
        closes.append(request["abnormal"])
        if mode == "lost_before":
            raise OSError
        reply = original(slot, request, timeout)
        if mode == "lost_after":
            raise OSError
        reply["audit"]["device_tag"] = "different"
        return reply

    monkeypatch.setattr(core, "one", one)
    monkeypatch.setattr(ags.SandboxSlot, "exchange", exchange)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert closes == [True]
    assert not report["released"] and report["final_release"]["unconfirmed_slots"] == [1]
    assert report["final_release"]["slots"] == 0
    assert all(box.killed for box in sdk.boxes.values())


def test_disabled_slot_still_closes_after_drain(tmp_path, monkeypatch):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 2)
    together = threading.Barrier(2, timeout=5)
    original = ags.SandboxSlot.exchange
    overlapped = threading.Event()

    def exchange(slot, request, timeout):
        reply = original(slot, request, timeout)
        if request["op"] == slots.ROW and request["number"] == 2:
            until = time.monotonic() + 3
            while not slot.draining and time.monotonic() < until:
                time.sleep(0.005)
            if slot.draining:
                overlapped.set()
            raise OSError("lost reply")
        return reply

    def one(runtime, out, n, raw):
        together.wait()
        if n == 1:
            return {"line": n, "id": json.loads(raw)["id"], "ok": False, "sent": True,
                    "error": core.CAPACITY, "account_issue": core.CAPACITY}
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "sent": True, "answer": "ok"}

    monkeypatch.setattr(core, "one", one)
    monkeypatch.setattr(ags.SandboxSlot, "exchange", exchange)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [1], *ags.inspect_input(source))
    assert overlapped.is_set() and report["released"] and not state.active
    assert state.released == [("1", True)]


@pytest.mark.parametrize("started", [0, 1])
def test_thread_failure_falls_back_only_for_unstarted_slots(tmp_path, monkeypatch, started):
    sdk, opts, task, source, state = setup_fixture(tmp_path, monkeypatch, 3)

    class LimitedExecutor(ags.ThreadPoolExecutor):
        submitted = 0

        def submit(self, fn, *args, **kwargs):
            if fn.__name__ == "release":
                if self.submitted >= started:
                    raise RuntimeError("thread creation failed")
                self.submitted += 1
            return super().submit(fn, *args, **kwargs)

    def one(runtime, out, n, raw):
        return {"line": n, "id": json.loads(raw)["id"], "ok": True, "answer": "ok"}

    monkeypatch.setattr(ags, "ThreadPoolExecutor", LimitedExecutor)
    monkeypatch.setattr(core, "one", one)
    report = ags.run_batch(sdk, opts, task, source, tmp_path / "out", [3], *ags.inspect_input(source))
    assert report["released"] and not state.active
    assert len(state.released) == len(set(state.released)) == 3
    assert all(box.killed for box in sdk.boxes.values())
