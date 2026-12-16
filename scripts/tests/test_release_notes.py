"""Hand-literal tests for scripts/release_notes.py.

Every expected note below is written out, not recomputed with the same
helpers the script uses: a test that re-derives its expectation would agree
with a wrong renderer. The git walk is pinned against a throwaway repository
so the ``since..to`` range and the ``merge^2 --not merge^1`` PR annotation are
executed, not mocked.

Run from the repo root::

    python -m unittest discover -s scripts -p "test_*.py"
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import release_notes as rn

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
MERGE_SHA = "d" * 40


def entry(
    title: str,
    level: str,
    category: str | None,
    number: int | None = 1,
    *,
    sha: str | None = None,
    breaking: bool = False,
    declared: bool = True,
) -> rn.Entry:
    return rn.Entry(
        title=title,
        level=level,
        category=category,
        number=number,
        sha=sha,
        breaking=breaking,
        declared=declared,
    )


def commit(
    sha: str,
    subject: str,
    body: str = "",
    pr: int | None = None,
    *,
    merge: bool = False,
    own_change: bool = False,
) -> rn.Commit:
    return rn.Commit(
        sha=sha,
        subject=subject,
        body=body,
        pr=pr,
        merge=merge,
        own_change=own_change,
    )


def pull_request(
    number: int, title: str, body: str = "", merge_commit: str | None = None
) -> rn.PullRequest:
    return rn.PullRequest(
        number=number, title=title, body=body, merge_commit=merge_commit
    )


class ConventionalParseTests(unittest.TestCase):
    def test_type_scope_and_description(self):
        parsed = rn.parse_conventional("feat(api): add widget")
        self.assertEqual(parsed, rn.Conventional("feat", "api", "add widget", False))

    def test_bang_marks_breaking(self):
        parsed = rn.parse_conventional("fix!: drop the v0 endpoint")
        self.assertTrue(parsed.breaking)

    def test_breaking_change_in_body(self):
        parsed = rn.parse_conventional("feat: new thing", "BREAKING CHANGE: gone")
        self.assertTrue(parsed.breaking)

    def test_non_conventional_subject_is_none(self):
        self.assertIsNone(rn.parse_conventional("Serve gunicorn with workers (#64)"))


class ReleaseLevelTests(unittest.TestCase):
    def test_declared_level(self):
        self.assertEqual(rn.parse_release_level("Release-Level: patch"), "patch")

    def test_crlf_body_is_accepted(self):
        body = "Summary\r\n\r\nRelease-Level: minor\r\n\r\nMore text\r\n"
        self.assertEqual(rn.parse_release_level(body), "minor")

    def test_lone_cr_is_accepted(self):
        self.assertEqual(rn.parse_release_level("Release-Level: patch\r"), "patch")

    def test_crlf_commented_example_is_ignored(self):
        body = "<!--\r\nRelease-Level: major\r\n-->\r\nRelease-Level: patch\r\n"
        self.assertEqual(rn.parse_release_level(body), "patch")

    def test_conflicting_lines_are_rejected(self):
        body = "Release-Level: patch\nRelease-Level: minor\n"
        self.assertIsNone(rn.parse_release_level(body))

    def test_invalid_value_is_rejected(self):
        self.assertIsNone(rn.parse_release_level("Release-Level: huge"))

    def test_empty_value_is_rejected(self):
        self.assertIsNone(rn.parse_release_level("Release-Level:\n"))

    def test_missing_line_is_none(self):
        self.assertIsNone(rn.parse_release_level("No footer here"))


class LevelInferenceTests(unittest.TestCase):
    def test_feat_is_minor(self):
        self.assertEqual(rn.infer_level(rn.parse_conventional("feat: x")), "minor")

    def test_fix_is_patch(self):
        self.assertEqual(rn.infer_level(rn.parse_conventional("fix: x")), "patch")

    def test_docs_is_none(self):
        self.assertEqual(rn.infer_level(rn.parse_conventional("docs: x")), "none")

    def test_breaking_is_major(self):
        self.assertEqual(rn.infer_level(None, breaking=True), "major")

    def test_non_conventional_is_none(self):
        self.assertEqual(rn.infer_level(None), "none")


class CollectEntriesTests(unittest.TestCase):
    def test_dedupe_by_pr_keeps_highest_level(self):
        entries = rn.collect_entries(
            [
                commit(SHA_A, "fix: one", pr=5),
                commit(SHA_B, "feat: two", pr=5),
            ]
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].number, 5)
        self.assertEqual(entries[0].level, "minor")
        self.assertEqual(entries[0].category, "Added")

    def test_pr_metadata_wins_title_and_declared_level(self):
        entries = rn.collect_entries(
            [commit(SHA_A, "fix: one", pr=5)],
            [pull_request(5, "feat(api): big", "Release-Level: minor")],
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "feat(api): big")
        self.assertEqual(entries[0].level, "minor")
        self.assertTrue(entries[0].declared)

    def test_metadata_only_pr_inside_range_is_added(self):
        entries = rn.collect_entries(
            [],
            [pull_request(7, "feat: x", "Release-Level: minor", MERGE_SHA)],
            (MERGE_SHA,),
        )
        self.assertEqual([e.number for e in entries], [7])

    def test_metadata_only_pr_outside_range_is_skipped(self):
        entries = rn.collect_entries(
            [],
            [pull_request(7, "feat: x", "Release-Level: minor", MERGE_SHA)],
            (SHA_C,),
        )
        self.assertEqual(entries, [])

    def test_open_pr_without_a_merge_sha_is_skipped(self):
        # `gh pr list` defaults to OPEN pull requests: no merge commit means
        # no proof it is in the release, so it must not appear in the notes.
        entries = rn.collect_entries(
            [], [pull_request(99, "feat: unmerged", "Release-Level: minor")]
        )
        self.assertEqual(entries, [])

    def test_squash_merge_matches_metadata_by_commit_sha(self):
        # The squash commit's subject was edited after the merge, so it has
        # no `(#N)`; the PR's mergeCommit.oid is that commit's SHA.
        entries = rn.collect_entries(
            [commit(SHA_A, "edited squash subject")],
            [pull_request(42, "feat: real title", "Release-Level: minor", SHA_A)],
            (SHA_A,),
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].number, 42)
        self.assertEqual(entries[0].title, "feat: real title")
        self.assertEqual(entries[0].level, "minor")

    def test_unassociated_commit_is_keyed_by_sha(self):
        entries = rn.collect_entries([commit(SHA_A, "fix: direct")])
        self.assertEqual(entries[0].number, None)
        self.assertEqual(entries[0].sha, SHA_A)

    def test_pr_suffix_is_read_when_not_annotated(self):
        entries = rn.collect_entries([commit(SHA_A, "fix: x (#9)")])
        self.assertEqual(entries[0].number, 9)

    def test_crlf_pr_body_declares_level(self):
        entries = rn.collect_entries(
            [commit(SHA_A, "fix: one", pr=5)],
            [pull_request(5, "fix: one", "Summary\r\n\r\nRelease-Level: patch\r\n")],
        )
        self.assertEqual(entries[0].level, "patch")
        self.assertTrue(entries[0].declared)

    def test_breaking_commit_goes_to_changed(self):
        entries = rn.collect_entries([commit(SHA_A, "feat!: drop it")])
        self.assertEqual(entries[0].level, "major")
        self.assertEqual(entries[0].category, "Changed")
        self.assertTrue(entries[0].breaking)

    def test_order_is_deterministic(self):
        entries = rn.collect_entries(
            [commit(SHA_B, "fix: b (#2)"), commit(SHA_A, "fix: a (#1)")]
        )
        self.assertEqual([e.number for e in entries], [1, 2])

    def test_promoted_squash_commit_renders_once_as_its_original_pr(self):
        # PR303-devin: S is PR 42's squash merge, later brought into main by
        # merge PR 100. The merge annotation must not relabel S as 100, and
        # the metadata pass must not add 42 a second time for the same SHA.
        entries = rn.collect_entries(
            [commit(SHA_A, "fix: checkout", pr=100)],
            [
                pull_request(
                    42, "fix: checkout done right", "Release-Level: patch", SHA_A
                ),
                pull_request(
                    100, "Promotion release train", "Release-Level: minor", MERGE_SHA
                ),
            ],
            (SHA_A, MERGE_SHA),
        )
        self.assertEqual(
            [(e.number, e.title) for e in entries],
            [(42, "fix: checkout done right")],
        )
        # Both renderers share the entries, so both tell the same story.
        for rendered in (
            rn.render_changelog("1.1.0", "2026-12-15", entries),
            rn.render_release_body("1.1.0", entries),
        ):
            self.assertIn("(#42)", rendered)
            self.assertNotIn("(#100)", rendered)

    def test_promoted_squash_keeps_the_promoting_prs_own_change(self):
        # PR303-devin: PR 100 promoted 42's S but also carries its own T;
        # deduping by SHA must not swallow 100 entirely.
        entries = rn.collect_entries(
            [
                commit(SHA_A, "fix: promoted", pr=100),
                commit(SHA_B, "feat: own work", pr=100),
            ],
            [
                pull_request(
                    42, "fix: promoted done right", "Release-Level: patch", SHA_A
                ),
                pull_request(
                    100, "feat: promotion train", "Release-Level: minor", MERGE_SHA
                ),
            ],
            (SHA_A, SHA_B, MERGE_SHA),
        )
        self.assertEqual([e.number for e in entries], [42, 100])

    def test_same_pr_reopened_and_remerged_renders_once(self):
        # PR303-devin: two merges of one PR collapse on the PR number, and
        # the declared metadata still supplies the level and title.
        entries = rn.collect_entries(
            [
                commit(SHA_A, "fix: first merge", pr=5),
                commit(SHA_B, "feat: re-merged", pr=5),
            ],
            [
                pull_request(
                    5, "feat: re-merged title", "Release-Level: major", MERGE_SHA
                )
            ],
            (SHA_A, SHA_B, MERGE_SHA),
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].number, 5)
        self.assertEqual(entries[0].title, "feat: re-merged title")
        self.assertEqual(entries[0].level, "major")

    def test_undeclared_metadata_does_not_rank_a_merge_below_its_content(self):
        # PR303-r2 P3: a record with no Release-Level and a non-conventional
        # title infers `none`, but the merge it describes promoted a minor
        # change - the record must not demote it below what it carries, the
        # same lower bound the marker-only branch applies.
        entries = rn.collect_entries(
            [
                commit(SHA_A, "fix: promoted", pr=100),
                commit(
                    MERGE_SHA,
                    "Merge pull request #100 from owner/feat",
                    "Promote checkout fixes",
                    pr=100,
                    merge=True,
                    own_change=True,
                ),
            ],
            [
                pull_request(42, "fix: promoted", "Release-Level: minor", SHA_A),
                pull_request(100, "Promote checkout fixes", ""),
            ],
        )
        self.assertEqual(
            [(e.number, e.level, e.declared) for e in entries],
            [(42, "minor", True), (100, "minor", False)],
        )


class ChangelogRenderTests(unittest.TestCase):
    def test_grouping(self):
        rendered = rn.render_changelog(
            "1.2.0",
            "2026-12-15",
            [
                entry("feat(api): add widget", "minor", "Added", 12),
                entry("fix(api): repair widget", "patch", "Fixed", 7),
                entry("refactor(core): split widget", "patch", "Changed", 20),
            ],
        )
        self.assertEqual(
            rendered,
            "## [1.2.0] - 2026-12-15\n"
            "\n"
            "<!-- Write the release summary here. -->\n"
            "\n"
            "### Added\n"
            "\n"
            "- feat(api): add widget (#12)\n"
            "\n"
            "### Changed\n"
            "\n"
            "- refactor(core): split widget (#20)\n"
            "\n"
            "### Fixed\n"
            "\n"
            "- fix(api): repair widget (#7)\n",
        )

    def test_ordering_by_pr_number_inside_a_group(self):
        rendered = rn.render_changelog(
            "1.0.0",
            "2026-01-01",
            [
                entry("feat: nine", "minor", "Added", 9),
                entry("feat: three", "minor", "Added", 3),
            ],
            summary="Short.",
        )
        self.assertLess(rendered.index("(#3)"), rendered.index("(#9)"))

    def test_major_orders_before_patch(self):
        rendered = rn.render_changelog(
            "1.0.0",
            "2026-01-01",
            [
                entry("refactor: small", "patch", "Changed", 20),
                entry("feat!: big", "major", "Changed", 30, breaking=True),
            ],
            summary="Short.",
        )
        self.assertLess(rendered.index("feat!:"), rendered.index("refactor:"))

    def test_markdown_is_escaped(self):
        rendered = rn.render_changelog(
            "1.0.0",
            "2026-01-01",
            [entry("fix: handle *star* [brackets] `code` <tag>", "patch", "Fixed", 1)],
            summary="Short.",
        )
        self.assertIn(
            "- fix: handle \\*star\\* \\[brackets\\] \\`code\\` \\<tag\\> (#1)",
            rendered,
        )

    def test_empty_section(self):
        self.assertEqual(
            rn.render_changelog("1.0.0", "2026-01-01", []),
            "## [1.0.0] - 2026-01-01\n"
            "\n"
            "<!-- Write the release summary here. -->\n"
            "\n"
            "_No notable changes._\n",
        )

    def test_breaking_is_prefixed(self):
        rendered = rn.render_changelog(
            "1.0.0",
            "2026-01-01",
            [entry("feat!: drop v0", "major", "Changed", 4, breaking=True)],
            summary="Short.",
        )
        self.assertIn("- **BREAKING:** feat!: drop v0 (#4)", rendered)

    def test_summary_is_used(self):
        rendered = rn.render_changelog(
            "1.0.0",
            "2026-01-01",
            [entry("feat: x", "minor", "Added", 1)],
            summary="First line.\nSecond line.",
        )
        self.assertIn("\nFirst line.\nSecond line.\n", rendered)

    def test_existing_human_summary_is_preserved(self):
        existing = (
            "# Changelog\n"
            "\n"
            "## [1.2.0] - 2026-12-01\n"
            "\n"
            "Human prose here\n"
            "spanning two lines.\n"
            "\n"
            "### Added\n"
            "\n"
            "- old bullet\n"
        )
        summary = rn.summary_from_changelog(existing, "1.2.0")
        self.assertEqual(summary, "Human prose here\nspanning two lines.")
        rendered = rn.render_changelog(
            "1.2.0",
            "2026-12-15",
            [entry("feat: x", "minor", "Added", 1)],
            summary=summary,
        )
        self.assertIn("Human prose here\nspanning two lines.", rendered)

    def test_placeholder_comment_is_not_a_summary(self):
        existing = (
            "## [1.2.0] - 2026-12-01\n"
            "\n"
            "<!-- Write the release summary here. -->\n"
            "\n"
            "### Added\n"
        )
        self.assertIsNone(rn.summary_from_changelog(existing, "1.2.0"))

    def test_unknown_version_has_no_summary(self):
        self.assertIsNone(rn.summary_from_changelog("## [9.9.9]\n\nHi\n", "1.2.0"))

    def test_version_is_anchored_exactly(self):
        # 1.2.3 must not read 1.2.30's section through a prefix match.
        text = "## [1.2.30] - 2026-12-01\n\nSummary for 1.2.30.\n\n### Added\n"
        self.assertIsNone(rn.summary_from_changelog(text, "1.2.3"))

    def test_generated_empty_notice_is_not_a_summary(self):
        text = "## [1.2.3] - 2026-12-01\n\n_No notable changes._\n\n### Added\n"
        self.assertIsNone(rn.summary_from_changelog(text, "1.2.3"))


class ReleaseBodyTests(unittest.TestCase):
    def test_level_groups_in_major_minor_patch_order(self):
        rendered = rn.render_release_body(
            "2.0.0",
            [
                entry("fix: p", "patch", "Fixed", 3),
                entry("feat: m", "minor", "Added", 1),
                entry("feat!: M", "major", "Changed", 2, breaking=True),
            ],
        )
        self.assertEqual(
            rendered,
            "Cartwright v2.0.0\n"
            "\n"
            "<!-- Write the release summary here. -->\n"
            "\n"
            "## Major\n"
            "- **BREAKING:** feat!: M (#2)\n"
            "\n"
            "## Minor\n"
            "- feat: m (#1)\n"
            "\n"
            "## Patch\n"
            "- fix: p (#3)\n",
        )

    def test_none_never_gets_a_group(self):
        rendered = rn.render_release_body(
            "1.0.0", [entry("docs: x", "none", "Changed", 5)]
        )
        self.assertIn("_No notable changes._", rendered)
        self.assertNotIn("## None", rendered)

    def test_empty_body(self):
        self.assertEqual(
            rn.render_release_body("1.0.0", []),
            "Cartwright v1.0.0\n"
            "\n"
            "<!-- Write the release summary here. -->\n"
            "\n"
            "_No notable changes._\n",
        )

    def test_image_tags_and_digest(self):
        rendered = rn.render_release_body(
            "1.2.3",
            [],
            image="ghcr.io/o/r-backend",
            digest="sha256:abc",
        )
        self.assertIn(
            "**Image:** `ghcr.io/o/r-backend:v1.2.3` (also `v1.2`, `latest`)",
            rendered,
        )
        self.assertIn("**Digest:** `sha256:abc`", rendered)

    def test_digest_slot_when_unknown(self):
        rendered = rn.render_release_body("1.2.3", [], image="ghcr.io/o/r-backend")
        self.assertIn("**Digest:** _filled at publish_", rendered)

    def test_prerelease_advertises_no_moving_aliases(self):
        rendered = rn.render_release_body("1.2.3-rc.1", [], image="ghcr.io/o/r-backend")
        self.assertIn("**Image:** `ghcr.io/o/r-backend:v1.2.3-rc.1`", rendered)
        self.assertNotIn("latest", rendered)
        self.assertNotIn("`v1.2`", rendered)

    def test_tag_message_has_no_image_lines(self):
        rendered = rn.render_release_body(
            "1.2.3", [entry("feat: x", "minor", "Added", 1)]
        )
        self.assertNotIn("**Image:**", rendered)
        self.assertNotIn("**Digest:**", rendered)

    def test_pr_title_with_markdown_is_escaped(self):
        rendered = rn.render_release_body(
            "1.0.0",
            [entry("feat: add *bold* and [link](x)", "minor", "Added", 3)],
            summary="Short.",
        )
        self.assertIn("- feat: add \\*bold\\* and \\[link\\](x) (#3)", rendered)

    def test_pr_number_is_appended(self):
        rendered = rn.render_release_body(
            "1.0.0", [entry("fix: x", "patch", "Fixed", 42)], summary="Short."
        )
        self.assertIn("- fix: x (#42)", rendered)


class LoadPrsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "prs.json"

    def test_reads_gh_shape_with_merge_commit_object(self):
        self.path.write_text(
            json.dumps(
                [
                    {
                        "number": 3,
                        "title": "feat: x",
                        "body": "Release-Level: minor",
                        "mergeCommit": {"oid": MERGE_SHA},
                    }
                ]
            ),
            encoding="utf-8",
        )
        prs = rn.load_prs(self.path)
        self.assertEqual(prs[0].merge_commit, MERGE_SHA)
        self.assertEqual(prs[0].number, 3)

    def test_non_array_is_an_error(self):
        self.path.write_text("{}", encoding="utf-8")
        with self.assertRaises(rn.NotesError):
            rn.load_prs(self.path)

    def test_invalid_json_is_an_error(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(rn.NotesError):
            rn.load_prs(self.path)

    def test_non_integer_number_is_a_notes_error(self):
        # PR303-devin: gh exports an int; a string or null must not traceback.
        for number in ("abc", None, 1.5):
            with self.subTest(number=number):
                self.path.write_text(
                    json.dumps([{"number": number, "title": "x"}]), encoding="utf-8"
                )
                with self.assertRaises(rn.NotesError):
                    rn.load_prs(self.path)


class GitIntegrationTests(unittest.TestCase):
    """A throwaway repository pins the range and the merge annotation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    def commit(self, message: str, filename: str) -> None:
        (self.root / filename).write_text(message, encoding="utf-8")
        self.git("add", filename)
        self.git("commit", "-m", message)

    def test_range_starts_at_the_last_tag(self):
        self.commit("feat: one", "one.txt")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
        self.commit("fix: two", "two.txt")
        self.assertEqual(rn.last_tag("HEAD", self.root), "v1.0.0")
        commits, _range_shas = rn.collect_commits("v1.0.0", "HEAD", self.root)
        self.assertEqual([c.subject for c in commits], ["fix: two"])

    def test_merge_commit_annotates_pr_commits(self):
        self.commit("feat: base", "base.txt")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
        self.git("checkout", "-b", "agent/topic")
        self.commit("fix: branch work", "branch.txt")
        self.git("checkout", "main")
        self.git(
            "merge",
            "--no-ff",
            "agent/topic",
            "-m",
            "Merge pull request #42 from boredompeaks/agent/topic",
        )
        commits, range_shas = rn.collect_commits("v1.0.0", "HEAD", self.root)
        # PR303-devin-delta3: merge markers carry the PR too; the change is
        # the non-marker commit.
        self.assertEqual([c.pr for c in commits if not c.merge], [42])
        merge = self.git("rev-parse", "HEAD").strip()
        self.assertIn(merge, range_shas)
        self.assertIn(commits[0].sha, range_shas)

    def test_cli_renders_and_strict_refuses_missing_level(self):
        self.commit("feat: one", "one.txt")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
        self.commit("fix: two", "two.txt")
        args = [
            "changelog",
            "--version",
            "1.1.0",
            "--date",
            "2026-01-01",
            "--repo-root",
            str(self.root),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(rn.main(args), 0)
        self.assertIn("- fix: two", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rn.main([*args, "--strict"]), 1)

    def _conflict_resolution_repo(self, promotion_title: str | None = None) -> Path:
        """A promotion whose only own change is a conflict resolution.

        Returns the full PR export; the promotion (#100) is in it. GitHub
        appends the PR title to a merge commit's message, so ``promotion_title``
        reproduces what the merge body really carries.
        """
        (self.root / "checkout.py").write_text("base\n", encoding="utf-8")
        self.git("add", "checkout.py")
        self.git("commit", "-m", "chore: base")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")

        (self.root / "checkout.py").write_text("retry\n", encoding="utf-8")
        self.git("commit", "-am", "fix: retry checkout (#50)")
        retry = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-b", "integration", "v1.0.0")
        (self.root / "checkout.py").write_text("checkout\n", encoding="utf-8")
        self.git("commit", "-am", "fix: checkout (#42)")
        checkout = self.git("rev-parse", "HEAD").strip()

        # main into integration: the conflict is resolved only in the merge.
        subprocess.run(
            ["git", "merge", "main"], cwd=self.root, capture_output=True, check=False
        )
        (self.root / "checkout.py").write_text("checkout+retry\n", encoding="utf-8")
        self.git("add", "checkout.py")
        self.git("commit", "--no-edit")

        self.git("checkout", "main")
        merge_args = [
            "merge",
            "--no-ff",
            "integration",
            "-m",
            "Merge pull request #100 from boredompeaks/integration",
        ]
        if promotion_title is not None:
            merge_args += ["-m", promotion_title]
        self.git(*merge_args)
        promotion = self.git("rev-parse", "HEAD").strip()
        prs = self.root / "prs.json"
        prs.write_text(
            json.dumps(
                [
                    {
                        "number": 42,
                        "title": "fix: checkout",
                        "body": "Release-Level: patch",
                        "mergeCommit": {"oid": checkout},
                    },
                    {
                        "number": 50,
                        "title": "fix: retry checkout",
                        "body": "Release-Level: patch",
                        "mergeCommit": {"oid": retry},
                    },
                    {
                        "number": 100,
                        "title": "Promotion: checkout now retry-safe",
                        "body": "Release-Level: minor",
                        "mergeCommit": {"oid": promotion},
                    },
                ]
            ),
            encoding="utf-8",
        )
        return prs

    def _notes(self, prs: Path, command: str = "changelog", *extra: str) -> str:
        args = [
            command,
            "--version",
            "1.1.0",
            "--repo-root",
            str(self.root),
            "--prs",
            str(prs),
        ]
        if command == "changelog":
            args += ["--date", "2026-01-01"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(rn.main([*args, *extra]), 0)
        return out.getvalue()

    def test_conflict_resolution_merge_is_rendered_once(self):
        # PR303-devin-delta1: a conflict resolution exists only in the merge
        # commit, so the promotion must keep its note instead of being
        # suppressed as a pure promotion - and it must render only once.
        rendered = self._notes(self._conflict_resolution_repo())
        self.assertEqual(rendered.count("(#100)"), 1)
        self.assertEqual(rendered.count("(#42)"), 1)
        self.assertEqual(rendered.count("(#50)"), 1)
        self.assertEqual(rendered.count("\n- "), 3)

    def test_promotion_resolution_survives_a_subset_export(self):
        # PR303-devin-delta4: an export is an include-list, not an exclusion
        # list. With #100 omitted, the resolution it authored must still get a
        # note (once, under #100) in every renderer, and --strict must refuse
        # its undeclared level instead of silently accepting the omission.
        prs = self._conflict_resolution_repo()
        subset = self.root / "prs-subset.json"
        subset.write_text(
            json.dumps(
                [
                    record
                    for record in json.loads(prs.read_text(encoding="utf-8"))
                    if record["number"] != 100
                ]
            ),
            encoding="utf-8",
        )
        for command, extra in (
            ("changelog", ()),
            ("changelog", ("--include-none",)),
            ("release-body", ()),
        ):
            with self.subTest(command=command, extra=extra):
                rendered = self._notes(subset, command, *extra)
                self.assertEqual(rendered.count("(#100)"), 1)
                self.assertEqual(rendered.count("(#42)"), 1)
                self.assertEqual(rendered.count("(#50)"), 1)
                self.assertEqual(rendered.count("\n- "), 3)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--repo-root",
                        str(self.root),
                        "--prs",
                        str(subset),
                        "--strict",
                    ]
                ),
                1,
            )
        self.assertIn("PR #100", stderr.getvalue())

    def test_omitted_promotion_merge_renders_the_title_in_its_body(self):
        # PR303-r4 P2 (Devin PRRT_kwDOUfM2k87EqsVW): the merge walk kept only
        # the subject, so an omitted promotion fell back to "Merge pull
        # request #100 ..." and its level was just the promoted content's
        # lower bound. The merge body carries the real PR title; reading it
        # restores the title and the level it implies, while --strict still
        # refuses the undeclared level.
        prs = self._conflict_resolution_repo(
            promotion_title="feat: combine checkout and retry"
        )
        subset = self.root / "prs-subset.json"
        subset.write_text(
            json.dumps(
                [
                    record
                    for record in json.loads(prs.read_text(encoding="utf-8"))
                    if record["number"] != 100
                ]
            ),
            encoding="utf-8",
        )
        changelog = self._notes(subset, "changelog")
        self.assertIn("- feat: combine checkout and retry (#100)", changelog)
        self.assertNotIn("Merge pull request #100", changelog)
        body = self._notes(subset, "release-body")
        self.assertIn("## Minor\n- feat: combine checkout and retry (#100)", body)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--repo-root",
                        str(self.root),
                        "--prs",
                        str(subset),
                        "--strict",
                    ]
                ),
                1,
            )
        self.assertIn("PR #100", stderr.getvalue())

    def test_control_characters_in_commit_messages_stay_in_their_record(self):
        # PR303-r5 P3 (Devin PRRT_kwDOUfM2k87Erkv1): a git message may carry
        # any byte except NUL, so U+001E in a body is data, not a record
        # boundary - it used to split the record and crash the field unpack
        # (ValueError) in the merge walk and the non-merge walk alike.
        self.commit("chore: base", "base.txt")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
        self.git("checkout", "-b", "agent/topic")
        self.commit("fix: branch work\n\nunit body \x1e stays", "branch.txt")
        self.git("checkout", "main")
        self.git(
            "merge",
            "--no-ff",
            "agent/topic",
            "-m",
            "Merge pull request #42 from boredompeaks/agent/topic",
            "-m",
            "promotion title \x1e stays",
        )
        commits, _range_shas = rn.collect_commits("v1.0.0", "HEAD", self.root)
        unit = [c for c in commits if not c.merge]
        self.assertEqual([c.subject for c in unit], ["fix: branch work"])
        self.assertIn("unit body \x1e stays", unit[0].body)
        merge = [c for c in commits if c.merge]
        self.assertEqual(len(merge), 1)
        self.assertEqual(merge[0].pr, 42)
        self.assertIn("promotion title \x1e stays", merge[0].body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--date",
                        "2026-01-01",
                        "--repo-root",
                        str(self.root),
                    ]
                ),
                0,
            )
        self.assertIn("- fix: branch work", out.getvalue())

    def test_undeclared_promotion_record_still_renders_and_strict_refuses(self):
        # PR303-r2 P3: the same own-change merge must not vanish from the
        # default changelog just because its export record exists without a
        # Release-Level and its title is not conventional. The record only
        # supplies title/body; the level keeps the promoted content's lower
        # bound, exactly as when the record is absent. --strict refuses the
        # undeclared level in both cases, never silently accepting either.
        prs = self._conflict_resolution_repo()
        records = json.loads(prs.read_text(encoding="utf-8"))
        for record in records:
            if record["number"] == 100:
                record["body"] = ""
        prs.write_text(json.dumps(records), encoding="utf-8")
        for command, extra in (
            ("changelog", ()),
            ("changelog", ("--include-none",)),
            ("release-body", ()),
        ):
            with self.subTest(command=command, extra=extra):
                rendered = self._notes(prs, command, *extra)
                self.assertEqual(rendered.count("(#100)"), 1)
                self.assertEqual(rendered.count("(#42)"), 1)
                self.assertEqual(rendered.count("(#50)"), 1)
                self.assertEqual(rendered.count("\n- "), 3)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--repo-root",
                        str(self.root),
                        "--prs",
                        str(prs),
                        "--strict",
                    ]
                ),
                1,
            )
        self.assertIn("PR #100", stderr.getvalue())

    def test_superseded_nested_resolution_is_not_rendered(self):
        # PR303-devin-delta2: the integration merge resolved a conflict to a
        # line neither parent has, then a later merge resolved it back to
        # main's content. The promotion's net diff is empty, so it is not a
        # change of its own and must not render - the nested resolution was
        # superseded.
        (self.root / "f.txt").write_text("l0\n", encoding="utf-8")
        self.git("add", "f.txt")
        self.git("commit", "-m", "chore: base")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")

        (self.root / "f.txt").write_text("main1\n", encoding="utf-8")
        self.git("commit", "-am", "fix: main one (#50)")
        main_one = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-b", "integration", "v1.0.0")
        (self.root / "f.txt").write_text("int\n", encoding="utf-8")
        self.git("commit", "-am", "fix: int (#42)")
        int_change = self.git("rev-parse", "HEAD").strip()

        def merge_main(resolution: str) -> None:
            subprocess.run(
                ["git", "merge", "main"],
                cwd=self.root,
                capture_output=True,
                check=False,
            )
            (self.root / "f.txt").write_text(resolution, encoding="utf-8")
            self.git("add", "f.txt")
            self.git("commit", "--no-edit")

        merge_main("res\n")
        self.git("checkout", "main")
        (self.root / "f.txt").write_text("main2\n", encoding="utf-8")
        self.git("commit", "-am", "fix: main two (#51)")
        main_two = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "integration")
        merge_main("main2\n")
        self.git("checkout", "main")
        self.git(
            "merge",
            "--no-ff",
            "integration",
            "-m",
            "Merge pull request #100 from boredompeaks/integration",
        )
        promotion = self.git("rev-parse", "HEAD").strip()
        prs = self.root / "prs.json"
        prs.write_text(
            json.dumps(
                [
                    {
                        "number": number,
                        "title": title,
                        "body": "Release-Level: patch",
                        "mergeCommit": {"oid": sha},
                    }
                    for number, title, sha in (
                        (42, "fix: int", int_change),
                        (50, "fix: main one", main_one),
                        (51, "fix: main two", main_two),
                        (100, "Promotion: superseded resolution", promotion),
                    )
                ]
            ),
            encoding="utf-8",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--date",
                        "2026-01-01",
                        "--repo-root",
                        str(self.root),
                        "--prs",
                        str(prs),
                    ]
                ),
                0,
            )
        rendered = out.getvalue()
        self.assertNotIn("(#100)", rendered)
        for number in (42, 50, 51):
            self.assertEqual(rendered.count(f"(#{number})"), 1)
        self.assertEqual(rendered.count("\n- "), 3)

    def test_pre_baseline_resolution_is_not_rendered(self):
        # PR303-devin-delta3: the release baseline tag sits on a resolution
        # merge. A later promotion walks that merge in M^2 --not M^1, but it
        # is outside --since, so it is not this release's change: no #100.
        (self.root / "f.txt").write_text("l0\n", encoding="utf-8")
        self.git("add", "f.txt")
        self.git("commit", "-m", "chore: base")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")

        (self.root / "f.txt").write_text("main1\n", encoding="utf-8")
        self.git("commit", "-am", "fix: main one (#50)")
        main_one = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-b", "integration", "v1.0.0")
        (self.root / "f.txt").write_text("int\n", encoding="utf-8")
        self.git("commit", "-am", "fix: int (#42)")
        int_change = self.git("rev-parse", "HEAD").strip()

        # The resolution merge is the release baseline: everything before it
        # is already released.
        subprocess.run(
            ["git", "merge", "main"], cwd=self.root, capture_output=True, check=False
        )
        (self.root / "f.txt").write_text("res\n", encoding="utf-8")
        self.git("add", "f.txt")
        self.git("commit", "--no-edit")
        self.git("tag", "-a", "v1.1.0-rc.1", "-m", "v1.1.0-rc.1")

        self.git("checkout", "main")
        (self.root / "g.txt").write_text("squash\n", encoding="utf-8")
        self.git("add", "g.txt")
        self.git("commit", "-m", "feat: squash work (#60)")
        squash = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "integration")
        self.git(
            "merge",
            "main",
            "-m",
            "Merge branch 'main' into integration",
        )
        self.git("checkout", "main")
        self.git(
            "merge",
            "--no-ff",
            "integration",
            "-m",
            "Merge pull request #100 from boredompeaks/integration",
        )
        promotion = self.git("rev-parse", "HEAD").strip()
        prs = self.root / "prs.json"
        prs.write_text(
            json.dumps(
                [
                    {
                        "number": number,
                        "title": title,
                        "body": "Release-Level: patch",
                        "mergeCommit": {"oid": sha},
                    }
                    for number, title, sha in (
                        (42, "fix: int", int_change),
                        (50, "fix: main one", main_one),
                        (60, "feat: squash work", squash),
                        (100, "Promotion: baseline", promotion),
                    )
                ]
            ),
            encoding="utf-8",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                rn.main(
                    [
                        "changelog",
                        "--version",
                        "1.1.0",
                        "--date",
                        "2026-01-01",
                        "--since",
                        "v1.1.0-rc.1",
                        "--to",
                        "HEAD",
                        "--repo-root",
                        str(self.root),
                        "--prs",
                        str(prs),
                    ]
                ),
                0,
            )
        rendered = out.getvalue()
        self.assertNotIn("(#100)", rendered)
        self.assertNotIn("(#42)", rendered)
        self.assertNotIn("(#50)", rendered)
        self.assertEqual(rendered.count("(#60)"), 1)
        self.assertEqual(rendered.count("\n- "), 1)

    def test_version_file_is_never_touched(self):
        version_file = self.root / "VERSION"
        version_file.write_text("0.1.0\n", encoding="utf-8")
        self.commit("feat: one", "one.txt")
        self.git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
        self.commit("fix: two", "two.txt")
        with contextlib.redirect_stdout(io.StringIO()):
            rn.main(
                [
                    "release-body",
                    "--version",
                    "1.1.0",
                    "--repo-root",
                    str(self.root),
                ]
            )
        self.assertEqual(version_file.read_text(encoding="utf-8"), "0.1.0\n")

    def test_invalid_version_is_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rn.main(["release-body", "--version", "1.2"]), 2)

    def test_missing_repo_root_is_a_notes_error(self):
        # PR303-devin: a nonexistent --repo-root is bad input, not a traceback.
        missing = self.root / "does-not-exist"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                rn.main(
                    ["changelog", "--version", "1.0.0", "--repo-root", str(missing)]
                ),
                2,
            )
        self.assertIn("release-notes:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
