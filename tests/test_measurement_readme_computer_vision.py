import os
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

from src.gui_tabs.automationLaserTab import READMEGenerator


class FakeVariable:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeCameraTab:
    def collect_measurement_vision(self, fresh_frame=False):
        return {
            "red": {
                "found": True,
                "center": (10.25, 20.5),
                "axes": (4.0, 9.0),
                "angle": 30.0,
                "axes_microns": ((0.092, 0.136), (0.207, 0.306)),
                "equivalent_diameter_microns": (0.138, 0.204),
            },
            "green": {
                "found": True,
                "center": (30.0, 40.0),
                "axes": (6.0, 8.0),
                "angle": 45.0,
            },
            "distance_px": 28.5,
            "distance_microns": (0.6555, 0.969),
        }


class MissingFrameCameraTab:
    def collect_measurement_vision(self, fresh_frame=False):
        return None


class FailingCameraTab:
    def collect_measurement_vision(self, fresh_frame=False):
        raise RuntimeError("camera analysis failed")


class FakeInstruments:
    lia = None


class FakeLaserManager:
    def __init__(self):
        self.illuminating = False

    @contextmanager
    def low_power_illumination(self, workflow_reserved=False):
        self.illuminating = True
        try:
            yield
        finally:
            self.illuminating = False

    def snapshots(self):
        snapshots = {
            "red": {
                "expected_model": "OBIS 660-75FP",
                "port": "COM5",
                "connected": True,
                "identity": "Coherent OBIS 660",
                "detected_model": "OBIS 660",
                "serial_number": "RED123",
                "wavelength_nm": 660.0,
                "setpoint_mw": 10.0,
                "measured_power_mw": 9.8,
                "emission": "OFF",
                "modulation_source": "ANALOG",
                "interlock": "ON",
                "fault": "00000000",
                "status": "00000000",
                "baseplate_temperature": "25.0C",
                "error": None,
            },
            "green": {
                "expected_model": "OBIS LS 532-120",
                "port": "COM4",
                "connected": False,
                "identity": "Unavailable",
            },
        }
        if self.illuminating:
            for name, measured_power in (("red", 1.45), ("green", 1.55)):
                snapshots[name].update(setpoint_mw=1.5, measured_power_mw=measured_power,
                                       emission="ON", modulation_source="CWP")
        return snapshots


class MeasurementReadmeComputerVisionTests(unittest.TestCase):
    def build_laser_tab(self, output_path):
        camera_tab = FakeCameraTab()
        main_gui = type(
            "MainGui",
            (),
            {"cameraControlTabObject": camera_tab, "laser_manager": FakeLaserManager()},
        )()
        return type(
            "LaserTab",
            (),
            {
                "main_gui": main_gui,
                "instruments": FakeInstruments(),
                "sample_selector_var": FakeVariable("NO SAMPLE"),
                "distanceInput": FakeVariable("5.0"),
                "angleInput": FakeVariable("0.0"),
                "freqInitialInput": FakeVariable("1"),
                "freqFinalInput": FakeVariable("1000"),
                "spacing_selector_var": FakeVariable("logspace"),
                "fileStorageLocation": FakeVariable(output_path),
            },
        )()

    def test_generated_readme_contains_camera_measurements(self):
        with tempfile.TemporaryDirectory() as output_path:
            generator = READMEGenerator()
            generator.update_info(self.build_laser_tab(output_path))
            generator.generate_readme(output_path)

            with open(os.path.join(output_path, "README.md")) as readme_file:
                contents = readme_file.read()

        self.assertIn("Detected Beam Distance: 28.50 px; approximately 0.655-0.969 um", contents)
        self.assertIn("Red Center: (10.25, 20.50) px", contents)
        self.assertIn("Red Beam Characterization: ellipse axes (4.00, 9.00) px", contents)
        self.assertIn("equivalent diameter 6.00 px", contents)
        self.assertIn("estimated equivalent diameter 0.138-0.204 um", contents)
        self.assertIn("Green Center: (30.00, 40.00) px", contents)
        self.assertIn("#### Red Laser", contents)
        self.assertIn("Expected Model: OBIS 660-75FP", contents)
        self.assertIn("Modulation Source: ANALOG", contents)
        self.assertIn("#### Green Laser", contents)
        self.assertIn("both lasers set to 1.5 mW (CWP)", contents)
        self.assertIn("### Beam Characterization Power", contents)
        self.assertIn("Red Laser Power Setpoint (mW): 1.5", contents)
        self.assertIn("Red Laser Measured Power (mW): 1.45", contents)
        self.assertIn("Green Laser Power Setpoint (mW): 1.5", contents)
        self.assertIn("Green Laser Measured Power (mW): 1.55", contents)
        self.assertIn("Collected after restoring measurement settings.", contents)
        self.assertIn("- Power Setpoint (mW): 10.0", contents)
        self.assertIn("- Measured Power (mW): 9.8", contents)

    def test_characterization_uses_fresh_frame_inside_low_power_transaction(self):
        for reserved in (False, True):
            with self.subTest(workflow_reserved=reserved):
                laser_tab = self.build_laser_tab("unused")
                events = []

                @contextmanager
                def illumination(workflow_reserved=False):
                    self.assertEqual(reserved, workflow_reserved)
                    events.append("1.5 mW ready")
                    yield
                    events.append("restored")

                def analyze(fresh_frame=False):
                    self.assertTrue(fresh_frame)
                    events.append("fresh acquisition and analysis")
                    return FakeCameraTab().collect_measurement_vision()

                laser_tab.main_gui.laser_manager.low_power_illumination = illumination
                laser_tab.main_gui.cameraControlTabObject.collect_measurement_vision = analyze
                READMEGenerator().update_info(laser_tab, workflow_reserved=reserved)
                self.assertEqual(
                    ["1.5 mW ready", "fresh acquisition and analysis", "restored"], events)

    def test_failed_low_power_preparation_never_analyzes_cached_frame(self):
        laser_tab = self.build_laser_tab("unused")
        generator = READMEGenerator()
        generator._collect_computer_vision(laser_tab)
        camera = Mock()
        laser_tab.main_gui.cameraControlTabObject = camera
        laser_tab.main_gui.laser_manager.low_power_illumination = Mock(
            side_effect=RuntimeError("Cannot set 1.5 mW"))

        with self.assertRaisesRegex(RuntimeError, "README beam characterization failed: Cannot set 1.5 mW"):
            generator._collect_computer_vision(laser_tab)

        camera.collect_measurement_vision.assert_not_called()
        self.assertIn("Cannot set 1.5 mW", generator.computer_vision_status)
        self.assertEqual("NA", generator.red_characterization)
        self.assertEqual({}, generator.characterization_laser_snapshots)

    def test_missing_camera_frame_is_reported(self):
        laser_tab = self.build_laser_tab("unused")
        laser_tab.main_gui.cameraControlTabObject = MissingFrameCameraTab()
        generator = READMEGenerator()

        generator._collect_computer_vision(laser_tab)

        self.assertIn("no camera frame", generator.computer_vision_status)
        self.assertEqual("NA", generator.beam_distance)

    def test_rotation_direction_is_included_for_rotation_measurements(self):
        for angle, direction in (
            (90, "Counterclockwise (positive Rz; viewed from +Z toward the origin)"),
            (-90, "Clockwise (negative Rz; viewed from +Z toward the origin)"),
            (0, "No rotation (zero-degree sweep)"),
        ):
            with self.subTest(angle=angle), tempfile.TemporaryDirectory() as output_path:
                laser_tab = self.build_laser_tab(output_path)
                laser_tab.main_gui.automationTabObject = type(
                    "AutomationTab", (), {"manager": type("Manager", (), {"running": True})()}
                )()
                laser_tab.main_gui.hexapodTabObject = type(
                    "HexapodTab", (), {"degreesSweepInput": FakeVariable(str(angle))}
                )()
                generator = READMEGenerator()
                generator.update_info(laser_tab)
                generator.generate_readme(output_path)

                with open(os.path.join(output_path, "README.md")) as readme_file:
                    self.assertIn(f"- Rotation Direction: {direction}", readme_file.read())

                laser_tab.main_gui.automationTabObject.manager.running = False
                generator.update_info(laser_tab)
                generator.generate_readme(output_path)
                with open(os.path.join(output_path, "README.md")) as readme_file:
                    self.assertNotIn("Rotation Direction:", readme_file.read())

    def test_failed_collection_clears_previous_camera_measurements(self):
        scenarios = (
            ("camera unavailable", None, "camera tab is not initialized"),
            ("missing frame", MissingFrameCameraTab(), "no camera frame"),
            ("analysis failure", FailingCameraTab(), "camera analysis failed"),
        )
        vision_fields = (
            "red_center",
            "green_center",
            "red_characterization",
            "green_characterization",
            "beam_distance",
        )

        for name, camera_tab, expected_status in scenarios:
            with self.subTest(name=name):
                laser_tab = self.build_laser_tab("unused")
                generator = READMEGenerator()
                generator._collect_computer_vision(laser_tab)
                self.assertNotEqual("NA", generator.red_center)

                laser_tab.main_gui.cameraControlTabObject = camera_tab
                if isinstance(camera_tab, FailingCameraTab):
                    with self.assertRaisesRegex(RuntimeError, "README beam characterization failed"):
                        generator._collect_computer_vision(laser_tab)
                else:
                    generator._collect_computer_vision(laser_tab)

                self.assertIn(expected_status, generator.computer_vision_status)
                for field in vision_fields:
                    self.assertEqual("NA", getattr(generator, field))
                self.assertEqual({}, generator.characterization_laser_snapshots)


if __name__ == "__main__":
    unittest.main()
