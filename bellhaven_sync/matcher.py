"""Matching, classification and proposal drafting. Pure logic: no I/O, no clock.

The website is the source of truth for which communities the operator runs
today. For every website location the matcher finds the CRM account(s) for the
same physical facility, picks the one that should represent it, and drafts the
changes needed. It then looks the other way: accounts still filed under the
operator that the website no longer lists.

Match tiers (strongest first)
    same_site   same normalised street + city/state. Decisive on its own.
    same_name   same town and same name, street not comparable (PO box) or
                different, corroborated by phone, administrator contact or the
                account already sitting under the operator.
    gray        same town and similar name but a different street and nothing
                else agrees. Never auto-linked: surfaced for a human decision.
    lookalike   similar name somewhere else. Shown as "ruled out", never linked.

Billing SOP (enforced here and again in the applier)
    An account with revenue history AND outstanding AR > 0 must not change
    parent. It is left untouched and linked to the facility's current account
    through chow_current_account (a new account is created if none exists).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import normalize as N
from .scraper import Location

ACTIVE, INACTIVE, NEEDS_REVIEW = "Active", "Inactive", "Needs Review"
NOTE_TAG = "[ownership-sync]"
SAME_SITE, SAME_NAME, GRAY, LOOKALIKE = "same_site", "same_name", "gray", "lookalike"
NEW_REF = "$new"  # placeholder for "the id of the account this proposal creates"


class MatchError(RuntimeError):
    pass


@dataclass
class Signals:
    tier: str | None
    confidence: float
    same_state: bool
    same_city: bool
    zip_equal: bool
    zip_typo: bool
    street_equal: bool
    street_comparable: bool
    name_equiv: bool
    name_similarity: float
    phone_equal: bool
    admin_match: bool
    care_compatible: bool | None
    under_operator: bool


@dataclass
class Member:
    account: dict
    contacts: list[dict]
    signals: Signals

    @property
    def id(self) -> str:
        return self.account["account_id"]


@dataclass
class Draft:
    kind: str
    subject: str
    group: str
    title: str
    summary: str
    confidence: float
    recommendation: str          # the tool's own suggestion: "approve" or "reject"
    ops: list[dict]
    evidence: dict
    essential: dict              # what makes this "the same decision" from one run to the next
    exclusive_group: str | None = None

    @property
    def fingerprint(self) -> str:
        blob = json.dumps({"kind": self.kind, "subject": self.subject, "essential": self.essential}, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


@dataclass
class Plan:
    operator: dict
    drafts: list[Draft]
    locations: list[dict]
    crm_only: list[dict]
    stats: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- small helpers

def strip_parent_suffix(name: str | None) -> str:
    return re.sub(r"\(\s*parent account\s*\)", "", name or "", flags=re.I).strip()


def is_parent_account(account: dict, referenced_parent_ids: set[str]) -> bool:
    if account["account_id"] in referenced_parent_ids:
        return True
    return bool(re.search(r"\(\s*parent account\s*\)\s*$", account.get("name") or "", re.I))


def find_operator_parent(accounts: list[dict], operator_name: str, referenced: set[str]) -> dict:
    target = N.name_key(strip_parent_suffix(operator_name))
    candidates = [
        a for a in accounts
        if not a.get("parent_id") and N.name_key(strip_parent_suffix(a.get("name"))) == target
    ]
    candidates.sort(key=lambda a: (a["account_id"] not in referenced, a["account_id"]))
    if not candidates:
        raise MatchError(f"no parent account named {operator_name!r} found in the CRM")
    return candidates[0]


def sop_blocked(account: dict) -> bool:
    """Billing SOP: revenue history AND outstanding AR > 0 -> the account must be preserved as is."""
    return (account.get("lifetime_revenue") or 0) > 0 and (account.get("outstanding_ar") or 0) > 0


def sop_summary(account: dict) -> dict:
    revenue, ar = account.get("lifetime_revenue") or 0, account.get("outstanding_ar") or 0
    blocked = sop_blocked(account)
    if blocked:
        text = (f"Revenue history ({N.money(revenue)}) AND outstanding AR ({N.money(ar)}): billing needs this "
                "account preserved. Its parent must not change; it is linked to the current account instead.")
    else:
        text = (f"Lifetime revenue {N.money(revenue)}, outstanding AR {N.money(ar)}: the SOP only blocks a parent "
                "change when both are above zero, so this account can be changed directly.")
    return {"account_id": account["account_id"], "lifetime_revenue": revenue, "outstanding_ar": ar,
            "blocked": blocked, "text": text}


def is_retired(account: dict) -> bool:
    """Already resolved by an earlier decision: points at another account as duplicate or CHOW successor."""
    return bool(account.get("duplicate_of_account")) or bool(account.get("chow_current_account"))


def same_site_accounts(a: dict, b: dict) -> bool:
    for acct in (a, b):
        street = acct.get("billing_street") or ""
        if not street.strip() or N.is_po_box(street):
            return False
    if N.street_key(a.get("billing_street")) != N.street_key(b.get("billing_street")):
        return False
    if N.state_key(a.get("billing_state")) != N.state_key(b.get("billing_state")):
        return False
    return (N.city_key(a.get("billing_city")) == N.city_key(b.get("billing_city"))
            or (N.zip5(a.get("billing_zip")) and N.zip5(a.get("billing_zip")) == N.zip5(b.get("billing_zip"))))


def compare(loc: Location, account: dict, contacts: list[dict], brand: frozenset[str], operator_id: str) -> Signals:
    same_state = N.state_key(loc.state) == N.state_key(account.get("billing_state"))
    same_city = bool(N.city_key(loc.city)) and N.city_key(loc.city) == N.city_key(account.get("billing_city"))
    loc_zip, acct_zip = N.zip5(loc.zip), N.zip5(account.get("billing_zip"))
    zip_equal = bool(loc_zip) and loc_zip == acct_zip
    street = account.get("billing_street") or ""
    street_comparable = bool(street.strip()) and not N.is_po_box(street)
    street_equal = street_comparable and N.street_key(loc.street) == N.street_key(street)
    name_equiv = N.name_key(loc.name) == N.name_key(account.get("name"))
    place = set(N.name_tokens(loc.city)) | set(N.name_tokens(account.get("billing_city")))
    name_similarity = N.jaccard(N.distinctive_tokens(loc.name, brand, place),
                                N.distinctive_tokens(account.get("name"), brand, place))
    full_similarity = N.jaccard(N.name_tokens(loc.name), N.name_tokens(account.get("name")))
    phone_equal = bool(N.phone_key(loc.phone)) and N.phone_key(loc.phone) == N.phone_key(account.get("phone"))
    admin = N.person_key(loc.administrator)
    admin_match = bool(admin) and admin in {N.person_key(c.get("name")) for c in contacts}
    care = account.get("care_type") or ""
    care_compatible = (care in N.care_types_for(loc.care_offerings)) if care else None
    under_operator = account.get("parent_id") == operator_id
    here = same_state and same_city

    if street_equal and same_state and (same_city or zip_equal):
        tier = SAME_SITE
        confidence = 0.80 + 0.05 * zip_equal + 0.05 * name_equiv + 0.05 * phone_equal + 0.05 * admin_match
    elif here and name_equiv and (phone_equal or admin_match or under_operator):
        tier = SAME_NAME
        confidence = 0.60 + 0.10 * zip_equal + 0.10 * phone_equal + 0.10 * admin_match + 0.05 * under_operator
    elif here and (name_equiv or name_similarity >= 0.6):
        tier = GRAY
        confidence = 0.20 + 0.15 * name_similarity + 0.05 * zip_equal + 0.05 * bool(care_compatible)
    elif not here and (name_equiv or full_similarity >= 0.6):
        tier, confidence = LOOKALIKE, 0.0
    else:
        tier, confidence = None, 0.0

    return Signals(tier=tier, confidence=round(min(confidence, 1.0), 2), same_state=same_state, same_city=same_city,
                   zip_equal=zip_equal, zip_typo=N.zip_typo(loc_zip, acct_zip), street_equal=street_equal,
                   street_comparable=street_comparable, name_equiv=name_equiv,
                   name_similarity=round(name_similarity, 2), phone_equal=phone_equal, admin_match=admin_match,
                   care_compatible=care_compatible, under_operator=under_operator)


# --------------------------------------------------------------------------- evidence builders

def account_view(account: dict, contacts: list[dict]) -> dict:
    keys = ("account_id", "name", "parent_id", "parent_name", "billing_street", "billing_city", "billing_state",
            "billing_zip", "care_type", "status", "phone", "lifetime_revenue", "outstanding_ar",
            "chow_current_account", "duplicate_of_account", "note")
    view = {k: account.get(k) for k in keys}
    view["contacts"] = [{"name": c.get("name"), "title": c.get("title")} for c in contacts]
    return view


def signal_rows(loc: Location, member: Member) -> list[dict]:
    a, s = member.account, member.signals
    rows = []
    if not s.street_comparable:
        rows.append({"label": "Street", "ok": None,
                     "detail": f"CRM billing street is {a.get('billing_street') or 'empty'!r} (PO box or blank), "
                               f"so it cannot be compared with {loc.street!r}"})
    else:
        rows.append({"label": "Street", "ok": s.street_equal,
                     "detail": f"{loc.street!r} vs {a.get('billing_street')!r}"})
    rows.append({"label": "City / state", "ok": s.same_city and s.same_state,
                 "detail": f"{loc.city}, {loc.state} vs {a.get('billing_city')}, {a.get('billing_state')}"})
    zip_detail = f"{loc.zip} vs {a.get('billing_zip') or 'empty'}"
    if s.zip_typo:
        zip_detail += " (differs by one slip of the keyboard: likely a typo)"
    rows.append({"label": "Zip", "ok": s.zip_equal, "detail": zip_detail})
    if a.get("name") == loc.name:
        name_detail = "identical"
    elif s.name_equiv:
        name_detail = f"same name, different spelling: {a.get('name')!r}"
    else:
        name_detail = f"different: CRM has {a.get('name')!r}"
    rows.append({"label": "Name", "ok": s.name_equiv, "detail": name_detail})
    rows.append({"label": "Phone", "ok": s.phone_equal, "detail": f"{loc.phone or 'none'} vs {a.get('phone') or 'none'}"})
    names = ", ".join(c.get("name") or "" for c in member.contacts)
    if not member.contacts:
        rows.append({"label": "Administrator", "ok": None, "detail": "this account has no contacts to compare"})
    elif s.admin_match:
        rows.append({"label": "Administrator", "ok": True,
                     "detail": f"{loc.administrator} (website) is a contact on this account"})
    else:
        rows.append({"label": "Administrator", "ok": False,
                     "detail": f"website lists {loc.administrator or 'nobody'}; account contacts are {names}"})
    if s.care_compatible is not None:
        rows.append({"label": "Care type", "ok": s.care_compatible,
                     "detail": f"{', '.join(loc.care_offerings)} vs {a.get('care_type')}"})
    return rows


def _related(role: str, loc: Location | None, member: Member) -> dict:
    return {"role": role, "account": account_view(member.account, member.contacts),
            "signals": signal_rows(loc, member) if loc is not None else [],
            "confidence": member.signals.confidence if loc is not None else None}


def _ruled_out(member: Member, why: str) -> dict:
    a = member.account
    return {"account_id": a["account_id"], "name": a.get("name"), "parent_name": a.get("parent_name") or "no parent",
            "address": f"{a.get('billing_street')}, {a.get('billing_city')}, {a.get('billing_state')} {a.get('billing_zip')}",
            "why": why}


def _patch(account: dict, fields: dict, *, guard: tuple[str, ...] = ()) -> dict:
    """A PATCH op plus the facts it relies on. The applier refuses to write if any of them changed."""
    expect = {k: account.get(k) for k in fields if k != "note"}
    for key in ("parent_id", "name", "status", "duplicate_of_account", "chow_current_account") + guard:
        expect.setdefault(key, account.get(key))
    return {"op": "patch", "account_id": account["account_id"], "fields": fields, "expect": expect}


def _essential_patch(account_id: str, fields: dict) -> dict:
    return {"account_id": account_id, "fields": {k: v for k, v in sorted(fields.items()) if k != "note"}}


def _label(account: dict) -> str:
    return f"'{account.get('name')}'"


# --------------------------------------------------------------------------- the planner

class _Planner:
    def __init__(self, locations, accounts, contacts, operator_name, today):
        self.locations = list(locations)
        self.accounts = list(accounts)
        self.today = today
        self.by_id = {a["account_id"]: a for a in self.accounts}
        referenced = {a["parent_id"] for a in self.accounts if a.get("parent_id")}
        self.operator = find_operator_parent(self.accounts, operator_name, referenced)
        self.op_id = self.operator["account_id"]
        self.op_name = strip_parent_suffix(self.operator.get("name")) or operator_name
        self.brand = frozenset(t for t in N.name_tokens(self.op_name) if t not in N.GENERIC_NAME_WORDS)
        self.contacts_by: dict[str, list[dict]] = defaultdict(list)
        for contact in contacts:
            if contact.get("is_active", True):
                self.contacts_by[contact.get("account_id")].append(contact)
        self.facilities = [a for a in self.accounts if not is_parent_account(a, referenced)]
        self.drafts: list[Draft] = []
        self.location_rows: list[dict] = []
        self.crm_rows: list[dict] = []

    # ---- ranking -------------------------------------------------------
    _RANK_REASONS = (
        "it is already filed under {op}",
        "it is the Active record",
        "it carries the billing history",
        "the website's administrator is a contact on it",
        "its phone number matches the website",
        "it has the most contacts",
        "its name already matches the website",
        "it has no parent, so nothing has to be detached from another operator",
        "tie-break on account id (the candidates are otherwise indistinguishable)",
    )

    def _rank_key(self, member: Member) -> tuple:
        a, s = member.account, member.signals
        return (
            0 if a.get("parent_id") == self.op_id else 1,
            0 if a.get("status") == ACTIVE else 1,
            0 if (a.get("lifetime_revenue") or 0) > 0 or (a.get("outstanding_ar") or 0) > 0 else 1,
            0 if s.admin_match else 1,
            0 if s.phone_equal else 1,
            -len(member.contacts),
            0 if s.name_equiv else 1,
            0 if not a.get("parent_id") else 1,
            a["account_id"],
        )

    def _why_chosen(self, ranked: list[Member]) -> str | None:
        if len(ranked) < 2:
            return None
        first, second = self._rank_key(ranked[0]), self._rank_key(ranked[1])
        for index, (x, y) in enumerate(zip(first, second)):
            if x != y:
                return self._RANK_REASONS[index].format(op=self.op_name)
        return None

    # ---- notes ---------------------------------------------------------
    def _note(self, text: str) -> str:
        return f"{NOTE_TAG} {self.today}: {text}"

    def _listing(self, loc: Location) -> str:
        return f"website listing /communities/{loc.slug}"

    # ---- main ----------------------------------------------------------
    def build(self) -> Plan:
        clusters: dict[str, list[Member]] = defaultdict(list)
        grays: dict[str, list[Member]] = defaultdict(list)
        lookalikes: dict[str, list[Member]] = defaultdict(list)
        for loc in self.locations:
            for account in self.facilities:
                contacts = self.contacts_by.get(account["account_id"], [])
                signals = compare(loc, account, contacts, self.brand, self.op_id)
                member = Member(account, contacts, signals)
                if signals.tier in (SAME_SITE, SAME_NAME):
                    clusters[loc.slug].append(member)
                elif signals.tier == GRAY:
                    grays[loc.slug].append(member)
                elif signals.tier == LOOKALIKE:
                    lookalikes[loc.slug].append(member)

        # An account can represent one location only: keep it where the evidence is strongest.
        best: dict[str, tuple[float, str]] = {}
        for slug, members in clusters.items():
            for m in members:
                if m.id not in best or m.signals.confidence > best[m.id][0]:
                    best[m.id] = (m.signals.confidence, slug)
        for slug in list(clusters):
            clusters[slug] = [m for m in clusters[slug] if best[m.id][1] == slug]
        claimed = set(best)

        for loc in self.locations:
            self._resolve_location(loc, clusters.get(loc.slug, []),
                                   [g for g in grays.get(loc.slug, []) if g.id not in claimed],
                                   lookalikes.get(loc.slug, []))
        self._resolve_unlisted(claimed)

        stats = {
            "locations": len(self.locations),
            "accounts": len(self.accounts),
            "operator_accounts": sum(1 for a in self.facilities if a.get("parent_id") == self.op_id),
            "drafts": len(self.drafts),
            "by_kind": _count(d.kind for d in self.drafts),
            "by_classification": _count(r["classification"] for r in self.location_rows),
        }
        return Plan(self.operator, self.drafts, self.location_rows, self.crm_rows, stats)

    # ---- website location -> CRM ---------------------------------------
    def _resolve_location(self, loc: Location, cluster: list[Member], grays: list[Member],
                          lookalikes: list[Member]) -> None:
        group = f"site:{loc.slug}"
        start = len(self.drafts)
        live = [m for m in cluster if not is_retired(m.account)]
        # Accounts the SOP forbids moving to another parent cannot become the facility's current account.
        free = [m for m in live if m.account.get("parent_id") == self.op_id or not sop_blocked(m.account)]
        ranked = sorted(free, key=self._rank_key)
        current = ranked[0] if ranked else None
        why_chosen = self._why_chosen(ranked)
        ruled_out = ([_ruled_out(g, "same town and a similar name, but a different street, phone and administrator")
                      for g in grays]
                     + [_ruled_out(m, f"similar name, but it is in {m.account.get('billing_city')}, "
                                      f"{m.account.get('billing_state')}: a different facility") for m in lookalikes])

        def evidence(primary: Member | None, *, related=(), sop=None, reasons=()) -> dict:
            return {
                "location": loc.to_dict(),
                "primary": _related("target", loc, primary) if primary else None,
                "related": list(related),
                "sop": sop,
                "reasons": [r for r in reasons if r],
                "ruled_out": ruled_out,
            }

        others_note = (f"{len(live)} CRM accounts share this address; this one was chosen as the record to keep "
                       f"because {why_chosen}." if why_chosen else None)

        classification, current_id = "match", None
        if current is not None:
            a = current.account
            current_id = a["account_id"]
            changes: dict = {}
            if a.get("parent_id") != self.op_id:
                changes["parent_id"] = self.op_id
            if (a.get("name") or "").strip() != loc.name:
                changes["name"] = loc.name
            if changes:
                classification = "fix"
                self._draft_fix(loc, current, changes, group, evidence, others_note)
            s = current.signals
            if s.tier == SAME_SITE and s.same_city and not s.zip_equal:
                classification = "fix"
                self._draft_zip(loc, current, group, evidence)
        else:
            blocked = [m for m in live if m not in free]
            classification = "chow" if blocked else "create"
            self._draft_create(loc, blocked, grays, group, evidence)

        # Every other live record for this facility is either preserved for billing or a duplicate.
        for other in live:
            if current is not None and other is current:
                continue
            if sop_blocked(other.account):
                if current is not None:
                    self._draft_chow_link(loc, other, current, group, evidence)
                # with no current account the link is part of the create proposal (see _draft_create)
            elif current is not None:
                self._draft_duplicate(loc, other, current, group, evidence, why_chosen)

        mine = self.drafts[start:]
        self.location_rows.append({
            "slug": loc.slug, "name": loc.name, "url": loc.url,
            "address": f"{loc.street}, {loc.city}, {loc.state} {loc.zip}",
            "care_offerings": loc.care_offerings,
            "found_via": loc.found_via,
            "classification": classification,
            "account_id": current_id,
            "account_name": current.account.get("name") if current else None,
            "match_tier": current.signals.tier if current else None,
            "confidence": current.signals.confidence if current else None,
            "cluster": [{"account_id": m.id, "name": m.account.get("name"),
                         "parent_name": m.account.get("parent_name") or "no parent",
                         "retired": is_retired(m.account)} for m in cluster],
            "remarks": self._remarks(loc, current),
            "fingerprints": [d.fingerprint for d in mine],
        })

    def _remarks(self, loc: Location, current: Member | None) -> list[str]:
        remarks = []
        if current is None:
            return remarks
        s, a = current.signals, current.account
        if not s.street_comparable:
            remarks.append(f"CRM billing street is {a.get('billing_street')!r}; the physical address on the website "
                           "is different, which is normal for a PO box. Left unchanged.")
        elif s.tier == SAME_NAME:
            remarks.append(f"Street differs ({a.get('billing_street')!r} in the CRM): matched on name, town and "
                           "corroborating details. Billing address left unchanged.")
        if a.get("status") != ACTIVE:
            remarks.append(f"CRM status is {a.get('status')!r} although the community is listed on the website.")
        return remarks

    def _draft_fix(self, loc, current: Member, changes: dict, group: str, evidence, others_note) -> None:
        a = current.account
        reparent, rename = "parent_id" in changes, "name" in changes
        cosmetic = rename and current.signals.name_equiv
        old_parent = strip_parent_suffix(a.get("parent_name")) or "no parent"
        sop = sop_summary(a) if reparent else None
        reasons = [self._match_reason(loc, current), others_note]
        if reparent:
            kind = "reparent"
            title = f"Move {_label(a)} under {self.op_name} (currently {old_parent})"
            if rename:
                title += f" and rename to '{loc.name}'"
            note = f"parent changed from {old_parent} to {self.op_name} per {self._listing(loc)}."
            if rename:
                note += f" Renamed from '{a.get('name')}'."
            note += (f" SOP check: lifetime revenue {N.money(a.get('lifetime_revenue'))}, outstanding AR "
                     f"{N.money(a.get('outstanding_ar'))} - re-parented directly.")
            summary = (f"The website lists this facility as a {self.op_name} community, but the CRM files it under "
                       f"{old_parent}.")
        else:
            kind = "rename"
            title = f"Rename {_label(a)} to '{loc.name}'"
            if cosmetic:
                note = f"name aligned with {self._listing(loc)} (was '{a.get('name')}')."
                summary = "Same facility and same name, written differently. Aligning the CRM with the website."
            else:
                note = f"renamed from '{a.get('name')}' to match {self._listing(loc)}."
                summary = ("The CRM still carries an older name for this facility. The address matches the website "
                           "listing, so the account is renamed rather than treated as a different community.")
        fields = dict(changes, note=self._note(note))
        self.drafts.append(Draft(
            kind=kind, subject=a["account_id"], group=group, title=title, summary=summary,
            confidence=current.signals.confidence, recommendation="approve",
            ops=[_patch(a, fields, guard=("lifetime_revenue", "outstanding_ar") if reparent else ())],
            evidence=evidence(current, sop=sop, reasons=reasons),
            essential=_essential_patch(a["account_id"], fields),
        ))

    def _draft_zip(self, loc, current: Member, group: str, evidence) -> None:
        a = current.account
        old = a.get("billing_zip") or ""
        typo = current.signals.zip_typo
        fields = {"billing_zip": loc.zip,
                  "note": self._note(f"billing zip corrected {old or 'empty'} -> {loc.zip} "
                                     f"({self._listing(loc)}; street and city match).")}
        why = ("The two zips differ by a single keying slip (one digit wrong or two swapped), and street, city and "
               "state all agree with the website." if typo else
               "Street, city and state agree with the website but the zip does not.")
        self.drafts.append(Draft(
            kind="fix_address", subject=a["account_id"], group=group,
            title=f"Correct billing zip for {_label(a)}: {old or 'empty'} -> {loc.zip}",
            summary=why + " Billing addresses belong to the billing team, so reject this if the zip is intentional.",
            confidence=0.85 if typo or not old else 0.5, recommendation="approve",
            ops=[_patch(a, fields)],
            evidence=evidence(current, reasons=[self._match_reason(loc, current), why]),
            essential=_essential_patch(a["account_id"], fields),
        ))

    def _new_account_fields(self, loc: Location, note: str) -> dict:
        care = N.care_types_for(loc.care_offerings)
        return {
            "name": loc.name, "parent_id": self.op_id,
            "billing_street": loc.street, "billing_city": loc.city, "billing_state": loc.state,
            "billing_zip": loc.zip, "care_type": care[0] if care else "", "phone": loc.phone,
            "status": ACTIVE, "note": self._note(note),
        }

    def _draft_create(self, loc, blocked: list[Member], grays: list[Member], group: str, evidence) -> None:
        dedupe = {"parent_id": self.op_id, "billing_street": loc.street, "billing_city": loc.city,
                  "billing_state": loc.state, "billing_zip": loc.zip}
        if blocked:
            old = blocked[0].account
            old_parent = strip_parent_suffix(old.get("parent_name")) or "no parent"
            note = (f"created as CHOW successor of {old['account_id']} ('{old.get('name')}', {old_parent}). The old "
                    f"account has revenue history and open AR, so it was preserved for billing and points here via "
                    f"chow_current_account. Source: {self._listing(loc)}.")
            ops = [{"op": "create", "ref": NEW_REF, "fields": self._new_account_fields(loc, note), "dedupe": dedupe}]
            ops += [_patch(m.account, {"chow_current_account": NEW_REF}, guard=("lifetime_revenue", "outstanding_ar"))
                    for m in blocked]
            self.drafts.append(Draft(
                kind="chow_new_account", subject=f"site:{loc.slug}", group=group,
                title=(f"CHOW: create a new '{loc.name}' under {self.op_name} and link the old account "
                       f"({old_parent}) to it"),
                summary=(f"The website shows this facility is now a {self.op_name} community, but its CRM account "
                         f"sits under {old_parent} and has revenue history with open AR. Per the billing SOP the old "
                         "account is left exactly as it is; a new account is created under the correct parent and "
                         "the old one points to it through chow_current_account."),
                confidence=blocked[0].signals.confidence, recommendation="approve", ops=ops,
                evidence=evidence(blocked[0], related=[_related("preserved", loc, m) for m in blocked[1:]],
                                  sop=sop_summary(old),
                                  reasons=[self._match_reason(loc, blocked[0])]),
                essential={"slug": loc.slug, "parent_id": self.op_id, "old": sorted(m.id for m in blocked)},
            ))
            return

        exclusive = f"{group}:resolve" if grays else None
        note = f"created from {self._listing(loc)}; no existing CRM account matched this address."
        reasons = ["No CRM account has this street address, and no account in the same town carries this name "
                   "with a matching phone number or administrator."]
        if grays:
            reasons.append("A similarly named account exists in the same town (see 'Ruled out'). It is treated as a "
                           "different facility; a separate low-confidence proposal lets you link it instead.")
        self.drafts.append(Draft(
            kind="create_account", subject=f"site:{loc.slug}", group=group,
            title=f"Create account '{loc.name}' under {self.op_name} (no CRM record found)",
            summary=f"The website lists this community at {loc.street}, {loc.city}, {loc.state} {loc.zip}, and the "
                    "CRM has no account for that facility.",
            confidence=0.75 if grays else 0.9, recommendation="approve",
            ops=[{"op": "create", "ref": NEW_REF, "fields": self._new_account_fields(loc, note), "dedupe": dedupe}],
            evidence=evidence(None, reasons=reasons),
            essential={"slug": loc.slug, "parent_id": self.op_id},
            exclusive_group=exclusive,
        ))
        for gray in sorted(grays, key=lambda g: -g.signals.confidence)[:2]:
            g = gray.account
            if sop_blocked(g):
                continue  # the SOP would forbid re-parenting it anyway
            changes = {"parent_id": self.op_id, "name": loc.name, "billing_street": loc.street,
                       "billing_city": loc.city, "billing_state": loc.state, "billing_zip": loc.zip}
            changes = {k: v for k, v in changes.items() if (g.get(k) or "") != v}
            fields = dict(changes, note=self._note(
                f"linked to {self._listing(loc)} by reviewer decision; was '{g.get('name')}' at "
                f"{g.get('billing_street')} under {strip_parent_suffix(g.get('parent_name')) or 'no parent'}."))
            link_evidence = evidence(gray, sop=sop_summary(g), reasons=[
                "For: same town, similar name" + (", same zip" if gray.signals.zip_equal else "")
                + (", compatible care type." if gray.signals.care_compatible else "."),
                "Against: different street address; phone and administrator do not match the website; the account "
                f"is filed under {strip_parent_suffix(g.get('parent_name')) or 'no parent'}, not {self.op_name}.",
            ])
            link_evidence["ruled_out"] = [r for r in link_evidence["ruled_out"] if r["account_id"] != g["account_id"]]
            self.drafts.append(Draft(
                kind="link_existing", subject=g["account_id"], group=group,
                title=f"Possible match (low confidence): treat {_label(g)} as '{loc.name}'",
                summary=("Alternative to creating a new account. This account is in the same town and has a similar "
                         "name, but its street, phone and administrator all differ from the website, so the tool "
                         "believes it is a different facility. Approve only if you know they are the same place."),
                confidence=gray.signals.confidence, recommendation="reject",
                ops=[_patch(g, fields, guard=("lifetime_revenue", "outstanding_ar"))],
                evidence=link_evidence,
                essential={"slug": loc.slug, "account_id": g["account_id"]},
                exclusive_group=exclusive,
            ))

    def _draft_chow_link(self, loc, old: Member, current: Member, group: str, evidence) -> None:
        o, c = old.account, current.account
        fields = {"chow_current_account": c["account_id"]}
        self.drafts.append(Draft(
            kind="chow_link_existing", subject=o["account_id"], group=group,
            title=f"CHOW: link {_label(o)} to the current account {_label(c)}",
            summary=("Two accounts exist for this facility. This one has revenue history with open AR, so the "
                     "billing SOP keeps it exactly as it is; it only gets a pointer to the current account."),
            confidence=old.signals.confidence, recommendation="approve",
            ops=[_patch(o, fields, guard=("lifetime_revenue", "outstanding_ar"))],
            evidence=evidence(old, related=[_related("current account", loc, current)], sop=sop_summary(o),
                              reasons=[self._match_reason(loc, old)]),
            essential=_essential_patch(o["account_id"], fields),
        ))

    def _draft_duplicate(self, loc, dup: Member, current: Member, group: str, evidence, why_chosen) -> None:
        d, c = dup.account, current.account
        fields = {"duplicate_of_account": c["account_id"], "status": INACTIVE,
                  "note": self._note(f"duplicate of {c['account_id']} ('{loc.name}'): same facility at {loc.street}, "
                                     f"{loc.city}, {loc.state}. Marked Inactive; keep using {c['account_id']}.")}
        parent = strip_parent_suffix(d.get("parent_name")) or "no parent"
        reasons = [
            f"Both accounts are at {loc.street}, {loc.city}: one building, one facility.",
            f"The record to keep is {_label(c)} ({c['account_id']})" + (f" because {why_chosen}." if why_chosen else "."),
        ]
        if dup.contacts:
            reasons.append(f"Note: this record has {len(dup.contacts)} contact(s) "
                           f"({', '.join(x.get('name') or '' for x in dup.contacts)}). They stay on the inactive "
                           "record; re-home them by hand if they are still needed.")
        keeper = _label(c) if c.get("name") == loc.name else f"{_label(c)} (the record kept for '{loc.name}')"
        self.drafts.append(Draft(
            kind="mark_duplicate", subject=d["account_id"], group=group,
            title=f"Mark {_label(d)} ({parent}, {d['account_id']}) as a duplicate of {keeper}",
            summary=("A second CRM record for a facility that already has an account. It is pointed at the surviving "
                     "record with duplicate_of_account and set Inactive (the API has no merge or delete)."),
            confidence=dup.signals.confidence, recommendation="approve",
            ops=[_patch(d, fields, guard=("lifetime_revenue", "outstanding_ar"))],
            evidence=evidence(dup, related=[_related("surviving record", loc, current)], sop=sop_summary(d),
                              reasons=reasons),
            essential=_essential_patch(d["account_id"], fields),
        ))

    def _match_reason(self, loc: Location, member: Member) -> str:
        s, a = member.signals, member.account
        if s.tier == SAME_SITE:
            extras = [label for flag, label in ((s.zip_equal, "zip"), (s.phone_equal, "phone"),
                                               (s.admin_match, "administrator contact")) if flag]
            text = f"Same street address as the website listing ({loc.street}, {loc.city})"
            return text + (f"; {', '.join(extras)} also match." if extras else ".")
        extras = [label for flag, label in ((s.zip_equal, "zip"), (s.phone_equal, "phone"),
                                           (s.admin_match, "administrator contact"),
                                           (s.under_operator, f"already under {self.op_name}")) if flag]
        return (f"Same name and town as the website listing; the street cannot be compared "
                f"({a.get('billing_street')!r}), corroborated by: {', '.join(extras)}.")

    # ---- CRM accounts under the operator that the website no longer lists
    def _resolve_unlisted(self, claimed: set[str]) -> None:
        for a in sorted(self.facilities, key=lambda x: x.get("name") or ""):
            if a.get("parent_id") != self.op_id or a["account_id"] in claimed:
                continue
            group = f"crm:{a['account_id']}"
            contacts = self.contacts_by.get(a["account_id"], [])
            row = {"account_id": a["account_id"], "name": a.get("name"), "status": a.get("status"),
                   "address": f"{a.get('billing_street')}, {a.get('billing_city')}, {a.get('billing_state')} "
                              f"{a.get('billing_zip')}",
                   "classification": "unlisted", "fingerprints": [], "remarks": []}
            self.crm_rows.append(row)
            if is_retired(a):
                row["classification"] = "resolved"
                row["remarks"].append("Already linked to another account by an earlier decision.")
                continue
            twins = [b for b in self.facilities
                     if b is not a and b.get("parent_id") and b.get("parent_id") != self.op_id
                     and not is_retired(b) and same_site_accounts(a, b)]
            twins.sort(key=lambda b: (b.get("status") != ACTIVE,
                                      -len(self.contacts_by.get(b["account_id"], [])), b["account_id"]))
            base = {"location": None, "primary": {"role": "target", "account": account_view(a, contacts),
                                                  "signals": [], "confidence": None},
                    "ruled_out": [], "website_checked": len(self.locations)}
            unlisted = (f"None of the {len(self.locations)} communities on the website is at this address or "
                        "carries this name.")
            if twins:
                successor = twins[0]
                succ_parent = strip_parent_suffix(successor.get("parent_name"))
                related = [{"role": "account under the new operator",
                            "account": account_view(successor, self.contacts_by.get(successor["account_id"], [])),
                            "signals": [], "confidence": None}]
                sold = (f"Another account exists at the same address under {succ_parent}: "
                        f"{_label(successor)} ({successor['account_id']}). The facility appears to have changed "
                        f"hands from {self.op_name} to {succ_parent}.")
                if sop_blocked(a):
                    fields = {"chow_current_account": successor["account_id"]}
                    draft = Draft(
                        kind="chow_link_existing", subject=a["account_id"], group=group,
                        title=f"CHOW: link {_label(a)} to {_label(successor)} ({succ_parent})",
                        summary=(f"This {self.op_name} account is no longer on the website and the facility now has "
                                 f"an account under {succ_parent}. It should move to that parent, but it has revenue "
                                 "history with open AR, so the billing SOP keeps it exactly as it is. The successor "
                                 "account already exists, so nothing is created: the old account just points to it."),
                        confidence=0.8, recommendation="approve",
                        ops=[_patch(a, fields, guard=("lifetime_revenue", "outstanding_ar"))],
                        evidence=dict(base, related=related, sop=sop_summary(a),
                                      reasons=[unlisted, sold]),
                        essential=_essential_patch(a["account_id"], fields),
                    )
                else:
                    fields = {"duplicate_of_account": successor["account_id"], "status": INACTIVE,
                              "note": self._note(f"no longer a {self.op_name} community; the facility is now "
                                                 f"{successor['account_id']} ('{successor.get('name')}', "
                                                 f"{succ_parent}). Marked Inactive as a duplicate of that record.")}
                    draft = Draft(
                        kind="mark_duplicate", subject=a["account_id"], group=group,
                        title=f"Mark {_label(a)} as a duplicate of {_label(successor)} ({succ_parent})",
                        summary=(f"This {self.op_name} account is no longer on the website and the facility already "
                                 f"has an account under {succ_parent}. With no open AR to protect, the old record "
                                 "is retired as a duplicate of the current one."),
                        confidence=0.75, recommendation="approve",
                        ops=[_patch(a, fields, guard=("lifetime_revenue", "outstanding_ar"))],
                        evidence=dict(base, related=related, sop=sop_summary(a),
                                      reasons=[unlisted, sold]),
                        essential=_essential_patch(a["account_id"], fields),
                    )
            elif a.get("status") == ACTIVE:
                fields = {"status": NEEDS_REVIEW,
                          "note": self._note(f"no longer listed on the {self.op_name} website. Ownership may have "
                                             "changed or the community may have closed; confirm the current operator "
                                             "before outreach. Parent left unchanged until that is known.")}
                draft = Draft(
                    kind="flag_not_on_website", subject=a["account_id"], group=group,
                    title=f"Flag {_label(a)} for review: no longer on the {self.op_name} website",
                    summary=(f"The account is filed under {self.op_name} but the website no longer lists it, and the "
                             "CRM has no other account at this address that would show who runs it now. The status "
                             "is set to Needs Review with a note; the parent is not changed on a guess."),
                    confidence=0.7, recommendation="approve",
                    ops=[_patch(a, fields)],
                    evidence=dict(base, related=[], sop=None, reasons=[
                        unlisted,
                        "No other CRM account shares this address, so the new operator (if any) is unknown.",
                        "Needs Review rather than Inactive: the facility may still be a customer under a new owner.",
                    ]),
                    essential=_essential_patch(a["account_id"], fields),
                )
            else:
                row["classification"] = "resolved"
                row["remarks"].append(f"Not on the website; already marked {a.get('status')!r}.")
                continue
            self.drafts.append(draft)
            row["fingerprints"].append(draft.fingerprint)


def _count(values) -> dict:
    out: dict = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return out


def build_plan(locations: list[Location], accounts: list[dict], contacts: list[dict], *,
               operator_name: str, today: str) -> Plan:
    """Compare the website with the CRM and return every proposed change plus the per-location findings."""
    return _Planner(locations, accounts, contacts, operator_name, today).build()
