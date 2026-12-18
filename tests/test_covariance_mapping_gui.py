"""Real Tk covariance/levelling coverage with synthetic devices, never hardware."""

from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from src.covarianceMapping import CovarianceMapper, CovarianceSettings, GaussianReference
from src.mappingSupport import ScanPoint, ScanResult, fit_plane
from src.utilities.covarianceMappingGUI import CovarianceMappingGUI, launch_covariance_mapping_popup


class FakeHexapod:
    def __init__(self):
        self.pose = np.array([10., 20., 3.])
        self.ready_for_commands = True
        self.commandResolutionThread = None
        self.ssh_API = SimpleNamespace(ssh_obj=SimpleNamespace(connected=True), disconnect=Mock())
        self.status_dict = {"s_hexa_bits": {"Control on": True, "Home complete": True},
                            "s_mtp_rx": 0., "s_mtp_ry": 0., "s_mtp_rz": 0.}
        self.moves = []
        self.getState()

    def getState(self):
        self.status_dict.update(zip(("s_mtp_tx", "s_mtp_ty", "s_mtp_tz"), self.pose))

    def checkStatus(self):
        self.getState()
        return self.ready_for_commands

    def translate(self, delta):
        self.moves.append(np.array(delta, copy=True))
        self.pose += delta
        self.getState()
        return "Success."


class FakeCamera:
    def __init__(self, stage):
        self.stage = stage
        self.camera = object()
        self.capture_running = False
        self.capture_thread = None
        self.test_image = None
        self.disconnect = Mock()
        self.read_threads = []
        self.yy, self.xx = np.mgrid[:128, :128]

    def capture_frame(self):
        self.read_threads.append(threading.get_ident())
        x, _, z = self.stage.pose - np.array([10., 20., 3.])
        sigma = np.sqrt(3. ** 2 + (30 * (z - .02 * x)) ** 2)
        intensity = 12 + 170 * np.exp(-((self.xx - 64)**2 + (self.yy - 64)**2) / (2 * sigma**2))
        frame = np.zeros((128, 128, 3), dtype=np.uint8)
        frame[:, :, 2] = np.rint(intensity).astype(np.uint8)
        return frame


class CovarianceMappingGUITests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.errors = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.confirm = self.enterContext(patch("tkinter.messagebox.askokcancel", return_value=True))
        self.stage = FakeHexapod()
        self.camera = FakeCamera(self.stage)
        self.lease = threading.Lock()
        self.popup = launch_covariance_mapping_popup(self.root, self.stage, self.camera, self.lease)
        self.addCleanup(self.close_popup)
        self.root.update()

    def pump_until(self, predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            self.root.update()
            if time.monotonic() > deadline:
                self.fail("Tk worker/close did not finish within thirty seconds")
            time.sleep(.01)

    def close_popup(self):
        if self.popup.winfo_exists():
            self.popup._on_close()
            self.pump_until(lambda: not self.popup.winfo_exists())

    def reference(self, warning=""):
        return SimpleNamespace(
            origin=self.stage.pose.copy(), reference_rotation=np.zeros(3), center=(64, 64),
            frame_shape=(128, 128, 3), preview_frame=self.camera.capture_frame(),
            color="red", settings_key=self.popup._settings().origin_key("red"),
            covariance=np.array([[9., 0.], [0., 16.]]), eigenvalues=np.array([9., 16.]), warning=warning)

    def seed_reference(self):
        self.popup._handle_event("reference", self.reference())
        self.popup._refresh_controls()

    def diagnostic(self, accepted=True, x=0., warning=""):
        return SimpleNamespace(
            x=x, y=0., positions=np.array([-.1, 0., .1]), errors=np.array([.2, .01, .3]),
            eigenvalues=np.array([[10., 18.], [9., 16.], [11., 20.]]),
            fit_errors=np.array([.02, .01, .03]), selected_z=0.,
            selected_eigenvalues=np.array([9., 16.]), reference_eigenvalues=np.array([9., 16.]),
            predicted_z=.02, start_z=.02, prediction_source="plane", lower=-.1, upper=.1,
            accepted=accepted, warning=warning, message="Comparable candidate")

    def capture_reference(self):
        for name, value in {"roi_size": "32", "max_drift": "5", "coarse_points": "5",
                            "max_iterations": "5", "z_tolerance": ".01", "settle_time": "0",
                            "samples": "1"}.items():
            self.popup.values[name].set(value)
        self.popup._capture()
        self.pump_until(lambda: self.popup._worker is None)
        self.errors.assert_not_called()
        self.assertIsNotNone(self.popup._reference)
        return self.popup._reference

    def make_result(self):
        settings = replace(CovarianceSettings(), x_min=0, x_max=3, y_min=0, y_max=3,
                           x_points=4, y_points=4)
        points = []
        for y in range(4):
            for x in range(4):
                if (x, y) == (3, 3):
                    continue
                accepted = (x, y) != (1, 1)
                z = .1 + .01 * x - .02 * y if accepted else 9.
                points.append(ScanPoint(x, y, z, None, .25 if accepted else 4., accepted,
                                        x == 3, 7, "test candidate", included=accepted))
        return ScanResult(points, settings, self.stage.pose.copy(), None, False, True, None, 1.5)

    def test_initial_controls_panels_and_borrowed_devices(self):
        p = self.popup
        self.assertIs(p._lease, self.lease)
        self.assertIs(p.master, self.root)
        self.assertFalse(p._own_stage)
        self.assertFalse(p._own_camera)
        self.assertEqual(self.stage.moves, [])
        self.assertEqual(self.camera.read_threads, [])
        self.assertEqual(p.title(), "Gaussian Covariance Surface Mapping")
        self.assertEqual(p.capture_button["text"], "Capture Gaussian Reference")
        self.assertEqual(p.test_button["text"], "Test Here")
        for button in (p.start_button, p.test_button, p.level_button, p.connect_stage, p.connect_camera):
            self.assertEqual(str(button["state"]), "disabled")
        self.assertEqual(str(p.capture_button["state"]), "normal")
        self.assertFalse(hasattr(p, "mode_control"))
        self.assertFalse(hasattr(p, "mode"))
        self.assertFalse(hasattr(p, "MODES"))
        self.assertEqual(CovarianceMappingGUI.__bases__, (tk.Toplevel,))
        self.assertEqual(p.table.heading("score")["text"], "Rel covariance error")
        self.assertEqual(p.table["columns"][0], "include")
        self.assertEqual(len(p.notebook.tabs()), 3)
        self.assertEqual(set(p._frame_canvases), {"latest", "reference"})
        self.assertEqual(p._frame_canvases["reference"].master["text"], "Reference Gaussian")
        for old_field in ("stack_points", "fit_points", "min_contrast", "ambiguity_margin",
                          "max_curve_error", "max_peak_width", "min_valid_fraction"):
            self.assertNotIn(old_field, p.values)
        instructions = " ".join(str(child["text"]) for child in p.winfo_children()[0].winfo_children()
                                if isinstance(child, tk.ttk.Label))
        for text in ("HOMED", "CONTROL ENABLED", "never homes or moves", "concurrently"):
            self.assertIn(text, instructions)
        self.assertIn("warnings only", p.SCAN_HELP)
        self.assertIn("hard Z envelope", p.SCAN_HELP)

    def test_numeric_settings_and_invalid_integer(self):
        self.assertEqual(self.popup._settings(), CovarianceSettings())
        self.assertEqual(set(self.popup.values), set(CovarianceSettings.__dataclass_fields__))
        self.popup.values["coarse_points"].set("3.5")
        with self.assertRaises(ValueError):
            self.popup._settings()

    def test_reference_math_text_frame_and_warning(self):
        p = self.popup
        p._handle_event("diagnostics", self.diagnostic())
        reference = self.reference("Low signal")
        p._handle_event("reference", reference)
        self.assertIs(p._reference, reference)
        self.assertEqual(p.diagnostics_history, [])
        np.testing.assert_array_equal(p._frame_images["reference"], reference.preview_frame)
        self.assertIn("reference", p._frame_photos)
        for text in ("Variance eigenvalues", "covariance (px^2)", "16.", "WARNING: Low signal"):
            self.assertIn(text, p.reference_text.get())
        self.assertIn("without Z motion", p.status.get())
        p._handle_event("diagnostics", self.diagnostic())
        self.assertIn("Reference WARNING: Low signal", p.diagnostics_text.get())

    def test_diagnostics_plot_actual_errors_normalized_eigenvalues_and_bounds(self):
        d = self.diagnostic(warning="Boundary candidate")
        p = self.popup
        p._handle_event("diagnostics", d)
        np.testing.assert_array_equal(p.response_axes.lines[0].get_xdata(), d.positions)
        np.testing.assert_array_equal(p.response_axes.lines[0].get_ydata(), d.errors)
        np.testing.assert_allclose(p.fit_axes.lines[0].get_ydata(), d.eigenvalues[:, 0] / 9.)
        np.testing.assert_allclose(p.fit_axes.lines[1].get_ydata(), d.eigenvalues[:, 1] / 16.)
        np.testing.assert_array_equal(p.fit_axes.lines[2].get_ydata(), [1., 1.])
        labels = [line.get_label() for line in p.response_axes.lines]
        for label in ("Match tolerance", "Rejection limit", "Selected Z", "Predicted start"):
            self.assertIn(label, labels)
        self.assertTrue(p.response_axes.patches)
        self.assertTrue(p.fit_axes.patches)
        for expected in ("ACCEPTED", "prediction plane", "search bounds", "0.0100", "Boundary candidate"):
            self.assertIn(expected, p.diagnostics_text.get())
        p.values["error_limit"].set("unfinished")
        p._render_diagnostics(d)

    def test_history_follows_latest_pins_older_points_and_survives_failure(self):
        p = self.popup
        settings = CovarianceSettings()
        p._handle_event("scan_started", settings)
        first, second = self.diagnostic(False), self.diagnostic(x=1.)
        p._handle_event("diagnostics", first)
        p._handle_event("diagnostics", second)
        self.assertEqual(p.diagnostics_selector.current(), 1)
        p.diagnostics_selector.current(0)
        p._select_diagnostics(object())
        p._handle_event("diagnostics", second)
        self.assertEqual(p.diagnostics_selector.current(), 0)
        self.assertIn("OUTSIDE LIMIT", p.diagnostics_text.get())
        p._handle_event("partial", [ScanPoint(0., 0., 0., None, .8, False, False, 5, "Outside limit", included=False)])
        self.assertEqual(len(p.diagnostics_history), 3)
        self.assertIn("OUTSIDE LIMIT", p.diagnostics_text.get())
        p.diagnostics_selector.current(2)
        p._select_diagnostics(object())
        p._handle_event("diagnostics", second)
        self.assertEqual(p.diagnostics_selector.current(), 3)
        p._handle_event("scan_started", settings)
        self.assertEqual(p.diagnostics_history, [])
        self.assertIsNone(p.last_diagnostics)

    def test_acquisition_invalidates_reference_but_search_fields_do_not(self):
        p = self.popup
        for field in p.REFERENCE_FIELDS:
            p._handle_event("reference", self.reference())
            p.values[field].set(p.values[field].get())
            self.assertIsNone(p._reference, field)
        reference = self.reference()
        p._handle_event("reference", reference)
        for field in ("z_range", "z_min", "z_max", "coarse_points", "max_iterations",
                      "z_tolerance", "match_tolerance", "error_limit", "tie_tolerance", "x_min"):
            p.values[field].set(p.values[field].get())
            self.assertIs(p._reference, reference, field)
        p.color.set("green")
        self.assertIsNone(p._reference)

    def test_capture_is_no_motion_and_test_here_matches_and_restores(self):
        reference = self.capture_reference()
        self.assertIsInstance(reference, GaussianReference)
        self.assertEqual(self.stage.moves, [])
        self.confirm.assert_not_called()
        np.testing.assert_allclose(reference.eigenvalues, [9., 9.], atol=.1)
        np.testing.assert_allclose(reference.covariance, np.eye(2) * 9., atol=.1)
        self.assertEqual(str(self.popup.test_button["state"]), "normal")
        values = {name: var.get() for name, var in self.popup.values.items()}
        self.popup._test_here()
        self.pump_until(lambda: self.popup._worker is None)
        self.errors.assert_not_called()
        result = self.popup.last_result
        self.assertTrue(result.restored)
        self.assertFalse(result.cancelled)
        self.assertEqual(len(result.points), 1)
        point = result.points[0]
        self.assertTrue(self.popup.last_diagnostics.accepted, point.message)
        self.assertTrue(point.included)
        self.assertIsNone(point.profile)
        self.assertAlmostEqual(point.z, 0., delta=.01)
        self.assertEqual((result.settings.x_min, result.settings.x_max, result.settings.y_min,
                          result.settings.y_max, result.settings.x_points, result.settings.y_points),
                         (0., 0., 0., 0., 1, 1))
        self.assertEqual(self.popup.last_diagnostics.prediction_source, "origin")
        self.assertEqual(len(self.popup.diagnostics_history), 1)
        self.assertIn("mean relative covariance error", self.popup.summary.get())
        self.assertEqual({name: var.get() for name, var in self.popup.values.items()}, values)
        np.testing.assert_allclose(self.stage.pose, reference.origin, atol=1e-12)
        self.assertTrue(all(ident != threading.get_ident() for ident in self.camera.read_threads))
        self.assertFalse(self.lease.locked())
        confirmation = self.confirm.call_args.args[1]
        for expected in ("HARD Z envelope", "absolute stage Z [2.5, 3.5]", "included-point plane",
                         "closest successful neighbor", "captured origin XY"):
            self.assertIn(expected, confirmation)

    def test_outside_error_candidate_can_be_manually_included(self):
        point = ScanPoint(0., 0., .1, None, .8, False, False, 5, "Outside error limit", included=False)
        warning = replace(point, x=1., score=.1, included=True, boundary=True, message="Boundary warning")
        missing = replace(point, x=-1., z=float("nan"))
        result = ScanResult([point, warning, missing], CovarianceSettings(), None, None, False, True, None, 1.)
        p = self.popup
        p._handle_event("result", result)
        self.assertFalse(p._display_points[0].use_for_fit)
        self.assertTrue(p._display_points[1].use_for_fit)
        p._change_inclusion(("point-0", "point-2"), True)
        self.assertTrue(result.points[0].included)
        self.assertFalse(result.points[0].matched)
        self.assertEqual(result.points[0].score, .8)
        self.assertFalse(result.points[2].included)
        self.assertEqual(p.table.item("point-0", "values")[0], "[x]")
        self.assertEqual(p.table.item("point-2", "values")[0], "---")

    def test_real_grid_scan_publishes_all_diagnostics_and_preserves_reference(self):
        reference = self.capture_reference()
        self.popup.values["x_points"].set("2")
        self.popup.values["y_points"].set("2")
        self.popup._start_scan()
        self.pump_until(lambda: self.popup._worker is None)
        result = self.popup.last_result
        self.assertTrue(result.restored)
        self.assertFalse(result.cancelled)
        self.assertEqual(len(result.points), 4)
        self.assertEqual(len(self.popup.diagnostics_history), 4)
        self.assertEqual(len(self.popup.table.get_children()), 4)
        # The deliberately short refinement budget may warn without rejecting a fit.
        self.assertTrue(all(point.included for point in result.points), result.points)
        for point in result.points:
            self.assertLessEqual(point.score, result.settings.error_limit)
            self.assertAlmostEqual(point.z, .02 * point.x, delta=.01)
        self.assertIs(self.popup._reference, reference)
        np.testing.assert_array_equal(self.popup._frame_images["reference"], reference.preview_frame)
        np.testing.assert_allclose(self.stage.pose, reference.origin, atol=1e-12)
        self.assertFalse(self.lease.locked())
        self.errors.assert_not_called()

    def test_failed_scan_keeps_partial_points_and_diagnostics_but_invalidates_reference(self):
        reference = self.capture_reference()
        self.popup.values["x_points"].set("2")
        self.popup.values["y_points"].set("2")
        original = CovarianceMapper._search_point

        def search(mapper, *args, **kwargs):
            if mapper.points:
                raise RuntimeError("synthetic search failure")
            return original(mapper, *args, **kwargs)

        with patch.object(CovarianceMapper, "_search_point", search):
            self.popup._start_scan()
            self.pump_until(lambda: self.popup._worker is None)
        self.assertEqual(len(self.popup.partial_points), 1)
        self.assertEqual(len(self.popup.diagnostics_history), 1)
        self.assertIn("FAILED scan", self.popup.summary.get())
        self.assertIsNone(self.popup._reference)
        self.assertIsNone(self.popup._levelling_reference)
        self.assertIsNone(self.popup.last_result)
        np.testing.assert_allclose(self.stage.pose, reference.origin, atol=1e-12)
        self.assertFalse(self.lease.locked())
        self.errors.assert_called_once()

    def test_prediction_snapshot_tracks_manual_choice_without_tk_worker_access(self):
        settings = CovarianceSettings()
        point = ScanPoint(0., 0., .1, None, .8, False, False, 5, "Outside error limit", included=False)
        p = self.popup
        p._handle_event("result", ScanResult([point], settings, None, None, False, True, None, 1.))
        mapper = p._make_mapper(self.stage, self.camera, settings)
        self.assertIsInstance(mapper, CovarianceMapper)
        with patch("src.covarianceMapping.CovarianceMapper") as factory:
            p._make_mapper(self.stage, self.camera, settings)
            snapshot = factory.call_args.kwargs["prediction_points_callback"]
        before = snapshot()
        p._change_inclusion(("point-0",), True)
        after = []
        worker = threading.Thread(target=lambda: after.append(snapshot()))
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(before[0].included)
        self.assertTrue(after[0][0].included)
        self.assertFalse(after[0][0].matched)
        self.assertEqual(after[0][0].score, .8)

    def test_prediction_callback_does_not_publish_previous_scan_rows(self):
        old_settings = CovarianceSettings()
        point = ScanPoint(0., 0., .1, None, .1, True, False, 5, "old scan", included=False)
        self.popup._handle_event("result", ScanResult([point], old_settings, None, None, False, True, None, 1.))
        new_settings = replace(old_settings)
        with patch("src.covarianceMapping.CovarianceMapper") as factory:
            self.popup._make_mapper(self.stage, self.camera, new_settings)
            snapshot = factory.call_args.kwargs["prediction_points_callback"]
        self.assertEqual(snapshot(), ())
        self.popup._handle_event("scan_started", new_settings)
        self.popup._handle_event("progress", (replace(point, included=True), 1, 9))
        self.assertEqual(len(snapshot()), 1)
        self.assertTrue(snapshot()[0].included)

    def test_scan_requires_reference_and_can_decline_confirmation(self):
        self.popup._test_here()
        self.errors.assert_called_once()
        self.assertIsNone(self.popup._worker)
        self.errors.reset_mock()
        self.capture_reference()
        self.confirm.return_value = False
        self.popup._test_here()
        self.assertIsNone(self.popup._worker)
        self.assertEqual(self.stage.moves, [])

    def test_image_panels_render_bgr_as_rgb_without_stretching(self):
        self.seed_reference()
        latest, reference = self.popup._frame_canvases.values()
        self.root.update()
        self.assertLess(self.popup.canvas.get_tk_widget().winfo_rootx(), latest.winfo_rootx())
        self.assertLess(latest.winfo_rootx(), reference.winfo_rootx())
        frame = np.zeros((40, 80, 3), dtype=np.uint8)
        frame[:, :, 2] = 255
        self.popup._frame_images["latest"] = frame
        self.popup._draw_frame("latest")
        photo = self.popup._frame_photos["latest"]
        self.assertLessEqual(abs(photo.width() - 2 * photo.height()), 1)
        self.assertLessEqual(photo.width(), latest.winfo_width())
        self.assertLessEqual(photo.height(), latest.winfo_height())
        self.assertEqual(self.root.tk.call(str(photo), "get", photo.width() // 2, photo.height() // 2), (255, 0, 0))
        self.popup.color.set("green")
        self.assertIsNone(self.popup._frame_images["reference"])
        self.assertNotIn("reference", self.popup._frame_photos)

    def test_worker_frame_queue_keeps_latest_without_replacing_reference(self):
        self.seed_reference()
        reference = self.popup._frame_images["reference"].copy()
        frames = [np.full((20, 40, 3), value, dtype=np.uint8) for value in range(10)]
        worker = threading.Thread(target=lambda: [self.popup._queue_frame(frame) for frame in frames])
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.popup._frames.qsize(), 1)
        self.pump_until(lambda: self.popup._frame_images["latest"] is frames[-1])
        np.testing.assert_array_equal(self.popup._frame_images["reference"], reference)

    def test_progress_plane_mesh_and_marker_preserve_view(self):
        settings = replace(CovarianceSettings(), x_min=0, x_max=1, y_min=0, y_max=1, x_points=2, y_points=2)
        points = [ScanPoint(x, y, .1 + .01*x - .02*y, None, .25, True, False, 7, "Matched", included=True)
                  for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))]
        p = self.popup
        p._handle_event("scan_started", settings)
        p.axes.view_init(elev=35, azim=20)
        p.axes.set_zlim(-150, 250)
        p._handle_event("point_started", (.5, 1.5, 1, 4))
        np.testing.assert_allclose(p._scan_marker.get_data_3d(), [[.5, .5], [1.5, 1.5], [-150, 250]])
        np.testing.assert_allclose(p.axes.get_zlim(), [-150, 250])
        for index, point in enumerate(points, 1):
            with patch.object(p.axes, "plot_wireframe", wraps=p.axes.plot_wireframe) as plane, patch.object(
                    p.axes, "plot_surface", wraps=p.axes.plot_surface) as mesh:
                p._handle_event("progress", (point, index, 4))
            self.assertEqual(len(p.table.get_children()), index)
            self.assertEqual(plane.call_count, int(index >= 3))
            self.assertEqual(mesh.call_count, int(index == 4))
            self.assertIsNone(p._scan_marker)
            self.assertIsNone(p.last_result)
            self.assertTrue(p.summary.get().startswith("Provisional:"))
            self.assertEqual((p.axes.elev, p.axes.azim), (35, 20))

    def test_render_plane_signs_and_excluded_missing_holes(self):
        result = self.make_result()
        plane = fit_plane(result.points)
        np.testing.assert_allclose([plane["slope_x"], plane["slope_y"], plane["intercept"]], [.01, -.02, .1])
        axes = self.popup.axes
        with patch.object(axes, "plot_surface", wraps=axes.plot_surface) as surface, patch.object(
                axes, "plot_wireframe", wraps=axes.plot_wireframe) as wire:
            self.popup._handle_event("result", result)
            self.popup.canvas.draw()
        self.assertEqual(surface.call_count, 4)
        for call in surface.call_args_list:
            xx, yy, zz = call.args
            np.testing.assert_allclose(zz, -(.1 + .01 * xx - .02 * yy) * 1000)
            self.assertFalse(np.any((xx == 1) & (yy == 1)))
            self.assertFalse(np.any((xx == 3) & (yy == 3)))
        wire.assert_called_once()
        xx, yy, zz = wire.call_args.args
        np.testing.assert_allclose(zz, -(.1 + .01 * xx - .02 * yy) * 1000)
        for text in ("Included 14/15", "excluded/no estimate 1", "boundary 3", "0.2500",
                     "-10.0000 / 20.0000 um/mm", "residual RMS/PV", "NEGATIVE stage refocus Z"):
            self.assertIn(text, self.popup.summary.get())
        self.assertEqual(self.popup.table.item("point-5", "values")[7], "n/a")

    def test_rank_deficient_and_single_point_results_have_no_plane(self):
        result = self.make_result()
        with patch.object(self.popup.axes, "plot_wireframe") as wire:
            self.popup._handle_event("result", replace(result, points=[p for p in result.points if p.x == 0]))
        wire.assert_not_called()
        self.assertIn("No plane", self.popup.summary.get())
        settings = replace(CovarianceSettings(), x_min=0., x_max=0., y_min=0., y_max=0., x_points=1, y_points=1)
        self.popup._handle_event("scan_started", settings)
        self.popup._handle_event("progress", (result.points[0], 1, 1))
        np.testing.assert_allclose(self.popup.axes.get_xlim(), [-.05, .05])
        np.testing.assert_allclose(self.popup.axes.get_ylim(), [-.05, .05])

    def test_device_checks_reject_static_camera_virtual_home_and_live_preview(self):
        self.popup._check_devices()
        self.camera.camera = None
        self.camera.test_image = self.camera.capture_frame()
        with self.assertRaisesRegex(RuntimeError, "Camera is disconnected"):
            self.popup._check_devices()
        self.camera.camera = object()
        bits = self.stage.status_dict["s_hexa_bits"]
        bits.update({"Home complete": False, "Home virtual": True})
        with self.assertRaisesRegex(RuntimeError, "homed with control enabled"):
            self.popup._check_devices()
        bits["Home complete"] = True
        self.camera.capture_running = True
        with self.assertRaisesRegex(RuntimeError, "Stop preview in the main app"):
            self.popup._check_devices()
        self.camera.capture_running = False
        self.camera.capture_thread = SimpleNamespace(is_alive=lambda: True)
        with self.assertRaisesRegex(RuntimeError, "Stop preview in the main app"):
            self.popup._check_devices()

    def test_failed_restoration_invalidates_reference_and_reports_error(self):
        self.seed_reference()
        result = replace(self.make_result(), restored=False, restoration_error="Simulated return move rejected")
        self.popup._handle_event("result", result)
        self.assertIs(self.popup.last_result, result)
        self.assertIsNone(self.popup._reference)
        self.assertIsNone(self.popup._levelling_reference)
        self.assertIn("REFERENCE POSE NOT RESTORED", self.popup.status.get())
        self.errors.assert_called_once_with("Restoration Failed", result.restoration_error, parent=self.popup)

    def test_level_sample_cancelled_preview_does_not_move(self):
        self.seed_reference()
        self.popup._handle_event("result", self.make_result())
        self.confirm.return_value = False
        with patch("src.sampleLevelling.apply_levelling") as apply:
            self.popup._level_sample()
        apply.assert_not_called()
        self.assertEqual(self.stage.moves, [])
        self.assertIsNotNone(self.popup._reference)

    def test_level_sample_runs_under_lease_freezes_selection_and_invalidates_reference(self):
        self.seed_reference()
        self.popup._handle_event("result", self.make_result())

        def apply(stage, result, rotation, **kwargs):
            self.assertTrue(self.lease.locked())
            self.assertIs(stage, self.stage)
            self.assertIs(result, self.popup.last_result)
            self.assertIsInstance(kwargs["points"], tuple)
            self.assertIs(kwargs["cancel_event"], self.popup._cancel)
            np.testing.assert_array_equal(rotation, np.zeros(3))

        with patch("src.sampleLevelling.apply_levelling", side_effect=apply) as operation:
            self.popup._level_sample()
            self.pump_until(lambda: self.popup._worker is None)
        operation.assert_called_once()
        self.assertIsNone(self.popup._reference)
        self.assertIsNone(self.popup._levelling_reference)
        self.assertIn("rescan", self.popup.status.get())
        self.assertEqual(str(self.popup.level_button["state"]), "disabled")

    def test_level_failure_requires_fresh_reference(self):
        self.seed_reference()
        self.popup._handle_event("result", self.make_result())
        with patch("src.sampleLevelling.apply_levelling", side_effect=RuntimeError("uncertain state")):
            self.popup._level_sample()
            self.pump_until(lambda: self.popup._worker is None)
        self.errors.assert_called_once()
        self.assertIsNone(self.popup._levelling_reference)
        self.assertIsNone(self.popup._reference)

    def test_level_laser_option_is_passed_to_worker(self):
        self.seed_reference()
        self.popup._handle_event("result", self.make_result())
        self.popup.level_about_laser.set(True)
        with patch("src.sampleLevelling.apply_levelling") as operation:
            self.popup._level_sample()
            self.pump_until(lambda: self.popup._worker is None)
        self.assertTrue(operation.call_args.kwargs["about_laser"])
        for text in ("calibrated laser-spot compensation", "including pivot bias", "endpoint"):
            self.assertIn(text, self.confirm.call_args.args[1])

    def test_starting_scan_disables_old_levelling_result(self):
        self.seed_reference()
        self.popup._handle_event("result", self.make_result())
        self.popup._refresh_controls()
        self.assertEqual(str(self.popup.level_button["state"]), "normal")
        self.popup._handle_event("scan_started", self.popup._settings())
        self.popup._refresh_controls()
        self.assertEqual(str(self.popup.level_button["state"]), "disabled")

    def test_shared_lock_acquisition_is_nonblocking_and_failure_releases_it(self):
        operation = Mock()
        self.lease.acquire()
        try:
            with patch("tkinter.messagebox.showwarning") as warning:
                self.popup._launch_worker("Blocked", operation)
            warning.assert_called_once()
            operation.assert_not_called()
            self.assertIsNone(self.popup._worker)
        finally:
            self.lease.release()
        self.popup._launch_worker("Failure", Mock(side_effect=RuntimeError("synthetic failure")))
        self.pump_until(lambda: self.popup._worker is None)
        self.assertFalse(self.lease.locked())
        self.errors.assert_called_once()

    def test_worker_thread_start_failure_releases_shared_lock(self):
        with patch("threading.Thread.start", side_effect=RuntimeError("cannot start")):
            with self.assertRaisesRegex(RuntimeError, "cannot start"):
                self.popup._launch_worker("Failure", Mock())
        self.assertFalse(self.lease.locked())
        self.assertIsNone(self.popup._worker)

    def test_live_worker_progress_cancellation_and_close_wait_for_restoration(self):
        reference = self.capture_reference()
        self.popup.values["x_points"].set("2")
        self.popup.values["y_points"].set("2")
        original = CovarianceMapper._search_point
        release = threading.Event()
        waiting = threading.Event()

        def search(mapper, *args, **kwargs):
            if len(mapper.points) == 1:
                waiting.set()
                release.wait(timeout=10)
            return original(mapper, *args, **kwargs)

        with patch.object(CovarianceMapper, "_search_point", search):
            try:
                self.popup._start_scan()
                self.pump_until(lambda: waiting.is_set() and len(self.popup.partial_points) == 1)
                self.assertTrue(self.popup._worker.is_alive())
                self.assertIn("Provisional", self.popup.summary.get())
                self.popup._on_close()
                self.root.update()
                self.assertTrue(self.popup.winfo_exists())
                self.assertTrue(self.popup._cancel.is_set())
                self.assertTrue(self.lease.locked())
                self.camera.disconnect.assert_not_called()
            finally:
                release.set()
                self.pump_until(lambda: not self.popup.winfo_exists())
        self.assertTrue(self.popup.last_result.cancelled)
        self.assertTrue(self.popup.last_result.restored)
        np.testing.assert_allclose(self.stage.pose, reference.origin, atol=1e-12)
        self.assertFalse(self.lease.locked())
        self.camera.disconnect.assert_not_called()
        self.stage.ssh_API.disconnect.assert_not_called()
        self.errors.assert_not_called()

    def test_poll_bounds_event_work_and_still_displays_latest_frame(self):
        frame = np.zeros((20, 40, 3), dtype=np.uint8)
        self.popup._queue_frame(frame)
        for i in range(100):
            self.popup._events.put(("status", str(i)))
        with patch.object(self.popup, "after") as schedule:
            self.popup._poll()
        self.assertEqual(self.popup._events.qsize(), 68)
        self.assertIs(self.popup._frame_images["latest"], frame)
        schedule.assert_called_once_with(75, self.popup._poll)

    def test_poll_recovers_after_event_frame_and_control_errors(self):
        p = self.popup
        p._events.put(("bad", None))
        p._events.put(("status", "later event processed"))
        original = p._handle_event

        def handle(kind, data):
            if kind == "bad":
                raise ValueError("bad event")
            original(kind, data)

        with patch.object(p, "_handle_event", side_effect=handle), patch.object(p, "after") as schedule:
            p._poll()
        self.assertEqual(p.status.get(), "later event processed")
        schedule.assert_called_once()
        for method in ("_draw_frame", "_refresh_controls"):
            p._queue_frame(np.zeros((20, 40, 3), dtype=np.uint8))
            with patch.object(p, method, side_effect=ValueError("bad display")), patch.object(p, "after") as schedule:
                p._poll()
            self.assertIn("bad display", p.status.get())
            schedule.assert_called_once()

    def test_close_does_not_disconnect_borrowed_devices(self):
        self.close_popup()
        self.assertTrue(self.root.winfo_exists())
        self.camera.disconnect.assert_not_called()
        self.stage.ssh_API.disconnect.assert_not_called()
        self.assertEqual(self.stage.moves, [])

    def test_close_disconnects_only_owned_devices(self):
        self.popup._own_camera = True
        self.camera.error = None
        self.close_popup()
        self.camera.disconnect.assert_called_once()
        self.stage.ssh_API.disconnect.assert_not_called()

    def test_close_owned_stage_waits_for_command_resolution(self):
        resolving = threading.Event()
        resolving.set()
        self.popup._own_stage = True
        self.stage.commandResolutionThread = SimpleNamespace(is_alive=resolving.is_set)
        self.popup._on_close()
        with patch.object(self.popup, "after"):
            self.popup._poll()
        self.assertTrue(self.popup.winfo_exists())
        self.assertIn("waiting for hexapod command resolution", self.popup.status.get())
        self.stage.ssh_API.disconnect.assert_not_called()
        resolving.clear()
        self.pump_until(lambda: not self.popup.winfo_exists())
        self.stage.ssh_API.disconnect.assert_called_once()
        self.assertFalse(self.stage.ssh_API.ssh_obj.connected)
        self.camera.disconnect.assert_not_called()

    def test_close_borrowed_stage_keeps_session_until_command_resolves(self):
        resolving = threading.Event()
        resolving.set()
        self.stage.commandResolutionThread = SimpleNamespace(is_alive=resolving.is_set)
        self.popup._on_close()
        with patch.object(self.popup, "after"):
            self.popup._poll()
        self.assertTrue(self.popup.winfo_exists())
        self.assertFalse(self.popup._cleaning)
        resolving.clear()
        self.pump_until(lambda: not self.popup.winfo_exists())
        self.stage.ssh_API.disconnect.assert_not_called()
        self.camera.disconnect.assert_not_called()

    def test_direct_script_launch_outside_repository(self):
        script = Path(__file__).resolve().parents[1] / "src" / "utilities" / "covarianceMappingGUI.py"
        command = ("import runpy, tkinter as tk; tk.Misc.mainloop = lambda self: None; "
                   f"runpy.run_path({str(script)!r}, run_name='__main__'); "
                   "import sys; "
                   "assert not any(name in sys.modules for name in "
                   "('src.surfaceMapping', 'src.localFocusMapping', 'src.zStackMapping', 'src.measurementWorkflow')); "
                   "tk._default_root.destroy()")
        result = subprocess.run([sys.executable, "-B", "-c", command], cwd=script.parent,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
