"""Shared scan infrastructure regressions without alternate mapping algorithms."""

from dataclasses import replace
import math
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from src.covarianceMapping import CovarianceSettings
from src.mappingSupport import MappingScanner, ScanPoint, ScanResult, fit_plane, measure_focus, move_and_wait


def point(x, y, z, matched=True, included=None):
    return ScanPoint(x, y, z, None, .1, matched, False, 1, "fixture", included)


class FakeStage:
    def __init__(self):
        self.pose = np.array([10., 20., 3.])
        self.ready_for_commands = True
        self.status_dict = {
            "s_mtp_rx": .1, "s_mtp_ry": -.2, "s_mtp_rz": .3,
            "s_hexa_bits": {"Control on": True, "Home complete": True,
                            "Error": False, "Motion restricted": False},
        }
        self.moves = []
        self.reject_next = False
        self.getState()

    def getState(self):
        self.status_dict.update(zip((f"s_mtp_t{axis}" for axis in "xyz"), self.pose))

    def translate(self, delta):
        self.moves.append((self.pose.copy(), self.pose + delta))
        if self.reject_next:
            self.reject_next = False
            return "Rejected"
        self.pose += delta
        self.getState()
        return "Success."


class FakeCamera:
    def __init__(self):
        self.camera = object()
        self.capture_running = False
        yy, xx = np.indices((96, 96))
        self.frame = np.rint(12 + 160 * np.exp(-((xx - 48) ** 2 + (yy - 48) ** 2) / 18)).astype(np.uint8)
        self.reads = 0

    def capture_frame(self):
        self.reads += 1
        return self.frame


class PlaneTests(unittest.TestCase):
    def test_known_tilt_and_warp_plane_statistics(self):
        for warp in (0., .04):
            with self.subTest(warp=warp):
                points = [point(x, y, .1*x - .2*y + .7 + warp*x*y)
                          for x in (-1, 0, 1) for y in (-1, 0, 1)]
                fit = fit_plane(points)
                np.testing.assert_allclose([fit["slope_x"], fit["slope_y"], fit["intercept"]],
                                           [.1, -.2, .7], atol=1e-12)
                np.testing.assert_allclose(fit["normal"], np.array([.1, -.2, 1]) / math.sqrt(1.05))
                self.assertAlmostEqual(fit["tilt_degrees"], math.degrees(math.atan(math.sqrt(.05))))
                self.assertAlmostEqual(fit["residual_rms"], warp * 2 / 3)
                self.assertAlmostEqual(fit["residual_pv"], warp * 2)
                self.assertAlmostEqual(fit["height_pv"], .6)

    def test_plane_filters_inclusion_nonfinite_and_rank_deficiency(self):
        valid = [point(0, 0, 1, False, True), point(1, 0, 3), point(0, 1, 4)]
        fit = fit_plane(valid + [point(2, 2, 999, False), point(1, 1, 100, True, False),
                                 point(1, 1, math.nan), point(math.inf, 1, 2)])
        np.testing.assert_allclose([fit["slope_x"], fit["slope_y"], fit["intercept"]], [2, 3, 1])
        for points in ([], valid[:2], [point(x, 2*x, x) for x in range(4)],
                       [point(0, 0, z) for z in range(3)]):
            with self.subTest(points=points):
                self.assertIsNone(fit_plane(points))

    def test_result_statistics_distinguish_warning_inclusion_from_matching(self):
        points = [point(0, 0, 1, False, True), point(1, 0, 3), point(0, 1, 4),
                  point(1, 1, 100, True, False), point(2, 1, math.nan, False)]
        points[0] = replace(points[0], boundary=True)
        result = ScanResult(points, CovarianceSettings(), np.zeros(3), None, False, True, None, 2.)
        stats = result.statistics()
        self.assertEqual((stats["total"], stats["matched"], stats["rejected"]), (5, 3, 2))
        self.assertEqual((stats["included"], stats["excluded"], stats["boundary"]), (3, 2, 1))
        self.assertAlmostEqual(stats["score_mean"], .1)
        self.assertEqual(stats["elapsed_seconds"], 2.)
        self.assertAlmostEqual(stats["plane"]["slope_x"], 2.)
        result.points = []
        self.assertTrue(math.isnan(result.statistics()["score_mean"]))


class ScannerTests(unittest.TestCase):
    def make_scanner(self, capture=True, **changes):
        config = replace(CovarianceSettings(), samples=1, settle_time=0,
                         roi_size=32, max_drift=5, x_points=2, y_points=2, **changes)
        scanner = MappingScanner(FakeStage(), FakeCamera(), config)
        if capture:
            scanner.capture_reference()
        return scanner

    def use_search(self, scanner):
        def search(x, y):
            scanner._move(scanner.origin + [x, y, .04])
            return point(x, y, .04)
        scanner._search_point = search

    def test_scan_serpentine_callbacks_and_safe_lateral_transit(self):
        scanner = self.make_scanner()
        self.use_search(scanner)
        events = []

        def started(x, y, index, total):
            np.testing.assert_allclose(scanner.hexapod.pose, scanner.origin + [x, y, 0])
            self.assertEqual(len(scanner.points), index - 1)
            events.append(("start", x, y, index, total))

        scanner.point_started_callback = started
        scanner.progress_callback = lambda p, i, n: events.append(("done", p.x, p.y, i, n))
        result = scanner.run()
        self.assertEqual([(p.x, p.y) for p in result.points], [(-1, -1), (1, -1), (1, 1), (-1, 1)])
        for i, p in enumerate(result.points, 1):
            self.assertEqual(events[2*(i-1)], ("start", p.x, p.y, i, 4))
            self.assertEqual(events[2*(i-1)+1], ("done", p.x, p.y, i, 4))
        self.assertTrue(result.restored)
        np.testing.assert_allclose(scanner.hexapod.pose, result.origin)
        for before, after in scanner.hexapod.moves:
            if not np.allclose(before[:2], after[:2]):
                self.assertAlmostEqual(before[2], result.origin[2])
                self.assertAlmostEqual(after[2], result.origin[2])

    def test_cancel_after_point_preserves_completed_points_and_restores(self):
        scanner = self.make_scanner()
        self.use_search(scanner)
        scanner.progress_callback = lambda *_: scanner.cancel_event.set()
        result = scanner.run()
        self.assertTrue(result.cancelled)
        self.assertTrue(result.restored)
        self.assertEqual(len(result.points), 1)
        np.testing.assert_allclose(scanner.hexapod.pose, result.origin)

    def test_rejected_motion_has_no_point_and_restores(self):
        scanner = self.make_scanner()
        scanner.hexapod.reject_next = True
        with self.assertRaisesRegex(RuntimeError, "move failed: Rejected; reference pose restored"):
            scanner.run()
        self.assertEqual(scanner.points, [])
        np.testing.assert_allclose(scanner.hexapod.pose, scanner.origin)

    def test_acquisition_and_restoration_errors_are_both_reported(self):
        scanner = self.make_scanner()

        def fail(x, y):
            scanner.hexapod.reject_next = True
            raise RuntimeError("Camera acquisition failed")

        scanner._search_point = fail
        with self.assertRaisesRegex(RuntimeError, "Camera acquisition failed; reference restoration FAILED.*Rejected"):
            scanner.run()
        self.assertEqual(scanner.points, [])
        self.assertFalse(np.allclose(scanner.hexapod.pose, scanner.origin))

    def test_unresolved_motion_never_submits_recovery(self):
        for cancel in (False, True):
            scanner = self.make_scanner()

            def unresolved(x, y):
                scanner.hexapod.ready_for_commands = False
                if cancel:
                    raise InterruptedError("cancelled")
                raise TimeoutError("motion timeout")

            scanner._search_point = unresolved
            if cancel:
                result = scanner.run()
                self.assertTrue(result.cancelled)
                self.assertFalse(result.restored)
                self.assertIn("Motion is unresolved", result.restoration_error)
            else:
                with self.assertRaisesRegex(RuntimeError, "motion timeout; reference restoration FAILED.*unresolved"):
                    scanner.run()
            self.assertEqual(len(scanner.hexapod.moves), 1)

    def test_live_static_and_background_capture_are_refused_without_motion(self):
        for attribute, value, message in (("capture_running", True, "live capture"),
                                          ("camera", None, "static test images"),
                                          ("capture_thread", Mock(is_alive=lambda: True), "live capture")):
            for operation in ("capture_reference", "run"):
                with self.subTest(attribute=attribute, operation=operation):
                    scanner = self.make_scanner()
                    before = scanner.camera.reads
                    setattr(scanner.camera, attribute, value)
                    with self.assertRaisesRegex(RuntimeError, message):
                        getattr(scanner, operation)()
                    self.assertEqual(scanner.hexapod.moves, [])
                    self.assertEqual(scanner.camera.reads, before)

    def test_invalid_reference_pose_roi_and_dimensions_fail_before_motion(self):
        scanner = self.make_scanner()
        reference = scanner.reference
        invalid = ({"origin": np.zeros(2)}, {"reference_rotation": [math.nan, 0, 0]},
                   {"center": (1, 1)}, {"center": (48.5, 48)},
                   {"frame_shape": (96,)}, {"preview_frame": np.zeros((10, 10, 3))})
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                scanner.run(replace(reference, **changes))
        self.assertEqual(scanner.hexapod.moves, [])

    def test_explicit_roi_and_invalid_padding(self):
        scanner = self.make_scanner(roi_x=45, roi_y=46)
        self.assertEqual(scanner.reference.center, (45, 46))
        scanner = self.make_scanner(capture=False, roi_x=2, roi_y=2)
        with self.assertRaisesRegex(ValueError, "Padded ROI"):
            scanner.capture_reference()
        self.assertIsNone(scanner.reference)
        self.assertEqual(scanner.hexapod.moves, [])

    def test_average_discards_frames_tracks_raw_saturation_and_owns_snapshots(self):
        scanner = self.make_scanner()
        scanner.settings = replace(scanner.settings, samples=2)
        saturated = scanner.camera.frame.copy()
        saturated[45:52, 45:52] = 255
        normal = scanner.camera.frame
        scanner.camera.capture_frame = Mock(side_effect=[normal, normal, saturated, normal])
        frames = []
        scanner.frame_callback = frames.append
        averaged = scanner._read_average()
        expected = np.rint((saturated.astype(float) + normal) / 2).astype(np.uint8)
        np.testing.assert_array_equal(averaged, expected)
        self.assertEqual(scanner.camera.capture_frame.call_count, 4)
        self.assertTrue(scanner._raw_saturated)
        self.assertEqual(len(frames), 2)
        snapshot = frames[-1].copy()
        normal[:] = 0
        np.testing.assert_array_equal(frames[-1], snapshot)
        self.assertFalse(np.shares_memory(scanner.last_frame, normal))

    def test_frame_validation_color_and_gaussian_only_measurement(self):
        scanner = self.make_scanner()
        image = np.zeros((96, 96, 3), dtype=np.uint8)
        image[:, :, 1] = scanner.camera.frame
        scanner.color = "green"
        np.testing.assert_array_equal(scanner._channel(image), scanner.camera.frame)
        for frame in (image.astype(float), image[:, :, :1], np.zeros(5, dtype=np.uint8)):
            with self.subTest(shape=frame.shape), self.assertRaises(ValueError):
                scanner._channel(frame)
        with self.assertRaises(ValueError):
            measure_focus(image, scanner.settings, "green", "sharpness", (48, 48))


class MotionWaitTests(unittest.TestCase):
    def test_cancel_before_submission_and_readiness_timeout(self):
        stage = FakeStage()
        event = threading.Event()
        event.set()
        command = Mock(return_value="Success.")
        for ready in (False, True):
            stage.ready_for_commands = ready
            with self.assertRaises(InterruptedError):
                move_and_wait(stage, command, event)
        command.assert_not_called()
        stage.ready_for_commands = False
        with patch("src.mappingSupport.time.monotonic", side_effect=[0, 121]):
            with self.assertRaisesRegex(TimeoutError, "readiness"):
                move_and_wait(stage, command)
        command.assert_not_called()

    def test_restoration_ignores_cancellation_before_and_after_submission(self):
        stage = FakeStage()
        stage.ready_for_commands = False
        event = threading.Event()
        event.set()

        def command():
            stage.ready_for_commands = False
            return "Success."

        with patch("src.mappingSupport.time.sleep", side_effect=lambda _: setattr(stage, "ready_for_commands", True)) as sleep:
            move_and_wait(stage, command, event, allow_cancel=False)
        self.assertEqual(sleep.call_count, 2)


if __name__ == "__main__":
    unittest.main()
