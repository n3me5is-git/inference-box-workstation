import asyncio
import math
import subprocess
import sys
import time
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import urlsplit

from ddgs.engines import ENGINES
from duckduckgo_mcp_server.server import DuckDuckGoSearcher
from fastapi import HTTPException
import httpx
from mcp_server_fetch import readability_js
from mcp_server_fetch.simplify import FAILED as FETCH_SIMPLIFY_FAILED
from mcp_server_fetch.server import (
    DEFAULT_USER_AGENT_AUTONOMOUS,
    check_may_autonomously_fetch_url,
    fetch_url,
)

from .web_limits import MAX_RESULT_BYTES, MIN_RESULT_BYTES

MCP_VERSION = "2025-11-25"
SEARCH_DEADLINE = 30
PROVIDER_COOLDOWN = 60
provider_retry_at = {}
RESULT_LIMIT = {"type": "integer", "minimum": MIN_RESULT_BYTES, "maximum": MAX_RESULT_BYTES,
                "description": "Maximum UTF-8 bytes for this result, within the server limit"}
DDG_TOOL = {"name": "duckduckgo_search", "description": "Search the public web with DuckDuckGo",
            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"},
                            "count": {"type": "integer", "minimum": 1, "maximum": 10},
                            "max_result_bytes": RESULT_LIMIT}, "required": ["query"]}}
FETCH_TOOL = {"name": "fetch", "description": "Fetch public web content as Markdown with the reference Fetch MCP server",
              "inputSchema": {"type": "object", "properties": {"url": {"type": "string"},
                              "max_length": {"type": "integer", "minimum": 1, "maximum": 24000},
                              "start_index": {"type": "integer", "minimum": 0},
                              "max_result_bytes": RESULT_LIMIT}, "required": ["url"]}}
TOOLS = [DDG_TOOL, FETCH_TOOL]


class _WindowlessFetchSubprocess:
    def __getattr__(self, name):
        return getattr(subprocess, name)

    @staticmethod
    def Popen(*args, **kwargs):
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        return subprocess.Popen(*args, **kwargs)

    @staticmethod
    def run(*args, **kwargs):
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        return subprocess.run(*args, **kwargs)


if sys.platform == "win32":
    # Keep upstream Fetch's bounded worker and timeout cleanup, with no Windows console.
    # This dependency-local adapter leaves other subprocess callers alone.
    readability_js.subprocess = _WindowlessFetchSubprocess()


class ToolContext:
    """Discard upstream tool diagnostics to keep queries out of server logs."""

    async def info(self, *_args, **_kwargs):
        pass

    debug = warning = error = info


class DuckDuckGoHTMLSearcher(DuckDuckGoSearcher):
    async def _request(self, data, ctx):
        # Reuse the MCP parser and rate limiter with DuckDuckGo's public HTML GET form.
        params = {name: value for name, value in data.items() if value}
        headers = {"User-Agent": "Inference Box/0.1 (local gateway; module: public web search)"}
        async with httpx.AsyncClient(trust_env=False, timeout=4, headers=headers) as client:
            reply = await client.get(self.BASE_URL + "/", params=params)
        if reply.status_code == 429:
            pause_provider("duckduckgo", retry_delay(reply.headers.get("Retry-After")))
        return reply.text if reply.status_code == 200 else ""


@lru_cache(maxsize=1)
def duckduckgo():
    return DuckDuckGoHTMLSearcher(backend="auto", ref_url_threshold=0)


async def fetch(url, max_length=5000, start_index=0):
    if not isinstance(url, str) or len(url) > 2048:
        raise HTTPException(400, "Invalid URL")
    if type(max_length) is not int or not 1 <= max_length <= 24000:
        raise HTTPException(400, "Invalid max_length")
    if type(start_index) is not int or not 0 <= start_index <= 5_000_000:
        raise HTTPException(400, "Invalid start_index")

    async def read():
        target = urlsplit(url)
        if target.scheme not in {"https", "http"} or not target.hostname or target.username or target.password:
            raise ValueError("A public HTTP(S) URL is required")
        if target.port is not None and target.port != (443 if target.scheme == "https" else 80):
            raise ValueError("Use the standard HTTP(S) port")
        # Use the upstream Fetch guard, connection pinning, redirect checks and Markdown conversion.
        agent = DEFAULT_USER_AGENT_AUTONOMOUS
        await check_may_autonomously_fetch_url(url, agent, allow_private_ips=False)
        text, note = await fetch_url(url, agent, timeout_ms=10000, allow_private_ips=False,
                                     check_robots_txt=True, use_readability_js=False)
        if text == FETCH_SIMPLIFY_FAILED:
            raise ValueError("Fetch could not simplify the HTML")
        end = start_index + max_length
        return {"url": url, "text": text[start_index:end],
                "next_start_index": end if end < len(text) else None}

    try:
        return await asyncio.wait_for(read(), 22)
    except Exception as exc:
        raise HTTPException(502, "Public page unavailable or blocked by Fetch") from exc


async def duckduckgo_web(query, count):
    rows = await duckduckgo().search(query, ToolContext(), max_results=count)
    return [{"title": item.title, "url": item.link, "snippet": item.snippet, "provider": "duckduckgo"}
            for item in rows]


async def ddgs_web(query, count, backend):
    if backend not in ENGINES["text"]:
        return []

    def run():
        # Preserve provider HTTP errors that the DDGS aggregator would otherwise discard.
        engine = ENGINES["text"][backend](timeout=5)
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=True) as client:
            def request(*args, **kwargs):
                reply = client.request(*args, **kwargs)
                reply.raise_for_status()
                return reply.text

            engine.request = request
            rows = engine.search(query) or []
        return [{"title": row.title, "url": row.href, "snippet": row.body, "provider": backend}
                for row in rows[:count]]

    return await asyncio.to_thread(run)


async def instant_answers(query, _count):
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        reply = await client.get("https://api.duckduckgo.com/", params={
            "q": query, "format": "json", "no_html": 1, "no_redirect": 1,
        })
    reply.raise_for_status()
    data = reply.json()
    items = [{"FirstURL": data.get("AbstractURL"), "Text": data.get("AbstractText")}, *data.get("RelatedTopics", [])]
    return [{"title": item["Text"].split(" - ", 1)[0][:120], "url": item.get("FirstURL"),
             "snippet": item["Text"], "provider": "duckduckgo-instant"} for item in items if item.get("Text")]


def retry_delay(header):
    if header:
        try:
            return max(1, int(header))
        except ValueError:
            try:
                date = parsedate_to_datetime(header)
                if date.tzinfo is not None:
                    return max(1, math.ceil(date.timestamp() - time.time()))
            except (TypeError, ValueError, OverflowError):
                pass
    return PROVIDER_COOLDOWN


def pause_provider(provider, delay):
    provider_retry_at[provider] = max(provider_retry_at.get(provider, 0), time.monotonic() + delay)


async def provider_rows(provider, call, timeout, throttled):
    if provider_retry_at.get(provider, 0) > time.monotonic():
        throttled.add(provider)
        return []
    try:
        rows = await asyncio.wait_for(call(), timeout)
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 429:
            return []
        delay = retry_delay(error.response.headers.get("Retry-After"))
    except Exception:
        return []
    else:
        if provider_retry_at.get(provider, 0) > time.monotonic():
            throttled.add(provider)
        return rows
    pause_provider(provider, delay)
    throttled.add(provider)
    return []


def valid_results(rows, count):
    results = {}
    for row in rows:
        url = row.get("url")
        if not isinstance(url, str) or not row.get("title"):
            continue
        try:
            target = urlsplit(url)
        except ValueError:
            continue
        if target.scheme in {"http", "https"} and target.hostname:
            results.setdefault(url, row)
    return list(results.values())[:count]


async def search(query, count=5, backend="duckduckgo", attempts=2):
    if not isinstance(query, str) or not query.strip() or len(query) > 512 or type(count) is not int or not 1 <= count <= 10:
        raise HTTPException(400, "Search requires a query and a result count from 1 to 10")
    query = query.strip()
    throttled = set()
    try:
        async with asyncio.timeout(SEARCH_DEADLINE):
            for attempt in range(attempts):
                if backend in {"duckduckgo", "auto"}:
                    rows = valid_results(await provider_rows("duckduckgo", lambda: duckduckgo_web(query, count),
                                                             8, throttled), count)
                    if rows:
                        return rows
                if backend in {"mojeek", "auto"}:
                    providers = ("yahoo", "mojeek", "wikipedia") if backend == "auto" else ("mojeek",)
                    batches = await asyncio.gather(*(provider_rows(name, lambda name=name: ddgs_web(query, count, name),
                                                                    7, throttled) for name in providers))
                    rows = valid_results((row for batch in batches for row in batch), count)
                    if rows:
                        return rows
                if backend in {"duckduckgo", "auto"}:
                    rows = valid_results(await provider_rows("duckduckgo", lambda: instant_answers(query, count),
                                                             6, throttled), count)
                    if rows:
                        return rows
                if backend in throttled or attempt + 1 >= attempts:
                    break
                await asyncio.sleep(0.35 * (attempt + 1))
    except TimeoutError:
        if not throttled:
            raise HTTPException(504, "The public web search timed out") from None
    if throttled:
        delay = max(1, math.ceil(min(provider_retry_at[name] for name in throttled) - time.monotonic()))
        raise HTTPException(429, "The web search provider is rate limited", headers={"Retry-After": str(delay)})
    raise HTTPException(502, "The configured search provider did not return results")
