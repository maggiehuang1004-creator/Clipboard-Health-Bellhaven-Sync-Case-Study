"""Test doubles: an in-memory CRM with the sandbox API's validation rules, and small builders."""

from __future__ import annotations

import copy
import itertools

from bellhaven_sync.crm import MUTABLE_FIELDS, VALID_STATUSES, CRMError
from bellhaven_sync.scraper import Location, SiteSnapshot

OP = "001OPERATOR"
OPERATOR_NAME = "Bellhaven Senior Living"


def account(account_id, name, *, parent=OP, street="", city="", state="OH", zip="", care="Assisted Living",
            status="Active", phone="", revenue=0, ar=0, parent_name=None, chow="", dup="", note=""):
    if parent_name is None:
        parent_name = {OP: OPERATOR_NAME + " (Parent Account)", "": ""}.get(parent, parent + " (Parent Account)")
    return {
        "account_id": account_id, "name": name, "parent_id": parent, "parent_name": parent_name,
        "billing_street": street, "billing_city": city, "billing_state": state, "billing_zip": zip,
        "care_type": care, "status": status, "phone": phone, "lifetime_revenue": revenue, "outstanding_ar": ar,
        "chow_current_account": chow, "duplicate_of_account": dup, "note": note,
        "created_by_candidate": False, "updated_at": "2026-01-01 00:00:00Z",
    }


def parent(account_id, name):
    return account(account_id, name + " (Parent Account)", parent="", care="")


def operator():
    return parent(OP, OPERATOR_NAME)


def location(name, street, city, state="OH", zip="00000", *, care=("Assisted Living",), admin="", phone="", slug=None):
    slug = slug or name.lower().replace(" ", "-")
    return Location(slug=slug, url=f"https://site.test/communities/{slug}", name=name, street=street, city=city,
                    state=state, zip=zip, care_offerings=list(care), administrator=admin, phone=phone,
                    found_via=["/communities"])


def contact(account_id, name, title="Administrator"):
    return {"contact_id": "003" + name.replace(" ", ""), "account_id": account_id, "name": name, "title": title,
            "email": "", "phone": "", "is_active": True}


def snapshot(locations):
    return SiteSnapshot(locations=list(locations), pages_crawled=len(locations) + 2,
                        directory_claimed=len(locations), homepage_claimed=len(locations),
                        directory_slugs=[loc.slug for loc in locations])


class FakeCRM:
    """Behaves like the sandbox API: same mutable fields, same validation, no delete."""

    def __init__(self, accounts, contacts=()):
        self.accounts = {a["account_id"]: copy.deepcopy(a) for a in accounts}
        self.contacts = [dict(c) for c in contacts]
        self.calls: list[tuple] = []
        self.fail_next: list[str] = []   # e.g. ["PATCH"] makes the next PATCH raise a 500
        self._ids = itertools.count(1)

    # -- reads
    def list_accounts(self):
        return [copy.deepcopy(a) for a in self.accounts.values()]

    def list_contacts(self):
        return [dict(c) for c in self.contacts]

    def get_account(self, account_id):
        if account_id not in self.accounts:
            raise CRMError("GET", f"/accounts/{account_id}", 404, "Account not found")
        return copy.deepcopy(self.accounts[account_id])

    # -- writes
    def _maybe_fail(self, method, path):
        if self.fail_next and self.fail_next[0] == method:
            self.fail_next.pop(0)
            raise CRMError(method, path, 500, "injected failure")

    def _validate(self, method, path, fields):
        if "status" in fields and fields["status"] not in VALID_STATUSES:
            raise CRMError(method, path, 422, f"status must be one of {list(VALID_STATUSES)}")
        if fields.get("parent_id") and fields["parent_id"] not in self.accounts:
            raise CRMError(method, path, 422, "parent_id does not exist")
        for key in ("duplicate_of_account", "chow_current_account"):
            if fields.get(key) and fields[key] not in self.accounts:
                raise CRMError(method, path, 422, f"{key} must reference an existing account_id")

    def update_account(self, account_id, fields):
        path = f"/accounts/{account_id}"
        self._maybe_fail("PATCH", path)
        if account_id not in self.accounts:
            raise CRMError("PATCH", path, 404, "Account not found")
        mutable = {k: v for k, v in fields.items() if k in MUTABLE_FIELDS}
        if not mutable:
            raise CRMError("PATCH", path, 422, "No mutable fields provided.")
        self._validate("PATCH", path, mutable)
        self.calls.append(("PATCH", account_id, dict(mutable)))
        record = self.accounts[account_id]
        record.update(mutable)
        if "parent_id" in mutable:
            parent_record = self.accounts.get(mutable["parent_id"])
            record["parent_name"] = parent_record["name"] if parent_record else ""
        return {"account_id": account_id, "message": "updated", "fields": sorted(mutable)}

    def create_account(self, fields):
        self._maybe_fail("POST", "/accounts")
        if not fields.get("name"):
            raise CRMError("POST", "/accounts", 422, "name is required")
        self._validate("POST", "/accounts", fields)
        new_id = f"001NEW{next(self._ids):04d}"
        record = account(new_id, fields["name"], parent=fields.get("parent_id", ""), parent_name="")
        record.update({k: v for k, v in fields.items() if k in MUTABLE_FIELDS})
        parent_record = self.accounts.get(record["parent_id"])
        record["parent_name"] = parent_record["name"] if parent_record else ""
        record["created_by_candidate"] = True
        self.accounts[new_id] = record
        self.calls.append(("POST", new_id, dict(fields)))
        return {"account_id": new_id, "message": "created"}

    @property
    def writes(self):
        return [call for call in self.calls if call[0] in ("PATCH", "POST")]
