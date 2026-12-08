"""Build a byte-accurate, read-only JSONL task index."""

import argparse
import hashlib
import json
import os
from pathlib import Path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", required=True)
    p.add_argument("--source-host", required=True)
    p.add_argument("--output", required=True)
    a = p.parse_args()
    source = Path(a.input).resolve()
    output = Path(a.output).resolve()
    if source == output or output.exists():
        raise SystemExit("Output must be a new independent file")
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(output.suffix + ".partial")
    count = 0
    offset = 0
    full = hashlib.sha256()
    before = source.stat()
    with source.open("rb") as src, temp.open("xb") as dst:
        for line, raw in enumerate(src, 1):
            full.update(raw)
            if raw.strip():
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    raise ValueError(f"Line {line}: expected JSON object")
                digest = hashlib.sha256(raw).hexdigest()
                identity = f"{a.source_host}:{source}\n{line}\n{digest}"
                record = dict(
                    task_id=hashlib.sha256(identity.encode()).hexdigest(),
                    source_host=a.source_host,
                    source_path=str(source),
                    source_line=line,
                    byte_offset=offset,
                    byte_length=len(raw),
                    raw_sha256=digest,
                )
                dst.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
                count += 1
            offset += len(raw)
        dst.flush()
        os.fsync(dst.fileno())
    after = source.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ino,
    ):
        raise RuntimeError("Source changed while indexing; partial index not published")
    temp.replace(output)
    print(
        json.dumps(
            dict(
                records=count,
                source_bytes=offset,
                source_sha256=full.hexdigest(),
                index=str(output),
            )
        )
    )


if __name__ == "__main__":
    main()
