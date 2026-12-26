"""Database access. The worker logs in as the limited mw_engine role through
Supabase's session pooler (GitHub runners have no IPv6, so the direct host
won't work). If no host is given, the pooler region is found automatically."""
from __future__ import annotations

import json
import logging

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .settings import Settings

log = logging.getLogger("engine.db")

REGIONS = ["us-east-1", "us-east-2", "us-west-1", "us-west-2", "ca-central-1", "eu-west-1", "eu-west-2",
           "eu-west-3", "eu-central-1", "eu-central-2", "eu-north-1", "ap-south-1", "ap-southeast-1",
           "ap-southeast-2", "ap-northeast-1", "ap-northeast-2", "sa-east-1"]


def connect(s: Settings) -> psycopg.Connection:
    if s.database_url:
        return psycopg.connect(s.database_url, row_factory=dict_row, autocommit=True)
    if not s.db_password:
        raise SystemExit("MW_DB_PASSWORD is not set (GitHub: Settings > Secrets and variables > Actions).")
    user = f"{s.db_user}.{s.supabase_ref}"
    hosts = [s.db_host] if s.db_host else [f"{p}-{r}.pooler.supabase.com" for p in ("aws-0", "aws-1") for r in REGIONS]
    errors = []
    for host in hosts:
        try:
            conn = psycopg.connect(host=host, port=5432, dbname="postgres", user=user, password=s.db_password,
                                   sslmode="require", connect_timeout=8, row_factory=dict_row, autocommit=True)
            if not s.db_host:
                log.warning("Connected via %s — set MW_DB_HOST=%s to skip the search next time.", host, host)
            return conn
        except psycopg.OperationalError as e:
            msg = str(e).strip().splitlines()[0] if str(e) else type(e).__name__
            errors.append(f"{host}: {msg}")
            if "password authentication failed" in msg:
                break   # right region, wrong password: stop searching
    raise SystemExit("Could not connect to the database.\n" + "\n".join(errors[-5:]))


class DB:
    def __init__(self, conn: psycopg.Connection):
        self.conn = conn

    def q(self, sql: str, params=None) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def one(self, sql: str, params=None) -> dict | None:
        rows = self.q(sql, params)
        return rows[0] if rows else None

    # -- runs ---------------------------------------------------------------
    def run_start(self, runner: str) -> tuple[int, int | None]:
        legacy = None
        try:
            legacy = self.one("select engine.legacy_run_start(%s) as id",
                              (Jsonb({"engine": True, "runner": runner}),))["id"]
        except psycopg.Error as e:
            log.warning("could not write watch_runs: %s", e)
        rid = self.one("insert into engine.runs (runner, legacy_run_id) values (%s, %s) returning id",
                       (runner, legacy))["id"]
        return rid, legacy

    def run_finish(self, rid: int, legacy: int | None, status: str, stats: dict):
        self.q("update engine.runs set ended_at = now(), status = %s, stats = %s where id = %s",
               (status, Jsonb(stats), rid))
        if legacy:
            try:
                self.q("select engine.legacy_run_finish(%s, %s, %s)",
                       (legacy, "completed" if status == "ok" else status, Jsonb(stats)))
            except psycopg.Error as e:
                log.warning("could not finish watch_runs row: %s", e)

    # -- queue --------------------------------------------------------------
    def enqueue_cycle(self) -> dict:
        return self.one("select engine.enqueue_cycle() as r")["r"]

    def enqueue(self, key, kind, source_id=None, sale_id=None, author_id=None, payload=None, priority=100):
        self.q("select engine.enqueue(%s,%s,%s,%s,%s,%s,%s)",
               (key, kind, source_id, sale_id, author_id, Jsonb(payload or {}), priority))

    def lease(self, worker: str, classify: bool = True) -> dict | None:
        """Take the next task. Several workers run at once, so a site already being read by
        another worker is skipped: each site still gets one polite reader at a time. Sites on one
        shared platform (config "platform") count as one site here, and so do several sources that
        read one website (config "one_reader").
        Only the main worker (classify=True) does AI screening, to stay inside the AI rate limit."""
        with self.conn.transaction():
            self.q("select pg_advisory_xact_lock(424242)")
            self.q("""update engine.tasks
                         set state = case when attempts >= max_attempts then 'dead' else 'queued' end,
                             last_error = coalesce(last_error, '') || ' [lease expired]',
                             lease_until = null, leased_by = null, updated_at = now()
                       where state = 'leased' and lease_until < now()""")
            return self.one("""
                update engine.tasks t
                   set state = 'leased', attempts = t.attempts + 1, leased_by = %(w)s,
                       lease_until = now() + interval '15 minutes', updated_at = now()
                 where t.id = (
                   select q.id from engine.tasks q
                    where q.state = 'queued' and q.not_before <= now()
                      and (%(c)s or q.kind <> 'classify')
                      and (q.kind = 'classify' or q.source_id is null or not exists (
                            select 1 from engine.tasks l join engine.sources ls on ls.id = l.source_id
                             where l.state = 'leased' and l.kind <> 'classify' and l.leased_by <> %(w)s
                               and (l.source_id = q.source_id
                                    or coalesce(ls.adapter_config->>'platform', ls.adapter_config->>'one_reader')
                                       = (select coalesce(qs.adapter_config->>'platform', qs.adapter_config->>'one_reader')
                                            from engine.sources qs where qs.id = q.source_id))))
                    order by q.priority, q.not_before, q.id
                    for update skip locked limit 1)
                returning t.*""", {"w": worker, "c": classify})

    def checkpoint(self, task_id: int, cp: dict):
        self.q("select engine.checkpoint_task(%s, %s)", (task_id, Jsonb(cp)))

    def complete(self, task_id: int, outcome: str, result: dict):
        self.q("select engine.complete_task(%s, %s, %s)", (task_id, outcome, Jsonb(result)))

    def resume_sweep(self, source: str) -> int:
        """Queue today's stopped read of a source again, from a fresh stock list. Returns how many (0 or 1)."""
        return len(self.q("""update engine.tasks t set state = 'queued', attempts = 0, not_before = now(), outcome = null,
                                    checkpoint = '{}', result = '{}', updated_at = now()
                               from engine.sources s
                              where s.id = t.source_id and s.name = %s and s.enabled and t.kind = 'sweep'
                                and t.state in ('blocked', 'dead') and t.cycle_date = engine.cycle_date()
                             returning t.id""", (source,)))

    def fail(self, task_id: int, error: str, retryable: bool = True):
        self.q("select engine.fail_task(%s, %s, %s)", (task_id, error, retryable))

    def release(self, task_id: int):
        self.q("select engine.release_task(%s)", (task_id,))

    # -- registry -------------------------------------------------------------
    def authors(self) -> list[dict]:
        return self.q("select id, name, aliases, tier from engine.authors where active")

    def source(self, sid: int) -> dict:
        return self.one("select * from engine.sources where id = %s", (sid,))

    def sale(self, sale_id: int) -> dict:
        return self.one("select * from engine.sales where id = %s", (sale_id,))

    def upsert_sale(self, source_id: int, s) -> tuple[int, bool]:
        r = self.one("""insert into engine.sales (source_id, external_id, title, url, closes_at)
                        values (%s,%s,%s,%s,%s)
                        on conflict (source_id, external_id) do update
                          set title = coalesce(excluded.title, engine.sales.title),
                              url = excluded.url,
                              closes_at = coalesce(excluded.closes_at, engine.sales.closes_at)
                        returning id, (xmax = 0) as inserted""",
                     (source_id, s.external_id, s.title, s.url, s.closes_at))
        return r["id"], r["inserted"]

    def set_sale_enum(self, sale_id: int, status: str, reason: str | None, stated: int | None = None,
                      closes_at=None):
        self.q("""update engine.sales set enum_status = %s, enum_reason = %s, enum_at = now(),
                     stated_lot_count = coalesce(%s, stated_lot_count),
                     closes_at = coalesce(%s, closes_at) where id = %s""",
               (status, reason, stated, closes_at, sale_id))

    # -- lots -------------------------------------------------------------------
    def upsert_lot(self, source_id: int, sale_id: int | None, lot, thash: str) -> dict:
        """Insert or refresh a lot. If its text changed, it is re-screened."""
        for f in ("title", "description", "price"):     # Postgres refuses text holding a NUL character
            if isinstance(getattr(lot, f), str):
                setattr(lot, f, getattr(lot, f).replace("\x00", ""))
        return self.one("""
          insert into engine.lots (source_id, sale_id, external_id, url, title, description, price,
                                   closes_at, availability, text_hash)
          values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
          on conflict (source_id, external_id) do update set
            sale_id = coalesce(excluded.sale_id, engine.lots.sale_id),
            url = coalesce(excluded.url, engine.lots.url),
            title = excluded.title,
            description = case when excluded.text_hash = engine.lots.text_hash
                               then engine.lots.description else excluded.description end,
            price = excluded.price,
            closes_at = coalesce(excluded.closes_at, engine.lots.closes_at),
            availability = excluded.availability,
            last_seen = now(),
            stage = case when excluded.text_hash = engine.lots.text_hash then engine.lots.stage else 'seen' end,
            text_hash = excluded.text_hash
          returning id, stage, verdict, manuscript_id, availability, (xmax = 0) as inserted""",
            (source_id, sale_id, lot.external_id, lot.url, lot.title, lot.description, lot.price,
             lot.closes_at, lot.availability, thash))

    def set_screen(self, lot_id: int, stage: str, hits: dict):
        self.q("update engine.lots set stage = %s, screen_hits = %s where id = %s", (stage, Jsonb(hits), lot_id))

    def lot(self, lot_id: int) -> dict:
        return self.one("""select l.*, s.name as source_name from engine.lots l
                           join engine.sources s on s.id = l.source_id where l.id = %s""", (lot_id,))

    def set_verdict(self, lot_id: int, verdict: str, detail: dict, model: str, prompt_version: str,
                    stage: str = "classified"):
        self.q("""update engine.lots set stage = %s, verdict = %s, verdict_detail = %s, model = %s,
                    prompt_version = %s, classified_at = now() where id = %s""",
               (stage, verdict, Jsonb(detail), model, prompt_version, lot_id))

    def update_lot_description(self, lot_id: int, desc: str):
        self.q("update engine.lots set description = %s where id = %s", (desc, lot_id))

    # -- production bridge -----------------------------------------------------
    def inventory(self, mail: bool = False) -> list[dict]:
        """Everything on the site. Emails kept for Hamilton (dealer replies, unread emails) sit in the same
        table but are not manuscripts: they are left out unless mail=True, which returns only them."""
        from .mailread import MAIL_STATUSES
        return [r for r in self.q("select * from engine.inventory()") if (r["status"] in MAIL_STATUSES) == mail]

    def publish(self, row: dict) -> tuple[str, bool]:
        r = self.one("select * from engine.publish_manuscript(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (row["id"], row["author"], row["description"], row["listing_url"], row.get("seller"),
                      row.get("price"), row.get("closes_at"), row.get("status"), Jsonb(row.get("evidence") or {})))
        return r["manuscript_id"], r["inserted"]

    def get_manuscript(self, mid: str) -> dict | None:
        return self.one("select * from engine.get_manuscript(%s)", (mid,))

    def config(self) -> dict:
        return self.one("select * from engine.config")

    def log_publish(self, lot_id, mid, action, run_id, detail):
        self.q("insert into engine.publish_log (lot_id, manuscript_id, action, run_id, detail) values (%s,%s,%s,%s,%s)",
               (lot_id, mid, action, run_id, Jsonb(detail)))
        if action != "verify_failed":
            self.q("update engine.lots set manuscript_id = %s where id = %s", (mid, lot_id))

    def sync_coverage(self) -> int:
        return self.one("select engine.sync_legacy_coverage() as n")["n"]


def dumps(x) -> str:
    return json.dumps(x, default=str)
