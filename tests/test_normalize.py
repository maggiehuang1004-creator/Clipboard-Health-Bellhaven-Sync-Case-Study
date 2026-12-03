import unittest

from bellhaven_sync import normalize as N


class StreetTests(unittest.TestCase):
    def test_suffix_and_direction_variants_are_equal(self):
        pairs = [
            ("1250 NW Franklin Street", "1250 Northwest Franklin St"),
            ("199 Barks Rd W", "199 Barks Road West"),
            ("3313 Wilmington Pike", "3313 Wilmington Pk"),
            ("4930 W Lake Rd", "4930 West Lake Road"),
            ("1125 Logan Blvd", "1125 Logan Boulevard."),
            ("210 Orchard Lane", "210 orchard ln"),
            ("45 St Lawrence Dr", "45 St. Lawrence Drive"),
        ]
        for a, b in pairs:
            self.assertEqual(N.street_key(a), N.street_key(b), (a, b))

    def test_different_streets_stay_different(self):
        self.assertNotEqual(N.street_key("118 Union Square Dr"), N.street_key("240 Market St"))
        self.assertNotEqual(N.street_key("210 Orchard Lane"), N.street_key("431 Main St"))
        self.assertNotEqual(N.street_key("120 Main St"), N.street_key("1120 Main St"))

    def test_po_box(self):
        for value in ("PO Box 517", "P.O. Box 12", "p o box 9", "Post Office Box 3"):
            self.assertTrue(N.is_po_box(value), value)
        self.assertFalse(N.is_po_box("3156 W Prospect Rd"))
        self.assertFalse(N.is_po_box(""))


class NameTests(unittest.TestCase):
    def test_spelling_variants_share_a_key(self):
        pairs = [
            ("Bellhaven Health Care Center of Ashland", "Bellhaven Healthcare Centre of Ashland"),
            ("Bellhaven Rehab and Nursing of Grove City", "Bellhaven Rehabilitation & Nursing of Grove City"),
            ("Arbors at Bellhaven Dayton", "The Arbors at Bellhaven - Dayton"),
            ("Bellhaven of Sycamore Ridge", "Bellhaven at Sycamore Ridge"),
        ]
        for a, b in pairs:
            self.assertEqual(N.name_key(a), N.name_key(b), (a, b))

    def test_different_names_have_different_keys(self):
        self.assertNotEqual(N.name_key("Bellhaven of Carlisle"), N.name_key("Bellhaven of New Carlisle"))
        self.assertNotEqual(N.name_key("Chesterton Senior Commons"), N.name_key("Bellhaven of Chesterton"))

    def test_distinctive_tokens_drop_brand_town_and_generic_words(self):
        brand = frozenset({"bellhaven"})
        self.assertEqual(N.distinctive_tokens("Bellhaven at Union Square", brand, {"new", "albany"}),
                         frozenset({"union", "square"}))
        self.assertEqual(N.distinctive_tokens("Union Square Senior Living", brand, {"new", "albany"}),
                         frozenset({"union", "square"}))
        # a name that is only brand + town says nothing about which facility it is
        self.assertEqual(N.distinctive_tokens("Bellhaven of Maplewood", brand, {"maplewood"}), frozenset())
        self.assertEqual(N.distinctive_tokens("Maplewood Senior Care Center", brand, {"maplewood"}), frozenset())


class MiscTests(unittest.TestCase):
    def test_zip_typo(self):
        self.assertTrue(N.zip_typo("45626", "45662"))    # two digits swapped
        self.assertTrue(N.zip_typo("44805", "44806"))    # one digit wrong
        self.assertFalse(N.zip_typo("45662", "45662"))   # same
        self.assertFalse(N.zip_typo("45662", "43215"))   # simply a different zip
        self.assertFalse(N.zip_typo("", "45662"))

    def test_phone_and_person(self):
        self.assertEqual(N.phone_key("(614) 555-7729"), N.phone_key("614.555.7729"))
        self.assertEqual(N.phone_key("+1 614 555 7729"), "6145557729")
        self.assertEqual(N.person_key("Karen  Reyes"), N.person_key("karen reyes"))

    def test_care_type_mapping_uses_crm_vocabulary(self):
        self.assertEqual(N.care_types_for(["Short-Term Rehabilitation & Nursing"]), ["Skilled Nursing"])
        self.assertEqual(N.care_types_for(["Assisted Living", "Memory Support"]), ["Assisted Living", "Memory Care"])
        self.assertEqual(N.care_types_for(["Something New"]), [])


if __name__ == "__main__":
    unittest.main()
