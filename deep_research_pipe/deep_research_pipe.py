"""
title: Deep Research
author: mdelponte
version: 3.0.3
license: MIT
description: >
    A deep research pipe that takes a user query, generates a research plan,
    presents it for confirmation, then runs a section-attributed, gap-driven
    research loop and writes a structured, citation-grounded report. Searching
    and page reading are delegated to the companion MCP server's `search_web`
    (Brave LLM Context: relevance-ranked excerpts plus source metadata) and
    `fetch_page` (browser-first acquisition, quality gate, Firecrawl fallback,
    Tika documents, Reddit, and YouTube transcripts) tools, attached to Open
    WebUI as an MCP tool server. Fetched pages are relevance-extracted (the
    passages matching each query, not the page head), de-duplicated, and the
    loop follows promising in-page links (multi-hop) and biases toward recent
    sources when the topic is time-sensitive. A page that can't be read still
    contributes its search excerpts. The report is written section by section
    against each section's own sources under one global citation index.
required_open_webui_version: 0.12.4
"""

import asyncio
import codecs
from email.utils import parsedate_to_datetime
import json
import logging
import math
import re
from datetime import datetime, timezone
from urllib.parse import (
    urlparse,
    urlunparse,
    parse_qsl,
    urlencode,
)
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
)

from pydantic import BaseModel, Field

from open_webui.utils.chat import generate_chat_completion
from open_webui.utils.misc import pop_system_message, get_last_user_message
from open_webui.models.config import Config
from open_webui.models.users import Users

# ---------------------------------------------------------------------------
# Logger
# ---------------------------------------------------------------------------
_PIPE_NAME = "deep_research"


def _setup_logger() -> logging.Logger:
    logger = logging.getLogger(_PIPE_NAME)
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        logger.addHandler(handler)
        logger.propagate = False
    return logger


log = _setup_logger()

# Marker we embed in the message body so we can detect that this
# conversation already contains a completed research report. A later message
# in the same chat is then answered as a follow-up question about the report
# instead of starting a second research run. Uses an HTML comment so it stays
# invisible in rendered Markdown while surviving raw-message persistence; the
# legacy plain-text marker is still recognized for existing chats.
_DONE_MARKER = "\n\n<!-- DEEP-RESEARCH-COMPLETE -->"
_LEGACY_DONE_MARKER = "\n\n---DEEP-RESEARCH-COMPLETE---"
_DONE_MARKERS = (
    _DONE_MARKER,
    _DONE_MARKER.strip(),
    _LEGACY_DONE_MARKER,
    _LEGACY_DONE_MARKER.strip(),
)


# ---------------------------------------------------------------------------
# MCP tool layer
#
# The pipe no longer fetches anything itself. It calls two tools on the
# companion MCP server, which owns search (Brave LLM Context) and the whole
# page-acquisition ladder (SSRF guard, FlareSolverr, quality gate, Firecrawl,
# Tika, Reddit, YouTube transcripts). Open WebUI hands a pipe every tool
# resolved for the chat in `__tools__`, keyed "<server id>_<tool name>"; when
# the server isn't attached to the chat the pipe connects to it directly
# through Open WebUI's own MCP connection settings.
# ---------------------------------------------------------------------------

SEARCH_TOOL = "search_web"
FETCH_TOOL = "fetch_page"
_REQUIRED_TOOLS = (SEARCH_TOOL, FETCH_TOOL)
# Open WebUI 0.13.5+ replaces these characters with "_" in ``__tools__`` keys, so
# a connection ID such as "my.server" or "tether:abc" is keyed "my_server_...".
_REGISTRY_KEY_UNSAFE_RE = re.compile(r"[^a-zA-Z0-9_-]")

# search_web rejects queries over 600 characters or 75 words; LLM-written
# queries are trimmed to fit rather than failing the call.
_SEARCH_QUERY_MAX_CHARS = 600
_SEARCH_QUERY_MAX_WORDS = 75

# fetch_page formats whose content is markdown (links, heading anchors).
_MARKDOWN_FORMATS = ("markdown", "section")


class ToolCallError(RuntimeError):
    """An MCP tool call failed: a tool error (isError), a transport failure, a
    timeout, or a result without a JSON object payload."""


def _parse_tool_result(result: Any) -> Dict[str, Any]:
    """Return the JSON object payload of an Open WebUI MCP tool result.

    Open WebUI's ``MCPClient.call_tool`` returns the MCP content list
    (``[{"type": "text", "text": "<json>"}, ...]``) and raises on ``isError``.
    From 0.13.0, a tool that declares an MCP App UI returns an ``MCPAppResult``
    instead, whose ``context`` holds that same list. This server's text block
    is the JSON payload (identical to its structuredContent), so the first text
    block that parses to an object wins.
    """
    context = getattr(result, "context", None)
    if isinstance(context, list):
        result = context
    if isinstance(result, dict) and "type" not in result:
        return result
    items = result if isinstance(result, list) else [result]
    for item in items:
        text = item.get("text") if isinstance(item, dict) else item
        if not isinstance(text, str):
            continue
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    raise ToolCallError("tool returned no JSON object payload")


def _tools_from_registry(
    registry: Any, server_id: str = ""
) -> Optional[Tuple[str, Dict[str, Callable[..., Any]]]]:
    """Find search_web + fetch_page callables in Open WebUI's ``__tools__``.

    MCP entries are keyed ``"<server id>_<tool name>"`` with ``type == "mcp"``
    and an async ``callable(**kwargs)``; 0.13.5+ replaces characters outside
    ``[a-zA-Z0-9_-]`` in the key with ``_``. Returns ``(server_id, {tool:
    callable})`` for a server that exposes both tools (restricted to
    `server_id`, raw or sanitized, when given), or ``None``.
    """
    wanted = (
        {server_id, _REGISTRY_KEY_UNSAFE_RE.sub("_", server_id)} if server_id else set()
    )
    servers: Dict[str, Dict[str, Callable[..., Any]]] = {}
    for key, entry in (registry or {}).items():
        if not isinstance(entry, dict) or entry.get("type") != "mcp":
            continue
        fn = entry.get("callable")
        if not callable(fn):
            continue
        for tool in _REQUIRED_TOOLS:
            suffix = f"_{tool}"
            if isinstance(key, str) and key.endswith(suffix) and len(key) > len(suffix):
                servers.setdefault(key[: -len(suffix)], {})[tool] = fn
    candidates = sorted(
        sid
        for sid, fns in servers.items()
        if all(t in fns for t in _REQUIRED_TOOLS) and (not wanted or sid in wanted)
    )
    if not candidates:
        return None
    return candidates[0], servers[candidates[0]]


# Embedding rerank safeguards (per-run context).
_EMBED_BATCH_SIZE = 64
_EMBED_MAX_CONCURRENT = 4
_EMBED_TIMEOUT_SECONDS = 30.0
_EMBED_MAX_CONSECUTIVE_FAILURES = 2

# Cap parallel report section drafts to avoid provider 429s / local queue timeouts.
_MAX_CONCURRENT_REPORT_SECTIONS = 4
# Character budgets for compression chunks and report synthesis input.
_COMPRESS_CHUNK_CHARS = 15000
_SYNTHESIS_INPUT_MAX_CHARS = 30000


def _source_sections(src: Dict[str, Any]) -> List[str]:
    """Return all section names attributed to a collected source (deduplicated,
    preserving order). Supports both multi-section ``sections`` lists and the
    legacy single ``section`` string."""
    out: List[str] = []
    raw_secs = src.get("sections")
    if isinstance(raw_secs, (list, tuple, set)):
        for sec in raw_secs:
            s = str(sec or "").strip()
            if s and s not in out:
                out.append(s)
    primary = str(src.get("section") or "").strip()
    if primary and primary not in out:
        out.insert(0, primary)
    return out or ["General"]


def _attach_section(src: Dict[str, Any], section: str) -> bool:
    """Attribute `section` to an already-collected source dict. Returns True if
    `section` was newly added."""
    sec = (section or "").strip()
    if not sec or src.get("url") == "compressed_summary":
        return False
    secs = _source_sections(src)
    if sec in secs:
        return False
    secs.append(sec)
    src["sections"] = secs
    return True


def _normalize_section_heading(text: str, title: str) -> str:
    """Ensure a drafted section begins with a level-2 (``##``) Markdown heading.

    Rewrites H1 headings (or an H3+ matching the section title) to ``##``, keeps
    valid ``##`` headings as-is, and prepends ``## {title}`` when the model
    omitted the section heading or jumped straight to a ``###`` subsection.
    """
    text = (text or "").strip()
    if not text:
        return f"## {title}"
    first_line = text.split("\n", 1)[0].strip()
    m = re.match(r"^(#{1,6})\s+(.+?)\s*$", first_line)
    if m:
        level = len(m.group(1))
        heading = m.group(2).strip()
        if level == 2:
            return text
        if level == 1 or heading.lower() == title.lower():
            rest = text.split("\n", 1)[1].lstrip("\n") if "\n" in text else ""
            return f"## {heading}\n\n{rest}" if rest else f"## {heading}"
    return f"## {title}\n\n{text}"


class _EmbedContext:
    """Per-run embedding state: cached RAG config, query-vector cache,
    concurrency semaphore, and circuit breaker.

    Created once per ``_research_loop`` so state never leaks between concurrent
    chats and a transient failure in one run never permanently disables
    embeddings for future runs.
    """

    def __init__(self) -> None:
        self.cfg: Optional[Dict[str, Any]] = None
        self.cfg_lock = asyncio.Lock()
        self.sem = asyncio.Semaphore(_EMBED_MAX_CONCURRENT)
        self.query_cache: Dict[str, Optional[List[float]]] = {}
        self.query_locks: Dict[str, asyncio.Lock] = {}
        self.disabled = False
        self.consecutive_failures = 0
        self.fallback_logged = False


class ResearchTools:
    """One research run's handle on the MCP server's search_web / fetch_page.

    `invoke(tool_name, args)` performs the raw call — either a ``__tools__``
    callable or a pipe-owned ``MCPClient`` — and this class adds the per-call
    timeout, per-run search caching, result parsing, and mapping onto the
    shapes the research loop consumes. Instances are per run, so `last_error`
    and cached results never leak between concurrent chats.
    """

    def __init__(
        self,
        server_id: str,
        invoke: Callable[[str, Dict[str, Any]], Awaitable[Any]],
        *,
        timeout: float,
        num_results: int,
        default_time_range: str,
    ):
        self.server_id = server_id
        self._invoke = invoke
        self._timeout = timeout
        self._num_results = num_results
        self._default_time_range = default_time_range
        self.last_error = ""
        self._search_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._search_locks: Dict[Tuple[str, str], asyncio.Lock] = {}

    async def call(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Call `tool` and return its JSON payload, or raise ``ToolCallError``.

        Uses ``asyncio.timeout`` rather than ``wait_for`` so the call stays in
        the caller's task (Open WebUI's MCP client must not be torn down from a
        foreign task). Task cancellation is never swallowed.
        """
        try:
            if self._timeout > 0:
                async with asyncio.timeout(self._timeout):
                    raw = await self._invoke(tool, args)
            else:
                raw = await self._invoke(tool, args)
            return _parse_tool_result(raw)
        except ToolCallError:
            raise
        except TimeoutError as e:
            raise ToolCallError(f"{tool} timed out after {self._timeout:g}s") from e
        except Exception as e:
            raise ToolCallError(str(e) or type(e).__name__) from e

    async def search(self, query: str, time_range: str = "") -> List[Dict[str, Any]]:
        """Run search_web and map its results to ``{title, url, snippet,
        published_date}``. ``snippet`` is Brave's query-relevant excerpts joined
        one per line. Successful responses are cached per normalized
        ``(query, time_range)`` for the duration of the run so Phase 2 reuses
        Phase 1 exploratory searches. Returns ``[]`` on failure (recorded in
        `last_error`)."""
        q = " ".join((query or "").split()[:_SEARCH_QUERY_MAX_WORDS])[
            :_SEARCH_QUERY_MAX_CHARS
        ].strip()
        if not q:
            return []
        tr = (time_range or self._default_time_range or "").strip()
        cache_key = (q.lower(), tr.lower())
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return [dict(r) for r in cached]

        lock = self._search_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = self._search_cache.get(cache_key)
            if cached is not None:
                return [dict(r) for r in cached]
            args: Dict[str, Any] = {"query": q}
            if self._num_results > 0:
                args["num_results"] = self._num_results
            if tr:
                args["time_range"] = tr
            try:
                payload = await self.call(SEARCH_TOOL, args)
            except ToolCallError as e:
                self.last_error = f"{SEARCH_TOOL}: {e}"
                log.warning("search_web failed for %r: %s", q, e)
                return []
            out: List[Dict[str, Any]] = []
            for r in payload.get("results") or []:
                if not isinstance(r, dict) or not r.get("url"):
                    continue
                snippets = [
                    s.strip()
                    for s in (r.get("snippets") or [])
                    if isinstance(s, str) and s.strip()
                ]
                out.append(
                    {
                        "title": r.get("title") or r.get("site_name") or "",
                        "url": r["url"],
                        "snippet": "\n".join(snippets) or (r.get("description") or ""),
                        "published_date": r.get("page_date"),
                    }
                )
            self._search_cache[cache_key] = out
            return [dict(r) for r in out]

    async def fetch(self, url: str) -> Dict[str, Any]:
        """Read `url` with fetch_page (default text mode).

        Returns a page dict ``{url, title, text, links, kind}``: ``text`` is the
        readable content (markdown flattened to plain lines; relevance extraction
        happens later), ``links`` are the page's ``(anchor, url)`` links for
        multi-hop, and ``kind`` is fetch_page's ``format`` (or ``"failed"``, with
        empty text, when the tool raised).
        """
        try:
            payload = await self.call(FETCH_TOOL, {"url": url})
        except ToolCallError as e:
            log.debug("fetch_page failed for %s: %s", url, e)
            return {"url": url, "title": "", "text": "", "links": [], "kind": "failed"}
        content = payload.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False) if content else ""
        fmt = str(payload.get("format") or "")
        is_md = fmt in _MARKDOWN_FORMATS
        return {
            "url": payload.get("url") or url,
            "title": payload.get("title") or "",
            "text": _markdown_to_text(content) if is_md else content,
            "links": _markdown_links(content) if is_md else [],
            "kind": fmt or "text",
        }


# ---------------------------------------------------------------------------
# Markdown helpers for fetch_page content
#
# fetch_page returns markdown: links are absolute ``[anchor](url)`` (in-page
# citation markers already rewritten to their source URLs), headings carry
# ``{#anchor}`` citation markers. Links feed multi-hop following; the scoring
# text drops the markup so URLs and anchors don't dilute relevance.
# ---------------------------------------------------------------------------

# A markdown link or image. The anchor allows one level of nested brackets so
# citation markers rendered as "[[12]](url)" match; the URL allows one level of
# balanced parentheses so Wikipedia-style "Foo_(bar)" targets aren't cut short;
# an optional "title" is tolerated.
_MD_LINK_RE = re.compile(
    r"(!?)\[((?:[^\[\]\n]|\[[^\[\]\n]*\]){0,300})\]"
    r'\(((?:https?://)(?:[^\s()]|\([^\s()]*\))+)(?:\s+"[^"\n]*")?\)'
)
# An anchor that is only a citation marker ("[12]", "12", "[a]", "note 3").
_CITATION_ANCHOR_RE = re.compile(
    r"^(?:\[(?:\d{1,4}|[a-z])\]|\d{1,4}|note\s*\d{1,4})$", re.I
)
# fetch_page's image placeholder, which links to the image's file page.
_IMAGE_MARKER_PREFIX = "[Image at this location"
# How much text before a citation marker stands in for its anchor text.
_CITATION_CONTEXT_CHARS = 200
_MD_HEADING_ANCHOR_RE = re.compile(r"[ \t]*\{#[^{}\s]+\}")
_MD_LINE_PREFIX_RE = re.compile(r"^[ \t]{0,3}(?:#{1,6}|>+|[-*+]|\d+[.)])[ \t]+", re.M)
_MD_RULE_RE = re.compile(r"^[ \t]*(?:[-*_=][ \t]*){3,}$", re.M)


def _link_text(m: "re.Match[str]") -> str:
    """Replacement text for a matched link: its anchor, or nothing for a
    citation marker."""
    anchor = m.group(2).strip()
    return "" if _CITATION_ANCHOR_RE.match(anchor) else anchor


def _markdown_links(md: str) -> List[Tuple[str, str]]:
    """``(anchor_text, absolute_url)`` pairs for the non-image links in `md`.

    A citation marker (``[[12]](https://source)``, already resolved by
    fetch_page to the footnote's external source) has no useful anchor text, so
    the sentence it is attached to — the text just before it on the same line —
    stands in. That lets multi-hop rank a page's primary sources by the claim
    they support.
    """
    md = md or ""
    out: List[Tuple[str, str]] = []
    for m in _MD_LINK_RE.finditer(md):
        bang, anchor, url = m.group(1), m.group(2).strip(), m.group(3)
        if bang or anchor.startswith(_IMAGE_MARKER_PREFIX):
            continue
        if _CITATION_ANCHOR_RE.match(anchor):
            line_start = md.rfind("\n", 0, m.start()) + 1
            before = md[max(line_start, m.start() - _CITATION_CONTEXT_CHARS) : m.start()]
            anchor = _MD_LINK_RE.sub(_link_text, before).strip()
        out.append((anchor, url))
    return out


def _markdown_to_text(md: str) -> str:
    """Flatten fetch_page markdown to plain lines for relevance scoring.

    Links and images become their anchor/alt text (citation markers vanish),
    heading anchors, list/quote/heading markers, rules, and emphasis are
    dropped, and blank lines collapse. Line breaks are kept so ``_segments``
    scores paragraphs individually.
    """
    text = _MD_HEADING_ANCHOR_RE.sub("", md or "")
    text = _MD_LINK_RE.sub(_link_text, text)
    text = _MD_RULE_RE.sub("", text)
    text = _MD_LINE_PREFIX_RE.sub("", text)
    text = re.sub(r"\*{1,3}|`+", "", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


# Query-string parameters that are tracking/analytics noise rather than content
# selectors. Stripped when building a URL's dedup key so the same article linked
# with different campaign tags collapses to one. Anything starting with "utm_"
# is also dropped (handled in code).
_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "ref",
        "ref_src",
        "ref_url",
        "spm",
        "yclid",
        "_hsenc",
        "_hsmi",
    }
)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.I)
_JSON_START_RE = re.compile(r"[\[{]")


def _extract_json(raw: str) -> Any:
    """Best-effort parse of a JSON object/array from an LLM reply.

    Models often wrap JSON in ``` fences or surround it with a sentence of
    prose, which breaks a bare ``json.loads``. This tries a direct parse, any
    fenced JSON blocks, then scans for the earliest valid ``{...}`` / ``[...]``
    value via ``JSONDecoder.raw_decode`` (so a single-object array wrapped in
    prose parses as a list rather than matching the inner object first).
    Returns the parsed value, or ``None`` when nothing parseable is found.
    """
    if not raw:
        return None
    s = raw.strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    for m in _JSON_FENCE_RE.finditer(s):
        block = m.group(1).strip()
        if not block:
            continue
        try:
            return json.loads(block)
        except Exception:
            continue
    decoder = json.JSONDecoder()
    candidates: List[Tuple[int, Any]] = []
    pos = 0
    while pos < len(s):
        m = _JSON_START_RE.search(s, pos)
        if not m:
            break
        idx = m.start()
        try:
            obj, end = decoder.raw_decode(s, idx)
            if isinstance(obj, (dict, list)):
                candidates.append((end - idx, obj))
            pos = max(end, idx + 1)
        except ValueError:
            pos = idx + 1
    if candidates:
        candidates.sort(key=lambda t: t[0], reverse=True)
        return candidates[0][1]
    return None


def _normalize_plan(
    raw_plan: Any, query: str, *, require_sections: bool = False
) -> Optional[Dict[str, Any]]:
    """Validate and normalize an LLM-generated research plan dict.

    Ensures ``plan_summary``, ``recency``, ``sections`` (each a dict with
    non-empty ``title``, ``description``, and ``search_queries``), and
    ``initial_queries`` all have safe shapes. When `require_sections` is True
    (e.g. after user plan modification), returns ``None`` if no valid sections
    were present so the caller can retain the prior plan.
    """
    if not isinstance(raw_plan, dict):
        if require_sections:
            return None
        return {
            "plan_summary": f"Research plan for: {query}",
            "recency": "any",
            "sections": [
                {
                    "title": "General Overview",
                    "description": "Broad overview",
                    "search_queries": [query, f"{query} overview"],
                }
            ],
            "initial_queries": [query, f"{query} latest", f"{query} analysis"],
        }

    sections: List[Dict[str, Any]] = []
    raw_sections = raw_plan.get("sections")
    if isinstance(raw_sections, list):
        for item in raw_sections:
            if isinstance(item, dict):
                title = str(item.get("title") or "").strip()
                desc = str(item.get("description") or "").strip()
                if not title:
                    continue
                raw_qs = item.get("search_queries")
                qs = (
                    [str(q).strip() for q in raw_qs if isinstance(q, str) and q.strip()]
                    if isinstance(raw_qs, list)
                    else []
                )
                if not qs:
                    qs = [f"{query} {title}"]
                sections.append(
                    {"title": title, "description": desc, "search_queries": qs}
                )
            elif isinstance(item, str) and item.strip():
                title = item.strip()
                sections.append(
                    {
                        "title": title,
                        "description": "",
                        "search_queries": [f"{query} {title}"],
                    }
                )

    if not sections:
        if require_sections:
            return None
        sections = [
            {
                "title": "General Overview",
                "description": "Broad overview",
                "search_queries": [query, f"{query} overview"],
            }
        ]

    raw_init = raw_plan.get("initial_queries")
    initial_queries = (
        [str(q).strip() for q in raw_init if isinstance(q, str) and q.strip()]
        if isinstance(raw_init, list)
        else []
    )
    if not initial_queries:
        initial_queries = [query]

    summary = str(raw_plan.get("plan_summary") or "").strip() or (
        f"Research plan for: {query}"
    )
    recency = str(raw_plan.get("recency") or "any").strip().lower()
    return {
        "plan_summary": summary,
        "recency": recency,
        "sections": sections,
        "initial_queries": initial_queries,
    }


def _dedup_key(url: str) -> str:
    """Normalize `url` into a key for de-duplication (NOT for fetching).

    Collapses scheme (http/https treated alike), a leading ``www.``, the
    default port, a trailing slash, and tracking query params so the same
    article reached via cosmetically different URLs is only fetched/stored once.
    Falls back to the stripped original if parsing fails.
    """
    raw = (url or "").strip()
    try:
        p = urlparse(raw)
    except Exception:
        return raw
    if not p.scheme or not p.hostname:
        return raw.lower()
    host = p.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    netloc = host
    if p.port and p.port not in (80, 443):
        netloc = f"{host}:{p.port}"
    path = p.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    kept = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(kept))
    # Scheme normalized to https so http/https variants share a key.
    return urlunparse(("https", netloc, path, "", query, ""))


# ---------------------------------------------------------------------------
# Relevance extraction (improvement #1) and multi-hop link selection (#8)
#
# Instead of keeping the first N words of every page, we score the page's
# segments against the query that surfaced it and keep the most relevant ones up
# to the word budget. The same lexical scorer ranks candidate in-page links for
# multi-hop following. Pure, dependency-free, and unit-testable; an optional
# embedding ranker (when EMBEDDING_MODEL is set) layers on top in the Pipe class.
# ---------------------------------------------------------------------------

# How much of a fetched page we scan for relevant passages. Bounds memory/CPU on
# huge pages while still giving the extractor far more to choose from than the
# final SNIPPET_MAX_WORDS budget.
_RELEVANCE_SCAN_MAX_WORDS = 4000

# Roughly one "segment" (the unit we score) is at most this many words; longer
# paragraphs are split into sentence-ish chunks.
_SEGMENT_MAX_WORDS = 60

# Common words carry no topical signal, so they're dropped before scoring.
_STOPWORDS = frozenset(
    """a an and are as at be by for from has have how in into is it its of on or
    that the their them they this to was were what when where which who why will
    with about over under more most other some such than then these those you your
    we our us i""".split()
)

_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NON_WS_RE = re.compile(r"\S+")


def _truncate_words_preserving_lines(text: str, max_words: int) -> str:
    """Truncate `text` to at most `max_words` whitespace-delimited words while
    preserving original newlines and paragraph boundaries."""
    if not text or max_words <= 0:
        return text or ""
    count = 0
    for m in _NON_WS_RE.finditer(text):
        count += 1
        if count >= max_words:
            return text[: m.end()]
    return text

# Hrefs that are never worth following as a research source.
_LINK_EXCLUDE_RE = re.compile(
    r"(?:^mailto:|^tel:|^javascript:|^#)"
    r"|(?:facebook|twitter|x|instagram|linkedin|pinterest|reddit|youtube|tiktok|"
    r"t)\.(?:com|co)/(?:share|intent|sharer)"
    r"|/(?:login|signin|sign-in|signup|sign-up|register|subscribe|cart|account|"
    r"privacy|terms|cookie|advertise|contact)\b",
    re.IGNORECASE,
)


def _tokenize(text: str) -> List[str]:
    """Lowercase word tokens with stopwords removed."""
    return [
        t for t in _WORD_TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS
    ]


def _segments(text: str) -> List[str]:
    """Split text into scoring units (~sentences / short paragraphs).

    Splits per line first (fetch_page markdown, documents, and search excerpts
    keep newlines), then breaks any over-long line — a transcript or a page
    flattened into one blob — into sentence-ish chunks. Individual sentences
    exceeding ``_SEGMENT_MAX_WORDS`` (e.g. punctuation-free transcripts or
    tables) are hard-split on word boundaries. Blank fragments are dropped.
    """
    out: List[str] = []
    for para in re.split(r"\n+", text or ""):
        para = para.strip()
        if not para:
            continue
        if len(para.split()) <= _SEGMENT_MAX_WORDS:
            out.append(para)
            continue
        buf = ""
        for sent in re.split(r"(?<=[.!?])\s+", para):
            sent = sent.strip()
            if not sent:
                continue
            sent_words = sent.split()
            if len(sent_words) > _SEGMENT_MAX_WORDS:
                if buf:
                    out.append(buf.strip())
                    buf = ""
                for i in range(0, len(sent_words), _SEGMENT_MAX_WORDS):
                    out.append(" ".join(sent_words[i : i + _SEGMENT_MAX_WORDS]))
                continue
            if buf and len(buf.split()) + len(sent_words) > _SEGMENT_MAX_WORDS:
                out.append(buf.strip())
                buf = sent
            else:
                buf = (buf + " " + sent).strip() if buf else sent
        if buf:
            out.append(buf.strip())
    return out


def _score_segment(seg_tokens: set, query_tokens: set) -> float:
    """Fraction of distinct query tokens present in a segment (0..1)."""
    if not query_tokens:
        return 0.0
    return len(seg_tokens & query_tokens) / len(query_tokens)


def _cosine(a: List[float], b: List[float]) -> float:
    """Cosine similarity of two equal-length vectors (0.0 on any degeneracy).

    Pure-Python so the embedding reranker needs no numpy; the vectors are short
    (one query + a page's segments, each a few hundred dims) so this is cheap.
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


# ---------------------------------------------------------------------------
# Publish-date handling
#
# search_web reports a provider page date (``page_date``) only for some results,
# and its format isn't guaranteed (ISO 8601, RFC 822, a bare year, …). We parse
# it best-effort to: surface it in the report's reference list, break relevance
# ties toward fresher sources when the plan flagged the topic as time-sensitive,
# and flag clearly stale sources. Anything unparseable is simply treated as "no
# date" — never an error.
# ---------------------------------------------------------------------------

# How old (in days) a source may be before it's flagged "may be outdated",
# keyed by the plan's recency level. Tied to the topic's own time-sensitivity:
# an evergreen topic (no recency flag) never flags a source as stale.
_STALE_AFTER_DAYS = {"day": 7, "week": 30, "month": 180, "year": 730}

# strptime formats tried after ISO 8601 and RFC 822/2822, covering common outputs.
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d",
    "%d %B %Y",
    "%B %d, %Y",
    "%d %b %Y",
)

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _to_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC so all dates compare on one timeline."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date(raw: Optional[str]) -> Optional[datetime]:
    """Best-effort parse of a search result's page date into a UTC-aware datetime.

    Tries ISO 8601 (tolerating a trailing ``Z``/``z``), RFC 822/2822 via
    ``parsedate_to_datetime``, a handful of common formats, then a leading
    ``YYYY-MM-DD`` or bare ``YYYY``. Returns ``None`` for anything
    unparseable/blank — the caller treats that as "no date".
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        return _to_utc(datetime.fromisoformat(iso))
    except Exception:
        pass
    try:
        return _to_utc(parsedate_to_datetime(s))
    except Exception:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return _to_utc(datetime.strptime(s, fmt))
        except Exception:
            continue
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc
            )
        except ValueError:
            return None
    m = re.match(r"(\d{4})\b", s)
    if m:
        year = int(m.group(1))
        if 1900 <= year <= 2100:
            try:
                return datetime(year, 1, 1, tzinfo=timezone.utc)
            except ValueError:
                return None
    return None


def _is_stale(dt: Optional[datetime], recency: str, now: datetime) -> bool:
    """True if `dt` is older than the staleness window for `recency`.

    Only flags when the plan set a recency level (time-sensitive topic); for an
    evergreen topic (recency "") or an unparseable date, returns False.
    """
    days = _STALE_AFTER_DAYS.get(recency)
    if not days or dt is None:
        return False
    return (_to_utc(now) - _to_utc(dt)).days > days


def _extract_relevant(
    text: str, query: str, max_words: int, *, scan_max: int = _RELEVANCE_SCAN_MAX_WORDS
) -> Tuple[str, float]:
    """Return the passages of `text` most relevant to `query`, plus a 0..1 score.

    Segments are scored by query-token overlap; the highest-scoring ones are
    reassembled in document order up to `max_words`. The score is the distinct
    fraction of query tokens covered by the kept passages — comparable across
    sources, so it drives retention/compression and report ordering. When nothing
    lexically matches (e.g. a conceptual query), falls back to the head of the
    text with score 0.0 rather than dropping a possibly-relevant page.
    """
    if not (text or "").strip():
        return "", 0.0
    if scan_max > 0:
        text = _truncate_words_preserving_lines(text, scan_max)

    query_tokens = set(_tokenize(query))
    segs = _segments(text)
    if not segs or not query_tokens:
        head = " ".join(text.split()[:max_words]) if max_words > 0 else text.strip()
        return head, 0.0

    scored = [
        (_score_segment(toks, query_tokens), i, s, toks)
        for i, s in enumerate(segs)
        for toks in (set(_tokenize(s)),)
    ]
    matching = [t for t in scored if t[0] > 0]
    if not matching:
        head = " ".join(text.split()[:max_words]) if max_words > 0 else text.strip()
        return head, 0.0

    # Take the best segments by score, then restore document order for readability.
    matching.sort(key=lambda t: t[0], reverse=True)
    chosen: List[Tuple[int, str]] = []
    budget = 0
    covered: set = set()
    for score, idx, seg, toks in matching:
        seg_words = seg.split()
        wc = len(seg_words)
        if max_words > 0 and budget + wc > max_words:
            if chosen:
                break
            seg = " ".join(seg_words[:max_words])
            wc = len(seg.split())
            toks = set(_tokenize(seg))
        chosen.append((idx, seg))
        budget += wc
        covered |= toks & query_tokens
        if max_words > 0 and budget >= max_words:
            break

    chosen.sort(key=lambda t: t[0])
    passages = "\n".join(seg for _, seg in chosen)
    score = len(covered) / len(query_tokens)
    return passages, score


def _select_links(
    links: List[Tuple[str, str]], query: str, seen_keys: set, limit: int
) -> List[str]:
    """Pick up to `limit` in-page links worth following for multi-hop research.

    Ranks candidate links by how well their anchor text matches the query,
    skipping junk/nav/social/auth hrefs and anything already seen (by dedup key).
    Returns absolute hrefs, best first; only links with some query overlap.
    """
    if limit <= 0 or not links:
        return []
    query_tokens = set(_tokenize(query))
    if not query_tokens:
        return []
    ranked: List[Tuple[float, str]] = []
    seen_here: set = set()
    for anchor, href in links:
        if not href or _LINK_EXCLUDE_RE.search(href):
            continue
        if not href.lower().startswith(("http://", "https://")):
            continue
        key = _dedup_key(href)
        if key in seen_keys or key in seen_here:
            continue
        score = _score_segment(set(_tokenize(anchor)), query_tokens)
        if score <= 0:
            continue
        seen_here.add(key)
        ranked.append((score, href))
    ranked.sort(key=lambda t: t[0], reverse=True)
    return [href for _, href in ranked[:limit]]


# ---------------------------------------------------------------------------
# Pipe class
# ---------------------------------------------------------------------------
class Pipe:
    """Deep Research pipe for Open WebUI."""

    # -----------------------------------------------------------------------
    # Valves
    # -----------------------------------------------------------------------
    class Valves(BaseModel):
        # --- Model configuration ---
        RESEARCH_MODEL: str = Field(
            default="",
            description=(
                "Model ID used for research planning, query generation, "
                "snippet analysis, and final report writing. This must be an "
                "accessible Open WebUI model ID; it cannot be this pipe's ID."
            ),
        )
        EMBEDDING_MODEL: str = Field(
            default="",
            description=(
                "Optional embedding model ID for semantic relevance ranking of "
                "page passages. When set, the query and each candidate segment "
                "are embedded via Open WebUI's configured embeddings endpoint and "
                "cosine-ranked, catching synonym/paraphrase matches the lexical "
                "(keyword-overlap) scorer misses. For the 'openai'/'ollama'/"
                "'azure_openai' RAG engines this exact model ID is used; for the "
                "local engine Open WebUI's configured embedding model is used. "
                "Falls back to the lexical scorer when the endpoint isn't "
                "configured or a request fails. Blank = lexical-only (the "
                "default, no setup needed)."
            ),
        )

        # --- MCP server (search_web + fetch_page) ---
        MCP_SERVER_ID: str = Field(
            default="",
            description=(
                "ID of the MCP tool server (Admin Settings → Integrations → "
                "External Tool Servers) that provides search_web and "
                "fetch_page. Blank = auto-detect: "
                "use the server's tools when it is enabled for the chat, else "
                "connect to the first enabled MCP connection that exposes both "
                "tools."
            ),
        )
        SEARCH_RESULTS_PER_QUERY: int = Field(
            default=5,
            ge=0,
            description=(
                "Max results per search_web query (passed as num_results; the "
                "MCP server clamps it to its own configured cap). 0 = the "
                "server's cap."
            ),
        )
        SEARCH_TIME_RANGE: str = Field(
            default="",
            description=(
                "Freshness filter applied to every search: '', 'day', 'week', "
                "'month', 'year', 'all', or 'YYYY-MM-DD to YYYY-MM-DD'. Blank = "
                "the server's default. The research plan's own recency hint "
                "overrides this per run."
            ),
        )
        MAX_PAGE_FETCHES_PER_CYCLE: int = Field(
            default=10,
            ge=0,
            description=(
                "How many new search results per cycle are read in full with "
                "fetch_page. The rest (and any page that can't be read) still "
                "contribute their search_web excerpts. 0 = excerpts only (much "
                "faster, shallower)."
            ),
        )
        MAX_CONCURRENT_FETCHES: int = Field(
            default=5,
            ge=1,
            description="Max fetch_page calls in flight at once.",
        )
        TOOL_CALL_TIMEOUT: int = Field(
            default=180,
            ge=0,
            description=(
                "Seconds the pipe waits for one search_web/fetch_page call "
                "before giving up on it (the source then falls back to its "
                "search excerpts). 0 = rely on the server's own deadlines."
            ),
        )

        # --- Snippet / context control ---
        SNIPPET_MAX_WORDS: int = Field(
            default=300,
            ge=1,
            description=(
                "Max words kept per source after relevance extraction — the "
                "passages most relevant to the query are selected up to this "
                "budget (not the first N words of the page)."
            ),
        )
        MAX_TOTAL_CONTEXT_WORDS: int = Field(
            default=30000,
            ge=1,
            description=(
                "Soft cap on accumulated research context (words). When "
                "exceeded, the lowest-relevance snippets are compressed into a "
                "summary while the highest-scored ones are kept verbatim."
            ),
        )

        # --- Research cycle control ---
        MIN_RESEARCH_CYCLES: int = Field(
            default=2,
            ge=0,
            description="Minimum search-analyse cycles.",
        )
        MAX_RESEARCH_CYCLES: int = Field(
            default=5,
            ge=1,
            description="Maximum search-analyse cycles.",
        )
        QUERIES_PER_CYCLE: int = Field(
            default=3,
            ge=1,
            description="Search queries per cycle.",
        )
        MIN_SOURCES_PER_SECTION: int = Field(
            default=2,
            ge=1,
            description=(
                "Coverage target per planned section. The loop prioritises "
                "under-covered sections and keeps researching until every "
                "section has at least this many good sources (or cycles run out)."
            ),
        )
        MAX_LINK_HOPS_PER_CYCLE: int = Field(
            default=3,
            ge=0,
            description=(
                "Multi-hop budget: how many promising links found INSIDE fetched "
                "pages to follow each cycle (depth 1 only) to reach primary "
                "sources beyond the search results. 0 disables link-following."
            ),
        )
        FOLLOWUP_QUERIES_PER_CYCLE: int = Field(
            default=2,
            ge=0,
            description=(
                "Proactive thread-pulling: after each cycle a cheap LLM pass over "
                "the passages just gathered proposes up to this many follow-up "
                "searches for specific studies, datasets, people, organisations, "
                "or counter-claims that warrant their own query. They join the "
                "queue alongside planned and gap-filling queries, so the loop "
                "follows threads it discovers instead of only executing the fixed "
                "plan. 0 disables (plan + reactive gap-filling only)."
            ),
        )

        # --- Report length control ---
        SECTION_MIN_WORDS: int = Field(
            default=200,
            ge=1,
            description=(
                "Target minimum words per report section. "
                "Increase for more detailed reports."
            ),
        )
        SECTION_MAX_WORDS: int = Field(
            default=500,
            ge=1,
            description=(
                "Target maximum words per report section. "
                "Increase for longer, more thorough sections."
            ),
        )
        REPORT_MAX_TOKENS: int = Field(
            default=16384,
            ge=1,
            description=(
                "Max tokens the LLM may generate for the final report (per "
                "section in sectioned mode, or for the whole report in single "
                "mode). Increase if output is being truncated."
            ),
        )
        REPORT_MODE: str = Field(
            default="sectioned",
            description=(
                "'sectioned' (default) drafts each report section in its own LLM "
                "call against only that section's sources, then a synthesis pass "
                "writes the abstract/conclusion — more thorough, more LLM calls. "
                "'single' writes the whole report in one call (legacy, cheaper)."
            ),
        )
        REPORT_SOURCE_MAX_CHARS: int = Field(
            default=2000,
            ge=0,
            description=(
                "Max characters of each source's text included in the report "
                "prompt. 0 = no per-source cap."
            ),
        )
        REPORT_CONTEXT_MAX_CHARS: int = Field(
            default=60000,
            ge=0,
            description=(
                "Total character budget for all source text in the report "
                "prompt. Sources past the budget are dropped from BOTH the data "
                "and the citation list (so the model never cites a source it "
                "couldn't see). Raise for fuller reports on long-context models; "
                "0 = unbounded."
            ),
        )

        # --- Behaviour ---
        SKIP_PLAN_CONFIRMATION: bool = Field(
            default=False,
            description="Skip the user-confirmation step for the plan.",
        )

    # -----------------------------------------------------------------------
    # Init
    # -----------------------------------------------------------------------
    def __init__(self):
        self.type = "pipe"
        self.id = "deep_research"
        self.name = "Deep Research"
        self.valves = self.Valves()
        # One-time log guard so a missing/failing embeddings endpoint reports the
        # lexical fallback once per process instead of on every page.
        self._embed_fallback_logged = False

    # -----------------------------------------------------------------------
    # LLM helper (internal, non-streaming)
    # -----------------------------------------------------------------------
    async def _llm_call(
        self,
        messages: List[Dict[str, str]],
        request: Any,
        user: Any,
        *,
        temperature: float = 0.3,
        max_tokens: int = 4096,
    ) -> str:
        model = (self.valves.RESEARCH_MODEL or "").strip()
        if not model:
            raise ValueError(
                "RESEARCH_MODEL is not configured. Set it to an accessible "
                "Open WebUI model ID in the Deep Research function valves."
            )
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        try:
            response = await generate_chat_completion(request, payload, user=user)
            return await self._read_completion(response)
        except Exception as e:
            log.error(f"LLM call failed: {e}")
            raise

    @staticmethod
    async def _read_completion(response: Any) -> str:
        """Extract the assistant text from an Open WebUI chat-completion response.

        Handles all three shapes ``generate_chat_completion`` can return — a
        plain dict, a streamed ``body_iterator`` (SSE ``data:`` deltas or raw
        JSON lines), or a stringifiable object — and returns the joined content,
        stripped. Shared by ``_llm_call`` and the background-task branch of
        ``pipe`` so the streaming parse lives in one place.
        """
        def _first_choice(data: Dict[str, Any]) -> Dict[str, Any]:
            choices = data.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                return choices[0]
            return {}

        def _extract_error(data: Dict[str, Any]) -> Optional[str]:
            if data.get("error"):
                err = data["error"]
                if isinstance(err, dict):
                    err = err.get("message") or err.get("detail") or err
                return str(err)
            if data.get("detail") and "choices" not in data:
                return str(data["detail"])
            return None

        status_code = getattr(response, "status_code", None)
        # Open WebUI normally returns a dict for non-streaming completions, but
        # provider errors and some compatible backends return a JSONResponse.
        if hasattr(response, "model_dump"):
            response = response.model_dump()
        if not isinstance(response, dict) and hasattr(response, "body"):
            body = response.body
            if isinstance(body, (bytes, bytearray)):
                body = body.decode("utf-8", errors="replace")
            elif not isinstance(body, str):
                body = "" if body is None else str(body)
            try:
                response = json.loads(body)
            except (TypeError, ValueError):
                if isinstance(status_code, int) and status_code >= 400:
                    raise RuntimeError(
                        f"Model request failed (HTTP {status_code}): "
                        f"{body.strip()[:300]}"
                    )
                return body.strip()
        if isinstance(response, dict):
            err = _extract_error(response)
            if err:
                raise RuntimeError(f"Model request failed: {err}")
            if (
                isinstance(status_code, int)
                and status_code >= 400
                and "choices" not in response
            ):
                raise RuntimeError(
                    f"Model request failed (HTTP {status_code}): {response}"
                )
            first = _first_choice(response)
            msg = first.get("message") if isinstance(first.get("message"), dict) else {}
            return (msg.get("content") or "").strip()
        if hasattr(response, "body_iterator"):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""
            parts: List[str] = []

            def _consume_line(line: str) -> None:
                line = line.strip()
                if not line:
                    return
                if line.startswith("data:"):
                    payload_str = line[5:].strip()
                    if not payload_str or payload_str == "[DONE]":
                        return
                    try:
                        data = json.loads(payload_str)
                    except ValueError:
                        return
                    if not isinstance(data, dict):
                        return
                    err = _extract_error(data)
                    if err:
                        raise RuntimeError(f"Model stream failed: {err}")
                    first = _first_choice(data)
                    delta = (
                        first.get("delta")
                        if isinstance(first.get("delta"), dict)
                        else {}
                    )
                    c = delta.get("content")
                    if not c and isinstance(first.get("message"), dict):
                        c = first["message"].get("content")
                    if isinstance(c, str) and c:
                        parts.append(c)
                else:
                    try:
                        data = json.loads(line)
                    except ValueError:
                        return
                    if not isinstance(data, dict):
                        return
                    err = _extract_error(data)
                    if err:
                        raise RuntimeError(f"Model stream failed: {err}")
                    first = _first_choice(data)
                    msg = (
                        first.get("message")
                        if isinstance(first.get("message"), dict)
                        else {}
                    )
                    c = msg.get("content")
                    if isinstance(c, str) and c:
                        parts.append(c)

            async for chunk in response.body_iterator:
                if isinstance(chunk, (bytes, bytearray)):
                    buf += decoder.decode(chunk, final=False)
                elif isinstance(chunk, str):
                    buf += chunk
                else:
                    continue
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    _consume_line(line)
            buf += decoder.decode(b"", final=True)
            if buf.strip():
                _consume_line(buf)
            return "".join(parts).strip()
        return "" if response is None else str(response).strip()

    # -----------------------------------------------------------------------
    # Event helpers
    # -----------------------------------------------------------------------
    async def _emit_status(
        self, emitter: Optional[Callable], desc: str, done: bool = False
    ) -> None:
        if emitter:
            try:
                await emitter(
                    {"type": "status", "data": {"description": desc, "done": done}}
                )
            except Exception as e:
                log.debug("Status event emission failed: %s", e)

    async def _emit_replace(self, emitter: Optional[Callable], content: str) -> None:
        """Replace the full assistant message (persisted in chat DB)."""
        if emitter:
            try:
                await emitter({"type": "replace", "data": {"content": content}})
            except Exception as e:
                log.debug("Replace event emission failed: %s", e)

    async def _emit_citation(self, emitter, url: str, title: str, snippet: str):
        """Emit a native Open WebUI citation event so the source renders as a
        clickable chip beneath the message (in addition to the inline ``[n]``
        list in the report text)."""
        if not emitter or not url:
            return
        try:
            await emitter(
                {
                    "type": "citation",
                    "data": {
                        "document": [snippet or ""],
                        "metadata": [
                            {"source": url, "name": title or url, "url": url}
                        ],
                        "source": {"name": title or url, "id": url, "url": url},
                    },
                }
            )
        except Exception as e:
            log.debug("Citation event emission failed for %s: %s", url, e)

    # -----------------------------------------------------------------------
    # Phase 1 — research plan
    # -----------------------------------------------------------------------
    async def _generate_plan(
        self,
        query: str,
        request: Any,
        user: Any,
        tools: ResearchTools,
        emitter: Optional[Callable],
    ) -> Tuple[str, Dict[str, Any]]:
        await self._emit_status(emitter, "🔍 Exploratory searches…")

        exploratory = [query]
        words = query.split()
        if len(words) > 3:
            exploratory.append(" ".join(words[:4]) + " overview")
        exploratory.append(query + " recent developments")

        # Run the exploratory searches concurrently — they're independent (the
        # MCP server paces its Brave requests itself).
        searched = await asyncio.gather(
            *[tools.search(eq) for eq in exploratory[:3]]
        )
        snippets: List[str] = []
        for hits in searched:
            for r in hits[:5]:
                if r["snippet"]:
                    snippets.append(
                        f"- [{r['title']}]({r['url']}): " f"{r['snippet'][:200]}"
                    )

        ctx = "\n".join(snippets[:20])
        await self._emit_status(emitter, "🧠 Generating research plan…")

        prompt = f"""You are a research planning assistant. The user wants to deeply research:

**User Query:** {query}

Initial search snippets for context:
{ctx}

Create a detailed research plan as valid JSON:
{{
    "plan_summary": "2-3 sentence summary of the approach",
    "recency": "day|week|month|year|any",
    "sections": [
        {{
            "title": "Section title",
            "description": "What this section covers",
            "search_queries": ["query1", "query2"]
        }}
    ],
    "initial_queries": ["first 3-5 search queries"]
}}

Guidelines:
- 4-8 comprehensive sections with 2-3 search queries each
- Include diverse perspectives, data, expert opinions
- "recency": set to day/week/month/year ONLY for time-sensitive topics (current
  events, fast-moving fields) to bias searches toward fresh sources; otherwise "any"
- Respond with ONLY JSON — no markdown fences, no extra text."""

        raw = await self._llm_call(
            [{"role": "user", "content": prompt}],
            request,
            user,
            temperature=0.4,
        )
        plan = _normalize_plan(_extract_json(raw), query)
        assert plan is not None

        text = "## 📋 Research Plan\n\n"
        text += f"**Summary:** {plan.get('plan_summary', '')}\n\n"
        text += "### Planned Sections:\n\n"
        for i, s in enumerate(plan.get("sections", []), 1):
            text += f"**{i}. {s.get('title', f'Section {i}')}**\n"
            text += f"   {s.get('description', '')}\n\n"

        return text, plan

    # -----------------------------------------------------------------------
    # Phase 2 — research loop (fully autonomous)
    # -----------------------------------------------------------------------
    @staticmethod
    def _plan_recency(plan: Dict) -> str:
        """The plan's normalized recency level (``day``/``week``/``month``/
        ``year``), or ``""`` when the topic isn't time-sensitive."""
        r = str((plan or {}).get("recency", "") or "").strip().lower()
        return r if r in ("day", "week", "month", "year") else ""

    def _effective_recency(self, plan: Dict) -> str:
        """Effective recency level for freshness tie-breaking and staleness
        flagging: uses the plan's recency hint when set, otherwise falls back
        to ``SEARCH_TIME_RANGE`` when it names a standard recency window."""
        r = self._plan_recency(plan)
        if r:
            return r
        tr = (self.valves.SEARCH_TIME_RANGE or "").strip().lower()
        return tr if tr in _STALE_AFTER_DAYS else ""

    @staticmethod
    def _section_coverage(
        collected: List[Dict], section_titles: List[str]
    ) -> Dict[str, int]:
        """Count good (verbatim, non-summary) sources gathered per planned section.

        Compressed summaries are excluded so the count can only *under*-state
        coverage — biasing the loop toward a little extra research rather than
        stopping a section early. Sources attributed to multiple sections count
        toward each of their attributed sections."""
        cov = {t: 0 for t in section_titles}
        for s in collected:
            if s.get("url") == "compressed_summary":
                continue
            for sec in _source_sections(s):
                if sec in cov:
                    cov[sec] += 1
        return cov

    def _build_work(self, query: str, plan: Dict) -> List[Dict[str, Any]]:
        """Build the de-duped ``(section, description, query)`` work items.

        `initial_queries` form a cross-cutting "General" bucket; each planned
        section contributes its own queries, attributed to that section (#2)."""
        work: List[Dict[str, Any]] = []
        seen_q: set = set()

        def add(section: str, desc: str, q: str) -> None:
            q = (q or "").strip()
            if not q:
                return
            k = (section.lower(), q.lower())
            if k in seen_q:
                return
            seen_q.add(k)
            work.append({"section": section, "desc": desc, "query": q, "done": False})

        for q in plan.get("initial_queries", [query]) or [query]:
            add("General", "Overview and cross-cutting context", q)
        for sec in plan.get("sections", []) or []:
            title = (sec.get("title") or "").strip() or "General"
            desc = sec.get("description", "") or ""
            for q in sec.get("search_queries", []) or []:
                add(title, desc, q)
        return work

    async def _research_loop(
        self,
        query: str,
        plan: Dict,
        request: Any,
        user: Any,
        tools: ResearchTools,
        emitter: Optional[Callable],
    ) -> Tuple[List[Dict[str, Any]], List[str], int]:
        collected: List[Dict[str, Any]] = []
        seen_urls: set = set()        # dedup keys (search results + followed links)
        by_url_key: Dict[str, Dict[str, Any]] = {}  # dedup key -> collected source dict
        source_urls: List[str] = []   # running unique URLs for the progress snapshot

        # Recency: the plan's hint overrides SEARCH_TIME_RANGE; if the plan is
        # agnostic ("any"), still respect a standard SEARCH_TIME_RANGE window.
        recency = self._effective_recency(plan)

        section_titles = [
            (s.get("title") or "").strip()
            for s in plan.get("sections", []) or []
            if (s.get("title") or "").strip()
        ]
        section_order = {t: idx for idx, t in enumerate(section_titles)}
        target = max(1, self.valves.MIN_SOURCES_PER_SECTION)
        work = self._build_work(query, plan)
        sem = asyncio.Semaphore(max(1, self.valves.MAX_CONCURRENT_FETCHES))
        embed_ctx = _EmbedContext()
        max_cycles = max(1, self.valves.MAX_RESEARCH_CYCLES)
        queries_per_cycle = max(1, self.valves.QUERIES_PER_CYCLE)
        gap_exhausted: set = set()    # sections whose gap query pass added nothing new
        empty_cycles = 0

        async def fetch(u: str) -> Dict[str, Any]:
            async with sem:
                return await tools.fetch(u)

        def _register_keys(entry: Dict[str, Any], *urls: Optional[str]) -> None:
            for u in urls:
                if u:
                    by_url_key[_dedup_key(u)] = entry

        cycle = 0
        cycles_run = 0
        while cycle < max_cycles:
            cycle += 1
            cov = self._section_coverage(collected, section_titles)
            await self._emit_status(
                emitter,
                f"🔄 Cycle {cycle}/{max_cycles} · "
                f"{len(collected)} snippets · {len(source_urls)} sources",
            )

            # --- Pick this cycle's queries, gap-driven & section-balanced (#4) ---
            pending = [w for w in work if not w["done"]]
            pending_secs = {w["section"] for w in pending}
            # Generate gap-filling queries as soon as any starved section runs
            # out of its own pending queries (without waiting for General or
            # already-covered sections' queues to drain first).
            starved_unqueued = [
                t
                for t in section_titles
                if cov.get(t, 0) < target
                and t not in pending_secs
                and t not in gap_exhausted
            ]
            if starved_unqueued:
                await self._emit_status(emitter, "🧠 Generating gap-filling queries…")
                existing_work = {
                    (w["section"].lower(), w["query"].lower()) for w in work
                }
                tried = [w["query"] for w in work]
                added_secs: set = set()
                for w in await self._gap_queries(
                    query,
                    starved_unqueued,
                    plan,
                    request,
                    user,
                    tried_queries=tried,
                ):
                    k = (w["section"].lower(), w["query"].lower())
                    if k in existing_work:
                        continue
                    existing_work.add(k)
                    work.append({**w, "done": False})
                    added_secs.add(w["section"])
                for t in starved_unqueued:
                    if t not in added_secs:
                        gap_exhausted.add(t)
                pending = [w for w in work if not w["done"]]
            if not pending:
                break

            # Round-robin pick across sections sorted by coverage ascending
            # ("General" sorts after planned sections) so one cycle spreads
            # queries across multiple under-covered sections instead of
            # bunching them on one section.
            sec_queues: Dict[str, List[Dict[str, Any]]] = {}
            for w in pending:
                sec_queues.setdefault(w["section"], []).append(w)
            ordered_secs = sorted(
                sec_queues.keys(),
                key=lambda sec: (
                    cov.get(sec, 10 ** 6),
                    section_order.get(sec, 10 ** 6),
                ),
            )
            batch: List[Dict[str, Any]] = []
            max_q = max((len(q) for q in sec_queues.values()), default=0)
            for col in range(max_q):
                for sec in ordered_secs:
                    q_list = sec_queues[sec]
                    if col < len(q_list):
                        batch.append(q_list[col])
                        if len(batch) >= queries_per_cycle:
                            break
                if len(batch) >= queries_per_cycle:
                    break
            for w in batch:
                w["done"] = True
            cycles_run = cycle

            # --- Search (#9 recency, normalized de-dup) ---
            # Run this cycle's queries concurrently rather than one-after-another;
            # each is an independent search_web call. De-dup is applied serially
            # over the gathered results, in batch order, so the kept set doesn't
            # depend on which search finished first.
            await self._emit_status(
                emitter,
                f"🔍 Searching {len(batch)} queries: "
                + ", ".join(w["query"][:40] for w in batch),
            )
            searched = await asyncio.gather(
                *[
                    tools.search(w["query"], time_range=recency)
                    for w in batch
                ]
            )
            results: List[Tuple[Dict, Dict]] = []  # (work_item, search_result)
            pending_sections: Dict[str, List[str]] = {}
            reattributed = 0
            for w, hits in zip(batch, searched):
                for r in hits:
                    if not r.get("url"):
                        continue
                    key = _dedup_key(r["url"])
                    if key in seen_urls:
                        # Cross-section attribution: let this section cite the
                        # already-collected (or same-cycle queued) source
                        # without re-fetching it.
                        existing = by_url_key.get(key)
                        if existing is not None:
                            if _attach_section(existing, w["section"]):
                                reattributed += 1
                        else:
                            extra = pending_sections.setdefault(key, [])
                            if w["section"] not in extra:
                                extra.append(w["section"])
                        continue
                    seen_urls.add(key)
                    results.append((w, r))

            if not results:
                if reattributed > 0:
                    empty_cycles = 0
                    cov = self._section_coverage(collected, section_titles)
                    if cycle >= self.valves.MIN_RESEARCH_CYCLES and section_titles:
                        if all(cov.get(t, 0) >= target for t in section_titles):
                            await self._emit_status(
                                emitter,
                                f"🏁 All {len(section_titles)} sections covered after "
                                f"{cycle} cycles",
                            )
                            break
                    continue
                empty_cycles += 1
                has_more_work = any(not w["done"] for w in work) or any(
                    cov.get(t, 0) < target and t not in gap_exhausted
                    for t in section_titles
                )
                if cycle >= self.valves.MIN_RESEARCH_CYCLES and (
                    empty_cycles >= 2 or not has_more_work
                ):
                    break
                continue
            empty_cycles = 0

            # --- Read + relevance-extract (#1) ---
            # The first MAX_PAGE_FETCHES_PER_CYCLE results are read in full with
            # fetch_page; the rest keep their search_web excerpts (Brave already
            # extracted the query-relevant passages), so no result is dropped.
            read_cap = max(0, self.valves.MAX_PAGE_FETCHES_PER_CYCLE)
            to_read = results[:read_cap]
            excerpt_only = len(results) - len(to_read)
            await self._emit_status(
                emitter,
                f"📄 Reading {len(to_read)} pages"
                + (f" (+{excerpt_only} from search excerpts)" if excerpt_only else "")
                + "…",
            )
            fetched = await asyncio.gather(
                *[fetch(r["url"]) for _, r in to_read],
                return_exceptions=True,
            )
            for item in fetched:
                if isinstance(item, asyncio.CancelledError):
                    raise item

            new = 0
            cycle_start = len(collected)  # index of this cycle's first new passage
            hop_pool: List[Tuple[Dict, List[Tuple[str, str]]]] = []
            valid: List[Tuple[Dict, Dict, Dict]] = []
            for i, (w, r) in enumerate(results):
                page = fetched[i] if i < len(fetched) else None
                if isinstance(page, BaseException) or not page:
                    page = None
                elif page.get("url"):
                    # fetch_page may land on a redirect target; skip if that
                    # canonical page was already seen (still attributing this
                    # section to it), otherwise register it.
                    orig_key = _dedup_key(r["url"])
                    final_key = _dedup_key(page["url"])
                    if final_key != orig_key:
                        if final_key in seen_urls:
                            existing = by_url_key.get(final_key)
                            if existing is not None:
                                _attach_section(existing, w["section"])
                            continue
                        seen_urls.add(final_key)
                valid.append((w, r, self._source_page(r, page)))
            # Relevance-extract the whole batch concurrently — with embeddings on,
            # each extraction is a network round-trip, so overlapping them turns N
            # serial calls into one. The append (`_record`) is then done serially
            # in batch order, keeping `collected` deterministic.
            extracted = await asyncio.gather(
                *[
                    self._relevance(
                        page.get("text", ""),
                        w["query"],
                        request,
                        user,
                        embed_ctx=embed_ctx,
                    )
                    for w, r, page in valid
                ]
            )
            for (w, r, page), (passages, score) in zip(valid, extracted):
                if self._record(
                    collected, source_urls, w, r, page, passages, score, depth=0
                ):
                    new += 1
                    entry = collected[-1]
                    for u in (r.get("url"), page.get("url")):
                        if u:
                            for sec in pending_sections.get(_dedup_key(u), ()):
                                _attach_section(entry, sec)
                    _register_keys(entry, r.get("url"), page.get("url"))
                if page.get("links"):
                    hop_pool.append((w, page["links"]))

            # --- Multi-hop: follow promising in-page links (#8) ---
            hops = self.valves.MAX_LINK_HOPS_PER_CYCLE
            if hops > 0 and hop_pool:
                # Rank each fetched page's candidate links independently, then
                # round-robin across pages (best link of every page first, then
                # each page's second, …) up to the global `hops` budget. A greedy
                # first-page-wins fill would let one link-heavy page consume the
                # whole budget and starve links from pages 2..N; round-robin
                # spreads the hops across this cycle's sources.
                ranked_per_page = [
                    (w, _select_links(links, w["query"], seen_urls, hops))
                    for w, links in hop_pool
                ]
                chosen: List[Tuple[Dict, str]] = []
                picked: set = set()
                depth_cols = max((len(r) for _, r in ranked_per_page), default=0)
                for col in range(depth_cols):
                    for w, ranked in ranked_per_page:
                        if col >= len(ranked):
                            continue
                        href = ranked[col]
                        key = _dedup_key(href)
                        # Skip cross-page duplicates and anything already seen;
                        # `_select_links` only de-duped within its own page.
                        if key in seen_urls or key in picked:
                            continue
                        picked.add(key)
                        seen_urls.add(key)
                        chosen.append((w, href))
                        if len(chosen) >= hops:
                            break
                    if len(chosen) >= hops:
                        break
                if chosen:
                    await self._emit_status(
                        emitter, f"🔗 Following {len(chosen)} in-page links…"
                    )
                    hopped = await asyncio.gather(
                        *[fetch(href) for _, href in chosen],
                        return_exceptions=True,
                    )
                    for item in hopped:
                        if isinstance(item, asyncio.CancelledError):
                            raise item
                    valid_hops: List[Tuple[Dict, str, Dict]] = []
                    for (w, href), page in zip(chosen, hopped):
                        if isinstance(page, BaseException) or not page:
                            continue
                        final_url = page.get("url") or href
                        orig_key = _dedup_key(href)
                        final_key = _dedup_key(final_url)
                        if final_key != orig_key:
                            if final_key in seen_urls:
                                existing = by_url_key.get(final_key)
                                if existing is not None:
                                    _attach_section(existing, w["section"])
                                continue
                            seen_urls.add(final_key)
                        valid_hops.append((w, href, page))
                    extracted = await asyncio.gather(
                        *[
                            self._relevance(
                                page.get("text", ""),
                                w["query"],
                                request,
                                user,
                                embed_ctx=embed_ctx,
                            )
                            for w, href, page in valid_hops
                        ]
                    )
                    for (w, href, page), (passages, score) in zip(
                        valid_hops, extracted
                    ):
                        link_r = {
                            "title": page.get("title") or "",
                            "url": page.get("url") or href,
                            "published_date": None,
                        }
                        if self._record(
                            collected, source_urls, w, link_r, page, passages, score,
                            depth=1,
                        ):
                            new += 1
                            _register_keys(collected[-1], href, page.get("url"))

            await self._emit_status(
                emitter,
                f"✅ Cycle {cycle}: +{new} snippets "
                f"(total {len(collected)} · {len(source_urls)} sources)",
            )
            await self._emit_replace(
                emitter,
                self._progress_msg(
                    f"Researching (cycle {cycle}/{max_cycles})…",
                    plan=plan,
                    cycle=cycle,
                    max_cycles=max_cycles,
                    sources=len(source_urls),
                    snippets=len(collected),
                    urls=source_urls,
                ),
            )

            # Snapshot new passages before compression rewrites `collected`.
            new_items = collected[cycle_start:]

            # --- Relevance-aware compression (#5) ---
            tw = sum(len(s["content"].split()) for s in collected)
            if tw > self.valves.MAX_TOTAL_CONTEXT_WORDS:
                await self._emit_status(emitter, "📦 Compressing low-relevance notes…")
                collected = await self._compress(
                    query, collected, request, user, recency=recency
                )
                # Keep `by_url_key` aligned with surviving verbatim entries.
                surviving_ids = {id(s) for s in collected if s.get("url") != "compressed_summary"}
                by_url_key = {
                    k: v for k, v in by_url_key.items() if id(v) in surviving_ids
                }

            # --- Structural stop: every section meets its coverage target (#4) ---
            # Checked before `_followup_queries` so we don't pay for an extra
            # LLM call whose follow-up queries would be discarded immediately.
            cov = self._section_coverage(collected, section_titles)
            if cycle >= self.valves.MIN_RESEARCH_CYCLES and section_titles:
                if all(cov.get(t, 0) >= target for t in section_titles):
                    await self._emit_status(
                        emitter,
                        f"🏁 All {len(section_titles)} sections covered after "
                        f"{cycle} cycles",
                    )
                    break

            # --- Proactive thread-pulling: spawn follow-ups from new findings ---
            # Skipped on the final cycle (they'd never execute).
            if (
                self.valves.FOLLOWUP_QUERIES_PER_CYCLE > 0
                and new_items
                and cycle < max_cycles
            ):
                await self._emit_status(
                    emitter, "🧵 Pulling threads from new findings…"
                )
                existing = {
                    (w["section"].lower(), w["query"].lower()) for w in work
                }
                tried = [w["query"] for w in work]
                added = 0
                for f in await self._followup_queries(
                    query, new_items, plan, request, user, tried_queries=tried
                ):
                    k = (f["section"].lower(), f["query"].lower())
                    if k in existing:
                        continue
                    existing.add(k)
                    work.append({**f, "done": False})
                    added += 1
                if added:
                    await self._emit_status(
                        emitter, f"🧵 +{added} follow-up queries from sources"
                    )

        return collected, source_urls, cycles_run

    # -----------------------------------------------------------------------
    # Relevance extraction: embedding rerank with lexical fallback
    # -----------------------------------------------------------------------
    async def _relevance(
        self,
        text: str,
        query: str,
        request: Any,
        user: Any,
        *,
        embed_ctx: Optional[_EmbedContext] = None,
    ) -> Tuple[str, float]:
        """Return the passages of `text` most relevant to `query`, plus a 0..1 score.

        When ``EMBEDDING_MODEL`` is set and Open WebUI's embeddings endpoint is
        reachable, segments are semantically cosine-ranked against the query —
        this catches synonyms/paraphrases the lexical scorer misses and removes
        the need for the lexical scorer's head-of-page fallback. On any failure
        (endpoint unconfigured, request error, malformed vectors) it transparently
        falls back to the built-in lexical (keyword-overlap) scorer.
        """
        if self.valves.EMBEDDING_MODEL and not (embed_ctx and embed_ctx.disabled):
            embedded = await self._extract_relevant_embed(
                text,
                query,
                self.valves.SNIPPET_MAX_WORDS,
                request,
                user,
                embed_ctx=embed_ctx,
            )
            if embedded is not None:
                return embedded
        return _extract_relevant(text, query, self.valves.SNIPPET_MAX_WORDS)

    async def _embed_query(
        self,
        query: str,
        request: Any,
        user: Any,
        embed_ctx: Optional[_EmbedContext],
    ) -> Optional[List[float]]:
        """Embed a single query string, caching its vector per run so multiple
        results from the same search query don't re-embed it."""
        if embed_ctx is None:
            vecs = await self._embed([query], request, user, role="query")
            return vecs[0] if vecs and len(vecs) == 1 else None
        if embed_ctx.disabled:
            return None
        q_key = " ".join(query.split()).lower()
        if q_key in embed_ctx.query_cache:
            return embed_ctx.query_cache[q_key]
        lock = embed_ctx.query_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            if q_key in embed_ctx.query_cache:
                return embed_ctx.query_cache[q_key]
            if embed_ctx.disabled:
                return None
            vecs = await self._embed(
                [query], request, user, role="query", embed_ctx=embed_ctx
            )
            vec = vecs[0] if vecs and len(vecs) == 1 else None
            if vec is not None:
                embed_ctx.query_cache[q_key] = vec
            return vec

    async def _extract_relevant_embed(
        self,
        text: str,
        query: str,
        max_words: int,
        request: Any,
        user: Any,
        *,
        scan_max: int = _RELEVANCE_SCAN_MAX_WORDS,
        embed_ctx: Optional[_EmbedContext] = None,
    ) -> Optional[Tuple[str, float]]:
        """Embedding-ranked counterpart of ``_extract_relevant`` (or ``None``).

        Segments are scored by cosine similarity between their embedding and the
        query's, the most-similar ones are reassembled in document order up to
        `max_words`, and the score is the best segment's similarity clamped to
        0..1 (comparable across sources, like the lexical coverage score, so it
        drives retention/compression/ordering the same way). Returns ``None`` to
        signal the caller to fall back to lexical when the text yields no
        segments or the embeddings endpoint can't be used.
        """
        if not (text or "").strip():
            return "", 0.0
        if embed_ctx is not None and embed_ctx.disabled:
            return None
        if scan_max > 0:
            text = _truncate_words_preserving_lines(text, scan_max)

        segs = _segments(text)
        if not segs or not (query or "").strip():
            return None

        # Prefix-aware models use different instructions for queries and stored
        # content. Open WebUI applies these prefixes consistently, so embed the
        # query and page segments separately rather than mixing both roles in
        # one batch with prefix=None.
        qv, segment_vectors = await asyncio.gather(
            self._embed_query(query, request, user, embed_ctx),
            self._embed(
                segs, request, user, role="content", embed_ctx=embed_ctx
            ),
        )
        if (
            not qv
            or not segment_vectors
            or len(segment_vectors) != len(segs)
        ):
            return None

        scored = [
            (_cosine(qv, sv), i, seg)
            for i, (sv, seg) in enumerate(zip(segment_vectors, segs))
        ]
        # Best segments by similarity, then restore document order for readability.
        scored.sort(key=lambda t: t[0], reverse=True)
        top_sim = scored[0][0] if scored else 0.0
        chosen: List[Tuple[int, str]] = []
        budget = 0
        for sim, idx, seg in scored:
            seg_words = seg.split()
            wc = len(seg_words)
            if max_words > 0 and budget + wc > max_words:
                if chosen:
                    break
                seg = " ".join(seg_words[:max_words])
                wc = len(seg.split())
            chosen.append((idx, seg))
            budget += wc
            if max_words > 0 and budget >= max_words:
                break

        chosen.sort(key=lambda t: t[0])
        passages = "\n".join(seg for _, seg in chosen)
        score = max(0.0, min(1.0, top_sim))
        return passages, score

    @staticmethod
    async def _load_embed_config(
        embed_ctx: Optional[_EmbedContext],
    ) -> Dict[str, Any]:
        """Read Open WebUI's RAG embedding settings once per run."""
        if embed_ctx is not None and embed_ctx.cfg is not None:
            return embed_ctx.cfg

        async def _fetch_cfg() -> Dict[str, Any]:
            return await Config.get_many(
                "rag.embedding_engine",
                "rag.openai.api_base_url",
                "rag.openai.api_key",
                "rag.ollama.base_url",
                "rag.ollama.api_key",
                "rag.azure_openai.base_url",
                "rag.azure_openai.api_key",
                "rag.azure_openai.api_version",
                "rag.embedding_query_prefix",
                "rag.embedding_content_prefix",
            )

        if embed_ctx is None:
            return await _fetch_cfg()
        async with embed_ctx.cfg_lock:
            if embed_ctx.cfg is None:
                embed_ctx.cfg = await _fetch_cfg()
            return embed_ctx.cfg

    async def _embed(
        self,
        texts: List[str],
        request: Any,
        user: Any,
        *,
        role: str,
        embed_ctx: Optional[_EmbedContext] = None,
    ) -> Optional[List[List[float]]]:
        """Embed `texts` via Open WebUI's configured embeddings endpoint.

        Returns a list of vectors (one per input) aligned with `texts`, or
        ``None`` if embeddings are disabled/unconfigured or anything fails — the
        caller then uses the lexical scorer. For the API-backed RAG engines
        (openai/ollama/azure_openai) the ``EMBEDDING_MODEL`` valve's model ID is
        used directly; for the local engine Open WebUI's already-built embedding
        function (its configured model) is used. `role` (``"query"`` or
        ``"content"``) selects Open WebUI's matching embedding prefix.
        """
        if not self.valves.EMBEDDING_MODEL or request is None or not texts:
            return None
        if embed_ctx is not None and embed_ctx.disabled:
            return None
        try:
            # Open WebUI 0.11 replaced request.app.state.config with the async,
            # per-key Config model. Cached once per run in `embed_ctx`.
            cfg = await self._load_embed_config(embed_ctx)
            prefix_key = f"rag.embedding_{role}_prefix"
            if prefix_key in cfg:
                # 0.12.5+: the prefixes are admin settings (Documents).
                prefix = cfg[prefix_key]
            else:
                # 0.12.4 only reads them from environment variables.
                from open_webui import config as owui_config

                prefix = getattr(
                    owui_config, f"RAG_EMBEDDING_{role.upper()}_PREFIX", None
                )
            engine = (cfg.get("rag.embedding_engine") or "").lower()
            if engine in ("openai", "ollama", "azure_openai"):
                from open_webui.retrieval.utils import generate_embeddings

                if engine == "openai":
                    url = cfg.get("rag.openai.api_base_url") or ""
                    key = cfg.get("rag.openai.api_key") or ""
                elif engine == "ollama":
                    url = cfg.get("rag.ollama.base_url") or ""
                    key = cfg.get("rag.ollama.api_key") or ""
                else:
                    url = cfg.get("rag.azure_openai.base_url") or ""
                    key = cfg.get("rag.azure_openai.api_key") or ""

                async def _call_batch(batch: List[str]) -> Any:
                    return await generate_embeddings(
                        engine=engine,
                        model=self.valves.EMBEDDING_MODEL,
                        text=batch,
                        prefix=prefix,
                        url=url,
                        key=key,
                        user=user,
                        azure_api_version=cfg.get("rag.azure_openai.api_version"),
                    )
            else:
                # The local engine uses Open WebUI's configured local embedding
                # model; EMBEDDING_MODEL acts as the opt-in switch in this case.
                ef = getattr(request.app.state, "EMBEDDING_FUNCTION", None)
                if ef is None:
                    return self._embed_fallback(None, embed_ctx=embed_ctx, hard=True)

                async def _call_batch(batch: List[str]) -> Any:
                    return await ef(batch, prefix=prefix, user=user)

            all_vectors: List[List[float]] = []
            for start in range(0, len(texts), _EMBED_BATCH_SIZE):
                if embed_ctx is not None and embed_ctx.disabled:
                    return None
                batch = texts[start : start + _EMBED_BATCH_SIZE]
                if embed_ctx is not None:
                    async with embed_ctx.sem:
                        async with asyncio.timeout(_EMBED_TIMEOUT_SECONDS):
                            vectors = await _call_batch(batch)
                else:
                    async with asyncio.timeout(_EMBED_TIMEOUT_SECONDS):
                        vectors = await _call_batch(batch)
                if not (
                    isinstance(vectors, list)
                    and len(vectors) == len(batch)
                    and all(isinstance(v, list) and v for v in vectors)
                ):
                    return self._embed_fallback(None, embed_ctx=embed_ctx, hard=True)
                all_vectors.extend(vectors)

            if embed_ctx is not None:
                embed_ctx.consecutive_failures = 0
            return all_vectors
        except Exception as e:
            return self._embed_fallback(e, embed_ctx=embed_ctx, hard=False)

    def _embed_fallback(
        self,
        err: Optional[Exception],
        *,
        embed_ctx: Optional[_EmbedContext] = None,
        hard: bool = False,
    ) -> None:
        """Record an embedding failure, tripping the per-run circuit breaker on
        hard config errors or repeated failures, and log once per run."""
        if embed_ctx is not None:
            embed_ctx.consecutive_failures += 1
            if hard or embed_ctx.consecutive_failures >= _EMBED_MAX_CONSECUTIVE_FAILURES:
                embed_ctx.disabled = True
            should_log = not embed_ctx.fallback_logged
            if should_log:
                embed_ctx.fallback_logged = True
        else:
            should_log = not self._embed_fallback_logged
            if should_log:
                self._embed_fallback_logged = True

        if should_log:
            if err is not None:
                log.info(
                    "Embedding rerank unavailable (%s); falling back to the "
                    "lexical scorer.",
                    err,
                )
            else:
                log.info(
                    "Embeddings endpoint not configured/usable; falling back to "
                    "the lexical scorer."
                )
        return None

    # A fetched page with fewer words than this is treated as unread (an empty
    # shell or a stub); the result's search excerpts are used instead.
    _MIN_PAGE_WORDS = 30

    @classmethod
    def _source_page(cls, result: Dict, page: Optional[Dict]) -> Dict[str, Any]:
        """Pick the text a search result contributes: the fetched page when it
        has real content, else the result's search_web excerpts (kind
        ``"excerpt"``). Keeps the page's links either way for multi-hop."""
        if page and len((page.get("text") or "").split()) >= cls._MIN_PAGE_WORDS:
            return page
        page = page or {}
        snippet = result.get("snippet") or ""
        return {
            "url": page.get("url") or result.get("url"),
            "title": page.get("title") or "",
            "text": snippet or page.get("text") or "",
            "links": page.get("links") or [],
            "kind": "excerpt" if snippet else page.get("kind", "failed"),
        }

    def _record(
        self,
        collected: List[Dict],
        source_urls: List[str],
        work_item: Dict,
        result: Dict,
        page: Dict,
        passages: str,
        score: float,
        *,
        depth: int,
    ) -> bool:
        """Append an already relevance-extracted page to `collected` with full
        attribution (#1, #2, #9). Returns True if kept.

        The async relevance extraction is done by the caller (concurrently across
        a batch); this is the ordered, synchronous append so `collected` stays
        deterministic regardless of which extraction finished first.
        """
        # Drop empty/blocked shells, but keep concise factual passages — the
        # content is already relevance-filtered, so a small floor suffices (the
        # old >20-word floor was tuned for whole-page text, not extracts).
        if not passages or len(passages.split()) < 8:
            return False
        url = page.get("url") or result.get("url")
        sec = work_item["section"]
        collected.append(
            {
                "url": url,
                "title": result.get("title") or page.get("title") or url,
                "content": passages,
                "section": sec,
                "sections": [sec],
                "query": work_item["query"],
                "published_date": result.get("published_date"),
                "score": round(score, 3),
                "depth": depth,
            }
        )
        if url:
            key = _dedup_key(url)
            if not any(_dedup_key(u) == key for u in source_urls):
                source_urls.append(url)
        return True

    async def _gap_queries(
        self,
        query: str,
        starved_sections: List[str],
        plan: Dict,
        request: Any,
        user: Any,
        *,
        tried_queries: Optional[List[str]] = None,
    ) -> List[Dict[str, str]]:
        """Generate search queries targeted at the sections still short on sources
        (#4). Returns ``[{section, desc, query}]`` attributed to those sections."""
        sec_map = {
            (s.get("title") or "").strip(): s.get("description", "") or ""
            for s in plan.get("sections", []) or []
            if isinstance(s, dict)
        }
        desc_lines = "\n".join(
            f"- {t}: {sec_map.get(t, '')}" for t in starved_sections
        )
        tried_block = ""
        if tried_queries:
            recent = tried_queries[-25:]
            tried_block = (
                "Queries already tried (do NOT repeat these — use fresh angles/terms):\n"
                + "\n".join(f"- {q}" for q in recent)
                + "\n\n"
            )
        q_limit = max(1, self.valves.QUERIES_PER_CYCLE)
        raw = await self._llm_call(
            [
                {
                    "role": "user",
                    "content": (
                        f"Research topic: {query}\n\n"
                        f"These report sections still lack sources:\n{desc_lines}\n\n"
                        f"{tried_block}"
                        f"Generate up to {q_limit} focused web "
                        "search queries to fill these gaps. Respond with ONLY a JSON "
                        'array of objects: [{"section":"<exact section title>",'
                        '"query":"<search query>"}].'
                    ),
                }
            ],
            request,
            user,
            temperature=0.5,
        )
        data = _extract_json(raw)
        out: List[Dict[str, str]] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    sec = str(item.get("section", "")).strip()
                    q = str(item.get("query", "")).strip()
                    if not q:
                        continue
                    if sec not in sec_map:
                        sec = starved_sections[0]
                    out.append({"section": sec, "desc": sec_map.get(sec, ""), "query": q})
                elif isinstance(item, str) and item.strip():
                    sec = starved_sections[0]
                    out.append(
                        {"section": sec, "desc": sec_map.get(sec, ""), "query": item.strip()}
                    )
        if not out:
            tried_lower = {q.strip().lower() for q in (tried_queries or []) if q}
            for t in starved_sections[:q_limit]:
                for cand in (
                    f"{query} {t}",
                    f"{t} {query} evidence data",
                    f"{t} {query} analysis",
                ):
                    if cand.lower() not in tried_lower:
                        out.append(
                            {"section": t, "desc": sec_map.get(t, ""), "query": cand}
                        )
                        tried_lower.add(cand.lower())
                        break
        return out

    async def _followup_queries(
        self,
        query: str,
        new_items: List[Dict],
        plan: Dict,
        request: Any,
        user: Any,
        *,
        tried_queries: Optional[List[str]] = None,
    ) -> List[Dict[str, str]]:
        """Spawn follow-up searches from what the latest passages actually say.

        A cheap LLM pass reads the cycle's freshly-gathered passages and names the
        specific entities/claims (a pivotal study, dataset, person, organisation,
        or counter-claim) that deserve their own search — letting the loop pull
        threads rather than only execute the fixed plan. Returns up to
        ``FOLLOWUP_QUERIES_PER_CYCLE`` ``{section, desc, query}`` items attributed
        to the most relevant planned section (falling back to "General"); ``[]``
        when nothing warrants follow-up or the model returns nothing usable.
        """
        limit = self.valves.FOLLOWUP_QUERIES_PER_CYCLE
        if limit <= 0 or not new_items:
            return []
        sec_map = {
            (s.get("title") or "").strip(): s.get("description", "") or ""
            for s in plan.get("sections", []) or []
            if isinstance(s, dict)
        }
        section_list = ", ".join(t for t in sec_map) or "General"

        # Compact digest of the new findings (title + extracted passage), capped
        # so this stays a cheap pass regardless of how much was gathered.
        notes: List[str] = []
        budget = 6000
        for s in new_items:
            if s.get("url") == "compressed_summary":
                continue
            chunk = f"- {s.get('title') or s.get('url')}: {s.get('content', '')}"
            notes.append(chunk[:1200])
            budget -= len(chunk[:1200])
            if budget <= 0:
                break
        if not notes:
            return []

        tried_block = ""
        if tried_queries:
            recent = tried_queries[-25:]
            tried_block = (
                "Queries already planned or run (do NOT repeat these):\n"
                + "\n".join(f"- {q}" for q in recent)
                + "\n\n"
            )

        raw = await self._llm_call(
            [
                {
                    "role": "user",
                    "content": (
                        f"Research topic: {query}\n\n"
                        "Below are notes just gathered. Identify the most "
                        "promising NEW threads worth a dedicated follow-up web "
                        "search — a specific named study/paper, dataset, person, "
                        "organisation, event, statistic, or a counter-claim that "
                        "should be checked. Ignore generic restatements of the "
                        "topic. For each, write a focused search query.\n\n"
                        f"{tried_block}"
                        f"Notes:\n{chr(10).join(notes)}\n\n"
                        f"Attribute each to the single most relevant section from: "
                        f"{section_list}.\n"
                        f"Return up to {limit} items as ONLY a JSON array of "
                        'objects: [{"section":"<section title>","query":'
                        '"<search query>"}]. Return [] if nothing genuinely '
                        "warrants a follow-up."
                    ),
                }
            ],
            request,
            user,
            temperature=0.4,
            max_tokens=500,
        )
        data = _extract_json(raw)
        out: List[Dict[str, str]] = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                q = str(item.get("query", "")).strip()
                if not q:
                    continue
                sec = str(item.get("section", "")).strip()
                if sec not in sec_map:
                    sec = "General"
                out.append({"section": sec, "desc": sec_map.get(sec, ""), "query": q})
                if len(out) >= limit:
                    break
        return out

    @staticmethod
    def _relevance_key(recency: str) -> Callable[[Dict], Tuple[float, float]]:
        """Sort key ``(score, freshness)`` for ranking sources by relevance.

        On a time-sensitive topic (`recency` set) the second element is the
        source's UTC publish timestamp so equal-relevance sources rank
        fresher-first (undated sources rank below dated ones); otherwise it's
        0.0 and a stable sort preserves the original order.
        """
        def key(s: Dict) -> Tuple[float, float]:
            score = float(s.get("score", 0.0) or 0.0)
            if not recency:
                return (score, 0.0)
            dt = _parse_date(s.get("published_date"))
            if dt is None:
                return (score, float("-inf"))
            return (score, (_to_utc(dt) - _EPOCH_UTC).total_seconds())

        return key

    async def _compress(
        self,
        query: str,
        collected: List[Dict],
        request: Any,
        user: Any,
        *,
        recency: str = "",
    ) -> List[Dict[str, Any]]:
        """Shrink the running context by keeping the highest-relevance sources
        verbatim and summarizing the rest (#5) — relevance-aware, unlike the old
        keep-the-recent-half approach. Section attribution and citation URLs of
        the summarized sources are preserved. Accounts for prior summaries in
        the word budget (consolidating them when they grow large) and chunks
        overflow text so no summarized source is silently dropped."""
        prior_summaries = [s for s in collected if s.get("url") == "compressed_summary"]
        real = [s for s in collected if s.get("url") != "compressed_summary"]
        ranked = sorted(real, key=self._relevance_key(recency), reverse=True)

        target_total = max(1, self.valves.MAX_TOTAL_CONTEXT_WORDS // 2)
        summary_words = sum(
            len((s.get("content") or "").split()) for s in prior_summaries
        )
        # If prior summaries already consume half the post-compression target,
        # consolidate them into the new summary pass instead of letting summaries
        # grow unboundedly and re-trigger compression every cycle.
        rollup_summaries: List[Dict] = []
        if prior_summaries and summary_words >= max(1, target_total // 2):
            rollup_summaries = prior_summaries
            prior_summaries = []
            summary_words = 0

        budget = max(1, target_total - summary_words)
        keep_ids: set = set()
        used = 0
        for s in ranked:
            wc = len((s.get("content") or "").split())
            if used + wc <= budget or not keep_ids:
                keep_ids.add(id(s))
                used += wc
        rest = [s for s in real if id(s) not in keep_ids]
        if not rest and not rollup_summaries:
            return collected

        # Build chunked text batches (<= _COMPRESS_CHUNK_CHARS each) so every
        # source listed in `covered` is actually summarized instead of truncated.
        entries_to_summarize: List[Tuple[str, List[str]]] = []
        for s in rollup_summaries:
            body = (s.get("content") or "").strip()
            if body:
                entries_to_summarize.append(
                    (
                        f"Prior summary ({s.get('title') or 'earlier sources'}):\n{body}",
                        list(s.get("source_urls") or []),
                    )
                )
        for s in rest:
            url = s.get("url") or ""
            body = (s.get("content") or "").strip()
            entries_to_summarize.append(
                (
                    f"Source: {s.get('title') or url} ({url})\n{body}",
                    [url] if url else [],
                )
            )

        chunks: List[str] = []
        covered: List[str] = []
        seen_covered: set = set()
        cur_parts: List[str] = []
        cur_len = 0
        for block, urls in entries_to_summarize:
            clipped = block[:_COMPRESS_CHUNK_CHARS]
            sep = 2 if cur_parts else 0
            if cur_parts and cur_len + sep + len(clipped) > _COMPRESS_CHUNK_CHARS:
                chunks.append("\n\n".join(cur_parts))
                cur_parts = [clipped]
                cur_len = len(clipped)
            else:
                cur_parts.append(clipped)
                cur_len += sep + len(clipped)
            for u in urls:
                if u and u not in seen_covered:
                    seen_covered.add(u)
                    covered.append(u)
        if cur_parts:
            chunks.append("\n\n".join(cur_parts))

        partials: List[str] = []
        for chunk in chunks:
            part = await self._llm_call(
                [
                    {
                        "role": "user",
                        "content": (
                            "Summarise these research notes. Keep all key facts/data.\n"
                            f"Topic: {query}\n\n{chunk}"
                        ),
                    }
                ],
                request,
                user,
                temperature=0.2,
                max_tokens=3000,
            )
            if part:
                partials.append(part)
        summary = "\n\n".join(partials)

        summary_entry = {
            "url": "compressed_summary",
            "title": f"Summary of {len(covered) or len(rest)} lower-relevance sources",
            "content": summary,
            "source_urls": covered,
            "section": "General",
            "sections": ["General"],
            "query": query,
            "score": 0.0,
            "depth": 0,
        }
        # Verbatim keepers in their original order, then prior + new summaries.
        kept = [s for s in collected if id(s) in keep_ids]
        return kept + prior_summaries + [summary_entry]

    # -----------------------------------------------------------------------
    # Phase 3 — final report
    # -----------------------------------------------------------------------
    def _build_source_index(
        self,
        collected: List[Dict],
        recency: str = "",
        section_titles: Optional[List[str]] = None,
    ) -> Tuple[List[Dict], str]:
        """Assign one global ``[n]`` number to each source and build the shared
        citation list.

        Real sources are interleaved round-robin across sections (highest
        relevance score / freshness first within each section) before applying
        ``REPORT_CONTEXT_MAX_CHARS`` so later sections are never starved when
        the budget fills up. Compressed summaries are placed *after* all real
        sources so real sources keep contiguous ``[1]..[k]`` numbers matching
        Open WebUI's emitted citation chips 1:1. Sources past the budget are
        dropped from BOTH the data and the references, so a citation can never
        point at a source the model wasn't shown. Each source's publish date
        (when known) is shown in its data block and reference line, and — on a
        time-sensitive topic (`recency` set) — clearly old sources are flagged
        ``may be outdated``. Returns ``(indexed, refs)`` where each `indexed`
        entry is ``{idx, src, block}`` (block = the SOURCE-n text)."""
        source_cap = self.valves.REPORT_SOURCE_MAX_CHARS
        ctx_budget = self.valves.REPORT_CONTEXT_MAX_CHARS
        now = datetime.now(timezone.utc)

        real = [s for s in collected if s.get("url") != "compressed_summary"]
        summaries = [s for s in collected if s.get("url") == "compressed_summary"]

        # Group real sources by section, preserving planned section order first
        # so every planned section receives its top-ranked sources before any
        # section claims a second or third slot under REPORT_CONTEXT_MAX_CHARS.
        # Sources attributed to multiple sections join each section's bucket and
        # are emitted once at the earliest slot where any section needs them.
        buckets: Dict[str, List[Dict]] = {}
        for title in section_titles or []:
            if title and title not in buckets:
                buckets[title] = []
        for s in real:
            for sec in _source_sections(s):
                buckets.setdefault(sec, []).append(s)

        rel_key = self._relevance_key(recency)
        ordered_buckets: List[List[Dict]] = [
            sorted(items, key=rel_key, reverse=True)
            for items in buckets.values()
            if items
        ]
        ordered: List[Dict] = []
        seen_obj_ids: set = set()
        depth_cols = max((len(b) for b in ordered_buckets), default=0)
        for col in range(depth_cols):
            for bucket in ordered_buckets:
                if col < len(bucket):
                    item = bucket[col]
                    if id(item) not in seen_obj_ids:
                        seen_obj_ids.add(id(item))
                        ordered.append(item)
        ordered.extend(summaries)

        indexed: List[Dict] = []
        ref_lines: List[str] = []
        used = 0
        n = 0
        for s in ordered:
            content = s.get("content") or ""
            if source_cap > 0:
                content = content[:source_cap]
            idx = n + 1
            dt = _parse_date(s.get("published_date"))
            stale = _is_stale(dt, recency, now)
            date_str = dt.strftime("%Y-%m-%d") if dt else ""
            block_date = f" [published {date_str}]" if date_str else ""
            block = (
                f"\n--- SOURCE {idx}: {s.get('title') or s.get('url')} "
                f"({s.get('url')}){block_date} ---\n{content}\n"
            )
            if ctx_budget > 0 and n > 0 and used + len(block) > ctx_budget:
                break
            used += len(block)
            n = idx
            indexed.append({"idx": idx, "src": s, "block": block})
            if s.get("url") == "compressed_summary":
                covered = s.get("source_urls") or []
                ref_lines.append(
                    f"[{idx}] Summary of earlier sources"
                    + (": " + "; ".join(covered) if covered else "")
                )
            else:
                ref = f"[{idx}] {s.get('url')}"
                if date_str:
                    ref += f" (published {date_str}"
                    ref += " — may be outdated)" if stale else ")"
                ref_lines.append(ref)
        if len(ordered) - n > 0:
            log.info(
                "Report context budget reached: included %d of %d sources",
                n,
                len(ordered),
            )
        return indexed, "\n".join(ref_lines)

    async def _generate_report(
        self,
        query: str,
        plan: Dict,
        collected: List[Dict[str, Any]],
        request: Any,
        user: Any,
        emitter: Optional[Callable],
    ) -> Tuple[str, List[Dict]]:
        await self._emit_status(emitter, "📝 Writing final report…")
        section_titles = [
            (s.get("title") or "").strip()
            for s in plan.get("sections", []) or []
            if isinstance(s, dict) and (s.get("title") or "").strip()
        ]
        indexed, refs = self._build_source_index(
            collected, self._effective_recency(plan), section_titles=section_titles
        )

        mode = (self.valves.REPORT_MODE or "sectioned").strip().lower()
        if mode == "single" or not plan.get("sections"):
            report = await self._report_single(query, plan, indexed, refs, request, user)
        else:
            report = await self._report_sectioned(
                query, plan, indexed, refs, request, user, emitter
            )
        return report, indexed

    async def _report_single(
        self, query: str, plan: Dict, indexed: List[Dict], refs: str,
        request: Any, user: Any,
    ) -> str:
        """Legacy one-shot report: the whole report in a single LLM call."""
        ctx = "".join(e["block"] for e in indexed)
        secs = "\n".join(
            f"- {s.get('title', 'Section')}: {s.get('description', '')}"
            for s in plan.get("sections", []) or []
            if isinstance(s, dict)
        )
        smin = self.valves.SECTION_MIN_WORDS
        smax = self.valves.SECTION_MAX_WORDS
        prompt = f"""You are a research report writer. Write a comprehensive, well-structured research report based ONLY on the provided research data. Do NOT rely on your own knowledge — use only the sources below.

**Research Topic:** {query}

**Planned Sections:**
{secs}

**Research Data:**
{ctx}

**Available Sources (for citation):**
{refs}

REQUIRED FORMAT:

# [Report Title]

## Abstract
A concise summary of key findings (200-300 words).

## Table of Contents
List all sections.

## [Section 1 Title]
Detailed content based on research data. Cite sources using [n] notation.

## [Section 2 Title]
...continue for all planned sections...

## Conclusion
Synthesise findings, key takeaways, limitations, areas for further research.

## Sources
Numbered list of all sources with URLs matching [n] citations.

GUIDELINES:
- Each section MUST be {smin}-{smax} words. Develop each section thoroughly with analysis, examples, and data from the sources.
- Write in a clear, professional, analytical tone.
- Base ALL claims on the provided research data and cite with [n].
- Include specific data, statistics, and findings from sources.
- Cover ALL planned sections — do not skip or merge sections.
- If data is thin for a section, note the gap but still write what you can.
- Write the COMPLETE report — do not truncate or say "continued below"."""
        return await self._llm_call(
            [{"role": "user", "content": prompt}],
            request, user, temperature=0.3, max_tokens=self.valves.REPORT_MAX_TOKENS,
        )

    async def _report_sectioned(
        self, query: str, plan: Dict, indexed: List[Dict], refs: str,
        request: Any, user: Any, emitter: Optional[Callable],
    ) -> str:
        """Section-by-section report (#2, #3): each section is drafted in its own
        LLM call against only its attributed sources (plus shared cross-cutting
        ones), all citing the SAME global ``[n]`` index; a synthesis pass then
        writes the title/abstract/conclusion. Sections are drafted concurrently."""
        sections = plan.get("sections", []) or []
        section_outline = [
            (
                (s.get("title") or "Section").strip(),
                (s.get("description") or "").strip(),
            )
            for s in sections
            if isinstance(s, dict)
        ]
        # Cross-cutting sources (General bucket + compressed summaries) are shared
        # context every section may cite.
        general = [
            e for e in indexed
            if "General" in _source_sections(e["src"])
            or e["src"].get("url") == "compressed_summary"
        ]

        section_sem = asyncio.Semaphore(_MAX_CONCURRENT_REPORT_SECTIONS)

        async def draft(sec: Dict) -> Tuple[str, str]:
            title = (sec.get("title") or "Section").strip()
            own = [e for e in indexed if title in _source_sections(e["src"])]
            own_idxs = {e["idx"] for e in own}
            # Always give the section its own sources; top up with shared ones.
            chosen = own + [e for e in general if e["idx"] not in own_idxs]
            others = [(t, d) for t, d in section_outline if t != title]
            async with section_sem:
                await self._emit_status(emitter, f"📝 Writing section: {title[:60]}…")
                text = await self._write_section(
                    query,
                    title,
                    sec.get("description", "") or "",
                    chosen,
                    len(own),
                    request,
                    user,
                    other_sections=others,
                )
            return title, text

        await self._emit_status(
            emitter, f"📝 Drafting {len(sections)} sections…"
        )
        drafts = await asyncio.gather(
            *[draft(sec) for sec in sections], return_exceptions=True
        )
        for d in drafts:
            if isinstance(d, asyncio.CancelledError):
                raise d
        section_texts: List[str] = []
        toc: List[str] = []
        for i, d in enumerate(drafts):
            if isinstance(d, BaseException):
                title = (sections[i].get("title") or f"Section {i+1}").strip()
                log.warning("Section %r generation failed: %s", title, d)
                section_texts.append(f"## {title}\n\n*(Section generation failed.)*")
                toc.append(title)
                continue
            title, text = d
            toc.append(title)
            section_texts.append(_normalize_section_heading(text, title))

        # Synthesis pass: title, abstract, conclusion from the section drafts.
        await self._emit_status(emitter, "📝 Writing abstract & conclusion…")
        title, abstract, conclusion = await self._write_synthesis(
            query, section_texts, request, user
        )

        toc_md = "\n".join(f"{i+1}. {t}" for i, t in enumerate(toc))
        parts = [f"# {title}"]
        if abstract:
            parts.append("## Abstract\n" + abstract)
        parts.append("## Table of Contents\n" + toc_md)
        parts.append("\n\n".join(section_texts))
        if conclusion:
            parts.append("## Conclusion\n" + conclusion)
        parts.append("## Sources\n" + (refs or "*(no sources)*"))
        return "\n\n".join(parts)

    async def _write_section(
        self,
        query: str,
        title: str,
        desc: str,
        chosen: List[Dict],
        own_count: int,
        request: Any,
        user: Any,
        *,
        other_sections: Optional[List[Tuple[str, str]]] = None,
    ) -> str:
        """Draft a single report section against `chosen` sources, citing their
        global ``[n]`` numbers."""
        smin = self.valves.SECTION_MIN_WORDS
        smax = self.valves.SECTION_MAX_WORDS
        blocks = "".join(e["block"] for e in chosen) or "(no sources gathered for this section)"
        coverage_note = (
            f"This section has {own_count} directly-relevant source(s)."
            + (" Coverage is thin — note any gaps briefly but still write what the "
               "sources support." if own_count < self.valves.MIN_SOURCES_PER_SECTION else "")
        )
        scope_note = ""
        if other_sections:
            lines = "\n".join(
                f"- {t}: {d}" if d else f"- {t}" for t, d in other_sections
            )
            scope_note = (
                "\nOther sections in this report (stay focused on your own section "
                "and do NOT duplicate their scope or repeat generic background "
                f"covered elsewhere):\n{lines}\n"
            )
        prompt = f"""You are writing ONE section of a larger research report. Write ONLY this section — no title page, abstract, intro, or conclusion.

Research topic: {query}
Section title: {title}
Section focus: {desc}
{scope_note}
{coverage_note}

Sources (cite using the bracketed [n] numbers EXACTLY as shown — they are global to the whole report):
{blocks}

Write the section as Markdown beginning with "## {title}". Target {smin}-{smax} words.
Base every claim ONLY on the sources above and cite with [n]. Include specific data, findings, and differing viewpoints where present. Do not invent sources or citation numbers."""
        return await self._llm_call(
            [{"role": "user", "content": prompt}],
            request, user, temperature=0.3, max_tokens=self.valves.REPORT_MAX_TOKENS,
        )

    async def _write_synthesis(
        self, query: str, sections_md: Any, request: Any, user: Any,
    ) -> Tuple[str, str, str]:
        """Write the report title, abstract, and conclusion from the drafted
        sections. Budgets characters proportionally across all sections so later
        sections are never cut off. Returns ``(title, abstract, conclusion)``
        with safe fallbacks."""
        if isinstance(sections_md, list):
            sec_list = [str(s) for s in sections_md if s]
            total = sum(len(s) for s in sec_list)
            if total <= _SYNTHESIS_INPUT_MAX_CHARS:
                digest = "\n\n".join(sec_list)
            elif sec_list:
                per_sec = max(800, _SYNTHESIS_INPUT_MAX_CHARS // len(sec_list))
                trimmed = [
                    (s[:per_sec].rstrip() + "\n[...]") if len(s) > per_sec else s
                    for s in sec_list
                ]
                digest = "\n\n".join(trimmed)
            else:
                digest = ""
        else:
            digest = str(sections_md or "")[:_SYNTHESIS_INPUT_MAX_CHARS]

        synth_max_tokens = min(4096, max(2000, self.valves.REPORT_MAX_TOKENS))
        prompt = f"""You are finalizing a research report. Based ONLY on the drafted sections below, write the report's title, abstract, and conclusion.

Research topic: {query}

Drafted sections:
{digest}

Respond with ONLY a JSON object:
{{"title": "concise report title", "abstract": "200-300 word summary of key findings", "conclusion": "synthesis of findings, key takeaways, limitations, and areas for further research"}}
You may reference the existing [n] citation numbers that appear in the sections."""
        raw = await self._llm_call(
            [{"role": "user", "content": prompt}],
            request, user, temperature=0.3, max_tokens=synth_max_tokens,
        )
        data = _extract_json(raw)
        if isinstance(data, dict):
            return (
                str(data.get("title") or f"Research Report: {query}").strip(),
                str(data.get("abstract") or "").strip(),
                str(data.get("conclusion") or "").strip(),
            )
        return f"Research Report: {query}", "", ""

    # -----------------------------------------------------------------------
    # Progress snapshot (survives page refresh)
    # -----------------------------------------------------------------------
    def _progress_msg(
        self,
        phase: str,
        plan: Optional[Dict] = None,
        cycle: int = 0,
        max_cycles: int = 0,
        sources: int = 0,
        snippets: int = 0,
        urls: Optional[List[str]] = None,
    ) -> str:
        p = [f"## 🔬 Deep Research — {phase}\n"]
        if plan:
            p.append(f"**Topic:** {plan.get('plan_summary','')}\n")
            ss = [s for s in (plan.get("sections") or []) if isinstance(s, dict)]
            if ss:
                titles = ", ".join(
                    str(s.get("title") or "").strip()
                    for s in ss
                    if str(s.get("title") or "").strip()
                )
                if titles:
                    p.append(f"**Sections:** {titles}\n")
        if max_cycles:
            p.append(
                f"**Progress:** cycle {cycle}/{max_cycles} · "
                f"{snippets} snippets · {sources} sources\n"
            )
        if urls:
            p.append("\nSources found so far\n")
            for i, u in enumerate(urls, 1):
                p.append(f"{i}. {u}")
        p.append("\n*Research in progress — this updates automatically…*\n")
        return "\n".join(p)

    # -----------------------------------------------------------------------
    # MCP tool resolution
    # -----------------------------------------------------------------------
    async def _resolve_tools(
        self,
        registry: Any,
        request: Any,
        user: Any,
        metadata: Optional[dict],
        event_call: Optional[Callable],
    ) -> Tuple[Optional[ResearchTools], Any]:
        """Locate search_web + fetch_page for this run.

        Prefers the callables Open WebUI already resolved for the chat
        (``__tools__``, present when the MCP server is enabled on the chat or
        attached to the model). Otherwise connects directly through Open WebUI's
        configured MCP connections — honouring their auth, access control, and
        tool filters via ``connect_mcp_server`` — so the pipe works without the
        user toggling the tool on every chat.

        Returns ``(tools, owned_client)``; `owned_client` is non-None only when
        the pipe opened the connection itself and must disconnect it (in this
        same task) when the run ends. ``(None, None)`` when no server qualifies.
        """
        wanted = (self.valves.MCP_SERVER_ID or "").strip()
        settings = dict(
            timeout=float(max(0, self.valves.TOOL_CALL_TIMEOUT)),
            num_results=max(0, self.valves.SEARCH_RESULTS_PER_QUERY),
            default_time_range=(self.valves.SEARCH_TIME_RANGE or "").strip(),
        )

        found = _tools_from_registry(registry, wanted)
        if found:
            server_id, fns = found

            async def invoke_registry(tool: str, args: Dict[str, Any]) -> Any:
                return await fns[tool](**args)

            log.info("Using MCP server %r from the chat's tools", server_id)
            return ResearchTools(server_id, invoke_registry, **settings), None

        server_id, client = await self._connect_mcp(
            wanted, request, user, metadata, event_call
        )
        if client is None:
            return None, None

        async def invoke_client(tool: str, args: Dict[str, Any]) -> Any:
            return await client.call_tool(tool, function_args=args)

        log.info("Connected to MCP server %r directly", server_id)
        return ResearchTools(server_id, invoke_client, **settings), client

    async def _connect_mcp(
        self,
        wanted: str,
        request: Any,
        user: Any,
        metadata: Optional[dict],
        event_call: Optional[Callable],
    ) -> Tuple[str, Any]:
        """Open a connection to the MCP server that provides both tools.

        Tries `wanted` when set, else every enabled MCP tool-server connection
        in order, keeping the first whose (filtered) tool list has both
        search_web and fetch_page. Returns ``(server_id, client)`` or
        ``("", None)``. Runs sequentially in the caller's task: Open WebUI's MCP
        client must be closed in the task that opened it.
        """
        if request is None or user is None:
            return "", None
        try:
            from open_webui.utils.tools import connect_mcp_server
        except ImportError as e:
            log.warning("Open WebUI MCP support unavailable: %s", e)
            return "", None

        if wanted:
            server_ids = [wanted]
        else:
            try:
                connections = await Config.get("tool_server.connections", []) or []
            except Exception as e:
                log.warning("Could not read tool server connections: %s", e)
                connections = []
            server_ids = [
                (c.get("info") or {}).get("id")
                for c in connections
                if isinstance(c, dict)
                and c.get("type") == "mcp"
                and (c.get("config") or {}).get("enable")
            ]

        extra_params = {"__metadata__": metadata or {}, "__event_call__": event_call}
        for server_id in server_ids:
            if not server_id:
                continue
            try:
                result = await connect_mcp_server(request, server_id, user, extra_params)
            except Exception as e:
                log.warning("Could not connect to MCP server %r: %s", server_id, e)
                continue
            if result is None:
                continue
            client, specs = result
            names = {s.get("name") for s in specs or [] if isinstance(s, dict)}
            if all(t in names for t in _REQUIRED_TOOLS):
                return server_id, client
            try:
                await client.disconnect()
            except Exception as e:
                log.warning("Failed to disconnect MCP server %r: %s", server_id, e)
        return "", None

    # -----------------------------------------------------------------------
    # Follow-up questions about a finished report
    # -----------------------------------------------------------------------
    async def _answer_followup(
        self, messages: List[Dict], request: Any, user: Any
    ) -> str:
        """Answer a message sent after a report was delivered in this chat.

        The conversation (report included, done-markers stripped) goes to
        RESEARCH_MODEL with an instruction to answer from the report's sources,
        rather than starting a second research run or returning an empty reply.
        """
        followup_instruction = (
            "Earlier in this conversation you delivered a deep-research report "
            "with numbered [n] sources. Answer the user's follow-up using that "
            "report and its sources, citing [n] where relevant. If the answer "
            "isn't supported by the report, say so plainly and suggest starting "
            "a new Deep Research chat for that question."
        )
        prior_system: List[str] = []
        convo: List[Dict] = []
        for m in messages:
            role, content = m.get("role"), m.get("content")
            # With native function calling, Open WebUI 0.13.1+ adds hidden
            # tool calls and results (memory recall, skill and knowledge
            # lists) to the history. This request declares no tools, so keep
            # only the conversation's text.
            if role not in ("system", "user", "assistant") or not content:
                continue
            if role == "system":
                if isinstance(content, str) and content.strip():
                    prior_system.append(content.strip())
                continue
            if role == "assistant" and isinstance(content, str):
                for marker in _DONE_MARKERS:
                    content = content.replace(marker, "")
                content = content.rstrip()
            convo.append({"role": role, "content": content})
        system_content = (
            "\n\n".join(prior_system + [followup_instruction])
            if prior_system
            else followup_instruction
        )
        system = {"role": "system", "content": system_content}
        return await self._llm_call(
            [system, *convo], request, user, temperature=0.3, max_tokens=4096
        )

    # -----------------------------------------------------------------------
    # Main entry point
    # -----------------------------------------------------------------------
    async def pipe(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
        __event_call__: Optional[Callable[[dict], Awaitable[Any]]] = None,
        __request__: Optional[Any] = None,
        __task__: Optional[str] = None,
        __metadata__: Optional[dict] = None,
        __tools__: Optional[dict] = None,
    ) -> str:
        """
        Orchestrate the deep-research workflow.

        Returns the final report directly, as required by Open WebUI's pipe
        response lifecycle. Replace events are used only for live progress.
        """
        # ==============================================================
        # TASK GUARD: Open WebUI invokes the selected model for background
        # tasks like title_generation, tags_generation, follow_up_generation
        # and autocomplete_generation. These must NOT trigger a full
        # research run. Instead, forward the request to the underlying
        # model for a quick answer.
        # ==============================================================
        if __task__:
            log.info(f"Task call received: {__task__} — forwarding to model")
            task_model = (self.valves.RESEARCH_MODEL or "").strip()
            task_messages = body.get("messages", [])
            task_fallback = (
                "Deep Research" if "title" in str(__task__).lower() else ""
            )
            if not task_model or task_model == body.get("model"):
                # A pipe has no implicit "default" model ID in Open WebUI.
                # Returning a stable label is preferable to recursively invoking
                # this pipe or making a request for a nonexistent model.
                return task_fallback
            try:
                user_obj = None
                if __user__:
                    user_obj = await Users.get_user_by_id(__user__["id"])
                payload = {
                    "model": task_model,
                    "messages": task_messages,
                    "stream": False,
                    "temperature": 0.5,
                    "max_tokens": 1024,
                }
                response = await generate_chat_completion(
                    __request__, payload, user=user_obj
                )
                return await self._read_completion(response) or task_fallback
            except Exception as e:
                log.warning(f"Task forwarding failed: {e}")
                return task_fallback

        log.info("Deep Research pipe invoked — main research flow")

        research_model = (self.valves.RESEARCH_MODEL or "").strip()
        if not research_model:
            return (
                "Deep Research is not configured: set the RESEARCH_MODEL valve "
                "to an accessible Open WebUI model ID."
            )
        if research_model == body.get("model"):
            return (
                "Deep Research is misconfigured: RESEARCH_MODEL cannot be the "
                "Deep Research pipe itself."
            )

        user_obj = None
        if __user__:
            user_obj = await Users.get_user_by_id(__user__["id"])

        # ==============================================================
        # FOLLOW-UP: the conversation already has a completed report, so
        # answer the new message about it instead of researching again.
        # ==============================================================
        all_messages = body.get("messages", [])
        if any(
            msg.get("role") == "assistant"
            and isinstance(msg.get("content"), str)
            and any(marker in msg["content"] for marker in _DONE_MARKERS)
            for msg in all_messages
        ):
            log.info("Report already delivered in this chat; answering follow-up")
            try:
                return await self._answer_followup(all_messages, __request__, user_obj)
            except Exception as e:
                log.error(f"Follow-up answer failed: {e}")
                return f"Follow-up failed: {e}"

        # Open WebUI 0.12 records the user's prompt (before file/knowledge
        # context is injected into the messages) as `base_user_prompt`. Prefer
        # it so an attached file's RAG wrapper doesn't become the research
        # query.
        meta = __metadata__ or {}
        user_query = str(
            meta.get("base_user_prompt") or meta.get("user_prompt") or ""
        ).strip()
        if not user_query:
            _, messages = pop_system_message(all_messages)
            user_query = (get_last_user_message(messages) or "").strip()
        if not user_query:
            return "Please provide a research topic or question."

        tools, owned_client = await self._resolve_tools(
            __tools__, __request__, user_obj, __metadata__, __event_call__
        )
        if tools is None:
            wanted = (self.valves.MCP_SERVER_ID or "").strip()
            return (
                "Deep Research needs the MCP server's search_web and fetch_page "
                "tools, but "
                + (
                    f"the MCP server {wanted!r} (MCP_SERVER_ID) is unavailable or "
                    "doesn't expose both."
                    if wanted
                    else "no enabled MCP tool server exposing both was found."
                )
                + " Add it under Admin Settings → Integrations → Connectors "
                "(External Tool Servers before 0.14; type MCP, Streamable "
                "HTTP), or set MCP_SERVER_ID in this function's valves."
            )

        try:
            # ======================================================
            # PHASE 1 — plan
            # ======================================================
            await self._emit_status(__event_emitter__, "🚀 Starting deep research…")
            plan_text, plan = await self._generate_plan(
                user_query,
                __request__,
                user_obj,
                tools,
                __event_emitter__,
            )

            # ======================================================
            # PLAN CONFIRMATION (only user interaction point)
            # ======================================================
            if not self.valves.SKIP_PLAN_CONFIRMATION and __event_call__:
                await self._emit_status(
                    __event_emitter__,
                    "⏳ Waiting for plan confirmation…",
                )
                try:
                    confirmation = await __event_call__(
                        {
                            "type": "input",
                            "data": {
                                "title": "📋 Research Plan Review",
                                "message": (
                                    f"{plan_text}\n\n"
                                    "Type **ok** or **yes** to proceed, "
                                    "or describe changes you'd like."
                                ),
                                "placeholder": (
                                    "ok / yes / your modifications…"
                                ),
                            },
                        }
                    )
                except Exception as exc:
                    # Continue with the generated plan rather than discarding an
                    # otherwise valid research run.
                    log.warning("Plan confirmation unavailable: %s", exc)
                    confirmation = None

                # The dialog's Cancel button answers False: stop here.
                if confirmation is False:
                    await self._emit_status(
                        __event_emitter__, "🛑 Research cancelled", done=True
                    )
                    return "Research cancelled at the plan review step."

                raw_resp = ""
                if isinstance(confirmation, dict):
                    # Timeouts and closed tabs come back as {"error": ...};
                    # proceed with the generated plan.
                    if confirmation.get("error"):
                        log.warning(
                            "Plan confirmation interrupted: %s",
                            confirmation["error"],
                        )
                    else:
                        raw_resp = str(confirmation.get("value", "")).strip()
                elif isinstance(confirmation, str):
                    raw_resp = confirmation.strip()

                if raw_resp.lower() not in {
                    "ok",
                    "yes",
                    "y",
                    "continue",
                    "proceed",
                    "go",
                    "looks good",
                    "lgtm",
                    "approve",
                    "confirmed",
                    "",
                }:
                    await self._emit_status(
                        __event_emitter__,
                        "🔄 Adjusting plan…",
                    )
                    mod = await self._llm_call(
                        [
                            {
                                "role": "user",
                                "content": (
                                    "Modify this research plan.\n\n"
                                    f"Query: {user_query}\n"
                                    f"Plan: {json.dumps(plan)}\n"
                                    f"Changes: {raw_resp}\n\n"
                                    "Return updated JSON only."
                                ),
                            }
                        ],
                        __request__,
                        user_obj,
                        temperature=0.4,
                    )
                    modified = _normalize_plan(
                        _extract_json(mod), user_query, require_sections=True
                    )
                    if modified is not None:
                        plan = modified
                    else:
                        log.warning("Modified plan parse failed; keeping original plan")
                        await self._emit_status(
                            __event_emitter__,
                            "⚠️ Could not parse plan changes; continuing with original plan…",
                        )

            # ======================================================
            # Write initial progress into message body
            # ======================================================
            await self._emit_replace(
                __event_emitter__,
                self._progress_msg("Starting research…", plan=plan),
            )

            # ======================================================
            # PHASE 2 — research loop (autonomous, no user prompts)
            # ======================================================
            await self._emit_status(__event_emitter__, "🔬 Researching…")
            collected, source_urls, cycles_run = await self._research_loop(
                user_query,
                plan,
                __request__,
                user_obj,
                tools,
                __event_emitter__,
            )

            if not collected:
                msg = (
                    "Unable to gather sufficient research data. Check that the "
                    f"MCP server {tools.server_id!r} can search, or refine the "
                    "query."
                )
                if tools.last_error:
                    msg += f"\n\nLast tool error: {tools.last_error}"
                await self._emit_replace(__event_emitter__, "")
                await self._emit_status(
                    __event_emitter__,
                    "⚠️ No data collected",
                    done=True,
                )
                return msg

            # Update progress
            max_cycles = max(1, self.valves.MAX_RESEARCH_CYCLES)
            await self._emit_replace(
                __event_emitter__,
                self._progress_msg(
                    "Writing report…",
                    plan=plan,
                    cycle=cycles_run,
                    max_cycles=max_cycles,
                    sources=len(source_urls),
                    snippets=len(collected),
                    urls=source_urls,
                ),
            )

            # ======================================================
            # PHASE 3 — report
            # ======================================================
            report, indexed = await self._generate_report(
                user_query,
                plan,
                collected,
                __request__,
                user_obj,
                __event_emitter__,
            )

            # Append the done-marker so later messages in this chat are
            # answered as follow-ups instead of re-running research.
            report_with_marker = report + _DONE_MARKER

            # Clear any "in-progress" content from the message body so
            # the returned report doesn't get appended after it.
            await self._emit_replace(__event_emitter__, "")

            # Emit citations strictly from `indexed` (where real sources hold
            # contiguous [1]..[k] ahead of any summaries) so Open WebUI chips
            # match the report's inline [n] numbers 1:1.
            for entry in indexed:
                s = entry["src"]
                if s.get("url") and s["url"] != "compressed_summary":
                    await self._emit_citation(
                        __event_emitter__,
                        s["url"],
                        s.get("title") or s["url"],
                        (s.get("content") or "")[:300],
                    )

            await self._emit_status(
                __event_emitter__,
                f"✅ Done — {len(source_urls)} sources, "
                f"{len(plan.get('sections',[]))} sections",
                done=True,
            )

            return report_with_marker

        except Exception as e:
            log.error(f"Deep Research error: {e}", exc_info=True)
            await self._emit_status(
                __event_emitter__,
                f"❌ Failed: {e}",
                done=True,
            )
            return f"Research error: {e}"
        finally:
            # A connection the pipe opened itself is closed here, in the task
            # that opened it (MCP sessions can't be closed from another task).
            if owned_client is not None:
                try:
                    await owned_client.disconnect()
                except Exception as e:
                    log.warning("Failed to disconnect MCP client: %s", e)
