"""Applies a reviewer's decision. This is the only module that writes to the CRM.

Before every write the account is re-read and checked against what the reviewer
saw (the op's `expect` values). If the CRM moved on since the proposal was
drafted, nothing is written and the reviewer is told to re-run the pipeline.

The billing SOP is enforced here a second time, independently of the matcher:
no code path can change the parent of, or deactivate, an account that has
revenue history and outstanding AR.
"""

from __future__ import annotations

from .crm import MUTABLE_FIELDS, CRMClient, CRMError
from .matcher import INACTIVE, NEW_REF, is_retired, same_site_accounts, sop_blocked
from .store import OPEN_STATUSES, Store, now


class NotOpen(RuntimeError):
    """The proposal was already decided."""


class Stale(RuntimeError):
    """The CRM no longer matches the evidence the proposal was built on."""


class SOPViolation(RuntimeError):
    """The write would break the billing SOP."""


class ApplyError(RuntimeError):
    """The CRM accepted a call but the result is not what was asked for."""


def _same(a, b) -> bool:
    return (a if a is not None else "") == (b if b is not None else "")


def _open(store: Store, proposal_id: int) -> dict:
    proposal = store.get(proposal_id)
    if proposal is None:
        raise KeyError(f"no proposal #{proposal_id}")
    if proposal["status"] not in OPEN_STATUSES:
        raise NotOpen(f"proposal #{proposal_id} is already {proposal['status']}")
    return proposal


def reject(store: Store, proposal_id: int, *, reviewer: str, note: str = "") -> dict:
    proposal = _open(store, proposal_id)
    store.update(proposal_id, status="rejected", decided_at=now(), decided_by=reviewer, decision_note=note)
    store.audit("rejected", proposal_id=proposal_id, detail={"by": reviewer, "note": note})
    return {"ok": True, "status": "rejected", "title": proposal["title"]}


def reopen(store: Store, proposal_id: int, *, reviewer: str) -> dict:
    proposal = store.get(proposal_id)
    if proposal is None:
        raise KeyError(f"no proposal #{proposal_id}")
    if proposal["status"] != "rejected":
        raise NotOpen("only a rejected proposal can be reopened")
    store.update(proposal_id, status="pending", decided_at=None, decided_by=None, decision_note=None, error=None)
    store.audit("reopened", proposal_id=proposal_id, detail={"by": reviewer})
    return {"ok": True, "status": "pending", "title": proposal["title"]}


def approve(store: Store, crm: CRMClient, proposal_id: int, *, reviewer: str, note: str = "") -> dict:
    """Write one approved proposal to the CRM. Returns {'ok': bool, 'status': ..., 'error': ...}."""
    proposal = _open(store, proposal_id)
    store.audit("approved", proposal_id=proposal_id, detail={"by": reviewer, "note": note})

    progress = (proposal.get("result") or {}) if proposal["status"] == "failed" else {}
    steps: list[dict] = list(progress.get("steps", []))
    refs: dict[str, str] = dict(progress.get("refs", {}))

    def checkpoint() -> None:
        store.update(proposal_id, result={"steps": steps, "refs": refs})

    decision = {"decided_at": now(), "decided_by": reviewer, "decision_note": note}
    try:
        for index, op in enumerate(proposal["ops"]):
            if index < len(steps):
                continue  # completed on an earlier attempt
            if op["op"] == "create":
                step = _create(store, crm, proposal_id, op, refs, checkpoint)
            else:
                step = _patch(store, crm, proposal_id, op, refs)
            steps.append(step)
            checkpoint()
    except Stale as exc:
        message = f"Not applied: {exc} Re-run the pipeline to refresh this proposal."
        if steps:  # part of it is already written, so it must stay visible as failed
            store.update(proposal_id, status="failed", error=message, **decision)
        else:
            store.update(proposal_id, error=message)
        store.audit("stale", proposal_id=proposal_id, detail={"error": str(exc)})
        return {"ok": False, "status": "failed" if steps else "pending", "error": message}
    except (CRMError, SOPViolation, ApplyError) as exc:
        message = f"{type(exc).__name__}: {exc}"
        store.update(proposal_id, status="failed", error=message, **decision)
        store.audit("failed", proposal_id=proposal_id, detail={"error": message})
        return {"ok": False, "status": "failed", "error": message}

    store.update(proposal_id, status="applied", error=None, **decision)
    store.audit("applied", proposal_id=proposal_id, detail={"by": reviewer, "refs": refs})
    closed = []
    if proposal.get("exclusive_group"):
        for sibling in store.open_in_exclusive_group(proposal["exclusive_group"], proposal_id):
            store.update(sibling["id"], status="superseded", decision_note=f"alternative #{proposal_id} was approved")
            store.audit("superseded", proposal_id=sibling["id"],
                        detail={"reason": f"alternative #{proposal_id} was approved"})
            closed.append(sibling["id"])
    accounts = [step["account_id"] for step in steps]
    return {"ok": True, "status": "applied", "title": proposal["title"], "accounts": accounts,
            "closed_alternatives": closed}


# --------------------------------------------------------------------------- operations

def _patch(store: Store, crm: CRMClient, proposal_id: int, op: dict, refs: dict) -> dict:
    account_id = refs.get(op["account_id"], op["account_id"])
    current = crm.get_account(account_id)

    drift = {key: {"expected": want, "found": current.get(key)}
             for key, want in (op.get("expect") or {}).items() if not _same(current.get(key), want)}
    if drift:
        details = ", ".join(f"{k} was {v['expected']!r}, is now {v['found']!r}" for k, v in drift.items())
        raise Stale(f"account {account_id} changed since this was proposed ({details}).")

    fields = {key: (refs.get(value, value) if isinstance(value, str) else value)
              for key, value in op["fields"].items()}
    if NEW_REF in fields.values():
        raise ApplyError("the account this step depends on has not been created yet")

    if sop_blocked(current):
        if "parent_id" in fields and not _same(fields["parent_id"], current.get("parent_id")):
            raise SOPViolation(f"account {account_id} has revenue history and outstanding AR; its parent must not "
                               "change (billing SOP).")
        if fields.get("status") == INACTIVE or fields.get("duplicate_of_account"):
            raise SOPViolation(f"account {account_id} has revenue history and outstanding AR; it must be preserved, "
                               "not deactivated (billing SOP).")

    if "note" in fields:
        existing = (current.get("note") or "").strip()
        if fields["note"] in existing:
            del fields["note"]
        elif existing:
            fields["note"] = existing + "\n" + fields["note"]

    to_send = {key: value for key, value in fields.items() if not _same(current.get(key), value)}
    if to_send:
        response = crm.update_account(account_id, to_send)
        store.audit("api_call", proposal_id=proposal_id,
                    detail={"method": "PATCH", "path": f"/accounts/{account_id}", "body": to_send,
                            "response": response})
        after = crm.get_account(account_id)
        wrong = {key: after.get(key) for key, value in to_send.items() if not _same(after.get(key), value)}
        if wrong:
            raise ApplyError(f"PATCH on {account_id} was accepted but these fields did not take: {wrong}")
    return {"op": "patch", "account_id": account_id, "sent": to_send,
            "before": {key: current.get(key) for key in to_send}}


def _find_existing(crm: CRMClient, dedupe: dict) -> dict | None:
    """An account for this address that already sits under the target parent (so we never create it twice)."""
    if not dedupe:
        return None
    matches = [a for a in crm.list_accounts()
               if _same(a.get("parent_id"), dedupe.get("parent_id")) and not is_retired(a)
               and same_site_accounts(a, dedupe)]
    matches.sort(key=lambda a: a["account_id"])
    return matches[0] if matches else None


def _create(store: Store, crm: CRMClient, proposal_id: int, op: dict, refs: dict, checkpoint) -> dict:
    fields = dict(op["fields"])
    ref = op.get("ref", NEW_REF)
    existing = _find_existing(crm, op.get("dedupe") or {})
    adopted = existing is not None
    if adopted:
        new_id = existing["account_id"]
        store.audit("adopted_existing", proposal_id=proposal_id,
                    detail={"account_id": new_id, "reason": "an account for this address already exists under "
                                                            "the target parent; not creating another"})
    else:
        response = crm.create_account(fields)
        store.audit("api_call", proposal_id=proposal_id,
                    detail={"method": "POST", "path": "/accounts", "body": fields, "response": response})
        new_id = _extract_id(response)
        if not new_id:
            found = _find_existing(crm, op.get("dedupe") or {})
            new_id = found["account_id"] if found else None
        if not new_id:
            raise ApplyError("the CRM accepted the create but did not return an account id")
    refs[ref] = new_id
    checkpoint()

    if not adopted:
        after = crm.get_account(new_id)
        repair = {key: value for key, value in fields.items()
                  if key in MUTABLE_FIELDS and not _same(after.get(key), value)}
        if repair:  # the create ignored some fields: set them explicitly, then check again
            response = crm.update_account(new_id, repair)
            store.audit("api_call", proposal_id=proposal_id,
                        detail={"method": "PATCH", "path": f"/accounts/{new_id}", "body": repair,
                                "response": response, "why": "fields missing after create"})
            after = crm.get_account(new_id)
            wrong = {key: after.get(key) for key, value in repair.items() if not _same(after.get(key), value)}
            if wrong:
                raise ApplyError(f"new account {new_id} is missing fields after create: {wrong}")
    return {"op": "create", "account_id": new_id, "adopted": adopted, "sent": {} if adopted else fields}


def _extract_id(response) -> str | None:
    if not isinstance(response, dict):
        return None
    if response.get("account_id"):
        return response["account_id"]
    for key in ("data", "account"):
        nested = response.get(key)
        if isinstance(nested, dict) and nested.get("account_id"):
            return nested["account_id"]
    return None


__all__ = ["approve", "reject", "reopen", "NotOpen", "Stale", "SOPViolation", "ApplyError"]
