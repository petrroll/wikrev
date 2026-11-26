from datetime import datetime, timezone
from unittest import TestCase

from wikrev.app import (
    _build_wiki_page_url,
    _commit_lines,
    _render_inline_diff,
    _render_markdown,
    _renamed_from,
    _summary_html,
    _summary_key,
)
from wikrev.git_changes import ChangeGroup


def _group(commits: list[str], subjects: list[str], file_path: str = "Wiki/Page.md", base_path: str = "") -> ChangeGroup:
    date = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return ChangeGroup(
        group_id=f"{file_path}|{commits[0]}",
        file_path=file_path,
        author="Ada",
        newest_commit=commits[0],
        oldest_commit=commits[-1],
        newest_date=date,
        oldest_date=date,
        subjects=subjects,
        commits=commits,
        base_path=base_path or file_path,
        page_path=file_path,
    )


class CardHelperTests(TestCase):
    def test_repeated_commit_messages_are_shown_once_with_a_count(self) -> None:
        group = _group(["c4", "c3", "c2", "c1"], ["Update", "Fix typo", "Update", "Update"])

        self.assertEqual(_commit_lines(group), [
            {"commit": "c4", "subject": "Update", "count": 3},
            {"commit": "c3", "subject": "Fix typo", "count": 1},
        ])

    def test_summary_key_covers_the_model_and_review_window_and_skips_old_prose(self) -> None:
        single = _group(["c2"], ["Edit"])
        longer = _group(["c2", "c1"], ["Edit", "Edit"])

        self.assertNotEqual(_summary_key(single, "model-a"), "Wiki/Page.md|c2|c2")
        self.assertNotEqual(_summary_key(longer, "model-a"), "net-v2:Wiki/Page.md|c2|c1")
        self.assertNotEqual(_summary_key(single, "model-a"), _summary_key(longer, "model-a"))
        self.assertNotEqual(_summary_key(longer, "model-a"), _summary_key(longer, "model-b"))

    def test_summary_renders_emphasis_but_escapes_markup_inside_and_outside_it(self) -> None:
        self.assertEqual(
            _summary_html("Use **A & B** instead of **<old>**. Keep <new> and unmatched ** literal."),
            "Use <strong>A &amp; B</strong> instead of <strong>&lt;old&gt;</strong>. "
            "Keep &lt;new&gt; and unmatched ** literal.",
        )

    def test_renamed_from_shows_the_old_file_name_or_the_old_wiki_path(self) -> None:
        def renamed_from(base_path: str) -> str | None:
            return _renamed_from(_group(["c1"], ["Edit"], "Wiki/SOPs/New-name.md", base_path), "Wiki/")

        self.assertIsNone(renamed_from(""))
        self.assertEqual(renamed_from("Wiki/SOPs/Old%2Dname.md"), "Old-name.md")
        self.assertEqual(renamed_from("Wiki/Drafts/Old-name.md"), "Drafts/Old name")


class MarkdownRenderingTests(TestCase):
    def test_renders_fenced_mermaid_block(self) -> None:
        rendered = _render_markdown("```mermaid\nflowchart LR\nA --> B\n```")

        self.assertIn('<code class="language-mermaid">', rendered)
        self.assertIn("flowchart LR", rendered)

    def test_renders_azure_devops_mermaid_block(self) -> None:
        rendered = _render_markdown(":::mermaid\nsequenceDiagram\nA->>B: Hello\n:::")

        self.assertIn('<code class="language-mermaid">', rendered)
        self.assertIn("sequenceDiagram", rendered)
        self.assertNotIn(":::mermaid", rendered)


class WikiPageUrlTests(TestCase):
    def test_adds_page_path_to_azure_wiki_url(self) -> None:
        url = _build_wiki_page_url(
            "https://dev.azure.com/example/docs/_wiki/wikis/Team"
            "?wikiVersion=GBmain",
            "Team/Getting%2DStarted/Overview.md",
            "Team/",
        )

        self.assertEqual(
            url,
            "https://dev.azure.com/example/docs/_wiki/wikis/Team"
            "?wikiVersion=GBmain&pagePath=%2FGetting-Started%2FOverview",
        )

    def test_supports_configured_path_placeholder(self) -> None:
        url = _build_wiki_page_url(
            "https://wiki.example/pages{path}",
            "Guides/First Page.md",
            "",
        )

        self.assertEqual(url, "https://wiki.example/pages/Guides/First%20Page")


class RichDiffTests(TestCase):
    def render(self, base: str, head: str) -> str:
        return _render_inline_diff(base, head)

    def test_added_list_item_is_its_own_block_and_keeps_numbering(self) -> None:
        rendered = self.render("1. one\n2. two\n", "1. one\n2. two\n3. three\n")

        self.assertIn('rd-added rd-bar-added', rendered)
        self.assertIn('<ol start="3">', rendered)
        self.assertEqual(rendered.count("rd-bar-"), 1)

    def test_renumbered_ordered_list_is_not_a_change(self) -> None:
        rendered = self.render("1. a\n2. b\n", "1. a\n1. b\n")

        self.assertNotIn("rd-bar-", rendered)

    def test_edited_paragraph_gets_inline_word_diff(self) -> None:
        rendered = self.render("Read it before starting.\n", "Read it before you start.\n")

        self.assertIn("rd-bar-changed", rendered)
        self.assertIn("<del>starting</del>", rendered)
        self.assertIn("<ins>you start</ins>", rendered)

    def test_pure_insertion_in_paragraph_uses_added_bar(self) -> None:
        rendered = self.render("Request a certificate.\n", "Request a certificate from PKI.\n")

        self.assertIn("rd-modified rd-bar-added", rendered)

    def test_far_unchanged_blocks_are_collapsible(self) -> None:
        base = "\n\n".join(f"Paragraph {i}." for i in range(6))
        head = base.replace("Paragraph 5.", "Paragraph five.")
        rendered = self.render(base, head)

        self.assertIn('class="rd-gap"', rendered)
        self.assertIn("unchanged blocks", rendered)
        self.assertEqual(rendered.count("rd-far"), 4)
        self.assertIn("Paragraph 0.", rendered)  # still present for the whole-document view

    def test_fenced_code_with_blank_lines_stays_one_block(self) -> None:
        code = "```\nline1\n\nline2\n```"
        rendered = self.render("Intro\n", f"Intro\n\n{code}\n")

        self.assertEqual(rendered.count("rd-added"), 1)
        self.assertIn("line1\n\nline2", rendered)

    def test_modified_table_marks_rows_not_block(self) -> None:
        table = "| A | B |\n|---|---|\n| x | 1 |\n"
        rendered = self.render(table, table + "| y | 2 |\n")

        self.assertIn('<tr class="rd-row-added">', rendered)
        self.assertNotIn("rd-bar-added", rendered)

    def test_cleared_cell_is_a_removal_unless_the_group_restored_its_starting_text(self) -> None:
        assigned = "| Slot | Owner |\n|---|---|\n| dev | Ada |\n"
        cleared = assigned.replace("Ada", "")
        self.assertIn("<del>Ada</del>", self.render(assigned, cleared))
        self.assertIn("No net content change", self.render(cleared, cleared))

    def test_blank_lines_inside_an_html_table_do_not_split_changed_cells_from_the_table(self) -> None:
        base = ("# Identifiers\n\n<table>\n<tr><td>Session\n\n<td>Valid while connected.\n\n"
                "Expires after 24 hours.\n\n<tr><td>Other\n</table>\n\nOutside the table.")
        rendered = self.render(base, base.replace("24 hours", "48 hours"))

        table = rendered.split('<div class="rd-block rd-modified-table">', 1)[1].split("</div>", 1)[0]
        self.assertIn("<table>", table)
        self.assertIn("<del>24</del><ins>48</ins> hours", table)
        self.assertIn("</table>", table)
        self.assertNotIn("Outside the table", table)

    def test_nested_table_and_commented_end_tag_do_not_end_the_outer_block(self) -> None:
        base = ("<TABLE class='wiki'><tr><td><table><tr><td>A</table>\n"
                "<!-- </table> -->\n\n<tr><td>Before\n</TABLE>")
        rendered = self.render(base, base.replace("Before", "After"))

        self.assertEqual(rendered.count('class="rd-block '), 1)
        self.assertIn("<ins>After</ins>", rendered)
