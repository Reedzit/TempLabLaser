from pathlib import Path
import threading
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.automationManager import AutomationManager
from src.gui_tabs.automationLaserTab import READMEGenerator


class RotationFileManagementTests(unittest.TestCase):
    def test_screenshot_failure_popup_includes_laser_error_codes(self):
        root = Mock()
        state = SimpleNamespace(
            port="COM4", fault="00000002", controller_fault="80000004",
            status="00000008", controller_status="80000010", error="ERR-102",
        )
        main_gui = SimpleNamespace(
            laserTabObject=Mock(), hexapodTabObject=Mock(),
            laser_manager=SimpleNamespace(lasers={"green": Mock(snapshot=Mock(return_value=state))}),
        )
        manager = AutomationManager(
            SimpleNamespace(parent=root), SimpleNamespace(workflow_lock=threading.Lock()),
            None, main_gui,
        )
        manager.runAutomationCycle = Mock(side_effect=RuntimeError("Emission timed out"))

        def start_worker(lock, run):
            run()
            return Mock()

        with patch("src.automationManager.start_reserved_worker", side_effect=start_worker), patch(
            "src.automationManager.messagebox.showerror"
        ) as popup:
            manager.beginAutomation(save_image=Mock())
            delay, callback = root.after.call_args.args
            self.assertEqual(0, delay)
            popup.assert_not_called()
            callback()

        title, message = popup.call_args.args
        self.assertEqual("Rotation stopped", title)
        for detail in ("Emission timed out", "COM4", "00000002", "80000004",
                       "00000008", "80000010", "ERR-102"):
            self.assertIn(detail, message)
        self.assertFalse(manager.running)

    def run_rotation(self, output_path, angle=10, screenshots=True, status="completed", steps=3,
                     readme_error=None):
        def variable(value):
            return SimpleNamespace(get=lambda: value)

        laser_tab = SimpleNamespace(
            begin_automation=Mock(),
            laser_settings=((1, 100), (1, 1), (0, 0), 0, 2, 5, "linspace"),
            fileStorageLocation=variable(output_path),
            wait_for_convergence=variable(False),
        )

        def write_readme(path, rotation_degree, workflow_reserved):
            self.assertTrue(workflow_reserved)
            if readme_error is not None:
                raise RuntimeError(readme_error)
            READMEGenerator().generate_readme(path, rotation_degree=rotation_degree)

        laser_tab.generate_readme_automated = Mock(side_effect=write_readme)
        hexapod_tab = SimpleNamespace(
            degrees_of_sweep=variable(angle), stepCount=variable(steps), pumpLaser=variable(0),
        )
        orientation = 12.0
        measured_angles = []
        commanded_angles = []

        def rotate(vector):
            nonlocal orientation
            orientation += vector[2]
            commanded_angles.append(orientation - 12.0)
            return "Success."

        hexapod = SimpleNamespace(
            status_dict={"s_mtp_tx": 1, "s_mtp_ty": 2},
            rotate=Mock(side_effect=rotate),
            translate=Mock(return_value="Success."),
            commandResolutionThread=None,
            ready_for_commands=True,
        )
        instruments = SimpleNamespace(automation_status="running")

        def measure(settings, path, convergence, degree, before_sweep, cancel_event):
            self.assertAlmostEqual(orientation - 12.0, degree)
            measured_angles.append(degree)
            self.assertTrue(Path(path, "README.md").is_file())
            if before_sweep is not None:
                before_sweep()
            Path(path, f"{round(degree, 1)}_degrees.csv").write_text("frequency,signal\n")
            instruments.automation_status = status

        instruments.measure_reserved = Mock(side_effect=measure)
        image_writer = Mock(side_effect=lambda path: Path(path).touch())
        laser_manager = SimpleNamespace(
            capture_rotation_image=Mock(side_effect=lambda writer, path: writer(path)),
        )
        main_gui = SimpleNamespace(
            laserTabObject=laser_tab, hexapodTabObject=hexapod_tab,
            laser_manager=laser_manager,
        )
        manager = AutomationManager(None, instruments, hexapod, main_gui)
        if readme_error is not None:
            with self.assertRaisesRegex(RuntimeError, readme_error):
                manager.runAutomationCycle(save_image=image_writer if screenshots else None)
            instruments.measure_reserved.assert_not_called()
            image_writer.assert_not_called()
            return laser_tab, instruments, image_writer
        manager.runAutomationCycle(save_image=image_writer if screenshots else None)
        laser_tab.begin_automation.assert_called_once_with(workflow_reserved=True)
        expected_angles = (
            [-angle / 2 + angle * i / (steps - 1) for i in range(steps)]
            if steps > 1 else [0.0]
        )
        if status == "completed":
            self.assertEqual(len(measured_angles), steps)
            self.assertAlmostEqual(orientation, 12.0)
        for actual, expected in zip(measured_angles, expected_angles):
            self.assertAlmostEqual(actual, expected)
        for commanded in commanded_angles:
            self.assertLessEqual(abs(commanded), abs(angle) / 2 + 1e-9)
        return laser_tab, instruments, image_writer

    def test_each_angle_has_measurement_image_and_readme(self):
        with tempfile.TemporaryDirectory() as output_path:
            laser_tab, instruments, image_writer = self.run_rotation(output_path)
            position = Path(output_path, "x_1_y_2")
            self.assertEqual(len(list(position.iterdir())), 3)
            for step, degree in enumerate((-5, 0, 5), start=1):
                folder = position / f"step_{step:03d}_{degree}_degrees"
                self.assertEqual(
                    {file.name for file in folder.iterdir()},
                    {"README.md", f"{degree:.1f}_degrees.csv",
                     f"step_{step:03d}_{degree}_degrees.png"},
                )
                self.assertIn(f"Rotation Sweep Angle: {degree} deg", (folder / "README.md").read_text())
                self.assertEqual(instruments.measure_reserved.call_args_list[step - 1].args[1], str(folder))
            self.assertEqual(laser_tab.generate_readme_automated.call_count, 3)
            self.assertEqual(image_writer.call_count, 3)

    def test_single_step_measures_at_starting_orientation(self):
        with tempfile.TemporaryDirectory() as output_path:
            self.run_rotation(output_path, steps=1)

    def test_readme_preparation_failure_prevents_sweep_even_without_screenshots(self):
        for screenshots in (False, True):
            with self.subTest(screenshots=screenshots), tempfile.TemporaryDirectory() as output_path:
                self.run_rotation(output_path, screenshots=screenshots,
                                  readme_error="README beam characterization failed")

    def test_zero_span_stays_at_starting_orientation(self):
        with tempfile.TemporaryDirectory() as output_path:
            self.run_rotation(output_path, angle=0)

    def test_close_negative_angles_remain_separate_without_screenshots(self):
        with tempfile.TemporaryDirectory() as output_path:
            _, instruments, image_writer = self.run_rotation(output_path, angle=-0.04, screenshots=False)
            position = Path(output_path, "x_1_y_2")
            folders = list(position.iterdir())
            self.assertEqual(len(folders), 3)
            for folder in folders:
                self.assertTrue((folder / "README.md").is_file())
                self.assertEqual(len(list(folder.glob("*.csv"))), 1)
                self.assertEqual(list(folder.glob("*.png")), [])
            self.assertEqual(instruments.measure_reserved.call_count, 3)
            image_writer.assert_not_called()

    def test_cancelled_sweep_keeps_current_folder_and_stops(self):
        with tempfile.TemporaryDirectory() as output_path:
            _, instruments, _ = self.run_rotation(output_path, status="cancelled")
            self.assertEqual(instruments.measure_reserved.call_count, 1)
            folder = Path(output_path, "x_1_y_2", "step_001_-5_degrees")
            self.assertEqual(len(list(folder.parent.iterdir())), 1)
            self.assertTrue((folder / "README.md").is_file())
            self.assertTrue((folder / "-5.0_degrees.csv").is_file())

    def test_standalone_readme_omits_rotation_angle(self):
        with tempfile.TemporaryDirectory() as output_path:
            READMEGenerator().generate_readme(output_path)
            self.assertNotIn("Rotation Sweep Angle:", Path(output_path, "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
