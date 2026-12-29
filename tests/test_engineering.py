import json
import tempfile
import unittest
from pathlib import Path

from src.building_repair import Settings
from src.engineering import COUNTRIES, MATERIALS, USES, load_rules, material_of, rules_for, use_of_word
from src.ifc_network import service_words

INCH = 0.0254


class RulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.us, self.germany = load_rules("us"), load_rules("germany")

    def number(self, rules, table, word, outer, inner=None):
        found = rules.value(table, word, outer, inner)
        return found and round(found.value, 4)

    def test_every_value_names_its_source(self) -> None:
        for name in COUNTRIES:
            rules = load_rules(name)
            self.assertTrue(rules.country)
            for table, listed in rules.tables.items():
                for rule in listed:
                    with self.subTest(country=name, table=table, words=rule.words):
                        self.assertGreater(len(rule.source), 12)
                        self.assertTrue(set(rule.words) <= set(USES) | set(MATERIALS) | {"duct"})

    def test_insulation(self) -> None:
        cases = (("us", "hot water", 0.0222, 0.0199, 0.0254), ("us", "hot water", 0.0413, 0.0382, 0.0381), ("us", "heating", 0.0334, 0.0266, 0.0381), ("us", "heating", 0.0483, 0.0409, 0.0508), ("us", "cold water", 0.02, 0.018, None),
                 ("germany", "hot water", 0.024, 0.022, 0.02), ("germany", "heating", 0.028, 0.0256, 0.03), ("germany", "heating", 0.054, 0.05, 0.05), ("germany", "heating", 0.16, 0.15, 0.1), ("germany", "cooling", 0.018, 0.016, 0.009),
                 ("germany", "cooling", 0.028, 0.026, 0.019), ("germany", "cold water", 0.02, 0.018, None), ("germany", "drain", 0.11, 0.1, None))
        for country, use, outer, inner, expected in cases:
            with self.subTest(country=country, use=use, outer=outer):
                self.assertEqual(self.number(load_rules(country), "insulation", use, outer, inner), expected)

    def test_inner_size_comes_from_the_usual_wall_when_it_is_not_known(self) -> None:
        self.assertEqual(self.number(self.germany, "insulation", "heating", 0.022), 0.02)
        self.assertEqual(self.number(self.germany, "insulation", "heating", 0.028), 0.03)

    def test_hangers(self) -> None:
        cases = (("us", "copper", 0.0349, 0.0321, 6 * 12), ("us", "copper", 0.0413, 0.0382, 10 * 12), ("us", "steel", 0.0334, 0.0266, 12 * 12), ("us", "plastic", 0.1143, 0.1023, 4 * 12), ("us", "cast iron", 0.1143, 0.1023, 5 * 12), ("us", "duct", 0.3, None, 10 * 12))
        for country, material, outer, inner, inches in cases:
            with self.subTest(country=country, material=material, outer=outer):
                self.assertAlmostEqual(load_rules(country).value("hanger", material, outer, inner).value, inches * INCH, places=4)
        for outer, metres in ((0.012, 1.25), (0.015, 1.25), (0.018, 1.5), (0.022, 2.0), (0.028, 2.25), (0.035, 2.75)):
            for material in ("copper", "stainless steel"):
                self.assertEqual(self.number(self.germany, "hanger", material, outer), metres)
        self.assertEqual((self.number(self.germany, "hanger", "copper", 0.054), self.number(self.germany, "hanger", "stainless steel", 0.054)), (None, 3.5))
        self.assertEqual((self.number(self.germany, "hanger", "plastic", 0.11), self.number(self.germany, "hanger", "duct", 0.3)), (1.1, None))
        self.assertIsNone(self.number(self.us, "hanger", "concrete", 0.3))
        self.assertEqual((self.number(self.us, "hanger", "pex", 0.0286, 0.0218), self.number(self.us, "hanger", "cpvc", 0.0286, 0.0223)), (0.8128, 0.9144))
        self.assertEqual((self.number(self.us, "hanger", "pex", 0.0413, 0.0316), self.number(self.us, "hanger", "cpvc", 0.0413, 0.0326)), (None, None))

    def test_drain_sizes_and_speeds(self) -> None:
        for inner, units in ((0.0409, 3), (0.0525, 6), (0.0627, 12), (0.0779, 20), (0.1023, 160), (0.1282, None), (0.1541, 620), (0.03, None), (0.25, None)):
            self.assertEqual(self.number(self.us, "drain_units", "drain", inner + 0.01, inner), units, inner)
        self.assertEqual((self.number(self.us, "speed", "cold water", 0.02), self.number(self.us, "speed", "hot water", 0.02), self.number(self.us, "speed", "heating", 0.02)), (2.4384, 1.524, None))
        self.assertIsNone(self.number(self.germany, "drain_units", "drain", 0.11))

    def test_free_space(self) -> None:
        for use in USES:
            self.assertEqual(self.number(self.us, "gap", use, 0.02), None if use == "unknown" else 0.01, use)

    def test_shortest_hanger_distance_for_an_unknown_material(self) -> None:
        self.assertAlmostEqual(self.us.shortest("hanger", 0.022, 0.02, but=("duct",)).value, 32 * INCH)
        self.assertAlmostEqual(self.germany.shortest("hanger", 0.022, but=("duct",)).value, 0.22)

    def test_unknown_country_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "germany, us"):
            load_rules("atlantis")

    def test_bad_files_are_refused(self) -> None:
        good = {"country": "X", "wall_m": 0.001, "wall_source": "a source of a wall", "hanger_reach_m": 2.0, "tables": {"speed": [{"for": ["hot water"], "by": "outer", "rows": [[0.02, 1.0], [None, 2.0]], "source": "a source of a speed"}]}}
        rule = good["tables"]["speed"][0]
        for word, change in (("order", {"rows": [[0.05, 1.0], [0.02, 2.0]]}), ("source", {"source": ""}), ("hot soup", {"for": ["hot soup"]}), ("by", {"by": "colour"}), ("rows", {"rows": []}), ("colour", {"colour": 1}), ("value", {"rows": [[None, -1.0]]})):
            with self.subTest(word=word), tempfile.TemporaryDirectory() as folder:
                Path(folder, "x.json").write_text(json.dumps({**good, "tables": {"speed": [{**rule, **change}]}}))
                with self.assertRaisesRegex(ValueError, word):
                    load_rules("x", Path(folder))
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "x.json").write_text(json.dumps(good))
            self.assertEqual(load_rules("x", Path(folder)).value("speed", "hot water", 0.03).value, 2.0)

    def test_building_without_a_country_is_told_so(self) -> None:
        rules, notes = rules_for(Settings())
        self.assertEqual((rules.name, [note.code for note in notes]), ("us", ["NO_COUNTRY"]))
        self.assertIn("engineering", notes[0].text)
        rules, notes = rules_for(Settings(engineering="germany"))
        self.assertEqual((rules.name, notes), ("germany", []))


class WordTests(unittest.TestCase):
    def test_use_of_a_part(self) -> None:
        cases = (("pressure", "Hot Water", "hot water"), ("pressure", "S_TWW", "hot water"), ("pressure", "Zirkulation", "hot water"), ("pressure", "S_TWK", "cold water"), ("pressure", "Kaltwasser", "cold water"), ("pressure", "Trinkwasser", "water"), ("pressure", "Varmvatten", "hot water"), ("pressure", "Kallvatten", "cold water"), ("heating", "Kylvatten", "cooling"), ("pressure", "Koud water", "cold water"), ("pressure", "Medium KV", "cold water"), ("pressure", "Medium VV", "hot water"),
                 ("heating", "H_VL", "heating"), ("heating", "Mechanical Pipe", "heating"), ("heating", "Chilled Water", "cooling"), ("heating", "Kühlwasser", "cooling"), ("drain", "Storm", "drain"), ("vent", "Vent", "vent"), ("air", "Zuluft", "air"),
                 ("pressure", "linked parts", "water"), ("unknown", "", "unknown"), ("gas", "Erdgas", "gas"), ("sprinkler", "Löschwasser", "sprinkler"), ("electrical", "Conduit", "unknown"))
        for kind, word, use in cases:
            with self.subTest(word=word):
                self.assertEqual(use_of_word(kind, word), use)

    def test_every_known_service_word_has_a_use(self) -> None:
        for kind, words in service_words().items():
            for word in words:
                self.assertIn(use_of_word(kind, word), USES)

    def test_material(self) -> None:
        cases = (("Copper", "copper"), ("Rohrtypen:Kupfer - Hartgelötet", "copper"), ("Rohrtypen:Edelstahl - Pressfitting", "stainless steel"), ("Stainless Steel", "stainless steel"), ("Carbon Steel", "steel"), ("Stahlrohr verzinkt", "steel"), ("Plastic", "plastic"),
                 ("Pipe Types:PVC - DWV", "plastic"), ("Rohrtypen:Abwasser HT", "plastic"), ("PE-Xa", "pex"), ("Pipe Types:PEX - Blue", "pex"), ("CPVC Schedule 80", "cpvc"), ("PE 80", "plastic"), ("Cast Iron", "cast iron"), ("Gussrohr SML", "cast iron"), ("concrete_reinforced_prefab", "concrete"), ("Pipe Types:Hot Water", ""), ("Type HTR 3", ""), ("", ""))
        for text, material in cases:
            with self.subTest(text=text):
                self.assertEqual(material_of(text), material)


if __name__ == "__main__":
    unittest.main()
