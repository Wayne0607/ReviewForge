"""The product ledger: Pi owns transcripts; this store owns evidence and decisions."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

from reviewforge.core.candidate_evidence import (
    Citation,
    SourceExcerpt,
    claim_digest,
    decision_for,
    digest,
    resolve_citation,
)
from reviewforge.pi_host.catalog import tools_for, validate_tool
from reviewforge.pi_host.dependencies import DependencySources
from reviewforge.pi_host.evidence import Finding, check_approval, packet_for
from reviewforge.pi_host.investigation import MODES, PERSPECTIVES, Investigation
from reviewforge.pi_host.probes import ProbeRunner
from reviewforge.pi_host.snapshot import GitSnapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT NOT NULL,
 terminal INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, role TEXT NOT NULL, candidate TEXT NOT NULL,
 file TEXT NOT NULL DEFAULT '', terminal INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exposure (session TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(session,source));
CREATE TABLE IF NOT EXISTS questions (id TEXT PRIMARY KEY, question TEXT NOT NULL, next_evidence TEXT NOT NULL,
 resolution TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, session TEXT NOT NULL, reserved INTEGER NOT NULL,
 actual INTEGER, context TEXT NOT NULL, response TEXT, raw_usage TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS tools (session TEXT NOT NULL, call_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 receipt TEXT NOT NULL, PRIMARY KEY(session,call_id));
CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS work (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS focus (session TEXT PRIMARY KEY, question TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS question_actions (question TEXT NOT NULL, session TEXT NOT NULL, call_id TEXT NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(session,call_id));
CREATE TABLE IF NOT EXISTS revisions (candidate TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS revision_history (candidate TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(candidate,revision));
CREATE TABLE IF NOT EXISTS epochs (session TEXT PRIMARY KEY, epoch INTEGER NOT NULL, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS request_epochs (request TEXT PRIMARY KEY, epoch INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS epoch_exposure (session TEXT NOT NULL, epoch INTEGER NOT NULL, source TEXT NOT NULL,
 PRIMARY KEY(session,epoch,source));
"""


class PiStore:
    def __init__(self, directory: str, snapshot: GitSnapshot, policy: dict) -> None:
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.snapshot, self.policy = snapshot, policy
        mode = policy.get("investigation_mode", "single")
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("invalid Pi investigation mode")
        self.strategy = "pi-review-2" if mode == "single" else "pi-review-3.1"
        self.manifest = snapshot.manifest()
        self.active_requests: set[str] = set()
        self.db = sqlite3.connect(self.directory / "review.sqlite", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        binding = {
            "strategy": self.strategy,
            "snapshot": self.manifest,
            "policy": policy,
        }
        value = json.dumps(binding, sort_keys=True, ensure_ascii=False)
        exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run'").fetchone()
        previous = self.db.execute("SELECT binding FROM run WHERE id=1").fetchone() if exists else None
        if previous and previous[0] != value:
            self.db.close()
            raise ValueError("snapshot/model/limits/runtime strategy changed; choose a new state directory")
        self.db.executescript("PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;" + SCHEMA)
        if not previous:
            self.db.execute("INSERT INTO run(id,binding) VALUES (1,?)", (value,))
        self.investigation = None if mode == "single" else Investigation(self.db, snapshot, policy)
        self.dependencies = DependencySources(self.directory, snapshot)
        self.probes = ProbeRunner(self.directory, snapshot, policy.get("probe_images", {}))

    def close(self) -> None:
        self.db.close()

    def usage(self) -> dict:
        row = self.db.execute(
            "SELECT count(*),coalesce(sum(coalesce(actual,reserved)),0),coalesce(sum(actual),0),"
            "coalesce(sum(response IS NULL),0),coalesce(sum(actual IS NULL),0) FROM requests"
        ).fetchone()
        return dict(
            zip(
                [
                    "requests",
                    "charged_tokens",
                    "known_tokens",
                    "uncertain_requests",
                    "unknown_usage",
                ],
                row,
                strict=True,
            )
        )

    def session(self, identity: str) -> dict:
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (identity,)).fetchone()
        if not row:
            raise ValueError("unknown session")
        return dict(row)

    def open_session(self, identity: str, role: str, candidate: str = "") -> dict:
        if role not in {"discovery", "verification"} or (role == "verification") != bool(candidate):
            raise ValueError("session needs discovery role or one exact verification candidate")
        if role == "discovery":
            expected = PERSPECTIVES if self.investigation else ("discovery",)
            if identity not in expected:
                raise ValueError("unassigned discovery session")
        elif identity != self.verification_identity(candidate):
            raise ValueError("session identity must match its immutable candidate")
        if candidate:
            self.finding(candidate)
        if not self.db.execute("SELECT 1 FROM sessions WHERE id=?", (identity,)).fetchone():
            self.db.execute(
                "INSERT INTO sessions(id,role,candidate) VALUES (?,?,?)",
                (identity, role, candidate),
            )
        session = self.session(identity)
        if (session["role"], session["candidate"]) != (role, candidate):
            raise ValueError("session role changed")
        if role == "discovery" and self.investigation:
            initial = {
                "snapshot": self.manifest["snapshot"],
                "change_scope": self.manifest["change_scope"],
                "perspective": PERSPECTIVES[identity],
                "investigations": self.investigation.view(identity),
            }
        elif role == "discovery":
            initial = {
                "manifest": self.manifest,
                "task": "Review the entire fixed change set for introduced defects.",
                "work": self.work_view(identity),
            }
        else:
            finding = self.finding(candidate)
            initial = {
                "claim": {
                    k: v for k, v in finding.to_dict().items() if k not in {"evidence", "assessment", "verify_reason"}
                },
                "evidence": finding.evidence,
                "task": "Independently test this exact claim and seek counterevidence.",
                "revision": self.revision(candidate),
                "approval": self.approval_reference(candidate),
            }
        initial["capabilities"] = {
            "dependency_ecosystems": ["pypi", "npm", "rubygems", "go"],
            "probe_languages": list(self.probes.images),
            "working_context_target": self.policy.get("context_target_tokens", 96000),
        }
        return {
            **session,
            "initial": initial,
            "strategy": self.strategy,
            "tools": tools_for(role, bool(self.investigation)),
            "usage": self.usage(),
            **self.session_phase(identity, role),
        }

    def session_phase(self, identity, role):
        if not self.investigation or role != "discovery":
            return {}
        phase = self.investigation.phase(identity)
        result = {"phase": phase}
        if phase == "closure" and not self.session(identity)["terminal"]:
            checkpoint = self.investigation.initial_result(identity)
            result["closure"] = {
                "investigations": self.investigation.view(identity),
                "initial_summary": checkpoint["summary"][:600],
                "initial_gaps": [gap[:300] for gap in checkpoint["gaps"][:4]],
                "feedback_work_ids": sorted({row["work_id"] for row in self.feedback(identity)})[:12],
            }
        return result

    def set_session_file(self, identity: str, file: str) -> None:
        # File paths are generated by the host, never by repository/model text.
        actual = Path(file).resolve()
        expected_root = self.directory / "sessions"
        if not actual.is_relative_to(expected_root):
            raise ValueError("Pi transcript must stay inside this run's session directory")
        row = self.session(identity)
        if row["file"] and row["file"] != str(actual):
            raise ValueError("existing session file cannot be replaced")
        self.db.execute("UPDATE sessions SET file=? WHERE id=?", (str(actual), identity))

    def finding(self, identity: str) -> Finding:
        row = self.db.execute("SELECT data FROM candidates WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("unknown candidate")
        return Finding(**json.loads(row[0]))

    def _store_finding(self, finding: Finding) -> None:
        self.db.execute(
            "INSERT INTO candidates(id,data) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (finding.id, json.dumps(finding.to_dict(), ensure_ascii=False)),
        )

    def revision(self, identity):
        row = self.db.execute("SELECT revision FROM revisions WHERE candidate=?", (identity,)).fetchone()
        return row[0] if row else 1

    def verification_identity(self, identity):
        revision = self.revision(identity)
        return "verify-" + identity + (f"-r{revision}" if revision > 1 else "")

    def approval_reference(self, identity):
        return {"revision": self.revision(identity), "claim_sha256": claim_digest(self.finding(identity))}

    def artifact_metadata(self, sources):
        return {
            ref: json.loads(row[0])
            for ref in sources
            if (row := self.db.execute("SELECT data FROM artifacts WHERE id=?", (ref,)).fetchone())
        }

    def _question_key(self, session, key):
        return f"{session}/{key}" if self.investigation else key

    def _questions(self, session):
        rows = self.db.execute("SELECT * FROM questions ORDER BY resolution<>'',rowid")
        prefix = self._question_key(session, "")
        return [dict(row) for row in rows if row["id"].startswith(prefix)]

    def _show_question(self, session, value):
        return {**value, "id": value["id"].removeprefix(self._question_key(session, ""))}

    def _source_scope(self, identity):
        own = self.investigation.accessible_sources(identity)
        current = self.session(identity)
        if current["role"] == "verification":
            own.update(self.finding(current["candidate"]).evidence["sources"])
        return own

    def work_view(self, session="discovery", offset=0, question_key="", view="questions", item=""):
        current = self.db.execute("SELECT role FROM sessions WHERE id=?", (session,)).fetchone()
        independent = bool(current and current[0] == "verification")
        if view in {"investigations", "exchange", "feedback"}:
            if not self.investigation or session not in PERSPECTIVES:
                raise ValueError("investigation work is available only to its discovery perspective")
            if view == "investigations":
                return self.investigation.view(session, offset, item)
            if view == "exchange":
                return self.investigation.exchange(session, item, offset)
            if item not in self.investigation.items:
                raise ValueError("feedback needs one fixed work_id")
            rows = self.feedback(session, item) if self.investigation.phase(session) == "closure" else []
            page = rows[offset : offset + 4]
            self.investigation.register_sources(session, (ref for row in page for ref in row["source_ids"]))
            return {
                "feedback": page,
                "next_offset": offset + 4 if offset + 4 < len(rows) else None,
                "navigation_only": True,
            }
        if view == "approval":
            if not independent:
                raise ValueError("approval reference is only available to the bound independent verifier")
            candidate = self.session(session)["candidate"]
            if session != self.verification_identity(candidate):
                raise ValueError("verifier belongs to a superseded candidate revision")
            finding = self.finding(candidate)
            return {
                "candidate_id": candidate,
                "approval": self.approval_reference(candidate),
                "message": finding.message,
                "suggestion": finding.suggestion,
                "severity": finding.severity,
                "navigation_only": True,
            }
        if independent and view == "questions":
            return {
                "note": "Independent verification has no access to discovery notes; "
                "its own actions/sources views are available",
                "usage": self.usage(),
            }
        if view == "sources":
            epoch = self.db.execute("SELECT epoch FROM epochs WHERE session=?", (session,)).fetchone()
            delivered = {
                row[0]
                for row in self.db.execute(
                    "SELECT source FROM epoch_exposure WHERE session=? AND epoch=?",
                    (session, epoch[0] if epoch else 0),
                )
            }
            rows = list(self.db.execute("SELECT id,data FROM sources ORDER BY rowid"))
            if self.investigation:
                own = self._source_scope(session)
                rows = [row for row in rows if row[0] in own]
            elif independent:
                own = set(delivered)
                candidate = self.session(session)["candidate"]
                own.update(self.finding(candidate).evidence["sources"])
                for (receipt,) in self.db.execute("SELECT receipt FROM tools WHERE session=?", (session,)):
                    own.update(json.loads(receipt).get("sources", {}))
                rows = [row for row in rows if row[0] in own]
            count = len(rows)
            originals = []
            for ref, raw in rows[offset : offset + 20]:
                source = json.loads(raw)
                originals.append(
                    {
                        "source_id": ref,
                        **{key: source[key] for key in ("repo", "sha", "side", "path", "start", "end")},
                        "delivered_in_current_epoch": ref in delivered,
                    }
                )
            return {
                "originals": originals,
                "total_sources": count,
                "next_offset": offset + 20 if offset + 20 < count else None,
                "navigation_only": True,
            }
        if view == "actions":
            count = self.db.execute("SELECT count(*) FROM question_actions WHERE session=?", (session,)).fetchone()[0]
            actions = [
                {"question_key": row[0].removeprefix(self._question_key(session, "")), **json.loads(row[1])}
                for row in self.db.execute(
                    "SELECT question,data FROM question_actions WHERE session=? ORDER BY rowid LIMIT 8 OFFSET ?",
                    (session, offset),
                )
            ]
            return {
                "actions": actions,
                "total_actions": count,
                "next_offset": offset + 8 if offset + 8 < count else None,
                "navigation_only": True,
            }
        if question_key:
            question_key = self._question_key(session, question_key)
            question = self.db.execute("SELECT * FROM questions WHERE id=?", (question_key,)).fetchone()
            if not question:
                raise ValueError("unknown question")
            count = self.db.execute(
                "SELECT count(*) FROM question_actions WHERE question=?",
                (question_key,),
            ).fetchone()[0]
            actions = [
                json.loads(row[0])
                for row in self.db.execute(
                    "SELECT data FROM question_actions WHERE question=? ORDER BY rowid LIMIT 8 OFFSET ?",
                    (question_key, offset),
                )
            ]
            originals = {}
            for action in actions:
                for ref in action["source_ids"]:
                    source = json.loads(self.db.execute("SELECT data FROM sources WHERE id=?", (ref,)).fetchone()[0])
                    originals[ref] = {k: source[k] for k in ("repo", "sha", "side", "path", "start", "end")}
            return {
                "question": self._show_question(session, dict(question)),
                "actions": actions,
                "original_navigation": originals,
                "total_actions": count,
                "next_offset": offset + 8 if offset + 8 < count else None,
                "navigation_only": True,
            }
        questions = self._questions(session)
        active = self.db.execute("SELECT question FROM focus WHERE session=?", (session,)).fetchone()
        rows = []
        for question in questions[offset : offset + 8]:
            detail = self.db.execute("SELECT data FROM work WHERE id=?", (question["id"],)).fetchone()
            actions = [
                json.loads(row[0])
                for row in self.db.execute(
                    "SELECT data FROM question_actions WHERE question=? ORDER BY rowid DESC LIMIT 3",
                    (question["id"],),
                )
            ]
            count = self.db.execute(
                "SELECT count(*) FROM question_actions WHERE question=?",
                (question["id"],),
            ).fetchone()[0]
            rows.append(
                {
                    **self._show_question(session, question),
                    **(json.loads(detail[0]) if detail else {}),
                    "action_count": count,
                    "recent_actions": actions,
                }
            )
        if self.investigation:
            findings = [
                Finding(**json.loads(row[0]))
                for row in self.db.execute(
                    "SELECT c.data FROM candidates c JOIN investigation_candidates i ON c.id=i.candidate "
                    "WHERE i.session=? ORDER BY c.rowid",
                    (session,),
                )
            ]
        else:
            findings = [
                Finding(**json.loads(row[0])) for row in self.db.execute("SELECT data FROM candidates ORDER BY rowid")
            ]
        return {
            "source_count": (
                len(self._source_scope(session))
                if self.investigation
                else self.db.execute("SELECT count(*) FROM sources").fetchone()[0]
            ),
            "recent_actions": [
                json.loads(row[0])
                for row in self.db.execute(
                    "SELECT data FROM question_actions WHERE session=? ORDER BY rowid DESC LIMIT 3",
                    (session,),
                )
            ],
            "navigation_hint": "read_work(view=actions|sources) recovers every prior query/original, "
            "including unfocused and failed work; navigation does not grant evidence exposure.",
            "active_question": active[0].removeprefix(self._question_key(session, "")) if active else "",
            "questions": rows,
            "total_questions": len(questions),
            "next_offset": offset + 8 if offset + 8 < len(questions) else None,
            "unresolved_questions": sum(not q["resolution"] for q in questions),
            "candidates": [
                {
                    "id": f.id,
                    "revision": self.revision(f.id),
                    "status": f.status,
                    "outcome": f.assessment.get("outcome"),
                    "missing_evidence": f.assessment.get("missing_evidence", []),
                }
                for f in findings[-8:]
            ],
            "omitted_candidates": max(0, len(findings) - 8),
        }

    def feedback(self, session="", item=""):
        result = []
        for row in self.db.execute("SELECT data FROM candidates ORDER BY rowid"):
            finding = Finding(**json.loads(row[0]))
            extra = {}
            if self.investigation:
                owner, work_id = self.investigation.candidate_scope(finding.id)
                if (session and session != owner) or (item and item != work_id):
                    continue
                if session:
                    extra = {"work_id": work_id}
            if finding.assessment:
                verdict = finding.assessment["outcome"]
                if self.investigation:
                    row = self.db.execute(
                        "SELECT result FROM sessions WHERE id=?", (self.verification_identity(finding.id),)
                    ).fetchone()
                    if row:
                        verdict = json.loads(row[0]).get("outcome", verdict)
                value = {
                    **extra,
                    "candidate_id": finding.id,
                    "expected_revision" if self.investigation else "revision": self.revision(finding.id),
                    "outcome": verdict,
                    "reason": finding.assessment["reason"],
                    "missing_evidence": finding.assessment["missing_evidence"],
                    "source_ids": finding.assessment["presented_ids"],
                }
                result.append({"feedback_id": digest(value), **value})
        return result

    def sources_in(self, value) -> set[str]:
        """Recognize exact stored originals in the actual outgoing Pi context."""
        found = set()
        if isinstance(value, str):
            try:
                return self.sources_in(json.loads(value))
            except (ValueError, TypeError, RecursionError):
                return found
        if isinstance(value, dict):
            if value.get("role") in {"compactionSummary", "branchSummary"}:
                return found
            for identity, source in value.items():
                if identity.startswith("source_") and isinstance(source, dict):
                    row = self.db.execute("SELECT data FROM sources WHERE id=?", (identity,)).fetchone()
                    if row and json.loads(row[0]) == source:
                        found.add(identity)
                found.update(self.sources_in(source))
        elif isinstance(value, list):
            for item in value:
                found.update(self.sources_in(item))
        return found

    def delivered_originals(self, session, context):
        if not self.investigation:
            return self.sources_in(context)
        allowed = self._source_scope(session)
        verification = self.session(session)["role"] == "verification"
        found = set()
        for message in context.get("messages", []):
            role = message.get("role")
            if role != "toolResult" and (role != "user" or not verification):
                continue
            if message.get("isError"):
                continue
            parts = message.get("content", [])
            if isinstance(parts, str):
                parts = [{"type": "text", "text": parts}]
            for part in parts:
                if part.get("type") != "text":
                    continue
                try:
                    payload = json.loads(part.get("text", ""))
                except (ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(payload, dict):
                    continue
                if role == "user":
                    payload = payload.get("evidence", {})
                if not isinstance(payload, dict) or not isinstance(payload.get("sources"), dict):
                    continue
                for ref, original in payload["sources"].items():
                    if ref not in allowed:
                        continue
                    row = self.db.execute("SELECT data FROM sources WHERE id=?", (ref,)).fetchone()
                    if row and json.loads(row[0]) == original:
                        found.add(ref)
        return found

    def orphaned_request(self):
        return any(
            row[0] not in self.active_requests
            for row in self.db.execute("SELECT id FROM requests WHERE response IS NULL")
        )

    def abandon_request(self, identity):
        self.active_requests.discard(identity)

    def reserve(self, session: str, context: dict, output_tokens: int, context_epoch: str = "") -> dict:
        current = self.session(session)
        if current["terminal"] or (self.investigation and self.investigation.phase(session) == "checkpoint"):
            raise ValueError("stopped session cannot request another model response")
        if type(output_tokens) is not int or not 256 <= output_tokens <= self.policy["max_output_tokens"]:
            raise ValueError("invalid output reservation")
        identity = digest(
            {
                "session": session,
                "context": context,
                "output_tokens": output_tokens,
                "context_epoch": context_epoch,
            }
        )
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = self.db.execute("SELECT * FROM requests WHERE id=?", (identity,)).fetchone()
            if previous:
                if previous["response"] is None:
                    raise ValueError("prior request has unknown outcome; reservation retained and no automatic reissue")
                self.db.execute("COMMIT")
                return {"id": identity, "response": json.loads(previous["response"])}
            raw = json.dumps(context, ensure_ascii=False)
            # A forecast, calibrated by observed input. Actual overruns remain visible.
            rate = 0.3
            for row in self.db.execute("SELECT length(context),raw_usage FROM requests WHERE actual IS NOT NULL"):
                usage = json.loads(row["raw_usage"])
                if usage.get("prompt_tokens"):
                    rate = max(rate, usage["prompt_tokens"] / max(1, row[0]))
            reservation = math.ceil(len(raw) * rate) + 512 + output_tokens
            used = self.usage()
            unknown = self.orphaned_request() if self.investigation else bool(used["uncertain_requests"])
            if unknown:
                raise ValueError("a prior request has unknown outcome; stop this run without another dispatch")
            if (
                used["requests"] >= self.policy["max_requests"]
                or used["charged_tokens"] + reservation > self.policy["max_tokens"]
            ):
                raise ValueError("shared PR budget cannot admit this request; unfinished work retained")
            if self.investigation and not self.investigation.admits(session, current["role"], reservation):
                reason = "Investigation allowance cannot admit this request; saved work retained"
                if current["role"] == "discovery" and self.investigation.phase(session) == "initial":
                    self.investigation.checkpoint(session, self._discovery_disposition(session, [reason]))
                    self.db.execute("COMMIT")
                    return {"paused": reason}
                raise ValueError(reason)
            self.db.execute(
                "INSERT INTO requests(id,session,reserved,context) VALUES (?,?,?,?)",
                (identity, session, reservation, raw),
            )
            summaries = [
                m.get("summary", "")
                for m in context.get("messages", [])
                if isinstance(m, dict) and m.get("role") == "compactionSummary"
            ]
            summary = context_epoch or (digest(summaries[-1]) if summaries else "")
            previous_epoch = self.db.execute("SELECT epoch,summary FROM epochs WHERE session=?", (session,)).fetchone()
            epoch = previous_epoch[0] if previous_epoch else 0
            if summary and (not previous_epoch or summary != previous_epoch[1]):
                epoch += 1
            self.db.execute(
                "INSERT INTO epochs VALUES (?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET epoch=excluded.epoch,summary=excluded.summary",
                (session, epoch, summary),
            )
            self.db.execute("INSERT INTO request_epochs VALUES (?,?)", (identity, epoch))
            self.db.execute("COMMIT")
            self.active_requests.add(identity)
            return {"id": identity}
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def receipt(self, identity: str, response: dict, raw_usage: dict) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM requests WHERE id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("response has no admitted request")
            raw = json.dumps(response, ensure_ascii=False)
            if row["response"] is not None:
                if json.loads(row["response"]) != response:
                    raise ValueError("immutable request receipt changed")
                self.db.execute("COMMIT")
                self.active_requests.discard(identity)
                return
            total = raw_usage.get("total_tokens")
            if type(total) is not int or total <= 0:
                total = None
            self.db.execute(
                "UPDATE requests SET response=?,actual=?,raw_usage=? WHERE id=?",
                (raw, total, json.dumps(raw_usage), identity),
            )
            if response.get("stopReason") in {"stop", "toolUse", "length"}:
                epoch = self.db.execute("SELECT epoch FROM request_epochs WHERE request=?", (identity,)).fetchone()[0]
                for ref in self.delivered_originals(row["session"], json.loads(row["context"])):
                    self.db.execute(
                        "INSERT OR IGNORE INTO exposure(session,source) VALUES (?,?)",
                        (row["session"], ref),
                    )
                    self.db.execute(
                        "INSERT OR IGNORE INTO epoch_exposure VALUES (?,?,?)",
                        (row["session"], epoch, ref),
                    )
            self.db.execute("COMMIT")
            self.active_requests.discard(identity)
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _require_sources(self, session: str, ids: list[str]) -> dict:
        if not ids:
            raise ValueError("a candidate needs original evidence")
        current = self.db.execute("SELECT epoch FROM epochs WHERE session=?", (session,)).fetchone()
        exposed = {
            row[0]
            for row in self.db.execute(
                "SELECT source FROM epoch_exposure WHERE session=? AND epoch=?",
                (session, current[0] if current else 0),
            )
        }
        if set(ids) - exposed:
            raise ValueError(
                "source was not actually delivered in the current session/compaction epoch; "
                "consume a later response first"
            )
        return {
            ref: json.loads(self.db.execute("SELECT data FROM sources WHERE id=?", (ref,)).fetchone()[0]) for ref in ids
        }

    def tool(self, session: str, call_id: str, name: str, args: dict) -> dict:
        current = self.session(session)
        fingerprint = digest([name, args])
        old = self.db.execute("SELECT * FROM tools WHERE session=? AND call_id=?", (session, call_id)).fetchone()
        if old:
            if old["fingerprint"] != fingerprint:
                raise ValueError("tool call ID reused for different arguments")
            receipt = json.loads(old["receipt"])
            if receipt.get("error"):
                raise ValueError(receipt["error"]["message"])
            return receipt
        if current["terminal"] or (self.investigation and self.investigation.phase(session) == "checkpoint"):
            raise ValueError("session is stopped")
        validate_tool(current["role"], name, args, bool(self.investigation))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = self._execute(current, name, args)
            for ref, source in result.get("sources", {}).items():
                self.db.execute(
                    "INSERT OR IGNORE INTO sources VALUES (?,?)",
                    (ref, json.dumps(source, ensure_ascii=False)),
                )
            if self.investigation:
                self.investigation.register_sources(session, result.get("sources", {}))
            for ref, metadata in result.get("artifacts", {}).items():
                self.db.execute(
                    "INSERT OR IGNORE INTO artifacts VALUES (?,?)",
                    (ref, json.dumps(metadata, ensure_ascii=False)),
                )
            active = self.db.execute("SELECT question FROM focus WHERE session=?", (session,)).fetchone()
            if name in {
                "read_source",
                "read_diff",
                "search_code",
                "read_related",
                "read_dependency",
                "run_probe",
            }:
                action = {
                    "tool": name,
                    "query_sha256": fingerprint,
                    "source_ids": list(result.get("sources", {})),
                    "available": result.get("available", True),
                    "query": {key: value for key, value in args.items() if key not in {"program"}},
                }
                self.db.execute(
                    "INSERT INTO question_actions VALUES (?,?,?,?)",
                    (active[0] if active else "", session, call_id, json.dumps(action)),
                )
            result["budget"] = self.usage()
            if not self.investigation:
                result["work"] = self.work_view(session)
            self.db.execute(
                "INSERT INTO tools VALUES (?,?,?,?)",
                (session, call_id, fingerprint, json.dumps(result, ensure_ascii=False)),
            )
            self.db.execute("COMMIT")
            return result
        except Exception as error:
            self.db.execute("ROLLBACK")
            message = str(error) if isinstance(error, ValueError) else type(error).__name__
            receipt = {
                "error": {
                    "message": message,
                    "kind": "correctable" if isinstance(error, ValueError) else "infrastructure",
                }
            }
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "INSERT INTO tools VALUES (?,?,?,?)",
                    (session, call_id, fingerprint, json.dumps(receipt)),
                )
                if name in {
                    "read_source",
                    "read_diff",
                    "search_code",
                    "read_related",
                    "read_dependency",
                    "run_probe",
                }:
                    active = self.db.execute("SELECT question FROM focus WHERE session=?", (session,)).fetchone()
                    action = {
                        "tool": name,
                        "query_sha256": fingerprint,
                        "source_ids": [],
                        "available": False,
                        "error": receipt["error"],
                        "query": {key: value for key, value in args.items() if key != "program"},
                    }
                    self.db.execute(
                        "INSERT INTO question_actions VALUES (?,?,?,?)",
                        (
                            active[0] if active else "",
                            session,
                            call_id,
                            json.dumps(action),
                        ),
                    )
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            raise ValueError(message) from error
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def _execute(self, session: dict, name: str, args: dict) -> dict:
        identity = session["id"]
        if name == "read_source":
            if args.get("source_id"):
                if self.investigation and args["source_id"] not in self._source_scope(identity):
                    raise ValueError("original unavailable to this session: read its fixed path or use routed evidence")
                row = self.db.execute("SELECT data FROM sources WHERE id=?", (args["source_id"],)).fetchone()
                if row is None:
                    raise ValueError("unknown original")
                return {"sources": {args["source_id"]: json.loads(row[0])}}
            if not args.get("path"):
                raise ValueError("read_source needs path or an existing source_id")
            return self.snapshot.read(
                args["path"],
                args.get("side", "head"),
                args.get("start", 1),
                args.get("end"),
                allow_empty=bool(self.investigation),
            )
        if name == "read_diff":
            return self.snapshot.diff(args.get("path"))
        if name == "search_code":
            return self.snapshot.search(
                args["pattern"],
                args.get("file_glob", "*"),
                args.get("side", "head"),
                args.get("mode", "literal"),
                args.get("offset", 0),
            )
        if name == "read_related":
            return self.snapshot.related(
                args["symbol"],
                args["question"],
                args.get("file_glob", "*"),
                args.get("side", "head"),
                args.get("relation", "references"),
                args.get("anchor_path", ""),
                args.get("offset", 0),
            )
        if name == "read_dependency":
            return self.dependencies.read(**args)
        if name == "run_probe":
            return self.probes.run(**args)
        if name == "read_work":
            return self.work_view(
                identity,
                args.get("offset", 0),
                args.get("question_key", ""),
                args.get("view", "questions"),
                args.get("work_id", ""),
            )
        if name == "record_investigation" and self.investigation:
            refs = args["evidence_ids"]
            return self.investigation.record(identity, args, self._require_sources(identity, refs) if refs else {})
        if name in {"save_question", "resolve_question"} and self.investigation:
            args = {**args, "key": self._question_key(identity, args["key"])}
        if name == "save_question":
            for field in ("key", "question", "next_evidence"):
                if not isinstance(args.get(field), str) or not args[field].strip():
                    raise ValueError(f"question needs {field}")
            old = self.db.execute("SELECT * FROM questions WHERE id=?", (args["key"],)).fetchone()
            if old and old["question"] != args["question"]:
                raise ValueError("question key is immutable; use a new key")
            refs = args.get("evidence_ids", [])
            if refs:
                self._require_sources(identity, refs)
            self.db.execute(
                "INSERT INTO questions(id,question,next_evidence) VALUES (?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET next_evidence=excluded.next_evidence",
                (args["key"], args["question"], args["next_evidence"]),
            )
            if old and old["resolution"]:
                raise ValueError("resolved question is immutable; create a new question for a changed fact")
            previous_detail = self.db.execute("SELECT data FROM work WHERE id=?", (args["key"],)).fetchone()
            previous_detail = json.loads(previous_detail[0]) if previous_detail else {}
            if self.investigation and (
                args["work_id"] not in self.investigation.items
                or previous_detail.get("work_id", args["work_id"]) != args["work_id"]
            ):
                raise ValueError("question must stay in its fixed work item")
            detail = {
                **({"work_id": args["work_id"]} if self.investigation else {}),
                "progress": args.get("progress", previous_detail.get("progress", "")),
                "next_action": args.get("next_action", args["next_evidence"]),
                "evidence_ids": list(dict.fromkeys([*previous_detail.get("evidence_ids", []), *refs])),
                "state": "open",
            }
            self.db.execute(
                "INSERT INTO work VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (args["key"], json.dumps(detail, ensure_ascii=False)),
            )
            self.db.execute(
                "INSERT INTO focus VALUES (?,?) ON CONFLICT(session) DO UPDATE SET question=excluded.question",
                (identity, args["key"]),
            )
            return {"saved": args["key"].removeprefix(self._question_key(identity, ""))}
        if name == "resolve_question":
            if not args.get("reason", "").strip():
                raise ValueError("resolution needs a concrete reason")
            question = self.db.execute("SELECT resolution FROM questions WHERE id=?", (args["key"],)).fetchone()
            if not question:
                raise ValueError("unknown question")
            if question[0]:
                raise ValueError("resolved question is immutable; use a new key for changed facts")
            outcome = args.get("outcome", "explained")
            detail = {}
            if self.investigation:
                old_detail = self.db.execute("SELECT data FROM work WHERE id=?", (args["key"],)).fetchone()
                detail["work_id"] = json.loads(old_detail[0])["work_id"]
                if outcome != "blocked":
                    detail["hypothesis"] = self._comparison(args)
            key = args["key"].removeprefix(self._question_key(identity, ""))
            if outcome == "blocked":
                if not args.get("next_evidence", "").strip():
                    raise ValueError("blocked question needs the exact next required fact")
                if not self.db.execute("SELECT 1 FROM questions WHERE id=?", (args["key"],)).fetchone():
                    raise ValueError("unknown question")
                self.db.execute(
                    "UPDATE questions SET next_evidence=? WHERE id=?",
                    (args["next_evidence"], args["key"]),
                )
                self.db.execute(
                    "INSERT INTO work VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (
                        args["key"],
                        json.dumps(
                            {
                                **detail,
                                "state": "blocked",
                                "progress": args["reason"],
                                "next_action": args["next_evidence"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
                self.db.execute(
                    "DELETE FROM focus WHERE session=? AND question=?",
                    (identity, args["key"]),
                )
                return {"blocked": key}
            self._require_sources(identity, args["evidence_ids"])
            changed = self.db.execute(
                "UPDATE questions SET resolution=? WHERE id=?",
                (args["reason"], args["key"]),
            )
            if changed.rowcount != 1:
                raise ValueError("unknown question")
            self.db.execute(
                "UPDATE work SET data=? WHERE id=?",
                (
                    json.dumps(
                        {
                            **detail,
                            "state": outcome,
                            "progress": args["reason"],
                            "evidence_ids": args["evidence_ids"],
                        },
                        ensure_ascii=False,
                    ),
                    args["key"],
                ),
            )
            self.db.execute(
                "DELETE FROM focus WHERE session=? AND question=?",
                (identity, args["key"]),
            )
            return {"resolved": key}
        if name in {"submit_candidate", "revise_candidate"}:
            sources = self._require_sources(identity, args["evidence_ids"])
            raw = args["candidate"]
            allowed = {
                "file",
                "line",
                "severity",
                "category",
                "message",
                "suggestion",
                "confidence",
            }
            if not isinstance(raw, dict) or set(raw) - allowed:
                raise ValueError(
                    "candidate accepts claim fields only; host owns identity, status, evidence and approval"
                )
            if raw.get("file") not in self.snapshot.changes:
                raise ValueError("candidate must anchor a changed file")
            finding = Finding(**raw, reviewer="pi-discovery")
            artifacts = self.artifact_metadata(sources)
            if self.investigation:
                hypothesis = self._comparison(args)
                if name == "submit_candidate" and not self.investigation.delivered_sides(finding.file, sources):
                    raise ValueError("candidate needs delivered original lines from its changed anchor path")
            if name == "revise_candidate":
                previous = self.finding(args["candidate_id"])
                revision = self.revision(previous.id)
                if self.investigation and tuple(self.investigation.candidate_scope(previous.id)) != (
                    identity,
                    self.investigation.by_path[finding.file],
                ):
                    raise ValueError("revise the candidate from its owning perspective and work item")
                revision_field = "expected_revision" if self.investigation else "revision"
                if args[revision_field] != revision:
                    if self.investigation:
                        raise ValueError(
                            "candidate revision changed; reload feedback for the current draft "
                            f"(expected_revision={revision}). The host assigns the next revision."
                        )
                    raise ValueError("candidate revision changed; read current work before revising")
                if not args.get("reason", "").strip():
                    raise ValueError("revision needs its specific correction or new fact")
                if self.investigation and not previous.assessment:
                    raise ValueError("this candidate still awaits its independent verdict")
                added = set(sources) - set(previous.evidence["sources"])
                if claim_digest(previous) == claim_digest(finding) and not added:
                    raise ValueError("unchanged claim and originals cannot restart verification")
                self.db.execute(
                    "INSERT INTO revision_history VALUES (?,?,?)",
                    (
                        previous.id,
                        revision,
                        json.dumps(previous.to_dict(), ensure_ascii=False),
                    ),
                )
                finding.id = previous.id
                sources = {**previous.evidence["sources"], **sources}
                artifacts = {**previous.evidence.get("artifacts", {}), **artifacts}
                self.db.execute(
                    "UPDATE revisions SET revision=? WHERE candidate=?",
                    (revision + 1, finding.id),
                )
                finding.evidence = packet_for(finding, self.snapshot.state, sources, artifacts=artifacts)
                self._store_finding(finding)
                if self.investigation:
                    self.investigation.bind_candidate(finding.id, identity, finding.file, hypothesis)
                return {
                    "candidate_id": finding.id,
                    "next_revision" if self.investigation else "revision": revision + 1,
                    "saved": True,
                }
            finding.id = "pi_" + digest([self.manifest["snapshot"], claim_digest(finding)])[:24]
            for row in self.db.execute("SELECT data FROM candidates"):
                existing = Finding(**json.loads(row[0]))
                if claim_digest(existing) == claim_digest(finding):
                    if self.investigation and self.investigation.candidate_scope(existing.id)[0] != identity:
                        # Initial independent workers need no relation to the parallel worker's submissions.
                        # An exact duplicate stays one candidate and gets only one independent verdict.
                        self._hand_off_question(identity, args, existing.id, finding.file)
                        return {"saved": True, "submitted": True}
                    if self.investigation:
                        self._hand_off_question(identity, args, existing.id, finding.file)
                    return {
                        "candidate_id": existing.id,
                        "revision": self.revision(existing.id),
                        "saved": True,
                    }
            finding.evidence = packet_for(finding, self.snapshot.state, sources, artifacts=artifacts)
            if not self.db.execute("SELECT 1 FROM candidates WHERE id=?", (finding.id,)).fetchone():
                self._store_finding(finding)
                self.db.execute("INSERT INTO revisions VALUES (?,1)", (finding.id,))
                if self.investigation:
                    self.investigation.bind_candidate(finding.id, identity, finding.file, hypothesis)
            if self.investigation:
                self._hand_off_question(identity, args, finding.id, finding.file)
            return {
                "candidate_id": finding.id,
                "revision": self.revision(finding.id),
                "saved": True,
            }
        if name == "finish_review":
            if not args.get("summary", "").strip() or not isinstance(args.get("gaps"), list):
                raise ValueError("finish_review needs summary and explicit gaps")
            if self.investigation:
                result = self._discovery_disposition(
                    identity, args["gaps"], args["summary"], args.get("limitations", [])
                )
                if self.investigation.phase(identity) == "initial":
                    self.investigation.checkpoint(identity, result)
                else:
                    self._terminal(identity, result)
                return {
                    "finished": True,
                    "phase": self.investigation.phase(identity),
                    "unassessed_items": len(result["unassessed_items"]),
                    "open_questions": len(result["open_questions"]),
                }
            pending = [Finding(**json.loads(row[0])) for row in self.db.execute("SELECT data FROM candidates")]
            if not args["gaps"] and any(
                not f.assessment or f.assessment.get("outcome") == "needs_evidence" for f in pending
            ):
                raise ValueError(
                    "candidates need independent verdicts or corrections; consume feedback, "
                    "or name the unresolved facts in gaps"
                )
            open_questions = [dict(row) for row in self.db.execute("SELECT * FROM questions WHERE resolution=''")]
            result = {
                "summary": args["summary"],
                "gaps": args["gaps"],
                "limitations": args.get("limitations", []),
                "open_questions": open_questions,
            }
            result["completed"] = not result["gaps"] and not open_questions
            self.db.execute(
                "UPDATE sessions SET terminal=1,result=? WHERE id=?",
                (json.dumps(result, ensure_ascii=False), identity),
            )
            return {"finished": True, **result}
        if name == "record_verdict":
            finding = self.finding(session["candidate"])
            if session["id"] != self.verification_identity(finding.id):
                raise ValueError("verifier belongs to a superseded candidate revision")
            outcome = args["outcome"]
            if (
                outcome not in {"confirmed", "refuted", "needs_evidence", "withheld", "revise"}
                or not args.get("reason", "").strip()
            ):
                raise ValueError("verdict needs a supported outcome and reason")
            missing = args.get("missing_evidence", [])
            citations = [Citation.model_validate(c) for c in args.get("citations", [])]
            if outcome != "needs_evidence" and missing:
                raise ValueError("a completed decision cannot carry missing facts")
            if outcome in {"confirmed", "refuted", "revise"} and not citations:
                raise ValueError("semantic verdict needs citations and cannot carry missing facts")
            if outcome == "needs_evidence" and not missing:
                raise ValueError("needs_evidence must name the missing fact")
            if outcome == "confirmed" and args.get("approval") != self.approval_reference(finding.id):
                raise ValueError(
                    "approval must reference the exact current claim digest and revision; "
                    "read_work(view=approval) recovers it"
                )
            sources = self._require_sources(identity, [c.source_id for c in citations]) if citations else {}
            resolved = [
                resolve_citation(
                    c,
                    SourceExcerpt.model_validate(sources[c.source_id]),
                )
                for c in citations
            ]
            # Bind any additional originals actually used by the independent verifier.
            finding.evidence["sources"].update(sources)
            finding.evidence["artifacts"].update(self.artifact_metadata(sources))
            semantic_outcome = "needs_evidence" if outcome == "revise" else outcome
            if outcome == "revise":
                missing = ["Correct the public comment before approval: " + args["reason"]]
            finding.assessment = decision_for(
                finding,
                semantic_outcome,
                "pi-verification-2",
                args["reason"],
                citations=[c.model_dump() for c in resolved],
                presented_ids=list(sources),
                missing_evidence=missing,
            )
            finding.status = {
                "refuted": "false_positive",
                "needs_evidence": "candidate",
            }.get(semantic_outcome, semantic_outcome)
            finding.verified_by, finding.verify_reason = (
                "pi-verification-2",
                args["reason"][:500],
            )
            self._store_finding(finding)
            self.db.execute(
                "UPDATE sessions SET terminal=1,result=? WHERE id=?",
                (
                    json.dumps(
                        {
                            **finding.assessment,
                            "outcome": outcome,
                            "revision": self.revision(finding.id),
                        }
                    ),
                    identity,
                ),
            )
            return {"finished": True, "candidate_id": finding.id, "outcome": outcome}
        raise ValueError("unknown tool")

    def _hand_off_question(self, session, args, candidate, path):
        if not args.get("question_key"):
            return
        key = self._question_key(session, args["question_key"])
        row = self.db.execute("SELECT data FROM work WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("handoff needs an existing question from this session")
        detail = json.loads(row[0])
        if detail.get("work_id") != self.investigation.by_path[path] or detail.get("state") not in {"open", "blocked"}:
            raise ValueError("handoff needs an unresolved question in the candidate's work item")
        self.db.execute("UPDATE questions SET resolution='Saved for independent verification' WHERE id=?", (key,))
        detail.update(state="handed_off", candidate_id=candidate)
        self.db.execute("UPDATE work SET data=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), key))
        self.db.execute("DELETE FROM focus WHERE session=? AND question=?", (session, key))

    @staticmethod
    def _comparison(args):
        hypothesis = args.get("hypothesis", {})
        required = ("trigger", "base_behavior", "head_behavior", "impact")
        if any(not hypothesis.get(field, "").strip() for field in required):
            raise ValueError("state trigger, base behavior, head behavior and impact; mark any unknown explicitly")
        return hypothesis

    def _discovery_disposition(self, identity, gaps, summary="", limitations=()):
        open_questions = [
            self._show_question(identity, row) for row in self._questions(identity) if not row["resolution"]
        ]
        uncovered = self.investigation.gaps(identity)
        return {
            "summary": summary,
            "gaps": gaps,
            "limitations": list(limitations),
            "open_questions": open_questions,
            "unassessed_items": uncovered,
            "completed": not gaps and not open_questions and not uncovered,
        }

    def _terminal(self, identity, result):
        self.db.execute(
            "UPDATE sessions SET terminal=1,result=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False), identity),
        )

    def after_turn(self, identity, calls):
        current = self.session(identity)
        if current["terminal"] or self.investigation.phase(identity) == "checkpoint":
            return {"stopped": True}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.investigation.stalled(identity, calls):
                return {"stopped": False}
            reason = "Three tool batches repeated work or failed without a new successful action"
            if current["role"] == "discovery":
                result = self._discovery_disposition(identity, [reason])
                if self.investigation.phase(identity) == "initial":
                    self.investigation.checkpoint(identity, result)
                else:
                    self._terminal(identity, result)
            else:
                self._terminal(identity, {"completed": False, "gaps": [reason]})
        return {"stopped": True}

    def end_session(self, identity: str, error: str = "") -> None:
        current = self.session(identity)
        if current["terminal"] or (self.investigation and self.investigation.phase(identity) == "checkpoint"):
            return
        gaps = [error or "Pi ended without a persisted scope decision"]
        if self.investigation and current["role"] == "discovery":
            self._terminal(identity, self._discovery_disposition(identity, gaps))
        else:
            self._terminal(identity, {"completed": False, "gaps": gaps})

    def verification_queue(self):
        rows = self.db.execute("SELECT data FROM candidates ORDER BY rowid")
        queue = []
        for row in rows:
            finding = Finding(**json.loads(row[0]))
            if finding.assessment:
                continue
            revision = self.revision(finding.id)
            identity = self.verification_identity(finding.id)
            stopped = self.db.execute("SELECT terminal FROM sessions WHERE id=?", (identity,)).fetchone()
            if not stopped or not stopped[0]:
                queue.append({"id": finding.id, "revision": revision, "session": identity})
        return queue

    def result(self) -> dict:
        findings = [Finding(**json.loads(row[0])) for row in self.db.execute("SELECT data FROM candidates ORDER BY id")]
        comments = []
        for finding in findings:
            if finding.status == "confirmed":
                check_approval(finding, self.snapshot.state)
                comments.append(
                    {
                        "id": finding.id,
                        "path": finding.file,
                        "line": finding.line,
                        "body": finding.message,
                        "suggestion": finding.suggestion,
                    }
                )
        sessions = [
            {**dict(row), "result": json.loads(row["result"])}
            for row in self.db.execute("SELECT * FROM sessions ORDER BY id")
        ]
        discovered = {row["id"] for row in sessions if row["role"] == "discovery"}
        complete = (
            (set(PERSPECTIVES) == discovered if self.investigation else bool(sessions))
            and not self.usage()["uncertain_requests"]
            and all(
                row["terminal"]
                and (
                    row["result"].get("completed")
                    if row["role"] == "discovery"
                    else row["result"].get("outcome") in {"confirmed", "refuted", "withheld"}
                )
                for row in sessions
                if row["role"] == "discovery" or row["id"] == self.verification_identity(row["candidate"])
            )
            and all(f.assessment.get("outcome") in {"confirmed", "refuted", "withheld"} for f in findings)
        )
        result = {
            "strategy": self.strategy,
            "snapshot": self.manifest["snapshot"],
            "terminal": bool(self.db.execute("SELECT terminal FROM run WHERE id=1").fetchone()[0]),
            "status": "completed" if complete else "partial",
            "sessions": sessions,
            "findings": [f.to_dict() for f in findings],
            "review_comments": comments,
            "usage": self.usage(),
            "verification_queue": self.verification_queue(),
            "work": (
                {name: self.work_view(name) for name in PERSPECTIVES if name in discovered}
                if self.investigation
                else self.work_view()
            ),
        }
        if self.investigation:
            result["investigation"] = {
                "mode": self.investigation.mode,
                "closure_started": self.investigation.closure_started(),
                "orphaned_request": self.orphaned_request(),
                "perspectives": list(PERSPECTIVES),
                "work_items": self.investigation.items,
                "assessments": {name: self.investigation.dispositions(name) for name in PERSPECTIVES},
                "initial_checkpoints": {name: self.investigation.initial_result(name) for name in PERSPECTIVES},
                "candidate_work": self.investigation.ownership(),
            }
            if not self.investigation.items and not sessions:
                result["status"] = "completed"
        return result
