# Contributing

Contributions to `japanese-nominalization-audit` are welcome.

## Scope

Keep changes focused on the plugin's purpose: detecting and repairing ad hoc
compound nouns, compressed noun chains, and excessive nominalization in
Japanese technical documentation.

Do not turn the skill into a general Japanese style guide, translation guide,
proofreader, terminology authority, or technical-correctness checker. Avoid
unrelated rewrites for tone, politeness, punctuation, vocabulary, or document
structure.

Changes to how verbs combine with subjects, objects, and other complements
belong in [japanese-verb-collocation-audit](https://github.com/NotLeonian/japanese-verb-collocation-audit).
Keep both skills independently usable. When testing them together, select
both explicitly and check the verbs introduced by any noun phrase rewrites.

For substantial behavioral changes, open an issue before preparing a pull
request.

## Documentation and Language

[SKILL.md](plugin/skills/japanese-nominalization-audit/SKILL.md) is the
authoritative skill definition.

When changing its behavior:

- update `README.md` and `README.ja.md` where necessary;
- preserve the same technical meaning in both READMEs;
- write all files except `README.ja.md` in English;
- retain Japanese expressions where they are examples, protected tokens, or
  necessary subject matter inside the skill definition; and
- keep the documented scope and limitations accurate.

The plugin manifest and the skill metadata have separate version scopes. Bump
the plugin version for packaging changes and the skill metadata version for
changes to its instruction contract. A change may require one or both.

## Packaging

Register the repository root as the marketplace. Keep the plugin manifest
and the complete skill directory under `plugin/`. Codex copies everything
in that directory, including Git-ignored files, into its local cache. Keep
test fixtures, environment files, and development tools outside it. Update
the expected file set in [the tests](tests/test_repository.py) when adding
files to the distribution.

## Terminology and Examples

Treat established terminology as an evidence question. Prefer, in order:

1. explicit project definitions and terminology decisions;
2. consistent first-party use in authoritative project documentation;
3. standards, vendor documentation, dictionaries, and respected field
   references; and
4. independent exact-phrase usage with the same technical meaning.

Do not use one repository occurrence or a context-free search result as proof
that a term is established. When no Japanese translation is established, do
not invent a katakana transliteration merely to localize the term. Consider
the original-language form, but retain katakana terminology that is already
established.

Add only independently authored examples or examples whose license clearly
permits reuse. Do not import distinctive example sets or explanatory wording
from an incompatible source.

## Testing Changes

Create a Python 3.13 virtual environment at `.venv` in the root of the Git
working tree. Activate it with `source .venv/bin/activate` in Bash or Zsh,
or `.venv\Scripts\Activate.ps1` in PowerShell on Windows. Install the pinned
packages and run the tests.

```console
python -m pip install --disable-pip-version-check -r tests/requirements.txt
python -B -m unittest discover -s tests -p 'test_*.py' -v
```

GitHub Actions runs automatically for pull requests and pushes to `main`.
Pushes to non-`main` pull request branches therefore produce only the
pull-request-triggered run. The workflow can also be dispatched manually. Each
run installs the pinned packages and runs the same suite on Windows, macOS, and
Ubuntu with Python 3.13. The suite validates the manifests, their cross-file
metadata, skill discovery, the core instruction contract, the Python check
configuration, and local documentation links.

The checker reads `.md` and `.markdown` files, matching extensions without
regard to case. Documents and local targets must belong to the same Git
inventory. It includes tracked and non-ignored untracked files present in
the working tree and their parent directories. Every symlink, intermediate
directory, and final destination must belong to the inventory, even before
`..`. A trailing slash requires a directory. The checker uses the filesystem
encoding for Git filenames and percent-encoded local paths. It skips Git
entries the host cannot decode and reports undecodable local links.

For Markdown hyperlink targets, nonempty fragments must match a generated
heading anchor or an explicit `<a name>` custom anchor. The local heading-anchor
generator implements GitHub's documented rules, but it is not a live comparison
with GitHub rendering. Markdown source-line links such as `?plain=1#L10` are
checked against the target file's line range instead. Fragments for other file
formats and browser text-fragment directives such as `#:~:text=example` are not
checked. The CommonMark parser also handles tables and footnotes. The
checker inspects links and images in footnote text and raw HTML. It checks
each local image in an `img` or `source` element's `srcset` as well as the
`img` element's `src`. For duplicate HTML attributes, only the first value
counts. The checker skips remote URLs and links generated for footnote
markers. The suite does not replace the behavioral checks below.

The requirements file also pins Ruff, mypy, and Pyright. Run the Python checks
from the repository root after installing it:

```console
ruff format --check --config tests/pyproject.toml tests/test_repository.py
ruff check --config tests/pyproject.toml tests/test_repository.py
mypy --config-file tests/pyproject.toml tests/test_repository.py
pyright --project tests/pyproject.toml tests/test_repository.py
```

These commands use the Python 3.13 settings in `tests/pyproject.toml`. To apply
formatting, omit `--check` from the first command. The Pyright configuration
resolves installed packages from `.venv` at the repository root; install the
test packages in that environment or override the virtual-environment settings
locally when using a different environment.

Review behavioral changes against examples that cover:

- an accidental compound noun that hides an event or state;
- a long noun sequence with more than one plausible internal relationship;
- an established term that must remain unchanged;
- a project-defined term supported by authoritative documentation;
- a technical term without an established Japanese translation;
- a protected identifier or interface label;
- a user-imposed audit boundary; and
- an uncertain term that should be reported instead of rewritten.

Candidate-search examples in the skill are discovery aids, not automatic
classification tests. Always inspect the surrounding proposition and confirm
that a rewrite preserves the actor, object, condition, timing, negation,
modality, and causal direction.

Check the JSON files and the working tree before submitting a change.

```console
python3 -m json.tool plugin/.codex-plugin/plugin.json
python3 -m json.tool .agents/plugins/marketplace.json
git diff --check
```

For a local Codex test, run these commands from the repository root.

```console
codex plugin marketplace add "$PWD"
codex plugin add japanese-nominalization-audit@japanese-nominalization-audit
```

Test the [standalone installation](README.md#standalone-skill) in a separate
POSIX environment. For each installation, start a new Codex thread and select
the skill by the name shown in Codex. The linked skill may also appear with
the plugin prefix.

## Pull Requests

A pull request should:

- explain the problem and the proposed behavior;
- identify changed limitations, terminology assumptions, or compatibility
  constraints;
- include documentation updates when behavior changes;
- describe the first-party documentation boundary used for any Japanese audit;
- distinguish clear corrections from uncertain or out-of-scope findings;
- avoid unrelated formatting or prose changes; and
- contain no generated or environment-specific files.

## License

By submitting a contribution, you agree that it may be distributed under the
[Apache License 2.0](LICENSE).
