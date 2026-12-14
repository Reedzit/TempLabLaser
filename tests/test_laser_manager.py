import unittest

from src.coherentObisLaser import ObisError, ObisSnapshot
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

    def test_uses_configured_ports(self):
        self.assertEqual("COM5", self.red.port)
        self.assertEqual("COM4", self.green.port)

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

    def test_red_refuses_manual_control_from_unexpected_mode(self):
        self.manager.connect("red")
        self.red.mode = "DIGITAL"

        with self.assertRaisesRegex(ObisError, "must be in ANALOG"):
            self.manager.manual_enable("red", 10)

        self.assertEqual([("emission", False)], self.red.calls)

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

    def test_manual_emission_holds_workflow_lock_until_disabled(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)

        self.assertTrue(self.manager._workflow_lock.locked())
        self.manager.manual_disable("red")
        self.assertFalse(self.manager._workflow_lock.locked())

    def test_failed_disable_keeps_workflow_blocked(self):
        self.manager.connect("red")
        self.manager.manual_enable("red", 10)
        self.red.fail_disable = True

        with self.assertRaisesRegex(ObisError, "disable failed"):
            self.manager.manual_disable("red")

        self.assertTrue(self.manager._workflow_lock.locked())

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
