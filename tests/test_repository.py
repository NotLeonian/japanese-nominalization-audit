import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import unicodedata
import unittest
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager
from dataclasses import dataclass
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from pathlib import Path, PurePath, PureWindowsPath
from stat import S_ISDIR, S_ISLNK, S_ISREG
from tempfile import TemporaryDirectory, TemporaryFile
from typing import IO, ClassVar
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, unquote_to_bytes, urlsplit

from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin

ROOT = Path(__file__).resolve().parents[1]
NAME = "japanese-nominalization-audit"
PLUGIN_ROOT = ROOT / "plugin"
SKILL = PLUGIN_ROOT / "skills" / NAME
POSIX_INSTALL_SHELL = "/bin/sh"
INSTALLATION_TIMEOUT = 10
WINDOWS_SHELL_PATTERNS = ("MINGW*", "MSYS*", "CYGWIN*", "*_NT-*")
STANDALONE_INSTALL = f"""\
case "$(uname -s)" in
  {"|".join(WINDOWS_SHELL_PATTERNS)})
    echo "Use the Codex plugin on Windows." >&2
    false
    ;;
  *) true ;;
esac &&
case "${{HOME-}}" in
  /*)
    skill="$PWD/{SKILL.relative_to(ROOT).as_posix()}"
    test -f "$skill/SKILL.md" &&
      test -f "$skill/agents/openai.yaml" &&
      mkdir -p "$HOME/.agents/skills" &&
      ln -s "$skill" "$HOME/.agents/skills/"
    ;;
  *)
    echo "HOME must be an absolute path." >&2
    false
    ;;
esac"""
PLUGIN_MANIFEST_PATH = PLUGIN_ROOT / ".codex-plugin" / "plugin.json"
MARKETPLACE_PATH = ROOT / ".agents" / "plugins" / "marketplace.json"
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT_PATH = ROOT / "tests" / "pyproject.toml"
REQUIREMENTS_PATH = ROOT / "tests" / "requirements.txt"
SKILL_AGENT_CONFIG_PATH = SKILL / "agents/openai.yaml"
TEST_COMMAND = "python -B -m unittest discover -s tests -p 'test_*.py' -v"
TEST_DEPENDENCY_COMMAND = (
    "python -m pip install --disable-pip-version-check -r tests/requirements.txt"
)
PYTHON_CHECK_COMMANDS = (
    "ruff format --check --config tests/pyproject.toml tests/test_repository.py",
    "ruff check --config tests/pyproject.toml tests/test_repository.py",
    "mypy --config-file tests/pyproject.toml tests/test_repository.py",
    "pyright --project tests/pyproject.toml tests/test_repository.py",
)
SUPPORTED_CI_RUNNERS = ("windows-latest", "macos-latest", "ubuntu-latest")
MARKDOWN_DOCUMENT_SUFFIXES = frozenset({".md", ".markdown"})
GITHUB_SOURCE_LINE_FRAGMENT_PATTERN = re.compile(r"L([0-9]+)(?:-L([0-9]+))?\Z")

NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
SEMVER_PATTERN = re.compile(
    r"(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z"
)
SKILL_VERSION_PATTERN = re.compile(r'^metadata:\n  version: "([^"]+)"$', re.MULTILINE)
JAPANESE_CHARACTER_PATTERN = re.compile(r"[ぁ-んァ-ヶ一-龠々]")
HIRAGANA_PATTERN = re.compile(r"[ぁ-ん]")
YAML_NON_STRING_SCALARS = {
    "~",
    "false",
    "n",
    "no",
    "null",
    "off",
    "on",
    "true",
    "y",
    "yes",
}


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_json(path):
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=reject_duplicate_keys,
    )


def iter_string_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from iter_string_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_string_values(child)


def fixture_git_env() -> dict[str, str]:
    """Keep global and system config, but prevent hooks from redirecting Git."""
    config = {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("GIT_") or name in config
    }


def init_fixture_repository(root: Path) -> None:
    """Keep Git templates and global ignore patterns out of test fixtures."""
    env = fixture_git_env()
    subprocess.run(
        ["git", "init", "--quiet", "--template="], cwd=root, env=env, check=True
    )
    excludes = root / ".git" / "empty-excludes"
    excludes.touch()
    subprocess.run(
        ["git", "config", "--local", "core.excludesFile", excludes.as_posix()],
        cwd=root,
        env=env,
        check=True,
    )


def link_comparison_path(path: PurePath) -> PurePath:
    """Match Windows drive and UNC prefixes without collapsing symlinks or '..'."""
    if isinstance(path, PureWindowsPath) and path.drive.startswith("\\\\?\\"):
        name = str(path).removeprefix("\\\\?\\")
        drive, _, rest = name.partition("\\")
        if drive.upper() == "UNC":
            return PureWindowsPath("\\\\" + rest)
        if re.fullmatch("[A-Za-z]:", drive):
            return PureWindowsPath(name)
    return path


def links_are_listed(
    path: Path, root: Path, listed: set[Path], directories: set[Path]
) -> bool:
    """Check each component without following an unchecked symlink."""
    # Strings are path components. A Path marks the end of a symlink's target.
    pending: deque[str | Path] = deque(path.relative_to(root).parts)
    destinations: dict[Path, Path | None] = {}
    current = root
    while pending:
        part = pending.popleft()
        if isinstance(part, Path):
            destinations[part] = current
            continue
        if current not in directories:
            return False
        if part == "..":
            if current == root:
                return False
            current = current.parent
            continue

        child = current / part
        if child not in listed and child not in directories:
            return False
        if child in destinations:
            destination = destinations[child]
            if destination is None:  # A cycle in the current expansion.
                return False
            current = destination
            continue
        mode = child.lstat().st_mode
        if not S_ISLNK(mode):
            if S_ISDIR(mode):
                if child not in directories or child.is_junction():
                    return False
            elif child not in listed or not S_ISREG(mode):
                return False
            current = child
            continue
        if child not in listed:
            return False
        target = link_comparison_path(child.readlink())
        if target.is_absolute():
            base = link_comparison_path(root)
            if not target.is_relative_to(base):
                return False
            current = root
            target = target.relative_to(base)
        elif target.anchor:
            return False
        # Expand the link before processing the rest of the path, including "..".
        destinations[child] = None
        pending.appendleft(child)
        pending.extendleft(reversed(target.parts))
    return True


def git_file_names(root: Path) -> bytes:
    git_environment = {
        **(os.environ if root == ROOT else fixture_git_env()),
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
    }
    git_command = ("git", "-c", "core.fsmonitor=")
    repository_root_result = subprocess.run(
        (*git_command, "rev-parse", "--show-toplevel"),
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        env=git_environment,
    )
    resolved_root = root.resolve()
    repository_root = Path(
        os.fsdecode(repository_root_result.stdout.rstrip(b"\r\n"))
    ).resolve()
    if repository_root != resolved_root:
        raise ValueError(f"{root} must be the root of a Git working tree")

    return subprocess.check_output(
        (*git_command, "ls-files", "--cached", "--others", "--exclude-standard", "-z"),
        cwd=root,
        env=git_environment,
    )


def unusable_git_entry(error: OSError) -> bool:
    """Ignore missing entries and broken paths, but surface access and I/O failures."""
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError))
        or error.errno in {errno.ELOOP, errno.ENAMETOOLONG}
        # Windows invalid name, overlong filename, or unresolvable symlink.
        or getattr(error, "winerror", None) in {123, 206, 1921}
    )


def repository_paths(
    root: Path, *, decode_name: Callable[[bytes], str] = os.fsdecode
) -> set[Path]:
    """Collect existing files Git can publish and the directories they populate."""
    root = root.resolve(strict=True)
    names = git_file_names(root)
    # Collect all names before inspecting paths. A target can follow its link in Git.
    listed: set[Path] = set()
    for raw_name in names.split(b"\0"):
        try:
            name = decode_name(raw_name)
        except UnicodeDecodeError:
            # One unrepresentable index entry must not hide the remaining files.
            continue
        relative = Path(name)
        if not name or ".git" in relative.parts:
            continue
        if relative.anchor or ".." in relative.parts:
            raise ValueError(f"Git returned an unsafe repository path: {relative}")
        listed.add(root / relative)

    # Removing a missing file or invalid link can leave its parent empty.
    while True:
        directories = {
            root / parent
            for path in listed
            for parent in path.relative_to(root).parents
        }
        rejected: set[Path] = set()
        for path in listed:
            try:
                if not links_are_listed(path, root, listed, directories):
                    rejected.add(path)
                    continue
                # Only now follow the original path, enforcing the OS symlink limit.
                mode = path.stat().st_mode
                source = path.resolve(strict=True)
                if not (
                    (S_ISREG(mode) and source in listed)
                    or (S_ISDIR(mode) and source != path and source in directories)
                ):
                    rejected.add(path)
            except OSError as exc:
                if not unusable_git_entry(exc):
                    raise
                rejected.add(path)
        if not rejected:
            return listed | directories
        listed.difference_update(rejected)


def read_markdown(document: Path, paths: set[Path]) -> str:
    if document not in paths:
        raise ValueError(f"Markdown file outside the Git inventory: {document}")
    source = document.resolve(strict=True)
    if source not in paths:
        raise ValueError(f"Markdown destination outside the Git inventory: {source}")
    return source.read_text(encoding="utf-8")


def repository_markdown_documents(root):
    return sorted(
        path
        for path in repository_paths(root)
        if path.suffix.casefold() in MARKDOWN_DOCUMENT_SUFFIXES and path.is_file()
    )


def yaml_scalar_error(path, line_number, key):
    return ValueError(f"{path}:{line_number} must use a supported string for {key!r}")


def yaml_scalar_tail_is_supported(tail):
    return not tail or not tail.strip(" \t") or re.fullmatch(r"[ \t]+#.*", tail)


def parse_single_quoted_yaml_string(path, line_number, key, value):
    result = []
    index = 1
    while index < len(value):
        character = value[index]
        if character != "'":
            result.append(character)
            index += 1
            continue

        if index + 1 < len(value) and value[index + 1] == "'":
            result.append("'")
            index += 2
            continue

        if not yaml_scalar_tail_is_supported(value[index + 1 :]):
            raise yaml_scalar_error(path, line_number, key)
        return "".join(result)

    raise yaml_scalar_error(path, line_number, key)


def parse_yaml_string(path, line_number, key, value):
    if value.startswith('"'):
        try:
            parsed_value, end = json.JSONDecoder().raw_decode(value)
        except json.JSONDecodeError as error:
            raise yaml_scalar_error(path, line_number, key) from error
        if not isinstance(parsed_value, str) or not yaml_scalar_tail_is_supported(
            value[end:]
        ):
            raise yaml_scalar_error(path, line_number, key)
        return parsed_value

    if value.startswith("'"):
        return parse_single_quoted_yaml_string(path, line_number, key, value)

    comment_start = next(
        (
            index
            for index, character in enumerate(value)
            if character == "#" and index > 0 and value[index - 1].isspace()
        ),
        len(value),
    )
    parsed_value = value[:comment_start].rstrip()
    if (
        not parsed_value
        or not (parsed_value[0].isalpha() or parsed_value[0] == "_")
        or parsed_value.casefold() in YAML_NON_STRING_SCALARS
        or re.search(r":(?:\s|$)", parsed_value)
    ):
        raise yaml_scalar_error(path, line_number, key)
    return parsed_value


MARKDOWN_PARSER = (
    MarkdownIt("commonmark")
    .enable("table")
    .use(footnote_plugin, inline=False, move_to_end=False)
)
# The renderer generates local links for footnote markers. Only check authored links.
MARKDOWN_PARSER.add_render_rule("footnote_ref", lambda *_: "")


@dataclass(frozen=True)
class MarkdownDestination:
    target: str
    is_hyperlink: bool


def iter_srcset_urls(value: str) -> Iterator[str]:
    """Extract candidate URLs without interpreting image widths or densities."""
    # https://html.spec.whatwg.org/multipage/images.html#parse-a-srcset-attribute
    whitespace = " \t\n\f\r"
    separators = whitespace + ","
    pos = 0
    while pos < len(value):
        while pos < len(value) and value[pos] in separators:
            pos += 1
        if pos == len(value):
            return

        # A comma inside a URL (including a data URI) belongs to the URL.
        start = pos
        while pos < len(value) and value[pos] not in whitespace:
            pos += 1
        url = value[start:pos]
        yield url.rstrip(",")
        if url.endswith(","):
            continue

        # Skip descriptors up to the next comma outside parentheses.
        in_parens = False
        while pos < len(value):
            char = value[pos]
            pos += 1
            if char == "(":
                in_parens = True
            elif char == ")":
                in_parens = False
            elif char == "," and not in_parens:
                break


class MarkdownDestinationHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.destinations: list[MarkdownDestination] = []
        self.anchors: set[str] = set()

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        # HTML retains the first occurrence, even if it has no value.
        seen = set()
        for name, value in attrs:
            if name in seen:
                continue
            seen.add(name)
            if value is None:
                continue
            if tag == "a" and name == "name" and value:
                self.anchors.add(value)
            elif tag == "a" and name == "href":
                self.destinations.append(MarkdownDestination(value, is_hyperlink=True))
            elif tag == "img" and name == "src":
                self.destinations.append(MarkdownDestination(value, is_hyperlink=False))
            elif tag in {"img", "source"} and name == "srcset":
                self.destinations.extend(
                    MarkdownDestination(url, is_hyperlink=False)
                    for url in iter_srcset_urls(value)
                )


def iter_markdown_destinations(markdown):
    environment = {}
    for token in MARKDOWN_PARSER.parse(markdown.removeprefix("\ufeff"), environment):
        if token.type not in {"html_block", "inline"}:
            continue

        parser = MarkdownDestinationHTMLParser()
        parser.feed(
            MARKDOWN_PARSER.renderer.render(
                [token],
                MARKDOWN_PARSER.options,
                environment,
            )
        )
        parser.close()
        yield from parser.destinations


def iter_markdown_link_destinations(markdown):
    for destination in iter_markdown_destinations(markdown):
        yield destination.target


def readme_commands_and_prompts(markdown: str) -> tuple[set[str], set[str]]:
    commands: set[str] = set()
    prompts: set[str] = set()
    for token in MARKDOWN_PARSER.parse(markdown):
        if token.type != "fence":
            continue
        if token.info == "console":
            commands.update(token.content.splitlines())
        elif token.info == "text":
            prompts.update(token.content.splitlines()[:1])
    return commands, prompts


def markdown_inline_text(tokens):
    parts = []
    for token in tokens:
        if token.type in {"code_inline", "text"}:
            parts.append(token.content)
        elif token.type in {"hardbreak", "softbreak"}:
            parts.append("\n")
    return "".join(parts)


def github_heading_slug(value):
    slug_characters = []
    for character in value.lower():
        category = unicodedata.category(character)
        if character == " ":
            slug_characters.append("-")
        elif (
            character == "-"
            or category[0] in {"L", "M"}
            or category
            in {
                "Nd",
                "Nl",
                "Pc",
            }
        ):
            slug_characters.append(character)
    return "".join(slug_characters)


class GitHubHeadingSlugger:
    def __init__(self):
        self.occurrences = {}

    def slug(self, value):
        original_slug = github_heading_slug(value)
        result = original_slug
        count = self.occurrences.get(original_slug, 0)
        while result in self.occurrences:
            count += 1
            result = f"{original_slug}-{count}"
        self.occurrences[original_slug] = count
        self.occurrences[result] = 0
        return result


def markdown_document_anchors(markdown):
    environment = {}
    tokens = MARKDOWN_PARSER.parse(markdown.removeprefix("\ufeff"), environment)
    slugger = GitHubHeadingSlugger()
    anchors = set()

    for index, token in enumerate(tokens):
        if token.type == "heading_open" and index + 1 < len(tokens):
            inline_token = tokens[index + 1]
            if inline_token.type == "inline" and inline_token.children is not None:
                slug = slugger.slug(markdown_inline_text(inline_token.children))
                if slug:
                    anchors.add(slug)

        if token.type not in {"html_block", "inline"}:
            continue
        parser = MarkdownDestinationHTMLParser()
        parser.feed(
            MARKDOWN_PARSER.renderer.render(
                [token],
                MARKDOWN_PARSER.options,
                environment,
            )
        )
        parser.close()
        anchors.update(parser.anchors)

    return anchors


def local_link_target(
    document: Path, path: str, paths: set[Path], repository_root: Path = ROOT
) -> Path:
    """Follow directory links in order, retaining the final name for inventory checks."""
    path = path.replace(os.sep, "/")
    base = repository_root if path.startswith("/") else document.parent
    # Resolve only the parent so a symlinked file keeps its own link base.
    current = base.resolve(strict=True)
    if current != base and current not in paths:
        raise AssertionError(f"Directory outside the Git inventory: {current}")
    parts = path.split("/")
    for index, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            if current.parent not in paths:
                raise AssertionError(
                    f"Local link {path!r} in {document} leaves the repository"
                )
            current = current.parent
            continue

        current /= part
        if index == len(parts) - 1:
            break
        # A following slash requires a directory in the inventory, even before "..".
        if current not in paths or not current.is_dir():
            raise AssertionError(
                f"Local link {path!r} in {document} requires a directory "
                f"in the Git inventory at {current}"
            )
        if current.is_symlink():
            current = current.resolve(strict=True)
            if current not in paths:
                raise AssertionError(f"Directory outside the Git inventory: {current}")

    # Individually valid directory links can exceed the OS limit in combination.
    # Windows normalizes ".." before lookup, unlike the ordered walk above.
    original = base / path.lstrip("/")
    if (
        original != current
        and current in paths
        and (os.name != "nt" or ".." not in parts)
    ):
        try:
            original.stat()
        except OSError as exc:
            raise AssertionError(
                f"Cannot traverse local link {path!r} in {document}: {exc.strerror}"
            ) from exc
    return current


def resolve_markdown_local_path(document, repository_root, target, paths):
    # urlsplit attempts to validate bracketed placeholders in remote URLs.
    if re.match(r"(?:[A-Za-z][A-Za-z0-9+.-]*:)?//[^/]", target):
        return None
    parsed_target = urlsplit(target)
    if parsed_target.scheme or parsed_target.netloc:
        return None

    if not parsed_target.path:
        return document if parsed_target.fragment else None
    try:
        path = os.fsdecode(unquote_to_bytes(parsed_target.path))
    except UnicodeDecodeError as exc:
        raise AssertionError(
            f"Cannot decode local link {target!r} in {document}"
        ) from exc
    return local_link_target(document, path, paths, repository_root)


def local_destinations(document, repository_root, paths):
    for destination in iter_markdown_destinations(read_markdown(document, paths)):
        target = resolve_markdown_local_path(
            document, repository_root, destination.target, paths
        )
        if target is not None:
            yield destination, target


def parse_front_matter(path, paths):
    lines = read_markdown(path, paths).splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(f"{path} must start with YAML front matter")

    try:
        closing_delimiter = lines.index("---", 1)
    except ValueError as error:
        raise ValueError(f"{path} has unclosed YAML front matter") from error

    fields = {}
    current_mapping = None
    for line_number, line in enumerate(lines[1:closing_delimiter], start=2):
        if not line or line.lstrip().startswith("#"):
            continue

        if line[0].isspace():
            if current_mapping is None or not line.startswith("  "):
                raise ValueError(f"{path}:{line_number} has unsupported indentation")

            key, separator, value = line.strip().partition(":")
            if not separator:
                raise ValueError(f"{path}:{line_number} is not a key-value field")

            mapping = fields[current_mapping]
            if not isinstance(mapping, dict):
                raise ValueError(f"{path}:{line_number} has no mapping parent")
            key = key.strip()
            if key in mapping:
                raise ValueError(f"{path}:{line_number} repeats the {key!r} field")
            mapping[key] = parse_yaml_string(
                path,
                line_number,
                key,
                value.strip(),
            )
            continue

        key, separator, value = line.partition(":")
        if not separator:
            raise ValueError(f"{path}:{line_number} is not a key-value field")

        key = key.strip()
        value = value.strip()
        if key in fields:
            raise ValueError(f"{path}:{line_number} repeats the {key!r} field")
        if value:
            fields[key] = parse_yaml_string(path, line_number, key, value)
            current_mapping = None
        else:
            fields[key] = {}
            current_mapping = key

    body = "\n".join(lines[closing_delimiter + 1 :]).strip()
    return fields, body


def assert_path_is_inside(test_case, path, parent):
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        test_case.fail(f"{path} resolves outside {parent}")


def assert_local_markdown_links_resolve(test_case, documents, repository_root):
    anchors_by_document = {}
    original_root = repository_root
    repository_root = repository_root.resolve(strict=True)
    paths = repository_paths(repository_root)
    for document in documents:
        if document.is_relative_to(original_root):
            document = repository_root / document.relative_to(original_root)
        for destination, target in local_destinations(document, repository_root, paths):
            test_case.assertTrue(
                target in paths,
                f"{destination.target!r} in {document.relative_to(repository_root)} "
                "does not exist in the Git inventory",
            )
            resolved_path = target.resolve(strict=True)
            assert_path_is_inside(test_case, resolved_path, repository_root)
            test_case.assertIn(resolved_path, paths)

            parsed_target = urlsplit(destination.target)
            raw_fragment = parsed_target.fragment
            decoded_fragment = unquote(raw_fragment)
            fragment_candidates = {raw_fragment, decoded_fragment}
            if (
                not destination.is_hyperlink
                or not raw_fragment
                or any(fragment.casefold() == "top" for fragment in fragment_candidates)
                or any(":~:text=" in fragment for fragment in fragment_candidates)
                or not resolved_path.is_file()
                or resolved_path.suffix.casefold() not in MARKDOWN_DOCUMENT_SUFFIXES
            ):
                continue

            plain_values = parse_qs(
                parsed_target.query,
                keep_blank_values=True,
            ).get("plain", [])
            if "1" in plain_values:
                source_line_match = GITHUB_SOURCE_LINE_FRAGMENT_PATTERN.fullmatch(
                    decoded_fragment
                )
                if source_line_match is None:
                    test_case.fail(
                        f"{destination.target!r} in "
                        f"{document.relative_to(repository_root)} does not use a "
                        "GitHub source line fragment"
                    )
                    continue
                first_line = int(source_line_match.group(1))
                last_line_group = source_line_match.group(2)
                last_line = (
                    int(last_line_group) if last_line_group is not None else first_line
                )
                line_count = len(read_markdown(resolved_path, paths).splitlines())
                test_case.assertTrue(
                    1 <= first_line <= last_line <= line_count,
                    (
                        f"{destination.target!r} in "
                        f"{document.relative_to(repository_root)} refers outside "
                        f"the {line_count} source lines in "
                        f"{resolved_path.relative_to(repository_root)}"
                    ),
                )
                continue

            anchors = anchors_by_document.get(resolved_path)
            if anchors is None:
                anchors = markdown_document_anchors(read_markdown(resolved_path, paths))
                anchors_by_document[resolved_path] = anchors
            test_case.assertTrue(
                anchors.intersection(fragment_candidates),
                (
                    f"{destination.target!r} in "
                    f"{document.relative_to(repository_root)} does not match "
                    f"an anchor in {resolved_path.relative_to(repository_root)}"
                ),
            )


class RepositoryStructureTests(unittest.TestCase):
    def test_expected_repository_files_exist(self):
        expected_files = (
            ".agents/plugins/marketplace.json",
            "plugin/.codex-plugin/plugin.json",
            ".editorconfig",
            ".gitattributes",
            ".github/workflows/ci.yml",
            ".gitignore",
            "CONTRIBUTING.md",
            "LICENSE",
            "README.ja.md",
            "README.md",
            "SECURITY.md",
            "plugin/skills/japanese-nominalization-audit/SKILL.md",
            "plugin/skills/japanese-nominalization-audit/agents/openai.yaml",
            "tests/pyproject.toml",
            "tests/requirements.txt",
            "tests/test_repository.py",
        )
        for relative_path in expected_files:
            with self.subTest(path=relative_path):
                self.assertTrue((ROOT / relative_path).is_file())

    def assert_plugin_contents(self, root: Path, files: set[Path]) -> None:
        directories = {
            root / parent for path in files for parent in path.relative_to(root).parents
        }
        # Check parents first. iterdir propagates scan errors that rglob suppresses.
        for directory in sorted(directories):
            self.assertTrue(S_ISDIR(directory.lstat().st_mode), directory)
            self.assertFalse(directory.is_junction(), directory)
            expected = {
                path for path in files | directories if path.parent == directory
            }
            self.assertEqual(set(directory.iterdir()), expected, directory)
        for path in files:
            self.assertTrue(S_ISREG(path.lstat().st_mode), path)

    def test_plugin_contains_only_distributable_files(self):
        # Codex copies the entire source directory, including Git-ignored files.
        self.assert_plugin_contents(
            PLUGIN_ROOT,
            {PLUGIN_MANIFEST_PATH, SKILL / "SKILL.md", SKILL_AGENT_CONFIG_PATH},
        )

    def test_plugin_rejects_unexpected_directories_and_scan_errors(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "plugin.json"
            manifest.touch()
            with (
                patch.object(os, "scandir", side_effect=PermissionError),
                self.assertRaises(PermissionError),
            ):
                self.assert_plugin_contents(root, {manifest})

            (root / ".venv").mkdir()
            with self.assertRaises(AssertionError):
                self.assert_plugin_contents(root, {manifest})


def is_windows_shell(system: str) -> bool:
    return any(fnmatchcase(system, pattern) for pattern in WINDOWS_SHELL_PATTERNS)


def git_bash_path(git: Path) -> Path | None:
    directory = git.resolve().parent
    root = directory.parent
    # Prefer a local installation even if its root is named "usr" or "clang64".
    roots = [root]
    if directory.name.lower() == "bin" and root.name.lower() in {
        "mingw32",
        "mingw64",
        "ucrt64",
        "clangarm64",
        "clang64",
        "clang32",
        "usr",
    }:
        roots.append(root.parent)
    for candidate in roots:
        bash = candidate / "usr/bin/bash.exe"
        if bash.is_file():
            return bash
    return None


def posix_installation_path() -> str:
    # Keep interpreters and helpers used by wrappers. Anchor relative entries
    # before running the installer from the temporary checkout.
    directories = []
    for entry in os.get_exec_path():
        directory = Path(entry).absolute()
        # A symlink or ".." can lead out of a directory containing a colon.
        # Preserve the original spelling whenever PATH can represent it.
        if os.pathsep in str(directory):
            # Even strict resolution can collapse "locked/.." without checking
            # whether the caller has search permission on "locked".
            if not os.access(directory, os.X_OK):
                continue
            try:
                directory = directory.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
        if os.pathsep not in str(directory):
            directories.append(str(directory))

    # Fill gaps in a restricted PATH without taking precedence over caller tools.
    path = os.pathsep.join(directories)
    if all(shutil.which(name, path=path) for name in ("uname", "mkdir", "ln")):
        return path
    for entry in os.defpath.split(os.pathsep):
        if entry not in directories:
            directories.append(entry)
    return os.pathsep.join(directories)


def posix_installation_env(home: str) -> dict[str, str]:
    return {"HOME": home, "PATH": posix_installation_path()}


def supports_standalone_installation() -> bool:
    if os.name != "posix":
        return False
    # Cygwin and MSYS report POSIX. Use the installer shell for command lookup
    # and exec so the timeout stops uname even when the shell would fork.
    with TemporaryDirectory() as home:
        env = posix_installation_env(home)
        try:
            result = subprocess.run(
                [POSIX_INSTALL_SHELL, "-c", "exec uname -s"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=INSTALLATION_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise unittest.SkipTest(
                f"Cannot probe the installer shell: {error}"
            ) from error
    # The installer's case matches command substitution output regardless of status.
    system = result.stdout.decode(errors="replace").rstrip("\n")
    return not is_windows_shell(system)


@contextmanager
def installation_output() -> Iterator[tuple[IO[bytes], Callable[[], bytes]]]:
    """Capture bounded snapshots without moving the offset inherited by writers."""
    with TemporaryFile() as stream:
        fd = stream.fileno()
        if sys.platform != "win32":
            yield stream, lambda: os.pread(fd, os.fstat(fd).st_size, 0)
            return

        # O_TEMPORARY shares delete access but also requests deletion on close.
        # Keep this independent reader open until all snapshots are complete.
        flags = os.O_RDONLY | os.O_BINARY | os.O_TEMPORARY
        with os.fdopen(os.open(stream.name, flags), "rb") as reader:

            def snapshot() -> bytes:
                size = os.fstat(fd).st_size
                reader.seek(0)
                return reader.read(size)

            yield stream, snapshot


class InstallationOutputTests(unittest.TestCase):
    def test_snapshot_preserves_the_offset_of_a_concurrent_writer(self) -> None:
        with (
            installation_output() as (stream, snapshot),
            os.fdopen(os.dup(stream.fileno()), "wb", buffering=0) as writer,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            self.assertEqual(snapshot(), b"")
            writer.write(b"prefix")
            fstat = os.fstat

            # Schedule a write between the size check and the read, without sleeps.
            def append_after_stat(fd: int) -> os.stat_result:
                stat = fstat(fd)
                if fd == stream.fileno():
                    pool.submit(writer.write, b"suffix").result()
                return stat

            with patch.object(os, "fstat", append_after_stat):
                self.assertEqual(snapshot(), b"prefix")
            self.assertEqual(writer.tell(), len(b"prefixsuffix"))
            self.assertEqual(snapshot(), b"prefixsuffix")


class StandaloneInstallationCase(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = base / "test home"
        self.home.mkdir()
        self.checkout = base / "test checkout"
        self.source = self.checkout / SKILL.relative_to(ROOT)
        (self.source / "agents").mkdir(parents=True)
        (self.source / "SKILL.md").write_bytes(b"original skill")
        (self.source / "agents/openai.yaml").write_bytes(b"original policy")
        self.destination = self.home / ".agents/skills" / NAME

    def install(
        self, shell: str = POSIX_INSTALL_SHELL, setup: str = ""
    ) -> subprocess.CompletedProcess[bytes]:
        # Only run the fixed commands checked against both READMEs.
        if os.name == "nt":
            env = {
                "HOME": str(self.home),
                "SystemRoot": os.environ["SystemRoot"],
                "PATH": str(Path(shell).parent),
            }
        else:
            env = posix_installation_env(str(self.home))
        # A wrapper's background children can keep pipes open after the shell exits.
        with (
            installation_output() as (stdout, read_stdout),
            installation_output() as (stderr, read_stderr),
        ):
            result = subprocess.run(
                [shell],
                input=(setup + STANDALONE_INSTALL + "\n").encode(),
                cwd=self.checkout,
                check=False,
                env=env,
                stdout=stdout,
                stderr=stderr,
                timeout=INSTALLATION_TIMEOUT,
            )
            result.stdout = read_stdout()
            result.stderr = read_stderr()
            return result


class GitBashInstallationTests(StandaloneInstallationCase):
    def test_git_bash_location_for_git_for_windows_and_msys2_layouts(self) -> None:
        root = self.checkout / "Git"
        bash = root / "usr/bin/bash.exe"
        bash.parent.mkdir(parents=True)
        bash.touch()
        for directory in (
            "cmd",
            "bin",
            "mingw64/bin",
            "mingw32/bin",
            "ucrt64/bin",
            "clangarm64/bin",
            "clang64/bin",
            "clang32/bin",
            "usr/bin",
        ):
            with self.subTest(directory=directory):
                git = root / directory / "git.exe"
                git.parent.mkdir(parents=True, exist_ok=True)
                git.touch()
                self.assertEqual(git_bash_path(git), bash)

    def test_git_installation_root_can_be_named_usr(self) -> None:
        root = self.checkout / "usr"
        git = root / "bin/git.exe"
        git.parent.mkdir(parents=True)
        git.touch()
        self.assertIsNone(git_bash_path(git))

        bash = root / "usr/bin/bash.exe"
        bash.parent.mkdir(parents=True)
        bash.touch()
        self.assertEqual(git_bash_path(git), bash)

    def assert_plugin_recommended(
        self, result: subprocess.CompletedProcess[bytes]
    ) -> None:
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"plugin", result.stderr)
        self.assertFalse(self.destination.parent.exists())

    def test_git_bash_recommends_the_plugin_before_creating_files(self) -> None:
        if os.name == "nt":
            git = shutil.which("git")
            if not git:
                self.fail("Git is required to run the repository tests")
            bash = git_bash_path(Path(git))
            if bash is None:
                self.skipTest("Git Bash is not installed alongside Git")
            self.assert_plugin_recommended(self.install(shell=str(bash)))
        elif not supports_standalone_installation():
            self.assert_plugin_recommended(self.install())
        else:
            for system in (
                "MINGW64_NT-10.0",
                "MSYS_NT-10.0",
                "CYGWIN_NT-10.0",
                "UCRT64_NT-10.0",
                "CLANGARM64_NT-10.0",
            ):
                with self.subTest(system=system):
                    self.assertTrue(is_windows_shell(system))
                    result = self.install(setup=f"uname() {{ echo {system}; }}\n")
                    self.assert_plugin_recommended(result)


class StandaloneInstallationTests(StandaloneInstallationCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not supports_standalone_installation():
            raise unittest.SkipTest(
                "The standalone installer requires a non-Windows POSIX shell"
            )

    def test_platform_check_uses_the_installer_shell_and_a_temporary_home(self) -> None:
        def check_probe(command, *, env, stdin, timeout, check, **kwargs):
            self.assertEqual(command, [POSIX_INSTALL_SHELL, "-c", "exec uname -s"])
            self.assertEqual(stdin, subprocess.DEVNULL)
            self.assertEqual(timeout, 10)
            self.assertFalse(check)
            self.assertIn("HOME", env)
            home = Path(env["HOME"])
            self.assertTrue(home.is_absolute())
            self.assertTrue(home.is_dir())
            self.assertNotEqual(home, self.home)
            return subprocess.CompletedProcess(command, 0, stdout=b"Linux\n")

        with (
            patch.dict(os.environ, HOME=str(self.home)),
            patch.object(subprocess, "run", side_effect=check_probe),
        ):
            self.assertTrue(supports_standalone_installation())

    def test_platform_check_uses_uname_output_even_on_failure(self) -> None:
        for status, output, supported in (
            (1, b"Linux\n", True),
            (1, b"MSYS_NT-10.0\n", False),
            (127, b"", True),
        ):
            result = subprocess.CompletedProcess([], status, stdout=output)
            with (
                self.subTest(status=status, output=output),
                patch.object(subprocess, "run", return_value=result),
            ):
                self.assertEqual(supports_standalone_installation(), supported)

    def test_unavailable_platform_check_skips_installation(self) -> None:
        for error in (
            FileNotFoundError(POSIX_INSTALL_SHELL),
            PermissionError(POSIX_INSTALL_SHELL),
            subprocess.TimeoutExpired("uname -s", 10),
        ):
            with (
                self.subTest(error=error),
                patch.object(subprocess, "run", side_effect=error),
                self.assertRaises(unittest.SkipTest),
            ):
                supports_standalone_installation()

    def test_both_checks_preserve_path_for_wrapper_dependencies(self) -> None:
        # Anchor relative entries outside TMPDIR, which may contain a colon.
        # Keep the caller's tools first when running the actual commands.
        original = posix_installation_path()
        search_path = os.pathsep.join((original, "opt/helpers", "opt/tools"))
        expected = os.pathsep.join((original, "/opt/helpers", "/opt/tools"))
        with (
            chdir("/"),
            patch.dict(os.environ, PATH=search_path),
            patch.object(subprocess, "run", wraps=subprocess.run) as probe,
        ):
            self.assertTrue(supports_standalone_installation())
            self.assertEqual(probe.call_args.kwargs["env"]["PATH"], expected)
            result = self.install(setup='printf "%s\\n" "$PATH"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(os.fsencode(expected) + b"\n"))
        self.assertTrue(self.destination.is_symlink())
        self.assertTrue(self.destination.samefile(self.source))

    def test_default_path_is_appended_only_for_missing_utilities(self) -> None:
        # Simulate command lookup without embedding temporary paths in PATH.
        def find_utility(name: str, *, path: str) -> str | None:
            self.assertEqual(path, "/tools")
            return None if name == missing else f"/tools/{name}"

        for missing in (None, "uname", "mkdir", "ln"):
            with (
                self.subTest(missing=missing),
                patch.dict(os.environ, PATH="/tools"),
                patch.object(os, "defpath", "/defaults"),
                patch.object(shutil, "which", find_utility),
            ):
                expected = "/tools" if missing is None else "/tools:/defaults"
                self.assertEqual(posix_installation_path(), expected)

    def test_colon_in_working_directory_does_not_split_path_entries(self) -> None:
        original = posix_installation_path()
        caller = self.home / "review:cwd"
        caller.mkdir()
        # These tools are visible via "." but cannot be put on the anchored PATH.
        for name in ("uname", "mkdir", "ln"):
            (caller / name).symlink_to(POSIX_INSTALL_SHELL)
        with chdir(caller):
            for path, expected in (
                (f".:{original}", original),
                ("bin:.:", os.defpath),
                ("", os.defpath),
            ):
                with self.subTest(path=path), patch.dict(os.environ, PATH=path):
                    self.assertEqual(posix_installation_path(), expected)

    def test_relative_path_can_leave_a_directory_containing_a_colon(self) -> None:
        caller = self.home / "review:cwd/checkout"
        caller.mkdir(parents=True)
        # Resolve outside TMPDIR even if TMPDIR itself contains a colon.
        tools = Path(POSIX_INSTALL_SHELL).parent.resolve(strict=True)
        (self.home / "tools").symlink_to(tools, target_is_directory=True)
        (caller / "jump").symlink_to(tools, target_is_directory=True)
        (caller / "loop").symlink_to("loop")
        original = posix_installation_path()
        path = os.pathsep.join(
            ("../../tools", "jump/..", "../../missing/../tools", "loop", original)
        )
        with chdir(caller), patch.dict(os.environ, PATH=path):
            self.assertEqual(
                posix_installation_path(),
                os.pathsep.join((str(tools), str(tools.parent), original)),
            )

    def test_path_resolution_respects_intermediate_search_permissions(self) -> None:
        caller = self.home / "review:cwd"
        locked = caller / "locked"
        locked.mkdir(parents=True)
        self.addCleanup(locked.chmod, 0o700)
        tools = Path(POSIX_INSTALL_SHELL).parent.resolve(strict=True)
        (self.home / "tools").symlink_to(tools, target_is_directory=True)
        original = posix_installation_path()
        with (
            chdir(caller),
            patch.dict(os.environ, PATH=f"locked/../../tools:{original}"),
        ):
            locked.chmod(0o100)
            self.assertEqual(posix_installation_path(), f"{tools}:{original}")
            locked.chmod(0)
            if os.access(locked, os.X_OK):
                self.skipTest("The current user can search a mode-000 directory")
            self.assertEqual(posix_installation_path(), original)

    def test_install_captures_output_without_waiting_for_pipe_eof(self) -> None:
        # Check the output descriptors without starting a long-lived background job.
        run = subprocess.run

        def check_output(command, **kwargs):
            for stream in ("stdout", "stderr"):
                self.assertIn(stream, kwargs)
                self.assertTrue(S_ISREG(os.fstat(kwargs[stream].fileno()).st_mode))
            return run(command, **kwargs)

        with patch.object(subprocess, "run", check_output):
            result = self.install(setup="echo out\necho err >&2\nexit 7\n")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"out\n")
        self.assertEqual(result.stderr, b"err\n")

    def test_standalone_link_tracks_the_skill_and_policy(self) -> None:
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.destination.is_symlink())
        self.assertTrue(self.destination.samefile(self.source))
        for name in ("SKILL.md", "agents/openai.yaml"):
            (self.source / name).write_bytes(b"updated")
            self.assertEqual((self.destination / name).read_bytes(), b"updated")

        self.assertNotEqual(self.install().returncode, 0)
        self.assertTrue(self.destination.samefile(self.source))
        self.assertEqual(
            set(self.source.iterdir()),
            {self.source / "SKILL.md", self.source / "agents"},
        )

    def assert_installation_refused(self) -> None:
        self.assertNotEqual(self.install().returncode, 0)
        # A dangling symlink would also fail a normal exists() check.
        self.assertFalse(self.destination.exists(follow_symlinks=False))

    def test_invalid_home_stops_before_creating_directories_or_links(self) -> None:
        # Keep invalid HOME values away from external wrappers and prevent writes
        # to /.agents even when running as root.
        probes = "uname() { echo Linux; }\nmkdir() { echo mkdir; }\nln() { echo ln; }\n"
        for setup in ("unset HOME", "HOME=''", "HOME=relative-home"):
            with self.subTest(setup=setup):
                result = self.install(setup=f"{probes}{setup}\n")
                self.assertEqual(result.stdout, b"")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"HOME must be an absolute path", result.stderr)

    def test_old_skill_layout_requires_an_updated_checkout(self) -> None:
        self.source.parent.rename(self.checkout / "skills")
        self.assert_installation_refused()

    def test_missing_skill_definition_prevents_link_creation(self) -> None:
        (self.source / "SKILL.md").unlink()
        self.assert_installation_refused()

    def test_missing_invocation_policy_prevents_link_creation(self) -> None:
        (self.source / "agents/openai.yaml").unlink()
        self.assert_installation_refused()

    def test_existing_copy_survives_migration(self) -> None:
        (self.destination / ".git").mkdir(parents=True)
        (self.destination / ".git/HEAD").write_bytes(b"history")
        (self.destination / "SKILL.md").write_bytes(b"local edits")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.destination.is_symlink())

        backup = self.home / "saved copy"
        self.destination.rename(backup)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.destination.samefile(self.source))
        self.assertEqual(set(backup.iterdir()), {backup / ".git", backup / "SKILL.md"})
        self.assertEqual((backup / ".git/HEAD").read_bytes(), b"history")
        self.assertEqual((backup / "SKILL.md").read_bytes(), b"local edits")

    def test_existing_file_is_not_overwritten(self) -> None:
        self.destination.parent.mkdir(parents=True)
        self.destination.write_bytes(b"local file")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.destination.read_bytes(), b"local file")

    def test_existing_symlink_is_not_replaced(self) -> None:
        self.destination.parent.mkdir(parents=True)
        target = self.home / "other skill"
        self.destination.symlink_to(target, target_is_directory=True)
        # Check both a dangling link and one pointing at a directory.
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.destination.readlink(), target)
        target.mkdir()
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.destination.readlink(), target)
        self.assertEqual(list(target.iterdir()), [])


class ManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = load_json(PLUGIN_MANIFEST_PATH)
        cls.marketplace = load_json(MARKETPLACE_PATH)

    def test_json_documents_are_objects_without_duplicate_keys(self):
        for path in (PLUGIN_MANIFEST_PATH, MARKETPLACE_PATH):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsInstance(load_json(path), dict)

    def test_plugin_manifest_has_the_required_identity(self):
        self.assertEqual(
            set(self.plugin),
            {
                "author",
                "description",
                "homepage",
                "interface",
                "keywords",
                "license",
                "name",
                "repository",
                "skills",
                "version",
            },
        )
        self.assertEqual(self.plugin["name"], "japanese-nominalization-audit")
        self.assertIsNotNone(NAME_PATTERN.fullmatch(self.plugin["name"]))
        self.assertLessEqual(len(self.plugin["name"]), 64)
        self.assertIsNotNone(SEMVER_PATTERN.fullmatch(self.plugin["version"]))
        self.assertEqual(self.plugin["license"], "Apache-2.0")
        self.assertEqual(
            self.plugin["repository"],
            "https://github.com/NotLeonian/japanese-nominalization-audit",
        )
        self.assertEqual(
            self.plugin["homepage"],
            "https://github.com/NotLeonian/japanese-nominalization-audit#readme",
        )

        for field in ("description", "homepage", "repository"):
            with self.subTest(field=field):
                self.assertIsInstance(self.plugin[field], str)
                self.assertTrue(self.plugin[field].strip())

        for field in ("homepage", "repository"):
            with self.subTest(field=field):
                parsed_url = urlsplit(self.plugin[field])
                self.assertEqual(parsed_url.scheme, "https")
                self.assertTrue(parsed_url.netloc)

        author = self.plugin["author"]
        self.assertEqual(set(author), {"name", "url"})
        self.assertIsInstance(author["name"], str)
        self.assertTrue(author["name"].strip())
        author_url = urlsplit(author["url"])
        self.assertEqual(author_url.scheme, "https")
        self.assertTrue(author_url.netloc)

        keywords = self.plugin["keywords"]
        self.assertIsInstance(keywords, list)
        self.assertTrue(keywords)
        self.assertTrue(
            all(isinstance(keyword, str) and keyword.strip() for keyword in keywords)
        )
        self.assertFalse(
            any("[TODO:" in value for value in iter_string_values(self.plugin))
        )

    def test_semver_validation_is_strict(self):
        for version in (
            "0.1.0",
            "1.0.0-alpha",
            "1.0.0-1alpha",
            "1.0.0-alpha.1+build.5",
        ):
            with self.subTest(valid_version=version):
                self.assertIsNotNone(SEMVER_PATTERN.fullmatch(version))

        non_ascii_digit = "\N{ARABIC-INDIC DIGIT TWO}"
        for version in (
            "v1.2.3",
            "1.2",
            "1.0.0-01",
            "1.0.0-alpha..1",
            f"1{non_ascii_digit}.0.0",
            f"1.1{non_ascii_digit}.0",
            f"1.0.1{non_ascii_digit}",
            f"1.0.0-1{non_ascii_digit}",
            f"1.0.0-{non_ascii_digit}alpha",
            f"1.0.0-alpha.1{non_ascii_digit}",
            f"1.0.0-alpha.{non_ascii_digit}beta",
        ):
            with self.subTest(invalid_version=version):
                self.assertIsNone(SEMVER_PATTERN.fullmatch(version))

    def test_plugin_interface_has_supported_value_types(self):
        interface = self.plugin["interface"]
        self.assertEqual(
            set(interface),
            {
                "capabilities",
                "category",
                "defaultPrompt",
                "developerName",
                "displayName",
                "longDescription",
                "shortDescription",
            },
        )
        for field in (
            "displayName",
            "shortDescription",
            "longDescription",
            "developerName",
            "category",
        ):
            with self.subTest(field=field):
                self.assertIsInstance(interface[field], str)
                self.assertTrue(interface[field].strip())

        self.assertIsInstance(interface["capabilities"], list)
        self.assertTrue(
            all(
                isinstance(item, str) and item.strip()
                for item in interface["capabilities"]
            )
        )

        prompts = interface["defaultPrompt"]
        self.assertIsInstance(prompts, list)
        self.assertGreaterEqual(len(prompts), 1)
        self.assertLessEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip())
            self.assertLessEqual(len(prompt), 128)
            self.assertIn(f"${NAME}:{NAME}", prompt.split())

    def test_manifest_skills_path_is_local_and_exists(self):
        self.assertEqual(self.plugin["skills"], "./skills/")
        skills_path = Path(self.plugin["skills"])
        self.assertFalse(skills_path.is_absolute())

        resolved_path = (PLUGIN_ROOT / skills_path).resolve()
        assert_path_is_inside(self, resolved_path, PLUGIN_ROOT)
        self.assertEqual(resolved_path, (PLUGIN_ROOT / "skills").resolve())
        self.assertTrue(resolved_path.is_dir())

    def test_marketplace_entry_matches_the_plugin_manifest(self):
        self.assertEqual(set(self.marketplace), {"interface", "name", "plugins"})
        self.assertEqual(set(self.marketplace["interface"]), {"displayName"})
        self.assertEqual(self.marketplace["name"], self.plugin["name"])
        entries = self.marketplace["plugins"]
        self.assertIsInstance(entries, list)
        self.assertEqual(len(entries), 1)

        entry = entries[0]
        self.assertEqual(set(entry), {"category", "name", "policy", "source"})
        self.assertEqual(entry["name"], self.plugin["name"])
        self.assertEqual(
            self.marketplace["interface"]["displayName"],
            self.plugin["interface"]["displayName"],
        )
        self.assertEqual(entry["category"], self.plugin["interface"]["category"])
        self.assertEqual(entry["source"], {"source": "local", "path": "./plugin"})
        self.assertEqual(
            entry["policy"],
            {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        )

        source_path = (ROOT / entry["source"]["path"]).resolve()
        assert_path_is_inside(self, source_path, ROOT)
        self.assertEqual(source_path, PLUGIN_ROOT)
        self.assertTrue((source_path / ".codex-plugin" / "plugin.json").is_file())


class SkillTests(unittest.TestCase):
    paths: ClassVar[set[Path]]

    @classmethod
    def setUpClass(cls):
        cls.paths = repository_paths(ROOT)
        cls.plugin = load_json(PLUGIN_MANIFEST_PATH)
        cls.skills_root = (PLUGIN_ROOT / cls.plugin["skills"]).resolve()
        cls.skill_directories = sorted(
            path
            for path in cls.skills_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        cls.skill_files = [path / "SKILL.md" for path in cls.skill_directories]

    def test_every_skill_directory_contains_a_definition(self):
        self.assertTrue(self.skill_directories)
        for skill_file in self.skill_files:
            with self.subTest(path=skill_file.relative_to(ROOT)):
                self.assertTrue(skill_file.is_file())

    def test_plugin_contains_one_discoverable_skill(self):
        self.assertEqual(len(self.skill_files), 1)
        skill_file = self.skill_files[0]
        fields, body = parse_front_matter(skill_file, self.paths)

        self.assertEqual(
            set(fields),
            {"compatibility", "description", "metadata", "name"},
        )
        self.assertEqual(fields["name"], self.plugin["name"])
        self.assertEqual(fields["name"], skill_file.parent.name)
        self.assertIsNotNone(NAME_PATTERN.fullmatch(fields["name"]))
        self.assertLessEqual(len(fields["name"]), 64)
        self.assertTrue(fields["description"].strip())
        self.assertLessEqual(len(fields["description"]), 1024)
        self.assertNotRegex(fields["description"], r"[<>]")
        self.assertTrue(fields["compatibility"].strip())
        self.assertEqual(set(fields["metadata"]), {"version"})
        self.assertEqual(fields["metadata"]["version"], "1.4.2")
        self.assertIsNotNone(SEMVER_PATTERN.fullmatch(fields["metadata"]["version"]))
        self.assertTrue(body)

        version_match = SKILL_VERSION_PATTERN.search(
            read_markdown(skill_file, self.paths)
        )
        if version_match is None:
            self.fail("skill metadata must contain a quoted version")
        self.assertIsNotNone(SEMVER_PATTERN.fullmatch(version_match.group(1)))

    def test_skill_requires_explicit_invocation(self):
        self.assertEqual(
            SKILL_AGENT_CONFIG_PATH.read_text(encoding="utf-8"),
            (
                'interface:\n  display_name: "Japanese Nominalization Audit"\n'
                "  short_description: \"Audit nominalization in Japanese technical "
                'documentation."\n\npolicy:\n  allow_implicit_invocation: false\n'
            ),
        )

        fields, body = parse_front_matter(self.skill_files[0], self.paths)
        normalized_description = " ".join(fields["description"].split())
        normalized_body = " ".join(body.split())
        self.assertIn(
            (
                "Use only when the user explicitly selects this skill through "
                "the host's skill invocation mechanism"
            ),
            normalized_description,
        )
        required_statements = (
            (
                "Apply this audit only when the user explicitly selects this "
                "skill through the host's skill invocation mechanism."
            ),
            (
                "In Codex, use the name shown by the skill picker "
                f"(`${NAME}` or `${NAME}:{NAME}`)."
            ),
            "Neither skill invokes the other.",
            (
                "A plain-language request to use this skill does not count as "
                "explicit selection."
            ),
            (
                "Merely referring to, discussing, maintaining, installing, or "
                "configuring the skill does not select it."
            ),
            (
                "Without explicit selection through the host's skill invocation "
                "mechanism, do not inspect or modify prose under this skill."
            ),
        )
        for statement in required_statements:
            with self.subTest(statement=statement):
                self.assertIn(statement, normalized_body)
        self.assertNotIn(
            "or directly asks",
            normalized_body,
        )

    def test_yaml_string_subset_accepts_supported_scalar_syntax(self):
        cases = {
            r'"quoted \"value\""': 'quoted "value"',
            '"1.2.0" # version': "1.2.0",
            "'It''s valid'": "It's valid",
            "English prose # explanation": "English prose",
            "C# remains plain text": "C# remains plain text",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(
                    parse_yaml_string(Path("SKILL.md"), 2, "description", value),
                    expected,
                )

    def test_yaml_string_subset_rejects_unsupported_scalar_syntax(self):
        values = (
            '"unfinished',
            "'unfinished",
            '"finished" trailing',
            "'finished' trailing",
            r'"bad \q"',
            "42",
            "2026-08-06",
            "true",
            "null",
            "[one]",
            "{key: value}",
            "|",
            ">",
            "&anchor value",
            "*anchor",
            "!tag value",
            "text: nested",
        )
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_yaml_string(Path("SKILL.md"), 2, "description", value)

    def test_skill_preserves_the_nominalization_audit_contract(self):
        _, body = parse_front_matter(self.skill_files[0], self.paths)
        normalized_body = " ".join(body.split())

        required_statements = (
            (
                "Write Japanese technical prose without inventing compact noun "
                "expressions that readers must decode."
            ),
            "When evidence is inconclusive, prefer a clause over a new noun.",
            "Never resolve nominalization by deleting technical information.",
            "Do not audit existing documents without the user's instruction.",
            (
                "Do not claim a repository-wide audit unless the repository-wide "
                "first-party documentation set was actually examined."
            ),
            (
                "Keep the cleanup restricted to nominalization and noun-chain "
                "problems. Do not turn the audit into a general prose rewrite."
            ),
        )
        for statement in required_statements:
            with self.subTest(statement=statement):
                self.assertIn(statement, normalized_body)

    def test_skill_preserves_the_untranslated_term_rule(self):
        _, body = parse_front_matter(self.skill_files[0], self.paths)
        normalized_body = " ".join(body.split())

        required_statements = (
            (
                "When a technical term has no established Japanese translation, "
                "do not simply transliterate the source-language term into katakana."
            ),
            (
                "Consider retaining the term in its original language, especially "
                "when that form is established or avoids ambiguity."
            ),
            (
                "Do not replace established katakana terminology solely because an "
                "original-language form also exists."
            ),
        )
        for statement in required_statements:
            with self.subTest(statement=statement):
                self.assertIn(statement, normalized_body)

    def test_skill_preserves_protected_material_and_reporting_requirements(self):
        _, body = parse_front_matter(self.skill_files[0], self.paths)
        normalized_body = " ".join(body.split())

        required_statements = (
            "Do not rewrite the following solely to satisfy this skill:",
            "technical meaning, compatibility constraints, and defined terminology",
            "which documentation areas were audited;",
            "representative expressions that were expanded or intentionally retained;",
            "any unresolved or out-of-scope findings.",
        )
        for statement in required_statements:
            with self.subTest(statement=statement):
                self.assertIn(statement, normalized_body)


def local_targets(document, paths):
    return (target for _, target in local_destinations(document, ROOT, paths))


class DocumentationTests(unittest.TestCase):
    paths: ClassVar[set[Path]]

    @classmethod
    def setUpClass(cls):
        cls.paths = repository_paths(ROOT)

    def test_empty_text_fences_do_not_supply_prompts(self) -> None:
        markdown = "```text\n```\n\n```text\n$skill\nReview this text.\n```\n"
        _, prompts = readme_commands_and_prompts(markdown)
        self.assertEqual(prompts, {"$skill"})

    def test_documented_installation_and_invocations(self) -> None:
        for readme in (ROOT / "README.md", ROOT / "README.ja.md"):
            with self.subTest(readme=readme.name):
                markdown = read_markdown(readme, self.paths).removeprefix("\ufeff")
                commands, prompts = readme_commands_and_prompts(markdown)
                links = set(iter_markdown_link_destinations(markdown))
                self.assertIn((SKILL / "SKILL.md").relative_to(ROOT).as_posix(), links)
                self.assertIn(
                    "https://github.com/NotLeonian/japanese-verb-collocation-audit",
                    links,
                )
                self.assertIn('codex plugin marketplace add "$PWD"', commands)
                self.assertIn(f"codex plugin remove {NAME}@{NAME}", commands)
                self.assertIn(f"codex plugin add {NAME}@{NAME}", commands)
                self.assertIn(
                    STANDALONE_INSTALL,
                    {
                        token.content.strip()
                        for token in MARKDOWN_PARSER.parse(markdown)
                        if token.type == "fence" and token.info == "console"
                    },
                )
                self.assertFalse(
                    any("rsync" in line and "--delete" in line for line in commands)
                )
                self.assertIn(f"${NAME}:{NAME}", prompts)
                self.assertIn(f"${NAME}", prompts)
                other = "japanese-verb-collocation-audit"
                self.assertIn(f"${NAME}:{NAME} ${other}:{other}", prompts)
                self.assertIn(
                    "python3 -m json.tool plugin/.codex-plugin/plugin.json", commands
                )

    def test_link_and_anchor_parsing_ignores_initial_utf8_bom(self):
        markdown = "\ufeff[guide]: missing.md\n\n[guide]\n"
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)), ["missing.md"]
        )
        self.assertEqual(markdown_document_anchors("\ufeff# Guide\n"), {"guide"})

    def test_japanese_footnotes_only_contribute_authored_links(self):
        markdown = (
            "本文[^1]。詳細[^2]。\n\n"
            "[^1]: 補足です。\n"
            "[^2]: [手順](guide.md)と![図](diagram.png)を参照してください。\n"
        )
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)), ["guide.md", "diagram.png"]
        )

    def test_local_links_require_git_inventory_membership(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
            (root / ".venv").mkdir()
            (root / ".venv/local.md").touch()
            (root / "empty").mkdir()
            page = root / "README.md"
            for target in (
                ".git/config",
                ".venv",
                ".venv/local.md",
                "empty/",
                "missing.md",
            ):
                with self.subTest(target=target):
                    page.write_text(f"[link]({target})", encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, "Git inventory"):
                        assert_local_markdown_links_resolve(self, [page], root)

    def test_remote_placeholders_do_not_interrupt_local_link_checks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            page = root / "links.md"
            remote = "[admin](https://[host:port]/admin) ![icon](//[host:port]/icon)"
            page.write_text(f"{remote} [local](guide.md)", encoding="utf-8")
            self.assertEqual(list(local_targets(page, {page})), [root / "guide.md"])
            page.write_text(f"{remote} [bad](missing/../guide.md)", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "missing"):
                list(local_targets(page, {page}))

    def test_fixture_git_commands_are_isolated_from_the_caller(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            caller = base / "caller"
            caller.mkdir()
            init_fixture_repository(caller)
            config = caller / ".git/config"
            original = config.read_bytes()

            root = base / "fixture"
            root.mkdir()
            (root / "guide.md").touch()
            with patch.dict(
                os.environ,
                GIT_DIR=str(caller / ".git"),
                GIT_WORK_TREE=str(caller),
                GIT_COMMON_DIR=str(caller / ".git"),
                GIT_INDEX_FILE=str(caller / ".git/index"),
            ):
                init_fixture_repository(root)
                paths = repository_paths(root)

            self.assertEqual(config.read_bytes(), original)
            self.assertIn(root / "guide.md", paths)

    def test_fixture_ignores_global_excludes_but_honors_gitignore(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            template = base / "template"
            excludes = template / "info/exclude"
            excludes.parent.mkdir(parents=True)
            excludes.write_text("docs/\n", encoding="utf-8")
            config = base / "gitconfig"
            config.write_text(
                f'[core]\n    excludesFile = "{excludes.as_posix()}"\n'
                f'[init]\n    templateDir = "{template.as_posix()}"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config)):
                init_fixture_repository(root)
                (root / ".gitignore").write_text("docs/local.md\n", encoding="utf-8")
                (root / "docs").mkdir()
                (root / "docs/guide.md").touch()
                (root / "docs/local.md").touch()
                paths = repository_paths(root)
            self.assertIn(root / "docs/guide.md", paths)
            self.assertNotIn(root / "docs/local.md", paths)

    def test_repository_paths_exclude_local_files_and_empty_directories(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
            (root / ".venv").mkdir()
            (root / ".venv/pyvenv.cfg").touch()
            (root / "empty").mkdir()
            (root / "docs/guide").mkdir(parents=True)
            (root / "docs/guide/page.md").touch()

            paths = repository_paths(root)
            for name in (".git", ".git/config", ".venv", ".venv/pyvenv.cfg", "empty"):
                self.assertNotIn(root / name, paths)
            for name in (".", "docs", "docs/guide", "docs/guide/page.md"):
                self.assertIn(root / name, paths)

    def test_inventory_normalizes_the_repository_root(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            (root / "docs").mkdir()
            page = root / "docs/guide.md"
            page.write_text(
                "# Guide\n\n[guide](/docs/guide.md#guide)\n", encoding="utf-8"
            )
            with chdir(root):
                for spelling in (Path("."), root / "docs" / ".."):
                    with self.subTest(root=spelling):
                        documents = repository_markdown_documents(spelling)
                        self.assertEqual(documents, [page])
                        assert_local_markdown_links_resolve(self, documents, spelling)
                        assert_local_markdown_links_resolve(
                            self, [spelling / "docs/guide.md"], spelling
                        )

    def test_inventory_propagates_document_access_errors(self) -> None:
        stat = Path.stat

        def check_access(path, **kwargs):
            if path == ROOT / "README.md":
                raise PermissionError(errno.EACCES, "Access denied", str(path))
            return stat(path, **kwargs)

        with (
            patch.object(Path, "stat", check_access),
            self.assertRaises(PermissionError),
        ):
            repository_markdown_documents(ROOT)

    def test_non_utf8_git_entry_does_not_abort_inventory(self) -> None:
        files = b"README.md\0" + "日本語.txt".encode("cp932") + b"\0LICENSE\0"

        def windows_decode(value: bytes) -> str:
            return value.decode("utf-8", errors="surrogatepass")

        # Windows subprocess also uses os.fsdecode to convert its working directory.
        with patch.object(subprocess, "check_output", return_value=files) as listing:
            paths = repository_paths(ROOT, decode_name=windows_decode)
        self.assertIn("--cached", listing.call_args.args[0])
        self.assertIn(ROOT / "README.md", paths)
        self.assertIn(ROOT / "LICENSE", paths)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX filename semantics")
    def test_percent_encoded_links_preserve_filename_bytes(self) -> None:
        with TemporaryDirectory() as tmp:
            page = Path(tmp).resolve() / "links.md"
            page.write_text(
                "[one](%93%FA%96%7B.txt) ![two](%94%FA%96%7B.txt)",
                encoding="utf-8",
            )
            targets = list(local_targets(page, {page}))
            self.assertEqual(
                [os.fsencode(target.name) for target in targets],
                [b"\x93\xfa\x96\x7b.txt", b"\x94\xfa\x96\x7b.txt"],
            )

    def test_trailing_slash_requires_a_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            page = root / "links.md"
            (root / "docs").mkdir()
            (root / "docs/guide.md").touch()
            (root / "pic.png").touch()
            paths = {page, root / "docs", root / "docs/guide.md", root / "pic.png"}
            for link in (
                "[guide](docs/guide.md/)",
                "![image](pic.png/)",
                "[x](pic.png%2F)",
            ):
                with self.subTest(link=link):
                    page.write_text(link, encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, "directory"):
                        list(local_targets(page, paths))
            page.write_text("[docs](docs/?view=tree#top)", encoding="utf-8")
            self.assertEqual(list(local_targets(page, paths)), [root / "docs"])

    def test_markdown_links_check_directories_before_parent_traversal(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            init_fixture_repository(root)
            (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
            (root / ".venv").mkdir()
            (root / "docs").mkdir()
            (root / "docs/guide.md").touch()
            page = root / "README.md"
            page.touch()
            paths = repository_paths(root)
            for link in (
                "missing/../README.md",
                ".venv/%2E%2E/README.md",
                "README.md/../README.md",
                "../repo/README.md",
            ):
                with self.subTest(link=link):
                    page.write_text(f"[guide]({link})", encoding="utf-8")
                    with self.assertRaises(AssertionError):
                        list(local_targets(page, paths))

            page.write_text("[guide](docs/../README.md)", encoding="utf-8")
            self.assertEqual(list(local_targets(page, paths)), [page])

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlink resolution")
    def test_inventory_respects_os_symlink_limit(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            previous = root / "guide.md"
            previous.touch()
            (root / "here").symlink_to(".", target_is_directory=True)
            for index in range(64):
                link = root / f"alias-{index}.md"
                link.symlink_to(previous.name)
                try:
                    link.stat()
                except OSError as exc:
                    self.assertEqual(exc.errno, errno.ELOOP)
                    paths = repository_paths(root)
                    self.assertIn(previous, paths)
                    self.assertNotIn(link, paths)
                    repeated = "here/" * (index + 1) + "guide.md"
                    with self.assertRaisesRegex(AssertionError, "Cannot traverse"):
                        local_link_target(root / "guide.md", repeated, paths)
                    return
                previous = link
            self.skipTest("The host can traverse all 64 links")

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlink resolution")
    def test_symlink_requires_a_populated_intermediate_directory(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            guide = root / "guide.md"
            guide.touch()
            alias = root / "alias.md"
            alias.symlink_to("docs/../guide.md")
            self.assertNotIn(alias, repository_paths(root))

            (root / "docs").mkdir()
            (root / ".gitignore").write_text("docs/local.txt\n", encoding="utf-8")
            (root / "docs/local.txt").touch()
            self.assertTrue(alias.is_file())
            self.assertNotIn(alias, repository_paths(root))

            (root / "docs/page.md").touch()
            self.assertIn(alias, repository_paths(root))

    def test_windows_link_prefixes_preserve_intermediate_directories(self) -> None:
        for extended, ordinary in (
            (r"\\?\C:\repo", r"C:\repo"),
            (r"\\?\UNC\server\share\repo", r"\\server\share\repo"),
        ):
            with self.subTest(extended=extended):
                target = PureWindowsPath(extended) / "ignored/../guide.md"
                self.assertEqual(
                    link_comparison_path(target),
                    PureWindowsPath(ordinary) / "ignored/../guide.md",
                )

    def test_relative_links_under_a_symlinked_document_parent(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            guide = root / "content/guide"
            guide.mkdir(parents=True)
            (guide / "index.md").write_text(
                "[guide](guide.md) [home](../home.md)", encoding="utf-8"
            )
            (guide / "guide.md").touch()
            (root / "content/home.md").touch()
            try:
                (root / "docs").symlink_to(
                    guide.relative_to(root), target_is_directory=True
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Creating symlinks requires Windows privileges")
                raise

            init_fixture_repository(root)
            # Git still lists the old index.md until the directory move is staged.
            names = (
                b"docs\0docs/index.md\0content/guide/index.md\0"
                b"content/guide/guide.md\0content/home.md\0"
            )
            with patch.object(subprocess, "check_output", return_value=names):
                paths = repository_paths(root)
            self.assertEqual(
                list(local_targets(root / "docs/index.md", paths)),
                [guide / "guide.md", root / "content/home.md"],
            )

    def test_inventory_checks_symlinks_before_following_them(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            init_fixture_repository(root)
            page = root / "README.md"
            page.touch()
            outside = root.parent / "private"
            ignored = root / ".local"
            for directory in (outside, ignored):
                directory.mkdir()
                (directory / "guide.md").touch()
            try:
                (root / "data").symlink_to(outside, target_is_directory=True)
                (root / "chain").symlink_to(Path("data") / "guide.md")
                (root / "local").symlink_to(Path(".local") / "guide.md")
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Creating symlinks requires Windows privileges")
                raise

            # The index may still list files below a directory replaced by a link.
            names = b"README.md\0data\0data/guide.md\0chain\0local\0"
            stat = Path.stat
            resolve = Path.resolve

            def check_stat(path, *, follow_symlinks=True):
                if (
                    path.is_relative_to(outside)
                    or path.is_relative_to(ignored)
                    or path == root / "data/guide.md"
                    or (
                        follow_symlinks
                        and path in {root / "data", root / "chain", root / "local"}
                    )
                ):
                    raise PermissionError(errno.EACCES, "Access denied", str(path))
                return stat(path, follow_symlinks=follow_symlinks)

            def check_resolve(path, strict=False):
                if path.is_relative_to(root.parent) and path not in {root, page}:
                    self.fail(f"Prematurely resolved {path}")
                return resolve(path, strict=strict)

            with (
                patch.object(subprocess, "check_output", return_value=names),
                patch.object(Path, "stat", check_stat),
                patch.object(Path, "resolve", check_resolve),
            ):
                self.assertEqual(repository_paths(root), {root, page})

    def test_markdown_symlinks_stay_within_git_inventory(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "repo"
            root.mkdir()
            init_fixture_repository(root)
            (root / ".gitignore").write_text(".local/\nhidden-dir\n", encoding="utf-8")
            (root / ".local").mkdir()
            (root / "docs/pages").mkdir(parents=True)
            (root / "docs/pages/guide.md").touch()
            (root / "docs/index.md").touch()
            page = root / "links.md"
            page.write_text(
                "[guide](manual/guide.md) [index](manual/../index.md)",
                encoding="utf-8",
            )
            (root / "excluded").mkdir()
            external = root.parent / "external.md"
            (root / ".local/notes.md").touch()
            external.touch()
            (root / "guide.md").write_text("[link](next.md)", encoding="utf-8")
            try:
                # Use native separators in relative symlink targets on Windows.
                (root / "notes.md").symlink_to(Path(".local") / "notes.md")
                (root / "outside.md").symlink_to(external)
                (root / "absolute.md").symlink_to(root / "guide.md")
                if os.name == "posix":
                    (root / "broken.md").symlink_to("missing/../guide.md")
                (root / "alias.md").symlink_to("guide.md")
                (root / "chain.md").symlink_to("alias.md")
                (root / "loop").symlink_to("loop")
                (root / "here").symlink_to(".", target_is_directory=True)
                (root / "twice.md").symlink_to(Path("here") / "here" / "guide.md")
                (root / ".local/hidden").symlink_to(Path("..") / "guide.md")
                (root / "via-ignored.md").symlink_to(Path(".local") / "hidden")
                (root / "hidden-dir").symlink_to(".", target_is_directory=True)
                (root / "via-dir.md").symlink_to(Path("hidden-dir") / "guide.md")
                (root / "manual").symlink_to(
                    Path("docs") / "pages", target_is_directory=True
                )
                (root / "excluded/only.md").symlink_to(external)
                (root / "unpopulated").symlink_to("excluded", target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("Creating symlinks requires Windows privileges")
                raise

            self.assertTrue(
                (root / "manual/guide.md").samefile(root / "docs/pages/guide.md")
            )
            paths = repository_paths(root)
            self.assertIn(root / "manual", paths)
            self.assertEqual(
                list(local_targets(page, paths)),
                [root / "docs/pages/guide.md", root / "docs/index.md"],
            )
            self.assertNotIn(root / "excluded", paths)
            self.assertNotIn(root / "loop", paths)
            if os.name == "posix":
                self.assertNotIn(root / "broken.md", paths)
            self.assertNotIn(root / "unpopulated", paths)
            with patch.object(Path, "read_text") as read:
                for name in ("notes.md", "outside.md", "via-ignored.md", "via-dir.md"):
                    self.assertNotIn(root / name, paths)
                    with self.assertRaises(ValueError):
                        list(local_targets(root / name, paths))
                read.assert_not_called()
            for name in ("absolute.md", "alias.md", "chain.md", "twice.md"):
                self.assertEqual(
                    list(local_targets(root / name, paths)), [root / "next.md"]
                )

            error = OSError(errno.EIO, "Cannot read symlink")
            with patch(f"{__name__}.links_are_listed", side_effect=error):
                with self.assertRaises(OSError) as raised:
                    repository_paths(root)
                self.assertIs(raised.exception, error)

    def test_document_inventory_uses_git_ignored_boundaries(self):
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            init_fixture_repository(root)
            (root / ".gitignore").write_text(
                ".venv/\nvenv/\nenv/\n.tox/\n",
                encoding="utf-8",
            )
            repository_documents = (
                root / "README.md",
                root / ".github" / "PULL_REQUEST_TEMPLATE.md",
                root / "docs" / "setup" / "guide.md",
                root / "skills" / "example" / "SKILL.md",
            )
            environment_documents = (
                root / ".venv" / "package" / "README.MD",
                root / "venv" / "package" / "guide.markdown",
                root / "env" / "package" / "notes.MarkDown",
                root / ".tox" / "package" / "README.md",
            )
            for document in (*repository_documents, *environment_documents):
                document.parent.mkdir(parents=True, exist_ok=True)
                document.write_text("[missing](not-installed.md)\n", encoding="utf-8")

            self.assertEqual(
                repository_markdown_documents(root),
                sorted(repository_documents),
            )

    def test_document_inventory_supports_common_markdown_suffixes(self):
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            init_fixture_repository(root)
            supported_documents = (
                root / "uppercase" / "README.MD",
                root / "long-form" / "guide.markdown",
                root / "mixed-case" / "notes.MarkDown",
            )
            unsupported_documents = (
                root / "docs" / "guide.mdx",
                root / "docs" / "guide.md.txt",
                root / "README",
            )
            for document in (*supported_documents, *unsupported_documents):
                document.parent.mkdir(parents=True, exist_ok=True)
                document.write_text("[missing](not-installed.md)\n", encoding="utf-8")

            self.assertEqual(
                repository_markdown_documents(root),
                sorted(supported_documents),
            )

    def test_markdown_link_parser_handles_destinations_and_literal_code(self):
        markdown = r"""
[nested](docs/setup(legacy).md)
[title](docs/setup(legacy).md "Legacy setup")
[angle](<docs/setup (legacy).md> 'Legacy setup')
[escaped](docs/setup\(legacy\).md)
![image](images/diagram(legacy).png)
`[inline code](missing-inline.md)`
``[longer code span](missing-longer.md)``
\[escaped label](missing-escaped.md)
```text
[fenced](missing-fenced.md)
```
~~~
[tilde fenced](missing-tilde.md)
~~~
````
```
[inside long fence](missing-long-fence.md)
```
````
` unmatched [real](ok.md)

    [indented code](missing-indented.md)
\t[tab-indented code](missing-tab.md)

paragraph
    [paragraph continuation](continuation.md)
<!-- [comment](missing-comment.md) -->
[outer [inner](inner.md)](missing-outer.md)
[not a link](

missing-blank-line.md)
[multiline title](docs/multiline.md "first
second")
"""
        markdown = markdown.replace(
            r"\t[tab-indented code]",
            "\t[tab-indented code]",
        )
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)),
            [
                "docs/setup(legacy).md",
                "docs/setup(legacy).md",
                "docs/setup%20(legacy).md",
                "docs/setup(legacy).md",
                "images/diagram(legacy).png",
                "ok.md",
                "continuation.md",
                "inner.md",
                "docs/multiline.md",
            ],
        )

    def test_markdown_link_parser_resolves_reference_links(self):
        markdown = """
[full][setup]
[collapsed][]
[shortcut]
![diagram][asset]

[setup]: docs/full.md "Setup"
[collapsed]: docs/collapsed.md
[shortcut]: docs/shortcut.md
[asset]: images/diagram.png
"""
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)),
            [
                "docs/full.md",
                "docs/collapsed.md",
                "docs/shortcut.md",
                "images/diagram.png",
            ],
        )

    def test_markdown_link_parser_inspects_raw_html_links_and_images(self):
        markdown = """
<a href="docs/block.html">block link</a>
<img src="images/block.png" alt="Block image">

Inline <A HREF=docs/inline.html>link</A> and
<IMG SRC=images/inline.png ALT="Inline image">.

<!-- <a href="missing-comment.html">comment example</a> -->
`<img src="missing-code.png">`
```html
<a href="missing-fence.html">fenced example</a>
```

<script><a href="missing-script.html">script example</a></script>
<style><a href="missing-style.html">style example</a></style>
<textarea><img src="missing-textarea.png"></textarea>

[Markdown link](docs/markdown.md)
![Markdown image](images/markdown.png)
"""
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)),
            [
                "docs/block.html",
                "images/block.png",
                "docs/inline.html",
                "images/inline.png",
                "docs/markdown.md",
                "images/markdown.png",
            ],
        )

    def test_srcset_preserves_url_commas_and_skips_descriptors(self):
        markdown = """
<picture>
  <source srcset="small.png 320w,large.png 640w">
  <img src="fallback.png" srcset="data:image/png;base64,AAAA 1x,
       light,dark.png 2x, https://example.com/large.png 3x">
</picture>

<img srcset="one.png, two.png 2x" SRCSET="duplicate.png">
"""
        self.assertEqual(
            list(iter_markdown_destinations(markdown)),
            [
                MarkdownDestination(url, is_hyperlink=False)
                for url in (
                    "small.png",
                    "large.png",
                    "fallback.png",
                    "data:image/png;base64,AAAA",
                    "light,dark.png",
                    "https://example.com/large.png",
                    "one.png",
                    "two.png",
                )
            ],
        )

    def test_srcset_candidates_must_belong_to_the_git_inventory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            init_fixture_repository(root)
            (root / ".gitignore").write_text("ignored.png\n", encoding="utf-8")
            (root / "ignored.png").touch()
            (root / "light.png").touch()
            page = root / "README.md"
            page.write_text(
                '<img src="light.png" srcset="data:image/png;base64,AAAA 1x, light.png 2x">',
                encoding="utf-8",
            )
            assert_local_markdown_links_resolve(self, [page], root)
            for markup, target in (
                (
                    '<picture><source srcset="dark.png"><img src="light.png"></picture>',
                    "dark.png",
                ),
                (
                    '<img src="light.png" srcset="light.png 1x, ignored.png 2x">',
                    "ignored.png",
                ),
            ):
                with self.subTest(markup=markup):
                    page.write_text(markup, encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, re.escape(target)):
                        assert_local_markdown_links_resolve(self, [page], root)

    def test_markdown_link_parser_ignores_raw_html_literal_blocks(self):
        for tag in ("pre", "script", "style", "textarea"):
            with self.subTest(tag=tag):
                markdown = f"""<{tag} data-example="true">
[example](missing.md)
</{tag}>
[outside](outside.md)
"""
                self.assertEqual(
                    list(iter_markdown_link_destinations(markdown)),
                    ["outside.md"],
                )

        self.assertEqual(
            list(
                iter_markdown_link_destinations(
                    "<SCRIPT>\n[example](missing.md)\n"
                    "</style> [same line](missing-suffix.md)\n"
                    "[outside](outside.md)\n"
                )
            ),
            ["outside.md"],
        )
        self.assertEqual(
            list(
                iter_markdown_link_destinations(
                    "prefix <pre>[inline](inside.md)</pre>\n"
                )
            ),
            ["inside.md"],
        )
        self.assertEqual(
            list(
                iter_markdown_link_destinations(
                    "- <pre>\n  [example](missing.md)\n- [outside](outside.md)\n"
                )
            ),
            ["outside.md"],
        )

    def test_markdown_link_parser_preserves_markdown_boundaries(self):
        markdown = """
> ```text
> [code][missing]
> ```

- <pre>
  [example](missing.md)
  </pre>

[text <span data-example="][missing]">
[invalid](<span>suffix)
[outside](outside.md)

[missing]: missing.md
"""
        self.assertEqual(
            list(iter_markdown_link_destinations(markdown)),
            ["outside.md"],
        )

    def test_markdown_document_anchors_follow_github_heading_rules(self):
        markdown = """
# Testing
## Markup *and* `code`: 日本語!

Setext Heading
==============

## Echo
## Echo
## Echo-1
## Echo
###### Level Six
## ![Architecture](diagram.svg) Diagram
## Before ![Architecture](diagram.svg) After
## Diagram ![Architecture](diagram.svg)
## 😄 Emoji
## Привет non-latin 你好

<a name="custom anchor"></a>
<a name="literal%20anchor"></a>
<script id="script-id"><a name="script-anchor"></a></script>
<iframe id="iframe-id"></iframe>
<textarea id="textarea-id"></textarea>

`<a name="code-anchor"></a>`
<!-- <span id="comment-anchor"></span> -->
"""
        self.assertEqual(
            markdown_document_anchors(markdown),
            {
                "-diagram",
                "-emoji",
                "before--after",
                "custom anchor",
                "diagram-",
                "echo",
                "echo-1",
                "echo-1-1",
                "echo-2",
                "level-six",
                "literal%20anchor",
                "markup-and-code-日本語",
                "привет-non-latin-你好",
                "setext-heading",
                "testing",
            },
        )
        self.assertEqual(
            github_heading_slug(" Leading\tand punctuation! "),
            "-leadingand-punctuation-",
        )

    def test_local_markdown_paths_use_document_and_repository_roots(self):
        with TemporaryDirectory() as temporary_directory:
            repository_root = Path(temporary_directory).resolve()
            document = repository_root / "docs" / "guide.md"
            document.parent.mkdir()
            paths = {repository_root, document.parent, document}
            for name in ("NotLeonian", "NotLeonian/japanese-nominalization-audit"):
                directory = repository_root / name
                directory.mkdir()
                paths.add(directory)
            cases = (
                ("setup.md", document.parent / "setup.md"),
                ("../README.md", repository_root / "README.md"),
                ("/README.md?plain=1#readme", repository_root / "README.md"),
                ("/", repository_root),
                (
                    "/NotLeonian/japanese-nominalization-audit/issues",
                    repository_root
                    / "NotLeonian"
                    / "japanese-nominalization-audit"
                    / "issues",
                ),
                ("#section", document.resolve()),
                ("?plain=1", None),
                ("https://example.com/guide", None),
                ("//cdn.example.com/guide", None),
            )
            for target, expected in cases:
                with self.subTest(target=target):
                    self.assertEqual(
                        resolve_markdown_local_path(
                            document,
                            repository_root,
                            target,
                            paths,
                        ),
                        expected,
                    )

    def test_local_markdown_link_fragments_are_validated(self):
        with TemporaryDirectory() as temporary_directory:
            repository_root = Path(temporary_directory).resolve()
            document = repository_root / "guide.md"
            init_fixture_repository(repository_root)
            target_document = repository_root / "target.MD"
            asset = repository_root / "asset.svg"
            target_document.write_text(
                """# Target Section

## 日本語の見出し

<a name="custom anchor"></a>
<a name="literal%20anchor"></a>
<a name="one" NAME="two"></a>
<a name="" name="three"></a>
""",
                encoding="utf-8",
            )
            asset.write_text('<svg id="symbol"></svg>\n', encoding="utf-8")
            document.write_text(
                """# Source Section

[fragment only](#source-section)
[cross-document](target.MD#target-section)
[repository root](/target.MD#target-section)
[encoded Unicode](target.MD#%E6%97%A5%E6%9C%AC%E8%AA%9E%E3%81%AE%E8%A6%8B%E5%87%BA%E3%81%97)
[custom anchor](target.MD#custom%20anchor)
[literal percent anchor](target.MD#literal%20anchor)
[first attribute](target.MD#one)
[document top](target.MD#TOP)
[source line](target.MD?plain=1#L2)
[source line range](target.MD?view=source&plain=%31#L1-L4)
[browser text fragment](target.MD#:~:text=Target%20Section)
[SVG fragment](asset.svg#symbol)
![image fragment](target.MD#not-a-heading)
<a href="target.MD#target-section">raw HTML link</a>
<img src="target.MD#not-a-heading" alt="raw HTML image">
[empty fragment](target.MD#)
""",
                encoding="utf-8",
            )

            assert_local_markdown_links_resolve(
                self,
                [document],
                repository_root,
            )

            broken_targets = (
                ("target.MD#tesing", "does not match"),
                ("target.MD#two", "does not match"),
                ("target.MD#three", "does not match"),
                ("#sorce-section", "does not match"),
                (
                    "target.MD?plain=1#target-section",
                    "does not use a GitHub source line fragment",
                ),
                ("target.MD?plain=1#L999", "refers outside"),
                ("target.MD?plain=1#L4-L2", "refers outside"),
            )
            for broken_target, error_pattern in broken_targets:
                with self.subTest(broken_target=broken_target):
                    document.write_text(
                        f"# Source Section\n\n[broken]({broken_target})\n",
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(AssertionError, error_pattern):
                        assert_local_markdown_links_resolve(
                            self,
                            [document],
                            repository_root,
                        )

            document.write_text(
                '<a href="target.MD#tesing">broken raw HTML link</a>\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(AssertionError, "does not match"):
                assert_local_markdown_links_resolve(
                    self,
                    [document],
                    repository_root,
                )

    def test_local_markdown_links_resolve_inside_the_repository(self):
        documents = repository_markdown_documents(ROOT)
        self.assertTrue(
            {ROOT / "README.md", ROOT / "README.ja.md", SKILL / "SKILL.md"}.issubset(
                documents
            )
        )
        assert_local_markdown_links_resolve(self, documents, ROOT)

    def test_readmes_and_workflow_use_the_same_test_command(self):
        for path in (
            ROOT / "README.md",
            ROOT / "README.ja.md",
            ROOT / "CONTRIBUTING.md",
            WORKFLOW_PATH,
        ):
            contents = (
                path.read_text(encoding="utf-8")
                if path == WORKFLOW_PATH
                else read_markdown(path, self.paths)
            )
            for command in (TEST_DEPENDENCY_COMMAND, TEST_COMMAND):
                with self.subTest(path=path.relative_to(ROOT), command=command):
                    self.assertIn(command, contents)

    def test_contributing_documents_the_python_checks(self):
        contributing = read_markdown(ROOT / "CONTRIBUTING.md", self.paths)
        for command in PYTHON_CHECK_COMMANDS:
            with self.subTest(command=command):
                self.assertIn(command, contributing)

    def test_documentation_language_policy(self):
        japanese_documents = {
            ROOT / "README.ja.md",
            SKILL / "SKILL.md",
        }
        documents = set(repository_markdown_documents(ROOT))
        english_documents = sorted(documents - japanese_documents)
        self.assertTrue(english_documents)

        for path in english_documents:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsNone(
                    JAPANESE_CHARACTER_PATTERN.search(read_markdown(path, self.paths))
                )

        self.assertIsNotNone(
            HIRAGANA_PATTERN.search(read_markdown(ROOT / "README.ja.md", self.paths))
        )

    def test_readmes_link_to_each_other(self):
        self.assertIn(
            "[Japanese](README.ja.md)",
            read_markdown(ROOT / "README.md", self.paths),
        )
        self.assertIn(
            "[English](README.md)",
            read_markdown(ROOT / "README.ja.md", self.paths),
        )

    def test_python_check_configuration_targets_python_3_13(self):
        with PYPROJECT_PATH.open("rb") as file:
            config = tomllib.load(file)

        tools = config["tool"]
        self.assertEqual(tools["mypy"]["python_version"], "3.13")
        self.assertEqual(tools["pyright"]["pythonVersion"], "3.13")
        self.assertEqual(tools["pyright"]["venv"], ".venv")
        self.assertEqual(tools["pyright"]["venvPath"], "..")
        self.assertEqual(tools["ruff"]["target-version"], "py313")
        self.assertEqual(tools["ruff"]["format"]["quote-style"], "preserve")
        self.assertEqual(tools["ruff"]["lint"]["extend-select"], ["I"])

    def test_workflow_covers_supported_operating_systems(self):
        workflow = WORKFLOW_PATH.read_text(encoding="utf-8")

        self.assertIn("runs-on: ${{ matrix.os }}", workflow)
        runner_matrix = "\n".join(
            f"          - {runner}" for runner in SUPPORTED_CI_RUNNERS
        )
        self.assertIn(runner_matrix, workflow)

        self.assertRegex(
            workflow,
            r"(?m)^[ \t]+uses: actions/setup-python@[^\s#]+[ \t]*$",
        )
        self.assertIn('python-version: "3.13"', workflow)
        self.assertIn(TEST_DEPENDENCY_COMMAND, workflow)

    def test_workflow_avoids_duplicate_pull_request_branch_runs(self):
        workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn(
            """on:
  pull_request:
  push:
    branches:
      - main
  workflow_dispatch:
""",
            workflow,
        )

    def test_test_dependencies_are_pinned(self):
        requirements = REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [requirement.partition("==")[0] for requirement in requirements],
            [
                "markdown-it-py",
                "mdit-py-plugins",
                "mdurl",
                "mypy",
                "pyright",
                "ruff",
            ],
        )
        for requirement in requirements:
            with self.subTest(requirement=requirement):
                self.assertRegex(
                    requirement,
                    r"\A[a-z][a-z0-9-]*==[0-9][a-zA-Z0-9.!+_-]*\Z",
                )


if __name__ == "__main__":
    unittest.main()
