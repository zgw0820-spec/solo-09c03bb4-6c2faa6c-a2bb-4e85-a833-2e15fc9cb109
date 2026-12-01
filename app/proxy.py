"""GET 转发的流式中继。

设计约束（对应制品下载场景）：

- 源站字节原样转发，**不做任何解码/解压**。gzip 制品的压缩字节、
  ``Content-Encoding``、``ETag``、``Content-Digest``、``Content-Range``
  全部按源站给出的形态保留，因此 ETag 始终与实际字节匹配，
  单段 ``Range`` 的 206 不会被误转成 502。
- 转发单位是固定大小（:data:`CHUNK_SIZE`）的内存块，逐块读取逐块写出，
  每笔下载在代理上占用的内存有固定上限，与制品总体积无关。
- 源站提前断开（定长响应字节不足、分块流缺少结束帧）时抛出
  :class:`UpstreamTruncatedError`；响应头已发出的情况下连接会被中断，
  客户端能明确识别下载失败，而不是收到一个看似完整的截断制品。
"""
from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
from starlette.responses import StreamingResponse

#: 单块中继字节数。每路并发下载的稳态内存上限约为该值的常数倍
#: （上游一块 + 下游传输层待写一块），与响应总大小无关。
CHUNK_SIZE = 64 * 1024

#: RFC 7230 hop-by-hop 头：逐连接有效，不得跨代理转发。
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

#: 请求侧额外跳过的头：Host 由代理与源站的连接自行确定；
#: GET 无请求体，Content-Length 没有可保留的语义。
_SKIP_REQUEST_HEADERS = _HOP_BY_HOP | {"host", "content-length"}

#: 响应侧只跳过 hop-by-hop。特别地：
#: - content-encoding 必须保留（代理不解压，字节仍是 gzip）；
#: - content-length 必须保留（定长响应的字节承诺，截断时客户端可据此发现）；
#: - etag / content-digest / content-range 原样透传。
_SKIP_RESPONSE_HEADERS = _HOP_BY_HOP


class UpstreamTruncatedError(Exception):
    """源站在声明的响应体传完之前断开了连接。"""


def filter_request_headers(headers: httpx.Headers) -> dict[str, str]:
    """构造发往源站的请求头（Range / If-Range 等条件头原样保留）。"""
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in _SKIP_REQUEST_HEADERS
    }


def _response_raw_headers(upstream: httpx.Response) -> list[tuple[bytes, bytes]]:
    return [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in upstream.headers.multi_items()
        if k.lower() not in _SKIP_RESPONSE_HEADERS
    ]


def _declared_content_length(upstream: httpx.Response) -> int | None:
    """源站声明的定长字节数；分块传输（无 Content-Length）时为 None。"""
    raw = upstream.headers.get("content-length")
    if raw is None:
        return None
    try:
        length = int(raw)
    except ValueError:
        return None
    return length if length >= 0 else None


async def _relay_body(upstream: httpx.Response) -> AsyncIterator[bytes]:
    """逐块转发源站的**原始（未解压）字节**，并校验传输完整性。

    定长响应：实际收到的字节数必须等于 Content-Length，少了说明源站
    提前断开；分块响应：源站流意外结束时 httpx 会抛 RemoteProtocolError，
    同样转换为 :class:`UpstreamTruncatedError`。
    """
    expected = _declared_content_length(upstream)
    received = 0
    try:
        # aiter_raw 绕过 httpx 的内容解码：gzip 字节一个不动地转发。
        async for chunk in upstream.aiter_raw(CHUNK_SIZE):
            if not chunk:
                continue
            received += len(chunk)
            if expected is not None and received > expected:
                raise UpstreamTruncatedError(
                    f"upstream sent more bytes than Content-Length: "
                    f"{received} > {expected}"
                )
            yield chunk
        if expected is not None and received != expected:
            raise UpstreamTruncatedError(
                f"upstream closed early: received {received} of {expected} bytes"
            )
    except httpx.RemoteProtocolError as exc:
        # 分块流被中途切断、连接被对端重置等。
        raise UpstreamTruncatedError(f"upstream stream broken: {exc}") from exc
    finally:
        # 确保连接归还连接池；截断场景下未读完的流被主动关闭。
        await upstream.aclose()


def build_relay_response(upstream: httpx.Response) -> StreamingResponse:
    """把已返回响应头的源站响应包装成流式中继响应。

    状态码（含 206/200）与全部端到端响应头原样转发；不设置
    Transfer-Encoding —— 源站给了 Content-Length 就走定长，否则由
    ASGI 服务器对下游自动采用分块传输。
    """
    response = StreamingResponse(
        content=_relay_body(upstream),
        status_code=upstream.status_code,
    )
    response.raw_headers = _response_raw_headers(upstream)
    return response
