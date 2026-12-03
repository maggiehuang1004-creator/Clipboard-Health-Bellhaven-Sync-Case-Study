"""One test per matching rule, each on a tiny hand-built CRM so the rule under test is obvious."""

import unittest

from bellhaven_sync.matcher import MatchError, build_plan

from .fakes import OP, OPERATOR_NAME, account, contact, location, operator, parent

HV = "001HARBOR"
CT = "001CEDAR"
JP = "001JUNIPER"


def plan(locations, accounts, contacts=()):
    accounts = [operator(), parent(HV, "Harborview Care Group"), parent(CT, "Cedar Trail Communities"),
                parent(JP, "Juniper Point Healthcare")] + list(accounts)
    return build_plan(locations, accounts, list(contacts), operator_name=OPERATOR_NAME, today="2026-12-01")


def kinds(result):
    return sorted(d.kind for d in result.drafts)


def only(result, kind):
    found = [d for d in result.drafts if d.kind == kind]
    assert len(found) == 1, f"expected one {kind}, got {[d.title for d in result.drafts]}"
    return found[0]


class ConfidentMatchTests(unittest.TestCase):
    def test_same_address_under_the_operator_needs_nothing(self):
        result = plan([location("Bellhaven of Goshen", "1610 College Ave", "Goshen", "IN", "46526")],
                      [account("A1", "Bellhaven of Goshen", street="1610 College Avenue", city="Goshen", state="IN",
                               zip="46526", phone="(517) 409-8156")])
        self.assertEqual(result.drafts, [])
        self.assertEqual(result.locations[0]["classification"], "match")
        self.assertEqual(result.locations[0]["account_id"], "A1")

    def test_po_box_billing_address_still_matches_and_is_left_alone(self):
        result = plan([location("Bellhaven of Ashtabula", "3156 W Prospect Rd", "Ashtabula", zip="44004",
                                phone="(260) 440-4975", admin="Ned Green")],
                      [account("A1", "Bellhaven of Ashtabula", street="PO Box 517", city="Ashtabula", zip="44004",
                               phone="(260) 440-4975")],
                      [contact("A1", "Ned Green")])
        self.assertEqual(result.drafts, [])
        row = result.locations[0]
        self.assertEqual((row["classification"], row["match_tier"]), ("match", "same_name"))
        self.assertTrue(any("PO box" in remark for remark in row["remarks"]))

    def test_other_facility_in_the_same_town_is_not_touched(self):
        result = plan([location("Bellhaven of Maplewood", "210 Orchard Lane", "Maplewood", zip="44280")],
                      [account("A1", "Bellhaven of Maplewood", street="210 Orchard Ln", city="Maplewood", zip="44280"),
                       account("B1", "Maplewood Senior Care Center", parent=JP, street="431 Main St",
                               city="Maplewood", zip="44280")])
        self.assertEqual(result.drafts, [])


class FixTests(unittest.TestCase):
    def test_old_name_at_the_same_address_is_renamed_not_recreated(self):
        result = plan([location("Bellhaven of Chesterton", "1250 NW Franklin Street", "Chesterton", "IN", "46304")],
                      [account("A1", "Chesterton Senior Commons", street="1250 Northwest Franklin St",
                               city="Chesterton", state="IN", zip="46304")])
        draft = only(result, "rename")
        self.assertEqual(draft.ops[0]["fields"]["name"], "Bellhaven of Chesterton")
        self.assertNotIn("parent_id", draft.ops[0]["fields"])
        self.assertEqual(result.locations[0]["classification"], "fix")

    def test_wrong_parent_with_revenue_but_no_ar_is_reparented_directly(self):
        result = plan([location("Bellhaven Crossings of Lima", "3115 N Cole St", "Lima", zip="45801")],
                      [account("A1", "Bellhaven Crossings of Lima", parent=HV, street="3115 N Cole St", city="Lima",
                               zip="45801", revenue=47000, ar=0)])
        draft = only(result, "reparent")
        self.assertEqual(draft.ops, [draft.ops[0]])
        self.assertEqual(draft.ops[0]["op"], "patch")
        self.assertEqual(draft.ops[0]["fields"]["parent_id"], OP)
        self.assertFalse(draft.evidence["sop"]["blocked"])
        # the revenue figures the decision rests on are part of what must still be true at write time
        self.assertEqual(draft.ops[0]["expect"]["outstanding_ar"], 0)

    def test_orphan_account_gets_the_operator_as_parent(self):
        result = plan([location("Bellhaven Meadows of Findlay", "1800 N Blanchard St", "Findlay", zip="45840")],
                      [account("A1", "Bellhaven Meadows of Findlay", parent="", street="1800 N Blanchard St",
                               city="Findlay", zip="45840", revenue=22000)])
        self.assertEqual(only(result, "reparent").ops[0]["fields"]["parent_id"], OP)

    def test_reparent_and_rename_travel_together(self):
        result = plan([location("Bellhaven of Zanesville", "2680 Maple Ave", "Zanesville", zip="43701")],
                      [account("A1", "Cedar Trail of Zanesville", parent=CT, street="2680 Maple Avenue",
                               city="Zanesville", zip="43701")])
        fields = only(result, "reparent").ops[0]["fields"]
        self.assertEqual((fields["parent_id"], fields["name"]), (OP, "Bellhaven of Zanesville"))

    def test_zip_typo_is_proposed_as_its_own_fix(self):
        result = plan([location("Bellhaven of Portsmouth", "2222 Gallia St", "Portsmouth", zip="45662")],
                      [account("A1", "Bellhaven of Portsmouth", street="2222 Gallia St", city="Portsmouth",
                               zip="45626")])
        draft = only(result, "fix_address")
        self.assertEqual(draft.ops[0]["fields"]["billing_zip"], "45662")
        self.assertGreaterEqual(draft.confidence, 0.8)


class BillingSopTests(unittest.TestCase):
    """Revenue history AND outstanding AR > 0 -> never change the parent."""

    def setUp(self):
        self.loc = location("Bellhaven of Marietta", "805 Colegate Dr", "Marietta", zip="45750",
                            care=("Short-Term Rehabilitation & Nursing",), phone="(614) 337-1967")

    def test_blocked_account_gets_a_new_account_and_a_chow_pointer(self):
        old = account("A1", "Bellhaven of Marietta", parent=CT, street="805 Colegate Drive", city="Marietta",
                      zip="45750", care="Skilled Nursing", revenue=51250, ar=3800)
        draft = only(plan([self.loc], [old]), "chow_new_account")
        create, link = draft.ops
        self.assertEqual(create["op"], "create")
        self.assertEqual(create["fields"]["parent_id"], OP)
        self.assertEqual(create["fields"]["care_type"], "Skilled Nursing")
        self.assertEqual(link["account_id"], "A1")
        self.assertEqual(set(link["fields"]), {"chow_current_account"})   # nothing else on the old account changes
        self.assertTrue(draft.evidence["sop"]["blocked"])

    def test_revenue_without_ar_is_not_blocked(self):
        old = account("A1", "Bellhaven of Marietta", parent=CT, street="805 Colegate Dr", city="Marietta",
                      zip="45750", revenue=51250, ar=0)
        self.assertEqual(kinds(plan([self.loc], [old])), ["reparent"])

    def test_ar_without_revenue_is_not_blocked(self):
        old = account("A1", "Bellhaven of Marietta", parent=CT, street="805 Colegate Dr", city="Marietta",
                      zip="45750", revenue=0, ar=900)
        self.assertEqual(kinds(plan([self.loc], [old])), ["reparent"])

    def test_blocked_account_with_a_free_twin_links_to_the_twin_instead_of_creating(self):
        old = account("A1", "Bellhaven of Marietta", parent=CT, street="805 Colegate Dr", city="Marietta",
                      zip="45750", revenue=51250, ar=3800)
        twin = account("A2", "Marietta Care Center", parent="", street="805 Colegate Dr", city="Marietta",
                       zip="45750")
        result = plan([self.loc], [old, twin])
        self.assertEqual(kinds(result), ["chow_link_existing", "reparent"])
        self.assertEqual(only(result, "reparent").subject, "A2")
        self.assertEqual(only(result, "chow_link_existing").ops[0]["fields"], {"chow_current_account": "A2"})

    def test_once_linked_the_old_account_is_left_alone(self):
        old = account("A1", "Bellhaven of Marietta", parent=CT, street="805 Colegate Dr", city="Marietta",
                      zip="45750", revenue=51250, ar=3800, chow="A9")
        new = account("A9", "Bellhaven of Marietta", street="805 Colegate Dr", city="Marietta", zip="45750")
        result = plan([self.loc], [old, new])
        self.assertEqual(result.drafts, [])
        self.assertEqual(result.locations[0]["account_id"], "A9")


class NoAccountTests(unittest.TestCase):
    def test_creates_when_nothing_matches_and_ignores_a_same_name_account_in_another_state(self):
        result = plan([location("Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236", phone="(330) 228-4392")],
                      [account("B1", "Amberly Manor", parent=JP, street="918 S Nevada Ave", city="Colorado Springs",
                               state="CO", zip="80903")])
        draft = only(result, "create_account")
        self.assertEqual(kinds(result), ["create_account"])
        fields = draft.ops[0]["fields"]
        self.assertEqual((fields["name"], fields["parent_id"], fields["billing_zip"], fields["status"]),
                         ("Amberly Manor", OP, "44236", "Active"))
        self.assertEqual([r["account_id"] for r in draft.evidence["ruled_out"]], ["B1"])
        self.assertIsNone(draft.exclusive_group)

    def test_similar_name_in_the_same_town_is_offered_as_a_low_confidence_alternative(self):
        result = plan([location("Bellhaven at Union Square", "118 Union Square Dr", "New Albany", zip="43054")],
                      [account("B1", "Union Square Senior Living", parent=JP, street="240 Market St",
                               city="New Albany", zip="43054")])
        create, link = only(result, "create_account"), only(result, "link_existing")
        self.assertEqual(create.recommendation, "approve")
        self.assertEqual(link.recommendation, "reject")
        self.assertLess(link.confidence, 0.6)
        self.assertLess(create.confidence, 0.9)                     # a look-alike exists, so less sure
        self.assertEqual(create.exclusive_group, link.exclusive_group)
        self.assertIsNotNone(create.exclusive_group)

    def test_town_with_a_similar_name_is_a_lookalike_not_a_match(self):
        result = plan([location("Bellhaven of Carlisle", "640 Walnut Bottom Rd", "Carlisle", "PA", "17015")],
                      [account("A1", "Bellhaven of New Carlisle", street="875 Elm St", city="New Carlisle",
                               state="OH", zip="45344")])
        self.assertIn("create_account", kinds(result))
        self.assertNotIn("link_existing", kinds(result))


class DuplicateTests(unittest.TestCase):
    def test_account_already_under_the_operator_survives_old_owner_copies(self):
        loc = location("Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")
        result = plan([loc], [
            account("A1", "Bellhaven Gardens of Monroe", street="750 Stewart Rd", city="Monroe", state="MI", zip="48162"),
            account("B1", "Cedar Trail of Monroe", parent=CT, street="750 Stewart Road", city="Monroe", state="MI", zip="48162"),
            account("B2", "Monroe Gardens Care Center", parent=HV, street="750 Stewart Rd", city="Monroe", state="MI", zip="48162"),
        ])
        self.assertEqual(kinds(result), ["mark_duplicate", "mark_duplicate"])
        for draft in result.drafts:
            self.assertEqual(draft.ops[0]["fields"]["duplicate_of_account"], "A1")
            self.assertEqual(draft.ops[0]["fields"]["status"], "Inactive")
        self.assertEqual(result.locations[0]["classification"], "match")

    def test_exact_duplicates_keep_the_one_with_the_websites_administrator(self):
        loc = location("Bellhaven of Owosso", "1120 W Main St", "Owosso", "MI", "48867", admin="Gloria Lambert")
        result = plan([loc], [
            account("A1", "Bellhaven of Owosso", street="1120 West Main Street", city="Owosso", state="MI", zip="48867"),
            account("A2", "Bellhaven of Owosso", street="1120 W Main St", city="Owosso", state="MI", zip="48867"),
        ], [contact("A2", "Gloria Lambert"), contact("A1", "Tricia Lindqvist", "Admissions Director")])
        draft = only(result, "mark_duplicate")
        self.assertEqual((draft.subject, draft.ops[0]["fields"]["duplicate_of_account"]), ("A1", "A2"))

    def test_three_stale_copies_and_none_under_the_operator(self):
        loc = location("Bellhaven of Kettering", "3313 Wilmington Pike", "Kettering", zip="45429")
        result = plan([loc], [
            account("K1", "Kettering Senior Campus", parent=CT, street="3313 Wilmington Pk", city="Kettering", zip="45429"),
            account("K2", "Kettering Care Centre", parent=HV, street="3313 Wilmington Pike", city="Kettering", zip="45429"),
            account("K3", "Kettering Nursing & Rehabilitation", parent="", street="3313 Wilmington Pike", city="Kettering", zip="45429"),
        ])
        keep = only(result, "reparent")
        self.assertEqual(keep.subject, "K3")   # the unparented copy: nothing to detach from another operator
        self.assertEqual(keep.ops[0]["fields"]["name"], "Bellhaven of Kettering")
        duplicates = [d for d in result.drafts if d.kind == "mark_duplicate"]
        self.assertEqual(sorted(d.subject for d in duplicates), ["K1", "K2"])
        self.assertTrue(all(d.ops[0]["fields"]["duplicate_of_account"] == "K3" for d in duplicates))

    def test_a_duplicate_with_open_ar_is_preserved_not_deactivated(self):
        loc = location("Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", zip="44883")
        result = plan([loc], [
            account("A1", "Bellhaven of Tiffin", street="45 St Lawrence Dr", city="Tiffin", zip="44883"),
            account("B1", "Tiffin Care", parent=CT, street="45 St. Lawrence Drive", city="Tiffin", zip="44883",
                    revenue=84000, ar=12400),
        ])
        self.assertEqual(kinds(result), ["chow_link_existing"])
        self.assertEqual(result.drafts[0].ops[0]["fields"], {"chow_current_account": "A1"})

    def test_already_marked_duplicates_are_not_proposed_again(self):
        loc = location("Bellhaven Shores of Erie", "4930 W Lake Rd", "Erie", "PA", "16505")
        result = plan([loc], [
            account("A1", "Bellhaven Shores of Erie", street="4930 W Lake Rd", city="Erie", state="PA", zip="16505"),
            account("B1", "Harborview Shores of Erie", parent=HV, street="4930 West Lake Road", city="Erie",
                    state="PA", zip="16505", status="Inactive", dup="A1"),
        ])
        self.assertEqual(result.drafts, [])


class NotOnWebsiteTests(unittest.TestCase):
    def setUp(self):
        self.listed = location("Bellhaven of Goshen", "1610 College Ave", "Goshen", "IN", "46526")
        self.goshen = account("A1", "Bellhaven of Goshen", street="1610 College Ave", city="Goshen", state="IN",
                              zip="46526")

    def test_unlisted_account_is_flagged_for_review_and_keeps_its_parent(self):
        gone = account("A2", "Bellhaven of Coldwater", street="90 N Michigan Ave", city="Coldwater", state="MI",
                       zip="49036")
        draft = only(plan([self.listed], [self.goshen, gone]), "flag_not_on_website")
        self.assertEqual(draft.ops[0]["fields"]["status"], "Needs Review")
        self.assertNotIn("parent_id", draft.ops[0]["fields"])
        self.assertIn("[ownership-sync]", draft.ops[0]["fields"]["note"])

    def test_sold_facility_with_open_ar_is_linked_to_the_new_operators_account(self):
        millstone = "001MILL"
        gone = account("A2", "Bellhaven of Sandusky", street="2715 Columbus Ave", city="Sandusky", zip="44870",
                       revenue=130000, ar=5200)
        successor = account("M1", "Millstone Care of Sandusky", parent=millstone, street="2715 Columbus Ave",
                            city="Sandusky", zip="44870")
        result = plan([self.listed], [self.goshen, gone, successor, parent(millstone, "Millstone Health Partners")])
        draft = only(result, "chow_link_existing")
        self.assertEqual(kinds(result), ["chow_link_existing"])            # and no new account is created
        self.assertEqual(draft.ops[0]["fields"], {"chow_current_account": "M1"})

    def test_sold_facility_without_ar_becomes_a_duplicate_of_the_new_operators_account(self):
        gone = account("A2", "Bellhaven of Sandusky", street="2715 Columbus Ave", city="Sandusky", zip="44870")
        successor = account("M1", "Millstone Care of Sandusky", parent=JP, street="2715 Columbus Ave",
                            city="Sandusky", zip="44870")
        draft = only(plan([self.listed], [self.goshen, gone, successor]), "mark_duplicate")
        self.assertEqual(draft.ops[0]["fields"]["duplicate_of_account"], "M1")

    def test_flagged_account_is_not_flagged_again(self):
        gone = account("A2", "Bellhaven of Coldwater", street="90 N Michigan Ave", city="Coldwater", state="MI",
                       zip="49036", status="Needs Review", note="[ownership-sync] 2026-12-01: no longer listed")
        self.assertEqual(plan([self.listed], [self.goshen, gone]).drafts, [])


class PlumbingTests(unittest.TestCase):
    def test_missing_operator_parent_is_an_error(self):
        with self.assertRaises(MatchError):
            build_plan([], [parent(HV, "Harborview Care Group")], [], operator_name=OPERATOR_NAME, today="2026-12-01")

    def test_parent_accounts_are_never_matched_or_flagged(self):
        result = plan([location("Bellhaven of Goshen", "1610 College Ave", "Goshen", "IN", "46526")],
                      [account("A1", "Bellhaven of Goshen", street="1610 College Ave", city="Goshen", state="IN",
                               zip="46526")])
        self.assertEqual(result.crm_only, [])

    def test_fingerprint_ignores_the_dated_note_but_not_the_change(self):
        loc = location("Bellhaven of Chesterton", "1250 NW Franklin Street", "Chesterton", "IN", "46304")
        acct = account("A1", "Chesterton Senior Commons", street="1250 Northwest Franklin St", city="Chesterton",
                       state="IN", zip="46304")
        accounts = [operator(), acct]
        monday = build_plan([loc], accounts, [], operator_name=OPERATOR_NAME, today="2026-12-01").drafts[0]
        tuesday = build_plan([loc], accounts, [], operator_name=OPERATOR_NAME, today="2026-12-02").drafts[0]
        self.assertNotEqual(monday.ops[0]["fields"]["note"], tuesday.ops[0]["fields"]["note"])
        self.assertEqual(monday.fingerprint, tuesday.fingerprint)
        loc.name = "Bellhaven Commons of Chesterton"
        renamed = build_plan([loc], accounts, [], operator_name=OPERATOR_NAME, today="2026-12-02").drafts[0]
        self.assertNotEqual(monday.fingerprint, renamed.fingerprint)


if __name__ == "__main__":
    unittest.main()
