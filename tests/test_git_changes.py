import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase

from wikrev.git_changes import (
    ChangeEntry,
    CommitInfo,
    _COMMIT_MARKER,
    _extract_file_diff,
    _parse_log,
    _split_commit_patches,
    _should_exclude,
    build_change_entries,
    get_change_details,
    group_consecutive,
    sample_page_changes,
)


def _commit(*files: str) -> CommitInfo:
    return CommitInfo(
        commit="a" * 40,
        author="Ada",
        author_email="ada@example.com",
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        subject="Update docs",
        files=list(files),
    )


class BuildChangeEntriesTests(TestCase):
    def test_ignores_files_outside_repo_prefix(self) -> None:
        commits = [_commit("Wiki/Page.md", "Service/Readme.md", "Other/Notes.md")]

        entries = build_change_entries(commits, [], "Wiki/")

        self.assertEqual([e.file_path for e in entries], ["Wiki/Page.md"])

    def test_keeps_everything_when_repo_is_git_root(self) -> None:
        commits = [_commit("Wiki/Page.md", "Other/Notes.md")]

        entries = build_change_entries(commits, [], "")

        self.assertEqual(
            [e.file_path for e in entries], ["Wiki/Page.md", "Other/Notes.md"]
        )

    def test_ignores_non_markdown_files(self) -> None:
        commits = [_commit("Wiki/Page.md", "Wiki/diagram.png", "Wiki/build.yaml")]

        entries = build_change_entries(commits, [], "Wiki/")

        self.assertEqual([e.file_path for e in entries], ["Wiki/Page.md"])

    def test_applies_path_filters_relative_to_repo_prefix(self) -> None:
        commits = [
            _commit(
                "Wiki/Release-Notes/2026-01.md",
                "Wiki/Release-Notes/Template.md",
                "Wiki/Guide.md",
            )
        ]

        entries = build_change_entries(
            commits, ["Release-Notes", "!Release-Notes/Template.md"], "Wiki/"
        )

        self.assertEqual(
            [e.file_path for e in entries],
            ["Wiki/Release-Notes/Template.md", "Wiki/Guide.md"],
        )


class ShouldExcludeTests(TestCase):
    def test_negation_overrides_folder_exclusion(self) -> None:
        filters = ["Release-Notes", "!Release-Notes/Template.md"]

        self.assertTrue(_should_exclude("Wiki/Release-Notes/2026-01.md", filters, "Wiki/"))
        self.assertFalse(_should_exclude("Wiki/Release-Notes/Template.md", filters, "Wiki/"))


class ExtractFileDiffTests(TestCase):
    DIFF = (
        "diff --git a/Wiki/A/Page.md b/Wiki/A/Page.md\n"
        "--- a/Wiki/A/Page.md\n"
        "+++ b/Wiki/A/Page.md\n"
        "@@ -1 +1 @@\n"
        "-old a\n"
        "+new a\n"
        "diff --git a/Page.md b/Page.md\n"
        "--- a/Page.md\n"
        "+++ b/Page.md\n"
        "@@ -1 +1 @@\n"
        "-old root\n"
        "+new root\n"
    )

    def test_does_not_capture_a_path_that_is_a_suffix_of_another(self) -> None:
        extracted = _extract_file_diff(self.DIFF, "Page.md")

        self.assertIn("-old root", extracted)
        self.assertNotIn("-old a", extracted)

    def test_extracts_nested_path(self) -> None:
        extracted = _extract_file_diff(self.DIFF, "Wiki/A/Page.md")

        self.assertIn("-old a", extracted)
        self.assertNotIn("-old root", extracted)

    def test_returns_empty_for_unknown_path(self) -> None:
        self.assertEqual(_extract_file_diff(self.DIFF, "Wiki/Missing.md"), "")


class SplitCommitPatchesTests(TestCase):
    def test_splits_by_commit_and_merges_repeated_merge_headers(self) -> None:
        output = (
            f"{_COMMIT_MARKER}aaa\n"
            "diff --git a/x.md b/x.md\n+one\n"
            f"{_COMMIT_MARKER}bbb\n"
            "diff --git a/x.md b/x.md\n+two\n"
            f"{_COMMIT_MARKER}bbb\n"
            "diff --git a/x.md b/x.md\n+three\n"
        )

        patches = _split_commit_patches(output)

        self.assertEqual(patches["aaa"], "diff --git a/x.md b/x.md\n+one\n")
        self.assertEqual(
            patches["bbb"],
            "diff --git a/x.md b/x.md\n+two\ndiff --git a/x.md b/x.md\n+three\n",
        )


class ParseLogTests(TestCase):
    def test_reads_new_paths_and_renames_from_name_status(self) -> None:
        output = (
            "==COMMIT==\n"
            f"{'b' * 40}\nAda\nada@example.com\n2026-01-02T10:00:00+00:00\nReorganize\n"
            "\n"
            "R087\tWiki/Old.md\tWiki/New.md\n"
            "M\tWiki/Other.md\n"
            "C100\tWiki/A.md\tWiki/Copy.md\n"
            "D\tWiki/Gone.md\n"
        )

        [commit] = _parse_log(output)

        self.assertEqual(commit.files, ["Wiki/New.md", "Wiki/Other.md", "Wiki/Copy.md", "Wiki/Gone.md"])
        self.assertEqual(commit.renames, {"Wiki/New.md": "Wiki/Old.md"})


_START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _entry(number: int, author: str, path: str, renamed_from: str | None = None) -> ChangeEntry:
    return ChangeEntry(
        commit=f"c{number}",
        author=author,
        date=_START + timedelta(hours=number),
        subject=f"Edit {number}",
        file_path=path,
        renamed_from=renamed_from,
    )


def _commit_wiki_edit(repo: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.com",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "Wiki edit"],
                   cwd=repo, check=True, capture_output=True)


class GroupDiffTests(TestCase):
    def test_reverted_cell_edit_is_only_shown_in_the_individual_patches(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            page = repo / "Slots.md"
            for owner in ("", "Ada", ""):
                page.write_text(f"| Slot | Owner |\n|---|---|\n| dev | {owner} |\n", encoding="utf-8")
                _commit_wiki_edit(repo)
            last, first = (_entry(n, "Ada", page.name) for n in (2, 1))
            last.commit, first.commit = subprocess.check_output(
                ["git", "log", "-2", "--format=%H"], cwd=repo, text=True
            ).splitlines()
            [detail] = get_change_details(repo, group_consecutive([last, first]))
            self.assertEqual(detail.diff_text, "")
            self.assertEqual(detail.base_content, detail.head_content)
            self.assertIn("-| dev | Ada |", detail.split_diff_text)
            self.assertIn("+| dev | Ada |", detail.split_diff_text)


class PageExcerptTests(TestCase):
    def test_only_changed_lines_are_sampled_including_renames_and_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            repo = Path(temp_dir)

            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "Old.md").write_text("Keep this line\nDeploy by hand\n", encoding="utf-8")
            (repo / "Gone.md").write_text("Use the old checklist\n", encoding="utf-8")
            (repo / "Large.md").write_bytes(b"X" * (512 * 1024 + 1))
            _commit_wiki_edit(repo)
            (repo / "Old.md").write_text("Keep this line\nTemporary policy\n", encoding="utf-8")
            _commit_wiki_edit(repo)
            (repo / "Old.md").rename(repo / "New.md")
            (repo / "New.md").write_text("Require approval\nKeep this line\n", encoding="utf-8")
            (repo / "Gone.md").unlink()
            (repo / "Large.md").write_text("Smaller now", encoding="utf-8")
            _commit_wiki_edit(repo)

            newest = [_entry(2, "Ada", "New.md", "Old.md"), _entry(2, "Ada", "Gone.md"),
                      _entry(2, "Ada", "Large.md")]
            for entry in newest:
                entry.commit = "HEAD"
            older = _entry(1, "Bob", "Old.md")
            older.commit = "HEAD^"
            samples = sample_page_changes(repo, group_consecutive([*newest, older]))
            self.assertEqual(samples, {"New.md": "Removed: Deploy by hand | Added: Require approval",
                                       "Gone.md": "Removed: Use the old checklist"})


class GroupConsecutiveTests(TestCase):
    """Entries are listed newest first, like `git log`."""

    def test_merges_an_authors_edits_across_the_whole_window(self) -> None:
        groups = group_consecutive([
            _entry(3, "Ada", "Wiki/Page.md"),
            _entry(2, "Bob", "Wiki/Page.md"),
            _entry(1, "Ada", "Wiki/Page.md"),
        ])

        self.assertEqual([(g.author, g.commits) for g in groups], [("Ada", ["c3", "c1"]), ("Bob", ["c2"])])
        self.assertEqual(groups[0].group_id, "Wiki/Page.md|c3")

    def test_follows_a_chain_of_renames(self) -> None:
        groups = group_consecutive([
            _entry(4, "Ada", "Wiki/C.md"),
            _entry(3, "Ada", "Wiki/C.md", renamed_from="Wiki/B.md"),
            _entry(2, "Ada", "Wiki/B.md", renamed_from="Wiki/A.md"),
            _entry(1, "Ada", "Wiki/A.md"),
        ])

        [group] = groups
        self.assertEqual(group.commits, ["c4", "c3", "c2", "c1"])
        self.assertEqual(group.commit_paths, ["Wiki/C.md", "Wiki/C.md", "Wiki/B.md", "Wiki/A.md"])
        self.assertEqual((group.file_path, group.base_path, group.page_path), ("Wiki/C.md", "Wiki/A.md", "Wiki/C.md"))
        self.assertEqual(group.paths, ("Wiki/A.md", "Wiki/B.md", "Wiki/C.md"))

    def test_new_page_reusing_an_old_name_stays_separate(self) -> None:
        groups = group_consecutive([
            _entry(3, "Ada", "Wiki/Old.md"),
            _entry(2, "Ada", "Wiki/New.md", renamed_from="Wiki/Old.md"),
            _entry(1, "Ada", "Wiki/Old.md"),
        ])

        self.assertEqual([(g.file_path, g.commits) for g in groups], [
            ("Wiki/Old.md", ["c3"]),
            ("Wiki/New.md", ["c2", "c1"]),
        ])
        self.assertEqual(groups[0].base_path, "Wiki/Old.md")

    def test_other_authors_edits_before_a_rename_share_the_new_page_name(self) -> None:
        groups = group_consecutive([
            _entry(2, "Ada", "Wiki/New.md", renamed_from="Wiki/Old.md"),
            _entry(1, "Bob", "Wiki/Old.md"),
        ])

        self.assertEqual([(g.author, g.file_path, g.page_path) for g in groups], [
            ("Ada", "Wiki/New.md", "Wiki/New.md"),
            ("Bob", "Wiki/Old.md", "Wiki/New.md"),
        ])
