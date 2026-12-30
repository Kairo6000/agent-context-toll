#!/usr/bin/env python3
"""Agent Context Toll: read-only, Git-revision instruction budget reports."""
import argparse
import hashlib
import json
import math
import os
import posixpath as pp
import re
import subprocess
import sys
from functools import lru_cache

VERSION = "0.1.0"
MAX_FILE_BYTES = 4 * 1024 * 1024
CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")
AGENT_FILES = ("AGENTS.md", ".claude/AGENTS.md")


class TollError(Exception):
    pass


def git(repo, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    try:
        proc = subprocess.run(["git", "-C", repo, *args], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TollError("Git unavailable or timed out") from error
    if proc.returncode:
        raise TollError("Git command failed: " + args[0] +
                        ". Check repository, refs and local object availability.")
    return proc.stdout


def clean_dir(path):
    path = path.replace("\\", "/")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise TollError("Use a directory relative to the Git root")
    path = pp.normpath(path)
    if path == ".." or path.startswith("../"):
        raise TollError("Directory must remain inside the repository")
    return path


def ancestors(path):
    path = clean_dir(path)
    dirs = ["."]
    if path != ".":
        parts = path.split("/")
        dirs.extend("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return dirs


def joined(directory, name):
    return name if directory == "." else directory + "/" + name


class Snapshot:
    """Committed tree. Never checks out files or follows repository symlinks."""
    def __init__(self, repo, ref):
        self.repo = repo
        self.commit = git(repo, "rev-parse", "--verify", "--end-of-options",
                          ref + "^{commit}").decode("ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.commit):
            raise TollError("Unexpected commit ID")
        tree = git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", self.commit)
        self.entries = {}
        for item in tree.split(b"\0"):
            if not item:
                continue
            meta, name = item.split(b"\t", 1)
            mode, kind, oid, size = meta.decode("ascii").split()
            path = name.decode("utf-8", "surrogateescape")
            self.entries[path] = (mode, kind, oid, int(size) if size.isdigit() else 0)

    @lru_cache(maxsize=4096)
    def read(self, path):
        mode, kind, oid, size = self.entries[path]
        if kind != "blob" or mode not in ("100644", "100755"):
            raise TollError("not a regular tracked file (symlinks/submodules excluded)")
        if size > MAX_FILE_BYTES:
            raise TollError("file exceeds 4 MiB scanner safety limit")
        data = git(self.repo, "cat-file", "blob", oid)
        if len(data) != size:
            raise TollError("Git object size mismatch")
        return data

    def directories(self):
        result = {"."}
        for path in self.entries:
            result.update(ancestors(pp.dirname(path) or "."))
        return result


def import_paths(text):
    """Common Claude @path syntax; skip fenced/inline code and comments."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    fence = None
    for line in text.splitlines():
        match = re.match(r"^\s*(\x60{3,}|~{3,})", line)
        if match:
            marks = match.group(1)
            if fence is None:
                fence = marks
            elif marks[0] == fence[0] and len(marks) >= len(fence):
                fence = None
            continue
        if fence:
            continue
        line = re.sub(r"\x60+[^\x60]*\x60+", "", line)
        for match in re.finditer(r"(?<!\S)@((?:\\ |[^\s\x60])+)", line):
            raw = match.group(1)
            if not raw.startswith(("'", '"')):
                yield raw.replace("\\ ", " ")


def import_target(source, target):
    if target.startswith(("/", "~")) or "\\" in target or ":" in target:
        return None
    path = pp.normpath(pp.join(pp.dirname(source), target))
    if path in (".", "..") or path.startswith("../"):
        return None
    return path


def frontmatter_scoped(text):
    # Simple top-of-file YAML recognition; unusual YAML is out of scope.
    block = re.match(r"\A(?:\ufeff)?---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)
    return bool(block and re.search(r"^\s*paths\s*:", block.group(1), re.M))


def inspect(snapshot, directory, agent, codex_cap=32768,
            claude_mode="claude-md-or-agents-md", fallback=()):
    dirs = ancestors(directory)
    files, warnings, notes = {}, [], []
    active = set()
    remaining = codex_cap

    def content(path):
        try:
            data = snapshot.read(path)
            if b"\0" in data:
                raise TollError("binary content excluded")
            return data, data.decode("utf-8-sig")
        except (UnicodeError, TollError) as exc:
            reason = str(exc) if isinstance(exc, TollError) else "non-UTF-8 content excluded"
            warnings.append({"path": path, "reason": reason})
            return None

    def load(path, via, depth=0):
        nonlocal remaining
        if path in active:
            warnings.append({"path": path, "reason": "import cycle skipped"})
            return
        if path in files:
            notes.append({"path": path, "reason": "already counted; duplicate reference skipped"})
            return
        if path not in snapshot.entries:
            warnings.append({"path": via, "reason": "missing in-repository import: " + path})
            return
        result = content(path)
        if result is None:
            return
        data, text = result
        if agent == "codex" and not text.strip():
            return
        count = len(data)
        if agent == "codex":
            count = min(len(data), remaining)
            remaining -= count
            if count != len(data):
                warnings.append({"path": path, "reason": "modeled Codex byte cap reached; instructions may be truncated or omitted"})
        files[path] = {"path": path, "via": via, "source_bytes": len(data),
                       "modeled_bytes": count, "sha256": hashlib.sha256(data).hexdigest()}
        if agent == "claude":
            active.add(path)
            for target in import_paths(text):
                resolved = import_target(path, target)
                if resolved is None:
                    warnings.append({"path": path, "reason": "external or unsupported import skipped"})
                elif depth >= 4:
                    warnings.append({"path": path, "reason": "four-hop import limit reached"})
                else:
                    load(resolved, path, depth + 1)
            active.remove(path)

    if agent == "codex":
        for directory_part in dirs:
            for name in ("AGENTS.override.md", "AGENTS.md", *fallback):
                path = joined(directory_part, name)
                if path not in snapshot.entries:
                    continue
                probe = content(path)
                if probe is None or not probe[1].strip():
                    continue
                load(path, "directory instruction")
                break
    else:
        has_claude = any(joined(d, name) in snapshot.entries for d in dirs for name in CLAUDE_FILES)
        use_agents = (claude_mode == "claude-md-and-agents-md" or
                      (claude_mode == "claude-md-or-agents-md" and not has_claude))
        for d in dirs:
            for name in CLAUDE_FILES + (AGENT_FILES if use_agents else ()):
                path = joined(d, name)
                if path in snapshot.entries:
                    load(path, "directory instruction")
        if not use_agents and any(joined(d, n) in snapshot.entries for d in dirs for n in AGENT_FILES):
            notes.append({"path": directory, "reason": "Claude AGENTS.md fallback is disabled; explicit @ imports still count"})
        for path in sorted(snapshot.entries):
            if path.startswith(".claude/rules/") and path.endswith(".md"):
                result = content(path)
                if result is None:
                    continue
                if frontmatter_scoped(result[1]):
                    notes.append({"path": path, "reason": "path-scoped rule deferred; not startup overhead"})
                else:
                    load(path, "unscoped project rule")
    raw = sum(f["source_bytes"] for f in files.values())
    modeled = sum(f["modeled_bytes"] for f in files.values())
    return {"directory": directory, "agent": agent, "source_bytes": raw,
            "modeled_bytes": modeled, "rough_tokens": math.ceil(modeled / 4),
            "files": list(files.values()), "warnings": warnings, "notes": notes}


def compare(before, after):
    old = {f["path"]: f for f in before["files"]}
    new = {f["path"]: f for f in after["files"]}
    changes = []
    for path in sorted(old.keys() | new.keys()):
        x, y = old.get(path), new.get(path)
        a = x["source_bytes"] if x else 0
        b = y["source_bytes"] if y else 0
        if x is None or y is None or x != y:
            changes.append({"path": path, "before_bytes": a, "after_bytes": b,
                            "delta_bytes": b - a, "status": "added" if x is None else
                            "removed" if y is None else "changed"})
    changes.sort(key=lambda item: (-abs(item["delta_bytes"]), item["path"]))
    return {"delta_source_bytes": after["source_bytes"] - before["source_bytes"],
            "delta_modeled_bytes": after["modeled_bytes"] - before["modeled_bytes"],
            "file_changes": changes}


def report_text(report):
    print("Agent Context Toll", report["version"])
    print("Snapshot:", report["head_commit"])
    if report["base_commit"]:
        print("Base:    ", report["base_commit"])
    print("Source bytes are exact Git blob sizes for selected readable files.")
    print("Modeled bytes and rough tokens (~4 bytes/token) are NOT provider billing.")
    for row in report["results"]:
        a = row["after"]
        print(f"\n{a['agent']} | {a['directory']!r}: {a['source_bytes']:,} source bytes; "
              f"{a['modeled_bytes']:,} modeled bytes; ~{a['rough_tokens']:,} tokens")
        if row.get("comparison"):
            delta = row["comparison"]
            print(f"  Change: {delta['delta_source_bytes']:+,} source bytes; "
                  f"{delta['delta_modeled_bytes']:+,} modeled bytes")
            for change in delta["file_changes"]:
                print(f"  {change['status']:8} {change['delta_bytes']:+,} B  {change['path']!r}")
            if delta["delta_source_bytes"] > 0:
                print("  Review added standing instructions; keep required rules and move optional detail to on-demand docs.")
        for f in a["files"]:
            print(f"  {f['source_bytes']:,} B  {f['path']!r} (via {f['via']!r})")
        for phase in ("before", "after"):
            result = row.get(phase)
            if result:
                for w in result["warnings"]:
                    print(f"  WARNING ({phase}): {w['path']!r}: {w['reason']!r}")
        for note in a["notes"]:
            print(f"  NOTE: {note['path']!r}: {note['reason']!r}")
    for v in report["violations"]:
        print("BUDGET:", v)


def nonnegative(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return n


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--repo", default=".", help="path to target Git repository")
    parser.add_argument("--head", default="HEAD", help="committed snapshot to inspect")
    parser.add_argument("--base", help="optional previous revision for comparison")
    parser.add_argument("--agent", choices=("codex", "claude", "both"), default="both")
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--path", action="append", help="repository-relative launch directory (repeatable)")
    paths.add_argument("--all-dirs", action="store_true", help="inspect every tracked directory in both snapshots")
    parser.add_argument("--max-paths", type=nonnegative, default=500)
    parser.add_argument("--codex-max-bytes", type=nonnegative, default=32768)
    parser.add_argument("--codex-fallback", action="append", default=[], help="additional instruction filename, in priority order")
    parser.add_argument("--claude-mode", choices=("claude-md-or-agents-md", "claude-md-and-agents-md", "claude-md"), default="claude-md-or-agents-md")
    parser.add_argument("--max-bytes", type=nonnegative, help="fail if selected source bytes exceed budget")
    parser.add_argument("--max-growth", type=nonnegative, help="fail if source bytes grow by more than this; requires --base")
    parser.add_argument("--strict", action="store_true", help="fail if any modeled file/import was skipped, capped or unresolved")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    if args.max_growth is not None and not args.base:
        parser.error("--max-growth requires --base")
    if any(name in ("", ".", "..") or "/" in name or "\\" in name for name in args.codex_fallback):
        parser.error("fallback must be a single filename")
    try:
        head = Snapshot(args.repo, args.head)
        base = Snapshot(args.repo, args.base) if args.base else None
        directories = (head.directories() | (base.directories() if base else set())) if args.all_dirs else {clean_dir(p) for p in (args.path or ["."])}
        if len(directories) > args.max_paths:
            raise TollError("too many directories; use --path or raise --max-paths")
        valid_dirs = head.directories() | (base.directories() if base else set())
        if not directories <= valid_dirs:
            raise TollError("unknown tracked directory; use a directory, not a filename")
        agents = ("codex", "claude") if args.agent == "both" else (args.agent,)
        results, violations = [], []
        for directory in sorted(directories):
            for agent in agents:
                options = (args.codex_max_bytes, args.claude_mode, tuple(args.codex_fallback))
                after = inspect(head, directory, agent, *options)
                row = {"after": after}
                if args.max_bytes is not None and after["source_bytes"] > args.max_bytes:
                    violations.append(f"{agent} {directory!r} exceeds --max-bytes")
                before = inspect(base, directory, agent, *options) if base else None
                if before:
                    row.update(before=before, comparison=compare(before, after))
                    if args.max_growth is not None and row["comparison"]["delta_source_bytes"] > args.max_growth:
                        violations.append(f"{agent} {directory!r} exceeds --max-growth")
                if args.strict and (after["warnings"] or (before and before["warnings"])):
                    violations.append(f"{agent} {directory!r} has unresolved modeling warnings")
                results.append(row)
        report = {"version": VERSION, "scope": "committed repository startup approximation",
                  "base_commit": base.commit if base else None, "head_commit": head.commit,
                  "token_estimate": "ceil(modeled UTF-8 bytes / 4); not a tokenizer",
                  "results": results, "violations": violations}
        if args.format == "json":
            print(json.dumps(report, indent=2, ensure_ascii=True))
        else:
            report_text(report)
        return 2 if violations else 0
    except TollError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
