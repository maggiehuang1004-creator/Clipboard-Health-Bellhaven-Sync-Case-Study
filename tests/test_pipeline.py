"""End-to-end behaviour on a fake CRM: re-run safety, the write path, and the safety checks."""

import unittest

from bellhaven_sync import applier
from bellhaven_sync.config import Config
from bellhaven_sync.pipeline import run_pipeline
from bellhaven_sync.store import Store

from .fakes import OP, FakeCRM, account, contact, location, operator, parent, snapshot

HV = "001HARBOR"
CT = "001CEDAR"
JP = "001JUNIPER"


def world():
    """A small CRM with one of everything, and the website that goes with it."""
    accounts = [
        operator(), parent(HV, "Harborview Care Group"), parent(CT, "Cedar Trail Communities"),
        parent(JP, "Juniper Point Healthcare"),
        account("OK1", "Bellhaven of Goshen", street="1610 College Avenue", city="Goshen", state="IN", zip="46526"),
        account("REN", "Chesterton Senior Commons", street="1250 Northwest Franklin St", city="Chesterton",
                state="IN", zip="46304"),
        account("MOVE", "Bellhaven Crossings of Lima", parent=HV, street="3115 N Cole St", city="Lima", zip="45801",
                revenue=47000),
        account("CHOW", "Bellhaven of Marietta", parent=CT, street="805 Colegate Drive", city="Marietta",
                zip="45750", care="Skilled Nursing", revenue=51250, ar=3800),
        account("KEEP", "Bellhaven Shores of Erie", street="4930 W Lake Rd", city="Erie", state="PA", zip="16505"),
        account("DUP", "Harborview Shores of Erie", parent=HV, street="4930 West Lake Road", city="Erie",
                state="PA", zip="16505"),
        account("GONE", "Bellhaven of Coldwater", street="90 N Michigan Ave", city="Coldwater", state="MI",
                zip="49036"),
        account("LOOK", "Union Square Senior Living", parent=JP, street="240 Market St", city="New Albany",
                zip="43054"),
    ]
    locations = [
        location("Bellhaven of Goshen", "1610 College Ave", "Goshen", "IN", "46526"),
        location("Bellhaven of Chesterton", "1250 NW Franklin Street", "Chesterton", "IN", "46304"),
        location("Bellhaven Crossings of Lima", "3115 N Cole St", "Lima", "OH", "45801"),
        location("Bellhaven of Marietta", "805 Colegate Dr", "Marietta", "OH", "45750",
                 care=("Short-Term Rehabilitation & Nursing",), phone="(614) 337-1967"),
        location("Bellhaven Shores of Erie", "4930 W Lake Rd", "Erie", "PA", "16505"),
        location("Bellhaven at Union Square", "118 Union Square Dr", "New Albany", "OH", "43054"),
        location("Bellhaven of Batavia", "2000 Hospital Dr", "Batavia", "OH", "45103"),
    ]
    return accounts, locations


class Harness(unittest.TestCase):
    def setUp(self):
        accounts, self.locations = world()
        self.crm = FakeCRM(accounts, [contact("REN", "Karen Reyes")])
        self.store = Store(":memory:")
        self.config = Config(crm_token="test")

    def tearDown(self):
        self.store.close()

    def run_once(self, locations=None):
        current = self.locations if locations is None else locations
        return run_pipeline(self.config, self.store, crm=self.crm, crawl=lambda: snapshot(current),
                            today="2026-12-01")

    def pending(self, kind=None):
        return [p for p in self.store.list(("pending",)) if kind is None or p["kind"] == kind]

    def one(self, kind):
        found = self.pending(kind)
        self.assertEqual(len(found), 1, [p["title"] for p in self.pending()])
        return found[0]

    def approve(self, proposal):
        return applier.approve(self.store, self.crm, proposal["id"], reviewer="tester")


class IdempotencyTests(Harness):
    def test_first_run_fills_the_queue_and_writes_nothing(self):
        result = self.run_once()
        self.assertTrue(result.ok, result.error)
        self.assertEqual(sorted(p["kind"] for p in self.pending()),
                         ["chow_new_account", "create_account", "create_account", "flag_not_on_website",
                          "link_existing", "mark_duplicate", "rename", "reparent"])
        self.assertEqual(self.crm.writes, [])

    def test_second_run_proposes_nothing_new(self):
        first = self.run_once()
        second = self.run_once()
        self.assertEqual(first.stats["queue"]["new"], 8)
        self.assertEqual(second.stats["queue"]["new"], 0)
        self.assertEqual(second.stats["queue"]["still_pending"], 8)
        self.assertEqual(len(self.store.list()), 8)

    def test_rejected_proposal_is_never_proposed_again(self):
        self.run_once()
        rename = self.one("rename")
        applier.reject(self.store, rename["id"], reviewer="tester", note="keep the old name")
        again = self.run_once()
        self.assertEqual(again.stats["queue"]["new"], 0)
        self.assertEqual(again.stats["queue"]["already_rejected"], 1)
        self.assertEqual(self.store.get(rename["id"])["status"], "rejected")
        self.assertEqual(self.pending("rename"), [])
        self.assertEqual(self.crm.accounts["REN"]["name"], "Chesterton Senior Commons")

    def test_approved_proposals_land_in_the_crm_and_do_not_come_back(self):
        self.run_once()
        applier.reject(self.store, self.one("link_existing")["id"], reviewer="tester")
        for proposal in self.pending():
            outcome = self.approve(proposal)
            self.assertTrue(outcome["ok"], outcome)
        after = self.run_once()
        self.assertEqual(after.stats["drafts"], 0, [d.title for d in after.drafts])
        self.assertEqual(after.stats["queue"]["new"], 0)
        self.assertEqual(self.pending(), [])
        third = self.run_once()
        self.assertEqual(third.stats["queue"], {"new": 0, "still_pending": 0, "reopened": 0, "already_applied": 0,
                                                "already_rejected": 0, "superseded": 0})

    def test_pending_proposal_is_superseded_when_the_world_changes(self):
        self.run_once()
        rename = self.one("rename")
        self.crm.accounts["REN"]["name"] = "Bellhaven of Chesterton"   # someone fixed it by hand
        result = self.run_once()
        self.assertEqual(result.stats["queue"]["superseded"], 1)
        self.assertEqual(self.store.get(rename["id"])["status"], "superseded")


class ApplyTests(Harness):
    def setUp(self):
        super().setUp()
        self.run_once()

    def test_rename_writes_only_the_name_and_a_note(self):
        outcome = self.approve(self.one("rename"))
        self.assertTrue(outcome["ok"])
        self.assertEqual(self.crm.writes, [("PATCH", "REN", {
            "name": "Bellhaven of Chesterton",
            "note": self.crm.accounts["REN"]["note"],
        })])
        self.assertIn("renamed from 'Chesterton Senior Commons'", self.crm.accounts["REN"]["note"])

    def test_existing_note_is_kept_and_ours_appended(self):
        self.crm.accounts["REN"]["note"] = "Call after 3pm"
        self.assertTrue(self.approve(self.one("rename"))["ok"])
        note = self.crm.accounts["REN"]["note"]
        self.assertTrue(note.startswith("Call after 3pm\n[ownership-sync]"), note)

    def test_chow_creates_one_account_and_touches_nothing_but_the_pointer_on_the_old_one(self):
        before = dict(self.crm.accounts["CHOW"])
        outcome = self.approve(self.one("chow_new_account"))
        self.assertTrue(outcome["ok"], outcome)
        created = [call for call in self.crm.writes if call[0] == "POST"]
        self.assertEqual(len(created), 1)
        new_id = created[0][1]
        new = self.crm.accounts[new_id]
        self.assertEqual((new["name"], new["parent_id"], new["care_type"], new["billing_zip"]),
                         ("Bellhaven of Marietta", OP, "Skilled Nursing", "45750"))
        old = self.crm.accounts["CHOW"]
        changed = {k for k in old if old[k] != before[k]}
        self.assertEqual(changed, {"chow_current_account"})
        self.assertEqual(old["chow_current_account"], new_id)
        self.assertEqual((old["parent_id"], old["status"], old["note"]), (CT, "Active", ""))

    def test_chow_retry_after_a_failed_link_does_not_create_a_second_account(self):
        proposal = self.one("chow_new_account")
        self.crm.fail_next = ["PATCH"]                       # create works, linking the old account fails
        first = self.approve(proposal)
        self.assertFalse(first["ok"])
        self.assertEqual(self.store.get(proposal["id"])["status"], "failed")
        second = self.approve(self.store.get(proposal["id"]))
        self.assertTrue(second["ok"], second)
        self.assertEqual(len([c for c in self.crm.writes if c[0] == "POST"]), 1)
        self.assertTrue(self.crm.accounts["CHOW"]["chow_current_account"].startswith("001NEW"))

    def test_create_adopts_an_account_that_already_exists_for_the_address(self):
        self.crm.accounts["PRE"] = account("PRE", "Bellhaven of Batavia", street="2000 Hospital Drive",
                                           city="Batavia", zip="45103")
        batavia = next(p for p in self.pending("create_account") if "Batavia" in p["title"])
        self.assertTrue(self.approve(batavia)["ok"])
        self.assertEqual([c for c in self.crm.writes if c[0] == "POST"], [])

    def test_nothing_is_written_if_the_crm_changed_after_the_proposal_was_drafted(self):
        proposal = self.one("reparent")
        self.crm.accounts["MOVE"]["outstanding_ar"] = 2500   # AR appeared: the SOP now forbids the move
        outcome = self.approve(proposal)
        self.assertFalse(outcome["ok"])
        self.assertIn("changed since this was proposed", outcome["error"])
        self.assertEqual(self.crm.writes, [])
        self.assertEqual(self.store.get(proposal["id"])["status"], "pending")
        # the next run replaces it with the SOP-compliant proposal
        self.run_once()
        self.assertEqual(self.store.get(proposal["id"])["status"], "superseded")
        self.assertEqual(len(self.pending("chow_new_account")), 2)

    def test_applier_refuses_to_reparent_a_billing_protected_account_even_if_asked(self):
        proposal = self.one("reparent")
        forged = [{"op": "patch", "account_id": "CHOW", "fields": {"parent_id": OP}, "expect": {}}]
        self.store.update(proposal["id"], ops_json=__import__("json").dumps(forged))
        outcome = self.approve(self.store.get(proposal["id"]))
        self.assertFalse(outcome["ok"])
        self.assertIn("SOPViolation", outcome["error"])
        self.assertEqual(self.crm.accounts["CHOW"]["parent_id"], CT)
        self.assertEqual(self.crm.writes, [])

    def test_duplicate_is_pointed_at_the_survivor_and_deactivated(self):
        self.assertTrue(self.approve(self.one("mark_duplicate"))["ok"])
        dup = self.crm.accounts["DUP"]
        self.assertEqual((dup["duplicate_of_account"], dup["status"], dup["parent_id"]), ("KEEP", "Inactive", HV))

    def test_approving_one_alternative_closes_the_other(self):
        union = next(p for p in self.pending("create_account") if "Union Square" in p["title"])
        link = self.one("link_existing")
        outcome = self.approve(union)
        self.assertEqual(outcome["closed_alternatives"], [link["id"]])
        self.assertEqual(self.store.get(link["id"])["status"], "superseded")
        self.assertEqual(self.crm.accounts["LOOK"]["parent_id"], JP)   # the look-alike was not touched

    def test_a_decided_proposal_cannot_be_decided_twice(self):
        proposal = self.one("rename")
        self.approve(proposal)
        with self.assertRaises(applier.NotOpen):
            self.approve(proposal)
        with self.assertRaises(applier.NotOpen):
            applier.reject(self.store, proposal["id"], reviewer="tester")
        self.assertEqual(len(self.crm.writes), 1)

    def test_rejected_proposal_can_be_reopened(self):
        proposal = self.one("rename")
        applier.reject(self.store, proposal["id"], reviewer="tester")
        applier.reopen(self.store, proposal["id"], reviewer="tester")
        self.assertEqual(self.store.get(proposal["id"])["status"], "pending")

    def test_every_decision_and_api_call_is_in_the_audit_trail(self):
        proposal = self.one("rename")
        self.approve(proposal)
        events = [entry["event"] for entry in self.store.audit_for(proposal["id"])]
        self.assertEqual(events, ["proposed", "approved", "api_call", "applied"])


class SafetyTests(Harness):
    def test_a_collapsed_scrape_aborts_the_run_and_leaves_the_queue_alone(self):
        self.run_once()
        before = [(p["id"], p["status"]) for p in self.store.list()]
        result = self.run_once(self.locations[:2])     # 7 communities yesterday, 2 today
        self.assertFalse(result.ok)
        self.assertIn("communities scraped", result.error)
        self.assertEqual([(p["id"], p["status"]) for p in self.store.list()], before)
        self.assertEqual(self.store.last_run()["status"], "failed")

    def test_an_empty_scrape_aborts(self):
        result = self.run_once([])
        self.assertFalse(result.ok)
        self.assertEqual(self.store.list(), [])

    def test_a_crm_outage_fails_the_run_cleanly(self):
        def boom():
            raise RuntimeError("CRM unreachable")
        self.crm.list_accounts = boom
        result = self.run_once()
        self.assertFalse(result.ok)
        self.assertIn("CRM unreachable", result.error)

    def test_dry_run_stores_nothing(self):
        result = run_pipeline(self.config, self.store, crm=self.crm, crawl=lambda: snapshot(self.locations),
                              dry_run=True, today="2026-12-01")
        self.assertEqual(len(result.drafts), 8)
        self.assertEqual(self.store.list(), [])
        self.assertIsNone(self.store.last_run())


if __name__ == "__main__":
    unittest.main()
