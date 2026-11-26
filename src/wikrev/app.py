from __future__ import annotations

import asyncio
import html
import logging
import re
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown import Markdown
from markupsafe import Markup

from . import copilot_client
from .config import CONFIG_PATH, init_config, load_config, save_group_by_topic, save_last_run, save_sort_order
from .git_changes import (
    ChangeDetail,
    ChangeGroup,
    _get_repo_prefix,
    build_change_entries,
    get_change_details,
    get_commits_since,
    git_pull,
    group_consecutive,
    infer_azure_wiki_base_url,
)
from .richdiff import render_rich_diff
from .runtime_env import get_external_repo_venv_warning
from .summarizer import (
    SUMMARY_PROMPT_VERSION,
    get_cached_summaries,
    get_cached_summary,
    set_cached_summary,
    summarize_with_copilot,
)
from .topics import (
    MIN_PAGES,
    arrange,
    collect_pages,
    folder_topics,
    get_cached_topics,
    get_topics,
    page_display_name,
    wants_ai,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "templates"))
TEMPLATES.env.filters["urlencode"] = lambda value: quote(str(value), safe="")

logger = logging.getLogger(__name__)


def _timeago(dt: datetime) -> str:
    """Return a human-readable 'time ago' string."""
    now = datetime.now().astimezone()
    delta = now - dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 7:
        return f"{days}d ago"
    weeks = days // 7
    return f"{weeks}w ago"


TEMPLATES.env.filters["timeago"] = _timeago


def _summary_html(text: str) -> Markup:
    """Render only **bold**; everything else in the model's reply stays literal."""
    return Markup(re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", html.escape(text)))


TEMPLATES.env.filters["summary_html"] = _summary_html

# The index only renders lightweight card shells; each card's diffs and rendered
# views are fetched on demand. These caches let those per-card requests (and the
# summary endpoint) skip re-running the git pipeline.
_GROUPS_CACHE: "OrderedDict[tuple, dict[str, ChangeGroup]]" = OrderedDict()
_GROUPS_CACHE_MAX = 16
_DETAIL_CACHE: "OrderedDict[tuple, ChangeDetail]" = OrderedDict()
_DETAIL_CACHE_MAX = 500
_CACHE_LOCK = threading.Lock()


def _lru_put(cache: OrderedDict, key, value, max_size: int) -> None:
    with _CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)


def _lru_get(cache: OrderedDict, key):
    with _CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _groups_cache_key(config, since: datetime) -> tuple:
    return (str(config.repo_path), since.isoformat(), tuple(config.path_filters or ()))


def _compute_groups(config, since: datetime) -> list[ChangeGroup]:
    repo_prefix = _get_repo_prefix(config.repo_path)
    commits = get_commits_since(config.repo_path, since)
    entries = build_change_entries(commits, config.path_filters, repo_prefix)
    groups = group_consecutive(entries)
    _lru_put(
        _GROUPS_CACHE,
        _groups_cache_key(config, since),
        {group.group_id: group for group in groups},
        _GROUPS_CACHE_MAX,
    )
    return groups


def _find_group(config, since: datetime, group_id: str) -> ChangeGroup | None:
    cached = _lru_get(_GROUPS_CACHE, _groups_cache_key(config, since))
    if cached is not None and group_id in cached:
        return cached[group_id]
    # Unknown id (e.g. server restarted or new commits arrived): recompute once.
    for group in _compute_groups(config, since):
        if group.group_id == group_id:
            return group
    return None


def _groups_and_prefix(config, since: datetime) -> tuple[list[ChangeGroup], str]:
    """Groups for the window (cached when possible) and the repo path prefix."""
    cached = _lru_get(_GROUPS_CACHE, _groups_cache_key(config, since))
    groups = list(cached.values()) if cached is not None else _compute_groups(config, since)
    return groups, _get_repo_prefix(config.repo_path)


def _get_detail(config, group: ChangeGroup) -> ChangeDetail:
    # Commit hashes pin the content, so entries never go stale.
    key = (str(config.repo_path), group.file_path, tuple(group.commits))
    detail = _lru_get(_DETAIL_CACHE, key)
    if detail is None:
        detail = get_change_details(config.repo_path, [group])[0]
        _lru_put(_DETAIL_CACHE, key, detail, _DETAIL_CACHE_MAX)
    return detail

app = FastAPI()
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
_BACKGROUND_TASKS: set[asyncio.Task] = set()


@app.on_event("startup")
async def startup_pull():
    """Auto-pull the wiki repo on startup (equivalent to Pull & Refresh button)."""
    try:
        config = load_config()
        # Off the event loop, and bounded by GIT_PULL_TIMEOUT_SECONDS so a stalled
        # network or credential prompt can't wedge startup forever.
        await asyncio.to_thread(git_pull, config.repo_path)
    except Exception:
        logger.warning("Startup git pull failed", exc_info=True)
    task = asyncio.create_task(_prefetch_topics())
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def _prefetch_topics() -> None:
    """Group the current window in the background so the first page load has topics."""
    try:
        config = load_config()
        if not (config.enable_copilot and config.group_by_topic):
            return
        groups, repo_prefix = await asyncio.to_thread(_groups_and_prefix, config, config.last_run)
        pages = collect_pages(groups, repo_prefix)
        if wants_ai(pages):
            await get_topics(pages, config.copilot_topic_model, config.repo_path)
    except Exception:
        logger.warning("Background topic grouping failed", exc_info=True)


@app.on_event("shutdown")
async def shutdown_copilot():
    for task in list(_BACKGROUND_TASKS):
        task.cancel()
    await copilot_client.shutdown()


def _extract_title(markdown_text: str | None, file_path: str) -> str:
    from urllib.parse import unquote
    return unquote(Path(file_path).name)


def _render_markdown(text: str | None) -> str:
    if not text:
        return ""
    return _markdown_to_html(text)


_AZURE_MERMAID = re.compile(
    r"^:::\s*mermaid\s*\r?\n(?P<diagram>.*?)^:::\s*$",
    flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_MARKDOWN_LOCAL = threading.local()


def _markdown_converter() -> Markdown:
    # Building a Markdown instance is costly and instances aren't thread-safe,
    # so each worker thread reuses its own.
    converter = getattr(_MARKDOWN_LOCAL, "converter", None)
    if converter is None:
        converter = Markdown(extensions=["tables", "fenced_code"])
        _MARKDOWN_LOCAL.converter = converter
    return converter


@lru_cache(maxsize=20000)
def _markdown_to_html(text: str) -> str:
    normalized = _AZURE_MERMAID.sub(
        lambda match: f"```mermaid\n{match.group('diagram').rstrip()}\n```",
        text,
    )
    return _markdown_converter().reset().convert(normalized)


def _build_wiki_page_url(
    wiki_base_url: str | None,
    file_path: str,
    repo_prefix: str,
) -> str | None:
    if not wiki_base_url:
        return None

    relative_path = file_path.replace("\\", "/")
    if repo_prefix and relative_path.startswith(repo_prefix):
        relative_path = relative_path[len(repo_prefix):]
    if relative_path.lower().endswith(".md"):
        relative_path = relative_path[:-3]
    page_path = "/" + unquote(relative_path).lstrip("/")

    if "{path}" in wiki_base_url:
        return wiki_base_url.replace("{path}", quote(page_path, safe="/"))

    parsed = urlsplit(wiki_base_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["pagePath"] = page_path
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _render_inline_diff(base_text: str | None, head_text: str | None) -> str:
    """Render a GitHub-style rich markdown diff (see richdiff.render_rich_diff)."""
    return render_rich_diff(base_text, head_text, _markdown_to_html)


def _summary_key(group: ChangeGroup, model: str) -> str:
    return f"summary-v{SUMMARY_PROMPT_VERSION}|{model}|{group.group_id}|{group.oldest_commit}"


def _commit_lines(group: ChangeGroup) -> list[dict]:
    """One line per distinct commit message, newest first, with its repeat count."""
    lines: dict[str, dict] = {}
    for commit, subject in zip(group.commits, group.subjects):
        line = lines.get(subject)
        if line is None:
            lines[subject] = {"commit": commit, "subject": subject, "count": 1}
        else:
            line["count"] += 1
    return list(lines.values())


def _renamed_from(group: ChangeGroup, repo_prefix: str) -> str | None:
    """The page's old name when it was renamed within the group, else None."""
    if not group.base_path or group.base_path == group.file_path:
        return None
    old, new = PurePosixPath(group.base_path), PurePosixPath(group.file_path)
    if old.parent == new.parent:
        return unquote(old.name)
    return page_display_name(group.base_path, repo_prefix)


def _page_of(group: ChangeGroup) -> str:
    return group.page_path or group.file_path


def _ordered(items: list, sort_order: str) -> list:
    """Groups come newest first; flip them for the oldest-first view."""
    return list(reversed(items)) if sort_order == "oldest_first" else list(items)


def _topic_sections(cards: list[dict], topics) -> list[dict]:
    sections = []
    for topic, members in arrange(cards, lambda card: _page_of(card["group"]), topics):
        authors = list(dict.fromkeys(card["group"].author for card in members))
        sections.append({"title": topic.title, "summary": topic.summary, "cards": members, "authors": authors})
    return sections


def _topic_layout(config, groups: list[ChangeGroup], repo_prefix: str):
    """How the index groups its cards: (topics or None, whether Copilot is still working).

    Topics are None for the plain chronological list. While Copilot works on
    topics, the page shows the plain list and fetches /topics in the background.
    """
    if not config.group_by_topic:
        return None, False
    pages = collect_pages(groups, repo_prefix)
    if len(pages) < MIN_PAGES:
        return None, False
    if config.enable_copilot and wants_ai(pages):
        cached = get_cached_topics(pages, config.copilot_topic_model)
        return (cached, False) if cached else (None, True)
    return folder_topics(pages), False


@app.get("/", response_class=HTMLResponse)
def index(request: Request, weeks_back: int = 0):
    # Deliberately sync: FastAPI runs it in a threadpool so the blocking git work
    # cannot stall the event loop (and every other request).
    config = load_config()
    since = config.last_run - timedelta(weeks=weeks_back)
    repo_prefix = _get_repo_prefix(config.repo_path)
    wiki_base_url = config.wiki_base_url or infer_azure_wiki_base_url(config.repo_path)

    groups = _compute_groups(config, since)
    summaries = get_cached_summaries()

    change_cards = []
    for group in groups:
        change_cards.append(
            {
                "group": group,
                "title": _extract_title(None, group.file_path),
                "wiki_url": _build_wiki_page_url(wiki_base_url, group.file_path, repo_prefix),
                "summary": summaries.get(_summary_key(group, config.copilot_model)),
                "commit_lines": _commit_lines(group),
                "renamed_from": _renamed_from(group, repo_prefix),
            }
        )
    change_cards = _ordered(change_cards, config.sort_order)

    topics, topics_pending = _topic_layout(config, groups, repo_prefix)
    sections = _topic_sections(change_cards, topics) if topics else None

    now = datetime.now().astimezone()

    return TEMPLATES.TemplateResponse(
        request,
        "index.html",
        {
            "config_path": CONFIG_PATH,
            "style_version": (BASE_DIR / "static" / "styles.css").stat().st_mtime_ns,
            "last_run": since,
            "fetch_time": now,
            "weeks_back": weeks_back,
            "changes": change_cards,
            "sections": sections,
            "topics_pending": topics_pending,
            "group_by_topic": config.group_by_topic,
            "enable_copilot": config.enable_copilot,
            "sort_order": config.sort_order,
        },
    )


@app.get("/topics", response_class=HTMLResponse)
async def topic_sections(request: Request, weeks_back: int = 0):
    """Topic sections for the index; the page moves its existing cards into the slots."""
    config = load_config()
    since = config.last_run - timedelta(weeks=weeks_back)
    groups, repo_prefix = await asyncio.to_thread(_groups_and_prefix, config, since)
    pages = collect_pages(groups, repo_prefix)
    if len(pages) < MIN_PAGES:
        return HTMLResponse("")

    note = None
    if config.enable_copilot and wants_ai(pages):
        try:
            topics = await get_topics(pages, config.copilot_topic_model, config.repo_path)
        except Exception as exc:
            logger.warning("Copilot topic grouping failed: %s", exc, exc_info=True)
            topics = folder_topics(pages)
            note = "Copilot couldn't group these changes by topic, so they are grouped by folder."
    else:
        topics = folder_topics(pages)

    cards = [{"group": group} for group in _ordered(groups, config.sort_order)]
    return TEMPLATES.TemplateResponse(
        request,
        "topics_fragment.html",
        {"sections": _topic_sections(cards, topics), "note": note, "slots": True},
    )


@app.get("/card/{group_id:path}", response_class=HTMLResponse)
def card_body(request: Request, group_id: str, weeks_back: int = 0):
    """Diffs and rendered views for one change card, loaded lazily by the page."""
    config = load_config()
    since = config.last_run - timedelta(weeks=weeks_back)
    group = _find_group(config, since, group_id)
    if group is None:
        return HTMLResponse(
            '<p class="muted">This change is no longer in the review window. Reload the page.</p>'
        )

    detail = _get_detail(config, group)
    return TEMPLATES.TemplateResponse(
        request,
        "card_body.html",
        {
            "diff_text": detail.diff_text,
            "split_diff_text": detail.split_diff_text,
            "has_per_commit": len(group.commits) > 1 and bool(detail.split_diff_text),
            "rendered_diff": _render_inline_diff(detail.base_content, detail.head_content),
            "rendered_final": _render_markdown(detail.head_content),
        },
    )

@app.post("/refresh")
def refresh():
    config = load_config()
    git_pull(config.repo_path)
    return RedirectResponse(url="/", status_code=303)


@app.post("/clear-summaries")
def clear_summaries():
    from .summarizer import CACHE_PATH as summaries
    from .topics import CACHE_PATH as overviews
    summaries.unlink(missing_ok=True)
    overviews.unlink(missing_ok=True)
    return RedirectResponse(url="/", status_code=303)


@app.post("/mark-reviewed")
def mark_reviewed():
    now = datetime.now().astimezone()
    save_last_run(now)
    return RedirectResponse(url="/", status_code=303)


@app.post("/toggle-sort-order")
def toggle_sort_order():
    config = load_config()
    new_order = "oldest_first" if config.sort_order == "newest_first" else "newest_first"
    save_sort_order(new_order)
    return RedirectResponse(url="/", status_code=303)


@app.post("/toggle-topic-grouping")
def toggle_topic_grouping(weeks_back: int = 0):
    config = load_config()
    save_group_by_topic(not config.group_by_topic)
    url = f"/?weeks_back={weeks_back}" if weeks_back > 0 else "/"
    return RedirectResponse(url=url, status_code=303)


@app.get("/summary/{group_id:path}", response_class=HTMLResponse)
async def get_summary(request: Request, group_id: str, weeks_back: int = 0):
    config = load_config()
    since = config.last_run - timedelta(weeks=weeks_back)
    group = await asyncio.to_thread(_find_group, config, since, group_id)
    if group is None:
        return HTMLResponse("Summary not available.")

    summary_key = _summary_key(group, config.copilot_model)
    summary = get_cached_summary(summary_key)
    if summary:
        return HTMLResponse(_summary_html(summary))

    if not config.enable_copilot:
        return HTMLResponse("Copilot summaries disabled in config.")

    detail = await asyncio.to_thread(_get_detail, config, group)
    if not detail.diff_text and detail.base_content == detail.head_content:
        summary = "No net change to the page across these edits."
    else:
        try:
            summary = await summarize_with_copilot(detail.diff_text, config.copilot_model, group.subjects)
        except Exception:
            logger.exception("Failed to get Copilot summary for %s", summary_key)
            return HTMLResponse("AI summary unavailable.")

    set_cached_summary(summary_key, summary)
    return HTMLResponse(_summary_html(summary))


def main() -> None:
    import argparse
    import sys

    import uvicorn

    parser = argparse.ArgumentParser(description="WikRev - Wiki Reviewer")
    parser.add_argument("--init", action="store_true", help="Initialize a config.json file in the current directory")
    args = parser.parse_args()

    if args.init:
        try:
            path = init_config()
            print(f"Created config file: {path}")
            print("Edit this file to configure your wiki repository path and other settings.")
        except FileExistsError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    runtime_warning = get_external_repo_venv_warning()
    if runtime_warning:
        print(runtime_warning, file=sys.stderr)

    if not CONFIG_PATH.exists():
        print(f"Error: Config file not found: {CONFIG_PATH}", file=sys.stderr)
        print("Run 'wikrev --init' to create a default config file.", file=sys.stderr)
        sys.exit(1)

    uvicorn.run("wikrev.app:app", host="127.0.0.1", port=8010, reload=True)
