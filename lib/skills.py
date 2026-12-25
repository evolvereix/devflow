"""`devflow-cli skill` 与 `devflow-cli repo` 的核心实现。

- 面向终端用户：`skill list`（跨三端个人/插件 skill 盘点）、`skill sync`（同步 ~/.agents/skills 到 Claude Code）。
- 面向仓库维护：`repo validate` / `repo new` / `repo pack`（同时保留 `skill validate/new/pack` 向后兼容）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Callable, List, Optional

from sessions.render import (
    ALERT_COLOR,
    SessionHint,
    WARN_COLOR,
    agent_color,
    color_enabled,
    render_quick_commands,
    styler,
    terminal_width,
)

_CLI_ERROR = RuntimeError

PRIVATE_PATTERNS = (
    r"/Users/[^/\s]+",
    r"/home/[^/\s]+",
    r"AKIA[0-9A-Z]{16}",
    r"ghp_[A-Za-z0-9_]{30,}",
    r"xox[baprs]-[A-Za-z0-9-]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9]{20,}",
    r"\bsk-(?:proj|ant|svcacct)-[A-Za-z0-9_-]{20,}",
    r"-----BEGIN [A-Z ]+PRIVATE KEY-----",
)


def _eprint(message: str) -> None:
    print(message, file=sys.stderr)


# --------------------------------------------------------------------------
# Skill discovery & validation (repo authoring)
# --------------------------------------------------------------------------

@dataclass
class Skill:
    id: str
    plugin: str
    path: Path

    @property
    def entry_path(self) -> Path:
        return self.path / "SKILL.md"

    @property
    def qualified(self) -> str:
        """Invocation name as Claude Code namespaces it."""
        return f"{self.plugin}:{self.id}"


def discover_skills(plugins_dir: Path) -> list[Skill]:
    skills = []
    if not plugins_dir.is_dir():
        return skills
    for path in sorted(plugins_dir.glob("*/skills/*")):
        if path.name.startswith(".") or not path.is_dir():
            continue
        skills.append(Skill(id=path.name, plugin=path.parents[1].name, path=path))
    return skills


def resolve_skills(plugins_dir: Path, skill_id: str | None, all_skills: bool) -> list[Skill]:
    found = discover_skills(plugins_dir)
    if all_skills:
        if skill_id:
            raise _CLI_ERROR("use either a skill id or --all, not both")
        if not found:
            raise _CLI_ERROR(f"no skills found under {plugins_dir}/*/skills/")
        return found
    if not skill_id:
        raise _CLI_ERROR("skill validate requires a skill id, or --all")
    matches = [skill for skill in found if skill.id == skill_id]
    if not matches:
        known = ", ".join(skill.id for skill in found) or "(none)"
        raise _CLI_ERROR(f"unknown skill: {skill_id}; known: {known}")
    if len(matches) > 1:
        plugins = ", ".join(skill.plugin for skill in matches)
        raise _CLI_ERROR(f"skill id {skill_id} is ambiguous across plugins: {plugins}")
    return matches


FRONTMATTER_BROKEN = (
    "Claude Code loads the skill with empty metadata and Codex silently drops it"
)
FRONTMATTER_KEY_RE = re.compile(r"([A-Za-z0-9_-]+):(?=[ \t]|$)")
BLOCK_HEADER_RE = re.compile(r"([|>])([1-9+-]{0,2})(?:[ \t]+#.*)?[ \t]*")
YAML_NULLS = {"~", "null", "Null", "NULL"}
DQ_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v",
    "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
    "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
}
DQ_HEX_WIDTH = {"x": 2, "u": 4, "U": 8}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


class PlainScalar(str):
    """Preserve the distinction between a YAML boolean and quoted or block text."""


class SkillYamlParser:
    """Parse skill metadata as a declared subset of YAML 1.2, exactly — or reject it."""

    def __init__(self, entry: Path, lines: list[str], *, frontmatter: bool = False):
        self.entry = entry
        self.lines = list(lines)
        self.first_line = 2 if frontmatter else 1
        self.i = 0

    def fail(self, index: int, problem: str) -> None:
        if self.first_line == 2:
            problem = f"frontmatter {problem}; {FRONTMATTER_BROKEN}"
        raise _CLI_ERROR(f"{self.entry}:{index + self.first_line}: {problem}")

    def next_content(self) -> int | None:
        j = self.i
        while j < len(self.lines):
            raw = self.lines[j]
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                self.fail(j, "indents with a tab, which YAML forbids; indent with spaces")
            body = raw.strip(" ")
            if body and not body.startswith("#"):
                return j
            j += 1
        return None

    def parse(self) -> dict:
        return self.mapping(0)

    def mapping(self, col: int) -> dict:
        out: dict = {}
        while True:
            j = self.next_content()
            if j is None or _indent(self.lines[j]) < col:
                return out
            text = self.lines[j][col:]
            if _indent(self.lines[j]) > col:
                self.fail(j, f"line {text.strip()!r} is mis-indented")
            match = FRONTMATTER_KEY_RE.match(text)
            if not match:
                self.fail(j, f"line {text.strip()!r} is not `key: value`")
            key, rest = match.group(1), text[match.end():]
            if key in out:
                self.fail(j, f"repeats key {key!r}; YAML forbids duplicate keys")
            self.i = j + 1
            out[key] = self.value(rest.lstrip(" \t"), col, j, indentless_ok=True)

    def sequence(self, col: int) -> list:
        out: list = []
        while True:
            j = self.next_content()
            if j is None or _indent(self.lines[j]) < col:
                return out
            text = self.lines[j][col:]
            if _indent(self.lines[j]) > col:
                self.fail(j, f"line {text.strip()!r} is mis-indented")
            if not (text.startswith("-") and text[1:2] in ("", " ", "\t")):
                return out
            rest = text[1:]
            if "\t" in rest[: len(rest) - len(rest.lstrip(" \t"))]:
                self.fail(j, "separates `-` from its item with a tab; use a space")
            item = rest.lstrip(" ")
            if FRONTMATTER_KEY_RE.match(item):
                inner = col + len(text) - len(item)
                self.lines[j] = " " * inner + item
                self.i = j
                out.append(self.mapping(inner))
            else:
                self.i = j + 1
                out.append(self.value(item, col, j, indentless_ok=False))

    def value(self, text: str, col: int, j: int, indentless_ok: bool):
        if not text or text.startswith("#"):
            return self.nested(col, indentless_ok)
        first = text[0]
        if first in "|>":
            return self.block_scalar(text, col, j)
        if first in "\"'":
            return self.quoted(text, col, j)
        if first in "[{":
            self.fail(j, f"value {text!r} is a flow collection, which is not accepted here; "
                         "quote it if it is text, or write a block list / mapping")
        if first in "&*!":
            self.fail(j, f"value {text!r} uses an anchor, alias or tag, which is not accepted "
                         "here; quote the value")
        if first in ",]}%@`" or (first in "-?:" and text[1:2] in ("", " ", "\t")):
            self.fail(j, f"value {text!r} starts with the YAML indicator {first!r}; quote the value")
        return self.plain(text, col, j)

    def nested(self, col: int, indentless_ok: bool):
        j = self.next_content()
        if j is None:
            return None
        line = self.lines[j]
        body = line.lstrip(" ")
        is_item = body.startswith("-") and body[1:2] in ("", " ", "\t")
        if _indent(line) > col:
            return self.sequence(_indent(line)) if is_item else self.mapping(_indent(line))
        if _indent(line) == col and is_item and indentless_ok:
            return self.sequence(col)
        return None

    def plain(self, text: str, col: int, j: int):
        comment = re.search(r"[ \t]#", text)
        if comment:
            text = text[: comment.start()]
        text = text.rstrip(" \t")
        if re.search(r":[ \t]", text) or text.endswith(":"):
            self.fail(j, f"plain value {text!r} contains `: ` or ends with `:`, which YAML "
                         "reads as a nested key; quote the value")
        k = self.next_content()
        if k is not None and _indent(self.lines[k]) > col:
            self.fail(k, f"line {self.lines[k].strip()!r} continues the plain value on line "
                         f"{j + self.first_line}; multi-line plain values are not accepted here, quote the "
                         "value or use `|` / `>`")
        return None if text in YAML_NULLS else PlainScalar(text)

    def block_scalar(self, text: str, col: int, j: int) -> str:
        header = BLOCK_HEADER_RE.fullmatch(text)
        flags = header.group(2) if header else ""
        digits = [c for c in flags if c.isdigit()]
        chomp = [c for c in flags if c in "+-"]
        if not header or len(digits) > 1 or len(chomp) > 1:
            self.fail(j, f"block scalar header {text!r} is malformed; write `|` or `>`, "
                         "optionally followed by `-` / `+` and an indent digit")
        content = col + int(digits[0]) if digits else None
        body: list[str] = []
        k = self.i
        while k < len(self.lines):
            raw = self.lines[k]
            if raw.strip(" "):
                if content is None:
                    if _indent(raw) <= col:
                        break
                    content = _indent(raw)
                    if any(len(prev) > content for prev in body):
                        self.fail(k - 1, "block scalar has a leading blank line indented "
                                         "deeper than its first text line")
                if _indent(raw) < content:
                    break
            body.append(raw)
            k += 1
        self.i = k
        lines = [raw[content:] if content is not None and len(raw) > content else "" for raw in body]
        trailing = 0
        while lines and lines[-1] == "":
            lines.pop()
            trailing += 1
        if header.group(1) == "|":
            value = "\n".join(lines)
        else:
            value, prev, breaks = "", None, 0
            for line in lines:
                if not line:
                    breaks += 1
                    continue
                if prev is None:
                    value += "\n" * breaks
                elif line[0] in " \t" or prev[0] in " \t":
                    value += "\n" * (breaks + 1)
                else:
                    value += "\n" * breaks if breaks else " "
                value, prev, breaks = value + line, line, 0
        if chomp == ["-"]:
            return value
        if chomp == ["+"]:
            return value + "\n" * ((1 if lines else 0) + trailing)
        return value + "\n" if lines else ""

    def quoted(self, text: str, col: int, j: int) -> str:
        quote, rest, k = text[0], text[1:], j
        segments = []
        while True:
            decoded, keep, end, escaped_break = self.scan_quoted(quote, rest, k)
            if end is not None:
                segments.append((decoded, len(decoded), False))
                tail = rest[end:]
                break
            segments.append((decoded, keep, escaped_break))
            k += 1
            if k >= len(self.lines):
                self.fail(j, f"quote {quote} is never closed")
            raw = self.lines[k]
            if raw.strip(" \t") and _indent(raw) <= col:
                self.fail(j, f"quote {quote} is never closed before line {k + self.first_line} "
                             f"{raw.strip()!r}; close it, or indent its continuation lines")
            rest = raw.lstrip(" \t")
        if tail.strip(" \t") and not re.match(r"[ \t]+#", tail):
            self.fail(k, f"has text after the closing quote: {tail.strip()!r}")
        self.i = k + 1
        value, breaks, joined = None, 0, False
        last = len(segments) - 1
        for n, (decoded, keep, escaped_break) in enumerate(segments):
            if n != last and not escaped_break:
                decoded = decoded[: max(len(decoded.rstrip(" \t")), keep)]
                if n and not decoded:
                    breaks += 1
                    continue
            if value is None:
                value = decoded
            else:
                value += "\n" * breaks if joined or breaks else " "
                value += decoded
            breaks, joined = 0, escaped_break
        return value

    def scan_quoted(self, quote: str, text: str, k: int):
        out: list[str] = []
        keep, pos = 0, 0
        while pos < len(text):
            char = text[pos]
            if char == quote:
                if quote == "'" and text[pos + 1:pos + 2] == "'":
                    out.append("'")
                    pos += 2
                    keep = len(out)
                    continue
                return "".join(out), keep, pos + 1, False
            if quote == '"' and char == "\\":
                if pos + 1 == len(text):
                    return "".join(out), len(out), None, True
                code = text[pos + 1]
                if code in DQ_ESCAPES:
                    out.append(DQ_ESCAPES[code])
                    pos += 2
                elif code in DQ_HEX_WIDTH:
                    digits = text[pos + 2:pos + 2 + DQ_HEX_WIDTH[code]]
                    if (len(digits) != DQ_HEX_WIDTH[code]
                            or not re.fullmatch(r"[0-9A-Fa-f]+", digits)
                            or int(digits, 16) > 0x10FFFF):
                        self.fail(k, f"has a malformed escape \\{code}{digits} in a double-quoted value")
                    out.append(chr(int(digits, 16)))
                    pos += 2 + len(digits)
                else:
                    self.fail(k, f"has an unknown escape \\{code} in a double-quoted value; "
                                 "write \\\\ for a backslash, or use single quotes")
                keep = len(out)
                continue
            out.append(char)
            pos += 1
            if char not in " \t":
                keep = len(out)
        return "".join(out), keep, None, False


def check_boolean(path: Path, fields: dict, key: str, prefix: str = "") -> None:
    if key in fields:
        value = fields[key]
        if not isinstance(value, PlainScalar) or value not in ("true", "false"):
            raise _CLI_ERROR(f"{path}: {prefix}{key} must be true or false (unquoted), got {value!r}")


def parse_frontmatter(entry: Path) -> dict[str, str]:
    text = entry.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise _CLI_ERROR(f"{entry} missing frontmatter")
    lines = text.split("\n")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        raise _CLI_ERROR(f"{entry}: frontmatter has no closing `---`; {FRONTMATTER_BROKEN}")
    if lines[end] != lines[end].lstrip():
        raise _CLI_ERROR(
            f"{entry}:{end + 1}: frontmatter line `---` is indented, but Claude Code and Codex "
            f"still read it as the closing fence and cut the frontmatter there; reword it; "
            f"{FRONTMATTER_BROKEN}"
        )
    parsed = SkillYamlParser(entry, lines[1:end], frontmatter=True).parse()
    check_boolean(entry, parsed, "disable-model-invocation")
    if "argument-hint" in parsed and not isinstance(parsed["argument-hint"], str):
        raise _CLI_ERROR(f"{entry}: argument-hint must be a string")
    fields = {
        key: value or "" for key, value in parsed.items() if value is None or isinstance(value, str)
    }
    for key in ("name", "description"):
        if not fields.get(key):
            raise _CLI_ERROR(f"{entry} frontmatter missing {key}")
    return fields


def validate_identity(skill: Skill) -> dict[str, str]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", skill.id):
        raise _CLI_ERROR(f"{skill.path}: directory name must be kebab-case")
    if not any(p.name == "SKILL.md" and p.is_file() for p in skill.path.iterdir()):
        raise _CLI_ERROR(f"{skill.path}: SKILL.md missing (case-sensitive)")
    fields = parse_frontmatter(skill.entry_path)
    if fields["name"] != skill.id:
        raise _CLI_ERROR(
            f"{skill.entry_path}: frontmatter name {fields['name']!r} must match "
            f"directory name {skill.id!r} — the name drives the /{skill.plugin}:<name> "
            "invocation, so a mismatch silently renames the skill"
        )
    return fields


INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
MD_LINK_RE = re.compile(r"\]\(([^)\s]+)")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
INLINE_REFERENCE_RE = re.compile(r"`(references/[\w./-]+\.md)`")
SCRIPT_REF_RE = re.compile(r"(?<![\w./-])((?:scripts|schema|evaluations)/[\w./-]+\.(?:py|json|sh))")


def iter_references(skill: Skill):
    for md in sorted(skill.path.rglob("*.md")):
        fence = ""
        for line_no, raw in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            marker = FENCE_RE.match(raw)
            if marker:
                if not fence:
                    fence = marker[1]
                elif marker[1].startswith(fence) and not marker[2].strip():
                    fence = ""
                continue
            targets = [(m, "path") for m in SCRIPT_REF_RE.findall(raw)]
            if not fence:
                prose = INLINE_CODE_RE.sub(" ", raw)
                targets += [(m, "link") for m in MD_LINK_RE.findall(prose)]
                targets += [(m, "path") for m in INLINE_REFERENCE_RE.findall(raw)]

            for target, kind in targets:
                target = target.split("#")[0].strip()
                if not target or "*" in target or "<" in target:
                    continue
                if target.startswith(("http://", "https://", "mailto:", "//")):
                    continue
                base = md.parent if kind == "link" else skill.path
                yield md, line_no, target, base / target


def validate_references(plugins_dir: Path, skill: Skill) -> None:
    plugin_root = (plugins_dir / skill.plugin).resolve()
    for md, _line_no, target, path in iter_references(skill):
        resolved = path.resolve()
        try:
            resolved.relative_to(plugin_root)
        except ValueError:
            raise _CLI_ERROR(
                f"{md} references {target!r} outside the plugin root "
                f"({plugin_root.name}) — `../` traversal stops working once the "
                "plugin is copied into the cache, so this dies after install"
            ) from None
        if not resolved.exists():
            raise _CLI_ERROR(f"{md} references missing file {target}")


def check_pack_links(root: Path, skill: Skill) -> None:
    base = skill.path.resolve()
    for path in skill.path.rglob("*"):
        if not path.is_symlink():
            if not path.is_dir() and not path.is_file():
                raise _CLI_ERROR(f"cannot pack {skill.qualified}: {path.relative_to(root)} is not a regular file")
            continue
        target = os.readlink(path)
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise _CLI_ERROR(
                f"cannot pack {skill.qualified}: broken symlink {path.relative_to(root)} -> {target}"
            ) from None
        if os.path.isabs(target) or base not in resolved.parents or not resolved.is_file():
            raise _CLI_ERROR(
                f"cannot pack {skill.qualified}: these symlinks are absolute or lead outside "
                f"the skill or to a non-file:\n  {path.relative_to(root)} -> {target}"
            )


def validate_no_private_paths(skill: Skill) -> None:
    for path in skill.path.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for pattern in PRIVATE_PATTERNS:
            if re.search(pattern, text):
                raise _CLI_ERROR(f"{path} contains private-looking content matching {pattern}")


def validate_agent_manifests(skill: Skill, frontmatter: dict[str, str]) -> None:
    agents_dir = skill.path / "agents"
    codex = agents_dir / "openai.yaml"
    manual_only = frontmatter.get("disable-model-invocation") == "true"
    manifests = sorted(agents_dir.glob("*.yaml"))
    if manual_only and (codex not in manifests or not codex.is_file()):
        raise _CLI_ERROR(f"{codex} required when SKILL.md sets disable-model-invocation: true")

    required = ("default_prompt", "display_name", "short_description")
    for manifest in manifests:
        lines = manifest.read_text(encoding="utf-8").splitlines()
        data = SkillYamlParser(manifest, lines).parse()
        interface = data.get("interface")
        if not isinstance(interface, dict):
            raise _CLI_ERROR(f"{manifest}: interface must be a mapping")
        missing = [key for key in required
                   if not isinstance(interface.get(key), str) or not interface[key].strip()]
        if missing:
            raise _CLI_ERROR(f"{manifest} missing interface field(s): {', '.join(missing)}")
        if manifest != codex:
            continue
        policy = data.get("policy", {})
        if not isinstance(policy, dict):
            raise _CLI_ERROR(f"{manifest}: policy must be a mapping")
        check_boolean(manifest, policy, "allow_implicit_invocation", "policy.")
        allow_implicit = policy.get("allow_implicit_invocation", "true")
        if manual_only and allow_implicit != "false":
            raise _CLI_ERROR(
                f"{manifest}: policy.allow_implicit_invocation must be false "
                "when SKILL.md sets disable-model-invocation: true"
            )
        if not manual_only and allow_implicit == "false":
            raise _CLI_ERROR(
                f"{manifest}: policy.allow_implicit_invocation is false "
                "without disable-model-invocation: true in SKILL.md"
            )


def validate_skill(plugins_dir: Path, skill: Skill, quiet: bool = False) -> None:
    frontmatter = validate_identity(skill)
    validate_references(plugins_dir, skill)
    validate_no_private_paths(skill)
    validate_agent_manifests(skill, frontmatter)
    if not quiet:
        print(f"Skill {skill.qualified}: OK")


def plugin_version(plugins_dir: Path, plugin_name: str) -> str:
    manifest = plugins_dir / plugin_name / ".claude-plugin" / "plugin.json"
    try:
        return str(json.loads(manifest.read_text(encoding="utf-8")).get("version", "0.0.0"))
    except (OSError, json.JSONDecodeError):
        return "0.0.0"


def _git_files(directory: Path, *options: str) -> list[Path]:
    outer = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    env = {key: value for key, value in os.environ.items() if key not in outer}
    try:
        listed = subprocess.run(
            ["git", "-C", str(directory), "ls-files", "-z", *options],
            capture_output=True, env=env,
        )
    except FileNotFoundError:
        raise _CLI_ERROR(
            "cannot pack: git is not on PATH, and it is needed to tell "
            "version-controlled files from local ones"
        ) from None
    if listed.returncode != 0:
        detail = os.fsdecode(listed.stderr).strip()
        raise _CLI_ERROR(f"cannot list tracked files under {directory}: {detail}")
    return [Path(os.fsdecode(raw)) for raw in listed.stdout.split(b"\0") if raw]


def in_git_checkout(root: Path) -> bool:
    resolved = root.resolve()
    return any((parent / ".git").exists() for parent in (resolved, *resolved.parents))


def pack_files(root: Path, plugins_dir: Path, skill: Skill) -> tuple[dict[Path, Path], list[Path]]:
    parent = root
    for part in skill.path.relative_to(root).parts:
        parent = parent / part
        if parent.is_symlink():
            raise _CLI_ERROR(f"cannot pack {skill.qualified}: {parent.relative_to(root)} is a symlink")

    untracked: list[Path] = []
    if in_git_checkout(root):
        names = _git_files(skill.path)
        if not names:
            raise _CLI_ERROR(
                f"cannot pack {skill.qualified}: no tracked files under "
                f"{skill.path.relative_to(root)}/; run git add on it first"
            )
        untracked = _git_files(skill.path, "--others", "--exclude-standard")
    else:
        names = [path.relative_to(skill.path) for path in skill.path.rglob("*")]

    def visible(relative: Path) -> bool:
        return not any(part.startswith(".") for part in relative.parts)

    candidates = {name: skill.path / name for name in sorted(set(names)) if visible(name)}
    problems = [f"  {path.relative_to(root)}" for name, path in candidates.items()
                if any((skill.path / p).is_symlink() for p in reversed(name.parents))]
    if problems:
        raise _CLI_ERROR(
            f"cannot pack {skill.qualified}: these files are behind a symlinked directory:\n"
            + "\n".join(problems)
        )
    check_pack_links(root, skill)
    files = {name: path for name, path in candidates.items() if path.is_file()}
    packed = {path.resolve() for path in files.values() if not path.is_symlink()}

    problems = [
        f"  {path.relative_to(root)} -> {os.readlink(path)}"
        for path in files.values() if path.is_symlink() and path.resolve() not in packed
    ]
    if problems:
        raise _CLI_ERROR(
            f"cannot pack {skill.qualified}: these symlinks do not lead to a file in the archive "
            "(hidden, untracked, missing, or a directory):\n" + "\n".join(problems)
        )

    validate_skill(plugins_dir, skill, quiet=True)
    if Path("SKILL.md") not in files:
        raise _CLI_ERROR(f"cannot pack {skill.qualified}: SKILL.md would be left out of the archive")

    documents = set(files.values())
    holds = documents | {p for path in documents for p in path.parents}
    broken = []
    problems = []
    for md, line_no, target, path in iter_references(skill):
        reference = Path(os.path.normpath(path))
        detail = f"  {md.relative_to(root)}:{line_no}: {target}"
        if Path(target).is_absolute() or not reference.is_relative_to(skill.path):
            broken.append(detail)
        elif md in documents and reference not in holds:
            problems.append(detail)
    if broken:
        raise _CLI_ERROR(
            f"cannot pack {skill.qualified}: the archive holds only "
            f"{skill.path.relative_to(root)}/, so these references would be dead in it:\n"
            + "\n".join(broken)
        )
    if problems:
        raise _CLI_ERROR(
            f"cannot pack {skill.qualified}: these references lead to files left out of the archive "
            "(hidden, or not tracked by git; run git add if they belong to the skill):\n"
            + "\n".join(problems)
        )
    return files, sorted(filter(visible, untracked))


def write_normalized_tar(archive_base: Path, root: Path) -> Path:
    archive_path = Path(str(archive_base) + ".tar.gz")
    with tarfile.open(archive_path, "w:gz") as archive:
        for path in sorted(root.rglob("*")):
            info = archive.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            if info.isfile():
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
    return archive_path


def run_skill_pack(root: Path, plugins_dir: Path, args) -> None:
    if args.all and args.skill_ids:
        raise _CLI_ERROR("use either skill ids or --all, not both")
    if args.all:
        skills = discover_skills(plugins_dir)
    elif args.skill_ids:
        skills = []
        for skill_id in [s.strip() for s in args.skill_ids.split(",") if s.strip()]:
            skills.extend(resolve_skills(plugins_dir, skill_id, False))
    else:
        raise _CLI_ERROR("skill pack requires a skill id, comma-separated ids, or --all")

    contents = []
    for skill in skills:
        contents.append((skill, *pack_files(root, plugins_dir, skill)))

    license_path = root / "LICENSE"
    if license_path.is_symlink() or not license_path.is_file():
        raise _CLI_ERROR("cannot pack: repository LICENSE must be a regular file, not a symlink")
    if in_git_checkout(root) and Path("LICENSE") not in _git_files(root, "--", "LICENSE"):
        raise _CLI_ERROR("cannot pack: repository LICENSE must be tracked by git")

    package_dir = root / "dist" / "skills"
    for directory in (package_dir.parent, package_dir):
        if directory.is_symlink():
            raise _CLI_ERROR(f"cannot pack: {directory.relative_to(root)} is a symlink")
    for skill, files, untracked in contents:
        for path in untracked:
            _eprint(f"note: not packed, untracked: {(skill.path / path).relative_to(root)}")
        version = plugin_version(plugins_dir, skill.plugin)
        archive_base = package_dir / f"{skill.id}-{version}"
        if args.dry_run:
            print(f"[dry-run] create archive {archive_base}.tar.gz")
            print(f"[dry-run] create archive {archive_base}.zip")
            continue
        package_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=package_dir) as staging:
            stage_root = Path(staging) / "contents"
            stage_skill = stage_root / skill.path.name
            for relative, source in files.items():
                destination = stage_skill / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            shutil.copy2(license_path, stage_root / "LICENSE")
            built = Path(staging) / archive_base.name
            for archive in (
                write_normalized_tar(built, stage_root),
                Path(shutil.make_archive(str(built), "zip", root_dir=stage_root)),
            ):
                destination = package_dir / archive.name
                os.replace(archive, destination)
                print(f"Packed {skill.id} {version}: {destination}")


def run_skill_new(root: Path, plugins_dir: Path, args) -> None:
    skill_id = args.skill_id
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", skill_id):
        raise _CLI_ERROR("skill id must be kebab-case: lowercase letters, digits, and hyphens")
    template_dir = root / "templates" / f"skill-{args.template}"
    if not template_dir.exists():
        raise _CLI_ERROR(f"unknown template: {args.template}")
    plugin_dir = plugins_dir / args.plugin
    if not (plugin_dir / ".claude-plugin" / "plugin.json").exists():
        known = ", ".join(sorted(p.name for p in plugins_dir.iterdir() if p.is_dir()))
        raise _CLI_ERROR(f"unknown plugin: {args.plugin}; known: {known}")
    dest_dir = plugin_dir / "skills" / skill_id
    if dest_dir.exists() and not args.force:
        raise _CLI_ERROR(f"{dest_dir} already exists; use --force to replace it")
    if dest_dir.exists():
        shutil.rmtree(dest_dir)

    title = " ".join(part.capitalize() for part in skill_id.split("-"))
    values = {"skill_id": skill_id, "skill_name": title, "skill_key": skill_id.replace("-", "_")}
    for src in sorted(template_dir.rglob("*")):
        if src.is_dir():
            continue
        rel = Template(str(src.relative_to(template_dir))).safe_substitute(values)
        dest = dest_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            Template(src.read_text(encoding="utf-8")).safe_substitute(values), encoding="utf-8"
        )
        shutil.copymode(src, dest)
    print(f"Created skill {skill_id} at {dest_dir}")
    print("同 plugin 内加 skill 不用改 marketplace 清单，发版时同步升 lib/_version.py 与三份 plugin.json 的 version。下一步：编辑 SKILL.md、references、tests，然后跑：")
    print(f"  ./bin/devflow-cli repo validate {skill_id}")


def _read_json_object(path: Path, label: str) -> dict:
    if not path.is_file():
        raise _CLI_ERROR(f"{label} missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _CLI_ERROR(f"{label} is malformed JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise _CLI_ERROR(f"{label} must contain a JSON object")
    return payload


def _validate_codex_manifest(plugin_dir: Path, manifest: dict) -> None:
    for field in ("name", "version", "description"):
        if not isinstance(manifest.get(field), str) or not manifest[field].strip():
            raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin field {field!r} must be non-empty")

    author = manifest.get("author")
    if not isinstance(author, dict) or not isinstance(author.get("name"), str) or not author["name"].strip():
        raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin author.name must be non-empty")

    interface = manifest.get("interface")
    if not isinstance(interface, dict):
        raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin interface must be an object")
    required = ("displayName", "shortDescription", "longDescription", "developerName", "category")
    missing = [
        field for field in required
        if not isinstance(interface.get(field), str) or not interface[field].strip()
    ]
    if missing:
        raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin interface missing field(s): {', '.join(missing)}")

    capabilities = interface.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities or not all(
        isinstance(value, str) and value.strip() for value in capabilities
    ):
        raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin interface.capabilities must be non-empty strings")

    prompts = interface.get("defaultPrompt", interface.get("default_prompt"))
    if not isinstance(prompts, list) or not 1 <= len(prompts) <= 3 or not all(
        isinstance(value, str) and value.strip() for value in prompts
    ):
        raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin interface.defaultPrompt must contain 1-3 prompts")

    for field in ("skills",):
        raw = manifest.get(field)
        if raw is None:
            continue
        if not isinstance(raw, str) or not raw.startswith("./"):
            raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin {field} must be a ./ relative path")
        target = (plugin_dir / raw).resolve()
        try:
            target.relative_to(plugin_dir.resolve())
        except ValueError:
            raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin {field} escapes the plugin root") from None
        if not target.exists():
            raise _CLI_ERROR(f"{plugin_dir}: .codex-plugin {field} points to missing {raw}")

    for field in ("composerIcon", "logo", "logoDark"):
        raw = interface.get(field)
        if raw is None:
            continue
        if not isinstance(raw, str) or not raw.startswith("./"):
            raise _CLI_ERROR(f"{plugin_dir}: interface.{field} must be a ./ relative path")
        target = (plugin_dir / raw).resolve()
        try:
            target.relative_to(plugin_dir.resolve())
        except ValueError:
            raise _CLI_ERROR(f"{plugin_dir}: interface.{field} escapes the plugin root") from None
        if not target.is_file():
            raise _CLI_ERROR(f"{plugin_dir}: interface.{field} points to missing {raw}")


_ANTIGRAVITY_FIELDS = {
    "name", "displayName", "version", "description", "logo", "suggestedPrompts",
    "author", "homepage", "repository", "disabled",
}
_LOGO_SUFFIXES = (".png", ".svg", ".jpg", ".jpeg", ".webp")


def _validate_antigravity_manifest(plugin_dir: Path, manifest: dict) -> None:
    location = plugin_dir / ".antigravity-plugin" / "plugin.json"
    unknown = manifest.keys() - _ANTIGRAVITY_FIELDS
    if unknown:
        raise _CLI_ERROR(f"{location}: unknown top-level field(s): {', '.join(sorted(unknown))}")
    for field in ("name", "version", "description"):
        if not isinstance(manifest.get(field), str) or not manifest[field].strip():
            raise _CLI_ERROR(f"{location}: field {field!r} must be a non-empty string")
    if manifest.get("disabled") is True:
        raise _CLI_ERROR(f"{location}: plugin must be enabled by default")

    author = manifest.get("author")
    author_name = author.get("name") if isinstance(author, dict) else author
    if not isinstance(author_name, str) or not author_name.strip():
        raise _CLI_ERROR(f"{location}: author must be a non-empty string or an object with a name")

    if "logo" in manifest:
        logo = manifest["logo"]
        if not isinstance(logo, str) or not logo.strip() or logo.startswith(("./", "/", "http://", "https://")):
            raise _CLI_ERROR(f"{location}: logo must be a relative path without a ./ prefix")
        if not logo.endswith(_LOGO_SUFFIXES):
            raise _CLI_ERROR(f"{location}: logo must end in one of {', '.join(_LOGO_SUFFIXES)}")
        target = (plugin_dir / logo).resolve()
        if not target.is_relative_to(plugin_dir.resolve()):
            raise _CLI_ERROR(f"{location}: logo escapes the plugin root")
        if not target.is_file():
            raise _CLI_ERROR(f"{location}: logo points to missing file {logo!r}")

    if "suggestedPrompts" in manifest:
        prompts = manifest["suggestedPrompts"]
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 3 or not all(
            isinstance(prompt, str) and prompt.strip() for prompt in prompts
        ):
            raise _CLI_ERROR(f"{location}: suggestedPrompts must contain 1-3 non-empty strings")


def validate_plugin_manifests(
    root: Path, plugins_dir: Path, marketplace_path: Path, *, quiet: bool = False
) -> List[str]:
    plugin_dirs = sorted(path for path in plugins_dir.iterdir() if path.is_dir())
    if not plugin_dirs:
        raise _CLI_ERROR(f"no plugins found under {plugins_dir}")

    marketplace = _read_json_object(marketplace_path, "marketplace manifest")
    entries = marketplace.get("plugins")
    if not isinstance(entries, list):
        raise _CLI_ERROR(f"{marketplace_path}: plugins must be an array")
    marketplace_names: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _CLI_ERROR(f"{marketplace_path}: every plugin entry must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise _CLI_ERROR(f"{marketplace_path}: plugin entry has no name")
        marketplace_names.append(name)
        expected_source = f"./plugins/{name}"
        if entry.get("source") != expected_source:
            raise _CLI_ERROR(f"{marketplace_path}: {name} source must be {expected_source!r}")
        if entry.get("defaultEnabled") is False:
            raise _CLI_ERROR(f"{marketplace_path}: {name} must be enabled by default")
    if len(marketplace_names) != len(set(marketplace_names)):
        raise _CLI_ERROR(f"{marketplace_path}: duplicate plugin names")

    directory_names = [path.name for path in plugin_dirs]
    if sorted(marketplace_names) != directory_names:
        raise _CLI_ERROR(
            f"{marketplace_path}: entries {sorted(marketplace_names)!r} do not match "
            f"plugin directories {directory_names!r}"
        )

    version_file = root / "lib" / "_version.py"
    cli_version: str | None = None
    if version_file.is_file():
        match = re.search(
            r'^VERSION\s*=\s*["\']([^"\']+)["\']',
            version_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if not match:
            raise _CLI_ERROR(f"{version_file}: missing VERSION = '...'")
        cli_version = match.group(1)

    validated_plugins: List[str] = []
    for plugin_dir in plugin_dirs:
        claude_manifest = plugin_dir / ".claude-plugin" / "plugin.json"
        codex_manifest = plugin_dir / ".codex-plugin" / "plugin.json"
        antigravity_manifest = plugin_dir / ".antigravity-plugin" / "plugin.json"
        claude = _read_json_object(claude_manifest, "Claude plugin manifest")
        codex = _read_json_object(codex_manifest, "Codex plugin manifest")
        antigravity = _read_json_object(antigravity_manifest, "Antigravity plugin manifest")
        for field in ("name", "version", "description"):
            if not isinstance(claude.get(field), str) or not claude[field].strip():
                raise _CLI_ERROR(f"{plugin_dir}: .claude-plugin field {field!r} must be non-empty")
            for path, manifest in ((codex_manifest, codex), (antigravity_manifest, antigravity)):
                if claude[field] != manifest.get(field):
                    raise _CLI_ERROR(
                        f"{plugin_dir}: {field} differs between .claude-plugin and "
                        f"{path.parent.name} manifests: {claude[field]!r} vs {manifest.get(field)!r}"
                    )
        if cli_version is not None and claude["version"] != cli_version:
            raise _CLI_ERROR(
                f"{plugin_dir}: plugin version {claude['version']!r} differs from "
                f"lib/_version.py ({cli_version!r})"
            )
        if claude["name"] != plugin_dir.name:
            raise _CLI_ERROR(f"{plugin_dir}: manifest name {claude['name']!r} must match directory name")
        if claude.get("defaultEnabled") is False or codex.get("defaultEnabled") is False:
            raise _CLI_ERROR(f"{plugin_dir}: plugin must be enabled by default")
        _validate_codex_manifest(plugin_dir, codex)
        _validate_antigravity_manifest(plugin_dir, antigravity)
        validated_plugins.append(str(claude.get("name")))
        if not quiet:
            print(f"Plugin {claude.get('name')}: Claude/Codex/Antigravity manifests agree")
    return validated_plugins


def run_skill_validate(root: Path, plugins_dir: Path, marketplace_path: Path, args) -> None:
    as_json = bool(getattr(args, "json", False))
    skills = resolve_skills(plugins_dir, args.skill_id, args.all)
    if as_json:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            for skill in skills:
                validate_skill(plugins_dir, skill)
        plugins = validate_plugin_manifests(root, plugins_dir, marketplace_path, quiet=True) if args.all else []
        print(json.dumps({
            "ok": True,
            "total_skills": len(skills),
            "skills": [s.qualified for s in skills],
            "plugins": plugins,
        }, ensure_ascii=False, indent=2))
        return
    for skill in skills:
        validate_skill(plugins_dir, skill)
    if args.all:
        validate_plugin_manifests(root, plugins_dir, marketplace_path)
        print(f"\n{len(skills)} skills OK")


# --------------------------------------------------------------------------
# Personal skills inspection (`skill list`) & syncing (`skill sync`)
# --------------------------------------------------------------------------

def personal_skill_dirs() -> dict[str, Path]:
    home = Path.home()
    agents_dir = Path(os.environ.get("AGENTS_SKILLS_DIR") or (home / ".agents" / "skills"))
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude")) / "skills"
    gemini_base = Path(os.environ.get("ANTIGRAVITY_GEMINI_DIR") or (home / ".gemini"))
    antigravity_dir = gemini_base / "config" / "skills"
    return {
        "shared": agents_dir,
        "claude": claude_dir,
        "antigravity": antigravity_dir,
    }


def _is_valid_skill_dir(path: Path) -> bool:
    try:
        return not path.name.startswith(".") and path.is_dir() and (path / "SKILL.md").is_file()
    except OSError:
        return False


def _short_path(path: Path) -> str:
    home = Path.home()
    try:
        if path.is_relative_to(home):
            return str(Path("~") / path.relative_to(home))
    except ValueError:
        pass
    return str(path)


def inspect_personal_skills() -> dict:
    """只读扫描本机跨三端个人 skill，供 `skill list` 与 `doctor` 共用。"""
    dirs = personal_skill_dirs()
    shared_dir = dirs["shared"]
    claude_dir = dirs["claude"]
    antigravity_dir = dirs["antigravity"]

    norm_shared = Path(os.path.normpath(str(shared_dir.absolute())))

    shared_skills: dict[str, dict] = {}
    if shared_dir.is_dir():
        for entry in sorted(shared_dir.iterdir()):
            if _is_valid_skill_dir(entry):
                target = os.readlink(entry) if entry.is_symlink() else None
                shared_skills[entry.name] = {"path": str(entry), "symlink_target": target}

    claude_entries: dict[str, dict] = {}
    stale_links: List[str] = []
    broken_links: List[str] = []
    conflicts: List[str] = []

    if claude_dir.is_dir():
        for entry in sorted(claude_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                raw = Path(os.readlink(entry))
                immediate = Path(os.path.normpath(str(entry.parent / raw)))
                managed = immediate.parent == norm_shared
                valid_target = _is_valid_skill_dir(entry)
                if managed:
                    if entry.name in shared_skills and immediate == norm_shared / entry.name:
                        status = "synced"
                    else:
                        status = "stale-link"
                        stale_links.append(entry.name)
                elif not valid_target:
                    status = "broken-link"
                    broken_links.append(entry.name)
                else:
                    status = "external-link"
                    if entry.name in shared_skills:
                        conflicts.append(entry.name)
                claude_entries[entry.name] = {
                    "kind": status,
                    "path": str(entry),
                    "target": str(raw),
                    "valid": valid_target,
                }
            else:
                valid_dir = _is_valid_skill_dir(entry)
                if entry.name in shared_skills:
                    conflicts.append(entry.name)
                claude_entries[entry.name] = {
                    "kind": "local" if valid_dir else "non-skill",
                    "path": str(entry),
                    "target": None,
                    "valid": valid_dir,
                }

    antigravity_only: dict[str, dict] = {}
    if antigravity_dir.is_dir():
        for entry in sorted(antigravity_dir.iterdir()):
            if _is_valid_skill_dir(entry):
                antigravity_only[entry.name] = {
                    "path": str(entry),
                    "symlink_target": os.readlink(entry) if entry.is_symlink() else None,
                }

    pending_sync = sorted(
        name for name in shared_skills
        if name not in claude_entries or claude_entries[name]["kind"] == "stale-link"
    )

    all_names = sorted(set(shared_skills) | set(claude_entries) | set(antigravity_only))
    items = []
    non_skills = []
    for name in all_names:
        in_shared = name in shared_skills
        c_info = claude_entries.get(name)
        in_antigravity_local = name in antigravity_only

        # Claude 目录下的非 skill 文件/目录，若未与共享 skill 冲突则单独归类，不计入 skill 总数
        if c_info and c_info["kind"] == "non-skill" and not in_shared and not in_antigravity_local:
            non_skills.append({"name": name, "path": c_info["path"]})
            continue

        claude_vis = bool(c_info and c_info["valid"])
        codex_vis = in_shared
        antigravity_vis = in_shared or in_antigravity_local

        notes = []
        if c_info:
            if c_info["kind"] == "synced":
                notes.append("synced")
            elif c_info["kind"] == "stale-link":
                notes.append("stale-link")
            elif c_info["kind"] == "broken-link":
                notes.append("broken-link")
            elif c_info["kind"] == "external-link":
                notes.append("conflict (external link)" if in_shared else "claude external-link")
            elif c_info["kind"] == "local":
                notes.append("conflict (claude local)" if in_shared else "claude-only")
            else:
                notes.append("conflict (non-skill)" if in_shared else "non-skill")
        elif in_shared:
            notes.append("pending sync -> claude")
        if in_antigravity_local and in_shared:
            notes.append("antigravity overrides ~/.agents")
        elif in_antigravity_local and not in_shared and not c_info:
            notes.append("antigravity-only")

        sources = []
        if in_shared:
            sources.append(shared_skills[name]["path"])
        if c_info and c_info["kind"] != "synced":
            sources.append(c_info["path"])
        if in_antigravity_local:
            sources.append(antigravity_only[name]["path"])

        items.append({
            "name": name,
            "claude": claude_vis,
            "codex": codex_vis,
            "antigravity": antigravity_vis,
            "in_shared": in_shared,
            "claude_status": c_info["kind"] if c_info else ("missing" if in_shared else "absent"),
            "in_antigravity_config": in_antigravity_local,
            "notes": notes,
            "sources": sources,
        })

    return {
        "directories": {k: str(v) for k, v in dirs.items()},
        "skills": items,
        "non_skills": non_skills,
        "summary": {
            "total": len(items),
            "shared_count": len(shared_skills),
            "pending_sync": pending_sync,
            "stale_links": sorted(stale_links),
            "conflicts": sorted(set(conflicts)),
            "broken_links": sorted(broken_links),
        },
    }


def _cell_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(width - _cell_width(text), 0)


def run_skill_list(plugins_dir: Optional[Path], args) -> None:
    data = inspect_personal_skills()
    repo_skills = []
    if plugins_dir is not None and plugins_dir.is_dir():
        for sk in discover_skills(plugins_dir):
            repo_skills.append({"name": sk.id, "plugin": sk.plugin, "path": str(sk.path)})
    if args.json:
        payload = {**data, "repo_plugin_skills": repo_skills}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    c = styler(color_enabled())
    items = data["skills"]
    summary = data["summary"]
    dirs = data["directories"]

    print(
        f"{c('1', '本机个人 Skill')}  "
        + c("2", f"共享 {_short_path(Path(dirs['shared']))} · "
                 f"Claude {_short_path(Path(dirs['claude']))} · "
                 f"Antigravity {_short_path(Path(dirs['antigravity']))}")
    )
    print(c("2", "─" * 78))
    if not items:
        print(c("2", "  （未发现任何本机个人 skill）"))
    else:
        name_w = max(max(_cell_width(it["name"]) for it in items), 12) + 2
        header = (
            f"  {c('2', _pad('名称', name_w))}"
            f"{c(agent_color('claude'), _pad('claude', 8))}"
            f"{c(agent_color('codex'), _pad('codex', 8))}"
            f"{c(agent_color('antigravity'), _pad('antigravity', 13))}"
            f"{c('2', '状态')}"
        )
        print(header)
        for it in items:
            def _mark(ok: bool, agent: str, width: int) -> str:
                sym = "✓" if ok else "·"
                styled = c(agent_color(agent), sym) if ok else c("2", sym)
                return styled + " " * (width - 1)

            note_str = "；".join(it["notes"])
            if any(k in note_str for k in ("conflict", "broken", "stale")):
                note_styled = c(WARN_COLOR, note_str)
            elif "pending" in note_str:
                note_styled = c(ALERT_COLOR, note_str)
            else:
                note_styled = c("2", note_str)
            print(
                f"  {_pad(it['name'], name_w)}"
                f"{_mark(it['claude'], 'claude', 8)}"
                f"{_mark(it['codex'], 'codex', 8)}"
                f"{_mark(it['antigravity'], 'antigravity', 13)}"
                f"{note_styled}"
            )

    if repo_skills:
        names = ", ".join(s["name"] for s in repo_skills)
        print()
        print(f"{c('1', 'devflow 插件内置 Skill')}（{len(repo_skills)}）：{c('2', names)}")

    needs_sync = summary["pending_sync"] or summary["stale_links"]
    if needs_sync or summary["conflicts"] or summary["broken_links"]:
        print()
        skill_hints: List[SessionHint] = []
        if needs_sync:
            pending_n = len(summary["pending_sync"])
            stale_n = len(summary["stale_links"])
            skill_hints.append(SessionHint(
                "diagnostic",
                f"预览同步 ({pending_n}待同步/{stale_n}过期)",
                command="devflow-cli skill sync --dry-run",
            ))
            skill_hints.append(SessionHint(
                "action",
                "执行软链同步",
                command="devflow-cli skill sync",
            ))
        if skill_hints:
            for line in render_quick_commands(skill_hints, c, width=terminal_width()):
                print(line)
        if summary["conflicts"]:
            print(f"  {c(WARN_COLOR, '!')} {c('2', 'Claude 本地存在同名冲突：' + ', '.join(summary['conflicts']))}")
        if summary["broken_links"]:
            print(f"  {c(WARN_COLOR, '!')} {c('2', 'Claude 存在失效外部软链：' + ', '.join(summary['broken_links']))}")


def run_skill_sync(args) -> None:
    source_dir = Path(os.environ.get("AGENTS_SKILLS_DIR") or (Path.home() / ".agents" / "skills"))
    target_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "skills"
    as_json = bool(getattr(args, "json", False))
    if not source_dir.is_dir():
        if as_json:
            print(json.dumps({
                "dry_run": bool(args.dry_run),
                "source_exists": False,
                "source_dir": str(source_dir),
                "target_dir": str(target_dir),
                "linked": [], "removed": [], "unchanged": [], "skipped": [],
            }, ensure_ascii=False, indent=2))
        else:
            print(f"{source_dir} 不存在，跳过")
        return

    norm_source = Path(os.path.normpath(str(source_dir.absolute())))
    target_dir = target_dir.absolute()
    valid_sources = {
        p.name for p in sorted(source_dir.iterdir())
        if not p.name.startswith(".") and p.is_dir() and (p / "SKILL.md").is_file()
    }
    unchanged = set()
    removed = set()
    if target_dir.is_dir():
        for dest in sorted(target_dir.iterdir()):
            if not dest.is_symlink():
                continue
            raw = Path(os.readlink(dest))
            immediate_target = Path(os.path.normpath(str(dest.parent / raw)))
            if immediate_target.parent != norm_source:
                continue
            if dest.name in valid_sources and immediate_target == norm_source / dest.name:
                unchanged.add(dest.name)
                continue
            if args.dry_run:
                if not as_json:
                    print(f"[dry-run] remove {dest} -> {immediate_target}")
            else:
                dest.unlink()
            removed.add(dest.name)

    linked_names: List[str] = []
    skipped_names: List[str] = []
    for name in sorted(valid_sources - unchanged):
        dest = target_dir / name
        expected = norm_source / name
        if name not in removed and (dest.exists() or dest.is_symlink()):
            if not as_json:
                print(f"warning: skipped {dest} (already exists and does not point to {expected})")
            skipped_names.append(name)
            continue
        if args.dry_run:
            if not as_json:
                print(f"[dry-run] link {dest} -> {expected}")
        else:
            target_dir.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(expected)
        linked_names.append(name)

    if as_json:
        print(json.dumps({
            "dry_run": bool(args.dry_run),
            "source_exists": True,
            "source_dir": str(norm_source),
            "target_dir": str(target_dir),
            "linked": linked_names,
            "removed": sorted(removed),
            "unchanged": sorted(unchanged),
            "skipped": skipped_names,
        }, ensure_ascii=False, indent=2))
        return

    prefix = "[dry-run] " if args.dry_run else ""
    print(f"{prefix}skill sync: linked={len(linked_names)} removed={len(removed)} "
          f"unchanged={len(unchanged)} skipped={len(skipped_names)} ({target_dir} ← {norm_source})")


def configure_error(cli_error) -> None:
    global _CLI_ERROR
    _CLI_ERROR = cli_error
