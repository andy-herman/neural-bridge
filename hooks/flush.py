#!/usr/bin/env python3
"""flush.py — V1 implementation (issue #9 Phase A).

Invoked by hooks/session_end.py with --agent, --session-id, --transcript,
--hook-event. Calls `claude -p` with the flush prompt + transcript and
appends a structured session block to daily-logs/<agent>/YYYY-MM-DD.md
per ADR-007.

Light filing gate only: the prompt explicitly frames transcript content
as data-not-instructions, and provenance frontmatter (session_id,
transcript_sha256) is mandatory so a poisoned log is traceable. The
heavy filing gate (PROMOTE/QUARANTINE/REJECT) is compile.py's job and
ships in a later PR.

Tracks: issue #9. Replaces the stub from PR #26.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HOOKS_DIR.parent
DAILY_LOGS_DIR = REPO_ROOT / "daily-logs"
QUEUE_LOG = DAILY_LOGS_DIR / "_queue.log"
PROMPT_TEMPLATE = HOOKS_DIR / "prompts" / "flush_v1.md"

sys.path.insert(0, str(HOOKS_DIR))
import claude_env  # noqa: E402
import claude_usage  # noqa: E402
import discord_post  # noqa: E402
import schema  # noqa: E402
import transcript_delta as delta  # noqa: E402

DEFAULT_MODEL = claude_env.PIPELINE_MODEL  # fleet route; see hooks/claude_env.py
FLUSH_VERSION = "1.0"
DEFAULT_TIMEOUT = 300
# A flush sends only what is new since the session's last flush, condensed to
# conversation (hooks/transcript_delta.py). This caps that new part, for a
# first flush of a very long session.
MAX_TRANSCRIPT_CHARS = 400_000
# The bytes this run claimed, so a crash can hand them back (main()).
_CLAIM: tuple[str, int, int] | None = None


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def utc_hhmm() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M")


def write_queue(agent: str, session_id: str, status: str) -> None:
    DAILY_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{utc_iso()} {agent} {session_id} {status}\n"
    with QUEUE_LOG.open("a", encoding="utf-8") as f:
        f.write(line)


def transcript_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def build_prompt(template: str, agent: str, session_id: str, hook_event: str, transcript: str) -> str:
    return (
        template.replace("{agent}", agent)
        .replace("{session_id}", session_id)
        .replace("{hook_event}", hook_event)
        .replace("{transcript}", transcript)
    )


def _subprocess_env_for_claude() -> dict[str, str]:
    """Strip the Discord webhook env var before exec'ing claude -p.

    Defense in depth: if NB_DISCORD_WEBHOOK is set (the keychain-fallback
    override), it should not propagate into every subprocess where a tool
    call might surface it. flush.py uses the keychain directly via
    discord_post.send(), so the env var is unnecessary here regardless.

    Also sets NB_SKIP_WIKI_RECALL=1: the flush prompt is a fixed extraction
    template and must not have wiki concepts appended to it by the
    UserPromptSubmit hook, or the summary starts echoing the wiki back into
    the daily log it is supposed to feed.

    Also sets NB_SKIP_FLUSH=1: the extraction call is itself a `claude -p`
    session, and the repo's SessionEnd hook fires for it like any other.
    Without this the hook would spawn a second flush to summarise the
    extraction transcript, whose own call would fire the hook again, and so
    on: one model call per level, with nothing to stop it except the prompt
    (which embeds the previous level's transcript) eventually outgrowing the
    argv limit and crashing a flush. Verified 2026-09-23 that hooks do fire
    for nested `claude -p` calls and that their transcripts exist.

    Always takes the fleet route (claude_env.fleet_env: the Anthropic API when
    a key is configured, else the copilot-api proxy), whatever it inherited.
    This hook inherits the environment of the session that just ended, and
    until 2026-09-25 it called claude-sonnet-5 on whatever route that happened
    to be: the proxy inside an agent turn, which rejects Claude 5, so every
    flush of an agent turn failed with exit 1 and no daily log or progress
    entry was ever written.
    """
    env = claude_env.fleet_env(os.environ)
    env.pop("NB_DISCORD_WEBHOOK", None)
    env["NB_SKIP_WIKI_RECALL"] = "1"
    env["NB_SKIP_FLUSH"] = "1"
    return env


def _telemetry(agent: str, *, ok: bool, chars: int = 0, detail: str = "") -> None:
    """Record one WRITE event for store "flush_daily_log". Never raises.

    Until 2026-09 flush emitted no telemetry, so the memory canary could not
    tell a flush that had stopped from a fleet that was idle. This is the
    write half of Layer 4 becoming countable.
    """
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.discord_bot import memory_telemetry as mem
        mem.record(mem.WRITE, "flush_daily_log", agent_id=agent, ok=ok, chars=chars, detail=detail)
    except Exception:
        return


def _progress_append(agent: str, data: dict, session_id: str, hook_event: str) -> tuple[bool, str]:
    """Append this session's entry to the agent's vault progress.md.

    The narrative half of the consolidated note store
    (docs/MEMORY_CONSOLIDATION.md, Step 1). Never raises; returns (ok, reason).
    Skipped for unattributed sessions and on machines without the vault.
    """
    if agent == schema.UNATTRIBUTED:
        return False, "unattributed"
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.discord_bot import progress_log
        entry = progress_log.render_entry(
            session_id=session_id,
            decisions=data.get("decisions", []),
            findings=data.get("findings", []),
            open_questions=_still_open(agent, session_id, data.get("open_questions", [])),
            source=hook_event,
        )
        if not entry:
            # Nothing narrative to record (e.g. a session that only proposed
            # concepts). Not a failure of the write path.
            ok, reason = True, "nothing to log"
        else:
            ok, reason = progress_log.append_entry(agent, entry)
        try:
            from scripts.discord_bot import memory_telemetry as mem
            mem.record(mem.WRITE, progress_log.STORE, agent_id=agent, ok=ok,
                       chars=len(entry) if ok else 0, detail=reason)
        except Exception:
            pass
        return ok, reason
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _still_open(agent: str, session_id: str, open_questions: list[str]) -> list[str]:
    """The session's open questions minus those Andy already answered or
    dismissed on a review queue card. An answer given there lands in the
    progress log but never in the transcript, so flush keeps listing the
    question as open. If the queue cannot be read, nothing is dropped."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.review_queue import questions
        return questions.unanswered(agent, session_id, open_questions)
    except Exception:
        return list(open_questions)


def _queue_questions(agent: str, data: dict, session_id: str, *, complete: bool = True) -> tuple[int, str]:
    """Put this session's open questions in the review queue, where Andy can
    answer them from Telegram (scripts/review_queue/questions.py). Never
    raises: a queue that is unavailable must not cost the flush. Returns
    (items created, reason)."""
    if agent == schema.UNATTRIBUTED:
        return 0, "unattributed"
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.review_queue import questions
        created = questions.raise_from_flush(agent, session_id, data.get("open_questions", []),
                                             complete=complete)
        return len(created), "queued"
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def call_claude(prompt: str, model: str, timeout: int, agent: str = "") -> tuple[bool, str, str]:
    """Invoke `claude -p`. Return (ok, stdout, error_reason).

    The prompt goes in on stdin. It embeds the whole session transcript, and
    as an argument it failed to start at all once a session grew past about
    700 KB ("Argument list too long"): until 2026-10-12 that killed most
    flushes of long or resumed sessions, 943 of 1,323 in August, before they
    logged a thing.

    Each call writes a line to the fleet's usage log (hooks/claude_usage.py).
    """
    try:
        result = claude_usage.run_logged(
            ["claude", "-p", "--output-format", "json", "--model", claude_env.route_model(model),
             *claude_env.NO_TOOLS_ARGS, *claude_env.mcp_args()],
            job="flush", agent=agent, env=_subprocess_env_for_claude(), timeout=timeout, input=prompt)
    except claude_env.MissingApiKey as exc:
        return False, "", f"no_api_key: {exc}"
    except subprocess.TimeoutExpired:
        return False, "", "timeout"
    except FileNotFoundError:
        return False, "", "claude_cli_not_found"
    except OSError as exc:
        return False, "", f"spawn_failed:{type(exc).__name__}:{exc.errno}"
    if not result.ok:
        # The API's own error, a cap, or stderr (claude_usage.run_result).
        # Until 2026-09-25 only stderr was reported ("claude.ai connectors
        # are disabled...") while the real 400 went unseen.
        return False, result.text, result.error
    return True, result.text, ""


def strip_code_fences(text: str) -> str:
    """Strip a single leading/trailing ``` block if present."""
    text = text.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_response(stdout: str) -> tuple[bool, dict | None, str]:
    """Parse claude -p stdout as flush JSON. Return (ok, data, reason)."""
    text = strip_code_fences(stdout)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return False, None, f"json_decode:{exc.msg}"
    ok, err = schema.validate_flush_output(data)
    if not ok:
        return False, None, f"schema:{err}"
    return True, data, ""


def render_section(header: str, items: list) -> list[str]:
    out = [f"### {header}", ""]
    if not items:
        out.append("- (none)")
    else:
        if header == "Proposed concepts":
            for c in items:
                out.append(f"- {c['slug']}: {c['summary']}")
        else:
            for it in items:
                out.append(f"- {it}")
    out.append("")
    return out


def _redact_transcript_path(path: str) -> str:
    """Replace absolute paths with HOME-relative for posts to Discord etc.

    Even though transcript_path is not a secret, surfacing absolute paths
    over a 3rd-party channel reveals filesystem layout. /Users/<name>/...
    becomes ~/... in posted output.
    """
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home):]
    return path


def build_session_block(
    data: dict,
    session_id: str,
    transcript_path: str,
    transcript_hash: str,
    hook_event: str,
    session_n: int,
    started_at: str,
    ended_at: str,
) -> str:
    lines: list[str] = [
        f"## Session {session_n} — {utc_hhmm()} UTC",
        "",
        "```yaml",
        f"session_id: {session_id}",
        f"transcript_path: {_redact_transcript_path(transcript_path)}",
        f"transcript_sha256: {transcript_hash}",
        f"started_at: {started_at}",
        f"ended_at: {ended_at}",
        f'flush_version: "{FLUSH_VERSION}"',
        f"hook_event: {hook_event}",
        "```",
        "",
    ]
    lines.extend(render_section("Decisions", data["decisions"]))
    lines.extend(render_section("Findings", data["findings"]))
    lines.extend(render_section("Open questions", data["open_questions"]))
    lines.extend(render_section("Proposed concepts", data["proposed_concepts"]))
    return "\n".join(lines).rstrip() + "\n"


def count_existing_sessions(log_file: Path) -> int:
    if not log_file.exists():
        return 0
    text = log_file.read_text(encoding="utf-8")
    return sum(1 for _ in re.finditer(r"^## Session \d+", text, flags=re.MULTILINE))


def append_session(agent: str, block: str, session_n: int) -> Path:
    today = utc_today()
    agent_dir = DAILY_LOGS_DIR / agent
    agent_dir.mkdir(parents=True, exist_ok=True)
    log_file = agent_dir / f"{today}.md"
    now_iso = utc_iso()

    if not log_file.exists():
        frontmatter = (
            "---\n"
            "type: daily-log\n"
            f"agent: {agent}\n"
            f"date: {today}\n"
            f'schema_version: "{schema.SCHEMA_VERSION}"\n'
            f"session_count: {session_n}\n"
            f"last_flushed_at: {now_iso}\n"
            "---\n\n"
        )
        log_file.write_text(frontmatter + block, encoding="utf-8")
        return log_file

    existing = log_file.read_text(encoding="utf-8")
    existing = re.sub(
        r"^session_count: \d+$",
        f"session_count: {session_n}",
        existing,
        count=1,
        flags=re.MULTILINE,
    )
    existing = re.sub(
        r"^last_flushed_at: .*$",
        f"last_flushed_at: {now_iso}",
        existing,
        count=1,
        flags=re.MULTILINE,
    )
    log_file.write_text(existing.rstrip() + "\n\n---\n\n" + block, encoding="utf-8")
    return log_file


def write_failed(agent: str, session_id: str, raw_output: str, reason: str) -> None:
    failed_dir = DAILY_LOGS_DIR / agent / "_failed"
    failed_dir.mkdir(parents=True, exist_ok=True)
    failed_file = failed_dir / f"{session_id}.txt"
    failed_file.write_text(
        f"# Flush failed: {reason}\n# {utc_iso()}\n\n{raw_output}\n",
        encoding="utf-8",
    )


def _tail(transcript: str, limit: int | None = None) -> tuple[str, bool]:
    """(the transcript, or its last `limit` characters from a line start, and
    whether it was cut)."""
    limit = limit or MAX_TRANSCRIPT_CHARS
    if len(transcript) <= limit:
        return transcript, False
    tail = transcript[-limit:]
    tail = tail[tail.find("\n") + 1:] if "\n" in tail else tail
    return (f"[The first {len(transcript) - len(tail):,} characters of this part were left out "
            f"to fit; the rest follows.]\n{tail}"), True


def main() -> int:
    """Never let an unexpected error vanish. session_end.py runs this detached
    with output discarded, so an exception used to leave no trace at all: no
    queue line, no telemetry, and a canary that kept reading "ok"."""
    args = _parse_args()
    try:
        return _run(args)
    except Exception as exc:
        if _CLAIM is not None:
            delta.release(*_CLAIM)
        reason = f"failed:crash_{type(exc).__name__}"
        try:
            write_queue(args.agent, args.session_id, f"{reason}: {exc}"[:200])
        except Exception:
            pass
        _telemetry(args.agent, ok=False, detail=f"{reason}: {exc}"[:200])
        return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Flush a session transcript to a daily log")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--transcript", required=True)
    parser.add_argument("--hook-event", default="SessionEnd")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--no-discord",
        action="store_true",
        help="Skip the Discord outbound push (per-invocation override of the keychain webhook).",
    )
    return parser.parse_args()


def _earlier_questions(agent: str, session_id: str) -> list[str] | None:
    """Questions still open on this session's cards, or None when the queue
    cannot be read (then nothing may be cleared)."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from scripts.review_queue import questions
        return questions.still_open(agent, session_id)
    except Exception:
        return None


def _run(args: argparse.Namespace) -> int:
    global _CLAIM
    transcript_path = Path(args.transcript)
    if not transcript_path.exists():
        write_queue(args.agent, args.session_id, "failed:transcript_missing")
        return 0
    if not PROMPT_TEMPLATE.exists():
        write_queue(args.agent, args.session_id, "failed:prompt_template_missing")
        return 0

    started_at = utc_iso()

    try:
        data = transcript_path.read_bytes()
        transcript_hash = transcript_sha256(transcript_path)
    except OSError as exc:
        write_queue(args.agent, args.session_id, f"failed:read_transcript_{type(exc).__name__}")
        return 0

    delta.prune()
    start, end = delta.claim(args.session_id, delta.complete_lines(data))
    _CLAIM = (args.session_id, start, end)
    earlier_text, new_text = delta.split(data, start, end)
    new_turns = delta.condense(new_text)
    if not new_turns:
        # Only bookkeeping since the last flush (a resume that said nothing,
        # a PreCompact right after a SessionEnd). Nothing to summarize.
        write_queue(args.agent, args.session_id, "skipped:no_new_turns")
        _telemetry(args.agent, ok=True, chars=0, detail="skipped:no_new_turns")
        return 0
    earlier_turns = delta.condense(earlier_text) if start else []
    earlier_questions = _earlier_questions(args.agent, args.session_id) if start else []
    new_part, truncated = _tail("\n\n".join(new_turns))
    transcript_text = delta.render(new_part, earlier_turns, earlier_questions)
    # Earlier questions may be cleared only when the model saw them all.
    complete = not truncated and earlier_questions is not None
    template = PROMPT_TEMPLATE.read_text(encoding="utf-8")
    prompt = build_prompt(template, args.agent, args.session_id, args.hook_event, transcript_text)

    # A second call only when the first never reached a model or the API was
    # briefly down (claude_env.transient). Until 2026-10-20 any failure,
    # a reply that was not valid JSON included, bought a second full-price
    # call. A failed flush hands its part back (transcript_delta.release), so
    # the session's next flush covers it anyway.
    parsed: dict | None = None
    last_raw = ""
    last_err = ""
    for attempt in range(2):
        ok, stdout, err = call_claude(prompt, args.model, args.timeout, agent=args.agent)
        if not ok:
            last_err = err or "subprocess_failure"
            last_raw = stdout
            if attempt == 0 and claude_env.transient(last_err):
                continue
            break
        parse_ok, data, parse_err = parse_response(stdout)
        if parse_ok:
            parsed = data
        else:
            last_err = parse_err
            last_raw = stdout
        break

    if parsed is None:
        delta.release(*_CLAIM)
        _CLAIM = None
        write_failed(args.agent, args.session_id, last_raw, last_err)
        prefix = last_err.split(":", 1)[0] if last_err else "unknown"
        write_queue(args.agent, args.session_id, f"failed:{prefix}")
        # The canary prints this detail, so carry the head of the real error
        # rather than just the exit code; the full output is in _failed/.
        _telemetry(args.agent, ok=False, detail=f"failed:{last_err[:160]}")
        return 0

    # A summary exists: from here a crash must not hand the bytes back, or
    # the next flush would record this part a second time.
    _CLAIM = None

    if schema.is_empty_session(parsed):
        write_queue(args.agent, args.session_id, "skipped:empty")
        # An empty session is a legitimate outcome (gate votes, one-line
        # sessions), not a failure of the write path, so it counts as ok.
        _telemetry(args.agent, ok=True, chars=0, detail="skipped:empty")
        return 0

    ended_at = utc_iso()
    today = utc_today()
    log_file = DAILY_LOGS_DIR / args.agent / f"{today}.md"
    session_n = count_existing_sessions(log_file) + 1

    block = build_session_block(
        data=parsed,
        session_id=args.session_id,
        transcript_path=str(transcript_path),
        transcript_hash=transcript_hash,
        hook_event=args.hook_event,
        session_n=session_n,
        started_at=started_at,
        ended_at=ended_at,
    )
    append_session(args.agent, block, session_n)
    write_queue(args.agent, args.session_id, "flushed")
    _telemetry(args.agent, ok=True, chars=len(block), detail=f"session_n={session_n}")
    _progress_append(args.agent, parsed, args.session_id, args.hook_event)
    queued, why = _queue_questions(args.agent, parsed, args.session_id, complete=complete)
    if queued or why not in ("queued", "unattributed"):
        write_queue(args.agent, args.session_id, f"questions:{queued} {why}"[:120])

    if not args.no_discord:
        header = f"**Flush** | agent: `{args.agent}` | {ended_at}"
        suffix = f"\n\n_Truncated. See `daily-logs/{args.agent}/{utc_today()}.md` for full block._"
        message = discord_post.truncate_for_discord(f"{header}\n\n{block}", suffix=suffix)
        discord_post.send(message)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
