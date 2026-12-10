#!/usr/bin/env python3
"""Small client for the EnvHub machine API. Uses the Python standard library."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
from urllib.parse import urlencode, urlsplit

DEFAULT_BASE = "https://envhub.sensetime-inc.com:8000/api/v1"
MAX_BODY = 256 * 1024
MAX_JSON = 32 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-fA-F]{64}")


class RoutedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, target, timeout):
        self.context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self.context)
        self.target = target

    def connect(self):
        raw_socket = socket.create_connection(self.target, self.timeout)
        try:
            self.sock = self.context.wrap_socket(raw_socket, server_hostname=self.host)
        except OSError:
            raw_socket.close()
            raise


def connect(timeout):
    base = urlsplit(os.environ.get("ENVHUB_API_BASE", DEFAULT_BASE))
    path = base.path.rstrip("/")
    if (
        not base.hostname or base.username is not None or base.password is not None
        or base.query or base.fragment or not path.endswith("/api/v1")
    ):
        raise ValueError("ENVHUB_API_BASE 须为管理员公布的 API 基址，路径以 /api/v1 结尾")
    target_host = os.environ.get("ENVHUB_INTERNAL_HOST")
    target_port = os.environ.get("ENVHUB_INTERNAL_PORT")
    if target_host or target_port:
        if not target_host or not target_port or base.scheme != "https":
            raise ValueError("内网直连须同时配置 HOST、PORT，并保留 HTTPS API 基址")
        port = int(target_port)
        if not 1 <= port <= 65535:
            raise ValueError("ENVHUB_INTERNAL_PORT 须在 1–65535 范围内")
        return RoutedHTTPSConnection(base.hostname, base.port, (target_host, port), timeout), path
    if base.scheme == "https":
        return http.client.HTTPSConnection(base.hostname, base.port, timeout=timeout), path
    if base.scheme == "http" and base.hostname in {"127.0.0.1", "localhost", "::1"}:
        return http.client.HTTPConnection(base.hostname, base.port, timeout=timeout), path
    raise ValueError("非本机环境须使用 HTTPS")


def read_key():
    value = os.environ.get("ENVHUB_API_KEY")
    if not value and (filename := os.environ.get("ENVHUB_API_KEY_FILE")):
        value = Path(filename).expanduser().read_text(encoding="utf-8").strip()
    if not value or not re.fullmatch(r"[!-~]+", value):
        raise ValueError("请通过 ENVHUB_API_KEY 或 ENVHUB_API_KEY_FILE 提供有效的个人 EnvHub Key")
    return value


def request_path(prefix, endpoint, query):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", endpoint):
        raise ValueError("接口路径须相对于 /api/v1。请用 --query 传查询参数")
    if any(segment in {"", ".", ".."} for segment in endpoint.split("/")):
        raise ValueError("接口路径包含无效路径段")
    parameters = {}
    for argument in query:
        key, separator, value = argument.partition("=")
        if not key or not separator or key in parameters:
            raise ValueError("--query 需要不重复的 名=值")
        parameters[key] = value
    return f"{prefix}/{endpoint}" + ("?" + urlencode(parameters) if parameters else "")


def request_body(filename):
    if not filename:
        return b"{}"
    with Path(filename).expanduser().open("rb") as source:
        body = source.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("请求正文超过 EnvHub 的 256 KiB 上限")
    if not isinstance(json.loads(body.decode("utf-8")), dict):
        raise ValueError("正文须为 UTF-8 JSON 对象")
    return body


def emit_error(response, key):
    error = {}
    if not 300 <= response.status < 400:
        try:
            value = json.loads(response.read(MAX_BODY).decode("utf-8").replace(key, "[REDACTED]"))
            if isinstance(value, dict) and isinstance(value.get("error"), dict):
                error = value["error"]
        except (UnicodeError, ValueError):
            pass
    summary = {"http_status": response.status}
    for field in ("code", "message", "request_id", "retryable"):
        if field in error:
            summary[field] = error[field]
    retry_after = response.getheader("Retry-After")
    if retry_after and retry_after.isdigit():
        summary["retry_after_seconds"] = int(retry_after)
    if 300 <= response.status < 400:
        summary["message"] = "收到重定向。请核对站点的机器 API 基址"
    print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)


def download(response, filename, expected_sha256):
    destination = Path(filename).expanduser().absolute()
    digest = hashlib.sha256()
    bytes_written = 0
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".envhub-", delete=False) as target:
        temporary = Path(target.name)
        try:
            while chunk := response.read(1024 * 1024):
                target.write(chunk)
                digest.update(chunk)
                bytes_written += len(chunk)
            target.close()
            sha256 = digest.hexdigest()
            if response.length not in (None, 0):
                raise ValueError("响应在达到声明的文件长度前结束")
            if expected_sha256 and sha256 != expected_sha256.lower():
                raise ValueError("下载文件的 SHA-256 与清单不符")
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return {"path": str(destination), "bytes": bytes_written, "sha256": sha256}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("method", choices=("get", "post"))
    parser.add_argument("endpoint", help="相对于 /api/v1 的路径")
    parser.add_argument("--query", action="append", default=[], metavar="NAME=VALUE")
    parser.add_argument("--body", metavar="JSON_FILE", help="POST 正文文件，默认 {}")
    parser.add_argument("--output", metavar="FILE", help="下载到本地文件")
    parser.add_argument("--sha256", help="下载预期 SHA-256")
    parser.add_argument("--timeout", type=float, default=60, help="连接及读取超时秒数")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout 须为正数")
    if args.body and args.method != "post" or args.output and args.method != "get":
        parser.error("--body 用于 post，--output 用于 get")
    if args.sha256 and (not args.output or not SHA256.fullmatch(args.sha256)):
        parser.error("--sha256 须与 --output 一起使用，值为 64 位十六进制摘要")

    key = None
    try:
        key = read_key()
        body = request_body(args.body) if args.method == "post" else None
        headers = {"Authorization": f"Bearer {key}", "Accept": "*/*" if args.output else "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection, prefix = connect(args.timeout)
        try:
            connection.request(args.method.upper(), request_path(prefix, args.endpoint, args.query), body, headers)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    emit_error(response, key)
                    return 1
                if args.output:
                    result = download(response, args.output, args.sha256)
                else:
                    payload = response.read(MAX_JSON + 1)
                    if len(payload) > MAX_JSON:
                        raise ValueError("JSON 响应超过 32 MiB，请减少分页大小或使用下载接口")
                    result = json.loads(payload.decode("utf-8").replace(key, "[REDACTED]"))
        finally:
            connection.close()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, http.client.HTTPException) as error:
        message = str(error)
        print(message.replace(key, "[REDACTED]") if key else message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
