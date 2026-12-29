"""HTTP request body helpers with streaming size enforcement."""

from __future__ import annotations

from fastapi import Request

from localkpay.core.errors import DomainError

MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_MOCK_CHECKOUT_BODY_BYTES = 16 * 1024  # 16 KiB


class PayloadTooLargeError(DomainError):
    """Raised when an incoming HTTP request body exceeds the configured byte limit."""

    def __init__(self, message: str = "요청 본문이 허용 크기를 초과했습니다.") -> None:
        super().__init__(code="PAYLOAD_TOO_LARGE", message=message, status_code=413)


async def read_body_limited(request: Request, max_bytes: int) -> bytes:
    """Read request body incrementally while enforcing a strict upper bound on bytes received.

    Raises PayloadTooLargeError immediately if Content-Length or streamed bytes exceed max_bytes.
    Caches the read body on the Starlette Request so downstream handlers can still read it.
    """
    content_length_hdr = request.headers.get("content-length")
    if content_length_hdr:
        try:
            if int(content_length_hdr) > max_bytes:
                raise PayloadTooLargeError()
        except ValueError:
            pass

    cached = getattr(request, "_body", None)
    if isinstance(cached, bytes):
        if len(cached) > max_bytes:
            raise PayloadTooLargeError()
        return cached

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError()
        chunks.append(chunk)

    body = b"".join(chunks)
    request._body = body
    return body
