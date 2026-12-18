"""Command line entry point: `sca --help`."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any

import typer

from sca.agents.crm.adapters import AccountNotFoundError, SalesforceCRMAdapter
from sca.config import Settings, get_settings
from sca.runs.service import DecisionError, RunService, open_service
from sca.shared import aio
from sca.shared.llm import CassetteMissingError
from sca.shared.schemas import AccountProfile, Decision, Fact, RunRecord, RunStatus
from sca.shared.tracing import Tracer
from sca.storage.store import DatabaseUnavailableError

app = typer.Typer(no_args_is_help=True, help="Sales Context Intelligence Agent")


def _settings(crm: str | None, llm: str | None) -> Settings:
    overrides: dict[str, Any] = {}
    if crm:
        overrides["crm_mode"] = crm
    if llm:
        overrides["llm_mode"] = llm
    return Settings(**overrides)


def _with_service(
    settings: Settings, fn: Callable[[RunService], Awaitable[Any]], *, memory: bool = False
) -> Any:
    async def go() -> Any:
        async with open_service(settings, Tracer(settings), in_memory=memory) as svc:
            return await fn(svc)

    try:
        return aio.run(go())
    except CassetteMissingError as exc:
        typer.secho(f"{exc}\nUse --llm live (needs keys in .env) or run `make record`.", fg="red")
        raise typer.Exit(2) from exc
    except AccountNotFoundError as exc:
        typer.secho(f"Account {exc} not found in {settings.crm_mode} CRM.", fg="red")
        raise typer.Exit(2) from exc
    except DecisionError as exc:
        typer.secho(str(exc), fg="red")
        raise typer.Exit(2) from exc
    except (DatabaseUnavailableError, OSError) as exc:  # Postgres not reachable
        typer.secho(
            f"{exc}\nIs Postgres running (`make up`, then `docker compose ps`)? Does "
            "SCA_DATABASE_URL in .env match docker-compose.yml? Or use --memory.",
            fg="red",
        )
        raise typer.Exit(2) from exc


@app.command()
def analyse(
    account_key: str,
    crm: Annotated[str | None, typer.Option(help="mock | salesforce")] = None,
    llm: Annotated[str | None, typer.Option(help="live | record | replay")] = None,
    memory: Annotated[
        bool, typer.Option(help="in-memory store; no Postgres, no approvals")
    ] = False,
    as_of: Annotated[str | None, typer.Option(help="ISO time to score staleness against")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="print the full run JSON")] = False,
    verbose: Annotated[bool, typer.Option("-v")] = False,
) -> None:
    """Analyse one account end to end: profile, deal health, next action, proposals."""
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING)
    settings = _settings(crm, llm)
    when = datetime.fromisoformat(as_of) if as_of else None

    async def run(svc: RunService) -> tuple[RunRecord, int]:
        rec = await svc.start(account_key, as_of=when)
        return rec, len(await svc.proposals(rec.run_id))

    rec, n = _with_service(settings, run, memory=memory)
    if as_json:
        typer.echo(rec.model_dump_json(indent=2))
        return
    assert rec.profile is not None
    _print_profile(rec.profile)
    if rec.health:
        h = rec.health
        typer.echo(f"Deal health: {h.score}/100 ({h.band.value}, summary by {h.narrative_source})")
        for f in h.factors:
            typer.echo(f"  {f.points:+d}  {f.label}")
        typer.echo(f"  {h.summary}")
    if rec.next_action:
        a = rec.next_action
        typer.echo(f"\nNext action: {a.action}\n  why: {a.rationale}")
        typer.echo(f"  draft ({a.draft_source}, needs your approval to send): {a.draft_subject}")
    typer.echo(
        f"\nRun {rec.run_id}: {rec.status.value}"
        + (
            f", {n} proposal(s): `sca approve {rec.run_id} --all --reviewer <you>`"
            if rec.status == RunStatus.AWAITING_APPROVAL
            else ""
        )
    )
    if rec.trace_url:
        typer.echo(f"Trace: {rec.trace_url}")


@app.command()
def runs(pending: Annotated[bool, typer.Option(help="only awaiting approval")] = False) -> None:
    """List recent runs (Postgres)."""
    rows = _with_service(
        Settings(), lambda s: s.list_runs(RunStatus.AWAITING_APPROVAL if pending else None)
    )
    for r in rows:
        typer.echo(
            f"{r.run_id}  {r.account_key:8}  {r.status.value:18}  {r.updated_at:%Y-%m-%d %H:%M}"
        )


@app.command()
def approve(
    run_id: str,
    reviewer: Annotated[str, typer.Option(help="your name, recorded in the audit log")],
    all_: Annotated[bool, typer.Option("--all", help="approve every pending proposal")] = False,
    reject: Annotated[list[str] | None, typer.Option(help="proposal id to reject")] = None,
    edit: Annotated[
        list[str] | None, typer.Option(help="ID=VALUE: approve with a new value")
    ] = None,
    comment: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Decide every pending proposal of a run; approved ones are written to the CRM."""
    rejected, edits = set(reject or []), dict(e.split("=", 1) for e in (edit or []))

    async def go(svc: RunService) -> Any:
        pending = [p for p in await svc.proposals(run_id) if p.status == "pending"]
        if not all_ and not rejected and not edits:
            for p in pending:
                u = p.proposal
                typer.echo(
                    f"{p.id}: {u.sobject}.{u.field} {u.old!r} -> {u.new!r} "
                    f'(conf {u.confidence:.2f}) "{u.evidence[0].quote}"'
                )
            typer.echo("Pass --all, or --reject ID / --edit ID=VALUE for each one.")
            return None
        decisions = [
            Decision(
                proposal_id=p.id,
                decision="reject" if p.id in rejected else "approve",
                new_value=edits.get(p.id),
                reviewer=reviewer,
                comment=comment,
            )
            for p in pending
        ]
        await svc.decide(run_id, decisions)
        return await svc.proposals(run_id)

    result = _with_service(Settings(), go)
    for p in result or []:
        typer.echo(f"{p.id}: {p.status.value}  {p.result_note or ''}")


@app.command()
def audit(run_id: str) -> None:
    """Print the append-only audit trail of a run."""
    for e in _with_service(Settings(), lambda s: s.audit(run_id)):
        typer.echo(f"{e.at:%Y-%m-%d %H:%M:%S}  {e.actor:22} {e.action:22} {json.dumps(e.detail)}")


@app.command("gmail-auth")
def gmail_auth() -> None:
    """One-time Google sign-in for Gmail (read-only); saves a refresh token under .secrets/."""
    from sca.agents.email_extraction.gmail import run_oauth_flow

    s = get_settings()
    if not s.gmail_client_secrets.exists():
        typer.secho(
            f"Put your OAuth client JSON at {s.gmail_client_secrets} first "
            "(Google Cloud console -> Credentials -> OAuth client ID -> Desktop app).",
            fg="red",
        )
        raise typer.Exit(2)
    run_oauth_flow(s.gmail_client_secrets, s.gmail_token_file)
    typer.echo(f"saved {s.gmail_token_file} (keep it out of git)")


def _bus(s: Settings) -> Any:
    from sca.events.bus import build_bus

    return build_bus(s.event_bus, s.gcp_project, s.pubsub_topic, s.pubsub_subscription)


@app.command()
def trigger(account_key: str) -> None:
    """Publish a manual event for an account (the worker picks it up)."""
    from sca.events.bus import AccountEvent

    s = get_settings()
    if s.event_bus == "memory":
        typer.secho(
            "SCA_EVENT_BUS=memory only lives inside one process, so a separate worker would "
            "never see this event. Start the Pub/Sub emulator (`make pubsub`) and set "
            "SCA_EVENT_BUS=pubsub and PUBSUB_EMULATOR_HOST=localhost:8085.",
            fg="red",
            err=True,
        )
        raise typer.Exit(1)
    aio.run(_bus(s).publish(AccountEvent(kind="manual", account_key=account_key)))
    typer.echo(f"published manual event for {account_key} on {s.event_bus}")


@app.command()
def worker(once: Annotated[bool, typer.Option(help="process one batch and exit")] = False) -> None:
    """Consume account events and start runs (debounced per account)."""
    from datetime import timedelta

    from sca.agents.crm.adapters import build_crm_adapter
    from sca.events.worker import EventWorker

    logging.basicConfig(level=logging.INFO)
    s = get_settings()

    async def go(svc: RunService) -> None:
        w = EventWorker(
            _bus(s), svc, build_crm_adapter(s), timedelta(minutes=s.run_debounce_minutes)
        )
        if once:
            for o in await w.process_once():
                typer.echo(
                    f"{o.event_id[:8]}  {o.account_key or '-':8}  {o.action}  {o.run_id or ''}"
                )
        else:
            await w.run_forever()

    _with_service(s, go)


@app.command()
def watch(
    gmail: Annotated[bool, typer.Option(help="poll Gmail history")] = False,
    salesforce: Annotated[bool, typer.Option(help="poll Salesforce opportunity changes")] = False,
    interval: Annotated[int, typer.Option(help="seconds between polls")] = 60,
    once: Annotated[bool, typer.Option(help="poll once and exit")] = False,
) -> None:
    """Turn Gmail / Salesforce changes into account events."""
    import asyncio as _asyncio

    from sca.agents.email_extraction.gmail import GmailEmailSource
    from sca.events.watchers import GmailWatcher, SalesforceWatcher

    logging.basicConfig(level=logging.INFO)
    s = get_settings()
    if not (gmail or salesforce):
        typer.secho("choose --gmail and/or --salesforce", fg="red")
        raise typer.Exit(2)

    async def go(svc: RunService) -> None:
        bus, store = _bus(s), svc.deps.store
        watchers: list[Any] = []
        if gmail:
            watchers.append(
                GmailWatcher(GmailEmailSource(s.gmail_token_file), bus, store, s.seller_domain)
            )
        if salesforce:
            watchers.append(
                SalesforceWatcher(
                    SalesforceCRMAdapter(s.model_copy(update={"crm_mode": "salesforce"})),
                    bus,
                    store,
                )
            )
        while True:
            for w in watchers:
                try:
                    n = await w.poll()
                except Exception:  # one failing source must not stop the other
                    logging.getLogger("sca.watch").exception("%s poll failed", type(w).__name__)
                    if once:
                        raise
                    continue
                typer.echo(f"{type(w).__name__}: {n} event(s) published")
            if once:
                return
            await _asyncio.sleep(interval)

    _with_service(s, go)


@app.command("gen-data")
def gen_data(seed: int = 7) -> None:
    """Regenerate the synthetic golden set (CRM fixtures + threads + labels)."""
    from sca.synthetic.generator import generate

    paths = generate(get_settings().golden_dir, seed=seed)
    typer.echo(f"wrote {len(paths)} accounts to {paths[0].parent}")


@app.command("seed-salesforce")
def seed_salesforce(
    yes: Annotated[bool, typer.Option("--yes", help="confirm writing to the org")] = False,
) -> None:
    """Create the golden-set accounts in your Developer Edition org. Idempotent."""
    settings = Settings(crm_mode="salesforce")
    if not yes:
        typer.echo(f"This writes 15 accounts to {settings.sf_domain}. Re-run with --yes.")
        raise typer.Exit(1)
    sf = SalesforceCRMAdapter(settings)
    existing = set(sf.list_account_keys())
    created = 0
    for path in sorted(settings.golden_dir.glob("ACC-*.json")):
        crm = json.loads(path.read_text())["crm"]
        a, o = crm["account"], crm["opportunity"]
        if a["key"] in existing:
            continue
        acc_id = sf.create(
            "Account",
            {
                "Name": a["name"],
                "AccountNumber": a["key"],
                "Industry": a["industry"],
                "Website": a["domain"],
            },
        )
        for c in crm["contacts"]:
            first, last = c["name"].split(" ", 1)
            sf.create(
                "Contact",
                {
                    "AccountId": acc_id,
                    "FirstName": first,
                    "LastName": last,
                    "Title": c["title"],
                    "Email": c["email"],
                },
            )
        opp: dict[str, Any] = {
            "AccountId": acc_id,
            "Name": o["name"],
            "StageName": "Proposal/Price Quote",
            "CloseDate": o["close_date"],
            "NextStep": o["next_step"],
        }
        if o["amount"] is not None:
            opp["Amount"] = o["amount"]
        sf.create("Opportunity", opp)
        created += 1
    typer.echo(f"created {created} accounts, skipped {len(existing)} already present")


def _fmt(f: Fact) -> str:
    v = f.value
    shown = v.model_dump(exclude_none=True) if hasattr(v, "model_dump") else v
    return f'{shown}  [conf {f.confidence:.2f}]  "{f.evidence[0].quote}"'


def _print_profile(p: AccountProfile) -> None:
    opp = p.opportunity
    typer.echo(f"\n{p.account.name} ({p.account.key})  run {p.run_id}")
    if opp:
        typer.echo(
            f"  Opportunity: {opp.name} | {opp.stage} | {opp.amount} | close {opp.close_date}"
        )
    for label, facts in (
        ("Requirements", p.requirements),
        ("Buying signals", p.buying_signals),
        ("Decision-makers", p.decision_makers),
        ("Risks", p.risks),
    ):
        typer.echo(f"\n{label}:")
        for f in facts:
            typer.echo(f"  - {_fmt(f)}")
    typer.echo(f"\nBudget:   {_fmt(p.budget) if p.budget else '-'}")
    typer.echo(f"Timeline: {_fmt(p.timeline) if p.timeline else '-'}")
    typer.echo(f"\nConfirmed: {', '.join(p.confirmed_fields) or '-'}")
    typer.echo("Discrepancies:")
    for d in p.discrepancies:
        typer.echo(f"  - [{d.rule_id}] {d.field} {d.status}: {d.note}")
    typer.echo("Proposed updates (awaiting approval):")
    for u in p.proposed_updates:
        typer.echo(f"  - {u.sobject}.{u.field}: {u.old} -> {u.new}  [conf {u.confidence:.2f}]")
    typer.echo(f"Open questions: {p.open_questions or '-'}\n")


if __name__ == "__main__":
    app()
