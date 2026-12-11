"""Language detection that follows GitHub Linguist's data and rules."""

from __future__ import annotations

import json
import os
import posixpath
import queue
import re
import subprocess
import sys
import threading
from functools import lru_cache
from typing import Iterator

from . import linguist_data as data

# Linguist counts only these types in a repository's languages unless a file is marked detectable.
COUNTED_TYPES = ("programming", "markup")
UNKNOWN_COLOR = "#cccccc"
READ_LIMIT = 128 * 1024
# Linguist's heuristics read only this much of a file.
CONTENT_LIMIT = 50 * 1024
LINES_LIMIT = 1024 * 1024
BINARY_SCAN = 1024 * 1024
# Python's re holds the GIL and some Linguist patterns backtrack for minutes on crafted input.
# Content rules run in a separate process with this much time per file.
CONTENT_SECONDS = 1.0
CONTENT_TIMEOUTS = 3
WORKERS = max(1, min(4, os.cpu_count() or 1))

RUN, SKIP, DEFER = "run", "skip", "defer"


class Slow(Exception):
    """A slow pattern was reached and not run."""


def _patterns(pairs: tuple[tuple[str, str], ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    return tuple((text, re.compile(pattern, re.ASCII | re.MULTILINE)) for text, pattern in pairs)


# Kept separate, as one joined alternation searches many times slower.
_VENDOR = _patterns(data.VENDOR)
_DOCUMENTATION = _patterns(data.DOCUMENTATION)


def _matches(path: str, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> bool:
    return any(text in path and pattern.search(path) for text, pattern in patterns)


@lru_cache(maxsize=65536)
def is_vendored(path: str) -> bool:
    return _matches(path, _VENDOR)


@lru_cache(maxsize=65536)
def is_documentation(path: str) -> bool:
    return _matches(path, _DOCUMENTATION)


_PATH_TEXTS = tuple({text for text, _ in _VENDOR + _DOCUMENTATION})


def needs_path_check(path: str) -> bool:
    """Whether a vendored or documentation pattern could match the path."""
    return any(text in path for text in _PATH_TEXTS)


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _extname(path: str) -> str:
    return posixpath.splitext(_name(path))[1]


_KNOWN_STARTS = (
    (b"%!PS-Adobe-", False),
    (b"\x89PNG\r\n\x1a\n", True),
    (b"GIF87a", True),
    (b"GIF89a", True),
    (b"%PDF-", True),
    (b"\0\0\xfe\xff", False),
    (b"\xff\xfe\0\0", False),
    (b"\xff\xd8\xff", True),
    (b"\xfe\xff", False),
    (b"\xff\xfe", False),
)


def _is_binary(content: bytes) -> bool:
    for start, binary in _KNOWN_STARTS:
        if content.startswith(start):
            return binary
    return b"\0" in content[:BINARY_SCAN]


_BREAK = re.compile(rb"\r\n|\r|\n")


def _first_lines(content: bytes, count: int) -> bytes:
    end = 0
    for _ in range(count):
        found = _BREAK.search(content, end)
        if not found:
            break
        end = found.end()
    return b"\n".join(_BREAK.split(content[:end]))


def _last_lines(content: bytes, count: int) -> bytes:
    """CRLF counts as two breaks."""
    wanted, found = count, 0
    end = start = len(content)
    ends_with_break = False
    # Kept between steps, as searching each step for a missing CR rescans the whole content.
    carriage = content.rfind(b"\r")
    while found < wanted:
        limit = end or len(content)
        if carriage >= limit or end == 0:
            carriage = content.rfind(b"\r", 0, limit)
        position = max(content.rfind(b"\n", 0, limit), carriage)
        if position < 0:
            break
        width = 2 if content[position : position + 2] == b"\r\n" else 1
        if found == 0 and position + width == end:
            ends_with_break = True
            wanted += 1
        end, start = position, position + width
        found += 1
    lines = _BREAK.split(content[start:])
    if ends_with_break:
        lines.pop()
    return b"\n".join(lines)


_EMACS_MODELINE = re.compile(
    rb"-\*-(?:[ \t]*(?=[^:;\s]+[ \t]*-\*-)|(?:.*?[ \t;]|(?<=-\*-))[ \t]*mode[ \t]*:[ \t]*)"
    rb"([^:;\s]+)(?=[ \t;]|(?<![-*])-\*-).*?-\*-",
    re.IGNORECASE | re.MULTILINE,
)
_VIM_START = re.compile(rb"(?=^vi|^Vim|[ \t](?:vi|Vim|ex))")
_SPACE_TAB = b" \t"
_WHITESPACE = b" \t\n\r\x0b\x0c"
_WORD_BYTES = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz"


def _vim_heads(line: bytes, start: int) -> Iterator[int]:
    """Ends of the vi, vim or ex word that Linguist's pattern tries at start, in its order."""
    heads = [start] if start == 0 else []
    if line[start] in _SPACE_TAB:
        heads.append(start + 1)
    for head in heads:
        if line.startswith(b"vi", head) or line.startswith(b"Vim", head):
            end = head + 2
            if line.startswith(b"m", end):
                for digits in ([end + 2] if line[end + 1] in b"<=>" else []) + [end + 1]:
                    last = digits
                    while line[last] in b"0123456789":
                        last += 1
                    yield from range(last, digits, -1)
                yield end + 1
            yield end
    if line[start] in _SPACE_TAB and line.startswith(b"ex", start + 1):
        yield start + 3


def _vim_opens(line: bytes, end: int) -> bool:
    if line[end] != ord(":"):
        return False
    start = end + 1
    while line[start] in _SPACE_TAB:
        start += 1
    for word in (b"set", b"se"):
        after = start + len(word)
        if line.startswith(word, start) and line[after] in _SPACE_TAB:
            last = after + 1
            while line[last] not in b"\r\n:":
                last += 1
            return last > after + 1 and line[last] == ord(":")
    return True


def _vim_filetype(line: bytes, start: int, wanted: bytes | None) -> bytes | None:
    if line[start] not in b" \t:":
        return None
    for name in (b"filetype", b"ft", b"syntax"):
        if line.startswith(name, start + 1):
            end = start + 1 + len(name)
            break
    else:
        return None
    while line[end] in _SPACE_TAB:
        end += 1
    if line[end] != ord("="):
        return None
    first = last = end + 1
    while line[last] in _WORD_BYTES:
        last += 1
    found = line[first:last]
    if not found or wanted not in (None, found):
        return None
    return found if line[last] in _WHITESPACE or line[last] == ord(":") else None


def _vim_options(line: bytes, starts: list[int], wanted: bytes | None) -> bytes | None:
    """The filetype Linguist's pattern finds after the first of starts that leads to one.

    The pattern repeats option=value pairs before the filetype. For each position, the
    tables hold the last choice in the pattern's order that still reaches a filetype.
    """
    size = len(line)
    spaces_end = list(range(size))
    reaches = [False] * size
    after_space = [None] * (size + 1)
    after_word = [None] * (size + 1)
    after_value = [None] * (size + 1)
    for position in range(size - 1, min(starts) - 1, -1):
        byte = line[position]
        if byte in _SPACE_TAB:
            spaces_end[position] = spaces_end[position + 1]
        mark = spaces_end[position]
        reaches[position] = (
            (line[mark] == ord(":") and after_space[mark + 1] is not None)
            or (byte in _SPACE_TAB and after_word[position + 1] is not None)
            or _vim_filetype(line, position, wanted) is not None
        )
        if byte in _WORD_BYTES and after_word[position + 1] is not None:
            after_word[position] = after_word[position + 1]
        elif reaches[position] or (line[mark] == ord("=") and after_value[mark + 1] is not None):
            after_word[position] = position
        if byte in _SPACE_TAB and after_space[position + 1] is not None:
            after_space[position] = after_space[position + 1]
        elif after_word[position] is not None:
            after_space[position] = position
        if byte == ord("\\") and line[position + 1] != ord("\n"):
            step = position + 2
        elif byte != ord("\\") and byte not in _WHITESPACE:
            step = position + 1
        else:
            step = None
        if step is not None and after_value[step] is not None:
            after_value[position] = after_value[step]
        elif reaches[position]:
            after_value[position] = position
    for position in starts:
        if not reaches[position]:
            continue
        while True:
            mark = spaces_end[position]
            if line[mark] == ord(":") and after_space[mark + 1] is not None:
                word = after_space[mark + 1]
            elif line[position] in _SPACE_TAB and after_word[position + 1] is not None:
                word = position + 1
            else:
                return _vim_filetype(line, position, wanted)
            position = after_word[word]
            mark = spaces_end[position]
            if line[mark] == ord("=") and after_value[mark + 1] is not None:
                position = after_value[mark + 1]
    return None


def _vim_modeline(text: bytes, wanted: bytes | None = None) -> bytes | None:
    """The filetype Linguist's Vim modeline pattern finds, limited to `wanted` when given."""
    for line in text.split(b"\n"):
        line += b"\n"
        starts = [
            end
            for found in _VIM_START.finditer(line)
            for end in _vim_heads(line, found.start())
            if _vim_opens(line, end)
        ]
        filetype = _vim_options(line, starts, wanted) if starts else None
        if filetype is not None:
            return filetype
    return None


# Text every modeline holds.
_MODELINE_HINT = re.compile(rb"-\*-|(?:^|[ \t])(?:vim?|Vim)[<=>]?[0-9]*:|[ \t]ex:", re.MULTILINE)


def _modeline(header: bytes, footer: bytes, risky: str) -> list[str]:
    if b"UseVimball" in header:
        return []
    text = header + footer
    if not _MODELINE_HINT.search(text) or risky == SKIP:
        return []
    if risky == DEFER:
        raise Slow
    found = _EMACS_MODELINE.search(text)
    name = found.group(1) if found else _vim_modeline(text)
    language = find(name.decode("latin-1")) if name is not None else None
    return [language] if language else []


_SCRIPT = re.compile(rb"#!\s*\S+")
_SPACE = re.compile(rb"\s+")
_ENV_OPTIONS = re.compile(rb"((-[i0uCSv]*|--\S+)\s+)+")
_ENV_VARIABLES = re.compile(rb"(\S+=\S+\s+)+")
_WORD = re.compile(rb"\S+")
_EXEC = re.compile(rb"exec (\w+)[\s\"']+\$0[\s\"']+\$@")
_OSASCRIPT_LANGUAGE = re.compile(rb"-l\s?")


def _interpreter(content: bytes) -> str | None:
    if not content.startswith(b"#!"):
        return None
    end = content.find(b"\n")
    line = content if end < 0 else content[:end]
    found = _SCRIPT.match(line)
    if not found:
        return None
    position = found.end()
    parts = found.group().split(b"/")
    while parts and not parts[-1]:
        parts.pop()
    script = parts[-1] if parts else None
    if script == b"env":
        skipped = _SPACE.match(line, position)
        position = skipped.end() if skipped else position
        while True:
            skipped = _ENV_OPTIONS.match(line, position) or _ENV_VARIABLES.match(line, position)
            if not skipped:
                break
            position = skipped.end()
        found = _WORD.match(line, position)
        script = found.group() if found else None
        position = found.end() if found else position
    if not script:
        return None
    script = re.sub(rb"(\.\d+)$", b"", script, count=1)
    script = re.sub(rb"^#!\s*", b"", script, count=1)
    if script == b"sh":
        pieces = content.split(b"\n")
        lines = [piece + b"\n" for piece in pieces[:-1]] + [pieces[-1]]
        for text in lines[:5]:
            found = _EXEC.search(text)
            if found:
                script = found.group(1)
                break
    if script == b"osascript" and _OSASCRIPT_LANGUAGE.search(line, position):
        return None
    return script.rstrip(b"/").rsplit(b"/", 1)[-1].decode("latin-1")


_LONGEST_EXTENSION = max(map(len, data.EXTENSIONS))
# Each extension's first disambiguation.
_HEURISTIC_INDEX = {
    extension: index
    for index, (extensions, _) in reversed(list(enumerate(data.HEURISTICS)))
    for extension in extensions
}
_LONGEST_HEURISTIC = max(map(len, _HEURISTIC_INDEX))


def _suffixes(name: str, longest: int) -> Iterator[str]:
    position = name.find(".", max(0, len(name) - longest))
    while position >= 0:
        yield name[position:]
        position = name.find(".", position + 1)


def _by_extension(path: str) -> list[str]:
    for extension in _suffixes(_name(path).lower(), _LONGEST_EXTENSION):
        if extension in data.EXTENSIONS:
            return list(data.EXTENSIONS[extension])
    return []


def _narrowed(candidates: list[str], found: list[str]) -> list[str]:
    if not candidates:
        return found
    return [language for language in dict.fromkeys(candidates) if language in found]


@lru_cache(maxsize=None)
def _compiled(pattern: str) -> re.Pattern[bytes]:
    return re.compile(pattern.encode("ascii"), re.MULTILINE)


def _holds(condition: tuple, text: bytes) -> bool:
    kind = condition[0]
    if kind == "all":
        return all(_holds(part, text) for part in condition[1])
    if kind == "always":
        return True
    if kind == "vim":
        return _vim_modeline(text, condition[1].encode("ascii")) is not None
    _, pattern, required = condition
    found = required.encode("latin-1") in text and _compiled(pattern).search(text) is not None
    return found if kind == "match" else not found


def _heuristics(
    path: str, content: bytes, risky: str, candidates: list[str], exact: bool
) -> list[str]:
    """Skipped when not `exact` and no outcome would be counted."""
    suffixes = _suffixes(path.lower(), _LONGEST_HEURISTIC)
    found = [_HEURISTIC_INDEX[suffix] for suffix in suffixes if suffix in _HEURISTIC_INDEX]
    if not found:
        return []
    rules = data.HEURISTICS[min(found)][1]
    outcomes = [language for languages, _ in rules for language in languages]
    if risky == SKIP or (not exact and not any(map(counted, candidates + outcomes))):
        return []
    if risky == DEFER:
        raise Slow
    text = content[:CONTENT_LIMIT]
    for languages, condition in rules:
        if _holds(condition, text):
            return list(languages)
    return []


_MANPAGE = re.compile(r"\.(?:[1-9](?![0-9])[a-z_0-9]*|0p|n|man|mdoc)(?:\.in)?$", re.I | re.M)
_XML_HEADER = re.compile(rb"<?xml version=")


def _language(path: str, content: bytes, size: int, risky: str, exact: bool) -> str | None:
    if not content or _is_binary(content):
        return None
    viewable = size <= LINES_LIMIT
    header = _first_lines(content, 5) if viewable else b""
    footer = _last_lines(content, 5) if viewable else b""
    lower = path.lower()

    def modeline(_: list[str]) -> list[str]:
        return _modeline(header, footer, risky)

    def filename(candidates: list[str]) -> list[str]:
        return _narrowed(candidates, list(data.FILENAMES.get(_name(path), ())))

    def shebang(candidates: list[str]) -> list[str]:
        interpreter = _interpreter(content)
        found = list(data.INTERPRETERS.get(interpreter, ())) if interpreter else []
        return _narrowed(candidates, found)

    def extension(candidates: list[str]) -> list[str]:
        if lower.endswith(data.GENERIC):
            return candidates
        return _narrowed(candidates, _by_extension(path))

    def xml(candidates: list[str]) -> list[str]:
        if candidates:
            return candidates
        top = _first_lines(content, 2) if viewable else b""
        return ["XML"] if _XML_HEADER.search(top) else []

    def manpage(candidates: list[str]) -> list[str]:
        if candidates:
            return candidates
        return ["Roff Manpage", "Roff"] if _MANPAGE.search(path) else []

    def heuristics(candidates: list[str]) -> list[str]:
        return _heuristics(path, content, risky, candidates, exact)

    candidates: list[str] = []
    for strategy in (modeline, filename, shebang, extension, xml, manpage, heuristics):
        found = strategy(candidates)
        if len(found) == 1:
            return found[0]
        if found:
            candidates = found
    # Linguist's classifier would pick among the remaining candidates.
    return candidates[0] if candidates else None


_GENERATED_PATHS = tuple(
    re.compile(pattern, re.ASCII | re.MULTILINE | flags)
    for pattern, flags in (
        (r"(?:^|/)\.idea/", 0),
        (r"(^Pods|/Pods)/", 0),
        (r"(^|/)Carthage/Build/", 0),
        (r"__generated__/", 0),
        (r"\.designer\.(cs|vb)$", re.I),
        (r"\.feature\.cs$", re.I),
        (r"composer\.lock", 0),
        (r"Cargo\.lock", 0),
        (r"Cargo\.toml\.orig", 0),
        (r"deno\.lock", 0),
        (r"(^|/)flake\.lock$", 0),
        (r"(^|/)MODULE\.bazel\.lock$", 0),
        (r"node_modules/", 0),
        (r"vendor/((?!-)[-0-9A-Za-z]+(?<!-)\.)+(com|edu|gov|in|me|net|org|fm|io)", 0),
        (r"(Gopkg|glide)\.lock", 0),
        (r"Package\.resolved", 0),
        (r"poetry\.lock", 0),
        (r"pdm\.lock", 0),
        (r"uv\.lock", 0),
        (r"pixi\.lock", 0),
        (r"(^|/)(\w+\.)?esy.lock$", 0),
        (r"npm-shrinkwrap\.json", 0),
        (r"package-lock\.json", 0),
        (r"pnpm-lock\.yaml", 0),
        (r"(?:^|/)bun\.lockb?$", 0),
        (r"(?:^|/)\.terraform\.lock\.hcl$", 0),
        (r"(^|/)\.pnp\..*$", 0),
        (r"Godeps/", 0),
        (r".\.zep\.(?:c|h|php)$", 0),
        (r"(?:^|/)htmlcov/", 0),
        (r"Pipfile\.lock", 0),
        (r"(?:^|/)gradlew(?:\.bat)?$", re.I),
        (r"(?:^|/)mvnw(?:\.cmd)?$", re.I),
        (r"(?:^|/)mise(?:\.[^/]+)?\.lock$", 0),
        (r"(?:^|/)\.secrets\.baseline$", 0),
        (r"(?:^|/)(Julia)?Manifest(-v\d+\.\d+)?\.toml$", 0),
        (r"_tlb\.pas$", re.I),
        (r"(?:^|/)\.sqlx/query-[a-f\d]{64}\.json$", 0),
    )
)
_XCODE = (".nib", ".xcworkspacedata", ".xcuserstate")
_PROTOBUF = (".py", ".java", ".h", ".cc", ".cpp", ".m", ".rb", ".php")
_THRIFT = (".rb", ".py", ".go", ".js", ".m", ".java", ".h", ".cc", ".cpp", ".php")
_HAXE = (".js", ".py", ".lua", ".cpp", ".h", ".java", ".cs", ".php")
# Extensions the content checks use, lowercase.
_CONTENT_CHECKED = {
    *_PROTOBUF, *_THRIFT, *_HAXE, ".css", ".map", ".xml", ".ps", ".eps", ".pfa", ".c", ".go",
    ".proto", ".ts", ".yml", ".g", ".mod", ".meta", ".rd", ".html", ".htm", ".xhtml", ".hpp",
    ".dart", ".yy", ".yyp", ".dsp", ".rbi", ".frm",
}
_SOURCE_MAP_COMMENT = re.compile(rb"^/[*/][#@] source(?:Mapping)?URL|sourceURL=", re.MULTILINE)
_PEG = re.compile(rb"^(?:[^/]|/[^*])*/\*(?:[^*]|\*[^/])*Generated by PEG.js", re.MULTILINE)
# Linguist's ^\s*, tried once per line start.
_POSTSCRIPT = re.compile(rb"^[^\S\n]*(?:currentfile eexec\s+|/sfnts\s+\[\s<)", re.MULTILINE)
_DOXYGEN = re.compile(rb"<!--\s+Generated by Doxygen\s+[.0-9]+\s*-->", re.IGNORECASE)
_META_ATTRIBUTE = re.compile(
    rb"(?:^|(?<=\s))(name|content|value)\s*=\s*(\"[^\"]+\"|'[^']+'|[^\s\"']+)",
    re.IGNORECASE | re.MULTILINE,
)
_HTML_GENERATOR = re.compile(
    rb"^(?:org\s+mode|j?latex2html|groff|makeinfo|texi2html|ronn)\b", re.IGNORECASE | re.MULTILINE
)


@lru_cache(maxsize=65536)
def _generated_path(path: str) -> bool:
    return _extname(path) in _XCODE or any(pattern.search(path) for pattern in _GENERATED_PATHS)


def _meta_tags(text: bytes) -> list[bytes]:
    """The inside of each <meta(\\s+[^>]++)> match."""
    tags, lower, position, end = [], text.lower(), 0, -1
    while True:
        start = lower.find(b"<meta", position)
        if start < 0:
            return tags
        if end < start + 5:
            end = text.find(b">", start + 5)
            if end < 0:
                return tags
        if end - start >= 7 and text[start + 5 : start + 6].isspace():
            tags.append(text[start + 5 : end])
            position = end + 1
        else:
            position = start + 1


def _meta_attributes(inside: bytes) -> dict[bytes, bytes]:
    inside = re.sub(rb"/(?=\n?\Z)", b"", inside, count=1).strip(b"\0\t\n\x0b\x0c\r ")
    return {
        key.lower(): re.sub(rb"\A[\"']|[\"'](?=\n?\Z)", b"", value)
        for key, value in _META_ATTRIBUTE.findall(inside)
    }


def _generated_html(lines: list[bytes]) -> bool:
    if any(b"<!-- Generated by pkgdown: do not edit by hand -->" in line for line in lines[:2]):
        return True
    if len(lines) > 2 and lines[2].startswith(b"<!-- This is an automatically generated file."):
        return True
    if any(_DOXYGEN.search(line) for line in lines[:31]):
        return True
    for tag in _meta_tags(b" ".join(lines[:31])):
        attributes = _meta_attributes(tag)
        if attributes.get(b"name", b"").lower() == b"generator" and any(
            value is not None and _HTML_GENERATOR.search(value)
            for value in (attributes.get(b"content"), attributes.get(b"value"))
        ):
            return True
    return False


def _generated_content(path: str, content: bytes, risky: str) -> bool:
    extension = _extname(path)
    lower = extension.lower()
    ppport = bool(re.search(r"ppport\.h$", path, re.M))
    if lower not in _CONTENT_CHECKED and not ppport:
        return False
    lines = content.split(b"\n") if content else []
    count = len(lines)
    first = lines[0] if lines else b""
    if lower in (".js", ".css") and lines:
        if sum(map(len, lines)) // count > 110:
            return True
        if any(_SOURCE_MAP_COMMENT.search(line) for line in lines[-2:]):
            return True
    if lower == ".map" and (
        re.search(r"(\.css|\.js)\.map$", path, re.I | re.M)
        or re.match(rb'\{"version":\d+,', first)
        or re.match(rb"/\*\* Begin line maps\. \*\*/\{", first)
    ):
        return True
    if extension == ".js":
        if first.startswith(b"// Generated by "):
            return True
        if count > 1 and first == b"(function() {" and lines[-2:] == [b"}).call(this);", b""]:
            score = 0
            for line in lines:
                if b"var " in line:
                    score += len(re.findall(rb"(_fn|_i|_len|_ref|_results)", line))
                    score += 3 * len(
                        re.findall(rb"(__bind|__extends|__hasProp|__indexOf|__slice)", line)
                    )
            if score >= 3:
                return True
        top = b"".join(lines[:5])
        if b"Generated by PEG" in top:
            if risky == RUN:
                if _PEG.search(top):
                    return True
            elif risky == DEFER:
                raise Slow
    if lower == ".xml" and count > 3:
        if b"<doc>" in lines[1] and b"<assembly>" in lines[2] and b"</doc>" in lines[-2]:
            return True
    if extension in (".ps", ".eps", ".pfa"):
        if _POSTSCRIPT.search(content):
            return True
        creator = next((line for line in lines[:10] if line.startswith(b"%%Creator: ")), None)
        if creator is not None:
            if re.search(rb"[0-9]|draw|mpage|ImageMagick|inkscape|MATLAB", creator) or re.search(
                rb"PCBNEW|pnmtops|\(Unknown\)|Serif Affinity|Filterimage -tops", creator
            ):
                return True
            if b"EAGLE" in creator and any(
                line.startswith(b"%%Title: EAGLE Drawing ") for line in lines[:5]
            ):
                return True
    checks = (
        extension in (".c", ".cpp") and count > 1 and b"Generated by Cython" in first,
        extension == ".go"
        and count > 1
        and any(line.startswith(b"// Code generated ") for line in lines[:40]),
        extension == ".proto"
        and count > 1
        and any(b"This file was autogenerated by go-to-protobuf" in line for line in lines[:20]),
        extension in _PROTOBUF
        and count > 1
        and any(
            b"Generated by the protocol buffer compiler.  DO NOT EDIT!" in line
            for line in lines[:3]
        ),
        extension == ".js" and count > 6 and b"GENERATED CODE -- DO NOT EDIT!" in lines[5],
        extension == ".ts"
        and count > 4
        and b"Code generated by protoc-gen-ts_proto. DO NOT EDIT." in first,
        extension == ".rb"
        and count > 1
        and any(
            b"Code generated by protoc-gen-twirp_ruby" in line and b"DO NOT EDIT." in line
            for line in lines[:3]
        ),
        extension in _THRIFT
        and any(b"Autogenerated by Thrift Compiler" in line for line in lines[:6]),
        extension == ".h"
        and count > 2
        and b"/* DO NOT EDIT THIS FILE - it is machine generated */" in first
        and b"#include <jni.h>" in lines[1],
        extension == ".yml" and count > 2 and b"recorded_with: VCR" in lines[-2],
        extension == ".g" and count > 2 and b"generated by Xtest" in lines[1],
        extension == ".mod"
        and count > 1
        and (b"PCBNEW-LibModule-V" in first or b"GFORTRAN module version '" in first),
        extension == ".meta" and count > 1 and b"fileFormatVersion: " in first,
        extension == ".rb"
        and count > 2
        and lines[2].startswith(b"# This file is automatically generated by Racc"),
        extension == ".java"
        and count > 1
        and first.startswith(b"/* The following code was generated by JFlex "),
        extension == ".java"
        and count > 1
        and first.startswith(b"// This is a generated file. Not intended for manual editing."),
        extension == ".Rd"
        and count > 1
        and b"% Generated by roxygen2: do not edit by hand" in first,
        lower in (".html", ".htm", ".xhtml") and count > 1 and _generated_html(lines),
        extension == ".js"
        and count > 1
        and (
            first.startswith(b"/* parser generated by jison ")
            or first.startswith(b"/* generated by jison-lex ")
        ),
        extension in (".cpp", ".hpp", ".h", ".cc")
        and count > 1
        and first.startswith(b"// Generated by the gRPC"),
        extension == ".dart"
        and count > 1
        and any(
            re.search(rb"generated code\W{2,3}do not modify", line.lower()) for line in lines[:3]
        ),
        ppport
        and count > 10
        and b"Automatically created by Devel::PPPort" in lines[8],
        extension in (".yy", ".yyp")
        and count > 3
        and bool(
            re.match(rb"\s*[{\[]", b"".join(lines[:3])) or re.match(rb"\d\.\d\.\d.+\|\{", first)
        ),
        extension in (".c", ".h")
        and count > 0
        and bool(
            re.match(rb"/\* GIMP [a-zA-Z0-9\- ]+ C\-Source image dump \(.+?\.c\) \*/", first)
            or re.match(
                rb"/\*  GIMP header image file format \([a-zA-Z0-9\- ]+\): .+?\.h  \*/", first
            )
        ),
        lower == ".dsp"
        and any(
            b"# Microsoft Developer Studio Generated Build File" in line for line in lines[:3]
        ),
        extension in _HAXE and any(b"Generated by Haxe" in line for line in lines[:3]),
        lower == ".java" and any(b"This file is generated by jOOQ." in line for line in lines[:2]),
        lower == ".rbi"
        and count >= 5
        and first.startswith(b"# typed:")
        and b"DO NOT EDIT MANUALLY" in lines[2]
        and bool(
            re.match(rb"# Please (run|instead update this file by running) `bin/tapioca", lines[4])
        ),
        lower == ".frm" and count > 0 and b"TYPE=VIEW" in first,
    )
    return any(checks)


def analyze(
    path: str, content: bytes, size: int, exact: bool = True, risky: str = RUN
) -> tuple[bool, str | None]:
    """Whether a file is generated, and its language.

    `content` is the first READ_LIMIT bytes. Without `exact` an uncounted language may stand in
    for another.
    """
    generated = _generated_path(path) or _generated_content(path, content, risky)
    return generated, _language(path, content, size, risky, exact)


def detect(path: str, content: str | bytes) -> str | None:
    """The language of a file or None when Linguist would not recognize it."""
    raw = content.encode() if isinstance(content, str) else content
    return _language(path, raw[:READ_LIMIT], len(raw), RUN, True)


def _skipped(item: tuple) -> tuple:
    """The answer for an item not checked. A path not checked is not counted."""
    if len(item) == 1:
        return True, True
    return analyze(*item, risky=SKIP)


def serve() -> None:
    """Answer detection requests, one JSON [path] or [path, content, size, exact] line each."""
    for line in sys.stdin.buffer:
        request = json.loads(line)
        if len(request) > 1:
            request[1] = request[1].encode("latin-1")
        item = tuple(request)
        try:
            if len(item) == 1:
                found = is_vendored(item[0]), is_documentation(item[0])
            else:
                found = analyze(*item)
        except Exception:
            found = _skipped(item)
        sys.stdout.write(json.dumps(found) + "\n")
        sys.stdout.flush()


_SERVE = "import sys; sys.path.insert(0, sys.argv[1]); from vidi.languages import serve; serve()"
_CLOSED = object()


def _start_worker(items: list[tuple]) -> tuple[subprocess.Popen, queue.Queue]:
    """A detection process with one thread feeding it `items` and one queueing its replies."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", _SERVE, root],
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    replies: queue.Queue = queue.Queue()

    def write() -> None:
        try:
            for item in items:
                request = list(item)
                if len(item) > 1:
                    request[1] = item[1].decode("latin-1")
                process.stdin.write((json.dumps(request) + "\n").encode("ascii"))
            process.stdin.close()
        except (OSError, ValueError):
            pass

    def read() -> None:
        try:
            for line in process.stdout:
                replies.put(tuple(json.loads(line)))
        except (OSError, ValueError):
            pass
        replies.put(_CLOSED)

    threading.Thread(target=write, daemon=True).start()
    threading.Thread(target=read, daemon=True).start()
    return process, replies


class Budget:
    """Timeouts left for one scan."""

    def __init__(self) -> None:
        self.left = CONTENT_TIMEOUTS


def _detect_part(items: list[tuple], budget: Budget) -> list[tuple]:
    results: list[tuple] = []
    while len(results) < len(items) and budget.left > 0:
        rest = items[len(results) :]
        try:
            process, replies = _start_worker(rest)
        except (OSError, ValueError):
            break
        try:
            for item in rest:
                try:
                    reply = replies.get(timeout=CONTENT_SECONDS)
                except queue.Empty:
                    reply = _CLOSED
                if reply is _CLOSED:
                    budget.left -= 1
                    results.append(_skipped(item))
                    break
                results.append(reply)
        finally:
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
    return results + [_skipped(item) for item in items[len(results) :]]


def detect_in_workers(items: list[tuple], budget: Budget | None = None) -> list[tuple]:
    """The answer for each item, in up to WORKERS processes.

    Files over CONTENT_SECONDS, and all files once the budget is spent, skip the slow patterns.
    """
    budget = budget or Budget()
    size = max(64, -(-len(items) // WORKERS))
    parts = [items[start : start + size] for start in range(0, len(items), size)]
    results: list[list[tuple]] = [[] for _ in parts]

    def run(index: int) -> None:
        results[index] = _detect_part(parts[index], budget)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(parts))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [found for part in results for found in part]


def find(name: str | None) -> str | None:
    """The language a name or alias refers to, as a .gitattributes override writes it."""
    if not name:
        return None
    return data.ALIASES.get(name.lower()) or data.ALIASES.get(name.split(",", 1)[0].lower())


def counted(language: str, detectable: bool | None = None) -> bool:
    """Whether a language is counted, unless a .gitattributes override says otherwise."""
    if detectable is not None:
        return detectable
    entry = data.LANGUAGES.get(language)
    return entry is not None and entry[0] in COUNTED_TYPES


def group(language: str) -> str:
    """The name a language is counted under, its group when it has one."""
    entry = data.LANGUAGES.get(language)
    return entry[2] if entry and entry[2] else language


def color(name: str) -> str:
    entry = data.LANGUAGES.get(name)
    return entry[1] if entry and entry[1] else UNKNOWN_COLOR
