"""Self-checks run at the end of every main-worker run. Problems go into the run's record, which the
site shows as a banner, so the engine reports its own faults instead of Hamilton finding them."""
from __future__ import annotations


def unread(db, below: float = 0.5) -> list[dict]:
    """Switched-on dealers whose stock list is known: how many items it holds and how many were ever read.
    Returns those read less than `below` (use 2 to list all)."""
    rows = db.q("""select s.name, x.total,
                          (select (t.checkpoint->>'likely_left')::int from engine.tasks t
                            where t.source_id = s.id and t.kind = 'sweep' and t.checkpoint ? 'likely_left'
                            order by t.updated_at desc limit 1) as likely_left, (select count(*) from engine.lots l where l.source_id = s.id) as n
                     from engine.sources s
                     join (select source_id, max(greatest(coalesce((checkpoint->>'total')::int, 0),
                                                          coalesce((result->>'total')::int, 0))) as total
                             from engine.tasks where kind = 'sweep' and updated_at > now() - interval '21 days'
                            group by source_id) x on x.source_id = s.id
                    where s.enabled and (s.adapter_config ? 'sitemap_index' or s.adapter_config ? 'sitemap_urls')
                    order by s.name""")
    return [r for r in rows if r["total"] and r["n"] < below * r["total"]]


WHY = (("robots.txt", "the site's rules for robots stopped it"), ("CAPTCHA", "the site showed a CAPTCHA"),
       ("429", "the site told it to slow down"), ("lease expired", "it never got to the end"))


def stopped(db) -> list[dict]:
    """Switched-on sources whose latest finished read did not get through (blocked, or given up on).
    Dealers on a shared platform are left out: being told to slow down is their normal state, and unread() lists them."""
    return db.q("""select name, why from (
                     select distinct on (s.id) s.name, t.state, coalesce(t.result->>'reason', t.last_error, '') as why
                       from engine.sources s join engine.tasks t on t.source_id = s.id
                      where s.enabled and not s.adapter_config ? 'platform' and t.kind in ('sweep', 'discover_sales')
                        and t.updated_at > now() - interval '7 days'
                        and t.state in ('done', 'blocked', 'dead') and not t.result ? 'superseded'
                        and not exists (select 1 from engine.tasks o      -- reading again since then, with items read
                                         where o.source_id = s.id and o.kind = t.kind and o.state in ('queued', 'leased')
                                           and o.updated_at > t.updated_at and jsonb_array_length(o.checkpoint->'done') > 0)
                      order by s.id, t.updated_at desc) x
                    where state <> 'done' order by name""")


def checks(db, stats: dict) -> list[dict]:
    out: list[dict] = []

    def add(level, msg):
        out.append({"level": level, "msg": msg})

    for r in db.q("""select name, gap_note from engine.sources
                      where not enabled and gap_note like 'adapter not verified%%'
                        and gap_note not like '%%disallowed by robots.txt%%'   -- off by the site's own rules, on purpose
                      order by name"""):
        add("warn", f"{r['name']} is switched off: {r['gap_note'][len('adapter not verified: '):][:140]}")
    for r in db.q("""select s.name from engine.sources s
                      where s.enabled and s.adapter <> 'email'
                        and not exists (select 1 from engine.tasks t where t.source_id = s.id
                                          and t.kind in ('sweep','discover_sales','enumerate_sale','name_search')
                                          and t.updated_at > now() - interval '30 hours'
                                          and (t.state = 'done' or t.checkpoint is not null))
                      order by s.name"""):
        add("warn", f"{r['name']} is switched on but nothing has been read from it in 30 hours")
    for r in db.q("""select s.name, count(*) n, min(left(t.last_error, 120)) err
                       from engine.tasks t join engine.sources s on s.id = t.source_id
                      where t.state = 'dead' and t.updated_at > now() - interval '24 hours'
                      group by s.name having count(*) >= 10 order by n desc"""):
        add("warn", f"{r['name']}: {r['n']} reads failed in 24 hours ({r['err']})")
    few = unread(db)
    if few:
        def note(r):        # the likeliest pages (a listed author, or says it is handwritten) are read first
            return "" if r["likely_left"] is None else (f"; {r['likely_left']:,} likely ones left" if r["likely_left"]
                                                        else "; the likely ones are all read")
        add("warn", "Mostly unread so far: " + ", ".join(
            f"{r['name']} ({r['n']:,} of {r['total']:,}{note(r)})" for r in few))
    for r in stopped(db):
        why = next((text for key, text in WHY if key in r["why"]), r["why"][:100] or "no reason recorded")
        add("warn", f"{r['name']}: the engine's last read did not finish ({why})")
    late = db.one("""select count(*) n, extract(epoch from now() - min(created_at)) / 3600 hrs
                       from engine.tasks where kind = 'classify' and state = 'queued'""")
    if late and late["n"] and late["hrs"] and late["hrs"] > 3:
        add("error", f"AI screening is behind: {late['n']} items waiting, oldest {late['hrs']:.0f} hours")
    mail = db.one("""select extract(epoch from now() - max(l.first_seen)) / 3600 hrs
                       from engine.lots l join engine.sources s on s.id = l.source_id where s.adapter = 'email'""")
    if mail and mail["hrs"] and mail["hrs"] > 24:
        add("warn", f"No new listings from the alerts inbox in {mail['hrs']:.0f} hours")
    alerts = stats.get("alerts") or {}
    if isinstance(alerts, dict) and alerts.get("error"):
        add("error", f"Alerts inbox could not be read: {alerts['error'][:120]}")
    if stats.get("ai_billing"):
        add("error", "AI screening is stopped: the Google AI (Gemini) account needs payment or more credit; "
                     "new items are waiting, not lost, and screening resumes once it is topped up")
    elif stats.get("ai_paused"):
        add("warn", "The AI screening allowance ran out during this run; screening resumes later")
    if stats.get("failed", 0) > 20:
        add("warn", f"{stats['failed']} tasks failed during this run")
    return out
