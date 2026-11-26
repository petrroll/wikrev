import asyncio
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from starlette.requests import Request

from wikrev import app as site
from wikrev import topics
from wikrev.git_changes import ChangeGroup
from wikrev.topics import (
    OTHER_TOPIC,
    PageInfo,
    Topic,
    arrange,
    collect_pages,
    folder_topics,
    get_topics,
    page_display_name,
    parse_topics,
)


def _pages(*names: str) -> list[PageInfo]:
    return [PageInfo(path=f"Wiki/{name}.md", name=name) for name in names]


def _group(author: str, path: str, page_path: str, *commits: str) -> ChangeGroup:
    date = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return ChangeGroup(
        group_id=f"{path}|{commits[0]}",
        file_path=path,
        author=author,
        newest_commit=commits[0],
        oldest_commit=commits[-1],
        newest_date=date,
        oldest_date=date,
        subjects=[f"Edit {commit}" for commit in commits],
        commits=list(commits),
        commit_paths=[path] * len(commits),
        base_path=path,
        page_path=page_path,
    )


class PageDisplayNameTests(TestCase):
    def test_turns_dashes_into_spaces_and_unescapes_real_dashes(self) -> None:
        name = page_display_name("Wiki/Service/CI%2DCD-deployments.md", "Wiki/")

        self.assertEqual(name, "Service/CI-CD deployments")


class CollectPagesTests(TestCase):
    def test_merges_authors_of_a_page_under_its_newest_name(self) -> None:
        pages = collect_pages(
            [
                _group("Ada", "Wiki/New.md", "Wiki/New.md", "c3"),
                _group("Bob", "Wiki/Old.md", "Wiki/New.md", "c2", "c1"),
                _group("Ada", "Wiki/Another.md", "Wiki/Another.md", "c4"),
            ],
            "Wiki/",
        )

        self.assertEqual([(p.path, p.authors) for p in pages], [
            ("Wiki/Another.md", ["Ada"]),
            ("Wiki/New.md", ["Ada", "Bob"]),
        ])
        self.assertEqual(pages[1].commits, {"c1", "c2", "c3"})


class ParseTopicsTests(TestCase):
    def test_two_sentence_takeaway_keeps_its_ending_and_only_bold_renders_as_markup(self) -> None:
        summary = (
            "Production deployments now require **independent approval** before a release coordinator "
            "can promote a candidate build. Emergency rollbacks can still bypass that safeguard, but "
            "the coordinator must document the justification in the <deployment log> before scheduling "
            "another production rollout."
        )
        [topic] = parse_topics(json.dumps({"topics": [{"title": "Deployments", "pages": [1], "summary": summary}]}),
                               _pages("Release"))
        self.assertEqual(topic.summary, summary)
        section = {"title": topic.title, "summary": topic.summary, "authors": [], "cards": []}
        header = site.TEMPLATES.env.get_template("topic_section.html").render(section=section)
        self.assertIn("<strong>independent approval</strong>", header)
        self.assertIn("&lt;deployment log&gt; before scheduling another production rollout.", header)

    def test_every_page_lands_in_exactly_one_topic(self) -> None:
        pages = _pages("Release", "Deploy", "Alerts", "Redis", "Intro")
        reply = (
            "Here you go:\n```json\n"
            '{"topics": ['
            '{"title": "Releases.", "pages": [1, "2", true, 99]},'
            '{"title": "Monitoring", "pages": [3, 1]},'
            '{"title": "releases", "pages": [4]},'
            '{"title": "Empty", "pages": []}'
            "]}\n```"
        )

        result = parse_topics(reply, pages)

        self.assertEqual(result, [
            Topic("Releases", ["Wiki/Release.md", "Wiki/Deploy.md", "Wiki/Redis.md"], "Pages changed: Release, Deploy, Redis"),
            Topic("Monitoring", ["Wiki/Alerts.md"], "Pages changed: Alerts"),
            Topic(OTHER_TOPIC, ["Wiki/Intro.md"], "Pages changed: Intro"),
        ])

    def test_rejects_a_reply_that_assigns_nothing(self) -> None:
        pages = _pages("Release", "Deploy")

        for reply in ("Sorry, I can't help.", '{"topics": [{"title": "X", "pages": [7]}]}'):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                parse_topics(reply, pages)


class FolderTopicsTests(TestCase):
    def test_groups_by_first_two_folders_and_folder_pages_join_their_folder(self) -> None:
        pages = _pages("Service/SOPs/Release", "Service/SOPs", "Readme", "Intro/Setup", "Service/SOPs/Deploy")
        pages[0].subjects = ["Updated page '/Release'.", "Require approval before deploying"]

        self.assertEqual(folder_topics(pages), [
            Topic("Service / SOPs", ["Wiki/Service/SOPs/Release.md", "Wiki/Service/SOPs.md", "Wiki/Service/SOPs/Deploy.md"],
                  "Commit notes: Require approval before deploying"),
            Topic("Top-level pages", ["Wiki/Readme.md"], "Pages changed: Readme"),
            Topic("Intro", ["Wiki/Intro/Setup.md"], "Pages changed: Setup"),
        ])


class ArrangeTests(TestCase):
    def test_orders_topics_by_first_item_and_keeps_a_pages_items_together(self) -> None:
        topic_list = [Topic("Releases", ["r1", "r2"], "Release notes"), Topic(OTHER_TOPIC, ["o1"], "Other notes"),
                      Topic("Monitoring", ["m1"], "Monitoring notes")]
        items = [("o1", "a"), ("m1", "b"), ("r1", "c"), ("unknown", "d"), ("r2", "e"), ("m1", "f"), ("r1", "g")]

        arranged = arrange(items, lambda item: item[0], topic_list)

        self.assertEqual(
            [(topic.title, [label for _, label in members]) for topic, members in arranged],
            [("Monitoring", ["b", "f"]), ("Releases", ["c", "g", "e"]), (OTHER_TOPIC, ["a", "d"])],
        )


class GetTopicsTests(IsolatedAsyncioTestCase):
    async def test_concurrent_requests_share_one_copilot_call_and_the_result_is_cached(self) -> None:
        pages = _pages("Release", "Deploy", "Alerts")
        release_group = _group("Ada", pages[0].path, pages[0].path, "c1")
        pages[0].groups.append(release_group)
        pages[0].subjects = ["Updated page '/Release'."]
        pages[0].commits.add("c1")
        calls = []

        async def fake_ask(prompt: str, **kwargs) -> str:
            calls.append(prompt)
            await asyncio.sleep(0.01)
            return '{"topics": [{"title": "Releases", "summary": "Release jobs now require approval.", "pages": [1, 2]}, {"title": "Monitoring", "pages": [3]}]}'

        with tempfile.TemporaryDirectory() as temp_dir, \
                patch.object(topics, "CACHE_PATH", Path(temp_dir) / "topic_cache.json"), \
                patch.object(topics, "ask_copilot", fake_ask), \
                patch.object(topics, "sample_page_changes", return_value={pages[0].path: "Added: Require approval"}) as sample:
            repo = Path(temp_dir)
            first, second = await asyncio.gather(get_topics(pages, "model", repo), get_topics(pages, "model", repo))
            third = await get_topics(pages, "model", repo)
            sample.assert_called_once_with(repo, [release_group])
            pages[0].commits.add("c2")
            self.assertIsNone(topics.get_cached_topics(pages, "model"))

        expected = [Topic("Releases", ["Wiki/Release.md", "Wiki/Deploy.md"], "Release jobs now require approval."),
                    Topic("Monitoring", ["Wiki/Alerts.md"], "Pages changed: Alerts")]
        self.assertEqual(len(calls), 1)
        self.assertIn("Added: Require approval", calls[0])
        self.assertEqual((first, second, third), (expected, expected, expected))

    async def test_unavailable_ai_still_renders_an_escaped_overview_in_the_group_header(self) -> None:
        groups = [_group("Ada", f"Wiki/Release/Gate{i}.md", f"Wiki/Release/Gate{i}.md", f"c{i}")
                  for i in range(topics.MIN_PAGES)]
        for group in groups:
            group.subjects = ["Require approval for <production>"]
        config = SimpleNamespace(last_run=groups[0].newest_date, enable_copilot=True, repo_path=Path("."),
                                 copilot_topic_model="demo", sort_order="newest_first")
        request = Request({"type": "http", "method": "GET", "path": "/topics", "headers": []})
        with patch.object(site, "load_config", return_value=config), \
                patch.object(site, "_groups_and_prefix", return_value=(groups, "Wiki/")), \
                patch.object(site, "get_topics", side_effect=RuntimeError("AI unavailable")), \
                self.assertLogs(site.logger, "WARNING"):
            result = await site.topic_sections(request)

        markup = result.body.decode()
        header = markup.split("<summary", 1)[1].split("</summary>", 1)[0]
        self.assertIn("Require approval for &lt;production&gt;", header)
        self.assertEqual(markup.count("data-card-slot="), len(groups))
