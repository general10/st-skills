"""Bounded prefetch, small admission tickets and independent result collection."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

import afs_sessions as core
import ags_agent as agent

UPLOAD_WORKERS = 8
DOWNLOAD_WORKERS = 8
PREFETCH_WAVES = 4
RESULT_BACKLOG_WAVES = 4
MIN_RESULT_BACKLOG = 32
MAX_STAGED_BYTES = 256 * 1024**2
MAX_UPLOAD_ATTEMPTS = 3
MAX_RESTAGES = 1
TICK = 0.05
PIPELINE = "pipeline"


@dataclass
class Row:
    number: int
    offset: int
    size: int
    digest: bytes
    identity: dict
    ref: dict | None = None
    restages: int = 0

    def rejected(self, error):
        return {**self.identity, "line": self.number, "sent": False, "ok": False, "error": error}


def index_rows(source, expected_digest):
    """Keep offsets, not image bodies, while awaiting a slot or reassigning a box."""
    digest = hashlib.sha256()
    offset = 0
    rows = deque()
    with source.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            digest.update(raw)
            if raw.strip():
                record = json.loads(raw)
                identity = {"id": record.get("id"), "type": record.get("type")}
                rows.append(Row(number, offset, len(raw), hashlib.sha256(raw).digest(), identity))
            offset += len(raw)
    if digest.hexdigest() != expected_digest:
        raise ValueError("Source changed before prefetch")
    return rows


class Depot:
    """The only shared files are immutable question blocks. No requests or credentials."""

    def __init__(self, remote, job, size, timeout):
        if not re.fullmatch("[a-f0-9]{1,32}", job):
            raise ValueError("Invalid batch ID")
        self.remote, self.size, self.timeout = remote, size, timeout
        self.path = "/tmp/" + agent.inbox(job)
        self.group = "ags-" + job[:16] if size > 1 else None
        self.user = "root" if self.group else None
        if self.group:
            cmd = f"groupadd {self.group} && mkdir -m 700 {self.path} && chgrp {self.group} {self.path} && chmod 0710 {self.path}"
        else:
            cmd = f"mkdir -m 700 {self.path}"
        remote.box.commands.run(cmd, user=self.user, timeout=30)
        self.queue = set()
        self.ready = []
        self.window_bytes = 0

    def path_for(self, token, index):
        return f"{self.path}/{token}.{index}"

    def upload(self, source, row):
        with source.open("rb") as f:
            f.seek(row.offset)
            raw = f.read(row.size)
        if hashlib.sha256(raw).digest() != row.digest:
            raise ValueError("Source changed during prefetch")
        data = gzip.compress(raw, compresslevel=1, mtime=0)
        token = uuid4().hex
        row.ref = {"token": token}
        blocks = 0
        retries = 0
        for i, pos in enumerate(range(0, len(data), agent.MAX_INPUT_BLOCK)):
            path = self.path_for(token, i)
            blocks += 1
            block = data[pos:pos + agent.MAX_INPUT_BLOCK]
            # Only inert, unpublished data is retried. Slot admission is a separate operation.
            for attempt in range(MAX_UPLOAD_ATTEMPTS):
                try:
                    self.remote.box.files.write(path, block, user=self.user, request_timeout=self.timeout)
                    break
                except Exception:  # noqa: BLE001 - SDK errors may include signed URLs
                    if attempt + 1 == MAX_UPLOAD_ATTEMPTS:
                        raise OSError("Input upload failed") from None
                    retries += 1
                    with suppress(Exception):
                        self.remote.reconnect()
        if self.group:
            # Random paths in a root-owned directory. No sample-controlled shell arguments.
            files = self.path_for(token, "*")
            self.remote.box.commands.run(
                f"chgrp {self.group} {files} && chmod 0440 {files}", user=self.user, timeout=30
            )
        row.ref = {"token": token, "blocks": blocks, "sha256": hashlib.sha256(data).hexdigest()}
        return len(data), retries

    def discard(self, ref):
        # Passed only local upload handles, never paths supplied by an agent.
        if ref:
            with suppress(Exception):
                self.remote.box.commands.run(
                    f"rm -f -- {self.path_for(ref['token'], '*')}", user=self.user, timeout=30
                )


def retrieve(worker, receipt, output):
    try:
        return worker.collect(receipt, output)
    except Exception:  # noqa: BLE001 - a lost payload must never replay a model request
        # The model has completed. Keep its request handle for diagnosis, never resubmit.
        receipt.pop("_epoch", None)
        return {**receipt, "ok": False, "sent": True, "error": "result_download_unconfirmed"}


def run(batch, startup, source, digest, commit, on_ready, metrics):
    task = batch.task
    per_slot = core.session_limit(task)
    capacity = batch.capacity * per_slot
    result_limit = max(MIN_RESULT_BACKLOG, capacity * RESULT_BACKLOG_WAVES)
    waiting = index_rows(source, digest)
    incoming, executing, collecting, writing = {}, {}, {}, {}
    active = Counter()
    initialized = False
    total = len(waiting)
    metrics.update(uploaded_rows=0, uploaded_bytes=0, upload_retries=0, deferred=0,
                   prefetched_before_ready=0, peak_outstanding_tickets=0, peak_pending_downloads=0)
    with (
        ThreadPoolExecutor(max_workers=UPLOAD_WORKERS * len(batch.sizes)) as uploads,
        ThreadPoolExecutor(max_workers=capacity * agent.QUEUE_WAVES) as tickets,
        ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as downloads,
        ThreadPoolExecutor(max_workers=1) as writer,
        ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as cleanup,
    ):
        def save(row, result, depot=None, pickup=None):
            writing[writer.submit(commit, result)] = (row, depot, pickup, result["ok"])

        while True:
            with batch.state_lock:
                depots = dict(batch.depots)
                workers = tuple(batch.ready)
                finished = startup.done()
            if workers and not initialized:
                on_ready()
                initialized = True
            if finished and not workers:
                startup.result()
                raise RuntimeError("No sandbox passed initialization")
            pools = {d: [w for w in workers if w.remote is d.remote and not w.disabled] for d in depots.values()}
            viable = [d for d in depots.values() if pools[d] or not finished]
            if finished:
                for d in depots.values():
                    if pools[d]:
                        continue
                    for row in d.ready:
                        cleanup.submit(d.discard, row.ref)
                        row.ref = None
                        d.window_bytes -= row.size
                        waiting.append(row)
                    d.ready.clear()

            # Stage while accounts install. Balance across sandboxes, retaining
            # headroom for boxes still starting and a hard cap on buffered data.
            expired = time.time() >= task["deadline"]
            while waiting and viable and not expired:
                options = [d for d in viable if (
                    len(d.queue) + len(d.ready) < PREFETCH_WAVES * d.size * per_slot
                    and (not d.window_bytes or d.window_bytes + waiting[0].size <= MAX_STAGED_BYTES)
                )]
                if not options:
                    break
                d = min(options, key=lambda x: (len(x.queue) + len(x.ready)) / x.size)
                if (not finished and len(depots) < len(batch.sizes)
                        and len(d.queue) + len(d.ready) >= max(1, total * d.size // batch.capacity)):
                    break
                row = waiting.popleft()
                d.window_bytes += row.size
                future = uploads.submit(d.upload, source, row)
                incoming[future] = (d, row)
                d.queue.add(future)

            if expired or (finished and not viable):
                while waiting and len(writing) < result_limit:
                    row = waiting.popleft()
                    save(row, row.rejected("TimeoutError" if expired else core.NO_SLOT))

            for d, candidates in pools.items():
                if expired:
                    while d.ready:
                        row = d.ready.pop()
                        save(row, row.rejected("TimeoutError"), d)
                    continue
                # Give each account a first wave before any second wave. During
                # startup leave tickets for slots whose registration is still in flight.
                limit = per_slot * (agent.QUEUE_WAVES if finished else 1)
                while d.ready and len(collecting) + len(writing) < result_limit:
                    available = [w for w in candidates if not w.disabled and not w.draining and active[w] < limit]
                    if not available:
                        break
                    worker = min(available, key=active.__getitem__)
                    row = d.ready.pop(0)
                    request = {**row.identity, "input": row.ref}
                    job = tickets.submit(core.attempt_row, task, batch.output, row.number, request, worker)
                    executing[job] = (worker, row)
                    active[worker] += 1
                    metrics["peak_outstanding_tickets"] = max(metrics["peak_outstanding_tickets"], len(executing))

            pending = (*incoming, *executing, *collecting, *writing)
            if not pending:
                if not waiting and not any(d.ready for d in depots.values()):
                    break
                time.sleep(TICK)
                continue
            done, _ = wait(pending, timeout=TICK, return_when=FIRST_COMPLETED)
            for future in done:
                if future in incoming:
                    d, row = incoming.pop(future)
                    d.queue.remove(future)
                    try:
                        size, retries = future.result()
                    except Exception:  # noqa: BLE001 - isolate transfer failures by row
                        if row.restages < MAX_RESTAGES and not expired:
                            cleanup.submit(d.discard, row.ref)
                            row.ref = None
                            row.restages += 1
                            d.window_bytes -= row.size
                            waiting.appendleft(row)
                        else:
                            save(row, row.rejected("input_upload_failed"), d)
                        continue
                    metrics["uploaded_rows"] += 1
                    metrics["uploaded_bytes"] += size
                    metrics["upload_retries"] += retries
                    if not initialized:
                        metrics["prefetched_before_ready"] += 1
                    d.ready.append(row)
                    d.ready.sort(key=lambda r: r.number)
                elif future in executing:
                    worker, row = executing.pop(future)
                    active[worker] -= 1
                    d = worker.remote.depot
                    result = future.result()
                    error = result.get("error")
                    if error in (core.DEFERRED, core.NO_SLOT) and result.get("sent") is False and not expired:
                        metrics["deferred"] += 1
                        d.ready.append(row)
                    elif error == core.INPUT_REJECTED and row.restages < MAX_RESTAGES and not expired:
                        cleanup.submit(d.discard, row.ref)
                        row.ref = None
                        row.restages += 1
                        d.window_bytes -= row.size
                        waiting.appendleft(row)
                    elif core.PICKUP in result:
                        job = downloads.submit(retrieve, worker, result, batch.output)
                        collecting[job] = (worker, row, result[core.PICKUP])
                        metrics["peak_pending_downloads"] = max(metrics["peak_pending_downloads"], len(collecting))
                    else:
                        save(row, result, d)
                elif future in collecting:
                    worker, row, token = collecting.pop(future)
                    result = future.result()
                    save(row, result, worker.remote.depot, (worker, token))
                else:
                    row, d, pickup, ok = writing.pop(future)
                    future.result()
                    if d:
                        d.window_bytes -= row.size
                        cleanup.submit(d.discard, row.ref)
                    if pickup and ok:
                        worker, token = pickup
                        cleanup.submit(worker.remove_result, token)
