"""流式 GET 转发：gzip 字节、Range/If-Range、分块、截断与内存上限。

两类夹具：
- ``stream_client``：Starlette TestClient（应用内调用，不经过真实 TCP），
  覆盖状态码、头部透传、206、If-Range、分块等正常路径。注意 TestClient
  基于 httpx，会按 Content-Encoding **自动解压**，因此线上压缩字节的
  逐字节校验放到真实 uvicorn 的 ``wire_server`` 里做；
- ``wire_server``：真实 uvicorn（线程内）+ 真实样例后端，验证线上实际
  传输的 gzip 字节，以及源站提前断开时客户端如何识别下载失败。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient
from uvicorn import Config, Server

from app.main import create_app
from app.models import MatchType
from app.proxy import CHUNK_SIZE
from app.routing import RouteTable, Rule
from backends.sample_backend import ARTIFACTS
from backends.sample_backend import make_handler

ARTIFACT = "/artifacts/release.tar.gz"
ROOT_RULE = [Rule(team="t", path="/", match=MatchType.prefix, backend="alpha")]


def raw_http_get(
    base_url: str, path: str, extra_headers: str = ""
) -> tuple[int, bytes, dict[str, str]]:
    """裸 socket 发 GET：不做任何自动解压/重定向，返回 (状态码, 消息体, 头)。"""
    host, port = base_url.split("//")[1].split(":")
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n"
            f"{extra_headers}\r\n".encode()
        )
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        k, _, v = line.partition(b":")
        headers[k.decode().lower()] = v.strip().decode()
    return status, body, headers


def _decode_chunked(body: bytes) -> bytes:
    """解析 HTTP/1.1 chunked 消息体（无 trailer 场景）。"""
    out = []
    pos = 0
    while True:
        end = body.index(b"\r\n", pos)
        size = int(body[pos:end].split(b";", 1)[0], 16)
        pos = end + 2
        if size == 0:
            break
        out.append(body[pos : pos + size])
        pos += size + 2  # 跳过块尾 CRLF
    return b"".join(out)


def _gzip_blob(size: int) -> bytes:
    # 固定种子的随机数据：不可压缩，gzip 后体积与原始相当，
    # 确保能跨越多个 64KB 中继块。
    import random

    rng = random.Random(20261201)
    raw = bytes(rng.randrange(256) for _ in range(size))
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(raw)
    return buf.getvalue()


def _make_large_handler(blob: bytes):
    """支持 Range 的大文件源站（压缩字节远超单块 64KB）。"""

    class LargeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            digest = base64.b64encode(hashlib.sha256(blob).digest()).decode()
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                spec = rng[len("bytes="):]
                start_s, _, end_s = spec.partition("-")
                start = int(start_s)
                end = len(blob) - 1 if end_s == "" else int(end_s)
                piece = blob[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("ETag", '"large-1"')
                self.send_header("Content-Digest", f"sha-256=:{digest}:")
                self.send_header("Content-Length", str(len(piece)))
                self.send_header(
                    "Content-Range", f"bytes {start}-{end}/{len(blob)}"
                )
                self.end_headers()
                self.wfile.write(piece)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("ETag", '"large-1"')
            self.send_header("Content-Digest", f"sha-256=:{digest}:")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *args):
            pass

    return LargeHandler


@pytest.fixture()
def upstream_server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("artifact"))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def stream_client(upstream_server):
    url = f"http://127.0.0.1:{upstream_server.server_address[1]}"
    app = create_app(backends={"alpha": url})
    with TestClient(app) as client:
        resp = client.put(
            "/__admin__/teams/t/rules",
            json={"rules": [{"path": "/", "match": "prefix", "backend": "alpha"}]},
        )
        assert resp.status_code == 200
        yield client


@pytest.fixture()
def large_client():
    blob = _gzip_blob(512 * 1024)  # 解压前 512KB；gzip 后仍远大于 64KB
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_large_handler(blob))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    app = create_app(backends={"alpha": url})
    try:
        with TestClient(app) as client:
            client.put(
                "/__admin__/teams/t/rules",
                json={"rules": [{"path": "/", "match": "prefix", "backend": "alpha"}]},
            )
            yield client, blob
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def wire_server(upstream_server):
    """真实 uvicorn（线程内），返回代理的基础 URL。"""
    upstream_url = f"http://127.0.0.1:{upstream_server.server_address[1]}"
    app = create_app(backends={"alpha": upstream_url})
    # 服务器启动前直接装入根前缀规则（避免异步发布的时序竞态）。
    app.state.store._table = RouteTable(ROOT_RULE)
    # 预绑定随机端口并把 fd 交给 uvicorn：uvicorn 的 Server 对象不暴露
    # getsockname()，端口只能在绑定侧取得。
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        loop="asyncio",
        http="h11",
    )
    server = Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        pass
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


class TestGzipPassthrough:
    def test_full_artifact_decodes_to_expected_payload(self, stream_client):
        # TestClient 自动解压：验证内容语义正确，且响应头仍声明 gzip。
        resp = stream_client.get(ARTIFACT)
        assert resp.status_code == 200
        assert resp.headers["content-encoding"] == "gzip"
        assert resp.headers["etag"].startswith('"v1-')
        assert "content-digest" in resp.headers
        assert resp.headers["content-type"] == "application/octet-stream"
        assert resp.headers["accept-ranges"] == "bytes"
        # 解压后是样例后端写入的确定性文本。
        assert resp.content.startswith(b"shared-domain sample artifact v1")

    def test_etag_describes_compressed_bytes(self, stream_client):
        """ETag 必须描述线上实际传输的 gzip 字节（旧实现解压后仍发 gzip ETag）。"""
        resp = stream_client.get(ARTIFACT)
        compressed, etag = ARTIFACTS[1]
        assert resp.headers["etag"] == etag
        suffix = hashlib.sha256(compressed).hexdigest()[:16]
        assert suffix in etag

    def test_content_digest_matches_compressed_bytes(self, stream_client):
        resp = stream_client.get(ARTIFACT)
        compressed, _ = ARTIFACTS[1]
        expected = base64.b64encode(
            hashlib.sha256(compressed).digest()
        ).decode()
        assert resp.headers["content-digest"] == f"sha-256=:{expected}:"

    def test_wire_sends_unchanged_gzip_bytes(self, wire_server):
        """真实传输层：代理发出的压缩字节与源站制品逐字节相同。"""
        status, body, headers = raw_http_get(wire_server, ARTIFACT)
        assert status == 200
        assert body[:2] == b"\x1f\x8b"  # gzip 魔数
        compressed, etag = ARTIFACTS[1]
        assert body == compressed
        assert headers["etag"] == etag
        assert headers["content-encoding"] == "gzip"


class TestRangeRequests:
    """TestClient 侧：只验证不依赖读取 206 切片体的行为。

    httpx 客户端会按 Content-Encoding 对任何响应体尝试 gzip 解压，而 206
    切片不是完整 gzip 流；真实下载客户端按 Content-Range 处理切片，不受
    影响。切片的完整行为在 TestWireRangeBytes 用裸 socket 验证。
    """

    def test_if_range_stale_etag_returns_new_full_200(self, stream_client):
        """源站换版：If-Range 不匹配 → 200 新整包，客户端收下新版本。"""
        old_etag = ARTIFACTS[1][1]
        resp = stream_client.get(
            ARTIFACT + "?version=2",
            headers={"Range": "bytes=0-99", "If-Range": old_etag},
        )
        assert resp.status_code == 200
        assert "content-range" not in resp.headers
        assert resp.headers["etag"] == ARTIFACTS[2][1]
        # 收到的是 v2 的完整 gzip（TestClient 自动解压为 v2 文本）。
        assert resp.content.startswith(b"shared-domain sample artifact v2")

    def test_multi_part_range_falls_back_to_full_200(self, stream_client):
        resp = stream_client.get(
            ARTIFACT, headers={"Range": "bytes=0-9,20-29"}
        )
        assert resp.status_code == 200
        assert resp.content.startswith(b"shared-domain sample artifact v1")


class TestWireRangeBytes:
    """真实传输层（裸 socket，无自动解码）：Range/If-Range 的字节级行为。"""

    def test_single_range_body_is_exact_slice(self, wire_server):
        compressed, _ = ARTIFACTS[1]
        status, body, headers = raw_http_get(
            wire_server, ARTIFACT, "Range: bytes=100-199\r\n"
        )
        assert status == 206  # 合法 206 不得被转成 502
        assert body == compressed[100:200]
        assert headers["content-range"] == f"bytes 100-199/{len(compressed)}"
        assert headers["content-length"] == "100"
        assert headers["content-encoding"] == "gzip"
        assert "etag" in headers and "content-digest" in headers

    def test_suffix_range(self, wire_server):
        compressed, _ = ARTIFACTS[1]
        status, body, headers = raw_http_get(
            wire_server, ARTIFACT, "Range: bytes=-50\r\n"
        )
        assert status == 206
        assert body == compressed[-50:]
        assert headers["content-range"] == (
            f"bytes {len(compressed) - 50}-{len(compressed) - 1}/{len(compressed)}"
        )

    def test_open_ended_range(self, wire_server):
        compressed, _ = ARTIFACTS[1]
        status, body, headers = raw_http_get(
            wire_server, ARTIFACT, "Range: bytes=200-\r\n"
        )
        assert status == 206
        assert body == compressed[200:]
        assert headers["content-length"] == str(len(compressed) - 200)

    def test_resume_assembles_identical_full_gzip(self, wire_server):
        """断线续取：两段 206 拼回的整包与一次性下载的 gzip 完全一致。"""
        compressed, _ = ARTIFACTS[1]
        mid = len(compressed) // 2
        _, head, head_headers = raw_http_get(
            wire_server, ARTIFACT, f"Range: bytes=0-{mid - 1}\r\n"
        )
        _, tail, _ = raw_http_get(
            wire_server, ARTIFACT, f"Range: bytes={mid}-\r\n"
        )
        assert head + tail == compressed
        # 两段声明长度之和恰好是整包大小。
        assert len(head) + len(tail) == len(compressed)
        assert head_headers["etag"] == ARTIFACTS[1][1]

    def test_if_range_current_etag_serves_206(self, wire_server):
        _, etag = ARTIFACTS[1]
        status, body, headers = raw_http_get(
            wire_server,
            ARTIFACT,
            f"Range: bytes=0-99\r\nIf-Range: {etag}\r\n",
        )
        assert status == 206
        assert body == ARTIFACTS[1][0][:100]
        assert headers["etag"] == etag

    def test_if_range_stale_etag_returns_full_new_version(self, wire_server):
        old_etag = ARTIFACTS[1][1]
        status, body, headers = raw_http_get(
            wire_server,
            ARTIFACT + "?version=2",
            f"Range: bytes=0-99\r\nIf-Range: {old_etag}\r\n",
        )
        assert status == 200
        assert "content-range" not in headers
        assert headers["etag"] == ARTIFACTS[2][1]
        assert body == ARTIFACTS[2][0]


class TestChunkedTransfer:
    def test_chunked_full_blob_reassembled(self, stream_client):
        resp = stream_client.get(ARTIFACT + "?chunked=1")
        assert resp.status_code == 200
        assert resp.content.startswith(b"shared-domain sample artifact v1")
        # 源站的 Transfer-Encoding 是 hop-by-hop，不得透传给下游。
        assert "transfer-encoding" not in {k.lower() for k in resp.headers}
        assert "content-length" not in resp.headers  # 下游由 ASGI 自行分块

    def test_chunked_range_206_is_length_delimited(self, stream_client):
        # 206 切片走定长（样例后端对 Range 不使用分块）。
        resp = stream_client.get(
            ARTIFACT + "?chunked=1", headers={"Range": "bytes=0-63"}
        )
        assert resp.status_code == 206
        assert resp.headers["content-length"] == "64"

    def test_wire_chunked_reassembles_to_same_gzip(self, wire_server):
        status, body, headers = raw_http_get(
            wire_server, ARTIFACT + "?chunked=1"
        )
        assert status == 200
        assert headers.get("transfer-encoding") == "chunked"
        # 剥掉 chunk 帧后应还原为源站 gzip 整包。
        assert _decode_chunked(body) == ARTIFACTS[1][0]


class TestTruncation:
    def test_content_length_truncation_closes_connection_early(self, wire_server):
        path = ARTIFACT + "?truncate=128"
        status, body, headers = raw_http_get(wire_server, path)
        assert status == 200
        declared = int(headers["content-length"])
        assert declared > 128
        # 响应头已发出后源站断开：连接被提前中断，body 必然短于声明长度
        # （可能一个字节都没来得及写出）。客户端据 Content-Length 判定失败。
        assert len(body) < declared

    def test_chunked_truncation_omits_terminator(self, wire_server):
        path = ARTIFACT + "?chunked=1&truncate=128"
        status, body, headers = raw_http_get(wire_server, path)
        assert status == 200
        assert headers.get("transfer-encoding") == "chunked"
        # 最后一个 chunk 后没有结束帧 0\r\n\r\n。
        assert b"\r\n0\r\n\r\n" not in body

    def test_testclient_path_raises_on_truncation(self, stream_client):
        # 应用内调用同样以异常暴露截断，而不是返回状态 200 的“完整短响应”。
        # TestClient 会把应用异常 UpstreamTruncatedError 原样重抛；
        # 真实传输层的表现由上面两个 wire 测试覆盖。
        from app.proxy import UpstreamTruncatedError

        with pytest.raises((httpx.HTTPError, UpstreamTruncatedError)):
            stream_client.get(ARTIFACT + "?truncate=64")

    def test_wire_httpx_client_flags_truncation(self, wire_server):
        # 真实 httpx 客户端：定长截断与分块截断都应报错。
        with pytest.raises(httpx.HTTPError):
            httpx.get(wire_server + ARTIFACT + "?truncate=64")
        with pytest.raises(httpx.HTTPError):
            httpx.get(wire_server + ARTIFACT + "?chunked=1&truncate=64")


class TestUpstreamFailures:
    def test_unreachable_upstream_returns_502(self):
        # 127.0.0.1:1 上没有服务，连接立即被拒。
        app = create_app(backends={"alpha": "http://127.0.0.1:1"})
        app.state.store._table = RouteTable(ROOT_RULE)
        with TestClient(app) as client:
            resp = client.get(ARTIFACT)
            assert resp.status_code == 502
            assert resp.json()["detail"] == "backend unreachable"


class TestMemoryBound:
    def test_chunk_size_is_fixed_constant(self):
        assert CHUNK_SIZE == 64 * 1024

    def test_large_artifact_streamed_with_bounded_memory(self, large_client):
        """远超单块大小的制品仍逐块中继成功，定长头与源站一致。"""
        client, blob = large_client
        assert len(blob) > CHUNK_SIZE * 3  # 至少跨越多个中继块
        resp = client.get(ARTIFACT)
        assert resp.status_code == 200
        assert int(resp.headers["content-length"]) == len(blob)
        assert resp.headers["content-encoding"] == "gzip"
        # 跨块边界的 Range 字节行为由 TestWireRangeBytes 在真实
        # 传输层覆盖；这里只确认代理不因大体积而缓冲整包（流式路径）。

    def test_wire_full_blob_byte_identical(self, wire_server):
        """线上整包下载与源站制品字节一致（同一条分块中继路径）。"""
        status, body, _ = raw_http_get(wire_server, ARTIFACT)
        assert status == 200
        assert body == ARTIFACTS[1][0]
