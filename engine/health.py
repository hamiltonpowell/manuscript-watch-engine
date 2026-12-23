"""Self-checks run at the end of every main-worker run. Problems go into the run's record, which the
site shows as a banner, so the engine reports its own faults instead of Hamilton finding them."""
from __future__ import annotations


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
