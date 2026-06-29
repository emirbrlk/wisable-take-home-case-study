"""SQLite-backed store — a simplified, file-backed version of the Part 1 schema.

This mirrors the production data model (companies, deals, documents, extractions,
append-only metric observations, derivations, conflicts, review queue) closely
enough to demonstrate the *behavior* the model enables, while staying a single
stdlib file with no server to run. Integer ids replace UUIDs for readable output.

The load-bearing idea is unchanged from the design: facts are append-only
observations, and the "current value" is derived from them — never an in-place
overwrite.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

# Catalogue of metric types (the prototype's METRIC_DEFINITION table).
METRIC_DEFINITIONS = [
    # key, label, unit, value_kind, method
    ("revenue", "Revenue", "USD_M", "numeric", "stated"),
    ("valuation", "Pre-money valuation", "USD_M", "numeric", "stated"),
    ("team_size", "Team size", "headcount", "numeric", "stated"),
    ("sector", "Sector", "text", "text", "stated"),
    ("headquarters", "Headquarters", "text", "text", "stated"),
    ("founded_year", "Founded year", "year", "numeric", "stated"),
    ("ev_revenue_multiple", "EV / Revenue multiple", "ratio", "numeric", "computed"),
    ("revenue_growth_yoy", "Revenue growth (YoY)", "percent", "numeric", "computed"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._setup()

    # ---- schema -----------------------------------------------------------
    def _setup(self) -> None:
        self.conn.executescript(
            """
            create table company (
                id integer primary key autoincrement,
                name text not null,
                domain text,
                static_profile text not null default '{}'
            );
            create table deal (
                id integer primary key autoincrement,
                company_id integer not null references company(id),
                current_stage text not null,
                owner text,
                status text not null default 'active',
                created_at text not null
            );
            create table document (
                id integer primary key autoincrement,
                deal_id integer not null references deal(id),
                name text not null,
                doc_type text,
                content_hash text not null,
                status text not null default 'uploaded',
                uploaded_at text not null
            );
            create table extraction (
                id integer primary key autoincrement,
                document_id integer not null references document(id),
                model text not null,
                prompt_version text not null,
                created_at text not null
            );
            create table metric_definition (
                key text primary key,
                label text not null,
                unit text,
                value_kind text not null,
                method text not null
            );
            create table metric_observation (
                id integer primary key autoincrement,
                company_id integer not null references company(id),
                deal_id integer references deal(id),
                metric_key text not null references metric_definition(key),
                period text not null default '',
                value_numeric real,
                value_text text,
                unit text,
                currency text,
                source_type text not null,
                source_ref text not null default '{}',
                method text not null,
                confidence real,
                status text not null default 'candidate',
                extraction_id integer references extraction(id),
                recorded_at text not null
            );
            create table derivation_input (
                derived_observation_id integer not null references metric_observation(id),
                input_observation_id integer not null references metric_observation(id),
                role text not null
            );
            create table conflict (
                id integer primary key autoincrement,
                company_id integer not null references company(id),
                metric_key text not null,
                period text not null default '',
                status text not null default 'open',
                suggested_winner_id integer references metric_observation(id),
                suggestion_reason text,
                winning_observation_id integer references metric_observation(id),
                resolved_by text
            );
            create table conflict_member (
                conflict_id integer not null references conflict(id),
                observation_id integer not null references metric_observation(id)
            );
            create table review_item (
                id integer primary key autoincrement,
                observation_id integer references metric_observation(id),
                conflict_id integer references conflict(id),
                reason text not null,
                detail text,
                status text not null default 'open',
                created_at text not null
            );
            """
        )
        self.conn.executemany(
            "insert into metric_definition(key,label,unit,value_kind,method) values (?,?,?,?,?)",
            METRIC_DEFINITIONS,
        )
        self.conn.commit()

    # ---- writers ----------------------------------------------------------
    def add_company(self, name: str, domain: str = "", profile: Optional[dict] = None) -> int:
        cur = self.conn.execute(
            "insert into company(name,domain,static_profile) values (?,?,?)",
            (name, domain, json.dumps(profile or {})),
        )
        self.conn.commit()
        return cur.lastrowid

    def add_deal(self, company_id: int, stage: str, owner: str = "") -> int:
        cur = self.conn.execute(
            "insert into deal(company_id,current_stage,owner,created_at) values (?,?,?,?)",
            (company_id, stage, owner, _now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def update_static_profile(self, company_id: int, updates: dict) -> None:
        row = self.conn.execute(
            "select static_profile from company where id=?", (company_id,)
        ).fetchone()
        profile = json.loads(row["static_profile"])
        profile.update(updates)
        self.conn.execute(
            "update company set static_profile=? where id=?",
            (json.dumps(profile), company_id),
        )
        self.conn.commit()

    def add_document(self, deal_id: int, name: str, content_hash: str) -> int:
        cur = self.conn.execute(
            "insert into document(deal_id,name,content_hash,uploaded_at) values (?,?,?,?)",
            (deal_id, name, content_hash, _now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def set_document_type(self, doc_id: int, doc_type: str) -> None:
        self.conn.execute(
            "update document set doc_type=?, status='classified' where id=?",
            (doc_type, doc_id),
        )
        self.conn.commit()

    def add_extraction(self, document_id: int, model: str, prompt_version: str) -> int:
        cur = self.conn.execute(
            "insert into extraction(document_id,model,prompt_version,created_at) values (?,?,?,?)",
            (document_id, model, prompt_version, _now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def insert_observation(self, **f: Any) -> int:
        f.setdefault("status", "candidate")
        f.setdefault("recorded_at", _now())
        f["source_ref"] = json.dumps(f.get("source_ref", {}))
        cols = (
            "company_id deal_id metric_key period value_numeric value_text unit "
            "currency source_type source_ref method confidence status extraction_id recorded_at"
        ).split()
        cur = self.conn.execute(
            f"insert into metric_observation({','.join(cols)}) "
            f"values ({','.join('?' for _ in cols)})",
            [f.get(c) for c in cols],
        )
        self.conn.commit()
        return cur.lastrowid

    def set_observation(self, obs_id: int, **updates: Any) -> None:
        sets = ",".join(f"{k}=?" for k in updates)
        self.conn.execute(
            f"update metric_observation set {sets} where id=?",
            [*updates.values(), obs_id],
        )
        self.conn.commit()

    def add_derivation(self, derived_id: int, input_id: int, role: str) -> None:
        self.conn.execute(
            "insert into derivation_input(derived_observation_id,input_observation_id,role) "
            "values (?,?,?)",
            (derived_id, input_id, role),
        )
        self.conn.commit()

    def open_conflict(
        self, company_id: int, metric_key: str, period: str,
        member_ids: list[int], suggested_winner_id: int, reason: str,
    ) -> int:
        cur = self.conn.execute(
            "insert into conflict(company_id,metric_key,period,suggested_winner_id,suggestion_reason) "
            "values (?,?,?,?,?)",
            (company_id, metric_key, period, suggested_winner_id, reason),
        )
        cid = cur.lastrowid
        self.conn.executemany(
            "insert into conflict_member(conflict_id,observation_id) values (?,?)",
            [(cid, m) for m in member_ids],
        )
        self.conn.commit()
        return cid

    def resolve_conflict(self, conflict_id: int, winning_obs_id: int, reviewer: str) -> None:
        self.conn.execute(
            "update conflict set status='resolved', winning_observation_id=?, resolved_by=? where id=?",
            (winning_obs_id, reviewer, conflict_id),
        )
        # winner becomes canonical; the others are superseded (kept, not deleted).
        members = self.conn.execute(
            "select observation_id from conflict_member where conflict_id=?", (conflict_id,)
        ).fetchall()
        for m in members:
            status = "accepted" if m["observation_id"] == winning_obs_id else "superseded"
            self.conn.execute(
                "update metric_observation set status=? where id=?",
                (status, m["observation_id"]),
            )
        self.conn.execute(
            "update review_item set status='resolved' where conflict_id=?", (conflict_id,)
        )
        self.conn.commit()

    def add_review_item(
        self, reason: str, detail: str = "", observation_id: Optional[int] = None,
        conflict_id: Optional[int] = None,
    ) -> int:
        cur = self.conn.execute(
            "insert into review_item(observation_id,conflict_id,reason,detail,created_at) "
            "values (?,?,?,?,?)",
            (observation_id, conflict_id, reason, detail, _now()),
        )
        self.conn.commit()
        return cur.lastrowid

    def resolve_review_item(self, item_id: int) -> None:
        self.conn.execute(
            "update review_item set status='resolved' where id=?", (item_id,)
        )
        self.conn.commit()

    # ---- readers ----------------------------------------------------------
    def company(self, company_id: int) -> sqlite3.Row:
        return self.conn.execute("select * from company where id=?", (company_id,)).fetchone()

    def documents(self, deal_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select * from document where deal_id=? order by id", (deal_id,)
        ).fetchall()

    def observation(self, obs_id: int) -> sqlite3.Row:
        return self.conn.execute(
            "select * from metric_observation where id=?", (obs_id,)
        ).fetchone()

    def observations_for(self, company_id: int, metric_key: str, period: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select * from metric_observation where company_id=? and metric_key=? and period=? "
            "and status != 'rejected' order by id",
            (company_id, metric_key, period),
        ).fetchall()

    def metric_keys(self, company_id: int) -> list[tuple[str, str]]:
        rows = self.conn.execute(
            "select distinct metric_key, period from metric_observation where company_id=? "
            "order by metric_key, period",
            (company_id,),
        ).fetchall()
        return [(r["metric_key"], r["period"]) for r in rows]

    def accepted(self, company_id: int, metric_key: str, period: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "select * from metric_observation where company_id=? and metric_key=? and period=? "
            "and status='accepted' order by id desc limit 1",
            (company_id, metric_key, period),
        ).fetchone()

    def canonical_metrics(self, company_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select * from metric_observation where company_id=? and status='accepted' "
            "order by metric_key, period",
            (company_id,),
        ).fetchall()

    def open_conflicts(self, company_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select * from conflict where company_id=? and status='open' order by id",
            (company_id,),
        ).fetchall()

    def conflict_members(self, conflict_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select o.* from conflict_member m join metric_observation o "
            "on o.id=m.observation_id where m.conflict_id=? order by o.id",
            (conflict_id,),
        ).fetchall()

    def review_queue(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select * from review_item where status='open' order by id"
        ).fetchall()

    def derivation_inputs(self, derived_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "select d.role, o.* from derivation_input d join metric_observation o "
            "on o.id=d.input_observation_id where d.derived_observation_id=? order by d.rowid",
            (derived_id,),
        ).fetchall()

    @staticmethod
    def source_ref(row: sqlite3.Row) -> dict:
        return json.loads(row["source_ref"])
