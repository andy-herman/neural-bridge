"""Unit tests for flush.py and schema.py.

Stdlib-only. No real Claude CLI calls — the subprocess is mocked.
Run: `python3 hooks/test_flush.py` (from repo root or anywhere).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HOOKS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS_DIR))

import flush  # noqa: E402
import schema  # noqa: E402


# ---------- schema.py ----------

class TestSchema(unittest.TestCase):
    def _valid(self, **overrides):
        base = {
            "decisions": ["Chose X"],
            "findings": ["Found Y"],
            "open_questions": ["What about Z?"],
            "proposed_concepts": [{"slug": "filing-gate", "summary": "PROMOTE/QUARANTINE/REJECT"}],
        }
        base.update(overrides)
        return base

    def test_valid_full(self):
        ok, err = schema.validate_flush_output(self._valid())
        self.assertTrue(ok, err)

    def test_valid_all_empty(self):
        ok, err = schema.validate_flush_output(self._valid(
            decisions=[], findings=[], open_questions=[], proposed_concepts=[]
        ))
        self.assertTrue(ok, err)

    def test_not_a_dict(self):
        ok, err = schema.validate_flush_output(["not", "a", "dict"])
        self.assertFalse(ok)
        self.assertIn("not a JSON object", err)

    def test_missing_key(self):
        bad = self._valid()
        del bad["decisions"]
        ok, err = schema.validate_flush_output(bad)
        self.assertFalse(ok)
        self.assertIn("missing", err)

    def test_extra_key(self):
        bad = self._valid()
        bad["bonus"] = "extra"
        ok, err = schema.validate_flush_output(bad)
        self.assertFalse(ok)
        self.assertIn("extra", err)

    def test_decisions_not_list(self):
        ok, err = schema.validate_flush_output(self._valid(decisions="not a list"))
        self.assertFalse(ok)
        self.assertIn("not a list", err)

    def test_decisions_contains_non_string(self):
        ok, err = schema.validate_flush_output(self._valid(decisions=["ok", 42]))
        self.assertFalse(ok)
        self.assertIn("[1]", err)

    def test_decisions_empty_string(self):
        ok, err = schema.validate_flush_output(self._valid(decisions=["", "ok"]))
        self.assertFalse(ok)
        self.assertIn("empty or whitespace", err)

    def test_concept_wrong_keys(self):
        ok, err = schema.validate_flush_output(self._valid(
            proposed_concepts=[{"slug": "ok", "summary": "ok", "extra": "no"}]
        ))
        self.assertFalse(ok)
        self.assertIn("slug,summary", err)

    def test_concept_slug_not_kebab(self):
        ok, err = schema.validate_flush_output(self._valid(
            proposed_concepts=[{"slug": "Not Kebab", "summary": "x"}]
        ))
        self.assertFalse(ok)
        self.assertIn("kebab-case", err)

    def test_concept_slug_valid_with_digits(self):
        ok, err = schema.validate_flush_output(self._valid(
            proposed_concepts=[{"slug": "cve-2026-12345", "summary": "x"}]
        ))
        self.assertTrue(ok, err)

    def test_concept_empty_summary(self):
        ok, err = schema.validate_flush_output(self._valid(
            proposed_concepts=[{"slug": "ok", "summary": "   "}]
        ))
        self.assertFalse(ok)

    def test_is_empty_session_true(self):
        self.assertTrue(schema.is_empty_session({
            "decisions": [], "findings": [], "open_questions": [], "proposed_concepts": []
        }))

    def test_is_empty_session_false(self):
        self.assertFalse(schema.is_empty_session({
            "decisions": ["x"], "findings": [], "open_questions": [], "proposed_concepts": []
        }))


# ---------- flush.py: parse_response ----------

class TestParseResponse(unittest.TestCase):
    def test_clean_json(self):
        s = '{"decisions":[],"findings":[],"open_questions":[],"proposed_concepts":[]}'
        ok, data, err = flush.parse_response(s)
        self.assertTrue(ok, err)
        self.assertEqual(data["decisions"], [])

    def test_code_fenced_json(self):
        s = '```json\n{"decisions":[],"findings":[],"open_questions":[],"proposed_concepts":[]}\n```'
        ok, data, err = flush.parse_response(s)
        self.assertTrue(ok, err)

    def test_code_fenced_no_lang(self):
        s = '```\n{"decisions":[],"findings":[],"open_questions":[],"proposed_concepts":[]}\n```'
        ok, data, err = flush.parse_response(s)
        self.assertTrue(ok, err)

    def test_invalid_json(self):
        ok, data, err = flush.parse_response("not json at all")
        self.assertFalse(ok)
        self.assertTrue(err.startswith("json_decode"))

    def test_schema_invalid(self):
        ok, data, err = flush.parse_response('{"decisions": []}')
        self.assertFalse(ok)
        self.assertTrue(err.startswith("schema"))


# ---------- flush.py: render & block building ----------

class TestRendering(unittest.TestCase):
    def test_render_section_empty(self):
        out = flush.render_section("Decisions", [])
        self.assertEqual(out, ["### Decisions", "", "- (none)", ""])

    def test_render_section_strings(self):
        out = flush.render_section("Findings", ["a", "b"])
        self.assertEqual(out, ["### Findings", "", "- a", "- b", ""])

    def test_render_section_concepts(self):
        out = flush.render_section("Proposed concepts", [{"slug": "x", "summary": "y"}])
        self.assertEqual(out, ["### Proposed concepts", "", "- x: y", ""])

    def test_build_session_block_shape(self):
        data = {
            "decisions": ["d1"],
            "findings": ["f1"],
            "open_questions": ["q1"],
            "proposed_concepts": [{"slug": "c1", "summary": "summary one"}],
        }
        block = flush.build_session_block(
            data=data,
            session_id="sess-x",
            transcript_path="/tmp/t.jsonl",
            transcript_hash="abc123",
            hook_event="SessionEnd",
            session_n=1,
            started_at="2026-05-09T07:00:00Z",
            ended_at="2026-05-09T07:01:00Z",
        )
        self.assertIn("## Session 1 —", block)
        self.assertIn("session_id: sess-x", block)
        self.assertIn("transcript_sha256: abc123", block)
        self.assertIn("hook_event: SessionEnd", block)
        self.assertIn("- d1", block)
        self.assertIn("- c1: summary one", block)


# ---------- flush.py: append_session + count_existing_sessions ----------

class TestAppendSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_dir = flush.DAILY_LOGS_DIR
        self._orig_queue = flush.QUEUE_LOG
        flush.DAILY_LOGS_DIR = self.tmp_path / "daily-logs"
        flush.QUEUE_LOG = flush.DAILY_LOGS_DIR / "_queue.log"

    def tearDown(self):
        flush.DAILY_LOGS_DIR = self._orig_dir
        flush.QUEUE_LOG = self._orig_queue
        self.tmp.cleanup()

    def _block(self, n: int) -> str:
        return flush.build_session_block(
            data={"decisions": [f"d{n}"], "findings": [], "open_questions": [], "proposed_concepts": []},
            session_id=f"sess-{n}",
            transcript_path="/tmp/t.jsonl",
            transcript_hash="hash",
            hook_event="SessionEnd",
            session_n=n,
            started_at="2026-05-09T07:00:00Z",
            ended_at="2026-05-09T07:01:00Z",
        )

    def test_first_session_creates_file_with_frontmatter(self):
        log_file = flush.append_session("research", self._block(1), session_n=1)
        text = log_file.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\ntype: daily-log\n"))
        self.assertIn("agent: research", text)
        self.assertIn("session_count: 1", text)
        self.assertIn("## Session 1 —", text)

    def test_second_session_appends_separator_and_increments(self):
        flush.append_session("research", self._block(1), session_n=1)
        flush.append_session("research", self._block(2), session_n=2)
        log_file = flush.DAILY_LOGS_DIR / "research" / f"{flush.utc_today()}.md"
        text = log_file.read_text(encoding="utf-8")
        self.assertIn("session_count: 2", text)
        self.assertNotIn("session_count: 1", text)
        self.assertIn("\n---\n\n## Session 2 —", text)
        self.assertEqual(flush.count_existing_sessions(log_file), 2)

    def test_count_existing_sessions_no_file(self):
        log_file = flush.DAILY_LOGS_DIR / "research" / "1900-01-01.md"
        self.assertEqual(flush.count_existing_sessions(log_file), 0)


# ---------- flush.py: write_failed + write_queue ----------

class TestFailureAndQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_dir = flush.DAILY_LOGS_DIR
        self._orig_queue = flush.QUEUE_LOG
        flush.DAILY_LOGS_DIR = self.tmp_path / "daily-logs"
        flush.QUEUE_LOG = flush.DAILY_LOGS_DIR / "_queue.log"

    def tearDown(self):
        flush.DAILY_LOGS_DIR = self._orig_dir
        flush.QUEUE_LOG = self._orig_queue
        self.tmp.cleanup()

    def test_write_failed(self):
        flush.write_failed("research", "sess-bad", "raw model output", "json_decode:bad token")
        failed = flush.DAILY_LOGS_DIR / "research" / "_failed" / "sess-bad.txt"
        self.assertTrue(failed.exists())
        self.assertIn("raw model output", failed.read_text(encoding="utf-8"))
        self.assertIn("json_decode:bad token", failed.read_text(encoding="utf-8"))

    def test_write_queue(self):
        flush.write_queue("research", "sess-1", "flushed")
        text = flush.QUEUE_LOG.read_text(encoding="utf-8")
        self.assertIn("research sess-1 flushed", text)


# ---------- flush.py: main() with mocked subprocess ----------

class TestMainWithMockedSubprocess(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_dir = flush.DAILY_LOGS_DIR
        self._orig_queue = flush.QUEUE_LOG
        flush.DAILY_LOGS_DIR = self.tmp_path / "daily-logs"
        flush.QUEUE_LOG = flush.DAILY_LOGS_DIR / "_queue.log"
        # main() appends to the agent's vault progress.md. Point it at a vault
        # that does not exist, or on any machine that has the real one these
        # tests write "Chose X" into Agents/research/progress.md (they did,
        # 2026-09-25). Tests that exercise the append patch it again locally.
        progress_patch = patch("scripts.discord_bot.progress_log.AGENTS_BASE",
                               self.tmp_path / "no-vault")
        progress_patch.start()
        self.addCleanup(progress_patch.stop)
        # Each session's flushed offset (hooks/transcript_delta.py), kept out
        # of the real Application Support folder.
        offsets_patch = patch("transcript_delta.OFFSETS_DIR", self.tmp_path / "offsets")
        offsets_patch.start()
        self.addCleanup(offsets_patch.stop)
        self.transcript = self.tmp_path / "transcript.jsonl"
        self.transcript.write_text(
            '{"type":"user","message":{"role":"user","content":"hi"},"timestamp":"2026-10-20T02:10:09Z"}\n',
            encoding="utf-8")

    def tearDown(self):
        flush.DAILY_LOGS_DIR = self._orig_dir
        flush.QUEUE_LOG = self._orig_queue
        self.tmp.cleanup()

    def _run_main(self, argv: list[str]) -> int:
        with patch.object(sys, "argv", ["flush.py", *argv]):
            return flush.main()

    def _mock_claude(self, stdout_text: str, returncode: int = 0):
        class _Result:
            stdout = stdout_text
            stderr = ""
        _Result.returncode = returncode

        def runner(*args, **kwargs):
            return _Result()
        return runner

    def test_happy_path_writes_session_block(self):
        valid_json = json.dumps({
            "decisions": ["Chose X"],
            "findings": ["Found Y"],
            "open_questions": [],
            "proposed_concepts": [],
        })
        with patch("flush.subprocess.run", side_effect=self._mock_claude(valid_json)):
            rc = self._run_main([
                "--agent", "research",
                "--session-id", "sess-happy",
                "--transcript", str(self.transcript),
            ])
        self.assertEqual(rc, 0)
        log_file = flush.DAILY_LOGS_DIR / "research" / f"{flush.utc_today()}.md"
        self.assertTrue(log_file.exists())
        self.assertIn("Chose X", log_file.read_text(encoding="utf-8"))
        self.assertIn("research sess-happy flushed", flush.QUEUE_LOG.read_text(encoding="utf-8"))

    def _flush_with_questions(self, agent: str, questions: list[str], session: str = "sess-q") -> int:
        data = json.dumps({"decisions": ["Chose X"], "findings": [], "open_questions": questions,
                           "proposed_concepts": []})
        with patch("flush.subprocess.run", side_effect=self._mock_claude(data)):
            return self._run_main(["--agent", agent, "--session-id", session,
                                   "--transcript", str(self.transcript)])

    def test_open_questions_reach_the_review_queue_for_attributed_agents_only(self):
        from scripts.review_queue import store as st
        db = self.tmp_path / "queue.db"
        with patch.dict(os.environ, {st.DB_ENV: str(db)}):
            self.assertEqual(self._flush_with_questions("research", ["Is the CTP draft final?", "(none)"]), 0)
            self.assertEqual(self._flush_with_questions(flush.schema.UNATTRIBUTED, ["Anything?"], "s2"), 0)
            items = st.Store(db).items()
        self.assertEqual([(i.kind, i.agent, i.payload["question"]) for i in items],
                         [(st.QUESTION, "research", "Is the CTP draft final?")])

    def test_progress_open_list_skips_questions_answered_on_a_card(self):
        # 2026-10-12: Andy answered Luna's question on its card; the next flush
        # still wrote it under "Open" in her progress log, right below the answer.
        from scripts.review_queue import questions, store as st
        db = self.tmp_path / "queue.db"
        agents = self.tmp_path / "Agents"
        agents.mkdir()
        with patch.dict(os.environ, {st.DB_ENV: str(db)}), \
                patch("scripts.discord_bot.progress_log.AGENTS_BASE", agents):
            [item] = questions.raise_from_flush("research", "sess-q", ["Is the CTP draft final yet?"])
            st.Store(db).decide(item.id, st.ANSWER, actor="t", data={"answer": "Yes."})
            self._flush_with_questions("research", ["Is the CTP draft final yet, or still in review?",
                                                    "Who owns the CAF summary?"])
        text = (agents / "research" / "progress.md").read_text(encoding="utf-8")
        self.assertIn("Who owns the CAF summary?", text)
        self.assertNotIn("still in review", text)

    def test_a_broken_queue_never_costs_the_flush(self):
        with patch("scripts.review_queue.questions.raise_from_flush", side_effect=RuntimeError("db locked")):
            self.assertEqual(self._flush_with_questions("research", ["Is it final?"]), 0)
        log_file = flush.DAILY_LOGS_DIR / "research" / f"{flush.utc_today()}.md"
        self.assertTrue(log_file.exists(), "the daily log is still written")
        self.assertIn("questions:0 RuntimeError: db locked", flush.QUEUE_LOG.read_text(encoding="utf-8"))

    def test_the_prompt_goes_in_on_stdin_not_as_an_argument(self):
        # 2026-10-12: a 755 KB transcript as an argv entry failed with E2BIG
        # before claude started, and the flush died without a trace.
        calls = []
        valid = json.dumps({"decisions": ["Chose X"], "findings": [], "open_questions": [],
                            "proposed_concepts": []})

        def runner(argv, **kw):
            calls.append((argv, kw))
            return self._mock_claude(valid)()

        self.transcript.write_text(json.dumps({"type": "user", "message": {"content": "x" * 50_000}}) + "\n",
                                   encoding="utf-8")
        with patch("flush.subprocess.run", side_effect=runner):
            self.assertEqual(self._run_main(["--agent", "research", "--session-id", "s-stdin",
                                             "--transcript", str(self.transcript)]), 0)
        argv, kw = calls[0]
        self.assertIn("x" * 50_000, kw["input"])
        self.assertTrue(all(len(a) < 1000 for a in argv), "no argument carries the transcript")

    def test_a_process_that_cannot_start_is_logged_as_failed(self):
        with patch("flush.subprocess.run", side_effect=OSError(7, "Argument list too long")):
            self.assertEqual(self._run_main(["--agent", "research", "--session-id", "s-e2big",
                                             "--transcript", str(self.transcript)]), 0)
        self.assertIn("research s-e2big failed", flush.QUEUE_LOG.read_text(encoding="utf-8"))

    def test_any_crash_is_recorded_not_lost(self):
        with patch("flush.build_prompt", side_effect=KeyError("boom")), \
                patch("flush._telemetry") as telemetry:
            self.assertEqual(self._run_main(["--agent", "research", "--session-id", "s-crash",
                                             "--transcript", str(self.transcript)]), 0)
        self.assertIn("research s-crash failed:crash_KeyError", flush.QUEUE_LOG.read_text(encoding="utf-8"))
        self.assertFalse(telemetry.call_args.kwargs["ok"])

    def test_long_transcripts_keep_their_tail_and_skip_clearing(self):
        text = "".join(f"line {i}\n" for i in range(100_000))
        tail, cut = flush._tail(text, limit=10_000)
        self.assertTrue(cut)
        self.assertLess(len(tail), 10_200)
        self.assertIn("line 99999", tail)
        self.assertNotIn("line 0\n", tail)
        self.assertEqual(flush._tail("short", limit=10_000), ("short", False))

        seen = {}
        valid = json.dumps({"decisions": ["Chose X"], "findings": [], "open_questions": ["Q?"],
                            "proposed_concepts": []})
        self.transcript.write_text("".join(
            json.dumps({"type": "user", "message": {"role": "user", "content": f"line {i}"}}) + "\n"
            for i in range(100_000)), encoding="utf-8")
        with patch("flush.subprocess.run", side_effect=self._mock_claude(valid)), \
                patch.object(flush, "MAX_TRANSCRIPT_CHARS", 10_000), \
                patch("flush._queue_questions", side_effect=lambda *a, **kw: seen.update(kw) or (0, "queued")):
            self._run_main(["--agent", "research", "--session-id", "s-long", "--transcript", str(self.transcript)])
        self.assertEqual(seen, {"complete": False}, "a cut transcript must not clear earlier questions")

    def test_empty_session_skipped(self):
        empty_json = json.dumps({
            "decisions": [], "findings": [], "open_questions": [], "proposed_concepts": []
        })
        with patch("flush.subprocess.run", side_effect=self._mock_claude(empty_json)):
            rc = self._run_main([
                "--agent", "research",
                "--session-id", "sess-empty",
                "--transcript", str(self.transcript),
            ])
        self.assertEqual(rc, 0)
        log_file = flush.DAILY_LOGS_DIR / "research" / f"{flush.utc_today()}.md"
        self.assertFalse(log_file.exists())
        self.assertIn("research sess-empty skipped:empty", flush.QUEUE_LOG.read_text(encoding="utf-8"))

    def test_subprocess_env_tells_the_prompt_hook_to_stand_down(self):
        env = flush._subprocess_env_for_claude()
        self.assertEqual(env.get("NB_SKIP_WIKI_RECALL"), "1")
        self.assertNotIn("NB_DISCORD_WEBHOOK", env)

    def test_subprocess_env_takes_the_api_route_when_a_key_is_configured(self):
        inherited = {"ANTHROPIC_BASE_URL": "https://desktop.invalid",
                     "ANTHROPIC_API_KEY": "sk-ant-inherited", "ANTHROPIC_TOKEN": "t",
                     "NB_ANTHROPIC_API_KEY": "sk-ant-test-env", "NB_MODEL_ROUTE": ""}
        with patch.dict(os.environ, inherited, clear=False):
            env = flush._subprocess_env_for_claude()
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-test-env")
        self.assertNotIn("ANTHROPIC_BASE_URL", env)
        self.assertNotIn("ANTHROPIC_TOKEN", env)

    def test_subprocess_env_pins_the_proxy_whatever_it_inherits(self):
        # flush inherits the ended session's environment: the proxy inside an
        # agent turn, the desktop app's URL inside a desktop session, a
        # credit-less key under ~/.hermes/.env. It must land on the proxy.
        inherited = {"ANTHROPIC_BASE_URL": "https://desktop.invalid",
                     "ANTHROPIC_API_KEY": "sk-ant-no-credit", "ANTHROPIC_TOKEN": "t",
                     "ANTHROPIC_AUTH_TOKEN": "t", "NB_AGENT_ID": "research"}
        import claude_env
        # Hermetic: the real model gateway may be running on this machine.
        with patch.dict(os.environ, inherited, clear=False), \
                patch.object(claude_env, "gateway_up", return_value=False):
            os.environ.pop("NB_COPILOT_API_BASE", None)
            env = flush._subprocess_env_for_claude()
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://localhost:4141")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "copilot-proxy")
        self.assertNotIn("ANTHROPIC_TOKEN", env)
        self.assertEqual(env.get("NB_AGENT_ID"), "research")

    def test_default_model_is_one_the_proxy_serves(self):
        # Until 2026-09-25 this was claude-sonnet-5, which the proxy rejects.
        import claude_env
        self.assertTrue(claude_env.proxy_supports(flush.DEFAULT_MODEL), flush.DEFAULT_MODEL)

    def test_subprocess_env_stops_flush_from_flushing_itself(self):
        # The extraction call is a claude -p session; SessionEnd fires for it
        # (nested hooks verified 2026-09-23). Without this flag the hook would
        # spawn a flush of the flush, and so on, one model call per level.
        env = flush._subprocess_env_for_claude()
        self.assertEqual(env.get("NB_SKIP_FLUSH"), "1")
        import session_end
        self.assertEqual(session_end.flush_opt_out(env), "skipped:NB_SKIP_FLUSH")

    def test_telemetry_records_each_terminal_outcome(self):
        valid = json.dumps({"decisions": ["Chose X"], "findings": [], "open_questions": [], "proposed_concepts": []})
        empty = json.dumps({"decisions": [], "findings": [], "open_questions": [], "proposed_concepts": []})
        cases = [(valid, True, "session_n=1"), (empty, True, "skipped:empty"), ("not json", False, "failed:json_decode")]
        for stdout, ok, detail in cases:
            with self.subTest(detail=detail), \
                 patch("flush.subprocess.run", side_effect=self._mock_claude(stdout)), \
                 patch.object(flush, "_telemetry") as tel:
                self._run_main(["--agent", "research", "--session-id", "s-" + detail,
                                "--transcript", str(self.transcript), "--no-discord"])
            tel.assert_called_once()
            self.assertEqual(tel.call_args.args[0], "research")
            self.assertEqual(tel.call_args.kwargs["ok"], ok)
            # Failures carry the error head after the prefix (see flush.main).
            self.assertTrue(tel.call_args.kwargs["detail"].startswith(detail), tel.call_args.kwargs["detail"])

    def test_progress_entry_is_written_at_session_close(self):
        valid = json.dumps({"decisions": ["Chose X"], "findings": ["Found Y"],
                            "open_questions": [], "proposed_concepts": []})
        with patch("flush.subprocess.run", side_effect=self._mock_claude(valid)), \
             patch.object(flush, "_progress_append", return_value=(True, "appended")) as prog:
            self._run_main(["--agent", "research", "--session-id", "s-prog",
                            "--transcript", str(self.transcript), "--no-discord"])
        prog.assert_called_once()
        agent, data, session_id, hook_event = prog.call_args.args
        self.assertEqual((agent, session_id, hook_event), ("research", "s-prog", "SessionEnd"))
        self.assertEqual(data["decisions"], ["Chose X"])

    def test_progress_append_skips_unattributed_and_missing_vault(self):
        data = {"decisions": ["a"], "findings": [], "open_questions": []}
        self.assertEqual(flush._progress_append("_unattributed", data, "s", "SessionEnd")[0], False)
        with patch("scripts.discord_bot.progress_log.AGENTS_BASE", self.tmp_path / "no-vault"):
            ok, reason = flush._progress_append("research", data, "s", "SessionEnd")
        self.assertFalse(ok)
        self.assertEqual(reason, "vault absent")

    def test_progress_append_with_nothing_narrative_is_ok_not_failure(self):
        data = {"decisions": [], "findings": [], "open_questions": [],
                "proposed_concepts": [{"slug": "x", "summary": "y"}]}
        vault = self.tmp_path / "Agents"
        vault.mkdir()
        with patch("scripts.discord_bot.progress_log.AGENTS_BASE", vault):
            ok, reason = flush._progress_append("research", data, "s", "SessionEnd")
        self.assertEqual((ok, reason), (True, "nothing to log"))
        self.assertFalse((vault / "research" / "progress.md").exists())

    def test_progress_append_writes_into_a_present_vault(self):
        data = {"decisions": ["a"], "findings": [], "open_questions": ["q"]}
        vault = self.tmp_path / "Agents"
        vault.mkdir()
        with patch("scripts.discord_bot.progress_log.AGENTS_BASE", vault):
            ok, reason = flush._progress_append("research", data, "sess-1234", "SessionEnd")
        self.assertTrue(ok, reason)
        text = (vault / "research" / "progress.md").read_text(encoding="utf-8")
        self.assertIn("session sess-123", text)
        self.assertIn("- q", text)

    def test_parse_failure_writes_failed_without_a_second_call(self):
        runner = self._mock_claude("not json at all")
        with patch("flush.subprocess.run", side_effect=runner) as run:
            rc = self._run_main([
                "--agent", "research",
                "--session-id", "sess-bad",
                "--transcript", str(self.transcript),
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_count, 1, "a reply that is not JSON is not retried at full price")
        failed = flush.DAILY_LOGS_DIR / "research" / "_failed" / "sess-bad.txt"
        self.assertTrue(failed.exists())
        queue = flush.QUEUE_LOG.read_text(encoding="utf-8")
        self.assertIn("research sess-bad failed:json_decode", queue)

    def test_only_a_transient_failure_gets_a_second_call(self):
        valid = json.dumps({"decisions": ["Chose X"], "findings": [], "open_questions": [],
                            "proposed_concepts": []})

        def results(*outcomes):
            seq = list(outcomes)

            def runner(*args, **kwargs):
                code, out = seq.pop(0)

                class _R:
                    returncode, stdout, stderr = code, out, ""
                return _R()
            return runner

        cases = {
            "overloaded, then fine": ([(1, "API Error: 529 Overloaded"), (0, valid)], 2, "flushed"),
            "a real error": ([(1, "API Error: 400 invalid request")], 1, "failed"),
        }
        for name, (outcomes, calls, status) in cases.items():
            with self.subTest(case=name):
                sid = f"sess-{name.split(',')[0].replace(' ', '-')}"
                with patch("flush.subprocess.run", side_effect=results(*outcomes)) as run:
                    self._run_main(["--agent", "research", "--session-id", sid,
                                    "--transcript", str(self.transcript), "--no-discord"])
                self.assertEqual(run.call_count, calls)
                self.assertIn(f"research {sid} {status}", flush.QUEUE_LOG.read_text(encoding="utf-8"))

    def test_transcript_missing(self):
        rc = self._run_main([
            "--agent", "research",
            "--session-id", "sess-no-tx",
            "--transcript", str(self.tmp_path / "does_not_exist.jsonl"),
        ])
        self.assertEqual(rc, 0)
        self.assertIn(
            "research sess-no-tx failed:transcript_missing",
            flush.QUEUE_LOG.read_text(encoding="utf-8"),
        )


class TestSecurityFindings(unittest.TestCase):
    """Tests for the fixes on the 2026-05-09 security-reviewer agent run."""

    def test_redact_transcript_path_replaces_home(self):
        # MEDIUM/LOW finding: absolute paths in Discord-posted blocks
        # surface filesystem layout. _redact_transcript_path collapses
        # /Users/<user>/foo/bar to ~/foo/bar before the value is included
        # in any post.
        import os
        home = os.path.expanduser("~")
        result = flush._redact_transcript_path(f"{home}/Development/neural-bridge/transcript.jsonl")
        self.assertEqual(result, "~/Development/neural-bridge/transcript.jsonl")

    def test_redact_transcript_path_passes_through_outside_home(self):
        result = flush._redact_transcript_path("/tmp/something.jsonl")
        self.assertEqual(result, "/tmp/something.jsonl")

    def test_subprocess_env_strips_webhook_var(self):
        # MEDIUM finding: NB_DISCORD_WEBHOOK should NOT be passed to the
        # claude -p subprocess where a tool call could surface it.
        with patch.dict(os.environ, {"NB_DISCORD_WEBHOOK": "https://leaky/webhook", "PATH": "/x"}, clear=False):
            env = flush._subprocess_env_for_claude()
        self.assertNotIn("NB_DISCORD_WEBHOOK", env)
        # Other env vars still pass through
        self.assertIn("PATH", env)



class TestCallClaudeErrorDetail(unittest.TestCase):
    def test_reports_the_api_error_from_stdout_not_the_cli_warning(self):
        # The 2026-09-25 outage showed only "exit_1" plus a CLI warning about
        # connectors, while the real 400 sat on stdout.
        class _Result:
            returncode = 1
            stdout = 'API Error: 400 {"error":{"message":"This model does not support assistant message prefill."}}'
            stderr = "claude.ai connectors are disabled because ANTHROPIC_API_KEY is set"

        with patch("flush.subprocess.run", return_value=_Result()):
            ok, _, err = flush.call_claude("p", "m", 5)
        self.assertFalse(ok)
        self.assertTrue(err.startswith("exit_1:API Error: 400"), err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
