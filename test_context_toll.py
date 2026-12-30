"""Deterministic unit and real-Git integration tests; no AI accounts needed."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import context_toll as toll


class Memory:
    def __init__(self, **files):
        self.entries = files

    def read(self, path):
        value = self.entries[path]
        if value is None:
            raise toll.TollError("not a regular tracked file")
        return value if isinstance(value, bytes) else value.encode("utf-8")


def names(result):
    return [f["path"] for f in result["files"]]


class ResolutionTests(unittest.TestCase):
    def test_root_to_leaf_and_override(self):
        m = Memory(**{"AGENTS.md": "base", "src/AGENTS.md": "wrong",
                      "src/AGENTS.override.md": "override", "src/api/AGENTS.md": "leaf",
                      "other/AGENTS.md": "unrelated"})
        r = toll.inspect(m, "src/api", "codex")
        self.assertEqual(names(r), ["AGENTS.md", "src/AGENTS.override.md", "src/api/AGENTS.md"])
        self.assertEqual(r["source_bytes"], 16)

    def test_empty_override_and_fallback(self):
        m = Memory(**{"AGENTS.override.md": "  \n", "AGENTS.md": "", "TEAM.md": "abc"})
        self.assertEqual(names(toll.inspect(m, ".", "codex", fallback=("TEAM.md",))), ["TEAM.md"])

    def test_cap_and_bytes_not_characters(self):
        m = Memory(**{"AGENTS.md": "ééé", "api/AGENTS.md": "12345"})
        r = toll.inspect(m, "api", "codex", codex_cap=7)
        self.assertEqual(r["source_bytes"], 11)
        self.assertEqual(r["modeled_bytes"], 7)
        self.assertEqual(r["rough_tokens"], 2)
        self.assertTrue(r["warnings"])

    def test_claude_fallback_and_modes(self):
        m = Memory(**{"AGENTS.md": "base", "api/AGENTS.md": "api"})
        self.assertEqual(names(toll.inspect(m, "api", "claude")), ["AGENTS.md", "api/AGENTS.md"])
        m.entries["api/CLAUDE.md"] = "local"
        self.assertEqual(names(toll.inspect(m, "api", "claude")), ["api/CLAUDE.md"])
        r = toll.inspect(m, "api", "claude", claude_mode="claude-md-and-agents-md")
        self.assertEqual(names(r), ["AGENTS.md", "api/CLAUDE.md", "api/AGENTS.md"])

    def test_import_deduplicated_and_cycle(self):
        m = Memory(**{"CLAUDE.md": "@AGENTS.md\n@AGENTS.md", "AGENTS.md": "@CLAUDE.md"})
        r = toll.inspect(m, ".", "claude", claude_mode="claude-md-and-agents-md")
        self.assertEqual(names(r), ["CLAUDE.md", "AGENTS.md"])
        self.assertTrue(any("cycle" in w["reason"] for w in r["warnings"]))

    def test_escapes_relative_and_code(self):
        m = Memory(**{"api/CLAUDE.md": "@../docs/Team\\ Guide.md\n" + chr(96)*3 + "\n@fake.md\n" + chr(96)*3 + "\n" + chr(96) + "@fake.md" + chr(96),
                     "docs/Team Guide.md": "team"})
        r = toll.inspect(m, "api", "claude")
        self.assertEqual(names(r), ["api/CLAUDE.md", "docs/Team Guide.md"])
        self.assertFalse(r["warnings"])

    def test_unknown_external_symlink_binary(self):
        m = Memory(**{"CLAUDE.md": "@../outside.md\n@absent.md\n@link.md\n@data.bin",
                      "link.md": None, "data.bin": b"\x00private"})
        r = toll.inspect(m, ".", "claude")
        self.assertEqual(names(r), ["CLAUDE.md"])
        self.assertEqual(len(r["warnings"]), 4)
        self.assertNotIn("private", json.dumps(r))

    def test_four_hop_limit(self):
        data = {"CLAUDE.md": "@1.md"}
        data.update({f"{n}.md": f"@{n+1}.md" for n in range(1, 6)})
        r = toll.inspect(Memory(**data), ".", "claude")
        self.assertEqual(names(r), ["CLAUDE.md", "1.md", "2.md", "3.md", "4.md"])
        self.assertTrue(r["warnings"])

    def test_scoped_rule_not_startup(self):
        m = Memory(**{".claude/rules/all.md": "general", ".claude/rules/api.md": "---\npaths: [api/**]\n---\napi"})
        r = toll.inspect(m, ".", "claude")
        self.assertEqual(names(r), [".claude/rules/all.md"])
        self.assertTrue(r["notes"])

    def test_size_change_and_equal_length_change(self):
        old = toll.inspect(Memory(**{"AGENTS.md": "old"}), ".", "codex")
        same_size = toll.inspect(Memory(**{"AGENTS.md": "new"}), ".", "codex")
        r = toll.compare(old, same_size)
        self.assertEqual(r["delta_source_bytes"], 0)
        self.assertEqual(r["file_changes"][0]["status"], "changed")
        grown = toll.inspect(Memory(**{"AGENTS.md": "newer"}), ".", "codex")
        self.assertEqual(toll.compare(old, grown)["delta_source_bytes"], 2)

    def test_no_parent_escape(self):
        with self.assertRaises(toll.TollError):
            toll.clean_dir("../outside")
        self.assertIsNone(toll.import_target("CLAUDE.md", "../outside"))
        self.assertIsNone(toll.import_target("CLAUDE.md", "C:/private/file"))


class GitIntegrationTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.STDOUT)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        (self.root / "AGENTS.md").write_bytes(b"abc")
        (self.root / "CLAUDE.md").write_bytes(b"@AGENTS.md\n")
        (self.root / "src").mkdir()
        (self.root / "src" / "app.py").write_bytes(b"# test\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        (self.root / "AGENTS.md").write_bytes(b"abcdef")
        (self.root / "src" / "AGENTS.md").write_bytes(b"git fixture")
        self.git("add", ".")
        self.git("commit", "-qm", "more instructions")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = toll.main(["--repo", str(self.root), "--format", "json", *args])
        return status, out.getvalue(), err.getvalue()

    def test_real_git_diff_budget_and_no_checkout(self):
        # An uncommitted change must not become part of a committed snapshot.
        (self.root / "AGENTS.md").write_bytes(b"uncommitted private example")
        before = self.git("status", "--porcelain")
        head = self.git("rev-parse", "HEAD")
        code, output, err = self.run_cli("--base", self.base, "--agent", "codex", "--path", "src", "--max-growth", "2")
        self.assertEqual(code, 2, err)
        report = json.loads(output)
        self.assertEqual(report["results"][0]["comparison"]["delta_source_bytes"], 14)
        self.assertNotIn("uncommitted private example", output)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_claude_import_and_all_dirs(self):
        code, output, err = self.run_cli("--agent", "claude", "--all-dirs")
        self.assertEqual(code, 0, err)
        results = json.loads(output)["results"]
        self.assertEqual({r["after"]["directory"] for r in results}, {".", "src"})
        for r in results:
            self.assertEqual(r["after"]["source_bytes"], 17)

    def test_invalid_ref_and_directory(self):
        code, _, _ = self.run_cli("--head", "not-a-real-ref")
        self.assertEqual(code, 1)
        code, _, _ = self.run_cli("--path", "not-a-directory")
        self.assertEqual(code, 1)

    def test_strict_cap_and_success(self):
        code, _, _ = self.run_cli("--agent", "codex", "--codex-max-bytes", "1", "--strict")
        self.assertEqual(code, 2)
        code, _, _ = self.run_cli("--agent", "codex", "--max-bytes", "100")
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
