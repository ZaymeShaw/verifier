"""Bounded JSON HTTP requests shared by authentication and business calls."""
import json
from typing import Any

import httpx2 as httpx

MAX_BODY = 1024 * 1024


class UpstreamFailure(Exception):
    """Only a fixed error category is exposed to MCP callers."""


async def request_json(client: httpx.AsyncClient, method: str, url: str, *, allow_sse=False, **kwargs) -> Any:
    # Stream and bound responses; never expose auth URLs, headers or error bodies.
    async with client.stream(method, url, **kwargs) as response:
        if not 200 <= response.status_code < 300:
            raise UpstreamFailure("upstream_http_error")
        body = bytearray()
        async for part in response.aiter_bytes():
            body.extend(part)
            if len(body) > MAX_BODY:
                raise UpstreamFailure("response_too_large")
    if allow_sse and response.headers.get("content-type", "").split(";", 1)[0].strip() == "text/event-stream":
        # Use the same maintained SSE decoder as the MCP SDK. The MCP tool
        # returns a bounded event list after EOF; no business-specific merging.
        buffered = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=bytes(body), request=response.request)
        events = []
        try:
            async for event in httpx.EventSource(buffered, max_event_size=MAX_BODY):
                try:
                    data = json.loads(event.data)
                except ValueError:
                    data = event.data
                events.append({"event": event.event, "data": data, "id": event.id})
        except httpx.SSEError:
            raise UpstreamFailure("invalid_sse_response") from None
        return {"events": events}
    try:
        return json.loads(body)
    except (ValueError, UnicodeError):
        raise UpstreamFailure("invalid_json_response") from None
