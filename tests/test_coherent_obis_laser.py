import unittest

from src.coherentObisLaser import (
    CoherentObisLaser,
    ObisIdentityError,
    ObisProtocolError,
)


class FakeSerial:
    def __init__(self, responses, **kwargs):
        self.responses = {command: list(values) for command, values in responses.items()}
        self.kwargs = kwargs
        self.pending = []
        self.writes = []
        self.is_open = True

    def reset_input_buffer(self):
        self.pending.clear()

    def write(self, payload):
        command = payload.decode("ascii").strip()
        self.writes.append(payload)
        response_sets = self.responses.get(command)
        if response_sets is None:
            self.pending = [b"ERR-100\r\n"]
        else:
            response = response_sets.pop(0) if len(response_sets) > 1 else response_sets[0]
            self.pending = [f"{line}\r\n".encode("ascii") for line in response]
        return len(payload)

    def readline(self):
        return self.pending.pop(0) if self.pending else b""

    def close(self):
        self.is_open = False


def standard_responses(wavelength="660", maximum="0.075"):
    return {
        "SYST:COMM:HAND ON": [["OK"]],
        "*IDN1?": [["Coherent, Inc - 660-75FP", "OK"]],
        "SYST1:INF:MOD?": [["660-75FP", "OK"]],
        "SYST1:INF:SNUM?": [["SN123", "OK"]],
        "SYST1:INF:WAV?": [[wavelength, "OK"]],
        "SOUR1:POW:LIM:LOW?": [["0.001", "OK"]],
        "SOUR1:POW:LIM:HIGH?": [[maximum, "OK"]],
        "SOUR1:POW:LEV:IMM:AMPL?": [["0.010", "OK"]],
        "SOUR1:POW:LEV?": [["0.0095", "OK"]],
        "SOUR1:AM:STAT?": [["OFF", "OK"]],
        "SOUR1:AM:SOUR?": [["ANALOG", "OK"]],
        "SYST:LOCK?": [["ON", "OK"]],
        "SYST1:FAULT?": [["00000000", "OK"]],
        "SYST:FAULT?": [["80000000", "OK"]],
        "SYST1:STAT?": [["00000000", "OK"]],
        "SYST:STAT?": [["80000000", "OK"]],
        "SOUR1:TEMP:BASE?": [["25.0C", "OK"]],
    }


class CoherentObisLaserTests(unittest.TestCase):
    def build_laser(self, responses=None, wavelength=660):
        fake = FakeSerial(responses or standard_responses(str(wavelength)))
        laser = CoherentObisLaser(
            "COM5",
            "OBIS 660-75FP",
            wavelength,
            75,
            serial_factory=lambda **kwargs: fake,
        )
        return laser, fake

    def test_connect_reads_identity_without_changing_laser_state(self):
        laser, fake = self.build_laser()

        snapshot = laser.connect()

        self.assertTrue(snapshot.connected)
        self.assertEqual(660.0, snapshot.wavelength_nm)
        self.assertEqual(75.0, snapshot.maximum_power_mw)
        commands = [payload.decode("ascii").strip() for payload in fake.writes]
        self.assertIn("*IDN1?", commands)
        self.assertNotIn("SOUR1:AM:STAT ON", commands)
        self.assertNotIn("SOUR1:AM:STAT OFF", commands)
        self.assertFalse(any(command.startswith("SOUR1:AM:INT") for command in commands))
        self.assertTrue(all(payload.endswith(b"\r\n") for payload in fake.writes))

    def test_rejects_wrong_wavelength(self):
        laser, _fake = self.build_laser(standard_responses("532", "0.120"))

        with self.assertRaises(ObisIdentityError):
            laser.connect()

        self.assertFalse(laser.connected)

    def test_rejects_wrong_power_class_at_same_wavelength(self):
        laser, _fake = self.build_laser(standard_responses("660", "0.150"))

        with self.assertRaises(ObisIdentityError):
            laser.connect()

    def test_rejects_wrong_model(self):
        responses = standard_responses()
        responses["SYST1:INF:MOD?"] = [["660-150FP", "OK"]]
        laser, _fake = self.build_laser(responses)

        with self.assertRaisesRegex(ObisIdentityError, "Expected OBIS 660-75FP"):
            laser.connect()

    def test_power_is_validated_and_verified_in_milliwatts(self):
        responses = standard_responses()
        responses["SOUR1:POW:LEV:IMM:AMPL 0.020000"] = [["OK"]]
        responses["SOUR1:POW:LEV:IMM:AMPL?"] = [["0.010", "OK"], ["0.020", "OK"]]
        laser, fake = self.build_laser(responses)
        laser.connect()

        self.assertEqual(20.0, laser.set_power_mw(20))
        self.assertIn(b"SOUR1:POW:LEV:IMM:AMPL 0.020000\r\n", fake.writes)
        with self.assertRaises(ValueError):
            laser.set_power_mw(80)

    def test_emission_and_mode_changes_are_verified(self):
        responses = standard_responses()
        responses["SOUR1:AM:STAT ON"] = [["OK"]]
        responses["SOUR1:AM:STAT?"] = [["OFF", "OK"], ["ON", "OK"]]
        responses["SOUR1:AM:INT CWP"] = [["OK"]]
        responses["SOUR1:AM:SOUR?"] = [["ANALOG", "OK"], ["CWP", "OK"]]
        laser, _fake = self.build_laser(responses)
        laser.connect()

        self.assertEqual("CWP", laser.set_modulation_source("CWP"))
        self.assertEqual("ON", laser.set_emission(True))

    def test_protocol_errors_include_rejected_command(self):
        responses = standard_responses()
        responses["SOUR1:AM:STAT ON"] = [["ERR-102"]]
        laser, _fake = self.build_laser(responses)
        laser.connect()

        with self.assertRaisesRegex(ObisProtocolError, "ERR-102"):
            laser.set_emission(True)

    def test_snapshot_tolerates_unsupported_optional_query(self):
        responses = standard_responses()
        responses["SOUR1:POW:LEV?"] = [["ERR-100"]]
        laser, _fake = self.build_laser(responses)
        laser.connect()

        snapshot = laser.snapshot()

        self.assertIsNone(snapshot.measured_power_mw)
        self.assertEqual("OFF", snapshot.emission)
        self.assertIn("ERR-100", snapshot.error)

    def test_snapshot_separates_laser_and_controller_fault_words(self):
        laser, _fake = self.build_laser()
        laser.connect()

        snapshot = laser.snapshot()

        self.assertEqual("00000000", snapshot.fault)
        self.assertEqual("80000000", snapshot.controller_fault)


if __name__ == "__main__":
    unittest.main()
