"""Generate src/vidi/linguist_data.py from a GitHub Linguist release.

    python tools/update_linguist.py v9.7.0

Needs network access and PyYAML (pip install pyyaml). vidi only reads the generated module and
never downloads anything itself. Pass --source DIR to read the YAML files from a folder instead.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.request
import warnings
from pathlib import Path

try:
    import re._parser as sre_parse
    from re._constants import LITERAL
except ImportError:
    import sre_parse
    from sre_constants import LITERAL

import yaml

FILES = ("languages.yml", "heuristics.yml", "vendor.yml", "documentation.yml", "generic.yml")
RAW = "https://raw.githubusercontent.com/github-linguist/linguist/{tag}/{path}"
OUTPUT = Path(__file__).resolve().parents[1] / "src" / "vidi" / "linguist_data.py"

POSIX_CLASSES = {
    "alpha": "a-zA-Z",
    "digit": "0-9",
    "alnum": "a-zA-Z0-9",
    "upper": "A-Z",
    "lower": "a-z",
    "space": r"\s",
    "word": r"\w",
    "xdigit": "0-9a-fA-F",
    "punct": r"!-/:-@\[-`{-~",
}


def fetch(tag: str, source: Path | None) -> dict[str, str]:
    texts = {}
    for name in (*FILES, "LICENSE"):
        if source is not None:
            texts[name] = (source / name).read_text(encoding="utf-8")
            continue
        path = name if name == "LICENSE" else f"lib/linguist/{name}"
        with urllib.request.urlopen(RAW.format(tag=tag, path=path), timeout=30) as response:
            texts[name] = response.read().decode("utf-8")
    return texts


def _group_end(pattern: str, start: int) -> int:
    """The index just past the group opening at `start`."""
    depth, i, in_class = 0, start, False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            i += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError(f"unbalanced group in {pattern!r}")


def inline_calls(pattern: str) -> str:
    r"""The pattern with each \g<name> call replaced by its group.

    Calls with recursion are not supported.
    """
    while True:
        call = re.search(r"\\g<([A-Za-z_]\w*)>", pattern)
        if not call:
            return pattern
        start = pattern.index(f"(?<{call.group(1)}>")
        body = pattern[start + len(call.group(1)) + 4 : _group_end(pattern, start) - 1]
        body = re.sub(r"\(\?<([A-Za-z_]\w*)>", "(?:", body)
        pattern = pattern[: call.start()] + f"(?:{body})" + pattern[call.end() :]


def ruby_to_python(pattern: str) -> str:
    """A Python form of a Ruby regex as Linguist writes them.

    An inline flag after the start becomes a scoped group running to the end of the enclosing
    group.
    Ruby's (?m) becomes Python's (?s). Atomic groups and possessive repeats become a capturing
    lookahead and a backreference.
    """
    pattern = inline_calls(pattern.replace("[\\s&&[^\\r\\n]]", "[ \\t\\f\\v]"))
    out: list[str] = []
    closers = [0]
    groups: list[tuple[int, bool]] = []
    atom = 0
    atomics = 0
    i, in_class = 0, False

    def atomic(start: int) -> None:
        nonlocal atomics
        atomics += 1
        name = f"_atomic{atomics}"
        inner = "".join(out[start:])
        del out[start:]
        out.append(f"(?=(?P<{name}>{inner}))(?P={name})")

    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            if not in_class:
                atom = len(out)
            escape = pattern[i + 1]
            if escape == "h":
                out.append("[0-9a-fA-F]" if not in_class else "0-9a-fA-F")
            elif escape == "H":
                out.append("[^0-9a-fA-F]")
            elif escape == "z":
                out.append(r"\Z")
            elif escape == "Z":
                out.append(r"(?=\n?\Z)")
            elif escape == "k" and pattern[i + 2 : i + 3] == "<":
                end = pattern.index(">", i)
                out.append(f"(?P={pattern[i + 3:end]})")
                i = end + 1
                continue
            else:
                out.append(pattern[i : i + 2])
            i += 2
            continue
        if in_class:
            if pattern.startswith("[:", i):
                end = pattern.index(":]", i)
                out.append(POSIX_CLASSES[pattern[i + 2 : end]])
                i = end + 2
                continue
            if char == "]":
                in_class = False
            out.append(char)
            i += 1
            continue
        if char == "[":
            in_class = True
            atom = len(out)
            out.append(char)
            if pattern[i + 1 : i + 2] == "^":
                out.append("^")
                i += 1
            i += 1
            continue
        flags = re.match(r"\(\?([mix]*)(?:-([mix]+))?\)", pattern[i:])
        if flags and (flags.group(1) or flags.group(2)):
            on = flags.group(1).replace("m", "s")
            off = (flags.group(2) or "").replace("m", "s")
            if not out and not off:
                out.append(f"(?{on})")
            else:
                out.append(f"(?{on}{'-' + off if off else ''}:")
                closers[-1] += 1
            i += flags.end()
            continue
        if char == "(":
            groups.append((len(out), pattern.startswith("(?>", i)))
            if pattern.startswith("(?>", i):
                out.append("(?:")
                i += 3
            else:
                named = re.match(r"\(\?<([A-Za-z_]\w*)>", pattern[i:])
                scoped = re.match(r"\(\?([mix]*)(?:-([mix]+))?:", pattern[i:])
                if named:
                    out.append(f"(?P<{named.group(1)}>")
                    i += named.end()
                elif scoped and (scoped.group(1) or scoped.group(2)):
                    on = scoped.group(1).replace("m", "s")
                    off = (scoped.group(2) or "").replace("m", "s")
                    out.append(f"(?{on}{'-' + off if off else ''}:")
                    i += scoped.end()
                else:
                    out.append("(")
                    i += 1
            closers.append(0)
            continue
        if char == ")":
            out.append(")" * closers.pop() + ")")
            atom, is_atomic = groups.pop()
            if is_atomic:
                atomic(atom)
            i += 1
            continue
        repeat = re.match(r"\{\d*,?\d*\}", pattern[i:])
        if char in "*+?" or repeat:
            text = repeat.group() if repeat else char
            out.append(text)
            i += len(text)
            if pattern[i : i + 1] == "+":
                atomic(atom)
                i += 1
            elif pattern[i : i + 1] == "?":
                out.append("?")
                i += 1
            continue
        atom = len(out)
        out.append(char)
        i += 1
    out.append(")" * closers[0])
    return "".join(out)


def compiled_or_none(pattern: str, dropped: list[str]) -> str | None:
    converted = ruby_to_python(pattern)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            re.compile(converted.encode("ascii"), re.MULTILINE)
    except (re.error, FutureWarning) as error:
        dropped.append(f"{pattern!r}: {error}")
        return None
    return converted


def required_text(pattern: str) -> str:
    """The longest text every match holds, or ""."""
    parsed = sre_parse.parse(pattern, re.ASCII | re.MULTILINE)
    if parsed.state.flags & re.IGNORECASE:
        return ""
    best = run = ""
    for kind, value in parsed:
        run = run + chr(value) if kind is LITERAL else ""
        best = max(best, run, key=len)
    return best


# Linguist's Vim modeline pattern with a fixed filetype, which vidi matches with its own code.
VIM_MODELINE = re.compile(
    re.escape(
        r"(?:(?:^|[ \t])(?:vi|Vi(?=m))(?:m[<=>]?[0-9]+|m)?|[ \t]ex)"
        r"(?=:(?=[ \t]*set?[ \t][^\r\n:]+:)|:(?![ \t]*set?[ \t]))"
        r"(?:(?:[ \t]*:[ \t]*|[ \t])\w*(?:[ \t]*=(?:[^\\\s]|\\.)*)?)*"
        r"[ \t:](?:filetype|ft|syntax)[ \t]*="
    )
    + r"\((\w+)\)"
    + re.escape(r"(?=$|\s|:)")
)


def join_patterns(value) -> str:
    patterns = value if isinstance(value, list) else [value]
    return "|".join(f"(?:{p})" for p in patterns) if len(patterns) > 1 else patterns[0]


def searched(kind: str, pattern: str, dropped: list[str]) -> tuple[str, str, str] | None:
    converted = compiled_or_none(pattern, dropped)
    return None if converted is None else (kind, converted, required_text(converted))


def condition(rule: dict, named: dict[str, str], dropped: list[str]):
    """A rule's condition as nested tuples, or None when a pattern cannot be converted."""
    if "and" in rule:
        parts = [condition(part, named, dropped) for part in rule["and"]]
        return None if any(part is None for part in parts) else ("all", tuple(parts))
    if "named_pattern" in rule:
        return searched("match", named[rule["named_pattern"]], dropped)
    if "pattern" in rule:
        vim = VIM_MODELINE.fullmatch(join_patterns(rule["pattern"]))
        if vim:
            return ("vim", vim.group(1))
        return searched("match", join_patterns(rule["pattern"]), dropped)
    if "negative_pattern" in rule:
        return searched("absent", join_patterns(rule["negative_pattern"]), dropped)
    return ("always",)


def build(texts: dict[str, str], tag: str) -> tuple[str, list[str]]:
    languages = yaml.safe_load(texts["languages.yml"])
    heuristics = yaml.safe_load(texts["heuristics.yml"])
    dropped: list[str] = []

    table = {
        name: (v["type"], v.get("color"), v.get("group")) for name, v in sorted(languages.items())
    }
    aliases = {}
    for name, v in languages.items():
        for alias in [re.sub(r"\s", "-", name.lower()), *v.get("aliases", [])]:
            aliases.setdefault(alias.lower(), name)

    extensions: dict[str, list[tuple[bool, str]]] = {}
    for name, v in languages.items():
        for position, extension in enumerate(v.get("extensions", [])):
            extensions.setdefault(extension.lower(), []).append((position != 0, name))
    # Languages that list an extension first come ahead, each group in languages.yml order.
    extensions_out = {
        ext: tuple(name for _, name in sorted(names, key=lambda pair: pair[0]))
        for ext, names in sorted(extensions.items())
    }

    filenames: dict[str, list[str]] = {}
    interpreters: dict[str, list[str]] = {}
    for name, v in languages.items():
        for filename in v.get("filenames", []):
            filenames.setdefault(filename, []).append(name)
        for interpreter in v.get("interpreters", []):
            interpreters.setdefault(interpreter, []).append(name)

    named_patterns = heuristics.get("named_patterns", {})
    named = {key: join_patterns(value) for key, value in named_patterns.items()}
    rules: list[tuple[tuple[str, ...], tuple]] = []
    for disambiguation in heuristics["disambiguations"]:
        converted = []
        for rule in disambiguation["rules"]:
            result = condition(rule, named, dropped)
            if result is None:
                continue
            language = rule["language"]
            names = tuple(language) if isinstance(language, list) else (language,)
            converted.append((names, result))
        rules.append((tuple(disambiguation.get("extensions", [])), tuple(converted)))

    def path_patterns(name: str) -> list[tuple[str, str]]:
        converted = (compiled_or_none(pattern, dropped) for pattern in yaml.safe_load(texts[name]))
        return [(required_text(pattern), pattern) for pattern in converted if pattern]

    vendor = path_patterns("vendor.yml")
    documentation = path_patterns("documentation.yml")
    generic = yaml.safe_load(texts["generic.yml"])["extensions"]

    def mapping(name: str, data: dict) -> list[str]:
        lines = [f"{name} = {{"]
        lines += [f"    {ascii(key)}: {ascii(value)}," for key, value in sorted(data.items())]
        return lines + ["}", ""]

    notice = texts["LICENSE"].strip().replace('"""', "'''")
    lines = [
        f'"""Language data from GitHub Linguist {tag}, made by tools/update_linguist.py.',
        "",
        "Generated, do not edit.",
        "",
        "The data comes from https://github.com/github-linguist/linguist under this license:",
        "",
        notice,
        '"""',
        "",
        f"LINGUIST_VERSION = {ascii(tag)}",
        "",
        "# name: (type, color, group)",
        *mapping("LANGUAGES", table),
        "# lowercase name or alias: name",
        *mapping("ALIASES", aliases),
        "# lowercase extension: candidate names, those listing it first ahead",
        *mapping("EXTENSIONS", extensions_out),
        *mapping("FILENAMES", {k: tuple(v) for k, v in filenames.items()}),
        *mapping("INTERPRETERS", {k: tuple(v) for k, v in interpreters.items()}),
        "# (extensions, ((languages, condition), ...)) tried in order",
        "HEURISTICS = (",
        *[f"    {ascii(rule)}," for rule in rules],
        ")",
        "",
        f"GENERIC = {ascii(tuple(generic))}",
        "",
        "# (text every match holds, pattern)",
        f"VENDOR = {ascii(tuple(vendor))}",
        "",
        f"DOCUMENTATION = {ascii(tuple(documentation))}",
    ]
    return "\n".join(lines) + "\n", dropped


def main() -> None:
    parser = argparse.ArgumentParser(
        description="generate vidi's language data from GitHub Linguist"
    )
    parser.add_argument("tag", help="Linguist release tag, for example v9.7.0")
    parser.add_argument("--source", type=Path, help="folder holding the YAML files and LICENSE")
    args = parser.parse_args()
    module, dropped = build(fetch(args.tag, args.source), args.tag)
    OUTPUT.write_text(module, encoding="utf-8", newline="\n")
    print(f"wrote {OUTPUT} ({len(module) // 1024} KB)")
    for line in dropped:
        print(f"skipped a pattern Python cannot compile: {line}", file=sys.stderr)


if __name__ == "__main__":
    main()
