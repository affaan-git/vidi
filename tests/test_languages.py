from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from vidi import languages, linguist_data, repository
from vidi.docs import README
from vidi.repository import RepoService, scan_languages

from sample_repo import git, new_repo, write_file

OBJECTIVE_C_HEADER = "#import <Foundation/Foundation.h>\n@interface Thing : NSObject\n@end\n"


def git_supports_check_attr_source() -> bool:
    output = subprocess.run(["git", "version"], capture_output=True, text=True).stdout
    version = output.split()[2].split(".")
    return (int(version[0]), int(version[1])) >= (2, 40)


class DetectionTests(unittest.TestCase):
    def test_detect_knows_common_extensions_and_filenames(self) -> None:
        cases = {
            "Makefile": "Makefile",
            "src/GNUmakefile": "Makefile",
            "CMakeLists.txt": "CMake",
            "Gemfile": "Ruby",
            "Rakefile": "Ruby",
            "Jenkinsfile": "Groovy",
            "Dockerfile": "Dockerfile",
            "web/App.vue": "Vue",
            "web/Page.svelte": "Svelte",
            "styles/site.scss": "SCSS",
            "infra/main.tf": "HCL",
            "notes/analysis.ipynb": "Jupyter Notebook",
            "lib/app.ex": "Elixir",
            "Main.hs": "Haskell",
            "api.proto": "Protocol Buffer",
            "src/App.PY": "Python",
        }
        for path, language in cases.items():
            with self.subTest(path=path):
                self.assertEqual(languages.detect(path, "x\n"), language)

    def test_ambiguous_extensions_are_settled_by_content(self) -> None:
        cases = [
            ("lib/a.h", OBJECTIVE_C_HEADER, "Objective-C"),
            ("lib/b.h", "#include <stdio.h>\nint f(void);\n", "C"),
            ("lib/c.h", "template <typename T> class Box {};\nnamespace n {}\n", "C++"),
            ("f.m", "% identity\nfunction y = f(x)\n  y = x;\nend\n", "MATLAB"),
            ("g.m", OBJECTIVE_C_HEADER, "Objective-C"),
            ("man/vidi.1", ".TH VIDI 1\n.SH NAME\nvidi\n", "Roff Manpage"),
        ]
        for path, content, language in cases:
            with self.subTest(path=path):
                self.assertEqual(languages.detect(path, content), language)

    def test_files_without_an_extension_use_the_shebang(self) -> None:
        cases = {
            "#!/usr/bin/env python3\nprint(1)\n": "Python",
            "#!/bin/bash\necho hi\n": "Shell",
            "#!/usr/bin/env -S node --flag\n": "JavaScript",
        }
        for content, language in cases.items():
            self.assertEqual(languages.detect("bin/tool", content), language)
        self.assertIsNone(languages.detect("bin/blob", "no shebang here\n"))
        self.assertIsNone(languages.detect("bin/empty", ""))

    def test_only_programming_and_markup_count_unless_detectable(self) -> None:
        for language in ("Python", "HTML", "CSS", "Shell"):
            self.assertTrue(languages.counted(language), language)
        for language in ("Markdown", "JSON", "YAML", "Text", "SQL"):
            self.assertFalse(languages.counted(language), language)
        self.assertTrue(languages.counted("JSON", detectable=True))
        self.assertFalse(languages.counted("Python", detectable=False))

    def test_vendored_and_documentation_paths(self) -> None:
        for path in ("node_modules/x/a.js", "third_party/b.c", "web/c.min.js", ".github/demo.gif"):
            self.assertTrue(languages.is_vendored(path), path)
        documentation = ("docs/guide.py", "Docs/a.py", "man/vidi.1", "README.md", "CHANGELOG")
        for path in documentation:
            self.assertTrue(languages.is_documentation(path), path)
        for path in ("src/app.py", "tests/test_app.py", "src/documents.py"):
            self.assertFalse(languages.is_vendored(path) or languages.is_documentation(path), path)

    def test_groups_names_and_colors_follow_linguist(self) -> None:
        self.assertEqual(languages.group("TSX"), "TypeScript")
        self.assertEqual(languages.group("Roff Manpage"), "Roff")
        self.assertEqual(languages.group("Python"), "Python")
        self.assertEqual(languages.color("Python"), "#3572A5")
        self.assertEqual(languages.color("Vue"), "#41b883")
        self.assertEqual(languages.color("Text"), languages.UNKNOWN_COLOR)
        self.assertEqual(languages.find("objective-c"), "Objective-C")
        self.assertEqual(languages.find("JS"), "JavaScript")
        self.assertIsNone(languages.find("not a language"))
        self.assertEqual(languages.find("Python, version 3"), "Python")
        self.assertEqual(languages.find("visual-basic-.net"), "Visual Basic .NET")
        self.assertIsNone(languages.find("visual basic .net"))

    def test_content_rules_run_in_a_worker_with_a_time_limit(self) -> None:
        crafted = b"\n" * (50 * 1024) + b"!"
        contents = [
            ("a.h", b"#include <stdio.h>\n"),
            ("b.h", crafted),
            ("c.h", OBJECTIVE_C_HEADER.encode()),
            ("bin/tool", b"#!/bin/sh\n"),
        ]
        items = [(path, content, len(content), True) for path, content in contents]
        with mock.patch.object(languages, "CONTENT_SECONDS", 0.3):
            started = time.perf_counter()
            found = languages.detect_in_workers(items)
            took = time.perf_counter() - started
        self.assertEqual([language for _, language in found], ["C", "C", "Objective-C", "Shell"])
        self.assertLess(took, 3.0)

    def test_files_after_repeated_timeouts_skip_their_content(self) -> None:
        crafted = b"\n" * (50 * 1024) + b"!"
        header = OBJECTIVE_C_HEADER.encode()
        slow = [(f"slow{i}.h", crafted, len(crafted), True) for i in range(3)]
        budget = languages.Budget()
        with mock.patch.object(languages, "CONTENT_SECONDS", 0.2):
            found = languages.detect_in_workers(slow, budget)
            later = languages.detect_in_workers([("late.h", header, len(header), True)], budget)
        self.assertEqual([language for _, language in found + later], ["C", "C", "C", "C"])

    def test_first_and_last_lines_follow_linguist(self) -> None:
        # Expected lines are Linguist's.
        cases = {
            b"a\nb\nc\nd\ne\nf\ng\nh\n": (b"a\nb\nc\nd\ne\n", b"d\ne\nf\ng\nh"),
            b"a\r\nb\r\nc\r\nd\r\ne\r\nf\r\ng\r\n": (b"a\nb\nc\nd\ne\n", b"f\ng"),
            b"top\nmiddle\nlast": (b"top\nmiddle\n", b"middle\nlast"),
            b"only\n": (b"only\n", b""),
            b"only": (b"", b""),
        }
        for content, lines in cases.items():
            with self.subTest(content=content):
                found = (languages._first_lines(content, 5), languages._last_lines(content, 5))
                self.assertEqual(found, lines)

    def test_modelines_set_the_language(self) -> None:
        middle = "x = 1\n" * 10
        cases = [
            ("a.py", "# vim: set ft=ruby:\n" + middle, "Ruby"),
            ("a.txt", "# -*- mode: ruby -*-\n", "Ruby"),
            ("a.py", middle + "# vi: ft=ruby\n", "Ruby"),
            ("a.py", middle + "# vi: ft=ruby\n" + middle, "Python"),
            ("a.py", "# vim: ft=python sw=2 ft=ruby\n", "Ruby"),
            ("a.py", "# vim: titlestring=\\ ft=ruby:\n", "Python"),
            ("a.py", '" UseVimball\n# vim: ft=ruby\n', "Python"),
            # An unknown Emacs mode leaves the .txt heuristics to decide.
            ("a.txt", "-*- mode: zzz -*-\nvim: ft=help\n", "Vim Help File"),
            ("a.txt", "-*- mode: zzz -*-\nvim: ft=helpx\n", "Text"),
            # Linguist ignores lines from files over 1 MB.
            ("a.py", "# vim: ft=ruby\n" + "x" * (1024 * 1024), "Python"),
        ]
        for path, content, language in cases:
            with self.subTest(content=content[:40]):
                self.assertEqual(languages.detect(path, content), language)

    def test_vim_modelines_stay_fast(self) -> None:
        for repeats in (16, 50_000):
            content = b"vim:" + b" :" * repeats + b"\n"
            started = time.perf_counter()
            languages.analyze("a.txt", content, len(content))
            self.assertLess(time.perf_counter() - started, 0.5, repeats)

    def test_heuristics_skip_patterns_whose_text_is_missing(self) -> None:
        content = b"\n" * 50 * 1024
        started = time.perf_counter()
        languages.analyze("a.rs", content, len(content))
        self.assertLess(time.perf_counter() - started, 0.5)

    def test_shebangs_follow_linguist(self) -> None:
        cases = [
            ("notes.txt", "#!/usr/bin/env python3\nprint(1)\n", "Python"),
            ("bin/tool", "#! /usr/bin/python2.7\n", "Python"),
            ("bin/tool", "#!/usr/bin/env -S VAR=1 ruby -w\n", "Ruby"),
            ("bin/tool", '#!/bin/sh\nexec ruby "$0" "$@"\n', "Ruby"),
            ("bin/tool", "#!/usr/bin/osascript -l JavaScript\n", None),
        ]
        for path, content, language in cases:
            with self.subTest(content=content):
                self.assertEqual(languages.detect(path, content), language)

    def test_extensions_follow_linguist(self) -> None:
        cases = {"a.tar.gz": [], "lib.d.ts": ["TypeScript"], ".bashrc": [], "x.PY": ["Python"]}
        for name, expected in cases.items():
            self.assertEqual(languages._by_extension(name)[:1], expected, name)
        self.assertEqual(languages._by_extension("a" + "." * 100_000 + "py"), ["Python"])

    def test_generic_extensions_settle_nothing_alone(self) -> None:
        self.assertIsNone(languages.detect("a.app", "x = 1\n"))

    def test_unknown_files_with_an_xml_header_are_xml(self) -> None:
        self.assertEqual(languages.detect("data.unknown", '<?xml version="1.0"?>\n<a/>\n'), "XML")

    def test_binary_content_follows_charlock_holmes(self) -> None:
        self.assertIsNone(languages.detect("a.py", "print(1)\0\n"))
        self.assertEqual(languages.detect("a.ps", "%!PS-Adobe-3.0\0\n"), "PostScript")
        self.assertIsNone(languages.detect("a.py", b"\x89PNG\r\n\x1a\nprint(1)\n"))

    def test_generated_files_follow_linguist(self) -> None:
        cases = [
            ("web/app.js", "var a = 1; " * 30 + "\n", True),
            ("web/app.js", "var a = 1;\n", False),
            ("pkg/x.go", "// Code generated by tool. DO NOT EDIT.\npackage x\n", True),
            ("x_pb2.py", "# Generated by the protocol buffer compiler.  DO NOT EDIT!\n\n", True),
            ("web/parser.js", "/* Generated by PEG.js 0.10.0. */\nvar a;\n", True),
            ("doc.html", '<html>\n<meta name="generator" content="groff -Thtml">\n', True),
            ("package-lock.json", "{}\n", True),
            ("src/app.py", "print(1)\n", False),
        ]
        for path, content, generated in cases:
            with self.subTest(path=path, content=content[:30]):
                raw = content.encode()
                self.assertEqual(languages.analyze(path, raw, len(raw))[0], generated)

    def test_in_process_detection_stays_fast_on_crafted_input(self) -> None:
        # Each input takes milliseconds, while a pattern that backtracks takes seconds.
        motifs = [b"\n", b" ", b"\r", b"<meta", b"<meta <", b" vim: ", b"-*- ", b"exec a \" "]
        motifs += [b"#!/usr/bin/env ", b"/*/", b"%%Creator: ", b"currentfile ", b".."]
        extensions = sorted(languages._CONTENT_CHECKED) + [".txt", ".h", ""]
        for motif in motifs:
            content = (motif * (languages.READ_LIMIT // len(motif) + 1))[: languages.READ_LIMIT]
            for extension in extensions:
                path = f"a{extension}"
                started = time.perf_counter()
                try:
                    languages.analyze(path, content, len(content), True, languages.DEFER)
                except languages.Slow:
                    pass
                self.assertLess(time.perf_counter() - started, 0.5, (motif, extension))
        for unit in ("a.", "..", "./", "bootstrap./", "jquery/", "-.", "mise", ".pnp."):
            path = (unit * repository.PATH_LIMIT)[: repository.PATH_LIMIT]
            started = time.perf_counter()
            languages.needs_path_check(path)
            languages._generated_path.__wrapped__(path)
            try:
                languages.analyze(path, b"x\n", 2, True, languages.DEFER)
            except languages.Slow:
                pass
            self.assertLess(time.perf_counter() - started, 0.5, unit)

    def test_bundled_data_is_complete_and_ascii(self) -> None:
        self.assertTrue(linguist_data.LINGUIST_VERSION.startswith("v"))
        readme = " ".join(README.read_text(encoding="utf-8").split())
        self.assertIn(f"GitHub Linguist {linguist_data.LINGUIST_VERSION}.", readme)
        self.assertGreater(len(linguist_data.LANGUAGES), 500)
        with open(linguist_data.__file__, "rb") as handle:
            self.assertTrue(handle.read().isascii())


class RunGitTests(unittest.TestCase):
    def test_run_git_passes_input_only_when_there_is_some(self) -> None:
        real = subprocess.check_output

        def like_python_3_9(*args, **kwargs):
            # Python 3.9 turns input=None into b"" and then fails to encode it in text mode.
            if "input" in kwargs and kwargs["input"] is None and "encoding" in kwargs:
                raise AttributeError("'bytes' object has no attribute 'encode'")
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            git(repo, "commit", "-q", "--allow-empty", "-m", "first")
            with mock.patch.object(repository.subprocess, "check_output", like_python_3_9):
                self.assertTrue(repository.run_git(repo, ["rev-parse", "HEAD"]).strip())
                args = ["check-attr", "-z", "--stdin", "diff"]
                output = repository.run_git(repo, args, input="a")
                self.assertTrue(output.startswith("a\0diff\0"))


class ScanTests(unittest.TestCase):
    def build_repo(self, tmp: str) -> str:
        repo = new_repo(tmp)
        files = {
            "src/app.py": "print('app')\n",
            "web/view.tsx": "export const View = () => <div />;\n",
            "web/util.ts": "export const one = 1;\n",
            "lib/thing.h": OBJECTIVE_C_HEADER,
            "bin/tool": "#!/usr/bin/env python3\nprint('tool')\n",
            "README.md": "# Title\n",
            "data.json": "{}\n",
            "config.yml": "a: 1\n",
            "man/vidi.1": ".TH VIDI 1\n",
            "docs/guide.py": "print('guide')\n",
            "docs/notes.py": "print('notes')\n",
            "third_party/lib.js": "var lib;\n",
            "gen/out.py": "print('generated')\n",
            "odd.txt": "print('odd')\n",
            ".gitattributes": (
                "data.json linguist-detectable\n"
                "docs/guide.py -linguist-documentation\n"
                "gen/** linguist-generated\n"
                "odd.txt linguist-language=python\n"
            ),
        }
        for path, content in files.items():
            write_file(repo, path, content)
        with open(os.path.join(repo, "demo.gif"), "wb") as handle:
            handle.write(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "first")
        return repo

    EXPECTED = {
        "Python": ["bin/tool", "docs/guide.py", "odd.txt", "src/app.py"],
        "TypeScript": ["web/util.ts", "web/view.tsx"],
        "Objective-C": ["lib/thing.h"],
        "JSON": ["data.json"],
    }

    def test_work_tree_scan_follows_linguist_and_gitattributes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.build_repo(tmp)
            stats, files = scan_languages(repo, "bytes", set(), {".git"})
            self.assertEqual(files, self.EXPECTED)
            self.assertEqual(stats[0]["language"], "Python")
            colors = {stat["language"]: stat["color"] for stat in stats}
            self.assertEqual(colors["JSON"], "#292929")
            self.assertAlmostEqual(sum(stat["percentage"] for stat in stats), 100.0)

    def test_commit_view_matches_the_work_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.build_repo(tmp)
            tree_stats, tree_files = scan_languages(repo, "bytes", set(), {".git"})
            service = RepoService(repo, ignore_dirs={".git"})
            commit_stats, commit_files = service.get_commit_language_stats("HEAD")
            self.assertEqual(commit_files, tree_files)
            self.assertEqual(
                [(s["language"], s["value"]) for s in commit_stats],
                [(s["language"], s["value"]) for s in tree_stats],
            )

    def test_commit_view_reads_attributes_from_the_commit(self) -> None:
        if not git_supports_check_attr_source():
            self.skipTest("git check-attr --source needs git 2.40")
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.build_repo(tmp)
            write_file(repo, ".gitattributes", "")
            git(repo, "commit", "-q", "-am", "drop attributes")
            service = RepoService(repo, ignore_dirs={".git"})
            _, first = service.get_commit_language_stats("HEAD~1")
            _, second = service.get_commit_language_stats("HEAD")
            self.assertEqual(first, self.EXPECTED)
            self.assertNotIn("odd.txt", sum(second.values(), []))
            self.assertNotIn("JSON", second)

    def test_commit_view_falls_back_when_git_lacks_check_attr_source(self) -> None:
        real = repository.run_git

        def old_git(repo_dir, args, **kwargs):
            if any(arg.startswith("--source=") for arg in args):
                raise RuntimeError("error: unknown option `source'")
            return real(repo_dir, args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self.build_repo(tmp)
            service = RepoService(repo, ignore_dirs={".git"})
            with mock.patch.object(repository, "run_git", old_git), mock.patch.object(
                repository, "_check_attr_source", None
            ):
                _, files = service.get_commit_language_stats("HEAD")
                self.assertIs(repository._check_attr_source, False)
            self.assertEqual(files, self.EXPECTED)

    def test_empty_and_binary_files_are_not_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "src/app.py", "print('app')\n")
            write_file(repo, "src/__init__.py", "")
            write_file(repo, "lib/blob.h", "\0\1\2 binary\n")
            write_file(repo, "forced.py", "")
            write_file(repo, ".gitattributes", "forced.py linguist-language=Ruby\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            expected = {"Python": ["src/app.py"], "Ruby": ["forced.py"]}
            _, tree_files = scan_languages(repo, "files", set(), {".git"})
            service = RepoService(repo, ignore_dirs={".git"})
            _, commit_files = service.get_commit_language_stats("HEAD")
            self.assertEqual(tree_files, expected)
            self.assertEqual(commit_files, expected)

    def test_content_rules_read_only_the_start_of_a_file(self) -> None:
        # Linguist's heuristics read the first 50 KB.
        filler = "// note\n" * (50 * 1024 // 8 + 1)
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "a/late.h", filler + OBJECTIVE_C_HEADER)
            write_file(repo, "b/early.h", OBJECTIVE_C_HEADER + filler * 4)
            write_file(repo, "c/next.h", "template <typename T> class Box {};\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            expected = {"C": ["a/late.h"], "Objective-C": ["b/early.h"], "C++": ["c/next.h"]}
            _, tree_files = scan_languages(repo, "files", set(), {".git"})
            service = RepoService(repo, ignore_dirs={".git"})
            _, commit_files = service.get_commit_language_stats("HEAD")
            self.assertEqual(tree_files, expected)
            self.assertEqual(commit_files, expected)

    def test_an_edited_file_is_detected_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "lib/thing.h", "#include <stdio.h>\nint f(void);\n")
            _, before = scan_languages(repo, "files", set(), {".git"})
            write_file(repo, "lib/thing.h", OBJECTIVE_C_HEADER)
            _, after = scan_languages(repo, "files", set(), {".git"})
            self.assertEqual(before, {"C": ["lib/thing.h"]})
            self.assertEqual(after, {"Objective-C": ["lib/thing.h"]})

    def test_symbolic_links_are_not_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "src/app.py", "print('app')\n")
            try:
                os.symlink("src/app.py", os.path.join(repo, "link.py"))
            except (OSError, NotImplementedError):
                self.skipTest("symbolic links are not available")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            _, tree_files = scan_languages(repo, "files", set(), {".git"})
            service = RepoService(repo, ignore_dirs={".git"})
            _, commit_files = service.get_commit_language_stats("HEAD")
            self.assertEqual(tree_files, {"Python": ["src/app.py"]})
            self.assertEqual(commit_files, {"Python": ["src/app.py"]})

    def test_work_tree_and_commit_files_are_read_alike(self) -> None:
        files = {
            "small.py": "print(1)\n",
            "crlf.py": "a = 1\r\n" * 10,
            "large.py": "x = 1\n" * 40000,
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            for path, content in files.items():
                write_file(repo, path, content)
            git(repo, "-c", "core.autocrlf=false", "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            paths = list(files)
            ids = {path: git(repo, "rev-parse", f"HEAD:{path}").strip() for path in paths}
            expected = [(path, files[path].encode()[: 128 * 1024]) for path in paths]
            self.assertEqual(list(repository._read_worktree(repo, paths)), expected)
            self.assertEqual(list(repository._read_blobs(repo, ids)), expected)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_work_tree_reads_skip_links_and_pipes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_file(tmp, "app.py", "print(1)\n")
            os.symlink("app.py", os.path.join(tmp, "link.py"))
            os.mkfifo(os.path.join(tmp, "pipe.py"))
            found = []
            reader = threading.Thread(
                target=lambda: found.extend(
                    repository._read_worktree(tmp, ["link.py", "pipe.py", "app.py"])
                ),
                daemon=True,
            )
            reader.start()
            reader.join(5)
            if reader.is_alive():
                # Unblock the reader by opening the pipe's other end.
                os.close(os.open(os.path.join(tmp, "pipe.py"), os.O_WRONLY | os.O_NONBLOCK))
                reader.join(5)
                self.fail("reading a pipe blocked")
            self.assertEqual(found, [("app.py", b"print(1)\n")])

    def test_each_file_is_read_once_until_it_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "src/app.py", "print('app')\n")
            write_file(repo, "lib/thing.h", OBJECTIVE_C_HEADER)
            write_file(repo, "README.md", "# Title\n")
            write_file(repo, "odd.txt", "print('odd')\n")
            write_file(repo, ".gitattributes", "odd.txt linguist-language=python\n")
            reads = []
            real = repository._read_worktree

            def counted_read(repo_dir, paths):
                for path, content in real(repo_dir, paths):
                    reads.append(path)
                    yield path, content

            with mock.patch.object(repository, "_read_worktree", counted_read):
                scan_languages(repo, "files", set(), set())
                self.assertEqual(sorted(reads), ["lib/thing.h", "odd.txt", "src/app.py"])
                _, files = scan_languages(repo, "files", set(), set())
                self.assertEqual(len(reads), 3)
                write_file(repo, "src/app.py", "print('changed')\n")
                scan_languages(repo, "files", set(), set())
                self.assertEqual(reads[3:], ["src/app.py"])
            expected = {"Python": ["odd.txt", "src/app.py"], "Objective-C": ["lib/thing.h"]}
            self.assertEqual(files, expected)

    def both_views(self, repo: str, ignore_dirs: set[str] | None = None):
        _, tree_files = scan_languages(repo, "files", set(), ignore_dirs or set())
        service = RepoService(repo, extra_ignored_dirs=ignore_dirs or set())
        _, commit_files = service.get_commit_language_stats("HEAD")
        self.assertEqual(tree_files, commit_files)
        return tree_files

    def test_attributes_follow_linguist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            for path in ("app.py", "kept.py", "unknown.py", "unnamed.py"):
                write_file(repo, path, "print(1)\n")
            write_file(
                repo,
                ".gitattributes",
                "kept.py linguist-vendored=yes\n"
                "unknown.py linguist-language=nothing\n"
                "unnamed.py linguist-language\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            self.assertEqual(self.both_views(repo), {"Python": ["app.py"]})

    def test_generated_files_are_not_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            generated = "// Code generated by tool. DO NOT EDIT.\npackage x\n"
            for path in ("gen/out.go", "gen/kept.go", "gen/forced.go"):
                write_file(repo, path, generated)
            write_file(
                repo,
                ".gitattributes",
                "gen/kept.go linguist-generated=false\ngen/forced.go linguist-language=python\n",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            self.assertEqual(self.both_views(repo), {"Go": ["gen/kept.go"]})

    def test_language_scans_skip_only_chosen_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            write_file(repo, "build/make.py", "print(1)\n")
            write_file(repo, "mine/skip.py", "print(1)\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            expected = {"Python": ["build/make.py"]}
            self.assertEqual(self.both_views(repo, {"mine"}), expected)

    def test_linguist_patterns_run_only_in_the_detection_process(self) -> None:
        class Refused:
            def search(self, text):
                raise AssertionError("a Linguist pattern ran in the main process")

        def refused(patterns):
            return tuple((text, Refused()) for text, _ in patterns)

        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            for path in ("app.py", "vendor/lib.py", "docs/guide.py"):
                write_file(repo, path, "print(1)\n")
            write_file(repo, "lib/thing.h", OBJECTIVE_C_HEADER)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            languages.is_vendored.cache_clear()
            languages.is_documentation.cache_clear()
            with mock.patch.object(
                languages, "_VENDOR", refused(languages._VENDOR)
            ), mock.patch.object(
                languages, "_DOCUMENTATION", refused(languages._DOCUMENTATION)
            ), mock.patch.object(languages, "_compiled", side_effect=AssertionError):
                found = self.both_views(repo)
            self.assertEqual(found, {"Python": ["app.py"], "Objective-C": ["lib/thing.h"]})

    def test_paths_over_the_limit_are_skipped(self) -> None:
        paths = ["app.py", ("a" * 250 + "/") * 20 + "x.py"]
        names = repository._classify(
            paths,
            {},
            lambda wanted: ((path, b"print(1)\n") for path in wanted),
            {path: 9 for path in paths},
            {path: ("limit", path) for path in paths},
        )
        self.assertEqual(names, {"app.py": "Python"})

    def test_trees_at_the_size_limit_have_no_languages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = new_repo(tmp)
            for path in ("a.py", "b/c.py", "d/e.py"):
                write_file(repo, path, "print(1)\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "first")
            with mock.patch.object(repository, "TREE_LIMIT", 4):
                self.assertEqual(len(self.both_views(repo)["Python"]), 3)
            with mock.patch.object(repository, "TREE_LIMIT", 3):
                self.assertEqual(self.both_views(repo), {})
            with mock.patch.object(repository, "TREE_LIMIT", 2):
                self.assertEqual(self.both_views(repo), {})


if __name__ == "__main__":
    unittest.main()
