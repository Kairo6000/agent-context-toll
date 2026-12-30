# Agent Context Toll

[![Cross-platform tests](https://github.com/Kairo6000/agent-context-toll/actions/workflows/tests.yml/badge.svg)](https://github.com/Kairo6000/agent-context-toll/actions/workflows/tests.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Find instruction overhead before it grows into context debt.**

Agent Context Toll is a local, read-only command-line tool for developers using Claude Code and Codex. It compares the project instructions expected to load when launching an agent in a specific directory at two Git revisions. Instead of promising unverifiable token savings, it shows exact source-byte counts, transparent estimates, selected file paths, and the files responsible for changes.

## Why use this?

- **Path-specific:** root instructions and nested instructions affect different launch directories.
- **Revision-aware:** compare committed snapshots without checking out a branch or changing your worktree.
- **Explainable:** see added, removed, or changed instruction files and their byte deltas.
- **CI-ready:** use byte ceilings and growth limits to catch instruction-budget regressions before merging.
- **Local-first:** Python standard library + Git; no API key, model call, install script, account, telemetry, or network service.

## Quick start

Requirements: Python 3.10+ and Git 2.30+ (newer versions recommended). Clone the tool once, then point it at any local Git repository. All examples inspect **committed** files only.

```bash
git clone https://github.com/Kairo6000/agent-context-toll.git
cd agent-context-toll
python context_toll.py --help
python context_toll.py --repo /path/to/your/project --path .
```

On Windows, use a quoted path for projects with spaces:

```powershell
python context_toll.py --repo "C:\Users\You\My Project" --path src --agent both
```

### Compare before and after

```bash
python context_toll.py --repo /path/to/project --base HEAD~1 --head HEAD --path src
python context_toll.py --repo /path/to/project --base main --head feature --all-dirs --format json
```

The second command inspects every tracked directory in the union of the two snapshots. Use repeatable `--path` flags when only a few launch directories matter. For a large repository, set `--max-paths` deliberately or select paths explicitly.

Example (illustrative, using the byte counts in our real-Git test fixture):

```text
codex | 'src': 17 source bytes; 17 modeled bytes; ~5 tokens
  Change: +14 source bytes; +14 modeled bytes
  added    +11 B  'src/AGENTS.md'
  changed   +3 B  'AGENTS.md'
```

### Set budgets for CI

```bash
python context_toll.py --repo /path/to/project --base main --head HEAD --all-dirs --max-bytes 24000 --max-growth 1000 --strict
```

Exit codes: **0** success, **1** Git or scan error, **2** budget/modeling violations or invalid CLI arguments. `--strict` fails if either snapshot has unresolved modeling warnings; a deferred path-scoped rule is a note, not an error. Set fair budgets based on your real workload, not arbitrary token targets. CI should use a trusted copy of the scanner and fetch both revisions before comparison; do not execute untrusted PR code with secrets or elevated permissions.

## What the scanner models

| Agent | Rules supported |
| --- | --- |
| Codex | Root-to-launch-directory chain, AGENTS.override.md before AGENTS.md, empty-file fallback, user-supplied fallback filenames, configurable 32 KiB modeled cap. |
| Claude Code | CLAUDE.md, .claude/CLAUDE.md, CLAUDE.local.md and AGENTS.md fallback / combined modes, relative @path imports up to four hops, deduplicated references, unscoped root .claude/rules/*.md files. |

Options: `--agent codex|claude|both`, `--codex-max-bytes`, repeatable `--codex-fallback`, `--claude-mode claude-md-or-agents-md|claude-md-and-agents-md|claude-md`, `--format text|json`.

Reference documentation: [Codex project instructions](https://developers.openai.com/codex/guides/agents-md), [Claude Code project memory](https://code.claude.com/docs/en/memory). Provider behavior changes; this is a documented approximation, not an implementation of their proprietary clients.

## Accuracy and limitations

- **Source bytes:** exact Git blob lengths of selected, readable regular UTF-8 files. These include Markdown syntax, comments, and import markers. Failed/skipped reads are reported as warnings.
- **Modeled bytes:** a simplified Codex cap or the selected Claude source-byte total. Real agents can trim text, add headers, handle imports differently, and vary truncation. Do not treat modeled bytes as an exact context serialization.
- **Rough tokens:** ceiling of modeled bytes divided by four. This heuristic can be very inaccurate, especially for code and multilingual text. It is not a provider tokenizer, context total, bill, or estimate of subscription credits. Use actual client usage for verified savings.
- **Scope:** committed startup project files only, not uncommitted/local/global/managed memory, tool schemas, settings-controlled excludes, dynamic skill loads, MCP servers, task-dependent subdirectory reads, or scoped-rule activation. Claude import and YAML parsing cover common forms, not every Markdown/YAML edge case. Symlinks, external imports, binary and oversized files are excluded with warnings.
- **Privacy:** no instruction bodies are printed, and no content is sent to an AI service. Output contains paths, sizes, warnings, and content hashes; review before sharing. The scanner does not checkout, stage, or modify the target repository. It requires local Git objects; no fetch is requested.

For exact behavior, use Claude's /memory and /context commands or your agent's own diagnostics. Compare actual agent runs with identical starting commit, prompts, model, settings, and test checks before claiming efficiency improvements.

## Development

```bash
python -m unittest -v
```

Unit tests cover resolution, precedence, import safety, byte caps, Unicode, and differences. Integration tests create temporary Git repositories, audit history, assert budget exit codes, and confirm the working tree and HEAD are unchanged. CI runs on Windows and Linux.

Related project: [Lean Agent Kit](https://github.com/Kairo6000/Lean-Agent-Kit), a compact reusable instruction template. Agent Context Toll measures instruction changes rather than asking an agent to change its behavior.

## Contributing

Bug reports and pull requests are welcome. Include your client version, a minimal non-sensitive Git fixture, expected versus actual instruction paths, and a regression test if possible. Please do not post private instruction contents or credentials.

## License

[MIT](LICENSE). This independent project is not affiliated with Anthropic or OpenAI.
