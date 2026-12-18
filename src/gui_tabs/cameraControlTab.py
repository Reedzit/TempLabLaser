from src.workflowControl import manual_command, start_reserved_worker
import time
import tkinter as tk
import tkinter.filedialog
from tkinter import ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

from src.cameraManager import CameraManager
from src.laserDetector import detect_red_green_lasers


class CameraControlTab:
    MIN_MICRONS_PER_PIXEL = 0.023
    MAX_MICRONS_PER_PIXEL = 0.034

    def __init__(self, parent, instruments, main_gui):
        self.parent = parent
        self.instruments = instruments
        self.main_gui = main_gui
        self.camera_manager = CameraManager()
        self.stream_running = False
        self.autofocus_running = False
        self.autofocus_thread = None
        self.focus_laser_running = False
        self.focus_laser_thread = None
        self.last_detection = None
        self.detached_window = None
        self.detached_image_label = None
        self.detached_cursor_label = None
        self.last_status_update = 0.0
        self.last_diagnostics_update = 0.0
        self.aruco_dictionary = None
        self.aruco_detector = None
        self.aruco_detectors = []
        self.setup_aruco_detector()
        self.setup_ui()
        self.parent.after(33, self.update_live_view)

    def setup_ui(self):
        main_frame = tk.Frame(self.parent)
        main_frame.pack(fill=tk.BOTH, expand=1)

        canvas = tk.Canvas(main_frame)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=1)

        scrollbar = tk.Scrollbar(main_frame, orient=tk.VERTICAL, command=canvas.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.configure(yscrollcommand=scrollbar.set)

        inner_frame = tk.Frame(canvas)
        canvas.create_window((0, 0), window=inner_frame, anchor='nw')

        connection_frame = ttk.LabelFrame(inner_frame, text="Camera Connection")
        connection_frame.grid(row=0, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        capture_frame = ttk.LabelFrame(inner_frame, text="Capture Controls")
        capture_frame.grid(row=1, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        settings_frame = ttk.LabelFrame(inner_frame, text="Camera Settings")
        settings_frame.grid(row=2, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        image_frame = ttk.LabelFrame(inner_frame, text="Camera View")
        image_frame.grid(row=3, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        analysis_frame = ttk.LabelFrame(inner_frame, text="Laser Detection")
        analysis_frame.grid(row=4, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        autofocus_frame = ttk.LabelFrame(inner_frame, text="Autofocus")
        autofocus_frame.grid(row=5, column=0, columnspan=2, padx=10, pady=5, sticky='nsew')

        self.status_text = tk.StringVar(value=f"Camera Status: {self.camera_manager.status}")
        self.status_label = tk.Label(connection_frame, textvariable=self.status_text)
        self.status_label.grid(row=0, column=0, columnspan=4, padx=10, pady=5, sticky=tk.W)

        self.connect_button = tk.Button(connection_frame, text="Connect Camera", command=self.connect_camera)
        self.connect_button.grid(row=1, column=0, padx=10, pady=5)

        self.disconnect_button = tk.Button(connection_frame, text="Disconnect", command=self.disconnect_camera)
        self.disconnect_button.grid(row=1, column=1, padx=10, pady=5)

        self.load_test_button = tk.Button(connection_frame, text="Load Test Image", command=self.load_test_image)
        self.load_test_button.grid(row=1, column=2, padx=10, pady=5)

        self.capture_button = tk.Button(capture_frame, text="Capture Frame", command=self.capture_frame)
        self.capture_button.grid(row=0, column=0, padx=10, pady=5)

        self.start_stream_button = tk.Button(capture_frame, text="Start Live View", command=self.start_stream)
        self.start_stream_button.grid(row=0, column=1, padx=10, pady=5)

        self.unattached_feed = tk.BooleanVar(value=False)
        self.unattached_feed_check = tk.Checkbutton(
            capture_frame,
            text="Unattached feed",
            variable=self.unattached_feed,
        )
        self.unattached_feed_check.grid(row=0, column=2, padx=10, pady=5)

        self.stop_stream_button = tk.Button(capture_frame, text="Stop Live View", command=self.stop_stream, state="disabled")
        self.stop_stream_button.grid(row=0, column=3, padx=10, pady=5)

        self.save_image_button = tk.Button(capture_frame, text="Save Current Image", command=self.save_current_image)
        self.save_image_button.grid(row=0, column=4, padx=10, pady=5)

        self.aruco_enabled = tk.BooleanVar(value=False)
        aruco_state = "normal" if self.aruco_dictionary is not None else "disabled"
        self.aruco_check = tk.Checkbutton(
            capture_frame,
            text="Detect ArUco Original markers",
            variable=self.aruco_enabled,
            command=self.refresh_preview,
            state=aruco_state,
        )
        self.aruco_check.grid(row=1, column=0, columnspan=2, padx=10, pady=5, sticky=tk.W)

        if self.aruco_dictionary is None:
            tk.Label(
                capture_frame,
                text="ArUco detection requires opencv-contrib-python",
            ).grid(row=1, column=2, columnspan=3, padx=10, pady=5, sticky=tk.W)

        self.autofocus_range = tk.DoubleVar(value=0.5)
        self.autofocus_step = tk.DoubleVar(value=0.05)
        self.autofocus_settle = tk.DoubleVar(value=0.2)
        self.autofocus_status = tk.StringVar(value="Ready")

        self.exposure_time = tk.DoubleVar(value=100000.0)
        self.gain = tk.DoubleVar(value=0.0)
        self.gamma = tk.DoubleVar(value=1.0)
        self.target_capture_fps = tk.DoubleVar(value=self.camera_manager.target_capture_fps)

        tk.Label(settings_frame, text="Exposure Time (us, 12-100000)").grid(row=0, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(settings_frame, textvariable=self.exposure_time, width=12).grid(row=0, column=1, padx=5, pady=5)
        tk.Button(settings_frame, text="Apply Exposure", command=self.apply_exposure_time).grid(row=0, column=2, padx=10, pady=5)

        tk.Label(settings_frame, text="Gain (0-24)").grid(row=0, column=3, padx=5, pady=5, sticky=tk.E)
        tk.Entry(settings_frame, textvariable=self.gain, width=12).grid(row=0, column=4, padx=5, pady=5)
        tk.Button(settings_frame, text="Apply Gain", command=self.apply_gain).grid(row=0, column=5, padx=10, pady=5)

        tk.Label(settings_frame, text="Camera Gamma (0-4)").grid(row=1, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(settings_frame, textvariable=self.gamma, width=12).grid(row=1, column=1, padx=5, pady=5)
        tk.Button(settings_frame, text="Apply Gamma", command=self.apply_gamma).grid(row=1, column=2, padx=10, pady=5)

        tk.Label(settings_frame, text="Preview FPS").grid(row=1, column=3, padx=5, pady=5, sticky=tk.E)
        tk.Entry(settings_frame, textvariable=self.target_capture_fps, width=12).grid(row=1, column=4, padx=5, pady=5)
        tk.Button(settings_frame, text="Apply FPS", command=self.apply_target_capture_fps).grid(row=1, column=5, padx=10, pady=5)

        self.diagnostics_text = tk.StringVar(value=self.empty_diagnostics_text())
        tk.Label(settings_frame, textvariable=self.diagnostics_text, font=("Courier", 10), width=120, anchor=tk.W).grid(
            row=2, column=0, columnspan=6, padx=5, pady=5, sticky=tk.W
        )

        tk.Label(autofocus_frame, text="Z Range (+/- mm)").grid(row=0, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(autofocus_frame, textvariable=self.autofocus_range, width=8).grid(row=0, column=1, padx=5, pady=5)

        tk.Label(autofocus_frame, text="Step Size (mm)").grid(row=0, column=2, padx=5, pady=5, sticky=tk.E)
        tk.Entry(autofocus_frame, textvariable=self.autofocus_step, width=8).grid(row=0, column=3, padx=5, pady=5)

        tk.Label(autofocus_frame, text="Settle Time (s)").grid(row=0, column=4, padx=5, pady=5, sticky=tk.E)
        tk.Entry(autofocus_frame, textvariable=self.autofocus_settle, width=8).grid(row=0, column=5, padx=5, pady=5)

        self.autofocus_button = tk.Button(
            autofocus_frame, text="Autofocus", command=self.start_autofocus, state="disabled"
        )
        self.autofocus_button.grid(row=0, column=6, padx=10, pady=5)

        self.focus_laser_button = tk.Button(
            autofocus_frame, text="Focus Laser", command=self.start_focus_laser, state="disabled"
        )
        self.focus_laser_button.grid(row=0, column=7, padx=10, pady=5)

        tk.Label(autofocus_frame, textvariable=self.autofocus_status).grid(
            row=1, column=0, columnspan=8, padx=5, pady=5, sticky=tk.W
        )

        self.image_label = tk.Label(image_frame, text="No image loaded", bg="black", fg="white", bd=0)
        self.image_label.grid(row=0, column=0, padx=10, pady=10)
        self.cursor_position_text = tk.StringVar(value="Cursor: outside image")
        tk.Label(image_frame, textvariable=self.cursor_position_text, font=("Courier", 10)).grid(
            row=1, column=0, padx=10, pady=(0, 10), sticky=tk.W
        )
        self.bind_coordinate_tracking(self.image_label)

        self.s_min = tk.IntVar(value=50)
        self.v_min = tk.IntVar(value=50)
        self.contour_selection = tk.IntVar(value=0)

        tk.Label(analysis_frame, text="Saturation Min").grid(row=0, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(analysis_frame, textvariable=self.s_min, width=8).grid(row=0, column=1, padx=5, pady=5)

        tk.Label(analysis_frame, text="Value Min").grid(row=1, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(analysis_frame, textvariable=self.v_min, width=8).grid(row=1, column=1, padx=5, pady=5)

        tk.Label(analysis_frame, text="Contour Index").grid(row=2, column=0, padx=5, pady=5, sticky=tk.E)
        tk.Entry(analysis_frame, textvariable=self.contour_selection, width=8).grid(row=2, column=1, padx=5, pady=5)

        self.detect_lasers_button = tk.Button(analysis_frame, text="Detect Red/Green Lasers", command=self.detect_lasers)
        self.detect_lasers_button.grid(row=3, column=0, columnspan=2, padx=10, pady=10)

        self.results_text = tk.Text(analysis_frame, height=18, width=45, font=('Arial', 10))
        self.results_text.grid(row=4, column=0, columnspan=2, padx=10, pady=10)
        self.results_text.insert('1.0', "Load or capture an image, then run detection.\n")

        def _on_frame_configure(event):
            canvas.configure(scrollregion=canvas.bbox("all"))

        inner_frame.bind('<Configure>', _on_frame_configure)

        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        canvas.bind_all("<MouseWheel>", _on_mousewheel)

    @manual_command
    def connect_camera(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        connected = self.camera_manager.connect_camera()
        self.update_status()
        if connected:
            self.capture_frame()

    @manual_command
    def disconnect_camera(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        self.stop_stream()
        self.camera_manager.disconnect()
        self.update_status()

    @manual_command
    def load_test_image(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        image_path = tk.filedialog.askopenfilename(
            title="Select Test Image",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff"), ("All files", "*.*")]
        )
        if self.camera_manager.load_test_image(image_path):
            self.display_frame(self.camera_manager.get_latest_frame())
        self.update_status()

    def capture_frame(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        frame = self.camera_manager.capture_frame()
        if frame is not None:
            self.display_frame(frame)
        self.update_status()

    def refresh_preview(self):
        frame = self.camera_manager.get_latest_frame()
        if frame is not None:
            self.display_frame(frame)

    def start_stream(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        if self.stream_running:
            return
        if self.unattached_feed.get():
            self.open_detached_window()
        if not self.camera_manager.start_capture():
            self.update_status()
            self.close_detached_window()
            return
        self.stream_running = True
        self.start_stream_button['state'] = 'disabled'
        self.stop_stream_button['state'] = 'normal'

    def stop_stream(self):
        self.stream_running = False
        self.camera_manager.stop_capture()
        self.start_stream_button['state'] = 'normal'
        self.stop_stream_button['state'] = 'disabled'
        self.close_detached_window()

    def update_live_view(self):
        delay_ms = 250
        if self.stream_running:
            frame = self.camera_manager.get_latest_frame()
            if frame is not None:
                if self.detached_window is not None and self.detached_image_label is not None:
                    self.display_frame(frame, label=self.detached_image_label, max_size=self.detached_view_size())
                else:
                    self.display_frame(frame)
                self.camera_manager.mark_frame_displayed()
            self.update_status_throttled()
            delay_ms = 33
        self.update_diagnostics()
        self.parent.after(delay_ms, self.update_live_view)

    def open_detached_window(self):
        if self.detached_window is not None:
            self.detached_window.lift()
            return

        self.detached_window = tk.Toplevel(self.parent)
        self.detached_window.title("Camera Live Feed")
        self.detached_window.configure(bg="black")
        self.detached_cursor_label = tk.Label(
            self.detached_window,
            textvariable=self.cursor_position_text,
            bg="black",
            fg="white",
            font=("Courier", 10),
            anchor=tk.W,
        )
        self.detached_cursor_label.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=4)
        self.detached_image_label = tk.Label(
            self.detached_window,
            text="Waiting for camera frame...",
            bg="black",
            fg="white",
            bd=0,
        )
        self.detached_image_label.pack(fill=tk.BOTH, expand=True)
        self.bind_coordinate_tracking(self.detached_image_label)
        self.detached_window.protocol("WM_DELETE_WINDOW", self.stop_stream)

    def close_detached_window(self):
        if self.detached_window is not None:
            try:
                self.detached_window.destroy()
            except tk.TclError:
                pass
        self.detached_window = None
        self.detached_image_label = None
        self.detached_cursor_label = None

    def detached_view_size(self):
        screen_width = self.parent.winfo_screenwidth()
        screen_height = self.parent.winfo_screenheight()
        return min(1400, screen_width - 100), min(1000, screen_height - 140)

    def detect_lasers(self):
        frame = self.camera_manager.get_latest_frame()
        if frame is None:
            self.write_results("No image available. Capture a frame or load a test image first.\n")
            return

        try:
            result = detect_red_green_lasers(
                frame,
                contour_selection=int(self.contour_selection.get()),
                s_min=int(self.s_min.get()),
                v_min=int(self.v_min.get()),
            )
        except Exception as exc:
            self.write_results(f"Detection failed: {exc}\n")
            return

        self.last_detection = result
        if result.get("annotated_image") is not None:
            self.display_frame(result["annotated_image"])
        self.write_results(self.format_detection_results(result))

    def collect_measurement_vision(self):
        frame = self.camera_manager.get_latest_frame()
        if frame is None:
            return None

        result = detect_red_green_lasers(
            frame,
            contour_selection=int(self.contour_selection.get()),
            s_min=int(self.s_min.get()),
            v_min=int(self.v_min.get()),
        )
        distance_px = result.get("distance_px")
        if distance_px is not None:
            result["distance_microns"] = self.scale_bar_micron_range(distance_px)
        for color in ("red", "green"):
            detection = result.get(color)
            if not detection or not detection.get("found"):
                continue
            axes = detection["axes"]
            equivalent_diameter = float(np.sqrt(axes[0] * axes[1]))
            detection["axes_microns"] = tuple(self.scale_bar_micron_range(axis) for axis in axes)
            detection["equivalent_diameter_microns"] = self.scale_bar_micron_range(equivalent_diameter)
        self.last_detection = result
        return result

    def start_autofocus(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        if self.autofocus_running or self.focus_laser_running:
            return

        try:
            scan_range = float(self.autofocus_range.get())
            step_size = float(self.autofocus_step.get())
            settle_time = float(self.autofocus_settle.get())
        except (tk.TclError, ValueError):
            self.update_autofocus_status("Autofocus settings must be numeric.")
            return

        if scan_range <= 0 or step_size <= 0 or settle_time < 0:
            self.update_autofocus_status("Use positive range/step and non-negative settle time.")
            return

        hexapod = self.get_connected_hexapod()
        if hexapod is None:
            self.update_autofocus_status("Connect the hexapod before autofocusing.")
            return

        self.autofocus_running = True
        self.set_focus_buttons_enabled(False)
        self.update_autofocus_status("Autofocus running...")
        self.autofocus_thread = start_reserved_worker(
            self.instruments.workflow_lock, self.run_autofocus,
            (hexapod, scan_range, step_size, settle_time), daemon=True,
        )
        if self.autofocus_thread is None:
            self.finish_autofocus()
            self.update_autofocus_status("Instruments are in use by another workflow")


    def run_autofocus(self, hexapod, scan_range, step_size, settle_time):
        positions = self.build_autofocus_positions(scan_range, step_size)
        current_position = 0.0
        best_position = None
        best_score = None
        scores = []

        try:
            self.move_hexapod_z(hexapod, positions[0] - current_position)
            current_position = positions[0]

            for position in positions:
                move_amount = position - current_position
                if move_amount != 0:
                    self.move_hexapod_z(hexapod, move_amount)
                    current_position = position

                time.sleep(settle_time)
                frame = self.camera_manager.capture_frame()
                if frame is None:
                    raise RuntimeError("No image available during autofocus.")

                score = self.calculate_sharpness(frame)
                scores.append((position, score))
                if best_score is None or score > best_score:
                    best_position = position
                    best_score = score

                self.parent.after(
                    0,
                    self.update_autofocus_status,
                    f"Autofocus: z={position:.4f} mm, sharpness={score:.2f}",
                )

            if best_position is None:
                raise RuntimeError("Autofocus did not capture any frames.")

            self.move_hexapod_z(hexapod, best_position - current_position)
            best_frame = self.camera_manager.capture_frame()
            self.parent.after(0, self.display_frame, best_frame)
            self.parent.after(0, self.write_results, self.format_autofocus_results(scores, best_position, best_score))
            self.parent.after(
                0,
                self.update_autofocus_status,
                f"Autofocus complete: best z={best_position:.4f} mm, sharpness={best_score:.2f}",
            )
        except Exception as exc:
            self.parent.after(0, self.update_autofocus_status, f"Autofocus failed: {exc}")
        finally:
            self.parent.after(0, self.finish_autofocus)

    def start_focus_laser(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        if self.autofocus_running or self.focus_laser_running:
            return

        try:
            scan_range = float(self.autofocus_range.get())
            step_size = float(self.autofocus_step.get())
            settle_time = float(self.autofocus_settle.get())
        except (tk.TclError, ValueError):
            self.update_autofocus_status("Focus laser settings must be numeric.")
            return

        if scan_range <= 0 or step_size <= 0 or settle_time < 0:
            self.update_autofocus_status("Use positive range/step and non-negative settle time.")
            return

        hexapod = self.get_connected_hexapod()
        if hexapod is None:
            self.update_autofocus_status("Connect the hexapod before focusing the laser.")
            return

        self.focus_laser_running = True
        self.set_focus_buttons_enabled(False)
        self.update_autofocus_status("Focus laser scan running...")
        self.focus_laser_thread = start_reserved_worker(
            self.instruments.workflow_lock, self.run_focus_laser,
            (hexapod, scan_range, step_size, settle_time), daemon=True,
        )
        if self.focus_laser_thread is None:
            self.finish_focus_laser()
            self.update_autofocus_status("Instruments are in use by another workflow")


    def run_focus_laser(self, hexapod, scan_range, step_size, settle_time):
        positions = self.build_autofocus_positions(scan_range, step_size)
        current_position = 0.0
        best_position = None
        best_focus_score = None
        measurements = []

        try:
            self.move_hexapod_z(hexapod, positions[0] - current_position)
            current_position = positions[0]

            for position in positions:
                move_amount = position - current_position
                if move_amount != 0:
                    self.move_hexapod_z(hexapod, move_amount)
                    current_position = position

                time.sleep(settle_time)
                frame = self.camera_manager.capture_frame()
                if frame is None:
                    raise RuntimeError("No image available during laser focus scan.")

                measurement = self.calculate_laser_blob_metric(frame)
                measurement["position"] = position
                measurements.append(measurement)

                if measurement["found"]:
                    beam_size = measurement["beam_size_px"]
                    axis_difference = measurement["axis_difference_px"]
                    focus_score = measurement["focus_score"]
                    if best_focus_score is None or focus_score < best_focus_score:
                        best_position = position
                        best_focus_score = focus_score
                    self.parent.after(
                        0,
                        self.update_autofocus_status,
                        (
                            f"Focus laser: z={position:.4f} mm, beam={beam_size:.2f} px, "
                            f"axis diff={axis_difference:.2f} px, score={focus_score:.2f}"
                        ),
                    )
                    self.parent.after(0, self.display_frame, measurement["annotated_image"])
                else:
                    self.parent.after(
                        0,
                        self.update_autofocus_status,
                        f"Focus laser: z={position:.4f} mm, beam not detected",
                    )

            if best_position is None:
                raise RuntimeError("Laser beam was not detected at any scan position.")

            self.move_hexapod_z(hexapod, best_position - current_position)
            best_frame = self.camera_manager.capture_frame()
            best_measurement = self.calculate_laser_blob_metric(best_frame) if best_frame is not None else None

            if best_measurement and best_measurement["found"]:
                self.parent.after(0, self.display_frame, best_measurement["annotated_image"])
            elif best_frame is not None:
                self.parent.after(0, self.display_frame, best_frame)

            self.parent.after(0, self.write_results, self.format_focus_laser_results(measurements, best_position, best_focus_score))
            self.parent.after(
                0,
                self.update_autofocus_status,
                f"Focus laser complete: best z={best_position:.4f} mm, score={best_focus_score:.2f}",
            )
        except Exception as exc:
            self.parent.after(0, self.update_autofocus_status, f"Focus laser failed: {exc}")
        finally:
            self.parent.after(0, self.finish_focus_laser)

    def build_autofocus_positions(self, scan_range, step_size):
        positions = []
        position = -scan_range
        while position <= scan_range:
            positions.append(round(position, 6))
            position += step_size
        if not positions or positions[-1] < scan_range:
            positions.append(scan_range)
        return positions

    def calculate_sharpness(self, frame):
        if frame.ndim == 2:
            gray = frame
        else:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())

    def calculate_laser_blob_metric(self, frame):
        if frame is None:
            return {"found": False, "reason": "No frame", "annotated_image": None}

        if frame.ndim == 2:
            gray = frame
            annotated = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        else:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            annotated = frame.copy()

        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        max_intensity = int(np.max(blurred))
        if max_intensity <= 0:
            return {
                "found": False,
                "reason": "Frame has no signal",
                "annotated_image": annotated,
            }

        otsu_threshold, _ = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        threshold_value = int(max(otsu_threshold, max_intensity * 0.35))
        _, mask = cv2.threshold(blurred, threshold_value, 255, cv2.THRESH_BINARY)

        kernel = np.ones((3, 3), dtype=np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return {
                "found": False,
                "reason": "No blob found",
                "annotated_image": annotated,
            }

        contour = max(contours, key=cv2.contourArea)
        contour_area = float(cv2.contourArea(contour))
        if contour_area < 5.0:
            return {
                "found": False,
                "reason": "Blob too small",
                "annotated_image": annotated,
            }

        cv2.drawContours(annotated, [contour], -1, (255, 0, 0), 1)
        if len(contour) >= 5:
            ellipse = cv2.fitEllipse(contour)
            center, axes, _ = ellipse
            beam_size = float(np.sqrt(max(axes[0], 1e-6) * max(axes[1], 1e-6)))
            axis_difference = float(abs(axes[0] - axes[1]))
            cv2.ellipse(annotated, ellipse, (0, 255, 0), 2)
            cv2.circle(annotated, (int(center[0]), int(center[1])), 3, (0, 255, 255), -1)
        else:
            x, y, w, h = cv2.boundingRect(contour)
            center = (x + w / 2.0, y + h / 2.0)
            axes = (float(w), float(h))
            beam_size = float(np.sqrt(max(w, 1) * max(h, 1)))
            axis_difference = float(abs(w - h))
            cv2.rectangle(annotated, (x, y), (x + w, y + h), (0, 255, 0), 2)
            cv2.circle(annotated, (int(center[0]), int(center[1])), 3, (0, 255, 255), -1)

        focus_score = 0.5 * beam_size + 0.5 * axis_difference

        return {
            "found": True,
            "beam_size_px": beam_size,
            "axis_difference_px": axis_difference,
            "focus_score": focus_score,
            "center": center,
            "axes": axes,
            "contour_area_px": contour_area,
            "annotated_image": annotated,
        }

    def get_connected_hexapod(self):
        hexapod_tab = getattr(self.main_gui, "hexapodTabObject", None)
        hexapod = getattr(hexapod_tab, "hexapod", None)
        if hexapod is None or getattr(hexapod, "ssh_API", None) is None:
            return None
        return hexapod

    def update_hexapod_command_controls(self, ready):
        raster_tab = getattr(getattr(self, "main_gui", None), "rasteringTabObject", None)
        raster_running = bool(raster_tab and getattr(raster_tab, "scan_running", False))
        enabled = (
            ready
            and not raster_running
            and not self.autofocus_running
            and not self.focus_laser_running
            and not getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False)
        )
        self.set_focus_buttons_enabled(enabled)

    def move_hexapod_z(self, hexapod, z_distance):
        hexapod.translate(np.array([0.0, 0.0, float(z_distance)]))
        self.wait_for_hexapod(hexapod)

    def wait_for_hexapod(self, hexapod, timeout=30):
        start_time = time.time()
        while not getattr(hexapod, "ready_for_commands", False):
            if time.time() - start_time > timeout:
                raise TimeoutError("Hexapod movement timed out.")
            time.sleep(0.05)

    def finish_autofocus(self):
        self.autofocus_running = False
        if not self.focus_laser_running:
            hexapod = self.get_connected_hexapod()
            self.set_focus_buttons_enabled(
                hexapod is not None and getattr(hexapod, "ready_for_commands", False)
            )

    def finish_focus_laser(self):
        self.focus_laser_running = False
        if not self.autofocus_running:
            hexapod = self.get_connected_hexapod()
            self.set_focus_buttons_enabled(
                hexapod is not None and getattr(hexapod, "ready_for_commands", False)
            )

    def update_autofocus_status(self, text):
        self.autofocus_status.set(text)

    def set_focus_buttons_enabled(self, enabled):
        state = 'normal' if enabled else 'disabled'
        self.autofocus_button['state'] = state
        self.focus_laser_button['state'] = state

    def apply_exposure_time(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        value = self.get_ranged_setting(self.exposure_time, "Exposure time", 12, 100000)
        if value is None:
            return
        self.apply_camera_setting(self.camera_manager.set_exposure_time, value)

    def apply_gain(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        value = self.get_ranged_setting(self.gain, "Gain", 0, 24)
        if value is None:
            return
        self.apply_camera_setting(self.camera_manager.set_gain, value)

    def apply_gamma(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        value = self.get_ranged_setting(self.gamma, "Camera gamma", 0, 4)
        if value is None:
            return
        self.apply_camera_setting(self.camera_manager.set_gamma, value)

    @manual_command
    def apply_target_capture_fps(self):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        value = self.get_positive_setting(self.target_capture_fps, "Preview FPS")
        if value is None:
            return
        success, message = self.camera_manager.set_target_capture_fps(value)
        self.update_status(message)
        if not success:
            self.write_results(f"Camera setting error: {message}\n")

    @manual_command
    def apply_camera_setting(self, setter, value):
        if getattr(getattr(self, 'main_gui', None), 'covariance_mapping_active', False):
            return
        try:
            success, message = setter(value)
        except Exception as exc:
            success = False
            message = str(exc)

        self.update_status(message)
        if not success:
            self.write_results(f"Camera setting error: {message}\n")

    def get_positive_setting(self, variable, name):
        value = self.get_numeric_setting(variable, name)
        if value is None:
            return None
        if value <= 0:
            self.update_status(f"{name} must be greater than 0")
            return None
        return value

    def get_non_negative_setting(self, variable, name):
        value = self.get_numeric_setting(variable, name)
        if value is None:
            return None
        if value < 0:
            self.update_status(f"{name} cannot be negative")
            return None
        return value

    def get_ranged_setting(self, variable, name, minimum, maximum):
        value = self.get_numeric_setting(variable, name)
        if value is None:
            return None
        if value < minimum or value > maximum:
            self.update_status(f"{name} must be between {minimum} and {maximum}")
            return None
        return value

    def get_numeric_setting(self, variable, name):
        try:
            return float(variable.get())
        except (tk.TclError, ValueError):
            self.update_status(f"{name} must be numeric")
            return None

    def save_current_image(self):
        frame = self.camera_manager.get_latest_frame()
        if frame is None:
            self.update_status("No image to save")
            return

        file_path = tk.filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG files", "*.png"), ("JPEG files", "*.jpg"), ("All files", "*.*")],
            title="Save Current Image",
        )
        if file_path:
            cv2.imwrite(file_path, frame)
            self.update_status(f"Saved image: {file_path}")

    def setup_aruco_detector(self):
        if not hasattr(cv2, "aruco"):
            return

        dictionary_ids = (cv2.aruco.DICT_ARUCO_ORIGINAL,)
        self.aruco_detectors = []
        for dictionary_id in dictionary_ids:
            dictionary = cv2.aruco.getPredefinedDictionary(dictionary_id)
            if hasattr(cv2.aruco, "DetectorParameters"):
                parameters = cv2.aruco.DetectorParameters()
            else:
                parameters = cv2.aruco.DetectorParameters_create()
            if hasattr(cv2.aruco, "ArucoDetector"):
                detector = cv2.aruco.ArucoDetector(dictionary, parameters)
            else:
                detector = parameters
            self.aruco_detectors.append((dictionary, detector))

        self.aruco_dictionary, self.aruco_detector = self.aruco_detectors[0]

    def annotate_aruco_markers(self, frame):
        if self.aruco_dictionary is None:
            return frame

        corners = None
        marker_ids = None
        detection_scale = 1.0
        for candidate, detection_scale in self.build_aruco_detection_images(frame):
            corners, marker_ids = self.detect_aruco_markers(candidate)
            if marker_ids is not None:
                break

        if marker_ids is None:
            return frame

        if frame.ndim == 2:
            annotated = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        else:
            annotated = frame.copy()
        if detection_scale != 1.0:
            corners = [corner / detection_scale for corner in corners]
        cv2.aruco.drawDetectedMarkers(annotated, corners, marker_ids)
        return annotated

    def build_aruco_detection_images(self, frame):
        height, width = frame.shape[:2]
        detection_scale = min(1.0, 800.0 / max(height, width))
        if detection_scale < 1.0:
            detection_frame = cv2.resize(
                frame,
                None,
                fx=detection_scale,
                fy=detection_scale,
                interpolation=cv2.INTER_AREA,
            )
        else:
            detection_frame = frame

        if detection_frame.ndim == 2:
            gray = detection_frame
            signal = detection_frame
        else:
            gray = cv2.cvtColor(detection_frame, cv2.COLOR_BGR2GRAY)
            signal = detection_frame[:, :, 2]

        yield gray, detection_scale

        height, width = signal.shape
        smoothed = cv2.GaussianBlur(
            signal,
            (0, 0),
            sigmaX=max(0.75, 2.0 * detection_scale),
        )
        background = cv2.GaussianBlur(
            smoothed,
            (0, 0),
            sigmaX=max(3.0, 25.0 * detection_scale),
        )

        bandpassed = cv2.divide(smoothed, background, scale=255)
        yield bandpassed, detection_scale

        clahe = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(8, 8))
        enhanced = clahe.apply(bandpassed)
        yield enhanced, detection_scale

        block_size = min(41, min(height, width))
        if block_size % 2 == 0:
            block_size -= 1
        if block_size >= 3:
            binary = cv2.adaptiveThreshold(
                enhanced,
                255,
                cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                cv2.THRESH_BINARY,
                block_size,
                5,
            )
            binary = cv2.morphologyEx(
                binary,
                cv2.MORPH_CLOSE,
                np.ones((3, 3), dtype=np.uint8),
                iterations=1,
            )
            yield binary, detection_scale

    def detect_aruco_markers(self, image):
        detectors = getattr(self, "aruco_detectors", None)
        if not detectors:
            detectors = [(self.aruco_dictionary, self.aruco_detector)]

        detected_corners = []
        detected_ids = []
        for dictionary, detector in detectors:
            if hasattr(detector, "detectMarkers"):
                corners, marker_ids, _ = detector.detectMarkers(image)
            else:
                corners, marker_ids, _ = cv2.aruco.detectMarkers(
                    image,
                    dictionary,
                    parameters=detector,
                )
            if marker_ids is not None:
                detected_corners.extend(corners)
                detected_ids.extend(marker_ids.flatten())

        if not detected_ids:
            return [], None
        return detected_corners, np.asarray(detected_ids, dtype=np.int32).reshape(-1, 1)

    def display_frame(self, frame, label=None, max_size=(960, 700)):
        if frame is None:
            return
        if label is None:
            label = self.image_label

        preview_frame = self.render_viewport(frame, max_size, self.aruco_enabled.get())
        rgb_frame = cv2.cvtColor(preview_frame, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb_frame)
        photo = ImageTk.PhotoImage(image)
        label.configure(image=photo, text="")
        label.image = photo
        label.source_frame_size = (frame.shape[1], frame.shape[0])
        label.display_frame_size = (preview_frame.shape[1], preview_frame.shape[0])

    def viewport_image_writer(self):
        size = self.detached_view_size() if self.detached_window is not None else (960, 700)
        aruco = self.aruco_enabled.get()

        def save_image(path):
            frame = self.camera_manager.capture_rotation_frame()
            if not cv2.imwrite(path, self.render_viewport(frame, size, aruco)):
                raise OSError(f"Could not save rotation screenshot to {path}")

        return save_image

    def render_viewport(self, frame, max_size, aruco):
        if aruco:
            frame = self.annotate_aruco_markers(frame)
        preview_frame = self.resize_for_display(frame, max_size)
        if preview_frame.ndim == 2:
            preview_frame = cv2.cvtColor(preview_frame, cv2.COLOR_GRAY2BGR)
        return self.annotate_scale_bar(preview_frame, frame.shape[1])

    def annotate_scale_bar(self, frame, source_width):
        annotated = frame.copy()
        height, display_width = annotated.shape[:2]
        if display_width < 160 or height < 70:
            return annotated

        bar_length = min(200, int(display_width * 0.25))
        source_pixel_length = bar_length * source_width / display_width
        minimum, maximum = self.scale_bar_micron_range(source_pixel_length)
        left_text = f"min {minimum:.1f} um"
        right_text = f"max {maximum:.1f} um"
        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = 0.45
        thickness = 1
        margin = 20
        x_end = display_width - margin
        x_start = x_end - bar_length
        y = height - margin
        text_y = y - 9
        right_text_width = cv2.getTextSize(right_text, font, font_scale, thickness)[0][0]

        cv2.line(annotated, (x_start, y), (x_end, y), (0, 0, 0), 4)
        cv2.line(annotated, (x_start, y - 5), (x_start, y + 5), (0, 0, 0), 4)
        cv2.line(annotated, (x_end, y - 5), (x_end, y + 5), (0, 0, 0), 4)
        cv2.line(annotated, (x_start, y), (x_end, y), (255, 255, 255), 2)
        cv2.line(annotated, (x_start, y - 5), (x_start, y + 5), (255, 255, 255), 2)
        cv2.line(annotated, (x_end, y - 5), (x_end, y + 5), (255, 255, 255), 2)
        self.draw_scale_text(annotated, left_text, (x_start, text_y), font, font_scale, thickness)
        self.draw_scale_text(
            annotated,
            right_text,
            (x_end - right_text_width, text_y),
            font,
            font_scale,
            thickness,
        )
        return annotated

    @staticmethod
    def draw_scale_text(frame, text, position, font, font_scale, thickness):
        cv2.putText(frame, text, position, font, font_scale, (0, 0, 0), thickness + 2, cv2.LINE_AA)
        cv2.putText(frame, text, position, font, font_scale, (255, 255, 255), thickness, cv2.LINE_AA)

    @classmethod
    def scale_bar_micron_range(cls, pixel_length):
        return (
            pixel_length * cls.MIN_MICRONS_PER_PIXEL,
            pixel_length * cls.MAX_MICRONS_PER_PIXEL,
        )

    def bind_coordinate_tracking(self, label):
        label.bind("<Motion>", lambda event, image_label=label: self.update_cursor_position(event, image_label))
        label.bind("<Leave>", self.clear_cursor_position)

    def update_cursor_position(self, event, label):
        source_size = getattr(label, "source_frame_size", None)
        display_size = getattr(label, "display_frame_size", None)
        if source_size is None or display_size is None:
            self.clear_cursor_position()
            return

        coordinates = self.map_cursor_to_source(
            event.x,
            event.y,
            (label.winfo_width(), label.winfo_height()),
            display_size,
            source_size,
        )
        if coordinates is None:
            self.clear_cursor_position()
            return
        self.cursor_position_text.set(f"Cursor: x={coordinates[0]}, y={coordinates[1]} px")

    def clear_cursor_position(self, _event=None):
        self.cursor_position_text.set("Cursor: outside image")

    @staticmethod
    def map_cursor_to_source(cursor_x, cursor_y, widget_size, display_size, source_size):
        widget_width, widget_height = widget_size
        display_width, display_height = display_size
        source_width, source_height = source_size
        offset_x = max(0, (widget_width - display_width) // 2)
        offset_y = max(0, (widget_height - display_height) // 2)
        image_x = cursor_x - offset_x
        image_y = cursor_y - offset_y
        if image_x < 0 or image_y < 0 or image_x >= display_width or image_y >= display_height:
            return None

        return (
            min(source_width - 1, int(image_x * source_width / display_width)),
            min(source_height - 1, int(image_y * source_height / display_height)),
        )

    def resize_for_display(self, frame, max_size):
        max_width, max_height = max_size
        height, width = frame.shape[:2]
        scale = min(max_width / width, max_height / height, 1.0)
        if scale == 1.0:
            return frame
        new_size = (int(width * scale), int(height * scale))
        return cv2.resize(frame, new_size, interpolation=cv2.INTER_AREA)

    def update_status(self, override=None):
        if override is not None:
            self.status_text.set(f"Camera Status: {override}")
            return

        status = self.camera_manager.status
        if self.camera_manager.error:
            status = f"{status}: {self.camera_manager.error}"
        self.status_text.set(f"Camera Status: {status}")

    def update_status_throttled(self):
        now = time.perf_counter()
        if now - self.last_status_update >= 0.5:
            self.update_status()
            self.last_status_update = now

    def update_diagnostics(self):
        now = time.perf_counter()
        if now - self.last_diagnostics_update < 0.25:
            return
        self.last_diagnostics_update = now
        diagnostics = self.camera_manager.get_diagnostics()
        frame_age = diagnostics["frame_age_ms"]
        if frame_age is None:
            frame_age_text = "n/a"
        else:
            frame_age_text = f"{frame_age:6.0f} ms"
        self.diagnostics_text.set(
            f"Diagnostics: capture {diagnostics['capture_fps']:5.1f} FPS | "
            f"display {diagnostics['display_fps']:5.1f} FPS | "
            f"frame age {frame_age_text:>9} | "
            f"frame {diagnostics['dimensions']:<16} | "
            f"capture total {diagnostics['capture_timing_ms']['total']:6.1f} ms"
        )

    def empty_diagnostics_text(self):
        return (
            "Diagnostics: capture   0.0 FPS | display   0.0 FPS | "
            "frame age       n/a | frame No frame         | capture total    0.0 ms"
        )

    def write_results(self, text):
        self.results_text.delete('1.0', tk.END)
        self.results_text.insert('1.0', text)

    def format_detection_results(self, result):
        lines = ["Laser Detection Results", ""]
        lines.extend(self._format_single_laser("Red", result.get("red")))
        lines.append("")
        lines.extend(self._format_single_laser("Green", result.get("green")))
        lines.append("")

        distance_px = result.get("distance_px")
        if distance_px is None:
            lines.append("Distance: unavailable")
        else:
            lines.append(f"Distance: {distance_px:.2f} px")

        return "\n".join(lines) + "\n"

    def format_autofocus_results(self, scores, best_position, best_score):
        lines = ["Autofocus Results", "", "Sharpness uses variance of Laplacian.", ""]
        for position, score in scores:
            marker = "*" if position == best_position else " "
            lines.append(f"{marker} z={position:.4f} mm: {score:.2f}")
        lines.append("")
        lines.append(f"Best focus: z={best_position:.4f} mm")
        lines.append(f"Sharpness: {best_score:.2f}")
        return "\n".join(lines) + "\n"

    def format_focus_laser_results(self, measurements, best_position, best_focus_score):
        lines = [
            "Focus Laser Results",
            "",
            "Score = 0.5*beam size + 0.5*axis difference (smaller is better).",
            "",
        ]
        for measurement in measurements:
            position = measurement["position"]
            if measurement["found"]:
                marker = "*" if position == best_position else " "
                lines.append(
                    f"{marker} z={position:.4f} mm: "
                    f"beam={measurement['beam_size_px']:.2f} px, "
                    f"axis diff={measurement['axis_difference_px']:.2f} px, "
                    f"score={measurement['focus_score']:.2f}"
                )
            else:
                lines.append(f"  z={position:.4f} mm: no beam ({measurement.get('reason', 'unknown')})")
        lines.append("")
        lines.append(f"Best laser focus: z={best_position:.4f} mm")
        lines.append(f"Focus score: {best_focus_score:.2f}")
        return "\n".join(lines) + "\n"

    def _format_single_laser(self, name, data):
        if not data or not data.get("found"):
            message = data.get("message") if data else "No result"
            return [f"{name}: not found", f"Reason: {message}"]

        center = data["center"]
        axes = data["axes"]
        angle = data["angle"]
        return [
            f"{name}: found",
            f"Center: ({center[0]:.1f}, {center[1]:.1f}) px",
            f"Axes: ({axes[0]:.1f}, {axes[1]:.1f}) px",
            f"Angle: {angle:.1f} deg",
            f"Contours: {data.get('contour_count', 0)}",
        ]
