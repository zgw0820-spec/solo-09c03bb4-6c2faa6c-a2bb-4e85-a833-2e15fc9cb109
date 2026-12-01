#!/usr/bin/env python3
"""本地样例后端（仅标准库）。

两类 GET 行为：

1. 普通路径：回显后端名字、路径与查询串的 JSON（原有行为，供路由演示）。
2. ``/artifacts/<name>``：gzip 制品下载端点，模拟制品仓库，支持：
   - gzip 压缩字节直出（``Content-Encoding: gzip``）；
   - 强校验 ``ETag`` 与 RFC 9530 ``Content-Digest``（均针对压缩字节）；
   - 单段 ``Range`` → ``206 Partial Content`` + ``Content-Range``；
   - ``If-Range`` 与当前 ETag 不符时忽略 Range，回 ``200`` 新整包（换版）；
   - ``?chunked=1`` 用分块传输，无 Content-Length；
   - ``?truncate=N`` 只发前 N 个字节就断开（定长缺字节 / 分块缺结束帧），
     用于演示客户端如何识别源站提前断开。

环境变量：BACKEND_NAME（默认 backend）、PORT（默认 9001）。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def _build_artifact(version: int) -> tuple[bytes, str]:
    """生成确定性的 gzip 制品（压缩字节 + 强 ETag）。

    原始数据 64KB：压缩后仍有足够体积演示跨块 Range、分块传输与截断。
    """
    line = f"shared-domain sample artifact v{version} ".encode()
    payload = (line * ((65536 // len(line)) + 1))[:65536]
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(payload)
    blob = buf.getvalue()
    etag = f'"v{version}-{hashlib.sha256(blob).hexdigest()[:16]}"'
    return blob, etag


#: 两个“版本”的制品；换版时压缩字节与 ETag 同时变化。
ARTIFACTS: dict[int, tuple[bytes, str]] = {
    1: _build_artifact(1),
    2: _build_artifact(2),
}


def _content_digest(blob: bytes) -> str:
    """RFC 9530 结构化字段：对实际传输的（gzip）字节取 sha-256。"""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii")
    return f"sha-256=:{digest}:"


def _parse_single_range(header: str | None, length: int) -> tuple[int, int] | None:
    """解析单段 byte-range；多段或非法范围返回 None（调用方回退整包 200）。"""
    if not header or not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].strip()
    if "," in spec:  # 多段范围：样例源站不演示 multipart，整包回退
        return None
    start_s, sep, end_s = spec.partition("-")
    if not sep:
        return None
    try:
        if start_s == "":  # 后缀形式 bytes=-N
            if not end_s:
                return None
            n = int(end_s)
            if n <= 0:
                return None
            start, end = max(0, length - n), length - 1
        else:
            start = int(start_s)
            end = length - 1 if end_s == "" else int(end_s)
    except ValueError:
        return None
    if start >= length or start > end or end >= length:
        return None
    return start, end


def make_handler(name: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SampleBackend/1.1"
        protocol_version = "HTTP/1.1"

        # ---------------- 普通路径：JSON 回显 ----------------

        def _echo(self, path: str, query: str) -> None:
            body = json.dumps(
                {
                    "backend": name,
                    "method": "GET",
                    "path": path,
                    "query": query,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # ---------------- 制品端点 ----------------

        def _artifact_headers(
            self, blob: bytes, etag: str, length: int
        ) -> None:
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("ETag", etag)
            # 摘要针对本次实际发送的压缩字节（整包或单段切片各自计算）。
            self.send_header("Content-Digest", _content_digest(blob[:length]))
            self.send_header("Accept-Ranges", "bytes")

        def _send_full(
            self,
            blob: bytes,
            etag: str,
            chunked: bool,
            truncate: int | None,
        ) -> None:
            self.send_response(200)
            self._artifact_headers(blob, etag, len(blob))
            if chunked:
                # 分块传输：不发 Content-Length，由 chunk 帧自行界定。
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._write_chunks(blob, truncate)
                return
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            if truncate is None:
                self.wfile.write(blob)
            else:
                # 声明了完整长度却只发一部分就断开：模拟源站提前关闭。
                self.wfile.write(blob[: max(0, truncate)])
                self.close_connection = True

        def _send_partial(
            self, blob: bytes, etag: str, start: int, end: int
        ) -> None:
            piece = blob[start : end + 1]
            self.send_response(206)
            self._artifact_headers(blob, etag, len(piece))
            self.send_header("Content-Length", str(len(piece)))
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(blob)}"
            )
            self.end_headers()
            self.wfile.write(piece)

        def _write_chunks(self, blob: bytes, truncate: int | None) -> None:
            step = 512
            sent = 0
            while sent < len(blob):
                piece = blob[sent : sent + step]
                if truncate is not None and sent >= max(0, truncate):
                    # 截断点落在 chunk 边界上：不写结束帧（0\r\n\r\n）
                    # 直接断开，模拟分块流被中途切断。
                    self.close_connection = True
                    return
                if truncate is not None and sent + len(piece) > truncate:
                    # 截断点落在本 chunk 内部：只发截断点之前的部分，
                    # 同样不写结束帧。
                    piece = piece[: max(0, truncate) - sent]
                    self.wfile.write(f"{len(piece):X}\r\n".encode("ascii"))
                    self.wfile.write(piece)
                    self.wfile.write(b"\r\n")
                    self.close_connection = True
                    return
                self.wfile.write(f"{len(piece):X}\r\n".encode("ascii"))
                self.wfile.write(piece)
                self.wfile.write(b"\r\n")
                sent += len(piece)
            self.wfile.write(b"0\r\n\r\n")  # 正常结束帧

        def _handle_artifact(self, query: str) -> None:
            params = parse_qs(query)
            try:
                version = int(params.get("version", ["1"])[0])
            except ValueError:
                version = 1
            if version not in ARTIFACTS:
                version = 1
            blob, etag = ARTIFACTS[version]

            truncate: int | None = None
            if "truncate" in params:
                try:
                    truncate = int(params["truncate"][0])
                except ValueError:
                    truncate = 0
            chunked = "chunked" in params

            range_header = self.headers.get("Range")
            if_range = self.headers.get("If-Range")
            # If-Range 存在且与当前 ETag 不符 → 预条件失败，忽略 Range，
            # 回 200 交付新版本整包（RFC 9110：If-Range 可以是 ETag）。
            range_current = if_range is None or if_range == etag
            rng = (
                _parse_single_range(range_header, len(blob))
                if range_current
                else None
            )

            if range_header is not None and rng is not None:
                self._send_partial(blob, etag, rng[0], rng[1])
            else:
                self._send_full(blob, etag, chunked, truncate)

        # ---------------- 入口 ----------------

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path.startswith("/artifacts/"):
                try:
                    self._handle_artifact(parts.query)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                return
            self._echo(parts.path, parts.query)

        def log_message(self, *args):  # 静默访问日志
            pass

    return Handler


def main() -> None:
    name = os.environ.get("BACKEND_NAME", "backend")
    port = int(os.environ.get("PORT", "9001"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(name))
    print(f"backend {name!r} listening on :{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
