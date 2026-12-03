"""One pipeline run: scrape -> read CRM -> match -> reconcile proposals with the ledger.

A run never writes to the CRM. It only reads the website and the CRM and
updates the local review queue. Writes happen in applier.py, one approved
proposal at a time.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import scraper
from .config import Config
from .crm import CRMClient
from .matcher import build_plan
from .store import Store


class PipelineAborted(RuntimeError):
    """A safety check failed. Nothing was proposed."""


@dataclass
class RunResult:
    run_id: int | None
    ok: bool
    stats: dict = field(default_factory=dict)
    error: str | None = None
    drafts: list = field(default_factory=list)

    def summary(self) -> str:
        if not self.ok:
            return f"run {self.run_id} FAILED: {self.error}"
        s, q = self.stats, self.stats.get("queue", {})
        lines = [
            f"run {self.run_id} ok",
            f"  website: {s.get('locations')} communities from {s.get('pages_crawled')} pages",
            f"  crm:     {s.get('accounts')} accounts, {s.get('operator_accounts')} under the operator parent",
            f"  matcher: {s.get('drafts')} changes needed {s.get('by_kind')}",
            f"  queue:   {q.get('new', 0)} new, {q.get('still_pending', 0)} still pending, "
            f"{q.get('already_applied', 0) + q.get('already_rejected', 0)} already decided (not re-proposed), "
            f"{q.get('superseded', 0)} superseded, {q.get('reopened', 0)} reopened",
        ]
        lines += [f"  warning: {w}" for w in s.get("warnings", [])]
        return "\n".join(lines)


def run_pipeline(config: Config, store: Store, *, crm: CRMClient | None = None, crawl=None,
                 trigger: str = "cli", dry_run: bool = False, today: str | None = None) -> RunResult:
    """Run once. With dry_run=True nothing is stored: the drafts are only returned."""
    run_id = None if dry_run else store.start_run(trigger)
    try:
        crawl = crawl or (lambda: scraper.crawl(config.site_base_url, delay=config.request_delay,
                                                max_pages=config.max_pages))
        snapshot = crawl()
        _check_scrape(snapshot, store, config)

        crm = crm or CRMClient(config.crm_api_base, config.crm_token)
        accounts = crm.list_accounts()
        contacts = crm.list_contacts()
        if not accounts:
            raise PipelineAborted("the CRM returned no accounts")

        today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        plan = build_plan(snapshot.locations, accounts, contacts, operator_name=config.operator_name, today=today)

        stats = dict(plan.stats, pages_crawled=snapshot.pages_crawled, warnings=snapshot.warnings,
                     directory_claimed=snapshot.directory_claimed, homepage_claimed=snapshot.homepage_claimed,
                     contacts=len(contacts))
        if dry_run:
            return RunResult(None, True, stats, drafts=plan.drafts)

        stats["queue"] = store.sync_proposals(plan.drafts, run_id)
        store.finish_run(
            run_id, status="ok", stats=stats,
            locations=[loc.to_dict() for loc in snapshot.locations],
            findings={"operator": {"account_id": plan.operator["account_id"], "name": plan.operator.get("name")},
                      "locations": plan.locations, "crm_only": plan.crm_only},
        )
        store.audit("run_finished", run_id=run_id, detail=stats["queue"])
        return RunResult(run_id, True, stats, drafts=plan.drafts)
    except Exception as exc:  # a failed run must be recorded and must leave the queue untouched
        message = f"{type(exc).__name__}: {exc}"
        if run_id is not None:
            store.finish_run(run_id, status="failed", error=message)
            store.audit("run_failed", run_id=run_id,
                        detail={"error": message, "trace": traceback.format_exc(limit=5)})
        return RunResult(run_id, False, error=message)


def _check_scrape(snapshot, store: Store, config: Config) -> None:
    """Refuse to continue on a scrape that looks broken.

    Without this, a site outage or redesign would make every operator account
    look "no longer on the website" and flood the queue with false flags.
    """
    found = len(snapshot.locations)
    if found == 0:
        raise PipelineAborted("the scraper found no communities on the website")
    previous = store.last_run(ok_only=True)
    if previous and previous.get("locations"):
        before = len(previous["locations"])
        if found < before * config.min_location_ratio:
            raise PipelineAborted(
                f"only {found} communities scraped, down from {before} on the last good run "
                f"(threshold {config.min_location_ratio:.0%}). Check the website before trusting this run."
            )
