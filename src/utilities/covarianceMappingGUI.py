"""Covariance mapping and sample levelling, with borrowed-device support.

Run with ``python -m src.utilities.covarianceMappingGUI`` or as a script.
Injected devices remain owned by the caller. Hardware imports are lazy.
"""

from dataclasses import replace
import math
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure
from PIL import Image, ImageTk

from src.mappingSupport import fit_plane


class CovarianceMappingGUI(tk.Toplevel):
    SETTINGS_FIELDS = (
        ("x_min", "X min (mm)", "-1"), ("x_max", "X max (mm)", "1"),
        ("x_points", "X points", "3"), ("y_min", "Y min (mm)", "-1"),
        ("y_max", "Y max (mm)", "1"), ("y_points", "Y points", "3"),
        ("z_range", "Local Z range +/- (mm)", "0.15"),
        ("z_min", "Hard Z min (mm)", "-0.5"), ("z_max", "Hard Z max (mm)", "0.5"),
        ("coarse_points", "Coarse Z points (odd)", "7"),
        ("max_iterations", "Iterations per basin", "12"),
        ("z_tolerance", "Z stop tolerance (mm)", "0.002"),
        ("settle_time", "Settle (s)", "0.2"), ("samples", "Samples", "3"),
        ("roi_size", "Measurement ROI (px)", "64"), ("max_drift", "Max drift (px)", "30"),
        ("roi_x", "ROI center X (-1 auto)", "-1"), ("roi_y", "ROI center Y (-1 auto)", "-1"),
        ("min_signal", "Signal warning below", "5"),
        ("max_saturation", "Saturation warning above", "0.05"),
        ("max_beam_error", "Gaussian error warning", "0.12"),
        ("match_tolerance", "Match tolerance", "0.10"),
        ("error_limit", "Match rejection limit", "0.50"),
        ("tie_tolerance", "Comparable minima gap", "0.01"),
    )
    REFERENCE_FIELDS = ("samples", "settle_time", "roi_size", "max_drift", "roi_x", "roi_y",
                        "min_signal", "max_saturation", "max_beam_error")
    SCAN_HELP = (
        "Match sorted reference Gaussian variance eigenvalues; orientation and centroid are ignored. "
        "Prediction: included-point plane -> closest successful neighbor -> origin. Local +/- Z bounds "
        "adapt around prediction but never exceed the hard Z envelope relative to captured origin.\n"
        "Signal, saturation, Gaussian fit and boundary flags are warnings only; error_limit alone rejects "
        "a finite positive fit. Checkboxes control fit/prediction inclusion independently of quality.")
    FRAME_LEGEND = (
        "Cyan: allowed beam search region | Yellow: measurement ROI\n"
        "Magenta: fitted Gaussian ellipse (not a contour); reference Gaussian is the match target")

    def __init__(self, parent=None, hexapod=None, camera_manager=None, workflow_lock=None):
        super().__init__(parent)
        self.title("Gaussian Covariance Surface Mapping")
        self.geometry("1500x900")
        self.minsize(850, 650)
        self.hexapod, self.camera_manager = hexapod, camera_manager
        self._own_stage, self._own_camera = hexapod is None, camera_manager is None
        self._lease = workflow_lock if workflow_lock is not None else threading.Lock()
        self._events = queue.Queue()
        self._frames = queue.Queue(maxsize=1)
        self._frame_images = {"latest": None, "reference": None}
        self._frame_photos, self._frame_canvases = {}, {}
        self._worker = None
        self._cancel = threading.Event()
        self._closing = self._cleaning = self._cleanup_done = False
        self._reference = self._origin = self._reference_rotation = self._reference_key = None
        self.last_result = self._levelling_reference = None
        self.partial_points = []
        self._scan_settings = self._active_point = self._scan_marker = None
        self._controls = []
        self._hidden_root = None
        self._fit_inclusion = {}
        self._display_points = []
        self._display_settings = self._display_elapsed = self._view_result = None
        self._display_provisional = False
        self.last_diagnostics = None
        self.diagnostics_history = []
        self._follow_diagnostics = True
        self.status = tk.StringVar(value="Connect devices, then Capture Gaussian Reference (no Z motion).")
        self.connections = tk.StringVar()
        self.reference_text = tk.StringVar(value="Gaussian reference: not captured.")
        self.summary = tk.StringVar(value="No scan result.")
        self.color = tk.StringVar(value="red")
        self.level_about_laser = tk.BooleanVar(value=False)
        self.diagnostics_text = tk.StringVar()
        self.values = {}
        self._build_ui()
        for name in self.REFERENCE_FIELDS:
            self.values[name].trace_add("write", self._invalidate_reference)
        self.color.trace_add("write", self._invalidate_reference)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._refresh_controls()
        self.after(75, self._poll)

    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)
        ttk.Label(top, text=(
            "Requires a HOMED hexapod with CONTROL ENABLED. Capture Gaussian Reference records "
            "the current pose, ROI and Gaussian without Z motion. Connect never homes or moves. "
            "Stop main-app preview and do not use shared hardware controls concurrently.\n"
            "Matching compares Gaussian variance eigenvalues, not orientation or centroid. "
            "Beam shape matching does not guarantee surface height on rough samples."),
            wraplength=1120).pack(anchor=tk.W)
        row = ttk.Frame(top)
        row.pack(fill=tk.X, pady=5)
        self.connect_stage = ttk.Button(row, text="Connect Hexapod", command=lambda: self._connect("stage"))
        self.connect_camera = ttk.Button(row, text="Connect Camera", command=lambda: self._connect("camera"))
        for button in (self.connect_stage, self.connect_camera):
            button.pack(side=tk.LEFT, padx=(0, 5))
            self._controls.append(button)
        ttk.Label(row, textvariable=self.connections).pack(side=tk.LEFT, padx=10)
        settings = ttk.LabelFrame(self, text="Scan Settings (X/Y offsets from captured origin)", padding=6)
        settings.pack(fill=tk.X, padx=8)
        for index, (name, label, default) in enumerate(self.SETTINGS_FIELDS):
            row, col = divmod(index, 6)
            self.values[name] = tk.StringVar(value=default)
            ttk.Label(settings, text=label).grid(row=row * 2, column=col, sticky=tk.W, padx=4)
            entry = ttk.Entry(settings, textvariable=self.values[name], width=15)
            entry.grid(row=row * 2 + 1, column=col, sticky=tk.EW, padx=4, pady=(0, 4))
            self._controls.append(entry)
        row, col = divmod(len(self.SETTINGS_FIELDS), 6)
        ttk.Label(settings, text="Beam color").grid(row=row * 2, column=col, sticky=tk.W, padx=4)
        self._color_control = ttk.Combobox(settings, textvariable=self.color, values=("red", "green"),
                                           state="readonly", width=12)
        self._color_control.grid(row=row * 2 + 1, column=col, sticky=tk.EW, padx=4)
        self._controls.append(self._color_control)
        for col in range(6):
            settings.columnconfigure(col, weight=1)
        ttk.Label(settings, text=self.SCAN_HELP, wraplength=1120).grid(
            row=row * 2 + 2, column=0, columnspan=6, sticky=tk.W, padx=4)
        actions = ttk.Frame(self, padding=(8, 6))
        actions.pack(fill=tk.X)
        self.capture_button = ttk.Button(actions, text="Capture Gaussian Reference", command=self._capture)
        self.start_button = ttk.Button(actions, text="Start Covariance Scan", command=self._start_scan)
        self.test_button = ttk.Button(actions, text="Test Here", command=self._test_here)
        self.level_button = ttk.Button(actions, text="Level Sample...", command=self._level_sample)
        self.cancel_button = ttk.Button(actions, text="Cancel", command=self._request_cancel)
        for button in (self.capture_button, self.start_button, self.test_button, self.level_button):
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._controls.append(button)
        self.cancel_button.pack(side=tk.LEFT, padx=(0, 6))
        pivot = ttk.Checkbutton(actions, text="Level about laser spot", variable=self.level_about_laser)
        pivot.pack(side=tk.LEFT, padx=(0, 6))
        self._controls.append(pivot)
        ttk.Button(actions, text="Close", command=self._on_close).pack(side=tk.RIGHT)
        for variable in (self.reference_text, self.status, self.summary):
            ttk.Label(self, textvariable=variable, padding=(8, 2), wraplength=1120).pack(anchor=tk.W)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        plot, table = ttk.Frame(self.notebook), ttk.Frame(self.notebook)
        self.notebook.add(plot, text="Surface (rotate / zoom)")
        self.notebook.add(table, text="Point Details")
        panels = ttk.Panedwindow(plot, orient=tk.HORIZONTAL)
        panels.pack(fill=tk.BOTH, expand=True)
        plot_panel = ttk.Frame(panels)
        panels.add(plot_panel, weight=2)
        for name, title in (("latest", "Latest Captured Frame"), ("reference", "Reference Gaussian")):
            panel = ttk.LabelFrame(panels, text=title, padding=4)
            panels.add(panel, weight=1)
            ttk.Label(panel, text=self.FRAME_LEGEND, wraplength=300, justify=tk.LEFT).pack(
                side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
            canvas = tk.Canvas(panel, width=320, height=240, background="#181818", highlightthickness=0)
            canvas.pack(fill=tk.BOTH, expand=True)
            self._frame_canvases[name] = canvas
            canvas.bind("<Configure>", lambda event, slot=name: self._draw_frame(slot))
            self._draw_frame(name)
        self.figure = Figure(figsize=(5, 4), dpi=100)
        self.axes = self.figure.add_subplot(111, projection="3d")
        self.canvas = FigureCanvasTkAgg(self.figure, master=plot_panel)
        self.toolbar = NavigationToolbar2Tk(self.canvas, plot_panel, pack_toolbar=False)
        self.toolbar.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._label_axes()
        columns = ("include", "x", "y", "z", "status", "score", "eval", "residual", "message")
        labels = ("Include in fit", "X (mm)", "Y (mm)", "Stage dZ (mm)", "Quality", "Rel covariance error",
                  "Evaluations", "Surface residual (um)", "Message")
        self.table = ttk.Treeview(table, columns=columns, show="headings")
        for name, label in zip(columns, labels):
            self.table.heading(name, text=label)
            self.table.column(name, width=300 if name == "message" else 120, stretch=True)
        self.table.column("include", width=100, minwidth=100, stretch=False, anchor=tk.CENTER)
        self.table.tag_configure("warning", foreground="#946000")
        self.table.bind("<Button-1>", self._click_inclusion)
        self.table.bind("<space>", self._toggle_selected)
        vertical = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.table.yview)
        horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        fit_controls = ttk.Frame(table, padding=(0, 4))
        fit_controls.grid(row=2, column=0, columnspan=2, sticky="ew")
        for label, included in (("Include Selected", True), ("Exclude Selected", False)):
            ttk.Button(fit_controls, text=label, command=lambda value=included: self._change_inclusion(
                self.table.selection(), value)).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Label(fit_controls, text="Click [x]/[ ] or press Space to toggle. Heights and quality flags are retained.",
                  wraplength=700).pack(side=tk.LEFT)
        panel = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(panel, text="Covariance Diagnostics")
        self.diagnostics_selector = ttk.Combobox(panel, state="readonly", width=90)
        self.diagnostics_selector.pack(anchor=tk.W)
        self.diagnostics_selector.bind("<<ComboboxSelected>>", self._select_diagnostics)
        ttk.Label(panel, textvariable=self.diagnostics_text, wraplength=1120).pack(fill=tk.X, pady=4)
        self.diagnostics_figure = Figure(figsize=(9, 4), dpi=100, tight_layout=True)
        self.response_axes, self.fit_axes = self.diagnostics_figure.subplots(1, 2)
        self.diagnostics_canvas = FigureCanvasTkAgg(self.diagnostics_figure, master=panel)
        self.diagnostics_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._render_diagnostics()

    def _queue_frame(self, frame):
        # Never accumulate full-resolution frames while Tk draws results.
        try:
            self._frames.get_nowait()
        except queue.Empty:
            pass
        self._frames.put_nowait(frame)

    def _draw_frame(self, name):
        canvas = self._frame_canvases[name]
        width, height = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        canvas.delete("all")
        frame = self._frame_images[name]
        if frame is None:
            self._frame_photos.pop(name, None)
            canvas.create_text(width / 2, height / 2, text="No frame captured", fill="white")
            return
        # CameraManager supplies BGR; Pillow/Tk display RGB.
        image = Image.fromarray(frame if frame.ndim == 2 else frame[:, :, :3][:, :, ::-1])
        scale = min(width / image.width, height / image.height)
        image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                             Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(image, master=canvas)
        self._frame_photos[name] = photo
        canvas.create_image(width / 2, height / 2, image=photo)

    def _label_axes(self):
        self.axes.set_xlabel("Reference X offset (mm)")
        self.axes.set_ylabel("Reference Y offset (mm)")
        self.axes.set_zlabel("Surface height (um)")
        self.axes.set_title("Surface height = -stage refocus dZ (not a correction command)")

    @staticmethod
    def _stage_connected(stage):
        api = getattr(stage, "ssh_API", None)
        return bool(getattr(getattr(api, "ssh_obj", None), "connected", False))

    @staticmethod
    def _camera_connected(camera):
        return camera is not None and getattr(camera, "camera", None) is not None

    def _refresh_controls(self):
        busy = self._worker is not None or self._closing
        for widget in self._controls:
            widget.configure(state=tk.DISABLED if busy else tk.NORMAL)
        self._color_control.configure(state=tk.DISABLED if busy else "readonly")
        stage_ok, camera_ok = self._stage_connected(self.hexapod), self._camera_connected(self.camera_manager)
        self.connections.set(
            f"Stage: {'connected' if stage_ok else 'disconnected'} "
            f"({'owned' if self._own_stage else 'borrowed'}); "
            f"camera: {'connected' if camera_ok else 'disconnected'} "
            f"({'owned' if self._own_camera else 'borrowed'})")
        self.connect_stage.configure(state=tk.NORMAL if not busy and self._own_stage and not stage_ok else tk.DISABLED)
        self.connect_camera.configure(state=tk.NORMAL if not busy and self._own_camera and not camera_ok else tk.DISABLED)
        ready = not busy and stage_ok and camera_ok
        self.capture_button.configure(state=tk.NORMAL if ready else tk.DISABLED)
        for button in (self.start_button, self.test_button):
            button.configure(state=tk.NORMAL if ready and self._reference is not None else tk.DISABLED)
        eligible = (ready and self.last_result is not None and self._levelling_reference is not None
                    and self.last_result.restored and not self.last_result.cancelled
                    and self.last_result.restoration_error is None)
        self.level_button.configure(state=tk.NORMAL if eligible else tk.DISABLED)
        self.cancel_button.configure(state=tk.NORMAL if self._worker and not self._closing and not self._cancel.is_set()
                                     else tk.DISABLED)
        for child in self.toolbar.winfo_children():
            if isinstance(child, (tk.Button, tk.Checkbutton)):
                child.configure(state=tk.DISABLED if busy else tk.NORMAL)

    def _invalidate_reference(self, *_):
        self._levelling_reference = None
        self._reference = self._origin = self._reference_rotation = self._reference_key = None
        self._frame_images["reference"] = None
        self._draw_frame("reference")
        self.reference_text.set("Gaussian reference invalidated: capture again (no Z motion).")
        self._refresh_controls()

    def _settings(self):
        from src.covarianceMapping import CovarianceSettings

        integers = {"x_points", "y_points", "coarse_points", "max_iterations", "samples",
                    "roi_size", "max_drift", "roi_x", "roi_y"}
        settings = CovarianceSettings(**{
            name: int(var.get()) if name in integers else float(var.get())
            for name, var in self.values.items()})
        settings.validate()
        return settings

    def _make_mapper(self, hexapod, camera_manager, settings, **kwargs):
        from src.covarianceMapping import CovarianceMapper

        # The worker reads an atomic list replacement, never Tk variables/widgets.
        kwargs["prediction_points_callback"] = lambda: (
            tuple(self._display_points) if self._display_settings is settings else ())
        return CovarianceMapper(hexapod, camera_manager, settings, **kwargs)

    def _launch_worker(self, label, operation):
        if self._worker is not None or self._closing:
            return
        if not self._lease.acquire(blocking=False):
            messagebox.showwarning("Workflow Busy", "Another workflow owns the stage/camera. Try again when it finishes.", parent=self)
            return
        self._cancel.clear()
        self.status.set(label)

        def work():
            try:
                operation()
            except Exception as exc:
                self._events.put(("error", f"{label} failed: {exc}"))
            finally:
                self._lease.release()
                self._events.put(("finished", None))

        self._worker = threading.Thread(target=work, name="covariance-mapping", daemon=True)
        try:
            self._refresh_controls()
            self._worker.start()
        except Exception:
            self._worker = None
            self._lease.release()
            raise

    def _connect(self, device):
        def connect():
            if device == "camera":
                from src.cameraManager import CameraManager

                camera = CameraManager()
                self.camera_manager = camera
                try:
                    if not camera.connect_camera():
                        raise ConnectionError(camera.error or camera.status)
                    # Use the SDK stream on demand, not a background preview loop.
                except Exception:
                    camera.disconnect()
                    self.camera_manager = None
                    raise
            else:
                from src.hexapod.hexapodControl2 import HexapodControl
                from src.hexapod.SYM_HexaPy import API

                class MappingHexapod(HexapodControl):
                    def connectHexapod(stage):
                        stage.verbose = False
                        stage.ssh_API = API()
                        stage.ssh_API.connect("192.168.16.220", False, False)
                        if not CovarianceMappingGUI._stage_connected(stage):
                            raise ConnectionError("Hexapod SSH connection was not established.")
                        stage.checkStatus()
                        stage.logPosition()

                stage = MappingHexapod.__new__(MappingHexapod)
                self.hexapod = stage
                try:
                    MappingHexapod.__init__(stage)
                except Exception as exc:
                    api = getattr(stage, "ssh_API", None)
                    if api is not None:
                        try:
                            api.disconnect()
                            api.ssh_obj.connected = False
                        except Exception as cleanup:
                            raise RuntimeError(f"{exc}; connection cleanup failed: {cleanup}") from exc
                    self.hexapod = None
                    raise
            self._events.put(("status", f"{device.capitalize()} connected. No motion or homing requested."))

        if self._worker is not None or self._closing:
            return
        self._invalidate_reference()
        self._launch_worker(f"Connecting {device}", connect)

    def _check_devices(self):
        if not self._stage_connected(self.hexapod):
            raise RuntimeError("Hexapod SSH is disconnected. Reconnect and recapture reference.")
        if not self._camera_connected(self.camera_manager):
            raise RuntimeError("Camera is disconnected. Reconnect and recapture reference.")
        capture_thread = getattr(self.camera_manager, "capture_thread", None)
        if getattr(self.camera_manager, "capture_running", False) or (
                capture_thread is not None and capture_thread.is_alive()):
            raise RuntimeError("Camera background capture is active. Stop preview in the main app before capture/scan.")
        resolution = getattr(self.hexapod, "commandResolutionThread", None)
        if resolution is not None and resolution.is_alive():
            raise RuntimeError("Hexapod command is still resolving. Wait until it finishes.")
        if not self.hexapod.checkStatus():
            raise RuntimeError("Hexapod is busy; wait for motion to finish.")
        bits = (self.hexapod.status_dict or {}).get("s_hexa_bits", {})
        if not bits.get("Control on") or not bits.get("Home complete"):
            raise RuntimeError("Hexapod must already be homed with control enabled. This popup will not home or enable it.")

    def _capture(self):
        if self._worker is not None or self._closing:
            return
        try:
            settings, color = self._settings(), self.color.get()
        except Exception as exc:
            messagebox.showerror("Invalid Settings", str(exc), parent=self)
            return
        self._invalidate_reference()

        def capture():
            self._check_devices()
            mapper = self._make_mapper(
                self.hexapod, self.camera_manager, settings, color=color,
                cancel_event=self._cancel, frame_callback=self._queue_frame,
                status_callback=lambda text: self._events.put(("status", text)))
            try:
                reference = mapper.capture_reference()
            except InterruptedError as exc:
                self._events.put(("status", str(exc)))
                return
            if self._cancel.is_set():
                self._events.put(("status", "Reference capture cancelled; capture again."))
                return
            self._events.put(("reference", reference))

        self._launch_worker("Capturing Gaussian reference (no motion)", capture)

    def _test_here(self):
        self._start_scan(test_here=True)

    def _start_scan(self, test_here=False):
        if self._worker is not None or self._closing:
            return
        try:
            settings, color = self._settings(), self.color.get()
            if self._reference is None or self._reference_key != settings.origin_key(color):
                raise ValueError("Capture Gaussian Reference for the current acquisition settings.")
            if test_here:
                settings = replace(settings, x_min=0., x_max=0., y_min=0., y_max=0.,
                                   x_points=1, y_points=1)
                settings.validate()
        except Exception as exc:
            messagebox.showerror("Cannot Start", str(exc), parent=self)
            return
        reference, origin, rotation = self._reference, self._origin.copy(), self._reference_rotation.copy()
        title = "Test Covariance Here" if test_here else "Start Covariance Scan"
        if not messagebox.askokcancel(
                title, f"Confirm safe Z travel within the HARD Z envelope [{settings.z_min:g}, "
                f"{settings.z_max:g}] mm relative to captured origin Z {origin[2]:g} mm "
                f"(absolute stage Z [{origin[2] + settings.z_min:g}, "
                f"{origin[2] + settings.z_max:g}] mm). "
                f"Local +/- {settings.z_range:g} mm search bounds move with the included-point plane, "
                "closest successful neighbor, or origin prediction, clipped to that envelope. "
                + ("Tests only the captured origin XY. " if test_here else "Also moves X/Y over the grid. ")
                + "Confirm exclusive stage/camera use. The backend checks the current pose and attempts "
                "restoration, including cancellation. No leveling or correction is applied.", parent=self):
            return

        def scan():
            self._check_devices()
            mapper = self._make_mapper(
                self.hexapod, self.camera_manager, settings, color=color,
                cancel_event=self._cancel, frame_callback=self._queue_frame,
                status_callback=lambda text: self._events.put(("status", text)),
                diagnostics_callback=lambda data: self._events.put(("diagnostics", data)),
                point_started_callback=lambda x, y, index, total: self._events.put(
                    ("point_started", (x, y, index, total))),
                progress_callback=lambda point, done, total: self._events.put(("progress", (point, done, total))))
            self._events.put(("scan_started", settings))
            try:
                result = mapper.run(reference=reference, origin=origin, reference_rotation=rotation)
            except Exception:
                self._events.put(("partial", list(mapper.points)))
                raise
            self._events.put(("result", result))

        self._launch_worker(title, scan)

    def _level_sample(self):
        from src.sampleLevelling import apply_levelling, preview_levelling

        if self._worker is not None or self._closing:
            return
        try:
            if self.last_result is None or self._levelling_reference is None:
                raise ValueError("Complete a fresh scan before levelling.")
            result, rotation = self.last_result, self._levelling_reference.copy()
            # Freeze checkbox selection so preview and motion use the same fit.
            points = tuple(result.points)
            delta = preview_levelling(result, rotation, points=points)
            plane = fit_plane(points)
            about_laser = self.level_about_laser.get()
        except Exception as exc:
            messagebox.showerror("Cannot Level Sample", str(exc), parent=self)
            return
        if not messagebox.askokcancel(
                "Level Sample to +Z",
                f"Align the fitted surface normal with stage up (+Z).\n"
                f"Tilt: {plane['tilt_degrees']:.4f} deg (maximum 5 deg).\n"
                f"Plane residual RMS: {plane['residual_rms'] * 1000:.3f} um.\n"
                f"Relative Rx/Ry/Rz: {delta[0]:+.5f}, {delta[1]:+.5f}, {delta[2]:+.5f} deg.\n\n"
                "Inspect the fit and included points first. Optical focus estimates are not verified topography. "
                + ("Rotation uses calibrated laser-spot compensation (including pivot bias). "
                   "A valid laser calibration is required; accuracy depends on the calibrated face-plane model. "
                   "Compensation preserves the modelled spot at the endpoint, not a guaranteed fixed-spot trajectory. "
                   if about_laser else
                   "Rotation is about the controller pivot, NOT the laser spot; position/focus may shift. ")
                + "Confirm safe clearance and exclusive hardware use. Cancel does not stop an in-flight move. "
                "Afterwards, refocus, capture a new reference and scan again to verify levelling.", parent=self):
            return

        def level():
            try:
                self._check_devices()
                apply_levelling(self.hexapod, result, rotation, points=points,
                                cancel_event=self._cancel, about_laser=about_laser)
                self._events.put(("status", "Levelling move complete. Refocus, capture a new reference and rescan to verify +Z alignment."))
            finally:
                self._events.put(("levelling_invalidated", None))

        self._launch_worker("Levelling sample to +Z", level)

    def _request_cancel(self):
        self._cancel.set()
        self.status.set("Cancellation requested; waiting for current operation and reference restoration.")
        self._refresh_controls()

    @staticmethod
    def _number(value, digits=5):
        return f"{value:.{digits}f}" if value is not None and math.isfinite(value) else "n/a"

    def _point_row(self, point, plane=None):
        finite = all(math.isfinite(v) for v in (point.x, point.y, point.z))
        included = finite and point.use_for_fit
        residual = None
        if plane is not None and included:
            residual = -(point.z - (plane["intercept"] + plane["slope_x"] * point.x
                                     + plane["slope_y"] * point.y)) * 1000
        quality = ("No estimate" if not finite else "Boundary candidate" if point.boundary
                   else "Quality passed" if point.matched else "Warning")
        self.table.insert("", tk.END, iid=f"point-{len(self.table.get_children())}", values=(
            "[x]" if included else "[ ]" if finite else "---",
            self._number(point.x), self._number(point.y), self._number(point.z), quality,
            self._number(point.score, 4), point.evaluations, self._number(residual, 3), point.message),
            tags=("warning",) if finite and not point.matched else ())

    def _draw_scan_marker(self):
        if self._scan_marker is not None:
            self._scan_marker.remove()
            self._scan_marker = None
        if self._active_point is not None:
            x, y = self._active_point
            lower, upper = self.axes.get_zlim()
            self._scan_marker, = self.axes.plot(
                [x, x], [y, y], [lower, upper], color="magenta", linestyle="--",
                linewidth=2, label="Currently scanning", scalex=False, scaley=False)
            self.axes.set_zlim(lower, upper)

    def _render_points(self, points, settings, elapsed_seconds=None, provisional=False):
        selected, focused, scroll = self.table.selection(), self.table.focus(), self.table.yview()[0]
        displayed = []
        for point in points:
            finite = all(math.isfinite(v) for v in (point.x, point.y, point.z))
            default = point.included if point.included is not None else point.use_for_fit
            included = self._fit_inclusion.setdefault((point.x, point.y), bool(default)) and finite
            displayed.append(replace(point, included=bool(included)))
        self._display_points = displayed
        self._display_settings, self._display_elapsed = settings, elapsed_seconds
        self._display_provisional = provisional
        if provisional:
            self.partial_points = list(displayed)
        if self._view_result is not None:
            self._view_result.points = list(displayed)
        plane = fit_plane(displayed)
        self.table.delete(*self.table.get_children())
        for point in displayed:
            self._point_row(point, plane)
        remaining = set(self.table.get_children())
        self.table.selection_set([item for item in selected if item in remaining])
        if focused in remaining:
            self.table.focus(focused)
        self.table.yview_moveto(scroll)
        included = [p for p in displayed if p.use_for_fit]
        excluded = [p for p in displayed if not p.use_for_fit and all(math.isfinite(v) for v in (p.x, p.y, p.z))]
        elevation, azimuth, roll = self.axes.elev, self.axes.azim, self.axes.roll
        self.axes.clear()
        self._scan_marker = None
        self.axes.view_init(elev=elevation, azim=azimuth, roll=roll)
        self._label_axes()
        xs = np.linspace(settings.x_min, settings.x_max, settings.x_points)
        ys = np.linspace(settings.y_min, settings.y_max, settings.y_points)
        xx, yy = np.meshgrid(xs, ys)
        heights = np.full(xx.shape, np.nan)
        for point in included:
            heights[int(np.argmin(abs(ys - point.y))), int(np.argmin(abs(xs - point.x)))] = -point.z * 1000
        # Render complete cells only: missing/excluded estimates must remain holes.
        for iy in range(len(ys) - 1):
            for ix in range(len(xs) - 1):
                cell = np.s_[iy:iy + 2, ix:ix + 2]
                if np.isfinite(heights[cell]).all():
                    self.axes.plot_surface(xx[cell], yy[cell], heights[cell], color="steelblue", alpha=.55, shade=True)
        for group, color, marker, label in ((included, "navy", "o", "Included in fit"),
                                             (excluded, "gray", "x", "Excluded estimates")):
            if group:
                self.axes.scatter([p.x for p in group], [p.y for p in group], [-p.z * 1000 for p in group],
                                  color=color, marker=marker, label=label)
        if plane is not None:
            zz = -(plane["intercept"] + plane["slope_x"] * xx + plane["slope_y"] * yy) * 1000
            self.axes.plot_wireframe(xx, yy, zz, color="darkorange", linewidth=1,
                                     label="Provisional plane" if provisional else "Fitted plane")
        self._draw_scan_marker()
        if included or excluded or plane is not None or self._active_point is not None:
            self.axes.legend(loc="best")
        self.axes.set_xlim((settings.x_min - .05, settings.x_max + .05)
                           if settings.x_min == settings.x_max else (settings.x_min, settings.x_max))
        self.axes.set_ylim((settings.y_min - .05, settings.y_max + .05)
                           if settings.y_min == settings.y_max else (settings.y_min, settings.y_max))
        self.canvas.draw_idle()
        finite = [p for p in displayed if math.isfinite(p.z)]
        pv = (max(p.z for p in included) - min(p.z for p in included)) * 1000 if included else None
        score_mean = np.mean([p.score for p in included]) if included else None
        elapsed = f"elapsed {elapsed_seconds:.1f} s; " if elapsed_seconds is not None else ""
        summary = (
            ("Provisional: " if provisional else "") +
            f"Covariance estimates {len(finite)}/{len(displayed)}; quality warnings {sum(not p.matched for p in finite)}. "
            f"Included {len(included)}/{len(displayed)}; excluded/no estimate {len(displayed) - len(included)}; "
            f"boundary {sum(p.boundary for p in displayed)}; mean relative covariance error {self._number(score_mean, 4)}; "
            f"{elapsed}refocus Z PV {self._number(pv, 3)} um; "
            f"inspected {len(displayed)}/{settings.x_points * settings.y_points} requested points.\n")
        if plane is None:
            summary += "No plane: need at least 3 noncollinear included estimates (full-rank XY fit)."
        else:
            summary += (
                f"Surface tilt {plane['tilt_degrees']:.5f} deg; surface slopes X/Y "
                f"{-plane['slope_x'] * 1000:.4f} / {-plane['slope_y'] * 1000:.4f} um/mm; "
                f"plane residual RMS/PV {plane['residual_rms'] * 1000:.3f} / "
                f"{plane['residual_pv'] * 1000:.3f} um; height PV {plane['height_pv'] * 1000:.3f} um.")
        self.summary.set(summary + "\nPhysical sign: plotted surface height, slopes and residuals are NEGATIVE stage refocus Z; "
                         "raw stage offsets remain in the table. No correction is applied."
                         "\nFit uses checked estimates only; unchecked estimates remain plotted.")

    def _change_inclusion(self, items, included=None):
        if self._closing or self._display_settings is None:
            return
        for item in items:
            point = self._display_points[self.table.index(item)]
            if all(math.isfinite(v) for v in (point.x, point.y, point.z)):
                self._fit_inclusion[(point.x, point.y)] = not point.use_for_fit if included is None else included
        failed = self.summary.get().startswith("FAILED scan;")
        self._render_points(self._display_points, self._display_settings, self._display_elapsed, self._display_provisional)
        if failed:
            self.summary.set("FAILED scan; completed estimates retained.\n" + self.summary.get())

    def _click_inclusion(self, event):
        if self.table.identify_region(event.x, event.y) != "cell" or self.table.identify_column(event.x) != "#1":
            return
        item = self.table.identify_row(event.y)
        if item:
            self.table.focus_set()
            self.table.selection_set(item)
            self.table.focus(item)
            self._change_inclusion((item,))
        return "break"

    def _toggle_selected(self, _event=None):
        self._change_inclusion(self.table.selection())
        return "break"

    def _render_result(self, result):
        self._active_point = None
        self._render_points(result.points, result.settings, result.elapsed_seconds)
        outcome = "Cancelled" if result.cancelled else "Scan complete"
        restoration = "reference pose restored" if result.restored else "REFERENCE POSE NOT RESTORED"
        self.status.set(f"{outcome}; {restoration}." +
                        (f" {result.restoration_error}" if result.restoration_error else ""))
        if not result.restored:
            self._invalidate_reference()
            if not self._closing:
                messagebox.showerror("Restoration Failed", result.restoration_error or
                                     "Reference pose was not restored. Verify the stage position manually.", parent=self)

    def _clear_diagnostics(self):
        self.last_diagnostics = None
        self.diagnostics_history.clear()
        self._follow_diagnostics = True
        self.diagnostics_selector.configure(values=())
        self.diagnostics_selector.set("")
        self._render_diagnostics()

    def _handle_event(self, kind, data):
        if kind == "status":
            self.status.set(data)
        elif kind == "reference":
            self._reference = data
            self._origin = data.origin.copy()
            self._reference_rotation = data.reference_rotation.copy()
            self._reference_key = data.settings_key
            self._frame_images["reference"] = data.preview_frame.copy()
            self._draw_frame("reference")
            self.reference_text.set(
                f"Gaussian reference XYZ {self._origin} mm; ROI center {data.center} px; {data.color}. "
                f"Variance eigenvalues (px^2): {np.array2string(data.eigenvalues, precision=4)}; "
                f"covariance (px^2): {np.array2string(data.covariance, precision=4)}. "
                + (f"WARNING: {data.warning}" if data.warning else "Reference quality passed."))
            self.status.set("Gaussian reference captured without Z motion. Keep this pose before scan or Test Here.")
            self._clear_diagnostics()
        elif kind == "diagnostics":
            self.last_diagnostics = data
            self.diagnostics_history.append(data)
            self.diagnostics_selector.configure(values=[
                f"Point {i}: X={d.x:.4f}, Y={d.y:.4f} mm | "
                f"{'ACCEPTED' if d.accepted else 'OUTSIDE LIMIT' if np.isfinite(d.selected_z) else 'NO ESTIMATE'}"
                + (f" | WARNING: {d.warning}" if d.warning else "")
                for i, d in enumerate(self.diagnostics_history, 1)])
            if self._follow_diagnostics:
                self.diagnostics_selector.current(len(self.diagnostics_history) - 1)
            self._select_diagnostics()
        elif kind == "scan_started":
            self._fit_inclusion.clear()
            self._view_result = self._levelling_reference = None
            self._clear_diagnostics()
            self._scan_settings = data
            self.partial_points = []
            self._active_point = None
            self._render_points([], data, provisional=True)
            self.status.set("Scanning: 0 points completed; searching first grid point.")
        elif kind == "point_started":
            x, y, index, total = data
            self._active_point = (x, y)
            self._draw_scan_marker()
            self.axes.legend(loc="best")
            self.canvas.draw_idle()
            state = "Cancelling" if self._cancel.is_set() else "Scanning"
            self.status.set(f"{state} point {index}/{total} at X={x:.4f}, Y={y:.4f} mm; searching Z.")
        elif kind == "progress":
            point, done, total = data
            self.partial_points.append(point)
            self._active_point = None
            self._render_points(self.partial_points, self._scan_settings, provisional=True)
            state = "Cancelling" if self._cancel.is_set() else "Scanning"
            self.status.set(f"{state}: {done}/{total}; {point.message}")
        elif kind == "partial":
            self._view_result = None
            self.partial_points = data
            self._active_point = None
            self._render_points(data, self._scan_settings, provisional=True)
            self.summary.set("FAILED scan; completed points shown provisionally. "
                             "Verify stage restoration status in the error message.\n" + self.summary.get())
            self._invalidate_reference()
        elif kind == "result":
            self.last_result = self._view_result = data
            self._levelling_reference = (self._reference_rotation.copy()
                                         if self._reference_rotation is not None else None)
            self.partial_points = []
            self._render_result(data)
        elif kind == "levelling_invalidated":
            self._invalidate_reference()
        elif kind == "error":
            self.status.set(data)
            if not self._closing:
                messagebox.showerror("Covariance Mapping Error", data, parent=self)
        elif kind == "cleanup":
            self._cleanup_done = True
            if data:
                messagebox.showerror("Disconnect Errors", "\n".join(data), parent=self)

    def _select_diagnostics(self, _event=None):
        index = self.diagnostics_selector.current()
        if _event is not None:
            self._follow_diagnostics = index == len(self.diagnostics_history) - 1
        self._render_diagnostics(self.diagnostics_history[index] if index >= 0 else None)

    def _render_diagnostics(self, diagnostic=None):
        response, eigen = self.response_axes, self.fit_axes
        response.clear()
        eigen.clear()
        for axes in (response, eigen):
            axes.set_xlabel("Stage Z offset from origin (mm)")
            axes.grid(alpha=.2)
        response.set_ylabel("Relative covariance error (lower is better)")
        eigen.set_ylabel("Variance / reference variance")
        reference_warning = getattr(self._reference, "warning", "")
        if diagnostic is None:
            response.set_title("Awaiting covariance search")
            eigen.set_title("Sorted Gaussian variance eigenvalues")
            text = "Compare reference eigenvalues; orientation and centroid are ignored."
            if self._reference is not None:
                text += f" Reference variances (px^2): {np.array2string(self._reference.eigenvalues, precision=4)}."
        else:
            d = diagnostic
            response.plot(d.positions, d.errors, "o-", label="Relative covariance error")
            for name, label, color in (("match_tolerance", "Match tolerance", "seagreen"),
                                       ("error_limit", "Rejection limit", "crimson")):
                try:
                    value = float(self.values[name].get())
                except ValueError:
                    continue
                if np.isfinite(value):
                    response.axhline(value, color=color, linestyle=":", label=label)
            ratios = np.asarray(d.eigenvalues) / np.asarray(d.reference_eigenvalues)
            eigen.plot(d.positions, ratios[:, 0], "o-", label="lambda 1 / reference lambda 1")
            eigen.plot(d.positions, ratios[:, 1], "o-", label="lambda 2 / reference lambda 2")
            eigen.axhline(1., color="seagreen", linestyle=":", label="Reference ratio = 1")
            for axes in (response, eigen):
                axes.axvspan(d.lower, d.upper, color="steelblue", alpha=.08, label="Local search bounds")
                axes.axvline(d.lower, color="steelblue", alpha=.5)
                axes.axvline(d.upper, color="steelblue", alpha=.5)
                if np.isfinite(d.selected_z):
                    axes.axvline(d.selected_z, color="darkorange", linestyle="--", label="Selected Z")
                if np.isfinite(d.predicted_z):
                    axes.axvline(d.predicted_z, color="purple", linestyle=":", label="Predicted start")
                if d.start_z is not None and np.isfinite(d.start_z) and d.start_z != d.predicted_z:
                    axes.axvline(d.start_z, color="seagreen", linestyle="--", label="Bounded start")
            verdict = "ACCEPTED" if d.accepted else "OUTSIDE LIMIT" if np.isfinite(d.selected_z) else "NO ESTIMATE"
            response.set_title(f"{verdict}: {d.message}", wrap=True)
            eigen.set_title("Sorted variances; orientation ignored")
            selected = np.flatnonzero(np.isclose(d.positions, d.selected_z, rtol=0., atol=1e-10))
            error = d.errors[selected[0]] if len(selected) else float("nan")
            text = (f"{verdict} | prediction {d.prediction_source}: {self._number(d.predicted_z)} mm; "
                    f"bounded start {self._number(d.start_z)} mm; "
                    f"search bounds [{self._number(d.lower)}, {self._number(d.upper)}] mm; "
                    f"selected Z {self._number(d.selected_z)} mm; relative covariance error {self._number(error, 4)}; "
                    f"selected variances {np.array2string(d.selected_eigenvalues, precision=4)}; "
                    f"reference variances {np.array2string(d.reference_eigenvalues, precision=4)}. "
                    + (f"WARNING: {d.warning}" if d.warning else "No point quality warnings."))
        if reference_warning:
            text += f" Reference WARNING: {reference_warning}"
        self.diagnostics_text.set(text)
        for axes in (response, eigen):
            if axes.get_legend_handles_labels()[0]:
                axes.legend(loc="best", fontsize="small")
        self.diagnostics_canvas.draw_idle()

    def _poll(self):
        destroyed = False
        try:
            # Bound work per tick so a busy producer cannot starve Tk or frame display.
            for _ in range(32):
                try:
                    kind, data = self._events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(kind, data)
                except Exception as exc:
                    self.status.set(f"GUI result/display error: {exc}")
            try:
                self._frame_images["latest"] = self._frames.get_nowait()
            except queue.Empty:
                pass
            else:
                self._draw_frame("latest")
            # Process all queued results before exposing a finished worker as idle.
            if self._worker is not None and not self._worker.is_alive() and self._events.empty():
                self._worker = None
            if self._closing:
                if self._cleanup_done and self._worker is None:
                    root = self._hidden_root
                    destroyed = True
                    self.destroy()
                    if root is not None:
                        root.destroy()
                    return
                if self._worker is None and not self._cleaning:
                    resolution = getattr(self.hexapod, "commandResolutionThread", None)
                    if resolution is not None and resolution.is_alive():
                        self.status.set("Closing: waiting for hexapod command resolution before disconnect. No forced disconnect.")
                    else:
                        self._begin_cleanup()
            self._refresh_controls()
        except Exception as exc:
            self.status.set(f"GUI result/display error: {exc}")
        finally:
            if not destroyed:
                self.after(75, self._poll)

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self._cancel.set()
        self.status.set("Closing: waiting for worker completion and restoration before disconnecting owned devices.")
        self._refresh_controls()

    def _begin_cleanup(self):
        self._cleaning = True
        self.status.set("Closing: disconnecting owned devices; borrowed devices will remain connected.")

        def cleanup():
            errors = []
            if self._own_camera and self.camera_manager is not None:
                try:
                    self.camera_manager.disconnect()
                    if self.camera_manager.error:
                        errors.append(f"Camera: {self.camera_manager.error}")
                except Exception as exc:
                    errors.append(f"Camera: {exc}")
            if self._own_stage and self.hexapod is not None:
                api = getattr(self.hexapod, "ssh_API", None)
                if api is not None:
                    try:
                        api.disconnect()
                        api.ssh_obj.connected = False
                    except Exception as exc:
                        errors.append(f"Hexapod: {exc}")
            self._events.put(("cleanup", errors))

        self._worker = threading.Thread(target=cleanup, name="covariance-mapping-close", daemon=True)
        self._worker.start()


def launch_covariance_mapping_popup(parent=None, hexapod=None, camera_manager=None, workflow_lock=None):
    """Create a popup; without a parent it owns a hidden root and needs mainloop()."""
    root = None
    if parent is None:
        root = tk.Tk()
        root.withdraw()
        parent = root
    try:
        popup = CovarianceMappingGUI(parent, hexapod, camera_manager, workflow_lock)
    except Exception:
        if root is not None:
            root.destroy()
        raise
    popup._hidden_root = root
    return popup


if __name__ == "__main__":
    launch_covariance_mapping_popup().mainloop()
