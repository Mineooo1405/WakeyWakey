"""Per-job journal: what happened, what the woken turn decided, what comes next.

One markdown file per job under ``<WAKEY_HOME>/journal/`` and one line per wake in
``INDEX.md``.  The woken turn writes entries through the MCP tool ``wakey_note``;
the plugin writes an ``auto`` entry when a turn ends without a note, so a job
never loses its wake record.  A real note for the same wake replaces the auto
entry instead of duplicating it.

A wake with no job of its own (``queue_empty`` carries the daemon id) writes into
``_project-<project>.md`` instead: a queue-empty wake is a fact about the project,
not about a container.

``wakey_note`` accepts a job of the wake's batch, a job from the stream event log
(``<WAKEY_HOME>/events.jsonl`` names remote jobs in ``job_name``), or a job wakey
already knows by directory or journal file.  Anything else is refused, so a typo
still fails loudly.

Nothing here deletes: a file that grows past its cap moves aside
(``<job>.2.md`` ... ``<job>.3.md``, three generations kept), and every text is
redacted before it is written.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from wakey import state
from wakey.redact import redact
from wakey.util import read_json, write_json

SAFE_JOB_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]")
MAX_NOTE = 4000
MAX_AUTO = 2000
JOB_CAP = 256 * 1024
INDEX_CAP = 1024 * 1024
KEEP = 3
HEADER_RE = re.compile(
    r"^## (?P<iso>\S+) seq=(?P<seq>[^ ]*) rule=(?P<rule>[^ ]*) label=(?P<label>[^ ]*)"
    r" kind=(?P<kind>\S+)\s*$")
NOTE_KINDS = ("note", "note-steer", "note-copy")
AUTO_KINDS = ("auto", "auto-steer")
NONE_KIND = "none"
PROJECT_PREFIX = "_project-"
EVENT_TAIL = 4000


class JournalError(Exception):
    """A journal entry that must not be written (bad job name, no text)."""


def _iso(when: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when if when else time.time()))


def safe_job(job: str) -> str:
    """A job name usable as a file name: ``[A-Za-z0-9._-]``, no ``..``."""
    text = str(job or "").strip()
    if not text or ".." in text or not SAFE_JOB_RE.match(text):
        raise JournalError(
            f"invalid job name {job!r}: use [A-Za-z0-9._-] only, at most 128 characters, no '..'")
    return text


def _safe_file_part(value: str) -> str:
    return UNSAFE_CHARS_RE.sub("_", str(value or ""))[:128] or "unknown"


def directory() -> Path:
    return state.home() / "journal"


def job_path(job: str) -> Path:
    return directory() / f"{safe_job(job)}.md"


def index_path() -> Path:
    return directory() / "INDEX.md"


def pending_path(session_id: str) -> Path:
    return directory() / "pending" / f"{_safe_file_part(session_id)}.json"


# -- storage ---------------------------------------------------------------

def _rotate(path: Path, cap: int) -> None:
    """Move ``path`` aside when it is at least ``cap`` bytes; keep KEEP generations."""
    try:
        if not path.is_file() or path.stat().st_size < cap:
            return
    except OSError:
        return
    base = path.with_suffix("")
    for number in range(KEEP - 1, 0, -1):
        source = base.with_name(f"{base.name}.{number}.md")
        if source.is_file():
            os.replace(source, base.with_name(f"{base.name}.{number + 1}.md"))
    os.replace(path, base.with_name(f"{base.name}.2.md"))


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _append(path: Path, text: str, cap: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate(path, cap)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _blocks(text: str) -> list[str]:
    parts = re.split(r"(?m)^(?=## )", text)
    return [part for part in parts if part.strip()]


def _header(block: str) -> dict[str, str] | None:
    first = block.splitlines()[0] if block else ""
    match = HEADER_RE.match(first)
    return match.groupdict() if match else None


def _entry(iso: str, seq: Any, rule: str, label: str, kind: str, text: str) -> str:
    header = (f"## {iso} seq={seq} rule={_safe_file_part(rule) or '-'} "
              f"label={_safe_file_part(label) or '-'} kind={_safe_file_part(kind)}")
    body = text.strip() or "-"
    return f"{header}\n{body}\n\n"


def _clean(text: str, kind: str) -> str:
    limit = MAX_NOTE if kind.startswith("note") else MAX_AUTO
    return _cut_at_boundary(redact(str(text or "").strip()), limit)


def _cut_at_boundary(text: str, limit: int) -> str:
    """Cut at a paragraph, line, sentence or word boundary; never mid-word."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in ("\n\n", "\n", ". ", " "):
        position = head.rfind(sep)
        if position >= limit // 2:
            return head[:position].rstrip() + " …"
    return head.rstrip() + " …"


def _is_kind(entry: dict[str, str] | None, kinds: Iterable[str]) -> bool:
    return bool(entry) and str(entry.get("kind") or "").split("-")[0] in kinds


def has_note(job: str, seqs: Iterable[int]) -> bool:
    wanted = {str(int(seq)) for seq in seqs}
    for block in _blocks(_read(job_path(job))):
        entry = _header(block)
        if _is_kind(entry, ("note",)) and str(entry.get("seq")) in wanted:
            return True
    return False


def notes_for(job: str, seqs: Iterable[int]) -> list[str]:
    """Text of the real notes already written for these wake seqs."""
    wanted = {str(int(seq)) for seq in seqs}
    found = []
    for block in _blocks(_read(job_path(job))):
        entry = _header(block)
        if str(entry.get("kind") or "").split("-")[0] != "note":
            continue
        if str(entry.get("seq")) not in wanted:
            continue
        body = "\n".join(block.splitlines()[1:]).strip()
        if body and body != "-":
            found.append(body)
    return found


def append(job: str, *, seq: int, rule: str = "", label: str = "", kind: str = "note",
           text: str = "", when: float | None = None, session: str = "") -> dict[str, Any]:
    """Write one entry; a note replaces an auto/none entry for the same seq."""
    safe_job(job)
    entry_kind = kind if kind in ("note", "note-steer", "note-copy", "auto", "auto-steer",
                                  "none") else "note"
    body = _clean(text, entry_kind)
    path = job_path(job)
    iso = _iso(when)
    block = _entry(iso, int(seq), rule, label, entry_kind, body)
    replaced = False
    if entry_kind.startswith("note"):
        kept = []
        for candidate in _blocks(_read(path)):
            header = _header(candidate)
            same = header and str(header.get("seq")) == str(int(seq))
            if same and (header.get("kind") or "") in ("auto", "auto-steer", "none"):
                replaced = True
                kept.append(block)  # the real note takes the auto entry's place
                continue
            kept.append(candidate)
        if replaced:
            _rotate(path, JOB_CAP)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(part if part.endswith("\n\n") else part.rstrip("\n") + "\n\n"
                                    for part in kept), encoding="utf-8")
        else:
            _append(path, block, JOB_CAP)
    else:
        _append(path, block, JOB_CAP)
    if not replaced:
        _append_index(iso, job, seq, rule, label, entry_kind, session)
    return {"job": job, "seq": int(seq), "kind": entry_kind, "path": str(path),
            "replaced": replaced, "text": body}


def _append_index(iso: str, job: str, seq: Any, rule: str, label: str, kind: str,
                  session: str) -> None:
    line = (f"{iso} seq={seq} {job} rule={_safe_file_part(rule) or '-'} "
            f"label={_safe_file_part(label) or '-'} kind={kind}")
    if session:
        line += f" session={_safe_file_part(session)}"
    _append(index_path(), line + "\n", INDEX_CAP)


# -- the woken turn --------------------------------------------------------

def pending_jobs(session_id: str) -> dict[str, dict[str, Any]]:
    raw = read_json(pending_path(session_id), {}) or {}
    jobs = raw.get("jobs") if isinstance(raw, dict) else None
    return jobs if isinstance(jobs, dict) else {}


def find_pending(job: str) -> dict[str, Any]:
    """The newest pending batch that covers ``job``, whatever session wrote it.

    The MCP server is one Host-level process, so it has no session id of its own;
    the plugin records the batch per session, and this lookup finds the wake that
    carried the job.
    """
    best: dict[str, Any] = {}
    try:
        files = sorted(pending_path("_").parent.glob("*.json"),
                       key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        return {}
    for path in files:
        raw = read_json(path, {}) or {}
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(jobs, dict) or job not in jobs:
            continue
        entry = dict(jobs[job]) if isinstance(jobs[job], dict) else {}
        entry.setdefault("session", raw.get("session") or path.stem)
        entry.setdefault("steered", bool(raw.get("steered")))
        return entry
    return best


def _stream_rows(limit: int = EVENT_TAIL) -> list[dict[str, Any]]:
    """The newest lines of the stream event log, newest last; a broken line is skipped."""
    try:
        text = state.stream_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines()[-limit:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def event_job(job: str) -> dict[str, Any]:
    """The newest stream event that names ``job``, by job id or container job name.

    Remote containers have no laptop job directory, so their only trace on this
    machine is the event the stream delivered; that trace is enough to write a note.
    ``jobless`` marks a project-level event (``queue_empty`` names only the daemon).
    """
    for row in reversed(_stream_rows()):
        names = {str(row.get("job") or ""), str(row.get("job_name") or "")}
        if job not in names:
            continue
        containers = row.get("containers")
        job_name = str(row.get("job_name") or "")
        return {
            "seq": int(row.get("seq") or 0),
            "rule": str(row.get("rule") or ""),
            "label": str(row.get("label") or row.get("type") or ""),
            "project": str(row.get("project") or ""),
            "jobless": not job_name and not containers,
        }
    return {}


def rule_alias_job(alias: str, *, session: str = "") -> str:
    """The job a job-less wake names by its rule (``queue_empty``, ``held``).

    ``wakey_note`` takes the job from the wake line.  A job-less event has no
    job name, so a caller that passes the rule name instead (``queue_empty``)
    used to be refused.  Resolve that alias to the daemon id that carried the
    event, first from this session's pending batch, then from the event log.
    """
    name = str(alias or "").strip()
    if not name:
        return ""
    def is_jobless_event_job(job: str, meta: dict[str, Any]) -> bool:
        if meta.get("jobless"):
            return True
        return "jobless" not in meta and is_jobless_rule(str(meta.get("rule") or ""))

    def is_jobless_rule(rule: str) -> bool:
        return rule in ("queue_empty", "held")

    for job, meta in pending_jobs(session).items():
        if not isinstance(meta, dict) or not is_jobless_event_job(str(job), meta):
            continue
        if name in (str(meta.get("rule") or ""), str(meta.get("label") or "")):
            return str(job)
    for row in reversed(_stream_rows()):
        if row.get("job_name") or row.get("containers"):
            continue
        names = (str(row.get("rule") or ""), str(row.get("label") or ""),
                 str(row.get("type") or ""))
        if name in names:
            job = str(row.get("job") or "")
            if job:
                return job
    return ""


def project_entry(project: str) -> str:
    """The journal file name for a project-level event (``_project-<name>``)."""
    return f"{PROJECT_PREFIX}{_safe_file_part(project)}"


def write_pending(session_id: str, jobs: dict[str, Any], *, steered: bool = False,
                  when: float | None = None) -> Path:
    path = pending_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"session": session_id, "at": when if when else time.time(),
                      "steered": bool(steered), "jobs": jobs})
    return path


def known_jobs(extra: Iterable[str] = ()) -> list[str]:
    names = set()
    try:
        names.update(path.name for path in state.jobs_dir().iterdir() if path.is_dir())
    except OSError:
        pass
    try:
        names.update(path.stem for path in directory().glob("*.md") if path.stem != "INDEX")
    except OSError:
        pass
    names.update(str(name) for name in extra if str(name or "").strip())
    return sorted(names)


def note(job: str, text: str, *, session: str = "", seq: int | None = None,
         when: float | None = None, extra_known: Iterable[str] = ()) -> dict[str, Any]:
    """A note from the woken turn: this wake's job, a stream job, or a known job.

    ``extra_known`` lets a caller vouch for a job the local state cannot see: a
    project row on the lab (``pn_k4_s1``) has no wake of its own and no local job
    dir, but it is a job of this project, so its note must be accepted.
    """
    safe_job(job)
    if not str(text or "").strip():
        raise JournalError("text is required: result, decision, next step")
    pending = pending_jobs(session)
    if job not in pending:
        found = find_pending(job)
        if found:
            pending = dict(pending)
            pending[job] = found
    # The event is read even when the job sits in the pending batch: a job-less
    # event (queue_empty names only the daemon) writes the project entry, and the
    # pending batch alone cannot tell us that.
    event = event_job(job) or {}
    known = known_jobs(extra_known)
    if job not in pending and not event and job not in known:
        resolved = rule_alias_job(job, session=session)
        if resolved and resolved != job:
            return note(resolved, text, session=session, seq=seq, when=when,
                        extra_known=extra_known)
        valid = sorted(set(pending) | set(known))[:20]
        raise JournalError(
            f"job {job!r} is not in this wake's batch, not in the event log, "
            f"and wakey does not know it; "
            f"valid jobs: {', '.join(valid) or 'none'}")
    meta = dict(pending.get(job) or {})
    if not meta and event:
        meta = {"seq": event.get("seq"), "rule": event.get("rule"),
                "label": event.get("label")}
    target = job
    jobless = bool(event.get("jobless")) or bool(meta.get("jobless"))
    project = str(meta.get("project") or event.get("project") or "")
    if jobless and project:
        target = project_entry(project)
    chosen = seq if seq is not None else meta.get("seq")
    if chosen is None:
        chosen = _last_seq(target)
    rule = str(meta.get("rule") or "")
    label = str(meta.get("label") or "")
    steered = bool(meta.get("steered"))
    return append(target, seq=int(chosen or 0), rule=rule, label=label,
                  kind="note-steer" if steered else "note", text=text,
                  when=when, session=session)


def auto(job: str, seq: int, text: str, *, rule: str = "", label: str = "",
         steered: bool = False, when: float | None = None, session: str = "") -> dict[str, Any]:
    """The fallback entry written by the plugin when a turn ends without a note."""
    kind = "auto-steer" if steered else "auto"
    body = text if str(text or "").strip() else "no reply (turn interrupted or no assistant message)"
    if not str(text or "").strip():
        kind = NONE_KIND
    return append(job, seq=seq, rule=rule, label=label, kind=kind, text=body,
                  when=when, session=session)


def _last_seq(job: str) -> int:
    best = 0
    for block in _blocks(_read(job_path(job))):
        entry = _header(block)
        try:
            best = max(best, int(str(entry.get("seq") or 0)))
        except (TypeError, ValueError):
            continue
    return best


# -- reading ---------------------------------------------------------------

def entries(job: str) -> list[dict[str, Any]]:
    rows = []
    for block in _blocks(_read(job_path(job))):
        header = _header(block)
        if not header:
            continue
        body = "\n".join(block.splitlines()[1:]).strip()
        rows.append({**header, "text": body})
    return rows


def index_lines(tail: int = 20) -> list[str]:
    lines = [line for line in _read(index_path()).splitlines() if line.strip()]
    return lines[-tail:] if tail else lines


def render(job: str, tail: int = 20) -> str:
    rows = entries(job)
    if not rows:
        return f"journal: no entries for {job} ({job_path(job)})"
    lines = [f"journal: {job}  {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}  {job_path(job)}"]
    for row in rows[-tail:] if tail else rows:
        lines.append("")
        lines.append(f"## {row['iso']} seq={row['seq']} rule={row['rule']} "
                     f"label={row['label']} kind={row['kind']}")
        lines.append(row["text"])
    return "\n".join(lines)


def render_index(tail: int = 20) -> str:
    lines = index_lines(tail)
    if not lines:
        return f"journal: the index is empty ({index_path()})"
    return f"journal index (last {len(lines)} of {len(index_lines(0))}):\n" + "\n".join(lines)
