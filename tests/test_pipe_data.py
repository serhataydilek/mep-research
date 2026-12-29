import math
import tempfile
import unittest
from pathlib import Path

from src.building_repair import Settings, inspect_building
from src.pipe_data import PipeData, pipe_data
from tests.test_ifc_export import Model

FOOT = 0.3048


class PipeDataTests(unittest.TestCase):
    def data(self, values, width=0.05, name="Pipe Types:Hot Water", materials=()):
        return pipe_data(values, name, materials, width)

    def test_unit_comes_from_the_outer_diameter(self) -> None:
        for unit in (FOOT, 0.001, 1.0, 0.0254, 0.01):
            with self.subTest(unit=unit):
                area = math.pi / 4 * (0.04 / unit) ** 2
                data = self.data({"Outer Diameter": 0.05 / unit, "Inner Diameter": 0.04 / unit, "Flow": 1.5 / unit * area, "Velocity": 1.5 / unit})
                self.assertAlmostEqual(data.inner_m, 0.04)
                self.assertAlmostEqual(data.speed_ms, 1.5)

    def test_size_that_fits_no_unit_gives_nothing(self) -> None:
        self.assertEqual(self.data({"Outer Diameter": 0.7, "Inner Diameter": 0.6, "Flow": 1.0, "Velocity": 3.5}), PipeData())
        self.assertEqual(self.data({"Inner Diameter": 40.0, "Velocity": 1.5}), PipeData())  # nothing tells the unit

    def test_inner_size_has_to_be_smaller_than_the_outer_one(self) -> None:
        for inner in (0.0, 51.0, 5.0, -3.0, "wide", None, True):
            self.assertIsNone(self.data({"Outer Diameter": 50.0, "Inner Diameter": inner}).inner_m, inner)

    def test_speed_has_to_fit_the_flow(self) -> None:
        good = {"Outer Diameter": 0.05 / FOOT, "Inner Diameter": 0.04 / FOOT}
        area = math.pi / 4 * (0.04 / FOOT) ** 2
        self.assertAlmostEqual(self.data({**good, "Flow": 5 * area, "Velocity": 5.0}).speed_ms, 5 * FOOT)
        for values in ({"Flow": 5 * area}, {"Velocity": 5.0}, {"Flow": 0.0, "Velocity": 0.0}, {"Flow": 9 * area, "Velocity": 5.0}, {"Flow": float("nan"), "Velocity": 5.0}):
            self.assertIsNone(self.data({**good, **values}).speed_ms, values)

    def test_fixture_units(self) -> None:
        for value, expected in ((4.0, 4.0), (0.0, None), (-1.0, None), ("4", None)):
            self.assertEqual(self.data({"Fixture Units": value}).fixture_units, expected)

    def test_german_names(self) -> None:
        data = self.data({"Außendurchmesser": 50.0, "Innendurchmesser": 40.0})
        self.assertAlmostEqual(data.inner_m, 0.04)

    def test_material(self) -> None:
        self.assertEqual(self.data({"Material": "Copper"}).material, "copper")
        self.assertEqual(self.data({"Material": "Material"}, materials=("Steel",)).material, "steel")
        self.assertEqual(self.data({}, name="Rohrtypen:Kupfer - Hartgelötet").material, "copper")
        self.assertEqual(self.data({"Material": "Plastic"}, name="Pipe Types:Copper").material, "plastic")
        self.assertEqual(self.data({}).material, "")

    def test_data_of_a_building(self) -> None:
        model = Model("IFC4", ports=False)
        pipe = model.add("IfcPipeSegment", "Pipe Types:Hot Water", (0, 0, 0), (6, 0, 0), 0.025)
        f = model.file
        number = lambda name, value: f.createIfcPropertySingleValue(name, None, f.createIfcReal(value))
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, [pipe], f.createIfcPropertySet(model.guid(), model.owner, "Mechanical", None, [
            number("Outer Diameter", 0.05 / FOOT), number("Inner Diameter", 0.04 / FOOT), f.createIfcPropertySingleValue("Material", None, f.createIfcLabel("Copper"))]))
        model.close()
        with tempfile.TemporaryDirectory() as folder:
            model.file.write(str(Path(folder, "a.ifc")))
            report = inspect_building([Path(folder, "a.ifc")], Settings(), cache=None, jobs=1)
        data = report.data[pipe.GlobalId]
        self.assertEqual((data.material, round(data.inner_m, 5), data.speed_ms), ("copper", 0.04, None))


if __name__ == "__main__":
    unittest.main()
