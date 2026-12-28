# japanese-nominalization-audit

[Japanese](README.ja.md)

`japanese-nominalization-audit` is a Codex plugin containing an Agent Skill
for reviewing nominalization and compressed noun expressions in Japanese
technical documentation.

The [skill](plugin/skills/japanese-nominalization-audit/SKILL.md) remains
inactive unless the user explicitly selects it. Drafting or editing Japanese
prose, referring to the skill in plain text, or merely discussing, maintaining,
installing, or configuring it does not start an audit.

When the skill is active, it directs the agent to preserve events, states,
conditions, and causal relations as clauses instead of hiding them inside ad
hoc compound nouns.

The skill supplies points to examine during an audit. The user's instructions
determine when to audit and which text to examine. Invoking the skill alone
does not authorize an audit of existing documents.

## Behavior

The skill directs the agent to:

- inspect newly coined or weakly established compound nouns, excessive
  nominalization, and long noun sequences with unclear internal relations;
- inspect short expressions mixing Japanese and alphanumeric tokens, even
  when spaces or inline-code formatting separate the components;
- distinguish established technical terms and useful project-defined terms
  from context-specific shorthand and accidental coinages;
- expand unclear nouns into clauses that retain the actor, action, state,
  object, timing, condition, negation, modality, and causal direction;
- reconsider headings, table labels, and bold lead-ins when their layout
  forces a complete explanation into an invented noun phrase;
- use project definitions and authoritative field evidence before deciding
  that a term is established;
- review the text the user requested, including pre-existing documentation
  only when the user instructs it; and
- report uncertain terms and findings that fall outside the permitted scope.

When a technical term has no established Japanese translation, the skill
directs the agent not to create a katakana transliteration merely to make the
term look localized. The original-language form should remain an option,
especially when it is established or less ambiguous. This is not a rule to
replace established katakana terminology.

Source code, identifiers, API names, configuration keys, schema fields,
commands, product names, formal standards, exact quotations, legal text, and
fixed interface wording remain protected. Renaming a public interface is a
separate compatibility decision.

## Installation

Clone the repository outside `~/.agents/skills/`. If you run Codex on Windows,
install the [plugin](#plugin) using PowerShell. On macOS and Linux, use Bash
or Zsh to install either the plugin or the standalone skill.

```console
git clone https://github.com/NotLeonian/japanese-nominalization-audit.git
cd japanese-nominalization-audit
```

### Plugin

Register the repository root as a local marketplace and install the plugin.

```console
codex plugin marketplace add "$PWD"
codex plugin add japanese-nominalization-audit@japanese-nominalization-audit
```

Codex copies everything in `plugin/` into its cache, including files ignored
by Git. Keep local files such as `.env` and `.venv/` outside that directory.

If you installed version 0.1.0 from a working tree, its cache may contain a
copy of the entire checkout. After updating the checkout, remove the old
plugin and reinstall it from the registered marketplace.

```console
codex plugin remove japanese-nominalization-audit@japanese-nominalization-audit
codex plugin add japanese-nominalization-audit@japanese-nominalization-audit
```

### Standalone skill

Use these commands only in a POSIX environment where your shell and Codex
share the same home directory. If you use WSL, run both in the same WSL
distribution.

Check that `HOME` contains the absolute path to your home directory.
If `HOME` is unset, empty, or relative, the commands report an error and
stop before creating any directories or links.

If you run Codex on Windows or cannot create symbolic links, use the
[plugin](#plugin). By default,
[Git Bash copies the directory](https://gitforwindows.org/symbolic-links.html#creating-symbolic-links)
when you run `ln -s`, so updates to the checkout would not reach Codex.

Link the skill directory so Codex reads `SKILL.md` and the explicit
invocation policy in `agents/openai.yaml` directly from the checkout.

If you previously copied the skill or cloned the repository into
`~/.agents/skills/japanese-nominalization-audit/`, move that directory to an
unused location outside `~/.agents/skills/` first. Keep the entire
directory, including local edits and any `.git/` directory. If you moved
a checkout, update it to the latest version before creating the link.

Run these commands once from the repository root. If either `SKILL.md`
or `agents/openai.yaml` is missing, the commands stop before creating the
link. If an entry with the same name already exists, `ln` leaves it
untouched. Skip this step if the link already points to the intended
skill directory.

```console
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*|*_NT-*)
    echo "Use the Codex plugin on Windows." >&2
    false
    ;;
  *) true ;;
esac &&
case "${HOME-}" in
  /*)
    skill="$PWD/plugin/skills/japanese-nominalization-audit"
    test -f "$skill/SKILL.md" &&
      test -f "$skill/agents/openai.yaml" &&
      mkdir -p "$HOME/.agents/skills" &&
      ln -s "$skill" "$HOME/.agents/skills/"
    ;;
  *)
    echo "HOME must be an absolute path." >&2
    false
    ;;
esac
```

To update the skill, update the checkout in place and start a new Codex
thread. The link also exposes uncommitted edits. Moving or deleting the
checkout breaks the link.

## Usage

After installation, start a new Codex thread, type `$`, and select the skill.
Specify when to audit, which text to examine, and whether to edit it.

Codex shows the plugin name as a prefix for plugin installations. It can
also show this prefix when the link points into the plugin directory.
If you see the prefix, include it in the prompt.

```text
$japanese-nominalization-audit:japanese-nominalization-audit

Review the current changes to README.ja.md now. Suggest corrections without editing the file.
```

If Codex shows the short name, use it as follows.

```text
$japanese-nominalization-audit

Review README.ja.md now and repair unclear nominalization in that file.
```

The skill must not be selected automatically. A task involving Japanese
READMEs, specifications, ADRs, design documents, operational guides, release
notes, or explanatory comments does not authorize this audit by itself. A
plain-language request alone does not select the skill.

The user's instructions determine the timing and boundary of the audit. A
request to review current changes covers only that text. Existing documents,
neighboring files, templates, and glossaries are not added to the audit
without the user's instruction. If the timing or targets cannot be determined
from the request, the agent asks before auditing. A review-only request does
not authorize edits.

Generated artifacts, vendored material, archived snapshots, and quotations
are excluded. Any source template or generator correction must also fall
within the authorized editing scope.

### Using both audits

[japanese-verb-collocation-audit](https://github.com/NotLeonian/japanese-verb-collocation-audit)
checks how verbs combine with subjects, objects, particles, and other
complements. Each skill works independently. To request both reviews,
install and select both skills. This example includes both plugin prefixes.

```text
$japanese-nominalization-audit:japanese-nominalization-audit $japanese-verb-collocation-audit:japanese-verb-collocation-audit

Review the current changes to README.ja.md now. Correct unclear noun chains and inappropriate verb choices.
```

Unless you specify another order, the first audit expands unclear noun
phrases. The second checks both existing verbs and those introduced by the
rewrite. For example, suppose a device lights a warning lamp and sounds a
buzzer when it detects a sensor fault. The first audit makes the condition
explicit. The second checks whether the description uses a separate verb for
the buzzer, since only the lamp can light up. See the [Japanese example](README.ja.md#japanese-verb-collocation-audit-%E3%81%A8%E4%BD%B5%E7%94%A8%E3%81%99%E3%82%8B).

## Limitations

`japanese-nominalization-audit` is an instruction for an agent, not a Japanese
parser, linter, dictionary, terminology authority, or proof of technical
correctness.

- It addresses nominalization and noun-chain problems only. It is not a
  general guide to Japanese style, tone, politeness, punctuation, document
  structure, proofreading, or translation.
- Candidate searches and regular expressions can miss problems and produce
  false positives. Every match must be read in context.
- Establishing a technical term requires project and field evidence. A single
  repository occurrence, repeated wording from one source, or an isolated
  search snippet is not enough.
- The skill cannot resolve an uncertain term reliably when definitions or
  authoritative sources are unavailable. It directs the agent to report the
  uncertainty instead of guessing.
- It does not prohibit katakana or require original-language spelling. It
  retains established katakana terms and questions only an unsupported new
  transliteration when no Japanese translation is established.
- It does not automatically redesign project terminology or rename public
  interfaces. Compatibility and defined terminology take priority.
- It does not rewrite protected code, identifiers, quotations, externally
  maintained text, legal text, or fixed messages solely for stylistic reasons.
- It cannot guarantee that every relevant expression has been found, that a
  rewrite is technically correct, or that readers in every field will make
  the same terminology judgment.
- It does not decide when to audit or expand the audit boundary on its own.
  It does not audit existing documents without the user's instruction.
- A repository-wide audit may be claimed only after all repository-wide
  first-party documentation in scope has actually been examined.
- It applies only while the host has loaded the skill and the agent follows
  it. It cannot control edits made by a user, IDE, another process, another
  agent, or another session.

The final report records the areas examined, files changed because of the
audit, representative wording that was expanded or retained, and unresolved
or out-of-scope findings. That report describes the performed review; it is
not a guarantee that no other issue exists.

## Verification

Validate the JSON files and inspect the Markdown and skill content before
publishing:

```console
python3 -m json.tool plugin/.codex-plugin/plugin.json
python3 -m json.tool .agents/plugins/marketplace.json
git diff --check
```

These commands check JSON syntax and flag whitespace errors in the diff.
The tests below check the plugin and skill structure. Behavioral review
should include both problematic phrases and established terms that must
remain unchanged.

## Testing

Create and activate a Python 3.13 virtual environment at `.venv` in the
root of the Git working tree, then run the following commands.

```console
python -m pip install --disable-pip-version-check -r tests/requirements.txt
python -B -m unittest discover -s tests -p 'test_*.py' -v
```

The tests check that `plugin/` contains only the manifest, skill definition,
and invocation policy. They validate the JSON files, cross-check the plugin
and marketplace metadata, verify skill discovery, and check the core
instructions and Python configuration.

The suite checks local links in tracked and non-ignored untracked files
with `.md` or `.markdown` filename extensions throughout the working tree.
Extension matching is case-insensitive. Local links must point to a tracked
or non-ignored untracked file present in the working tree, or a directory
containing such a file. The same rule applies to symlinks and each
intermediate directory.

For hyperlinks to Markdown documents, the tests also verify nonempty fragments
against generated heading anchors and explicit `<a name>` custom anchors.
Heading anchors are generated locally from
GitHub's documented rules for case, whitespace, punctuation, markup, and
duplicate headings. This is not a live comparison with GitHub rendering, so
future GitHub changes and uncommon Unicode edge cases may differ. GitHub
Markdown source-line links such as `?plain=1#L10` are checked against the
target file's line range instead of its heading anchors. Fragments for other
file formats and browser text-fragment directives such as `#:~:text=example`
are outside this check.

The link checks use the CommonMark preset in `markdown-it-py` with tables
and footnotes enabled. The tests do not simulate an agent, determine whether
Japanese terminology is established, or prove that an agent will follow the
skill.

The GitHub Actions workflow runs automatically for pull requests and pushes to
`main`. Pushes to non-`main` pull request branches therefore produce only the
pull-request-triggered run. The workflow can also be dispatched manually. Each
run installs the pinned packages and runs the same test suite on Windows,
macOS, and Ubuntu with Python 3.13.

The contributor-facing Ruff, mypy, and Pyright commands are documented in
[CONTRIBUTING.md](CONTRIBUTING.md). The requirements file pins those tools as
well as the packages used to parse Markdown.

## Repository Layout

```text
japanese-nominalization-audit/
├── .github/
│   └── workflows/
│       └── ci.yml
├── .agents/
│   └── plugins/
│       └── marketplace.json
├── plugin/
│   ├── .codex-plugin/
│   │   └── plugin.json
│   └── skills/
│       └── japanese-nominalization-audit/
│           ├── agents/
│           │   └── openai.yaml
│           └── SKILL.md
├── tests/
│   ├── pyproject.toml
│   ├── requirements.txt
│   └── test_repository.py
├── .editorconfig
├── .gitattributes
├── .gitignore
├── CONTRIBUTING.md
├── LICENSE
├── README.ja.md
├── README.md
└── SECURITY.md
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Security

See [SECURITY.md](SECURITY.md) for the security policy and reporting
instructions. Do not use this skill as a security or correctness boundary.

## License

Licensed under the [Apache License 2.0](LICENSE).
