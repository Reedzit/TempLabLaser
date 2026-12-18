import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from src.hexapod.laserGeometry import rotation_matrix, laser_spot_on_face
from src.sampleLevelling import (
    apply_levelling, calculate_levelling_rotation, preview_levelling,
)
from src.covarianceMapping import CovarianceSettings
from src.mappingSupport import ScanPoint, ScanResult, fit_plane


def scan_result():
    points = [ScanPoint(x, y, .025*x - .035*y + .4, None, 0, True, False, 1, "test")
              for x in (-1, 0, 1) for y in (-1, 0, 1)]
    return ScanResult(points, CovarianceSettings(), np.array([10., 20., 3.]), None,
                      False, True, None, 0.)


class FakeStage:
    def __init__(self, origin, rotation):
        self.pose = np.concatenate((origin, rotation)).astype(float)
        self.ready_for_commands = True
        self.status_dict = {"s_hexa_bits": {
            "Home complete": True, "Control on": True,
            "Error": False, "Motion restricted": False,
        }}
        self.moves = []
        self.response = "Success."
        self.failure = None
        self.readback_offset = np.zeros(6)
        self.on_rotate = None

    def getState(self):
        self.status_dict.update(zip(
            [f"s_mtp_{kind}{axis}" for kind in "tr" for axis in "xyz"], self.pose))

    def rotate(self, delta):
        self.moves.append(delta.copy())
        self.pose[3:] += delta
        self.pose += self.readback_offset
        if self.on_rotate:
            self.on_rotate()
        if self.failure:
            raise self.failure
        return self.response

    def rotateAroundLaser(self, delta):
        raise AssertionError("Must not use calibrated laser rotation")


class RotationTests(unittest.TestCase):
    def test_exact_shortest_alignment_for_combined_normals_and_nonhome_poses(self):
        for normal in ([.025, -.035, 1], [-.05, .02, 1], [0, 0, 1], [1e-14, 0, 1]):
            normal = np.array(normal) / np.linalg.norm(normal)
            for reference in ([0, 0, 0], [12, -23, 74], [-31, 41, 179.9],
                              [179.9, 110, -179.9], [372, -383, 794]):
                with self.subTest(normal=normal, reference=reference):
                    delta = calculate_levelling_rotation(normal, reference)
                    correction = (rotation_matrix(*(np.array(reference) + delta))
                                  @ rotation_matrix(*reference).T)
                    np.testing.assert_allclose(correction @ normal, [0, 0, 1], atol=2e-14)
                    angle = np.arccos(np.clip((np.trace(correction) - 1)/2, -1, 1))
                    self.assertAlmostEqual(angle, np.arccos(normal[2]), places=7)
                    self.assertTrue(np.all(np.abs(delta) < 10))

    def test_nearest_euler_branch_and_wrapping(self):
        for reference in ([179.99, 110, 179.99], [0, 100, 0], [359.99, 0, -359.99]):
            delta = calculate_levelling_rotation([.01, .01, 1], reference)
            self.assertLess(np.linalg.norm(delta), 5)
        np.testing.assert_allclose(calculate_levelling_rotation([0, 0, 7], [20, 100, 50]),
                                   0, atol=1e-12)

    def test_shape_finite_upward_and_limit_validation(self):
        for normal in ([0, 0, 0], [0, 0, -1], [1, 0, 0], [0, np.nan, 1],
                       [0, 0, np.inf], [0, 1], [[0, 0, 1]]):
            with self.subTest(normal=normal), self.assertRaises(ValueError):
                calculate_levelling_rotation(normal, [0, 0, 0])
        for reference in ([0, 0], [[0, 0, 0]], [np.nan, 0, 0], [0, np.inf, 0]):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                calculate_levelling_rotation([0, 0, 1], reference)
        for limit in (-1, np.nan, np.inf, 90, [5]):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                calculate_levelling_rotation([0, 0, 1], [0, 0, 0], limit)
        with self.assertRaisesRegex(ValueError, "tilt limit"):
            calculate_levelling_rotation([.1, 0, 1], [0, 0, 0])
        normal = [np.sin(np.radians(5)), 0, np.cos(np.radians(5))]
        calculate_levelling_rotation(normal, [0, 0, 0])
        calculate_levelling_rotation([0, 0, 1], [0, 0, 0], 0)
        calculate_levelling_rotation([1e306, 0, 1e308], [0, 0, 0])

    def test_reference_and_final_gimbal_singularities_rejected(self):
        for pitch in (90, -90, 450):
            with self.assertRaisesRegex(ValueError, "gimbal"):
                calculate_levelling_rotation([0, 0, 1], [0, pitch, 0])
        normal = [-np.sin(np.radians(1)), 0, np.cos(np.radians(1))]
        with self.assertRaisesRegex(ValueError, "gimbal"):
            calculate_levelling_rotation(normal, [0, 89, 0])


class LevellingTests(unittest.TestCase):
    def setUp(self):
        self.result = scan_result()
        self.reference = np.array([12., -23., 74.])
        self.stage = FakeStage(self.result.origin, self.reference)

    def apply(self, **kwargs):
        return apply_levelling(self.stage, self.result, self.reference, **kwargs)

    def test_preview_and_apply_align_and_preserve_translation(self):
        before = self.stage.pose.copy()
        preview = preview_levelling(self.result, self.reference)
        delta = self.apply()
        np.testing.assert_allclose(delta, preview)
        np.testing.assert_allclose(self.stage.pose[:3], before[:3])
        normal = fit_plane(self.result.points)["normal"]
        np.testing.assert_allclose(rotation_matrix(*self.stage.pose[3:])
                                   @ rotation_matrix(*self.reference).T @ normal,
                                   [0, 0, 1], atol=1e-14)
        self.assertEqual(len(self.stage.moves), 1)
        with self.assertRaisesRegex(RuntimeError, "stale"):
            self.apply()
        self.assertEqual(len(self.stage.moves), 1)

    def test_preview_safety_and_selected_points(self):
        for changes in ({"restored": False}, {"cancelled": True},
                        {"restoration_error": "failed"}, {"restoration_error": ""}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                preview_levelling(replace(self.result, **changes), self.reference)
        selected = [replace(p, z=0) for p in self.result.points]
        np.testing.assert_allclose(preview_levelling(self.result, self.reference, selected),
                                   0, atol=1e-12)
        for points in ([], selected[:2], [replace(p, included=False) for p in selected],
                       [replace(p, z=np.nan) for p in selected]):
            with self.subTest(points=points), self.assertRaisesRegex(ValueError, "valid plane"):
                preview_levelling(self.result, self.reference, points)
        with patch("src.sampleLevelling.fit_plane", return_value={"normal": [0, 0, 1],
                                                                 "residual_rms": np.inf}):
            with self.assertRaisesRegex(ValueError, "finite valid plane"):
                preview_levelling(self.result, self.reference)

    def test_laser_pivot_compound_move_preserves_spot_with_reference_and_bias(self):
        self.stage.laser_position = [11., 18., 4.]
        pivot = np.array([11.2, 17.7, 4.])
        self.stage.get_rotation_pivot = lambda: pivot
        self.stage.calibration_reference_pose = [3., 4., 1., 8., -10., 35.]
        calibration = self.stage.calibration_reference_pose
        before = np.array(laser_spot_on_face(pivot, self.stage.pose, calibration))

        def compound(translation, rotation):
            self.stage.pose[:3] += translation
            return self.stage.rotate(rotation)

        self.stage.compoundMove = compound
        initial = self.stage.pose.copy()
        self.apply(about_laser=True)
        after = laser_spot_on_face(pivot, self.stage.pose, calibration)
        np.testing.assert_allclose(after, before, atol=1e-13)
        self.assertGreater(np.linalg.norm(self.stage.pose[:3] - initial[:3]), .01)
        normal = fit_plane(self.result.points)["normal"]
        np.testing.assert_allclose(rotation_matrix(*self.stage.pose[3:])
                                   @ rotation_matrix(*self.reference).T @ normal,
                                   [0, 0, 1], atol=1e-14)

    def test_laser_pivot_requires_calibration_before_motion(self):
        with self.assertRaisesRegex(ValueError, "Calibrate"):
            self.apply(about_laser=True)
        self.assertEqual(self.stage.moves, [])

    def test_laser_pivot_rejects_invalid_calibration_before_motion(self):
        self.stage.laser_position = [0, 0, 0]
        self.stage.get_rotation_pivot = lambda: [np.nan, 0, 0]
        with self.assertRaises(ValueError):
            self.apply(about_laser=True)
        self.stage.get_rotation_pivot = lambda: [0, 0, 0]
        self.stage.calibration_reference_pose = [0, 0]
        with self.assertRaises(ValueError):
            self.apply(about_laser=True)
        self.assertEqual(self.stage.moves, [])

    def test_laser_pivot_translation_readback_is_verified(self):
        self.stage.laser_position = [11., 18., 4.]
        self.stage.get_rotation_pivot = lambda: self.stage.laser_position
        self.stage.compoundMove = lambda translation, rotation: self.stage.rotate(rotation)
        with self.assertRaisesRegex(RuntimeError, "uncertain.*readback"):
            self.apply(about_laser=True)
        self.assertEqual(len(self.stage.moves), 1)

    def test_stale_pose_each_axis_blocks_motion(self):
        for axis in range(6):
            with self.subTest(axis=axis):
                self.stage = FakeStage(self.result.origin, self.reference)
                self.stage.pose[axis] += .0021
                with self.assertRaisesRegex(RuntimeError, "stale"):
                    self.apply()
                self.assertEqual(self.stage.moves, [])

    def test_wrapped_pose_and_tolerances_are_accepted(self):
        self.stage.pose[:3] += .001
        self.stage.pose[3:] += [360.001, -360.001, 720.001]
        self.apply()
        self.assertEqual(len(self.stage.moves), 1)

    def test_unsafe_status_blocks_motion(self):
        for bit, value in (("Home complete", False), ("Control on", False),
                           ("Error", True), ("Motion restricted", True)):
            with self.subTest(bit=bit):
                self.stage = FakeStage(self.result.origin, self.reference)
                self.stage.status_dict["s_hexa_bits"][bit] = value
                with self.assertRaises(RuntimeError):
                    self.apply()
                self.assertEqual(self.stage.moves, [])
        self.stage = FakeStage(self.result.origin, self.reference)
        self.stage.ready_for_commands = False
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.apply()
        self.assertEqual(self.stage.moves, [])

    def test_nonfinite_capture_and_stage_pose_block_motion(self):
        for axis in range(6):
            self.stage = FakeStage(self.result.origin, self.reference)
            self.stage.pose[axis] = np.nan
            with self.assertRaisesRegex(RuntimeError, "nonfinite"):
                self.apply()
            self.assertEqual(self.stage.moves, [])
        self.result.origin = [0, 0]
        with self.assertRaises(ValueError):
            self.apply()

    def test_cancellation_before_command_and_during_motion(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(InterruptedError):
            self.apply(cancel_event=event)
        self.assertEqual(self.stage.moves, [])
        event.clear()
        original = self.stage.getState

        def cancel_on_read():
            original()
            event.set()

        self.stage.getState = cancel_on_read
        with self.assertRaises(InterruptedError):
            self.apply(cancel_event=event)
        self.assertEqual(self.stage.moves, [])
        self.stage.getState = original
        event.clear()
        self.stage.on_rotate = event.set
        self.apply(cancel_event=event)
        self.assertTrue(event.is_set())
        self.assertEqual(len(self.stage.moves), 1)

    def test_command_failures_never_rollback(self):
        for failure in ("Rejected", OSError("connection lost"), TimeoutError("motion timeout")):
            with self.subTest(failure=failure):
                self.stage = FakeStage(self.result.origin, self.reference)
                if isinstance(failure, Exception):
                    self.stage.failure = failure
                else:
                    self.stage.response = failure
                with self.assertRaisesRegex(RuntimeError, "uncertain.*inspect.*recapture"):
                    self.apply()
                self.assertEqual(len(self.stage.moves), 1)

    def test_inflight_cancellation_waits_for_completion(self):
        event = threading.Event()

        def start_motion():
            event.set()
            self.stage.ready_for_commands = False

        self.stage.on_rotate = start_motion
        with patch("src.mappingSupport.time.sleep",
                   side_effect=lambda _: setattr(self.stage, "ready_for_commands", True)) as sleep:
            self.apply(cancel_event=event)
        sleep.assert_called_once()
        self.assertEqual(len(self.stage.moves), 1)

    def test_inflight_timeout_is_uncertain_without_rollback(self):
        self.stage.on_rotate = lambda: setattr(self.stage, "ready_for_commands", False)
        with patch("src.mappingSupport.time.monotonic", side_effect=[0, 0, 121]):
            with self.assertRaisesRegex(RuntimeError, "uncertain.*Timed out"):
                self.apply()
        self.assertEqual(len(self.stage.moves), 1)

    def test_pose_change_before_submission_is_rejected(self):
        original = self.stage.getState
        reads = 0

        def changed_pose():
            nonlocal reads
            reads += 1
            if reads == 2:
                self.stage.pose[0] += .1
            original()

        self.stage.getState = changed_pose
        with self.assertRaisesRegex(RuntimeError, "stale"):
            self.apply()
        self.assertEqual(self.stage.moves, [])

    def test_missing_fault_status_and_invalid_scan_block_motion(self):
        del self.stage.status_dict["s_hexa_bits"]["Error"]
        with self.assertRaisesRegex(RuntimeError, "unknown fault"):
            self.apply()
        self.assertEqual(self.stage.moves, [])
        self.result.restored = False
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.stage.moves, [])

    def test_readback_mismatch_each_axis_is_uncertain(self):
        for axis in range(6):
            with self.subTest(axis=axis):
                self.stage = FakeStage(self.result.origin, self.reference)
                self.stage.readback_offset[axis] = .003
                with self.assertRaisesRegex(RuntimeError, "uncertain.*readback"):
                    self.apply()
                self.assertEqual(len(self.stage.moves), 1)

    def test_readback_fault_or_exception_is_uncertain(self):
        def fault():
            self.stage.status_dict["s_hexa_bits"]["Error"] = True

        self.stage.on_rotate = fault
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.apply()
        self.assertEqual(len(self.stage.moves), 1)
        self.stage = FakeStage(self.result.origin, self.reference)

        def disconnect():
            raise OSError("readback disconnected")

        self.stage.on_rotate = lambda: setattr(self.stage, "getState", disconnect)
        with self.assertRaisesRegex(RuntimeError, "uncertain.*readback disconnected"):
            self.apply()
        self.assertEqual(len(self.stage.moves), 1)


if __name__ == "__main__":
    unittest.main()
