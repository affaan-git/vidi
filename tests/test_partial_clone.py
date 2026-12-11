from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vidi import config, repository
from vidi.app import VidiApp
from vidi.repository import RepoService
from vidi.screens.fetch_prompt import FetchPromptScreen
from vidi.screens.main import MainScreen
from vidi.screens.shared import FILES_MISSING

from sample_repo import git, load_repo, new_repo, temp_config, write_file


def _partial_clone(parent: str) -> str:
    """A clone without file contents of a repo with an edit and a rename."""
    source = new_repo(parent)
    write_file(source, "a.txt", "one\n")
    write_file(source, "b.txt", "shared line\nmore\n")
    git(source, "add", "-A")
    git(source, "commit", "-q", "-m", "first")
    write_file(source, "a.txt", "two\n")
    git(source, "commit", "-q", "-am", "second")
    git(source, "mv", "b.txt", "c.txt")
    write_file(source, "c.txt", "shared line\nmore\nlast\n")
    git(source, "commit", "-q", "-am", "third")
    git(source, "config", "uploadpack.allowFilter", "true")
    git(parent, "clone", "-q", "--filter=blob:none", Path(source).as_uri(), "clone")
    return str(Path(parent) / "clone")


def _stored(repo: str) -> int:
    counts = dict(line.split(": ") for line in git(repo, "count-objects", "-v").splitlines())
    return int(counts["count"]) + int(counts["in-pack"])


class PartialCloneTests(unittest.TestCase):
    def test_reading_a_partial_clone_fetches_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = _partial_clone(tmp)
            stored = _stored(clone)
            service = RepoService(clone)
            commits = service.get_branch_data("main").commits
            self.assertEqual(commits[0].changed_files, ("b.txt", "c.txt"))
            for commit in commits:
                service.get_commit_detail(commit.commit_hash)
                service.get_commit_language_stats(commit.commit_hash)
                service.get_file_at_commit(commit.commit_hash, "a.txt")
            first = commits[-1].commit_hash
            self.assertEqual(service.promisor_remote(), ("origin", Path(tmp, "repo").as_uri()))
            self.assertTrue(service.changes_missing(commits[1].commit_hash))
            self.assertEqual(service.get_commit_detail(commits[1].commit_hash).patch, "")
            self.assertTrue(service.tree_missing(first))
            self.assertEqual(service.get_commit_language_stats(first), ([], {}))
            self.assertTrue(service.file_missing(first, "a.txt"))
            self.assertIsNone(service.get_file_at_commit(first, "a.txt"))
            self.assertEqual(service.get_file_at_commit(commits[0].commit_hash, "a.txt"), "two\n")
            self.assertFalse(service.tree_missing(commits[0].commit_hash))
            self.assertEqual(_stored(clone), stored)

    def test_older_git_fetches_nothing_either(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            repository._NO_FETCH, clear=True, GIT_ALLOW_PROTOCOL="none"
        ):
            clone = _partial_clone(tmp)
            stored = _stored(clone)
            service = RepoService(clone)
            commits = service.get_branch_data("main").commits
            first = commits[-1].commit_hash
            self.assertIsNone(service.get_file_at_commit(first, "a.txt"))
            self.assertTrue(service.file_missing(first, "a.txt"))
            self.assertEqual(service.get_commit_language_stats(first), ([], {}))
            service.get_commit_detail(first)
            self.assertTrue(service.changes_missing(first))
            self.assertEqual(_stored(clone), stored)

    def test_allowed_fetching_reads_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = _partial_clone(tmp)
            service = RepoService(clone)
            first = service.get_branch_data("main").commits[-1].commit_hash
            self.assertIsNone(service.get_file_at_commit(first, "a.txt"))
            service.set_fetching(True)
            try:
                self.assertEqual(service.get_file_at_commit(first, "a.txt"), "one\n")
                latest = service.get_branch_data("main").commits[0]
                self.assertEqual(latest.changed_files, ("c.txt",))
            finally:
                service.set_fetching(False)


class FetchPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_partial_clone_asks_once_and_fetches_nothing_when_declined(self) -> None:
        with temp_config(), tempfile.TemporaryDirectory() as tmp:
            clone = _partial_clone(tmp)
            stored = _stored(clone)
            app = VidiApp(*load_repo(clone))
            async with app.run_test(size=(160, 45)) as pilot:
                await pilot.pause()
                await pilot.pause()
                self.assertIsInstance(app.screen, FetchPromptScreen)
                address = str(app.screen.query_one("#fetch-prompt-address").render())
                self.assertIn(Path(tmp, "repo").as_uri(), address)
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsInstance(app.screen, MainScreen)
                self.assertIn(FILES_MISSING, str(app.screen.query_one("#day-details").render()))
                app.offer_fetching()
                await pilot.pause()
                self.assertIsInstance(app.screen, MainScreen)
            self.assertFalse(app.service.fetching())
            self.assertEqual(_stored(clone), stored)

    async def test_fetch_now_reloads_with_the_files(self) -> None:
        with temp_config(), tempfile.TemporaryDirectory() as tmp:
            clone = _partial_clone(tmp)
            app = VidiApp(*load_repo(clone))
            try:
                async with app.run_test(size=(160, 45)) as pilot:
                    await pilot.pause()
                    await pilot.pause()
                    await pilot.click("#fetch-accept")
                    await pilot.pause()
                    await pilot.pause()
                    self.assertIsInstance(app.screen, MainScreen)
                    self.assertTrue(app.service.fetching())
                    details = str(app.screen.query_one("#day-details").render())
                    self.assertNotIn(FILES_MISSING, details)
            finally:
                app.service.set_fetching(False)

    async def test_the_setting_fetches_without_asking(self) -> None:
        with temp_config(), tempfile.TemporaryDirectory() as tmp:
            clone = _partial_clone(tmp)
            config.save_fetch_missing_files(True)
            app = VidiApp(*load_repo(clone))
            try:
                async with app.run_test(size=(160, 45)) as pilot:
                    await pilot.pause()
                    await pilot.pause()
                    self.assertIsInstance(app.screen, MainScreen)
                    self.assertTrue(app.service.fetching())
            finally:
                app.service.set_fetching(False)
