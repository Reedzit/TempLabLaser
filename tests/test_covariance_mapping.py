"""Hardware-free covariance math, warning policy, search and motion regressions."""

import math
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from src import covarianceMapping as cov
from src import mappingSupport as support
from src.mappingSupport import ScanPoint


def settings(**changes):
    values = dict(x_min=-1., x_max=1., y_min=-1., y_max=1.,
                  x_points=2, y_points=2, roi_size=32, max_drift=5,
                  coarse_points=7, max_iterations=8, z_tolerance=.004,
                  samples=1, settle_time=0, z_range=.15)
    values.update(changes)
    return cov.CovarianceSettings(**values)


def gaussian(sigma=(2.5, 2.5), amplitude=160, shape=(96, 96), angle=0):
    yy, xx = np.indices(shape, dtype=float)
    dx, dy = xx - 48, yy - 48
    u = dx * math.cos(angle) + dy * math.sin(angle)
    v = -dx * math.sin(angle) + dy * math.cos(angle)
    pixels = 12 + amplitude * np.exp(-.5 * ((u / sigma[0]) ** 2 + (v / sigma[1]) ** 2))
    return np.clip(np.rint(pixels), 0, 255).astype(np.uint8)


def point(x, y, z, included=True, matched=True):
    return ScanPoint(x, y, z, None, 0., matched, False, 1, "fixture", included)


class FakeStage:
    def __init__(self):
        self.pose = np.array([10., 20., 3.])
        self.ready_for_commands = True
        self.moves = []
        self.status_dict = {
            "s_mtp_rx": .1, "s_mtp_ry": -.2, "s_mtp_rz": .3,
            "s_hexa_bits": {"Control on": True, "Home complete": True,
                            "Error": False, "Motion restricted": False},
        }
        self.getState()

    def getState(self):
        self.status_dict.update(zip(("s_mtp_tx", "s_mtp_ty", "s_mtp_tz"), self.pose))

    def translate(self, delta):
        before = self.pose.copy()
        self.pose += np.asarray(delta)
        self.moves.append((before, self.pose.copy()))
        self.getState()
        return "Success."


class FakeCamera:
    def __init__(self, stage):
        self.camera = object()
        self.capture_running = False
        self.stage = stage
        self.origin = stage.pose.copy()
        self.focus = lambda x, y: -.04 + .025 * x - .015 * y
        self.k = 400.
        self.base = 2.5
        self.shape = (96, 96)
        self.reads = 0
        self.on_read = None

    def capture_frame(self):
        self.reads += 1
        if self.on_read:
            result = self.on_read(self.reads)
            if result is not None:
                return result
        x, y, z = self.stage.pose - self.origin
        sigma = math.sqrt(self.base ** 2 + self.k * (z - self.focus(x, y)) ** 2)
        return gaussian((sigma, sigma), shape=self.shape)


class CovarianceTests(unittest.TestCase):
    def test_settings_reject_nonfinite_counts_and_invalid_bounds(self):
        config = settings()
        for name in vars(config):
            with self.subTest(nonfinite=name), self.assertRaises(ValueError):
                replace(config, **{name: math.nan}).validate()
        invalid = {
            "x_points": (True, 0, 51, 2.5), "y_points": (0, 51),
            "coarse_points": (2, 4, 53), "max_iterations": (0, 51),
            "samples": (0, 26), "roi_size": (15, 31, 258), "max_drift": (-1, 101),
            "roi_x": (-2, 100001, 48), "x_min": (1,), "y_max": (-1,),
            "z_range": (0, -1), "z_tolerance": (0, .15),
            "z_min": (.01, .5), "z_max": (-.01, -.5), "settle_time": (-1,),
            "min_signal": (0,), "max_saturation": (0, 1), "max_beam_error": (0, 1),
            "match_tolerance": (-.1, .6), "error_limit": (0, .05),
            "tie_tolerance": (-.1, .6),
        }
        for name, values in invalid.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    replace(config, **{name: value}).validate()
        replace(config, x_points=1, x_min=0, x_max=0, y_points=1, y_min=0, y_max=0).validate()
        replace(config, roi_x=48, roi_y=48).validate()

    def make_mapper(self, config=None, **callbacks):
        stage = FakeStage()
        camera = FakeCamera(stage)
        mapper = cov.CovarianceMapper(stage, camera, config or settings(), **callbacks)
        mapper.capture_reference()
        return mapper, stage, camera

    def assert_safe_moves(self, stage, origin, config):
        for before, after in stage.moves:
            self.assertGreaterEqual(after[2] - origin[2], config.z_min - 1e-9)
            self.assertLessEqual(after[2] - origin[2], config.z_max + 1e-9)
            if not np.allclose(before[:2], after[:2], atol=1e-9, rtol=0):
                self.assertAlmostEqual(before[2], origin[2])
                self.assertAlmostEqual(after[2], origin[2])

    def test_covariance_sorted_eigenvalues_and_orientation_independence(self):
        matrices = []
        for sx, sy, angle in ((3., 2., 0.), (2., 3., 37.), (3., 2., -81.)):
            matrix, eigenvalues = cov.gaussian_covariance(
                SimpleNamespace(valid=True, sigma_x=sx, sigma_y=sy, angle=angle))
            np.testing.assert_allclose(eigenvalues, [4., 9.], atol=1e-12)
            np.testing.assert_allclose(matrix, matrix.T, atol=1e-12)
            self.assertAlmostEqual(cov.covariance_error(eigenvalues, [9., 4.]), 0.)
            matrices.append(matrix)
        self.assertFalse(np.allclose(matrices[0], matrices[1]))

    def test_error_is_worst_relative_variance_not_mean_or_size(self):
        self.assertAlmostEqual(cov.covariance_error([9.9, 4.], [4., 9.]), .1)
        self.assertAlmostEqual(cov.covariance_error([4 * 1.05 ** 2, 9 * .95 ** 2], [9, 4]), .1025)
        for pair in ([0, 1], [-1, 2], [np.nan, 2], [np.inf, 2], [1], [1, 2, 3]):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                cov.covariance_error(pair, [4, 9])
        for valid, sx, sy, angle in ((False, 2, 3, 0), (True, 0, 3, 0),
                                     (True, -2, 3, 0), (True, 2, 3, math.nan)):
            with self.subTest(sx=sx, valid=valid), self.assertRaises(ValueError):
                cov.gaussian_covariance(SimpleNamespace(valid=valid, sigma_x=sx, sigma_y=sy, angle=angle))

    def test_reference_arrays_are_copied_and_read_only(self):
        mapper, stage, camera = self.make_mapper()
        self.assertEqual(stage.moves, [])
        self.assertNotEqual(camera.focus(0, 0), 0, "Reference must not assume a waist at Z=0")
        reference = mapper.reference
        for name in ("origin", "reference_rotation", "preview_frame", "covariance", "eigenvalues"):
            source = np.array(getattr(reference, name), copy=True)
            copied = replace(reference, **{name: source})
            expected = source.copy()
            source.flat[0] += 1
            np.testing.assert_array_equal(getattr(copied, name), expected)
            with self.assertRaises(ValueError):
                getattr(copied, name).flat[0] = 0

    def test_warning_only_real_fits_remain_finite_while_strict_mode_rejects(self):
        disk = np.full((96, 96), 12, dtype=np.uint8)
        cv2.circle(disk, (48, 48), 6, 180, -1)
        cases = ((gaussian(amplitude=500), "saturated", {}),
                 (gaussian(sigma=(.6, .6)), "unresolved", {}),
                 (disk, "Gaussian core", {}),
                 (gaussian(amplitude=2), "signal", {}),
                 (gaussian(), "raw captures saturated", {"raw_saturated": True}))
        for frame, warning, kwargs in cases:
            with self.subTest(warning=warning):
                strict = support.measure_focus(frame, settings(), "red", "beam_width", (48, 48), **kwargs)
                measured = support.measure_focus(frame, settings(), "red", "beam_width", (48, 48),
                                               warnings_only=True, **kwargs)
                self.assertFalse(strict.valid, strict.message)
                self.assertTrue(measured.valid, measured.message)
                self.assertIn(warning, measured.message)
                self.assertTrue(np.isfinite([measured.value, measured.fit_error,
                                             measured.sigma_x, measured.sigma_y]).all())
                self.assertTrue(np.isfinite(cov.gaussian_covariance(measured)[0]).all())

    def test_solver_nonconvergence_warns_but_nonpositive_model_is_unusable(self):
        solve = support.least_squares

        def altered(*args, **kwargs):
            result = solve(*args, **kwargs)
            result.success = False
            return result

        with patch.object(support, "least_squares", side_effect=altered):
            measured = support.measure_focus(gaussian(), settings(), "red", "beam_width", (48, 48), warnings_only=True)
            strict = support.measure_focus(gaussian(), settings(), "red", "beam_width", (48, 48))
        self.assertTrue(measured.valid)
        self.assertIn("did not converge", measured.message)
        self.assertTrue(np.isfinite(cov.gaussian_covariance(measured)[1]).all())
        self.assertFalse(strict.valid)
        for width in (0., -1., math.nan):
            result = SimpleNamespace(x=np.array([1., 16., 16., width, 2., 0., 0.]))
            with self.subTest(width=width), patch.object(support, "least_squares", return_value=result):
                measured = support.measure_focus(gaussian(), settings(), "red", "beam_width", (48, 48), warnings_only=True)
                self.assertFalse(measured.valid)
                self.assertTrue(math.isnan(measured.value))

    def test_warning_quality_does_not_gate_inclusion_or_finite_diagnostics(self):
        config = settings(min_signal=1000, max_beam_error=1e-6)
        mapper, stage, _ = self.make_mapper(config)
        result = mapper.run()
        self.assertTrue(result.restored)
        for row in result.points:
            self.assertTrue(row.included, row.message)
            self.assertFalse(row.matched)
            self.assertTrue(math.isfinite(row.z))
            self.assertLessEqual(row.score, config.error_limit)
        diagnostic = mapper.last_diagnostics
        self.assertTrue(np.isfinite(diagnostic.errors).all())
        self.assertTrue(np.isfinite(diagnostic.fit_errors).all())
        self.assertTrue(np.all(diagnostic.fit_errors > config.max_beam_error))
        self.assertTrue(all("signal" in warning for warning in diagnostic.sample_warnings))
        self.assertTrue(all("Gaussian core" in warning for warning in diagnostic.sample_warnings))
        self.assert_safe_moves(stage, result.origin, config)

    def test_high_error_candidate_is_retained_but_excluded(self):
        mapper, _, camera = self.make_mapper()
        camera.k = 0
        camera.base = 4.
        row = mapper._search_point(0, 0)
        self.assertTrue(math.isfinite(row.z))
        self.assertGreater(row.score, mapper.settings.error_limit)
        self.assertFalse(row.included)
        self.assertFalse(row.matched)
        self.assertIn("closest candidate retained", row.message)

    def test_acceptable_match_precedes_nearest_start_and_failed_search_keeps_best_error(self):
        for low, high, included in ((.499, .505, True), (.600, .606, False)):
            with self.subTest(low=low):
                mapper, stage, _ = self.make_mapper(settings(z_tolerance=.0005, max_iterations=20))

                def error(*args):
                    z = stage.pose[2] - mapper.origin[2]
                    return min(low + 100 * (z + .1) ** 2, high + 100 * (z - .02) ** 2)

                with patch.object(cov, "covariance_error", side_effect=error):
                    row = mapper._search_point(0, 0)
                self.assertEqual(row.included, included)
                self.assertAlmostEqual(row.z, -.1, delta=.001)
                self.assertAlmostEqual(row.score, low, delta=.0001)

    def test_roundoff_at_covariance_error_limit_is_not_a_rejection(self):
        mapper, _, _ = self.make_mapper()
        _, eigenvalues = cov.gaussian_covariance(SimpleNamespace(
            valid=True, sigma_x=2 * math.sqrt(1.5), sigma_y=3 * math.sqrt(1.5), angle=45.))
        error = cov.covariance_error(eigenvalues, [4., 9.])
        self.assertAlmostEqual(error, .5)
        with patch.object(cov, "covariance_error", return_value=error):
            row = mapper._search_point(0, 0)
        self.assertTrue(row.included, row.message)

    def test_singleton_interval_is_measured_once_at_the_hard_boundary(self):
        mapper, stage, _ = self.make_mapper()
        mapper.points = [point(-1, 0, .65)]
        row = mapper._search_point(0, 0)
        self.assertEqual(row.evaluations, 1)
        self.assertAlmostEqual(row.z, .5)
        self.assertTrue(row.boundary)
        self.assert_safe_moves(stage, mapper.origin, mapper.settings)

    def test_origin_and_rotation_overrides_cannot_reanchor_hard_limits(self):
        mapper, stage, camera = self.make_mapper(settings(z_min=-.1, z_max=.1))
        stage.pose[2] += .2
        before = (len(stage.moves), camera.reads)
        for kwargs in ({"origin": stage.pose.copy()},
                       {"reference_rotation": mapper.reference.reference_rotation + [.01, 0, 0]}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "captured Gaussian reference pose"):
                mapper.run(**kwargs)
        self.assertEqual((len(stage.moves), camera.reads), before)

    def test_boundary_is_warning_only_when_within_error_limit(self):
        mapper, _, camera = self.make_mapper(settings(z_range=.1))
        camera.focus = lambda x, y: .14
        row = mapper._search_point(0, 0)
        self.assertAlmostEqual(row.z, .1, delta=.004)
        self.assertTrue(row.boundary)
        self.assertTrue(row.included, row.message)
        self.assertFalse(row.matched)
        self.assertIn("boundary", row.message)

    def test_two_roots_choose_nearest_predicted_start_not_reference_zero(self):
        stage = FakeStage()
        camera = FakeCamera(stage)
        camera.focus = lambda x, y: -.05
        mapper = cov.CovarianceMapper(stage, camera, settings(tie_tolerance=.02))
        mapper.capture_reference()
        camera.focus = lambda x, y: .05
        # Coarse samples resolve both roots (0 and .10); the prediction favors .10.
        mapper.points = [point(-1, 0, .11)]
        row = mapper._search_point(0, 0)
        self.assertEqual(mapper.last_diagnostics.prediction_source, "neighbor")
        self.assertAlmostEqual(mapper.last_diagnostics.predicted_z, .11)
        self.assertAlmostEqual(row.z, .10, delta=.008)
        self.assertTrue(row.included, row.message)
        self.assertIn("Multiple comparable matches", row.message)
        self.assert_safe_moves(stage, mapper.origin, mapper.settings)

    def test_flat_matching_returns_start_with_warning_not_hard_skip(self):
        mapper, _, camera = self.make_mapper()
        camera.k = 0
        camera.base = math.sqrt(mapper.reference.eigenvalues.mean())
        mapper.points = [point(-1, 0, .037)]
        row = mapper._search_point(0, 0)
        self.assertAlmostEqual(row.z, .037, delta=1e-9)
        self.assertTrue(row.included, row.message)
        self.assertFalse(row.matched)
        self.assertIn("flat", row.message)

    def test_prediction_origin_neighbor_ties_plane_and_excluded_points(self):
        mapper, _, _ = self.make_mapper()
        mapper.points = [point(0, 0, 99, included=False), point(0, 0, math.nan),
                         point(0, 0, 98, included=None, matched=False)]
        self.assertEqual(mapper._prediction(0, 0), (0., "origin"))
        mapper.points += [point(-1, 0, .01), point(1, 0, .02)]
        self.assertEqual(mapper._prediction(0, 0), (.02, "neighbor"))
        self.assertEqual(mapper._prediction(-.9, 0), (.01, "neighbor"))
        mapper.points = [point(0, 0, .01), point(1, 0, .03), point(2, 0, .05)]
        self.assertEqual(mapper._prediction(0, 1)[1], "neighbor")
        mapper.points.append(point(0, 1, -.02, matched=False))
        predicted, source = mapper._prediction(.4, .6)
        self.assertEqual(source, "plane")
        self.assertAlmostEqual(predicted, .01 + .02 * .4 - .03 * .6)

    def test_callback_inclusion_overrides_change_prediction(self):
        mapper, _, _ = self.make_mapper()
        mapper.points = [point(0, 0, .01), point(1, 0, .03), point(0, 1, -.02)]
        self.assertEqual(mapper._prediction(.2, .2)[1], "plane")
        overrides = [replace(p, included=False) for p in mapper.points]
        mapper.prediction_points_callback = lambda: overrides
        self.assertEqual(mapper._prediction(.2, .2), (0., "origin"))
        mapper.points[0] = replace(mapper.points[0], included=False)
        overrides[0] = replace(overrides[0], included=True)
        self.assertEqual(mapper._prediction(.2, .2), (.01, "neighbor"))

    def test_hard_envelope_for_large_plane_predictions_and_direct_moves(self):
        mapper, stage, _ = self.make_mapper(settings(z_min=-.1, z_max=.1))
        for predicted in (-10., 10.):
            mapper.points = [point(0, 0, 0), point(1, 0, predicted), point(0, 1, 0)]
            row = mapper._search_point(1, 0)
            self.assertFalse(row.included)
            self.assertTrue(math.isnan(row.z))
        before = len(stage.moves)
        with self.assertRaisesRegex(ValueError, "hard travel envelope"):
            mapper._move(mapper.origin + [0, 0, .101])
        self.assertEqual(len(stage.moves), before)
        self.assert_safe_moves(stage, mapper.origin, mapper.settings)

    def test_diagnostics_preserve_raw_prediction_while_bounds_are_clipped(self):
        mapper, stage, _ = self.make_mapper(settings(z_min=-.1, z_max=.1))
        mapper.points = [point(0, 0, .12)]
        mapper._search_point(0, 0)
        diagnostic = mapper.last_diagnostics
        self.assertAlmostEqual(diagnostic.lower, -.03)
        self.assertAlmostEqual(diagnostic.upper, .1)
        self.assert_safe_moves(stage, mapper.origin, mapper.settings)
        self.assertIn("clipped", diagnostic.warning)
        self.assertAlmostEqual(diagnostic.predicted_z, .12)

    def test_cancellation_restores_xyz_with_safe_lateral_transit(self):
        mapper, stage, camera = self.make_mapper()
        origin = mapper.origin.copy()

        def cancel_when_displaced(_):
            if abs(stage.pose[2] - origin[2]) > .01:
                mapper.cancel_event.set()

        camera.on_read = cancel_when_displaced
        result = mapper.run()
        self.assertTrue(result.cancelled)
        self.assertTrue(result.restored)
        np.testing.assert_allclose(stage.pose, origin)
        self.assert_safe_moves(stage, origin, mapper.settings)

    def test_camera_errors_and_frame_dimension_changes_restore_and_propagate(self):
        for failure in ("acquisition", "dimensions"):
            with self.subTest(failure=failure):
                mapper, stage, camera = self.make_mapper()
                origin = mapper.origin.copy()

                def fail_when_displaced(_):
                    if abs(stage.pose[2] - origin[2]) > .01:
                        if failure == "acquisition":
                            raise RuntimeError("Camera acquisition failed")
                        return gaussian(shape=(98, 98))

                camera.on_read = fail_when_displaced
                with self.assertRaisesRegex(RuntimeError, "reference pose restored") as raised:
                    mapper.run()
                self.assertIn(failure, str(raised.exception))
                np.testing.assert_allclose(stage.pose, origin)
                self.assert_safe_moves(stage, origin, mapper.settings)

    def test_numerical_fit_failure_yields_nan_excluded_rows_not_acquisition_error(self):
        mapper, stage, _ = self.make_mapper()
        with patch.object(support, "least_squares", side_effect=ValueError("no numerical fit")):
            result = mapper.run()
        self.assertTrue(result.restored)
        self.assertFalse(result.cancelled)
        self.assertEqual(len(result.points), 4)
        for row in result.points:
            self.assertTrue(math.isnan(row.z))
            self.assertFalse(row.included)
            self.assertFalse(row.matched)
            self.assertGreater(row.evaluations, 0)
            self.assertIn("No finite positive Gaussian covariance", row.message)
        self.assertTrue(all("no usable numerical result" in warning
                            for warning in mapper.last_diagnostics.sample_warnings))
        self.assertEqual(mapper.last_diagnostics.prediction_source, "origin")
        np.testing.assert_allclose(stage.pose, mapper.origin)

    def test_stale_origin_settings_and_invalid_covariance_fail_before_motion(self):
        mapper, stage, camera = self.make_mapper()
        reference = mapper.reference
        invalid = (replace(reference, covariance=np.array([[1., 2.], [0., 1.]])),
                   replace(reference, covariance=np.diag([-1., 2.])),
                   replace(reference, covariance=np.full((2, 2), np.nan)),
                   replace(reference, eigenvalues=reference.eigenvalues * 2),
                   replace(reference, covariance=np.eye(3)))
        for candidate in invalid:
            with self.subTest(covariance=candidate.covariance), self.assertRaises(ValueError):
                mapper.run(candidate)
        mapper.settings = replace(mapper.settings, min_signal=6.)
        with self.assertRaisesRegex(ValueError, "changed"):
            mapper.run(reference)
        mapper.settings = settings()
        stage.pose[0] += .01
        with self.assertRaisesRegex(RuntimeError, "Stage moved"):
            mapper.run(reference)
        stage.pose[:] = reference.origin
        stage.status_dict["s_mtp_rx"] += .01
        with self.assertRaisesRegex(RuntimeError, "rotated"):
            mapper.run(reference)
        self.assertEqual(stage.moves, [])
        self.assertEqual(camera.reads, 6)


if __name__ == "__main__":
    unittest.main()
