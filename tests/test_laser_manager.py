import unittest
from unittest.mock import patch

from src.coherentObisLaser import CoherentObisLaser, ObisError, ObisSnapshot
from src.laserManager import LaserManager


class FakeLaser:
    instances = {}

    def __init__(self, port, model, wavelength, maximum_power):
        self.port = port
        self.model = model
        self.wavelength = wavelength
        self.maximum_power = maximum_power
        self.connected = False
        self.mode = "ANALOG" if wavelength == 660 else "CWP"
        self.emission = "OFF"
        self.power = 5.0
        self.fault = "00000000"
        self.controller_fault = "80000000"
        self.calls = []
        self.fail_power = False
        self.fail_disable = False
        self.instances[wavelength] = self

    def connect(self):
        self.connected = True
        return self.snapshot()

    def disconnect(self):
        self.connected = False

    def get_modulation_source(self):
        return self.mode

    def set_modulation_source(self, mode):
        self.calls.append(("mode", mode))
        self.mode = mode
        return mode

    def set_emission(self, enabled):
        self.calls.append(("emission", enabled))
        if not enabled and self.fail_disable:
            raise ObisError("disable failed")
        self.emission = "ON" if enabled else "OFF"
        return self.emission

    def set_power_mw(self, power):
        self.calls.append(("power", power))
        if self.fail_power:
            raise ObisError("power failed")
        self.power = float(power)
        return self.power

    def snapshot(self):
        return ObisSnapshot(
            connected=self.connected,
            port=self.port,
            expected_model=self.model,
            wavelength_nm=self.wavelength,
            minimum_power_mw=0.0,
            maximum_power_mw=self.maximum_power,
            setpoint_mw=self.power,
            emission=self.emission,
            modulation_source=self.mode,
            fault=self.fault,
            controller_fault=self.controller_fault,
            interlock="ON",
        )


class LaserManagerTests(unittest.TestCase):
    def setUp(self):
        FakeLaser.instances = {}
        self.manager = LaserManager(laser_factory=FakeLaser)
        self.red = FakeLaser.instances[660]
        self.green = FakeLaser.instances[532]

    def test_manual_cw_can_update_power_and_share_instruments_with_other_laser(self):
        self.manager.connect("red")
        self.manager.connect("green")
        self.manager.manual_enable("red", 2)
        self.manager.manual_enable("green", 3)
        self.manager.manual_enable("red", 4)
        self.assertEqual(4, self.red.power)
        self.assertEqual("ANALOG", self.manager.manual_disable("red").modulation_source)
        self.assertEqual("ON", self.green.emission)
        self.manager.enable_analog_power("red")
        self.assertFalse(self.manager._workflow_lock.locked())
        self.manager.manual_disable("green")
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_rotation_can_reserve_both_active_lasers_without_changing_settings(self):
        for name in self.manager.lasers:
            self.manager.connect(name)
            self.manager.manual_enable(name, 7)
        self.manager.enable_analog_power("red")
        with self.manager._workflow_lock:
            for name, laser in self.manager.lasers.items():
                before = laser.snapshot()
                for command in (self.manager.manual_disable, self.manager.disconnect, self.manager.connect):
                    with self.assertRaisesRegex(ObisError, "another workflow"):
                        command(name)
                self.assertEqual(before, laser.snapshot())
        self.assertEqual("ON", self.green.emission)
        self.assertEqual("ANALOG", self.red.mode)

    def test_measurement_lock_still_blocks_green_cw(self):
        self.manager.connect("green")
        with self.manager._workflow_lock:
            with self.assertRaisesRegex(ObisError, "another workflow"):
                self.manager.manual_enable("green", 1)
        self.assertEqual([], self.green.calls)

    def test_uses_configured_ports(self):
        self.assertEqual("COM5", self.red.port)
        self.assertEqual("COM4", self.green.port)

    def test_rotation_capture_uses_one_mw_then_restores_measurement_settings(self):
        self.manager.connect("red")
        self.manager.connect("green")
        self.red.emission = "ON"
        self.green.power = 9.5

        events = []

        def states():
            return tuple((laser.emission, laser.mode, laser.power) for laser in (self.red, self.green))

        def record_wait(seconds):
            events.append(("wait", seconds, states()))

        def save_image(path):
            events.append(("save", path, states()))

        original = states()
        capture = (("ON", "CWP", 1.0), ("ON", "CWP", 1.0))
        with patch("src.laserManager.sleep", side_effect=record_wait):
            self.manager.capture_rotation_image(save_image, "step.png")

        self.assertEqual([
            ("wait", 1.0, capture),
            ("save", "step.png", capture),
            ("wait", 0.5, capture),
            ("wait", 0.5, original),
        ], events)
        self.assertEqual(original, states())

    def test_rotation_image_write_failure_stops_both_lasers(self):
        self.manager.connect("red")
        self.manager.connect("green")

        def failed_save(path):
            raise OSError("Disk full")

        with self.assertRaisesRegex(OSError, "Disk full"):
            self.manager.capture_rotation_image(failed_save, "step.png")
        self.assertEqual(("OFF", "OFF"), (self.red.emission, self.green.emission))

    def test_red_manual_control_restores_external_analog_mode(self):
        self.manager.connect("red")

        enabled = self.manager.manual_enable("red", 12.5)
        disabled = self.manager.manual_disable("red")

        self.assertEqual("ON", enabled.emission)
        self.assertEqual("CWP", enabled.modulation_source)
        self.assertEqual("OFF", disabled.emission)
        self.assertEqual("ANALOG", disabled.modulation_source)
        self.assertEqual(
            [("emission", False), ("mode", "CWP"), ("power", 12.5), ("emission", True)],
            self.red.calls[:4],
        )

    def test_red_analog_power_hands_control_back_and_releases_workflow(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 12.5)

        snapshot = self.manager.enable_analog_power("red")

        self.assertEqual("ON", snapshot.emission)
        self.assertEqual("ANALOG", snapshot.modulation_source)
        self.assertEqual(
            [("emission", False), ("mode", "ANALOG"), ("emission", True)],
            self.red.calls[-3:],
        )
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_analog_power_can_be_enabled_without_manual_cw_session(self):
        self.manager.connect("red")

        snapshot = self.manager.enable_analog_power("red")

        self.assertEqual("ON", snapshot.emission)
        self.assertEqual("ANALOG", snapshot.modulation_source)
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_failed_analog_handoff_waits_for_verified_stop_before_restoring_mode(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)
        self.red.calls.clear()
        self.red.fail_disable = True

        with self.assertRaisesRegex(ObisError, "cleanup also failed"):
            self.manager.enable_analog_power("red")

        self.assertEqual([("emission", False)] * 2, self.red.calls)
        self.assertFalse(self.manager._workflow_lock.locked())
        self.red.fail_disable = False
        stopped = self.manager.manual_disable("red")
        self.assertEqual(("OFF", "ANALOG"), (stopped.emission, stopped.modulation_source))
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_unconfirmed_analog_handoff_disables_emission(self):
        ready = self.manager.connect("red")
        with patch.object(self.red, "snapshot", side_effect=[ready, ready]):
            with self.assertRaisesRegex(ObisError, "did not confirm"):
                self.manager.enable_analog_power("red")

        self.assertEqual(("emission", False), self.red.calls[-1])
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_analog_power_is_red_only(self):
        self.manager.connect("green")

        with self.assertRaisesRegex(ObisError, "only configured for the red laser"):
            self.manager.enable_analog_power("green")

    def test_analog_power_is_blocked_by_another_workflow(self):
        self.manager.connect("red")
        self.manager._workflow_lock.acquire()

        try:
            with self.assertRaisesRegex(ObisError, "another workflow"):
                self.manager.enable_analog_power("red")
        finally:
            self.manager._workflow_lock.release()

    def test_manual_cw_restores_each_supported_starting_mode(self):
        for name, laser in self.manager.lasers.items():
            for mode in sorted(CoherentObisLaser.VALID_MODES):
                with self.subTest(name=name, mode=mode):
                    laser.mode = mode
                    self.manager.connect(name)
                    enabled = self.manager.manual_enable(name, 10)
                    self.assertEqual(("CWP", "ON"), (enabled.modulation_source, enabled.emission))
                    disabled = self.manager.manual_disable(name)
                    self.assertEqual((mode, "OFF"), (disabled.modulation_source, disabled.emission))
                    self.manager.disconnect(name)

    def test_failed_manual_enable_restores_mode_and_leaves_emission_off(self):
        self.manager.connect("red")
        self.red.fail_power = True

        with self.assertRaisesRegex(ObisError, "power failed"):
            self.manager.manual_enable("red", 10)

        self.assertEqual("OFF", self.red.emission)
        self.assertEqual("ANALOG", self.red.mode)

    def test_fault_blocks_manual_enable(self):
        self.manager.connect("green")
        self.green.fault = "00000001"

        with self.assertRaisesRegex(ObisError, "reports fault"):
            self.manager.manual_enable("green", 10)

        self.assertEqual([("emission", False)], self.green.calls)

    def test_controller_source_bit_does_not_block_manual_enable(self):
        self.manager.connect("green")

        snapshot = self.manager.manual_enable("green", 10)

        self.assertEqual("ON", snapshot.emission)

    def test_active_controller_fault_blocks_manual_enable(self):
        self.manager.connect("green")
        self.green.controller_fault = "80000001"

        with self.assertRaisesRegex(ObisError, "controller reports fault"):
            self.manager.manual_enable("green", 10)

        self.assertEqual([("emission", False)], self.green.calls)

    def test_interlock_blocks_manual_enable(self):
        self.manager.connect("green")
        original_snapshot = self.green.snapshot

        def open_interlock_snapshot():
            snapshot = original_snapshot()
            return ObisSnapshot(**{**snapshot.to_dict(), "interlock": "OFF"})

        self.green.snapshot = open_interlock_snapshot

        with self.assertRaisesRegex(ObisError, "interlock is not confirmed closed"):
            self.manager.manual_enable("green", 10)

        self.assertEqual([("emission", False)], self.green.calls)

    def test_manual_emission_leaves_instruments_available(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)

        self.assertFalse(self.manager._workflow_lock.locked())
        self.manager.manual_disable("red")
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_failed_disable_releases_command_reservation(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)
        self.red.fail_disable = True

        with self.assertRaisesRegex(ObisError, "disable failed"):
            self.manager.manual_disable("red")

        self.assertFalse(self.manager._workflow_lock.locked())

    def test_close_disables_and_restores_connected_red(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)

        errors = self.manager.close()

        self.assertEqual([], errors)
        self.assertFalse(self.red.connected)
        self.assertEqual("OFF", self.red.emission)
        self.assertEqual("ANALOG", self.red.mode)


if __name__ == "__main__":
    unittest.main()
