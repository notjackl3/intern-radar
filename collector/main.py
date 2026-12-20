#!/usr/bin/env python3
"""intern-radar — poll job sources at the origin, report only what's new.

    python -m collector.main            # normal run
    python -m collector.main --dry-run  # no state written, no notifications
    python -m collector.main --seed     # record everything as already-seen
"""
from __future__ import annotations

import argparse
import json
import logging
import pathlib
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import yaml

from . import adapters, filters, notify

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
SEEN = STATE / "seen.json"
NEW = STATE / "new.json"
FEED = STATE / "feed.json"
# id -> ISO timestamp of the run that FIRST saw this posting.
#
# Workday — 60% of the Canadian intern market, and every bank on the watchlist
# — publishes `postedOn` only as a localised display string ("Posted 3 Days
# Ago"), so `posted_at` is None for all of it. That made any time filter in the
# bot silently useless for those roles: `/search hours:72` was hiding 35 of 150
# Canadian intern roles, including every CIBC and TD posting, with no way to
# judge them.
#
# We already know when a posting appeared — the collector diffs against
# seen.json every 20 minutes and has done since the start — it was simply
# thrown away. Recording it turns "date unknown" into "first seen 6h ago",
# which is what a job alert actually needs.
FIRSTSEEN = STATE / "first_seen.json"

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("radar")


def load_yaml(name):
    return yaml.safe_load((ROOT / name).read_text())


# Which tier a source belongs to when the watchlist doesn't say.
#   fast — one GET returns the whole board. Cheap enough to hit every 20 min.
#   full — needs paging (Workday: 20 results/page) or a large download.
DEFAULT_TIER = {
    "greenhouse": "fast", "lever": "fast", "ashby": "fast",
    "smartrecruiters": "full", "workday": "full",
}


def _tier_of(entry) -> str:
    return entry.get("tier") or DEFAULT_TIER.get(entry["ats"], "full")


def _fetch(entry) -> tuple[str, list[dict] | None, str | None]:
    ats, name = entry["ats"], entry["name"]
    try:
        if ats == "workday":
            gen = adapters.workday(name, entry["tenant"], entry["shard"], entry["site"])
        elif ats in adapters.ATS:
            gen = adapters.ATS[ats](name, entry["token"])
        else:
            return name, None, f"unknown ats {ats!r}"
        return name, list(gen), None
    except Exception as e:
        return name, None, str(e)


def collect(watchlist, cfg, tier: str) -> list[dict]:
    """tier 'fast' polls only the single-GET boards. tier 'full' polls
    everything, including the paged ones and the broad sweeps."""
    entries = [e for e in watchlist.get("companies", [])
               if tier == "full" or _tier_of(e) == "fast"]
    jobs, errors = [], []

    # Concurrency is across HOSTS — adapters.py holds a per-host lock and a
    # 1.2s per-host delay, so no single employer ever sees parallel requests.
    workers = min(int(cfg.get("max_workers", 8)), max(1, len(entries)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch, e): e for e in entries}
        for fut in as_completed(futures):
            name, got, err = fut.result()
            if err:
                errors.append(f"{name}: {err}")
                log.warning("FAILED %-34s %s", name[:34], err)
            else:
                jobs.extend(got)
                log.info("%-34s %4d roles", name[:34], len(got))

    if tier == "full":
        for name, fn in (("simplify", adapters.simplify),
                         ("simplify_newgrad", adapters.simplify_newgrad),
                         ("hiring.cafe", adapters.hiringcafe)):
            if not cfg.get("sources", {}).get(name, True):
                continue
            try:
                got = list(fn())
                jobs.extend(got)
                log.info("%-34s %4d roles  (broad sweep)", name, len(got))
            except Exception as e:
                errors.append(f"{name}: {e}")
                log.warning("FAILED %s: %s", name, e)

    if errors:
        log.warning("%d source(s) failed this run", len(errors))
    return jobs


def seen_keys(job) -> set[str]:
    """What seen.json records for a posting: its id, plus a key for its URL.

    The same req often reaches the feed from two sources with two ids — the
    Workday board and the Simplify sweep both list it. apply_filters keeps one
    copy per URL, but which source wins can change from run to run (the big
    Workday boards are only covered by keyword probes, so a role is in one run
    and missing from the next). Keyed on the id alone, a role first alerted
    under Simplify's id was alerted again the day the Workday copy took over.
    """
    keys = {job["id"]}
    url = (job.get("url") or "").split("?")[0]
    if url:
        keys.add("url:" + adapters._stable_id(url))
    return keys


def stamp_first_seen(matched, new, first_seen: dict, now_iso: str,
                     *, skip: bool = False) -> dict:
    """Record when each posting was first observed, and attach it to the jobs.

    Mutates `first_seen` and the job dicts in `matched`, and returns the map.

    `skip` is for a seed or first run: those mark the entire currently-open
    board as already-seen, so stamping them would brand several thousand
    long-open postings with today's date. An absent stamp is the honest answer
    — the bot reads it as "unknown" and behaves exactly as it did before.
    """
    if not skip:
        for j in new:
            # setdefault, never assignment: a posting that is somehow re-listed
            # as new must keep the date we FIRST saw it, not the latest one.
            first_seen.setdefault(j["id"], now_iso)
    for j in matched:
        fs = first_seen.get(j["id"])
        if fs:
            j["first_seen"] = fs
    return first_seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--seed", action="store_true",
                    help="mark everything currently open as already-seen")
    ap.add_argument("--tier", choices=["fast", "full"], default="full",
                    help="fast = single-GET boards only; full = everything")
    args = ap.parse_args()

    cfg = load_yaml("config.yml")
    watchlist = load_yaml("watchlist.yml")
    STATE.mkdir(exist_ok=True)

    t0 = datetime.now(timezone.utc)
    raw = collect(watchlist, cfg, args.tier)
    matched = filters.apply_filters(raw, cfg)
    elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
    log.info("[%s tier] %d raw → %d matched, in %.0fs",
             args.tier, len(raw), len(matched), elapsed)

    seen = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()
    first_run = not SEEN.exists()

    new = [j for j in matched if not (seen_keys(j) & seen)]
    new.sort(key=lambda j: (j.get("posted_at") or "", j["company"]), reverse=True)

    # Stamp ONLY genuinely-new ids. The ~3,600 postings already in seen.json
    # when this shipped deliberately get no stamp: backdating them to "now"
    # would make every long-open bank role look brand new and fire a wall of
    # alerts, and inventing an earlier date would be a lie. They stay undated
    # and behave exactly as before; the feed heals itself as postings turn over.
    now_iso = datetime.now(timezone.utc).isoformat()
    first_seen = {}
    if FIRSTSEEN.exists():
        try:
            first_seen = json.loads(FIRSTSEEN.read_text())
        except Exception as e:
            log.warning("first_seen.json unreadable (%s) — starting fresh", e)
    stamp_first_seen(matched, new, first_seen, now_iso,
                     skip=bool(args.seed or first_run))

    stamp = datetime.now(timezone.utc).strftime("%d %b %H:%M UTC") + f" · {args.tier}"

    if args.dry_run:
        log.info("DRY RUN — %d new", len(new))
        for j in new[:25]:
            print(f"  {j['company'][:28]:30} {j['title'][:52]:54} {j['location'][:28]}")
        return 0

    SEEN.write_text(json.dumps(
        sorted(seen.union(*(seen_keys(j) for j in matched))), indent=0))
    NEW.write_text(json.dumps(new, indent=2))
    # Prune to what is currently open, so this file stays the size of the feed
    # (~1,600) instead of growing with every posting ever seen. A role that
    # closes and reopens gets a fresh id anyway, so it would be "new" again
    # regardless of what we kept here.
    #
    # A `fast` run only polls the single-GET boards, so it must NOT prune —
    # it would drop the stamps of every Workday posting it didn't look at,
    # which is precisely the data this file exists to hold.
    if args.tier == "full":
        open_ids = {j["id"] for j in matched}
        first_seen = {k: v for k, v in first_seen.items() if k in open_ids}
    FIRSTSEEN.write_text(json.dumps(first_seen, indent=0, sort_keys=True))
    # feed.json is "everything currently open". Only a full run sees
    # everything, so a fast run must not overwrite it with its subset.
    if args.tier == "full":
        FEED.write_text(json.dumps(
            {"generated_at": datetime.now(timezone.utc).isoformat(),
             "open_count": len(matched), "new_count": len(new),
             "tier": args.tier, "jobs": matched}, indent=2))

    if args.seed or first_run:
        log.info("seeded %d currently-open roles — alerts start from the next run",
                 len(matched))
        return 0

    notify.send(new, stamp, cfg)
    log.info("done — %d new, %d open, %d ids tracked", len(new), len(matched), len(seen) + len(new))
    return 0


if __name__ == "__main__":
    sys.exit(main())
