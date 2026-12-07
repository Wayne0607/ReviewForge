"""Own changed scope and exchange bounded observations between Pi discovery sessions."""

from __future__ import annotations

import json
from itertools import groupby
from pathlib import PurePosixPath

from reviewforge.core.candidate_evidence import digest
from reviewforge.engine.discovery_grouping import related_file_groups

PERSPECTIVES = {
    "discovery-contract": "Compare base/head behavior and the guarantees the changed code makes.",
    "discovery-consumer": "Trace consumers, reachable conditions and observable effects of the changed behavior.",
}
MODES = {"single", "independent", "collaborative"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS investigation_phases (session TEXT PRIMARY KEY, phase TEXT NOT NULL,
 initial_result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS investigation_exchange (id INTEGER PRIMARY KEY CHECK(id=1), cutoff INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS investigation_work (session TEXT NOT NULL, item TEXT NOT NULL, data TEXT NOT NULL,
 initial INTEGER NOT NULL, PRIMARY KEY(session,item));
CREATE TABLE IF NOT EXISTS investigation_facts (session TEXT NOT NULL, item TEXT NOT NULL, digest TEXT NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(session,item,digest));
CREATE TABLE IF NOT EXISTS investigation_candidates (candidate TEXT PRIMARY KEY, session TEXT NOT NULL,
 item TEXT NOT NULL, hypothesis TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS investigation_source_access (session TEXT NOT NULL, source TEXT NOT NULL,
 PRIMARY KEY(session,source));
CREATE TABLE IF NOT EXISTS investigation_turns (session TEXT NOT NULL, phase TEXT NOT NULL, turn TEXT NOT NULL,
 idle INTEGER NOT NULL, PRIMARY KEY(session,phase,turn));
CREATE TABLE IF NOT EXISTS investigation_actions (session TEXT NOT NULL, phase TEXT NOT NULL,
 epoch INTEGER NOT NULL, action TEXT NOT NULL, PRIMARY KEY(session,phase,epoch,action));
"""


class Investigation:
    def __init__(self, db, snapshot, policy):
        self.db, self.snapshot, self.policy = db, snapshot, policy
        self.mode = policy["investigation_mode"]
        self.db.executescript(SCHEMA)
        paths = sorted(snapshot.changes, key=lambda path: (PurePosixPath(path).parent.as_posix(), path))
        self.items = {}
        self.by_path = {}
        patches = snapshot.planning_patches()
        if any(patches.values()) and len(paths) <= 200:
            groups = related_file_groups(paths, patches, max_files=4, max_chars=12000)
        else:
            groups = []
            for _, related in groupby(paths, lambda path: PurePosixPath(path).parent):
                related = list(related)
                groups.extend(related[start : start + 4] for start in range(0, len(related), 4))
        for group in groups:
            item = "work_" + digest([snapshot.base, snapshot.head, group])[:20]
            self.items[item] = {path: snapshot.changes[path] for path in group}
            self.by_path.update(dict.fromkeys(group, item))

    def phase(self, session):
        row = self.db.execute("SELECT phase FROM investigation_phases WHERE session=?", (session,)).fetchone()
        return row[0] if row else "initial"

    def checkpoint(self, session, data):
        self.db.execute(
            "INSERT INTO investigation_phases VALUES (?, 'checkpoint', ?)",
            (session, json.dumps(data, ensure_ascii=False)),
        )

    def begin_closure(self):
        if self.closure_started():
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for session in PERSPECTIVES:
                row = self.db.execute("SELECT terminal FROM sessions WHERE id=?", (session,)).fetchone()
                if row is None or (not row[0] and self.phase(session) == "initial"):
                    raise ValueError("both initial investigations must stop before the closure pass")
            self.db.execute(
                "INSERT OR IGNORE INTO investigation_exchange SELECT 1, coalesce(max(rowid),0) FROM investigation_facts"
            )
            self.db.execute("UPDATE investigation_phases SET phase='closure' WHERE phase='checkpoint'")

    def initial_result(self, session):
        row = self.db.execute("SELECT initial_result FROM investigation_phases WHERE session=?", (session,)).fetchone()
        return json.loads(row[0]) if row else None

    def closure_started(self):
        return self.db.execute("SELECT 1 FROM investigation_exchange WHERE id=1").fetchone() is not None

    def record(self, session, args, sources):
        item, outcome = args["work_id"], args["outcome"]
        if item not in self.items:
            raise ValueError("use a fixed work_id from read_work(view=investigations)")
        reason = args["reason"].strip()
        observation = args.get("observation", "").strip()
        missing = args.get("next_evidence", "").strip()
        if not reason or (outcome == "blocked") != bool(missing):
            raise ValueError("record a reason and name the next necessary fact only when blocked")
        if not sources and (outcome == "observed" or (outcome == "blocked" and observation)):
            raise ValueError("an observation needs successfully delivered original lines")
        if outcome in {"observed", "assessed"} and not observation:
            raise ValueError("record one specific source-grounded observation for this item")
        empty_sides = []
        if outcome == "assessed":
            missing_sides = []
            for path in self.items[item]:
                delivered = self.delivered_sides(path, sources)
                for side, fixed_path in self.sides(path).items():
                    if side in delivered:
                        continue
                    if self.snapshot.is_empty_blob(fixed_path, side):
                        empty_sides.append({"path": fixed_path, "side": side})
                    else:
                        missing_sides.append(f"{side}:{path}")
            if missing_sides:
                raise ValueError(
                    "work assessment needs delivered change originals for: " + ", ".join(sorted(missing_sides))
                )
        value = {
            "outcome": outcome,
            "reason": reason,
            "observation": observation,
            "evidence_ids": list(sources),
            "next_evidence": missing,
        }
        if empty_sides:
            value["empty_sides"] = empty_sides
        self.db.execute(
            "INSERT INTO investigation_work VALUES (?,?,?,?) "
            "ON CONFLICT(session,item) DO UPDATE SET data=excluded.data",
            (session, item, json.dumps(value, ensure_ascii=False), int(self.phase(session) == "initial")),
        )
        if observation or missing:
            fact = {"observation": observation, "next_evidence": missing, "source_ids": sorted(sources)}
            self.db.execute(
                "INSERT OR IGNORE INTO investigation_facts VALUES (?,?,?,?)",
                (session, item, digest(fact), json.dumps(fact, ensure_ascii=False)),
            )
        return {"work_id": item, **value}

    def sides(self, path):
        change = self.snapshot.changes[path]
        return {
            side: change[f"{side}_path"]
            for side, absent in (("base", "A"), ("head", "D"))
            if not change["status"].startswith(absent)
        }

    def delivered_sides(self, path, sources):
        return {
            side
            for side, fixed_path in self.sides(path).items()
            if any(
                original["repo"] == self.snapshot.name
                and original["sha"] == getattr(self.snapshot, side)
                and original["side"] == side
                and original["path"] == fixed_path
                for original in sources.values()
            )
        }

    def dispositions(self, session):
        return {
            row[0]: json.loads(row[1])
            for row in self.db.execute("SELECT item,data FROM investigation_work WHERE session=?", (session,))
        }

    def gaps(self, session):
        dispositions = self.dispositions(session)
        return [
            {"work_id": item, "paths": list(changes), **dispositions.get(item, {"outcome": "unreviewed"})}
            for item, changes in self.items.items()
            if dispositions.get(item, {}).get("outcome") != "assessed"
        ]

    def view(self, session, offset=0, item=""):
        if item and item not in self.items:
            raise ValueError("unknown investigation work item")
        dispositions = self.dispositions(session)
        keys = [item] if item else list(self.items)[offset : offset + 4]
        return {
            "items": [
                {
                    "work_id": key,
                    "changes": self.items[key],
                    "assessment": dispositions.get(key),
                    "peer_observations_available": bool(self.facts(session, key, 0)),
                }
                for key in keys
            ],
            "phase": self.phase(session),
            "total_items": len(self.items),
            "assessed_items": sum(result["outcome"] == "assessed" for result in dispositions.values()),
            "next_offset": offset + 4 if not item and offset + 4 < len(self.items) else None,
            "navigation_only": True,
        }

    def facts(self, session, item="", offset=None):
        if self.mode != "collaborative" or self.phase(session) != "closure":
            return []
        args = [session, session]
        query = (
            "SELECT f.item,f.session,f.data FROM investigation_facts f "
            "JOIN investigation_work w ON w.item=f.item AND w.session=? AND w.initial=1 "
            "WHERE f.session<>? AND f.rowid <= (SELECT cutoff FROM investigation_exchange WHERE id=1)"
        )
        if item:
            query += " AND f.item=?"
            args.append(item)
        query += " ORDER BY f.rowid"
        if offset is not None:
            query += " LIMIT 5 OFFSET ?"
            args.append(offset)
        return [
            {"work_id": row[0], "perspective": row[1], **json.loads(row[2])} for row in self.db.execute(query, args)
        ]

    def exchange(self, session, item, offset):
        if item not in self.items:
            raise ValueError("exchange needs one fixed work_id")
        facts = self.facts(session, item, offset)
        self.register_sources(session, (ref for fact in facts[:4] for ref in fact["source_ids"]))
        return {
            "work_id": item,
            "peer_observations": facts[:4],
            "next_offset": offset + 4 if len(facts) > 4 else None,
            "navigation_only": True,
        }

    def register_sources(self, session, sources):
        self.db.executemany(
            "INSERT OR IGNORE INTO investigation_source_access VALUES (?,?)", ((session, ref) for ref in sources)
        )

    def accessible_sources(self, session):
        return {
            row[0]
            for row in self.db.execute("SELECT source FROM investigation_source_access WHERE session=?", (session,))
        }

    def candidate_scope(self, candidate):
        return self.db.execute(
            "SELECT session,item FROM investigation_candidates WHERE candidate=?", (candidate,)
        ).fetchone()

    def bind_candidate(self, candidate, session, path, hypothesis):
        self.db.execute(
            "INSERT INTO investigation_candidates VALUES (?,?,?,?) "
            "ON CONFLICT(candidate) DO UPDATE SET item=excluded.item,hypothesis=excluded.hypothesis",
            (candidate, session, self.by_path[path], json.dumps(hypothesis, ensure_ascii=False)),
        )

    def ownership(self):
        return [
            dict(row)
            for row in self.db.execute("SELECT candidate,session,item FROM investigation_candidates ORDER BY rowid")
        ]

    def admits(self, session, role, reservation):
        for field, cost, measure in (
            ("max_requests", 1, "count(*)"),
            ("max_tokens", reservation, "coalesce(sum(coalesce(actual,reserved)),0)"),
        ):
            total = self.policy[field]
            verification = (total + 3) // 4
            if role == "verification":
                used = self.db.execute(
                    f"SELECT {measure} FROM requests JOIN sessions ON requests.session=sessions.id WHERE role=?",
                    (role,),
                ).fetchone()[0]
                own = self.db.execute(f"SELECT {measure} FROM requests WHERE session=?", (session,)).fetchone()[0]
                if used + cost > verification or own + cost > (verification + 1) // 2:
                    return False
            else:
                lane, odd = divmod(total - verification, 2)
                if session == "discovery-contract":
                    lane += odd
                if self.phase(session) == "initial":
                    lane = max(1, lane * 3 // 4) if lane else 0
                used = self.db.execute(f"SELECT {measure} FROM requests WHERE session=?", (session,)).fetchone()[0]
                if used + cost > lane:
                    return False
        return True

    def stalled(self, session, calls):
        if not calls:
            return False
        phase = self.phase(session)
        turn = digest(calls)
        old = self.db.execute(
            "SELECT idle FROM investigation_turns WHERE session=? AND phase=? AND turn=?", (session, phase, turn)
        ).fetchone()
        if old:
            return old[0] >= 3
        epoch = self.db.execute("SELECT epoch FROM epochs WHERE session=?", (session,)).fetchone()
        previous = self.db.execute(
            "SELECT idle FROM investigation_turns WHERE session=? AND phase=? ORDER BY rowid DESC LIMIT 1",
            (session, phase),
        ).fetchone()
        progress = False
        for call in calls:
            row = self.db.execute(
                "SELECT fingerprint,receipt FROM tools WHERE session=? AND call_id=?", (session, call)
            ).fetchone()
            if row and not json.loads(row[1]).get("error"):
                action = self.db.execute(
                    "SELECT data FROM question_actions WHERE session=? AND call_id=?", (session, call)
                ).fetchone()
                key = row[0]
                if action:
                    details = json.loads(action[0])
                    if details["tool"] == "read_related":
                        details["query"].pop("question", None)
                        key = digest([details["tool"], details["query"]])
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO investigation_actions VALUES (?,?,?,?)",
                    (session, phase, epoch[0] if epoch else 0, key),
                )
                progress |= bool(inserted.rowcount)
        idle = 0 if progress else (previous[0] if previous else 0) + 1
        self.db.execute("INSERT INTO investigation_turns VALUES (?,?,?,?)", (session, phase, turn, idle))
        return idle >= 3
