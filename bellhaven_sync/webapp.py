"""Local review app (standard library only).

Shows every proposed change with its evidence. Approve writes that one change to
the CRM through the API; reject records the decision so it is not proposed
again. The server binds to 127.0.0.1 and every POST carries a per-process token,
so another web page open in the same browser cannot trigger a write.
"""

from __future__ import annotations

import html
import json
import secrets
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import applier
from . import normalize as N
from .config import Config
from .crm import CRMClient, CRMError
from .matcher import NEW_REF
from .pipeline import run_pipeline
from .store import OPEN_STATUSES, Store

KIND_LABELS = {
    "reparent": "Re-parent",
    "chow_new_account": "CHOW: new account",
    "chow_link_existing": "CHOW: link",
    "create_account": "Create account",
    "link_existing": "Possible match",
    "mark_duplicate": "Duplicate",
    "rename": "Rename",
    "fix_address": "Address fix",
    "flag_not_on_website": "Not on website",
}
KIND_ORDER = {kind: index for index, kind in enumerate(KIND_LABELS)}
FIELD_LABELS = {
    "name": "Name", "parent_id": "Parent account", "status": "Status", "note": "Note",
    "care_type": "Care type", "phone": "Phone", "billing_street": "Billing street",
    "billing_city": "Billing city", "billing_state": "Billing state", "billing_zip": "Billing zip",
    "chow_current_account": "CHOW current account", "duplicate_of_account": "Duplicate of",
}
CLASS_LABELS = {
    "match": "Confident match, no change needed",
    "fix": "Match that needs a fix",
    "create": "No CRM account yet",
    "chow": "Match blocked by billing SOP: new account needed",
    "unlisted": "Under the operator in the CRM, not on the website",
    "resolved": "Not on the website, already handled",
}

CSS = """
:root{--bg:#f4f5f7;--card:#fff;--ink:#1c2430;--muted:#5d6878;--line:#dfe3e9;--accent:#1f5f8b;
--ok:#1d7a46;--ok-bg:#e6f4ec;--no:#b3261e;--no-bg:#fbeceb;--warn:#8a5a00;--warn-bg:#fdf3dc;--na:#6b7280;--chip:#eef1f5}
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:var(--ink);background:var(--bg)}
a{color:var(--accent)}
code{font:13px/1.4 ui-monospace,SFMono-Regular,Consolas,monospace;background:var(--chip);padding:1px 5px;border-radius:4px}
.top{background:#16212e;color:#fff;display:flex;align-items:center;gap:22px;padding:12px 28px;position:sticky;top:0;z-index:5;flex-wrap:wrap}
.top .brand{font-weight:650;font-size:16px}.top .brand span{font-weight:400;opacity:.7;margin-left:8px}
.top nav{display:flex;gap:4px;flex:1}
.top nav a{color:#dbe4ee;text-decoration:none;padding:6px 12px;border-radius:6px}
.top nav a.on{background:#2b3b4e;color:#fff}.top nav a:hover{background:#243446}
.top .who{font-size:13px;opacity:.75}
main{max-width:1120px;margin:0 auto;padding:26px 28px 80px}
h1{font-size:24px;margin:0 0 4px}.lede{color:var(--muted);margin:0 0 18px;max-width:75ch}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 20px}
.chip{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px 12px;text-decoration:none;color:var(--ink);font-size:13px}
.chip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.flash{border-radius:8px;padding:12px 16px;margin:0 0 20px;border:1px solid}
.flash.ok{background:var(--ok-bg);border-color:#b7dcc6}.flash.err{background:var(--no-bg);border-color:#efc4c1}
.flash.info{background:var(--warn-bg);border-color:#efd9a4}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;margin:0 0 22px;overflow:hidden}
.card>header{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:14px 20px 0}
.tags{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.tag,.conf,.rec,.pill{font-size:12px;font-weight:600;border-radius:5px;padding:2px 8px;white-space:nowrap}
.tag{background:#e3edf5;color:#174a6e}
.conf.high{background:var(--ok-bg);color:var(--ok)}.conf.medium{background:var(--warn-bg);color:var(--warn)}.conf.low{background:var(--no-bg);color:var(--no)}
.rec.reject{background:var(--no);color:#fff}
.pill.pending{background:var(--warn-bg);color:var(--warn)}.pill.applied{background:var(--ok-bg);color:var(--ok)}
.pill.rejected,.pill.failed{background:var(--no-bg);color:var(--no)}.pill.superseded{background:var(--chip);color:var(--na)}
.pid{color:var(--muted);font-size:13px;white-space:nowrap}.pid a{color:inherit}
.card h2{font-size:18px;line-height:1.35;margin:8px 20px 4px}
.card .summary{margin:0 20px 14px;color:#333d4b;max-width:85ch}
.card section{padding:14px 20px;border-top:1px solid var(--line)}
.card h3{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:0 0 10px}
.card h3 code{text-transform:none;letter-spacing:0;margin-left:6px}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:600}
table.diff td:first-child{width:190px;color:var(--muted)}
td.old{background:var(--no-bg);color:#7a1d17}td.new{background:var(--ok-bg);color:#14532d;font-weight:600}
td.old.same{background:none;color:var(--ink)}
.op+.op{margin-top:14px}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
.panel{border:1px solid var(--line);border-radius:8px;padding:12px 14px;background:#fbfcfd;min-width:0}
.panel h4{margin:0 0 8px;font-size:13px;display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.panel h4 small{font-weight:400;color:var(--muted)}
.panel.site{border-left:4px solid #c9a227}.panel.crm{border-left:4px solid var(--accent)}
dl{display:grid;grid-template-columns:118px 1fr;gap:3px 10px;margin:0}
dt{color:var(--muted);font-size:13px}dd{margin:0;overflow-wrap:anywhere}
.money.owed{color:var(--no);font-weight:650}
ul.signals{list-style:none;margin:12px 0 0;padding:0;display:grid;gap:4px}
ul.signals li{padding:4px 10px;border-radius:6px;font-size:14px}
ul.signals li b{display:inline-block;min-width:118px}
li.ok{background:var(--ok-bg)}li.no{background:var(--no-bg)}li.na{background:var(--chip);color:#4b5563}
.sop{margin-top:12px;padding:10px 14px;border-radius:8px;border:1px solid}
.sop.blocked{background:var(--no-bg);border-color:#efc4c1}.sop.clear{background:var(--ok-bg);border-color:#b7dcc6}
ul.reasons{margin:12px 0 0;padding-left:20px}ul.reasons li{margin:3px 0;max-width:90ch}
details{margin-top:12px}summary{cursor:pointer;color:var(--accent);font-weight:600}
.actions{display:flex;gap:12px;align-items:center;flex-wrap:wrap;background:#fafbfc}
.actions form{display:flex;gap:8px;align-items:center;margin:0}
.actions input[type=text]{border:1px solid var(--line);border-radius:6px;padding:7px 10px;font:inherit;width:260px}
.btn{font:inherit;font-weight:650;border-radius:6px;padding:8px 16px;border:1px solid transparent;cursor:pointer;text-decoration:none;display:inline-block}
.btn.approve{background:var(--ok);color:#fff}.btn.reject{background:#fff;color:var(--no);border-color:#e3b3af}
.btn.reject.strong{background:var(--no);color:#fff;border-color:var(--no)}
.btn.ghost{background:transparent;color:#fff;border-color:#4a5d73}.btn.plain{background:#fff;color:var(--ink);border-color:var(--line)}
.btn:hover{filter:brightness(.95)}
.outcome{background:#fafbfc}
.muted{color:var(--muted)}.small{font-size:13px}
.tablebox{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow-x:auto;margin:0 0 26px}
.tablebox td,.tablebox th{padding:9px 14px}
h2.sec{font-size:17px;margin:28px 0 10px}
pre{background:#101820;color:#e6edf3;padding:12px 14px;border-radius:8px;overflow-x:auto;font:12.5px/1.5 ui-monospace,Consolas,monospace;margin:6px 0 0}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:10px;padding:36px;text-align:center;color:var(--muted)}
"""


def e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _confidence(value: float) -> tuple[str, str]:
    if value >= 0.85:
        return "high", "High confidence"
    if value >= 0.6:
        return "medium", "Medium confidence"
    return "low", "Low confidence"


class App:
    """Rendering and actions, independent of the HTTP plumbing so it can be tested directly."""

    def __init__(self, config: Config, store: Store, crm: CRMClient | None = None) -> None:
        self.config = config
        self.store = store
        self._crm = crm
        self.csrf = secrets.token_urlsafe(24)

    @property
    def crm(self) -> CRMClient:
        if self._crm is None:
            self._crm = CRMClient(self.config.crm_api_base, self.config.crm_token)
        return self._crm

    # ------------------------------------------------------------------ shared bits
    def _findings(self) -> dict:
        run = self.store.last_run(ok_only=True)
        return (run or {}).get("findings") or {}

    def _names(self, proposal: dict | None = None) -> dict[str, str]:
        """account id -> display name, from the last run and from the proposal's own evidence."""
        names: dict[str, str] = {}
        operator = self._findings().get("operator")
        if operator:
            names[operator["account_id"]] = operator.get("name") or ""
        if proposal:
            evidence = proposal.get("evidence") or {}
            blocks = [evidence.get("primary")] + list(evidence.get("related") or [])
            for block in blocks:
                if not block:
                    continue
                account = block["account"]
                names[account["account_id"]] = account.get("name") or ""
                if account.get("parent_id"):
                    names.setdefault(account["parent_id"], account.get("parent_name") or "")
        return names

    def _crm_link(self, account_id: str | None, text: str = "open in CRM") -> str:
        url = self.config.crm_browser_url(account_id) if account_id and account_id != NEW_REF else None
        if not url:
            return ""
        return f'<a href="{e(url)}" target="_blank" rel="noopener">{e(text)} &#8599;</a>'

    def page(self, title: str, body: str, active: str) -> str:
        counts = self.store.counts()
        waiting = sum(counts.get(s, 0) for s in OPEN_STATUSES)
        decided = counts.get("applied", 0) + counts.get("rejected", 0)
        links = [("queue", "/queue", f"Review queue ({waiting})"), ("locations", "/locations", "Locations"),
                 ("history", "/history", f"Decisions ({decided})"), ("runs", "/runs", "Runs")]
        nav = "".join(f'<a href="{href}" class="{"on" if key == active else ""}">{e(label)}</a>'
                      for key, href, label in links)
        return (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{e(title)} - Ownership Sync</title><style>{CSS}</style></head><body>"
            f"<header class=\"top\"><div class=\"brand\">Ownership Sync<span>{e(self.config.operator_name)}</span></div>"
            f"<nav>{nav}</nav><span class=\"who\">Reviewing as {e(self.config.reviewer)}</span>"
            f"<form method=\"post\" action=\"/run\"><input type=\"hidden\" name=\"csrf\" value=\"{e(self.csrf)}\">"
            "<button class=\"btn ghost\" title=\"Scrape the website, re-read the CRM and refresh the queue. "
            "Never writes to the CRM.\">Run pipeline now</button></form></header>"
            f"<main>{body}</main></body></html>"
        )

    # ------------------------------------------------------------------ proposal card
    def _value(self, field: str, value, names: dict[str, str]) -> str:
        if value == NEW_REF:
            return "<i>the new account created in step 1</i>"
        if value in (None, ""):
            return '<span class="muted">empty</span>'
        if field in ("parent_id", "duplicate_of_account", "chow_current_account"):
            label = names.get(value)
            return f"{e(label)} <span class=\"muted small\">{e(value)}</span>" if label else e(value)
        return e(value)

    def _ops(self, proposal: dict, names: dict[str, str]) -> str:
        blocks = []
        many = len(proposal["ops"]) > 1
        status = proposal["status"]
        if status == "applied":
            before_label, after_label = "Before", "Written to the CRM"
        elif status in OPEN_STATUSES:
            before_label, after_label = "Now in the CRM", "After approval"
        else:
            before_label, after_label = "In the CRM when proposed", "Proposed (not written)"
        done = (proposal.get("result") or {}).get("steps") or []
        for index, op in enumerate(proposal["ops"], 1):
            step = f"Step {index}: " if many else ""
            outcome = ""
            if index <= len(done):
                result = done[index - 1]
                what = "already existed, nothing created" if result.get("adopted") else "done"
                outcome = (f' <span class="small muted" style="text-transform:none;letter-spacing:0">&rarr; {what}: '
                           f'{e(result.get("account_id"))} {self._crm_link(result.get("account_id"), "view in CRM")}'
                           "</span>")
            if op["op"] == "create":
                rows = "".join(
                    f"<tr><td>{e(FIELD_LABELS.get(k, k))}</td><td class=\"new\">{self._value(k, v, names)}</td></tr>"
                    for k, v in op["fields"].items())
                blocks.append(f'<div class="op"><h3>{step}create a new account <code>POST /accounts</code>{outcome}</h3>'
                              f'<table class="diff"><thead><tr><th>Field</th><th>Value</th></tr></thead>'
                              f"<tbody>{rows}</tbody></table></div>")
                continue
            target = op["account_id"]
            rows = ""
            for key, value in op["fields"].items():
                if key == "note":
                    rows += (f"<tr><td>Note (appended)</td><td class=\"old same\"><span class=\"muted\">kept</span></td>"
                             f"<td class=\"new\">{e(value)}</td></tr>")
                else:
                    before = (op.get("expect") or {}).get(key)
                    rows += (f"<tr><td>{e(FIELD_LABELS.get(key, key))}</td>"
                             f"<td class=\"old\">{self._value(key, before, names)}</td>"
                             f"<td class=\"new\">{self._value(key, value, names)}</td></tr>")
            who = names.get(target)
            label = f"{e(who)} " if who else ""
            path = "/accounts/" + ("{new id}" if target == NEW_REF else target)
            blocks.append(f'<div class="op"><h3>{step}update {label}<code>PATCH {e(path)}</code>{outcome}</h3>'
                          f'<table class="diff"><thead><tr><th>Field</th><th>{before_label}</th>'
                          f"<th>{after_label}</th></tr></thead><tbody>{rows}</tbody></table></div>")
        return "".join(blocks)

    def _site_panel(self, location: dict) -> str:
        via = ", ".join(location.get("found_via") or []) or "unknown"
        return (
            '<div class="panel site"><h4><span>Website listing</span>'
            f'<a href="{e(location["url"])}" target="_blank" rel="noopener">open page &#8599;</a></h4><dl>'
            f"<dt>Name</dt><dd><b>{e(location['name'])}</b></dd>"
            f"<dt>Address</dt><dd>{e(location['street'])}<br>{e(location['city'])}, {e(location['state'])} "
            f"{e(location['zip'])}</dd>"
            f"<dt>Care offerings</dt><dd>{e(', '.join(location.get('care_offerings') or []))}</dd>"
            f"<dt>Administrator</dt><dd>{e(location.get('administrator'))}</dd>"
            f"<dt>Phone</dt><dd>{e(location.get('phone'))}</dd>"
            f"<dt>Linked from</dt><dd class=\"small\">{e(via)}</dd></dl></div>"
        )

    def _account_panel(self, block: dict, heading: str) -> str:
        a = block["account"]
        contacts = "; ".join(f"{c.get('name')} ({c.get('title')})" for c in a.get("contacts") or []) or "none"
        owed = "owed" if (a.get("outstanding_ar") or 0) > 0 else ""
        extra = ""
        if a.get("duplicate_of_account"):
            extra += f"<dt>Duplicate of</dt><dd>{e(a['duplicate_of_account'])}</dd>"
        if a.get("chow_current_account"):
            extra += f"<dt>CHOW current</dt><dd>{e(a['chow_current_account'])}</dd>"
        if a.get("note"):
            extra += f"<dt>Note</dt><dd class=\"small\">{e(a['note'])}</dd>"
        return (
            f'<div class="panel crm"><h4><span>{e(heading)}</span>{self._crm_link(a["account_id"])}</h4><dl>'
            f"<dt>Name</dt><dd><b>{e(a.get('name'))}</b> <span class=\"muted small\">{e(a['account_id'])}</span></dd>"
            f"<dt>Parent</dt><dd>{e(a.get('parent_name') or 'none')}</dd>"
            f"<dt>Address</dt><dd>{e(a.get('billing_street'))}<br>{e(a.get('billing_city'))}, "
            f"{e(a.get('billing_state'))} {e(a.get('billing_zip'))}</dd>"
            f"<dt>Care type</dt><dd>{e(a.get('care_type'))}</dd>"
            f"<dt>Phone</dt><dd>{e(a.get('phone'))}</dd>"
            f"<dt>Status</dt><dd>{e(a.get('status'))}</dd>"
            f"<dt>Lifetime revenue</dt><dd>{e(N.money(a.get('lifetime_revenue')))}</dd>"
            f"<dt>Outstanding AR</dt><dd class=\"money {owed}\">{e(N.money(a.get('outstanding_ar')))}</dd>"
            f"<dt>Contacts</dt><dd class=\"small\">{e(contacts)}</dd>{extra}</dl></div>"
        )

    def _signals(self, rows: list[dict]) -> str:
        if not rows:
            return ""
        items = ""
        for row in rows:
            state = {True: ("ok", "&#10003;"), False: ("no", "&#10007;")}.get(row["ok"], ("na", "&ndash;"))
            items += f'<li class="{state[0]}">{state[1]} <b>{e(row["label"])}</b> {e(row["detail"])}</li>'
        return f'<ul class="signals">{items}</ul>'

    def _evidence(self, proposal: dict) -> str:
        evidence = proposal.get("evidence") or {}
        panels = ""
        if evidence.get("location"):
            panels += self._site_panel(evidence["location"])
        primary = evidence.get("primary")
        if primary:
            panels += self._account_panel(primary, "CRM account this proposal changes"
                                          if primary.get("role") == "target" else "CRM account")
        for block in evidence.get("related") or []:
            panels += self._account_panel(block, "CRM: " + block.get("role", "related account"))
        out = f'<div class="cols">{panels}</div>' if panels else ""
        if primary and primary.get("signals"):
            out += ('<h3 style="margin-top:16px">Website listing compared with the CRM account being changed</h3>'
                    + self._signals(primary["signals"]))
        sop = evidence.get("sop")
        if sop:
            css = "blocked" if sop["blocked"] else "clear"
            out += f'<div class="sop {css}"><b>Billing SOP check.</b> {e(sop["text"])}</div>'
        reasons = evidence.get("reasons") or []
        if reasons:
            out += "<ul class=\"reasons\">" + "".join(f"<li>{e(r)}</li>" for r in reasons) + "</ul>"
        ruled = evidence.get("ruled_out") or []
        if ruled:
            rows = "".join(
                f"<tr><td>{e(r['name'])}<br><span class=\"muted small\">{e(r['account_id'])}</span></td>"
                f"<td>{e(r['parent_name'])}</td><td>{e(r['address'])}</td><td>{e(r['why'])}</td></tr>" for r in ruled)
            out += (f"<details open><summary>Look-alikes that were ruled out ({len(ruled)})</summary>"
                    "<table><thead><tr><th>Account</th><th>Parent</th><th>Address</th><th>Why it is not a match</th>"
                    f"</tr></thead><tbody>{rows}</tbody></table></details>")
        return out

    def card(self, proposal: dict, *, back: str = "/queue", detail: bool = False) -> str:
        names = self._names(proposal)
        css, label = _confidence(proposal["confidence"])
        tags = (f'<span class="tag">{e(KIND_LABELS.get(proposal["kind"], proposal["kind"]))}</span>'
                f'<span class="conf {css}">{label} &middot; {proposal["confidence"]:.0%}</span>')
        if proposal["recommendation"] == "reject":
            tags += '<span class="rec reject">Tool suggests: reject</span>'
        if proposal["status"] != "pending":
            tags += f'<span class="pill {e(proposal["status"])}">{e(proposal["status"])}</span>'
        pid = proposal["id"]
        heading = {"applied": "What was written to the CRM",
                   "rejected": "What this would have written (rejected: nothing was written)",
                   "superseded": "What this would have written (superseded: nothing was written)",
                   }.get(proposal["status"], "What approving this writes to the CRM")
        body = (
            f'<article class="card" id="p{pid}"><header><div class="tags">{tags}</div>'
            f'<span class="pid"><a href="/p/{pid}">#{pid}</a></span></header>'
            f'<h2>{e(proposal["title"])}</h2><p class="summary">{e(proposal["summary"])}</p>'
            f'<section><h3>{heading}</h3>{self._ops(proposal, names)}</section>'
            f'<section><h3>Evidence</h3>{self._evidence(proposal)}</section>'
        )
        if proposal.get("error"):
            body += f'<section><div class="flash err" style="margin:0">{e(proposal["error"])}</div></section>'
        hidden = (f'<input type="hidden" name="csrf" value="{e(self.csrf)}">'
                  f'<input type="hidden" name="back" value="{e(back)}">')
        if proposal["status"] in OPEN_STATUSES:
            advised_against = proposal["recommendation"] == "reject"
            if proposal["status"] == "failed":
                approve_label = "Retry: approve &amp; write to CRM"
            elif advised_against:
                approve_label = "Approve anyway &amp; write to CRM"
            else:
                approve_label = "Approve &amp; write to CRM"
            # One form, two submit buttons, so the note travels with either decision. When the tool advises
            # against a proposal, Reject becomes the prominent button.
            body += (
                f'<section class="actions"><form method="post" action="/p/{pid}/approve">{hidden}'
                '<input type="text" name="note" placeholder="Optional note for the audit trail" maxlength="300">'
                f'<button class="btn {"plain" if advised_against else "approve"}">{approve_label}</button>'
                f'<button class="btn reject {"strong" if advised_against else ""}" '
                f'formaction="/p/{pid}/reject">Reject</button></form></section>'
            )
        else:
            who = (f' by {e(proposal.get("decided_by"))} at {e(proposal.get("decided_at"))}'
                   if proposal.get("decided_by") else "")
            note = f' &middot; note: {e(proposal["decision_note"])}' if proposal.get("decision_note") else ""
            links = " ".join(self._crm_link(step.get("account_id"), "view " + step.get("account_id", ""))
                             for step in ((proposal.get("result") or {}).get("steps") or []))
            reopen = ""
            if proposal["status"] == "rejected":
                reopen = (f'<form method="post" action="/p/{pid}/reopen" style="margin-left:auto">{hidden}'
                          '<button class="btn plain">Reopen</button></form>')
            body += (f'<section class="actions outcome"><span><b>{e(proposal["status"].capitalize())}</b>{who}{note}'
                     f'</span><span>{links}</span>{reopen}</section>')
        if detail:
            body += self._audit(pid)
        return body + "</article>"

    def _audit(self, proposal_id: int) -> str:
        rows = ""
        for entry in self.store.audit_for(proposal_id):
            detail = json.dumps(entry.get("detail"), indent=2) if entry.get("detail") is not None else ""
            rows += (f"<tr><td class=\"small\">{e(entry['ts'])}</td><td><b>{e(entry['event'])}</b></td>"
                     f"<td><pre>{e(detail)}</pre></td></tr>")
        return ("<section><h3>Audit trail</h3><table><thead><tr><th>When (UTC)</th><th>Event</th><th>Detail</th>"
                f"</tr></thead><tbody>{rows}</tbody></table></section>")

    def _banner(self, query: dict) -> str:
        if query.get("msg"):
            level = query.get("level", ["info"])[0]
            level = level if level in ("ok", "err", "info") else "info"
            return f'<div class="flash {level}">{e(query["msg"][0])}</div>'
        if not query.get("done"):
            return ""
        try:
            proposal = self.store.get(int(query["done"][0]))
        except ValueError:
            proposal = None
        if not proposal:
            return ""
        pid, title = proposal["id"], e(proposal["title"])
        if proposal["status"] == "applied":
            links = " &middot; ".join(
                self._crm_link(step.get("account_id"), "view " + step.get("account_id", "") + " in the CRM")
                for step in ((proposal.get("result") or {}).get("steps") or []))
            return (f'<div class="flash ok"><b>Applied #{pid}.</b> {title}<br>{links} &middot; '
                    f'<a href="/p/{pid}">audit trail</a></div>')
        if proposal["status"] == "rejected":
            return (f'<div class="flash info"><b>Rejected #{pid}.</b> {title}<br>Nothing was written. It will not be '
                    f'proposed again. <a href="/p/{pid}">details</a></div>')
        return (f'<div class="flash err"><b>#{pid} was not applied.</b> {title}<br>{e(proposal.get("error"))} '
                f'<a href="/p/{pid}">details</a></div>')

    # ------------------------------------------------------------------ pages
    def queue_page(self, query: dict) -> str:
        kind = query.get("kind", [""])[0]
        everything = self.store.list(OPEN_STATUSES)
        shown = [p for p in everything if not kind or p["kind"] == kind]
        lead = {}
        for p in everything:
            lead[p["grp"]] = min(lead.get(p["grp"], 99), KIND_ORDER.get(p["kind"], 99))
        shown.sort(key=lambda p: (lead[p["grp"]], p["grp"], KIND_ORDER.get(p["kind"], 99), p["id"]))
        counts: dict[str, int] = {}
        for p in everything:
            counts[p["kind"]] = counts.get(p["kind"], 0) + 1
        chips = f'<a class="chip {"" if kind else "on"}" href="/queue">All ({len(everything)})</a>'
        for key in KIND_LABELS:
            if counts.get(key):
                chips += (f'<a class="chip {"on" if kind == key else ""}" href="/queue?kind={key}">'
                          f"{e(KIND_LABELS[key])} ({counts[key]})</a>")
        back = "/queue" + (f"?kind={urllib.parse.quote(kind)}" if kind else "")
        run = self.store.last_run()
        if run is None:
            cards = ('<div class="empty">No pipeline run yet. Press <b>Run pipeline now</b> (top right) or run '
                     "<code>python -m bellhaven_sync run</code>.</div>")
        elif not shown:
            cards = '<div class="empty">Nothing is waiting for review.</div>'
        else:
            cards = "".join(self.card(p, back=back) for p in shown)
        last = (f"Last run #{run['id']} {e(run['status'])} at {e(run['started_at'])} UTC." if run else "")
        body = (
            "<h1>Review queue</h1>"
            f'<p class="lede">{len(everything)} proposed change(s) waiting. Nothing is written to the CRM until you '
            f"approve it here; a rejection is remembered and not proposed again. {last}</p>"
            f'{self._banner(query)}<div class="chips">{chips}</div>{cards}'
        )
        return self.page("Review queue", body, "queue")

    def proposal_page(self, proposal_id: int, query: dict) -> str | None:
        proposal = self.store.get(proposal_id)
        if proposal is None:
            return None
        body = (f'<p><a href="/queue">&larr; Review queue</a> &middot; <a href="/history">Decisions</a></p>'
                f"{self._banner(query)}{self.card(proposal, back=f'/p/{proposal_id}', detail=True)}")
        return self.page(f"Proposal #{proposal_id}", body, "")

    def history_page(self, query: dict) -> str:
        decided = self.store.list(("applied", "rejected", "superseded"))
        decided.sort(key=lambda p: (p.get("decided_at") or p.get("updated_at") or ""), reverse=True)
        rows = ""
        for p in decided:
            links = " ".join(self._crm_link(step.get("account_id"), "CRM")
                             for step in ((p.get("result") or {}).get("steps") or []))
            rows += (f'<tr><td><a href="/p/{p["id"]}">#{p["id"]}</a></td>'
                     f'<td><span class="pill {e(p["status"])}">{e(p["status"])}</span></td>'
                     f'<td>{e(KIND_LABELS.get(p["kind"], p["kind"]))}</td><td>{e(p["title"])}'
                     f'{"<br><span class=muted>" + e(p["decision_note"]) + "</span>" if p.get("decision_note") else ""}'
                     f'</td><td class="small">{e(p.get("decided_by") or "pipeline")}<br>'
                     f'{e(p.get("decided_at") or p.get("updated_at"))}</td><td class="small">{links}</td></tr>')
        table = (f'<div class="tablebox"><table><thead><tr><th>#</th><th>Outcome</th><th>Type</th><th>Change</th>'
                 f"<th>Decided</th><th></th></tr></thead><tbody>{rows}</tbody></table></div>"
                 if rows else '<div class="empty">No decisions yet.</div>')
        body = ("<h1>Decisions</h1><p class=\"lede\">Everything that has been approved, rejected or superseded. "
                "Decided items are never proposed again; open one to see the exact API calls.</p>"
                f"{self._banner(query)}{table}")
        return self.page("Decisions", body, "history")

    def locations_page(self, query: dict) -> str:
        findings = self._findings()
        if not findings:
            return self.page("Locations", '<h1>Locations</h1><div class="empty">No successful run yet.</div>',
                             "locations")
        fingerprints = [f for row in findings["locations"] + findings["crm_only"] for f in row["fingerprints"]]
        proposals = self.store.by_fingerprints(fingerprints)

        def proposal_links(row: dict) -> str:
            out = []
            for fingerprint in row["fingerprints"]:
                p = proposals.get(fingerprint)
                if p:
                    out.append(f'<a href="/p/{p["id"]}">#{p["id"]}</a> '
                               f'<span class="pill {e(p["status"])}">{e(p["status"])}</span>')
            return "<br>".join(out) or '<span class="muted">none</span>'

        counts: dict[str, int] = {}
        rows = ""
        for row in findings["locations"]:
            counts[row["classification"]] = counts.get(row["classification"], 0) + 1
            if row.get("account_id"):
                match = (f'{e(row["account_name"])}<br><span class="muted small">{e(row["account_id"])} &middot; '
                         f'{e((row.get("match_tier") or "").replace("_", " "))} &middot; '
                         f'{row["confidence"]:.0%}</span> {self._crm_link(row["account_id"], "CRM")}')
            else:
                match = '<span class="muted">no account</span>'
            extra = len([c for c in row.get("cluster", []) if c["account_id"] != row.get("account_id")])
            if extra:
                match += f'<br><span class="small">+{extra} other account(s) at this address</span>'
            remarks = "".join(f'<br><span class="small muted">{e(r)}</span>' for r in row.get("remarks", []))
            rows += (f'<tr><td><a href="{e(row["url"])}" target="_blank" rel="noopener">{e(row["name"])}</a><br>'
                     f'<span class="muted small">{e(row["address"])}</span></td><td>{match}</td>'
                     f'<td>{e(CLASS_LABELS.get(row["classification"], row["classification"]))}{remarks}</td>'
                     f"<td>{proposal_links(row)}</td></tr>")
        crm_rows = ""
        for row in findings["crm_only"]:
            remarks = "".join(f'<br><span class="small muted">{e(r)}</span>' for r in row.get("remarks", []))
            crm_rows += (f'<tr><td>{e(row["name"])}<br><span class="muted small">{e(row["account_id"])}</span> '
                         f'{self._crm_link(row["account_id"], "CRM")}</td><td>{e(row["address"])}</td>'
                         f'<td>{e(CLASS_LABELS.get(row["classification"], row["classification"]))}{remarks}</td>'
                         f"<td>{proposal_links(row)}</td></tr>")
        summary = " &middot; ".join(f"{e(CLASS_LABELS.get(k, k))}: <b>{v}</b>" for k, v in sorted(counts.items()))
        body = (
            "<h1>Locations</h1>"
            f'<p class="lede">Every community found on the website in the last run and the CRM account that '
            f"represents it. {len(findings['locations'])} communities. {summary}</p>"
            '<div class="tablebox"><table><thead><tr><th>Website community</th><th>CRM account</th>'
            f"<th>Classification</th><th>Proposals</th></tr></thead><tbody>{rows}</tbody></table></div>"
            f'<h2 class="sec">Filed under {e(self.config.operator_name)} in the CRM but not on the website</h2>'
            + ('<div class="tablebox"><table><thead><tr><th>CRM account</th><th>Address</th><th>Classification</th>'
               f"<th>Proposals</th></tr></thead><tbody>{crm_rows}</tbody></table></div>" if crm_rows
               else '<div class="empty">None.</div>')
        )
        return self.page("Locations", body, "locations")

    def runs_page(self, query: dict) -> str:
        rows = ""
        for run in self.store.runs():
            stats = run.get("stats") or {}
            queue = stats.get("queue") or {}
            if run["status"] == "ok":
                decided = queue.get("already_applied", 0) + queue.get("already_rejected", 0)
                detail = (f"{stats.get('locations')} communities, {stats.get('accounts')} accounts &rarr; "
                          f"{stats.get('drafts')} changes needed. Queue: <b>{queue.get('new', 0)} new</b>, "
                          f"{queue.get('still_pending', 0)} still pending, {decided} already decided (not "
                          f"re-proposed), {queue.get('superseded', 0)} superseded.")
                detail += "".join(f'<br><span class="small muted">{e(w)}</span>' for w in stats.get("warnings", []))
            else:
                detail = f'<span style="color:var(--no)">{e(run.get("error") or "")}</span>'
            rows += (f'<tr><td>#{run["id"]}</td><td class="small">{e(run["started_at"])}</td>'
                     f'<td>{e(run.get("trigger"))}</td><td><span class="pill '
                     f'{"applied" if run["status"] == "ok" else "failed"}">{e(run["status"])}</span></td>'
                     f"<td>{detail}</td></tr>")
        table = ('<div class="tablebox"><table><thead><tr><th>Run</th><th>Started (UTC)</th><th>Trigger</th>'
                 f"<th>Status</th><th>Result</th></tr></thead><tbody>{rows}</tbody></table></div>"
                 if rows else '<div class="empty">No runs yet.</div>')
        body = ("<h1>Runs</h1><p class=\"lede\">Each run scrapes the website, reads the CRM and reconciles the "
                "result with the decision ledger. A run never writes to the CRM.</p>"
                f"{self._banner(query)}{table}")
        return self.page("Runs", body, "runs")

    # ------------------------------------------------------------------ actions
    def decide(self, proposal_id: int, action: str, note: str) -> None:
        reviewer = self.config.reviewer
        if action == "approve":
            applier.approve(self.store, self.crm, proposal_id, reviewer=reviewer, note=note)
        elif action == "reject":
            applier.reject(self.store, proposal_id, reviewer=reviewer, note=note)
        elif action == "reopen":
            applier.reopen(self.store, proposal_id, reviewer=reviewer)
        else:
            raise KeyError(action)

    def run_now(self) -> tuple[str, str]:
        result = run_pipeline(self.config, self.store, crm=self.crm, trigger="review app")
        if not result.ok:
            return "err", f"Run failed: {result.error}"
        queue = result.stats.get("queue", {})
        decided = queue.get("already_applied", 0) + queue.get("already_rejected", 0)
        return "ok", (f"Run #{result.run_id} finished: {queue.get('new', 0)} new proposal(s), "
                      f"{queue.get('still_pending', 0)} still pending, {decided} already decided and not re-proposed, "
                      f"{queue.get('superseded', 0)} superseded.")


def _handler(app: App, allowed_hosts: set[str]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "OwnershipSync/1.0"

        def log_message(self, format, *args):  # keep the console quiet apart from writes
            if self.command == "POST":
                super().log_message(format, *args)

        def _send(self, status: int, body: str, content_type: str = "text/html; charset=utf-8") -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").lower() in allowed_hosts

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, "forbidden host", "text/plain")
            url = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(url.query)
            path = url.path.rstrip("/") or "/"
            try:
                if path == "/":
                    return self._redirect("/queue")
                if path == "/queue":
                    return self._send(200, app.queue_page(query))
                if path == "/locations":
                    return self._send(200, app.locations_page(query))
                if path == "/history":
                    return self._send(200, app.history_page(query))
                if path == "/runs":
                    return self._send(200, app.runs_page(query))
                if path.startswith("/p/") and path[3:].isdigit():
                    page = app.proposal_page(int(path[3:]), query)
                    if page:
                        return self._send(200, page)
                return self._send(404, app.page("Not found", '<div class="empty">Page not found.</div>', ""))
            except Exception as exc:  # show the error rather than a blank page
                return self._send(500, app.page("Error", f'<div class="flash err">{e(type(exc).__name__)}: {e(exc)}</div>', ""))

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, "forbidden host", "text/plain")
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8")) if length else {}
            if not secrets.compare_digest(form.get("csrf", [""])[0], app.csrf):
                return self._send(403, "This form has expired (the app was restarted). Go back and reload the page.",
                                  "text/plain")
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            back = form.get("back", ["/queue"])[0]
            if not (back.startswith("/queue") or back.startswith("/p/")) or "//" in back or "\\" in back:
                back = "/queue"
            joiner = "&" if "?" in back else "?"
            if path == "/run":
                level, message = app.run_now()
                return self._redirect("/runs?" + urllib.parse.urlencode({"level": level, "msg": message}))
            parts = path.split("/")
            if len(parts) == 4 and parts[1] == "p" and parts[2].isdigit() and parts[3] in ("approve", "reject", "reopen"):
                proposal_id = int(parts[2])
                try:
                    app.decide(proposal_id, parts[3], form.get("note", [""])[0].strip()[:300])
                except (applier.NotOpen, KeyError, CRMError) as exc:
                    return self._redirect(back + joiner + urllib.parse.urlencode({"level": "err", "msg": str(exc)}))
                if parts[3] == "reopen":
                    return self._redirect(f"/p/{proposal_id}")
                return self._redirect(f"{back}{joiner}done={proposal_id}")
            return self._send(404, "not found", "text/plain")

    return Handler


def serve(config: Config, host: str = "127.0.0.1", port: int = 8000) -> None:
    store = Store(config.db_path)
    app = App(config, store)
    allowed = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", host)}
    server = HTTPServer((host, port), _handler(app, allowed))
    print(f"Review app: http://{host}:{port}/queue   (Ctrl+C to stop)")
    if not config.crm_token:
        print("warning: CRM_API_TOKEN is not set; approvals and runs will fail until it is")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
        store.close()
