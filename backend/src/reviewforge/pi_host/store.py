"""The product ledger: Pi owns transcripts; this store owns evidence and decisions."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

from reviewforge.core.candidate_evidence import (
    Citation,
    EvidencePacket,
    check_approval,
    claim_digest,
    decision_for,
    digest,
    packet_for,
    resolve_citation,
)
from reviewforge.core.state import Finding
from reviewforge.pi_host.catalog import tools_for, validate_tool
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
"""


class PiStore:
    def __init__(self, directory: str, snapshot: GitSnapshot, policy: dict) -> None:
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.snapshot, self.policy = snapshot, policy
        self.db = sqlite3.connect(self.directory / "review.sqlite", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;" + SCHEMA)
        binding = {"strategy": "pi-review-1", "snapshot": snapshot.manifest(), "policy": policy}
        value = json.dumps(binding, sort_keys=True, ensure_ascii=False)
        previous = self.db.execute("SELECT binding FROM run WHERE id=1").fetchone()
        if previous and previous[0] != value:
            self.db.close()
            raise ValueError("snapshot/model/limits/runtime strategy changed; choose a new state directory")
        if not previous:
            self.db.execute("INSERT INTO run(id,binding) VALUES (1,?)", (value,))

    def close(self) -> None:
        self.db.close()

    def usage(self) -> dict:
        row = self.db.execute(
            "SELECT count(*),coalesce(sum(coalesce(actual,reserved)),0),coalesce(sum(actual),0),"
            "coalesce(sum(response IS NULL),0),coalesce(sum(actual IS NULL),0) FROM requests"
        ).fetchone()
        return dict(
            zip(["requests", "charged_tokens", "known_tokens", "uncertain_requests", "unknown_usage"], row, strict=True)
        )

    def session(self, identity: str) -> dict:
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (identity,)).fetchone()
        if not row:
            raise ValueError("unknown session")
        return dict(row)

    def open_session(self, identity: str, role: str, candidate: str = "") -> dict:
        if role not in {"discovery", "verification"} or (role == "verification") != bool(candidate):
            raise ValueError("session needs discovery role or one exact verification candidate")
        if identity != ("discovery" if role == "discovery" else "verify-" + candidate):
            raise ValueError("session identity must match its role and immutable candidate")
        if candidate:
            self.finding(candidate)
        if not self.db.execute("SELECT 1 FROM sessions WHERE id=?", (identity,)).fetchone():
            self.db.execute("INSERT INTO sessions(id,role,candidate) VALUES (?,?,?)", (identity, role, candidate))
        session = self.session(identity)
        if (session["role"], session["candidate"]) != (role, candidate):
            raise ValueError("session role changed")
        if role == "discovery":
            initial = {
                "manifest": self.snapshot.manifest(),
                "task": "Review the entire fixed change set for introduced defects.",
            }
        else:
            finding = self.finding(candidate)
            initial = {
                "claim": {
                    k: v for k, v in finding.to_dict().items() if k not in {"evidence", "assessment", "verify_reason"}
                },
                "evidence": finding.evidence,
                "task": "Independently test this exact claim and seek counterevidence.",
            }
        return {**session, "initial": initial, "tools": tools_for(role), "usage": self.usage()}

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

    def sources_in(self, value) -> set[str]:
        """Recognize exact stored originals in the actual outgoing Pi context."""
        found = set()
        if isinstance(value, str):
            try:
                return self.sources_in(json.loads(value))
            except (ValueError, TypeError, RecursionError):
                return found
        if isinstance(value, dict):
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

    def reserve(self, session: str, context: dict, output_tokens: int) -> dict:
        if self.session(session)["terminal"]:
            raise ValueError("terminal session cannot request another model response")
        if type(output_tokens) is not int or not 256 <= output_tokens <= self.policy["max_output_tokens"]:
            raise ValueError("invalid output reservation")
        identity = digest({"session": session, "context": context, "output_tokens": output_tokens})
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
            for row in self.db.execute("SELECT context,raw_usage FROM requests WHERE actual IS NOT NULL"):
                usage = json.loads(row["raw_usage"])
                if usage.get("prompt_tokens"):
                    rate = max(rate, usage["prompt_tokens"] / max(1, len(row["context"])))
            reservation = math.ceil(len(raw) * rate) + 512 + output_tokens
            used = self.usage()
            if used["uncertain_requests"]:
                raise ValueError("a prior request has unknown outcome; stop this run without another dispatch")
            if (
                used["requests"] >= self.policy["max_requests"]
                or used["charged_tokens"] + reservation > self.policy["max_tokens"]
            ):
                raise ValueError("shared PR budget cannot admit this request; unfinished work retained")
            self.db.execute(
                "INSERT INTO requests(id,session,reserved,context) VALUES (?,?,?,?)",
                (identity, session, reservation, raw),
            )
            self.db.execute("COMMIT")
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
                return
            total = raw_usage.get("total_tokens")
            if type(total) is not int or total <= 0:
                total = None
            self.db.execute(
                "UPDATE requests SET response=?,actual=?,raw_usage=? WHERE id=?",
                (raw, total, json.dumps(raw_usage), identity),
            )
            if response.get("stopReason") in {"stop", "toolUse", "length"}:
                for ref in self.sources_in(json.loads(row["context"])):
                    self.db.execute(
                        "INSERT OR IGNORE INTO exposure(session,source) VALUES (?,?)", (row["session"], ref)
                    )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _require_sources(self, session: str, ids: list[str]) -> dict:
        if not ids:
            raise ValueError("a candidate needs original evidence")
        exposed = {row[0] for row in self.db.execute("SELECT source FROM exposure WHERE session=?", (session,))}
        if set(ids) - exposed:
            raise ValueError("source was not actually delivered to this session; consume a later response first")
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
            return json.loads(old["receipt"])
        if current["terminal"]:
            raise ValueError("session is terminal")
        validate_tool(current["role"], name, args)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = self._execute(current, name, args)
            for ref, source in result.get("sources", {}).items():
                self.db.execute(
                    "INSERT OR IGNORE INTO sources VALUES (?,?)", (ref, json.dumps(source, ensure_ascii=False))
                )
            result["budget"] = self.usage()
            self.db.execute(
                "INSERT INTO tools VALUES (?,?,?,?)",
                (session, call_id, fingerprint, json.dumps(result, ensure_ascii=False)),
            )
            self.db.execute("COMMIT")
            return result
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _execute(self, session: dict, name: str, args: dict) -> dict:
        identity = session["id"]
        if name == "read_source":
            if args.get("source_id"):
                row = self.db.execute("SELECT data FROM sources WHERE id=?", (args["source_id"],)).fetchone()
                if row is None:
                    raise ValueError("unknown original")
                return {"sources": {args["source_id"]: json.loads(row[0])}}
            if not args.get("path"):
                raise ValueError("read_source needs path or an existing source_id")
            return self.snapshot.read(args["path"], args.get("side", "head"), args.get("start", 1), args.get("end"))
        if name == "read_diff":
            return self.snapshot.diff(args.get("path"))
        if name == "search_code":
            return self.snapshot.search(args["pattern"], args.get("file_glob", "*"), args.get("side", "head"))
        if name == "read_related":
            return self.snapshot.related(args["symbol"], args["question"], args.get("file_glob", "*"))
        if name == "save_question":
            for field in ("key", "question", "next_evidence"):
                if not isinstance(args.get(field), str) or not args[field].strip():
                    raise ValueError(f"question needs {field}")
            old = self.db.execute("SELECT * FROM questions WHERE id=?", (args["key"],)).fetchone()
            if old and (old["question"], old["next_evidence"]) != (args["question"], args["next_evidence"]):
                raise ValueError("question key is immutable; use a new key")
            self.db.execute(
                "INSERT OR IGNORE INTO questions(id,question,next_evidence) VALUES (?,?,?)",
                (args["key"], args["question"], args["next_evidence"]),
            )
            return {"saved": args["key"]}
        if name == "resolve_question":
            if not args.get("reason", "").strip():
                raise ValueError("resolution needs a concrete reason")
            self._require_sources(identity, args["evidence_ids"])
            changed = self.db.execute("UPDATE questions SET resolution=? WHERE id=?", (args["reason"], args["key"]))
            if changed.rowcount != 1:
                raise ValueError("unknown question")
            return {"resolved": args["key"]}
        if name == "submit_candidate":
            sources = self._require_sources(identity, args["evidence_ids"])
            raw = args["candidate"]
            allowed = {"file", "line", "severity", "category", "message", "suggestion", "confidence"}
            if not isinstance(raw, dict) or set(raw) - allowed:
                raise ValueError(
                    "candidate accepts claim fields only; host owns identity, status, evidence and approval"
                )
            if raw.get("file") not in self.snapshot.changes:
                raise ValueError("candidate must anchor a changed file")
            finding = Finding(**raw, reviewer="pi-discovery")
            finding.id = "pi_" + digest([self.snapshot.manifest()["snapshot"], claim_digest(finding)])[:24]
            finding.evidence = packet_for(finding, self.snapshot.state, sources, origin="pi-review-1")
            if not self.db.execute("SELECT 1 FROM candidates WHERE id=?", (finding.id,)).fetchone():
                self._store_finding(finding)
            return {"candidate_id": finding.id, "saved": True}
        if name == "finish_review":
            if not args.get("summary", "").strip() or not isinstance(args.get("gaps"), list):
                raise ValueError("finish_review needs summary and explicit gaps")
            open_questions = [dict(row) for row in self.db.execute("SELECT * FROM questions WHERE resolution=''")]
            result = {
                "summary": args["summary"],
                "gaps": args["gaps"],
                "limitations": args.get("limitations", []),
                "open_questions": open_questions,
            }
            result["completed"] = not result["gaps"] and not open_questions
            self.db.execute(
                "UPDATE sessions SET terminal=1,result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), identity)
            )
            return {"finished": True, **result}
        if name == "record_verdict":
            finding = self.finding(session["candidate"])
            outcome = args["outcome"]
            if (
                outcome not in {"confirmed", "refuted", "needs_evidence", "withheld"}
                or not args.get("reason", "").strip()
            ):
                raise ValueError("verdict needs a supported outcome and reason")
            missing = args.get("missing_evidence", [])
            citations = [Citation.model_validate(c) for c in args.get("citations", [])]
            if outcome != "needs_evidence" and missing:
                raise ValueError("a completed decision cannot carry missing facts")
            if outcome in {"confirmed", "refuted"} and not citations:
                raise ValueError("semantic verdict needs citations and cannot carry missing facts")
            if outcome == "needs_evidence" and not missing:
                raise ValueError("needs_evidence must name the missing fact")
            sources = self._require_sources(identity, [c.source_id for c in citations]) if citations else {}
            resolved = [
                resolve_citation(
                    c,
                    EvidencePacket.model_validate(packet_for(finding, self.snapshot.state, sources)).sources[
                        c.source_id
                    ],
                )
                for c in citations
            ]
            # Bind any additional originals actually used by the independent verifier.
            finding.evidence["sources"].update(sources)
            finding.assessment = decision_for(
                finding,
                outcome,
                "pi-verification-1",
                args["reason"],
                citations=[c.model_dump() for c in resolved],
                presented_ids=list(sources),
                missing_evidence=missing,
            )
            finding.status = {"refuted": "false_positive", "needs_evidence": "candidate"}.get(outcome, outcome)
            finding.verified_by, finding.verify_reason = "pi-verification-1", args["reason"][:500]
            self._store_finding(finding)
            self.db.execute(
                "UPDATE sessions SET terminal=1,result=? WHERE id=?", (json.dumps(finding.assessment), identity)
            )
            return {"finished": True, "candidate_id": finding.id, "outcome": outcome}
        raise ValueError("unknown tool")

    def end_session(self, identity: str, error: str = "") -> None:
        if not self.session(identity)["terminal"]:
            result = {"completed": False, "gaps": [error or "Pi ended without a persisted scope decision"]}
            self.db.execute("UPDATE sessions SET terminal=1,result=? WHERE id=?", (json.dumps(result), identity))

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
        complete = (
            bool(sessions)
            and not self.usage()["uncertain_requests"]
            and all(
                row["terminal"]
                and (
                    row["result"].get("completed")
                    if row["role"] == "discovery"
                    else row["result"].get("outcome") in {"confirmed", "refuted", "withheld"}
                )
                for row in sessions
            )
            and all(f.assessment for f in findings)
        )
        return {
            "strategy": "pi-review-1",
            "snapshot": self.snapshot.manifest()["snapshot"],
            "terminal": bool(self.db.execute("SELECT terminal FROM run WHERE id=1").fetchone()[0]),
            "status": "completed" if complete else "partial",
            "sessions": sessions,
            "findings": [f.to_dict() for f in findings],
            "review_comments": comments,
            "usage": self.usage(),
        }
