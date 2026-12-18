import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from src.automationManager import AutomationManager


class RotationSweepTests(unittest.TestCase):
    def test_measurements_start_at_negative_half_sweep_and_restore_orientation(self):
        for steps in (3, 5):
            with self.subTest(steps=steps):
                pose = np.zeros(3)
                measured_angles = []

                def rotate(delta):
                    pose[:] += delta
                    return "Success."

                def measure(*_args, **_kwargs):
                    measured_angles.append(pose[2])

                hexapod = SimpleNamespace(
                    status_dict={"s_mtp_tx": 0.0, "s_mtp_ty": 0.0},
                    rotate=rotate, translate=Mock(return_value="Success."),
                    commandResolutionThread=None, ready_for_commands=True,
                )
                instruments = SimpleNamespace(
                    measure_reserved=measure, automation_status="completed",
                )
                laser = Mock(laser_settings=((1, 2), (1, 1), (0, 0), 0, 2, 0, "linspace"))
                laser.fileStorageLocation.get.return_value = "/measurement"
                laser.wait_for_convergence.get.return_value = False
                hexapod_gui = Mock()
                hexapod_gui.degrees_of_sweep.get.return_value = "20"
                hexapod_gui.stepCount.get.return_value = steps
                hexapod_gui.pumpLaser.get.return_value = "0"
                main_gui = SimpleNamespace(laserTabObject=laser, hexapodTabObject=hexapod_gui)
                manager = AutomationManager(None, instruments, hexapod, main_gui)

                with patch("src.automationManager.os.makedirs"):
                    manager.runAutomationCycle()

                np.testing.assert_allclose(measured_angles, np.linspace(-10, 10, steps))
                np.testing.assert_allclose(pose, np.zeros(3), atol=1e-12)


if __name__ == "__main__":
    unittest.main()
