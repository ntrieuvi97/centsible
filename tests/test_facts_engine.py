#!/usr/bin/env python3
"""
Unit tests for FactsEngine.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import re

from core.facts_engine import (
    MAX_FACT_CHARS, FactsEngine, bound_wildcards, contextualize_pattern, get_default_facts_path, lint_pattern,
    normalize_pattern, pattern_health, regex_matches,
)

ROOT = Path(__file__).resolve().parent.parent


class TestFactsEngine(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage_path = Path(self.temp_dir.name) / "facts.jsonl"
        self.engine = FactsEngine(self.storage_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_add_and_list_facts(self):
        self.engine.add_fact("pytest|test", "Run pytest with -q flag", category="test", fact_id="test-1", force=True)
        facts = self.engine.list_facts()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["id"], "test-1")
        self.assertEqual(facts[0]["pattern"], "pytest|test")
        self.assertEqual(facts[0]["fact"], "Run pytest with -q flag")
        self.assertEqual(facts[0]["hits"], 0)

    def test_invalid_regex_raises_error(self):
        with self.assertRaises(ValueError):
            self.engine.add_fact("[invalid regex(", "Some fact")

    def test_match_facts(self):
        self.engine.add_fact("bruno|api", "Use --compact flag for Bruno", fact_id="bruno-1", force=True)
        self.engine.add_fact("docker", "Use docker compose v2", fact_id="docker-1", force=True)

        # Test prompt matching bruno
        matched = self.engine.match("Can you run the bruno collection?")
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["id"], "bruno-1")
        self.assertEqual(matched[0]["hits"], 1)

        # Test prompt matching both
        matched_both = self.engine.match("Run bruno api inside docker container")
        self.assertEqual(len(matched_both), 2)

        # Test prompt matching none
        matched_none = self.engine.match("Write a python function")
        self.assertEqual(len(matched_none), 0)

    def test_wildcards_are_bounded_on_long_prompts(self):
        self.engine.add_fact("pooling.*cancel.*idle", "pooling fact", fact_id="p", force=True)
        near = "pooling: cancel when idle"
        far = "pooling " + "x" * 500 + " cancel " + "y" * 500 + " idle"
        self.assertEqual(len(self.engine.match(near, record_hits=False)), 1)
        self.assertEqual(len(self.engine.match(far, record_hits=False)), 0)

    def test_bound_wildcards_leaves_escapes_and_classes(self):
        self.assertEqual(bound_wildcards(r"a\.*b"), r"a\.*b")
        self.assertEqual(bound_wildcards("[.*]x"), "[.*]x")
        self.assertEqual(bound_wildcards("[^]a.*]x.+"), "[^]a.*]x.{1,80}")
        self.assertEqual(bound_wildcards("a.*?b"), "a.{0,80}?b")

    def test_pattern_matching_empty_text_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.add_fact(".*", "fires everywhere")
        self.engine.add_fact(".*", "ok", category="always", fact_id="al")

    def test_format_ephemeral_message(self):
        self.engine.add_fact("bruno", "Fact A", fact_id="a", force=True)
        matched = self.engine.match("bruno")
        msg = self.engine.format_ephemeral_message(matched)
        self.assertIsNotNone(msg)
        self.assertIn("[CENTSIBLE MICRO-SKILLS: Active Repository Facts]", msg)
        self.assertIn("- Fact A", msg)

        # Empty match returns None
        self.assertIsNone(self.engine.format_ephemeral_message([]))

    def test_remove_fact(self):
        self.engine.add_fact("test-pattern", "Fact to remove", fact_id="rem-1", force=True)
        self.assertTrue(self.engine.remove_fact("rem-1"))
        self.assertEqual(len(self.engine.list_facts()), 0)

        # Non-existing returns False
        self.assertFalse(self.engine.remove_fact("non-existing"))

    def test_match_tool_call_missing_vs_present_flags(self):
        self.engine.add_fact(
            "bruno",
            "Append --compact to Bruno commands on UAT",
            fact_id="bruno-quiet",
            force=True,
        )
        # Missing --compact -> triggers tool hint
        missing_call = {"name": "run_command", "args": {"CommandLine": "bruno run uat"}}
        matched = self.engine.match_tool_call(missing_call)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["id"], "bruno-quiet")

        # Already has --compact -> no redundant hint
        valid_call = {"name": "run_command", "args": {"CommandLine": "bruno run uat --compact"}}
        matched_valid = self.engine.match_tool_call(valid_call)
        self.assertEqual(len(matched_valid), 0)

        # Already injected in prompt (exclude_ids) -> skipped
        matched_excluded = self.engine.match_tool_call(missing_call, exclude_ids=["bruno-quiet"])
        self.assertEqual(len(matched_excluded), 0)

    def test_auto_learn_from_recovery_and_metrics_roi(self):
        learned = self.engine.auto_learn_from_recovery("pytest tests/", "python3 -m pytest tests/ -q")
        self.assertIsNotNone(learned)
        self.assertEqual(learned["category"], "auto-learned")
        self.assertIn("python3 -m pytest tests/ -q", learned["fact"])

        # Trigger a hit and verify ROI summary
        self.engine.match("Please run pytest tests now")
        summary = self.engine.get_metrics_summary(usd_per_mtok=3.0)
        self.assertEqual(summary["total_facts"], 1)
        self.assertEqual(summary["auto_learned_facts"], 1)
        self.assertEqual(summary["fact_hits"], 1)
        self.assertGreater(summary["net_saved_tokens"], 1400)
        self.assertGreater(summary["saved_cents"], 0.4)
        self.assertGreater(summary["roi_multiplier"], 10.0)

    def test_auto_learn_handles_wrappers_and_compound_commands(self):
        cases = [
            ("cd /x && pytest tests/", "cd /x && python3 -m pytest tests/ -q", "pytest"),
            ("rtk pytest tests", "rtk proxy pytest tests -q", "pytest"),
            ("npm test", "npm run test:ci", "npm"),
            ("vitest", "npx vitest --run", "vitest"),
            ("pytest tests/", "uv run pytest tests/", "pytest"),
            ("tsc", "npx tsc --noEmit", "tsc"),
            ("make build", "make build -j4", "make"),
        ]
        for failed, ok, expected in cases:
            learned = self.engine.auto_learn_from_recovery(failed, ok)
            self.assertIsNotNone(learned, failed)
            self.assertIsNone(lint_pattern(learned["pattern"]))
            self.assertTrue(regex_matches(learned["pattern"], failed) or regex_matches(learned["pattern"], ok))
        # Different tools or no known tool -> nothing learned
        self.assertIsNone(self.engine.auto_learn_from_recovery("pytest x", "npm test"))
        self.assertIsNone(self.engine.auto_learn_from_recovery("./foo a", "./foo b"))
        # Only target path or working directory changed -> not a CLI recovery
        self.assertIsNone(self.engine.auto_learn_from_recovery("pytest tests/a.py", "pytest tests/b.py"))
        self.assertIsNone(self.engine.auto_learn_from_recovery("cd /a && pytest", "cd /b && pytest"))
        # Auto-learned fact with "instead of '...'" does not demand the failed command in PreToolUse
        self.engine.auto_learn_from_recovery("pytest tests/ --bad-flag", "pytest tests/ -q")
        valid_call = {"name": "Bash", "args": {"command": "pytest tests/ -q"}}
        self.assertEqual(self.engine.match_tool_call(valid_call), [])

    def test_auto_learn_from_recovery_on_interpreter_scripts(self):
        cases = [
            ("node scripts/run-suite.js folder", "node scripts/run-suite.js folder --env staging", "run-suite.js"),
            ("python3 scripts/deploy_staging.py abc", "python3 scripts/deploy_staging.py abc --env prod", "deploy_staging.py"),
        ]
        for failed, ok, expected in cases:
            learned = self.engine.auto_learn_from_recovery(failed, ok)
            self.assertIsNotNone(learned, failed)
            self.assertEqual(learned["pattern"], expected)
        # Only the script's target argument changed -> not a recovery; plain interpreter w/o script ignored
        self.assertIsNone(self.engine.auto_learn_from_recovery("node scripts/a.js d/x.json", "node scripts/a.js d/y.json"))
        self.assertIsNone(self.engine.auto_learn_from_recovery("node -e 1", "node -e 2"))

    def test_auto_learn_from_correction_and_file_gotcha_matching(self):
        # 1. Questions must never be treated as corrections
        self.assertIsNone(self.engine.auto_learn_from_correction("tại sao lượt auto learn chỉ có 1 vậy"))
        self.assertIsNone(self.engine.auto_learn_from_correction("có nên mở rộng fact cho llm context không?"))

        # 2. Explicit user correction with file/module targets auto-learns a 'gotcha'
        learned = self.engine.auto_learn_from_correction(
            "Đừng sửa file legacy_auth.py, bắt buộc phải sửa ở jwt_middleware.py"
        )
        self.assertIsNotNone(learned)
        self.assertEqual(learned["category"], "gotcha")
        self.assertEqual(learned["pattern"], r"legacy_auth\.py|jwt_middleware\.py")

        # 3. File tool (Edit/Read) touching legacy_auth.py triggers the gotcha mid-turn without CLI flags
        edit_call = {"name": "Edit", "args": {"file_path": "/workspace/src/legacy_auth.py"}}
        matched = self.engine.match_tool_call(edit_call)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["id"], learned["id"])

    def test_vietnamese_nfc_nfd_and_accent_insensitive_matching(self):
        import unicodedata

        self.engine.add_fact(
            "kiểm thử|chạy đơ",
            "Dùng 'pytest -q' trên môi trường 'thử nghiệm'",
            fact_id="vn-test",
            force=True,
        )
        # 1. Exact NFC Vietnamese match
        self.assertEqual(len(self.engine.match("Hãy chạy kiểm thử giúp tôi")), 1)
        # 2. macOS NFD decomposed Unicode match
        nfd_prompt = unicodedata.normalize("NFD", "Hãy chạy kiểm thử giúp tôi")
        self.assertEqual(len(self.engine.match(nfd_prompt)), 1)
        # 3. Non-diacritic (không dấu, gồm cả đ -> d) fallback match
        self.assertEqual(len(self.engine.match("Hay chay kiem thu va chay do giup toi")), 1)

    def test_get_default_facts_path_resolution(self):
        with tempfile.TemporaryDirectory() as ws_dir, tempfile.TemporaryDirectory() as global_home:
            ws_path = Path(ws_dir).resolve()
            old_env = os.environ.get("CENTSIBLE_HOME")
            old_cwd = Path.cwd()
            try:
                os.environ["CENTSIBLE_HOME"] = global_home
                os.chdir(ws_path)

                # 1. Neither .agents nor .claude exists -> per-project global path (never shared across repos)
                resolved_global = get_default_facts_path([str(ws_path)])
                self.assertEqual(resolved_global.parent.parent, Path(global_home).resolve() / "projects")
                self.assertEqual(resolved_global.name, "facts.jsonl")
                with tempfile.TemporaryDirectory() as other_dir:
                    self.assertNotEqual(resolved_global, get_default_facts_path([other_dir]))
                self.assertFalse(resolved_global.parent.exists())  # resolving must not create dirs

                # 2. Only .claude exists -> project .claude/facts.jsonl
                claude_dir = ws_path / ".claude"
                claude_dir.mkdir()
                resolved_claude = get_default_facts_path([str(ws_path)])
                self.assertEqual(resolved_claude, claude_dir / "facts.jsonl")

                # 3. Both .agents and .claude exist -> .agents/facts.jsonl takes precedence
                agents_dir = ws_path / ".agents"
                agents_dir.mkdir()
                resolved_agents = get_default_facts_path([str(ws_path)])
                self.assertEqual(resolved_agents, agents_dir / "facts.jsonl")
            finally:
                os.chdir(old_cwd)
                if old_env is None:
                    os.environ.pop("CENTSIBLE_HOME", None)
                else:
                    os.environ["CENTSIBLE_HOME"] = old_env

    def test_plain_patterns_match_whole_tokens_only(self):
        self.engine.add_fact("pip", "use uv pip", fact_id="p", force=True)
        self.engine.add_fact("auth/", "auth rule", fact_id="a", force=True)
        self.engine.add_fact("jest|vitest", "run via npx", fact_id="j", force=True)
        hit = lambda t: sorted(f["id"] for f in self.engine.match(t, record_hits=False))
        self.assertEqual(hit("stdin=subprocess.PIPE"), [])
        self.assertEqual(hit("pipeline stage"), [])
        self.assertEqual(hit("install with pip"), ["p"])
        self.assertEqual(hit("run pip install"), ["p"])
        self.assertEqual(hit("edit auth/login.py"), ["a"])  # trailing '/' edge gets no boundary
        self.assertEqual(hit("vitest watch"), ["j"])
        self.assertEqual(hit("jestify"), [])


class TestGlobalFacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.engine = FactsEngine(d / "proj" / "facts.jsonl", global_path=d / "glob" / "facts.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_global_fact_visible_in_every_project_but_stored_once(self):
        self.engine.add_fact("rtk", "prefix shell with rtk", fact_id="g1", scope="global", force=True)
        other = FactsEngine(Path(self.tmp.name) / "other" / "facts.jsonl", global_path=self.engine.global_path)
        self.assertEqual([f["id"] for f in other.match("use rtk here", record_hits=False)], ["g1"])
        self.assertEqual(self.engine.list_facts(scope="project"), [])  # never copied into the project file

    def test_project_fact_overrides_global_with_same_pattern(self):
        self.engine.add_fact("pytest", "global way", fact_id="g", scope="global", force=True)
        self.engine.add_fact("pytest", "project way", fact_id="p", force=True)
        self.assertEqual([f["fact"] for f in self.engine.match("run pytest", record_hits=False)], ["project way"])

    def test_hits_persist_to_global_file_and_overridden_global_survives(self):
        self.engine.add_fact("rtk", "use rtk", fact_id="g1", scope="global", force=True)
        self.engine.add_fact("pytest", "global pytest", fact_id="g2", scope="global", force=True)
        self.engine.add_fact("pytest", "project pytest", fact_id="p", force=True)
        self.engine.match("rtk and pytest")  # records hits for g1 (global) and p (project)
        glob = {f["id"]: f for f in self.engine.list_facts(scope="global")}
        self.assertEqual(glob["g1"]["hits"], 1)
        self.assertIn("g2", glob)  # shadowed by project fact but must not be deleted
        self.assertEqual(self.engine.list_facts(scope="project")[0]["hits"], 1)
        self.assertNotIn("_scope", self.engine.list_facts(scope="global")[0])

    def test_remove_is_scoped(self):
        self.engine.add_fact("rtk", "use rtk", fact_id="g1", scope="global", force=True)
        self.assertFalse(self.engine.remove_fact("g1"))  # project scope by default
        self.assertTrue(self.engine.remove_fact("g1", scope="global"))

    def test_global_scope_without_global_file_is_an_error(self):
        solo = FactsEngine(Path(self.tmp.name) / "solo" / "facts.jsonl")
        with self.assertRaises(ValueError):
            solo.add_fact("x", "y", scope="global", force=True)

    def test_rewrite_keeps_comments_and_unparsable_lines(self):
        self.engine.add_fact("foo", "fact A", fact_id="a", force=True)
        path = self.engine.storage_path
        path.write_text("# my note\n" + path.read_text() + "{corrupt\n")
        self.engine.match("foo")  # records a hit -> rewrites the file
        text = path.read_text()
        self.assertIn("# my note", text)
        self.assertIn("{corrupt", text)
        self.assertEqual([f["id"] for f in self.engine.list_facts()], ["a"])

    def test_same_pattern_different_fact_is_kept_but_identical_is_idempotent(self):
        self.engine.add_fact("pytest", "run X", force=True)
        self.engine.add_fact("pytest", "run Y", force=True)
        self.engine.add_fact("pytest", "run Y", force=True)
        self.assertEqual(sorted(f["fact"] for f in self.engine.list_facts()), ["run X", "run Y"])

    def test_auto_gotchas_about_same_file_do_not_overwrite(self):
        a = self.engine.auto_learn_from_correction("đừng sửa cli.py vì nó sinh tự động")
        b = self.engine.auto_learn_from_correction("lưu ý là cli.py luôn phải chạy test sau khi sửa")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(len(self.engine.list_facts()), 2)
        self.assertEqual(self.engine.auto_learn_from_correction("đừng sửa cli.py vì nó sinh tự động")["id"], a["id"])
        self.assertEqual(len(self.engine.list_facts()), 2)

    def test_redact_secrets(self):
        from core.facts_engine import redact_secrets
        for raw in (
            "run --token=sk-SECRET123456 x", "run --password hunter2 x", "API_TOKEN=abc123 run",
            "curl -H 'Authorization: Bearer abc.def.ghi' u", "git clone https://bob:pw@host/r.git",
            "key ghp_" + "a" * 24, "AWS AKIAABCDEFGHIJKLMNOP",
        ):
            out = redact_secrets(raw)
            for leak in ("SECRET123456", "hunter2", "abc123", "abc.def.ghi", "pw@", "a" * 24, "AKIAABCDEFGHIJKLMNOP"):
                self.assertNotIn(leak, out, raw)
        self.assertEqual(redact_secrets("đừng sửa auth/login.py, auth module hỏng"), "đừng sửa auth/login.py, auth module hỏng")

    def test_auto_learned_facts_never_store_secrets(self):
        learned = self.engine.auto_learn_from_recovery("pytest tests/", "uv run pytest -q --token=sk-SECRET123456 tests/")
        self.assertNotIn("SECRET123456", learned["fact"])
        gotcha = self.engine.auto_learn_from_correction("đừng sửa cli.py khi API_KEY=abcdef123 còn trong env")
        self.assertNotIn("abcdef123", gotcha["fact"])


class TestCompliantCommandSkipsHint(unittest.TestCase):
    FACT = ("Trong repo này 'python3 -m pytest' qua rtk có lúc báo 'Failed to spawn process'; "
            "chạy 'rtk proxy python3 -m pytest tests -q' để chạy ổn định.")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = FactsEngine(Path(self.tmp.name) / "facts.jsonl")
        self.engine.add_fact("pytest", self.FACT, category="gotcha", fact_id="g", force=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _hints(self, command):
        return self.engine.match_tool_call({"name": "exec", "args": {"command": command}}, record_hits=False)

    def test_command_that_already_follows_the_fact_gets_no_hint(self):
        self.assertEqual(self._hints("rtk proxy python3 -m pytest tests -q"), [])
        self.assertEqual(self._hints("cd repo && rtk proxy python3 -m pytest tests/unit -q --tb=short"), [])

    def test_command_that_ignores_the_fact_still_gets_the_hint(self):
        self.assertEqual(len(self._hints("python3 -m pytest tests -q")), 1)
        self.assertEqual(len(self._hints("pytest")), 1)

    def test_compliant_hit_is_not_recorded_as_a_saving(self):
        self.engine.match_tool_call({"name": "exec", "args": {"command": "rtk proxy python3 -m pytest tests -q"}})
        self.assertEqual(self.engine.get_fact("g")["hits"], 0)

    def test_gotcha_without_a_quoted_command_keeps_firing(self):
        self.engine.add_fact("cli.py", "Keep the exit codes stable", category="gotcha", fact_id="r")
        self.assertEqual([f["id"] for f in self._hints("sed -i s/a/b/ core/cli.py")], ["r"])


class TestPatternSpecificity(unittest.TestCase):
    """Saved facts are injected into prompts, so a pattern must describe the situation, not one keyword."""

    LOOSE = [
        "pip", "rtk", "pytest|rtk", "helm", "bruno",
        "(run.*test|test.*suite|chạy.*test)",
        "(open ticket|create.*order|book flight)",
        "pip.*", "\\bpip\\b",
    ]
    SPECIFIC = [
        "deploy_staging", "run-e2e", "cases.db", "release_notes.py", "auth/",
        "invoice_ledger|billing/page/invoice",
        "npm test|unittest",
        "pytest.{0,40}(spawn|fail|lỗi|rtk)",
        "(run-e2e|(create|book).{0,12}order.{0,40}(staging|test|e2e|[0-9]{8,}))",
        "*",
    ]

    def test_lint_rejects_keyword_patterns_and_accepts_situation_patterns(self):
        for pattern in self.LOOSE:
            self.assertIsNotNone(lint_pattern(pattern), pattern)
        for pattern in self.SPECIFIC:
            self.assertIsNone(lint_pattern(pattern), pattern)

    def test_one_loose_alternative_is_enough_to_reject(self):
        self.assertIsNotNone(lint_pattern("deploy_staging|helm"))

    def test_add_fact_rejects_loose_pattern_unless_forced_or_exempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            with self.assertRaisesRegex(ValueError, "too loose"):
                engine.add_fact("pytest", "run with -q")
            self.assertEqual(engine.list_facts(), [])
            # auto-learned is NO LONGER exempt from linting (zero-waste)
            with self.assertRaisesRegex(ValueError, "too loose"):
                engine.add_fact("pip", "use uv pip", category="auto-learned")
            engine.add_fact("pytest", "run with -q", force=True)
            engine.add_fact("*", "always fires", category="always", fact_id="al")
            self.assertEqual(len(engine.list_facts()), 2)

    def test_add_fact_rejects_overlong_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            with self.assertRaisesRegex(ValueError, "max"):
                engine.add_fact("deploy_staging", "x" * (MAX_FACT_CHARS + 1))
            engine.add_fact("deploy_staging", "x" * MAX_FACT_CHARS)

    def test_saved_wildcards_are_bounded_tighter_than_match_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            entry = engine.add_fact("pytest.*(fail|error)", "use -q")
            self.assertEqual(entry["pattern"], "pytest.{0,40}(fail|error)")

    def test_auto_learn_skips_pasted_command_chains(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            long_ok = "pip install " + " ".join(f"pkg{i}" for i in range(60))
            self.assertIsNone(engine.auto_learn_from_recovery("pip list", long_ok))
            self.assertEqual(engine.list_facts(), [])

    def test_shipped_docs_only_teach_patterns_that_save(self):
        """Agents copy `facts add` examples from the docs; every one must pass the same checks."""
        files = [ROOT / "README.md", *sorted((ROOT / "skills").rglob("*.md")), *sorted((ROOT / "commands").glob("*.md"))]
        seen = 0
        for path in files:
            for m in re.finditer(r'--pattern\s+"((?:[^"\\]|\\.)*)"(?:\s+--fact\s+"((?:[^"\\]|\\.)*)")?', path.read_text(encoding="utf-8")):
                pattern, fact = m.group(1), m.group(2) or ""
                if pattern.startswith("<"):
                    continue
                seen += 1
                self.assertIsNone(lint_pattern(pattern), f"{path.name}: {pattern}")
                self.assertLessEqual(len(fact), MAX_FACT_CHARS, f"{path.name}: {fact}")
        self.assertGreaterEqual(seen, 4)

    def test_contextualize_pairs_a_loose_target_with_the_situation(self):
        pattern = contextualize_pattern(["pip", "uv"], "never use pip directly, always use uv pip")
        self.assertIsNone(lint_pattern(pattern))
        self.assertTrue(regex_matches(pattern, "installing with pip directly"))
        self.assertFalse(regex_matches(pattern, "pip install requests"))
        self.assertNotIn("uv", pattern)  # only the subject, not the replacement tool

    def test_contextualize_keeps_identifier_targets_and_drops_hopeless_ones(self):
        self.assertIsNone(lint_pattern(contextualize_pattern(["cli.py"], "don't edit cli.py")))
        self.assertIsNone(contextualize_pattern(["pip"], "never use pip"))  # no situation words to pair with

    def test_auto_learn_from_correction_keeps_tool_corrections_but_anchored(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            entry = engine.auto_learn_from_correction("do not run pytest without the -q flag")
            self.assertIsNotNone(entry)
            self.assertFalse(regex_matches(entry["pattern"], "pytest là gì"))
            self.assertTrue(regex_matches(entry["pattern"], "run pytest without flags"))
            self.assertIsNone(engine.auto_learn_from_correction("never use pip"))

    def test_specificity_cases_from_a_real_repo(self):
        """Prompts the old keyword patterns wrongly fired on must not match the tightened ones."""
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            engine.add_fact(
                "(run-e2e|(create|book).{0,12}order.{0,40}(staging|test|e2e|[0-9]{8,}|stops))",
                "Use scripts/run-e2e.py", fact_id="order",
            )
            for prompt in ("what is an order", "run the login test case on mobile", "what is rtk"):
                self.assertEqual(engine.match(prompt, record_hits=False), [], prompt)
            for prompt in ("create order on staging for customer 5551234567", "book order with 2 stops"):
                self.assertEqual(len(engine.match(prompt, record_hits=False)), 1, prompt)

    def test_lint_fact_content_rejects_trivial_commands_and_generic_platitudes(self):
        from core.facts_engine import lint_fact_content
        # Trivial standard commands
        self.assertIsNotNone(lint_fact_content("npm test"))
        self.assertIsNotNone(lint_fact_content("Run 'npm test'"))
        self.assertIsNotNone(lint_fact_content("git status"))
        self.assertIsNotNone(lint_fact_content("python main.py"))
        self.assertIsNotNone(lint_fact_content("pytest"))
        self.assertIsNotNone(lint_fact_content("pytest tests/"))
        self.assertIsNotNone(lint_fact_content("cargo build"))
        self.assertIsNotNone(lint_fact_content("git diff"))
        self.assertIsNotNone(lint_fact_content("cargo check"))

        # Generic platitudes
        self.assertIsNotNone(lint_fact_content("Write clean code"))
        self.assertIsNotNone(lint_fact_content("Remember to test your code"))

        # High-signal facts with flags, paths, env vars, or directives
        self.assertIsNone(lint_fact_content("Run with 'pytest tests/ -q --tb=short'"))
        self.assertIsNone(lint_fact_content("Never mutate token keys directly"))
        self.assertIsNone(lint_fact_content("Prefix shell commands with rtk"))
        self.assertIsNone(lint_fact_content("Always pass DATABASE_URL=test when running migrations"))
        self.assertIsNone(lint_fact_content("Keep the exit codes stable in cli.py"))

    def test_add_fact_enforces_fact_content_linting_unless_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            with self.assertRaisesRegex(ValueError, "trivial command"):
                engine.add_fact("npm.{0,30}(test)", "npm test")
            self.assertEqual(engine.list_facts(), [])
            # With force=True, it passes
            entry = engine.add_fact("npm.{0,30}(test)", "npm test", force=True)
            self.assertEqual(entry["fact"], "npm test")

    def test_prune_facts_removes_zero_utility_and_stale_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = FactsEngine(Path(tmp) / "facts.jsonl")
            # 1. Fact with 25 hits and 0 attribution -> zero utility
            f1 = engine.add_fact("pytest.{0,30}(tests)", "run with -q", force=True)
            f1["hits"] = 25
            f1["attributed_hits"] = 0

            # 2. Fact with high attribution -> useful
            f2 = engine.add_fact("rtk.{0,30}(pytest)", "prefix with rtk", force=True)
            f2["hits"] = 10
            f2["attributed_hits"] = 8

            # 3. Stale fact created 40 days ago with 0 hits
            f3 = engine.add_fact("auth.{0,30}(tokens)", "never edit tokens", force=True)
            f3["hits"] = 0
            f3["created_at"] = "2026-09-01T00:00:00Z"

            engine._save_merged([f1, f2, f3])

            # Dry run test
            pruned, kept = engine.prune_facts(min_hits=20, max_age_days=30, dry_run=True)
            self.assertEqual(len(pruned), 2)
            self.assertEqual(len(kept), 1)
            self.assertEqual(len(engine.list_facts()), 3)  # unchanged on disk

            # Real prune
            pruned, kept = engine.prune_facts(min_hits=20, max_age_days=30, dry_run=False)
            self.assertEqual(len(pruned), 2)
            self.assertEqual(len(kept), 1)
            self.assertEqual(len(engine.list_facts()), 1)
            self.assertEqual(engine.list_facts()[0]["id"], f2["id"])


class TestLocaleTriggers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = FactsEngine(Path(self.tmp.name) / "facts.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_rules_in_many_languages_are_learned(self):
        prompts = [
            "No uses `db_migrate.py` para borrar datos de producción",    # es
            "Nunca edite `settings_prod.py` diretamente neste projeto",   # pt
            "Ne modifie pas `legacy_core.py` sans prévenir l'équipe",     # fr
            "Verwende nie `deploy_all.sh` auf dem Hauptzweig",            # de
            "不要修改 `config_loader.py` 文件",                           # zh (short CJK rule)
            "`build_all.sh` は絶対に実行しないで",                        # ja
            "`pkg_lock.json` 파일은 절대 수정하지 마",                    # ko
            "Jangan ubah `routes_main.py` tanpa review dulu",             # id
        ]
        for p in prompts:
            self.assertIsNotNone(self.engine.auto_learn_from_correction(p), p)

    def test_questions_are_not_learned(self):
        for p in ["为什么 config_loader.py 不要修改呢", "¿Por qué no usar db_migrate.py en producción?",
                  "Warum nie `deploy_all.sh` benutzen aber trotzdem", "何故 build_all.sh は絶対に動かないの"]:
            self.assertIsNone(self.engine.auto_learn_from_correction(p), p)

    def test_user_triggers_file_adds_a_language(self):
        from core import fact_helpers
        home = Path(self.tmp.name)
        import json
        (home / "triggers.json").write_text(
            json.dumps({"xx": {"correction": [r"zorg\s+voor"], "question_start": []}}), encoding="utf-8")
        old = os.environ.get("CENTSIBLE_HOME")
        os.environ["CENTSIBLE_HOME"] = str(home)
        try:
            q, c = fact_helpers._compile_triggers(fact_helpers._load_trigger_tables())
            self.assertTrue(c.search("zorg voor deploy_all.sh"))
        finally:
            if old is None:
                os.environ.pop("CENTSIBLE_HOME")
            else:
                os.environ["CENTSIBLE_HOME"] = old

    def test_invalid_fragment_is_skipped(self):
        from core import fact_helpers
        q, c = fact_helpers._compile_triggers([{"correction": ["(", "ok\\s+now"], "question_start": ["("]}])
        self.assertTrue(c.search("ok now"))


class TestStatsSidecar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "facts.jsonl"
        self.engine = FactsEngine(self.path)
        self.engine.add_fact("deploy_staging", "Run make deploy-staging.", fact_id="d")

    def tearDown(self):
        self.tmp.cleanup()

    def test_hits_do_not_touch_facts_file(self):
        before = self.path.read_text(encoding="utf-8")
        self.engine.match("please deploy_staging now")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertNotIn("hits", before)
        self.assertEqual(self.engine.get_fact("d")["hits"], 1)
        self.assertTrue((self.path.parent / "facts.stats.json").exists())

    def test_legacy_inline_counters_migrate_on_write(self):
        self.path.write_text(
            '{"id": "d", "pattern": "deploy_staging", "fact": "Run make deploy-staging.", "hits": 7}\n',
            encoding="utf-8",
        )
        self.assertEqual(self.engine.get_fact("d")["hits"], 7)
        self.engine.match("deploy_staging")
        self.assertEqual(self.engine.get_fact("d")["hits"], 8)
        self.assertNotIn("hits", self.path.read_text(encoding="utf-8"))

    def test_remove_fact_drops_its_stats(self):
        self.engine.match("deploy_staging")
        self.engine.remove_fact("d")
        self.assertFalse((self.path.parent / "facts.stats.json").exists())


# A real user pattern: a bare (?i) in the middle. Python < 3.11 warns, 3.11+ raises "global flags not at the start".
LATE_FLAG_PATTERN = "((?i)(delete|xóa).{0,30}testruns?|testomat.{0,30}(delete|xóa).{0,20}testruns?)"


class TestPatternHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "facts.jsonl"
        self.engine = FactsEngine(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def codes(self, pattern):
        return [(level, code) for level, code, _ in pattern_health(pattern)]

    def test_invalid_regex_is_an_error(self):
        self.assertEqual(self.codes("[invalid regex("), [("ERROR", "invalid-regex")])

    def test_late_global_flag_is_flagged_on_every_python(self):
        self.assertEqual(self.codes(LATE_FLAG_PATTERN), [("WARN", "late-global-flag")])
        self.assertEqual(self.codes("deploy_(?s)staging"), [("WARN", "late-global-flag")])
        self.assertEqual(self.codes("a(?is)b"), [("WARN", "late-global-flag")])

    def test_flag_lookalikes_are_not_flagged(self):
        for p in (r"(deploy_\(?i)", "(?i)deploy_staging", "(?i)(?s)deploy_staging", "a(?i:b)c_d", "deploy_(?=staging)x",
                  "deploy_(?:staging|prod)", "(?P<n>deploy_staging)", "deploy_[(?i)]x", "deploy_(?!x)y"):
            self.assertEqual(self.codes(p), [], p)

    def test_wide_wildcard_warns_above_500_only(self):
        self.assertEqual(self.codes("deploy_staging.{0,4000}failed"), [("WARN", "wide-wildcard")])
        self.assertEqual(self.codes("deploy_staging.{900}failed"), [("WARN", "wide-wildcard")])
        self.assertEqual(self.codes("deploy_staging.{0,500}failed"), [])
        self.assertEqual(self.codes(r"deploy_staging\.{0,4000}failed"), [])  # escaped dot is a literal

    def test_normalize_pattern_hoists_late_flags_and_leaves_the_rest_alone(self):
        self.assertEqual(normalize_pattern("((?i)a_b|c_d)"), "(?i)(a_b|c_d)")
        self.assertEqual(normalize_pattern("(?i)a(?s)b_c"), "(?is)ab_c")
        for p in ("deploy_(?:a|b)", r"\(?i)x", "(?i)deploy_staging", "[(?i)]", "deploy_staging.{0,4000}"):
            self.assertEqual(normalize_pattern(p), p)

    def test_late_flag_pattern_matches_after_normalization(self):
        # Python 3.11+ rejects the raw pattern: that is what silently killed such facts.
        if sys.version_info >= (3, 11):
            with self.assertRaises(re.error):
                re.compile(LATE_FLAG_PATTERN, re.IGNORECASE)
        self.assertTrue(regex_matches(LATE_FLAG_PATTERN, "xóa testrun testomat"))
        self.assertTrue(regex_matches(LATE_FLAG_PATTERN, "DELETE the testrun"))
        self.assertFalse(regex_matches(LATE_FLAG_PATTERN, "run the tests"))

    def test_add_fact_accepts_late_flag_with_warning_and_stores_it_hoisted(self):
        entry = self.engine.add_fact(LATE_FLAG_PATTERN, "Delete testruns via the Testomat API.", force=True)
        self.assertTrue(any("late-global-flag" in w for w in entry["warnings"]))
        self.assertTrue(entry["pattern"].startswith("(?i)"))
        self.assertTrue(self.engine.match("xóa testrun testomat", record_hits=False))
        self.assertNotIn("warnings", self.path.read_text(encoding="utf-8"))

    def test_add_fact_still_rejects_invalid_pattern(self):
        with self.assertRaises(ValueError):
            self.engine.add_fact("deploy_(staging", "x", force=True)

    def test_hand_edited_invalid_fact_is_skipped_and_reported_once(self):
        from core.event_log import read_events
        self.path.write_text(
            '{"id": "bad", "pattern": "deploy_(staging", "fact": "Use make deploy."}\n'
            '{"id": "good", "pattern": "deploy_prod", "fact": "Use make deploy-prod."}\n',
            encoding="utf-8",
        )
        for _ in range(3):
            self.assertEqual([m["id"] for m in self.engine.match("deploy_prod and deploy_(staging")], ["good"])
        self.engine.match_tool_call({"name": "Bash", "args": {"command": "deploy_(staging"}})
        errors = [e for e in read_events() if e["event"] == "pattern_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["fact_id"], "bad")

    def test_late_flag_fact_edited_by_hand_still_fires(self):
        self.path.write_text(json.dumps({"id": "late", "pattern": LATE_FLAG_PATTERN, "fact": "Use the API."}) + "\n", encoding="utf-8")
        self.assertEqual([m["id"] for m in self.engine.match("xóa testrun testomat")], ["late"])


class TestAutoLearnNoiseFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = FactsEngine(Path(self.tmp.name) / "facts.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_lone_ephemeral_ids_are_rejected(self):
        for p in (
            "đừng sửa lại đơn `26Y8MDGO` nữa nhé",
            "never touch order `3f2a9c1e-7b4d-4e8a-9a51-0c6d2b7e1f44` again",
            "never rerun `9f86d081884c7d659a2feaa0c55ad015` manually",
            "don't call `84901234567` anymore",
            "never cancel `ORD-12345` by hand",
        ):
            self.assertIsNone(self.engine.auto_learn_from_correction(p), p)
        self.assertEqual(self.engine.list_facts(), [])

    def test_identifier_like_fast_e2e_script_is_still_learned(self):
        entry = self.engine.auto_learn_from_correction("always run `fast-e2e.py` before pushing to main")
        self.assertIsNotNone(entry)
        self.assertTrue(entry["pattern"].startswith(r"fast\-e2e\.py"))
        self.assertTrue(regex_matches(entry["pattern"], "run fast-e2e.py please"))

    def test_mixed_targets_with_one_real_identifier_are_kept(self):
        entry = self.engine.auto_learn_from_correction("don't edit `26Y8MDGO` or legacy_auth.py by hand")
        self.assertIsNotNone(entry)
        self.assertIn("legacy_auth", entry["pattern"])

    def test_regex_special_chars_in_targets_are_escaped(self):
        entry = self.engine.auto_learn_from_correction("never edit `db.migrate_v2.py` by hand, it is generated")
        self.assertIsNotNone(entry)
        re.compile(entry["pattern"])
        self.assertTrue(entry["pattern"].startswith(r"db\.migrate_v2\.py"))
        self.assertTrue(regex_matches(entry["pattern"], "editing db.migrate_v2.py now"))
        self.assertIsNone(re.search(entry["pattern"].split("|")[0], "editing dbXmigrate_v2Xpy now"))

    def test_bare_negation_fragments_are_not_learned(self):
        for p in ("không phải, dùng legacy_auth.py", "No, not legacy_auth.py"):
            self.assertIsNone(self.engine.auto_learn_from_correction(p), p)
        # A longer prompt with the same opener states a full rule and is still learned.
        self.assertIsNotNone(self.engine.auto_learn_from_correction(
            "no, not legacy_auth.py: never edit it directly, always go through jwt_middleware.py"))


if __name__ == "__main__":
    unittest.main()
