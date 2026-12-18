"""Gaussian acquisition, plane fitting and safe stage traversal for covariance maps."""

from dataclasses import dataclass
import math
import threading
import time

import cv2
import numpy as np
from scipy.optimize import least_squares


def move_and_wait(hexapod, command, cancel_event=None, allow_cancel=True, timeout=120.0):
    """Submit one motion command and wait until the controller is ready again."""
    started = time.monotonic()
    while not hexapod.ready_for_commands:
        if allow_cancel and cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Workflow cancelled")
        if time.monotonic() - started > timeout:
            raise TimeoutError("Timed out waiting for hexapod readiness")
        time.sleep(0.05)

    if allow_cancel and cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Workflow cancelled")
    result = command()
    if result != "Success.":
        raise RuntimeError(f"Hexapod move failed: {result}")

    started = time.monotonic()
    while not hexapod.ready_for_commands:
        if time.monotonic() - started > timeout:
            raise TimeoutError("Timed out waiting for hexapod movement")
        time.sleep(0.05)


@dataclass(frozen=True)
class ScanPoint:
    x: float
    y: float
    z: float
    profile: object | None
    score: float
    matched: bool
    boundary: bool
    evaluations: int
    message: str
    included: bool | None = None

    @property
    def use_for_fit(self):
        return self.matched if self.included is None else self.included


def fit_plane(points):
    valid = [point for point in points if point.use_for_fit and
             np.all(np.isfinite((point.x, point.y, point.z)))]
    if len(valid) < 3:
        return None
    xyz = np.array([(point.x, point.y, point.z) for point in valid])
    design = np.column_stack((xyz[:, :2], np.ones(len(xyz))))
    coefficients, _, rank, _ = np.linalg.lstsq(design, xyz[:, 2], rcond=None)
    if rank < 3:
        return None
    slope_x, slope_y, intercept = coefficients
    residuals = xyz[:, 2] - design @ coefficients
    # Focus-restoring stage Z is the negative of the inferred surface relief.
    normal = np.array([slope_x, slope_y, 1.0])
    normal /= np.linalg.norm(normal)
    return {
        "slope_x": float(slope_x), "slope_y": float(slope_y),
        "intercept": float(intercept), "normal": normal,
        "tilt_degrees": math.degrees(math.atan(math.hypot(slope_x, slope_y))),
        "residual_rms": float(np.sqrt(np.mean(residuals ** 2))),
        "residual_pv": float(np.ptp(residuals)), "height_pv": float(np.ptp(xyz[:, 2])),
        "residuals": residuals,
    }


@dataclass
class ScanResult:
    points: list
    settings: object
    origin: np.ndarray
    reference: object
    cancelled: bool
    restored: bool
    restoration_error: str | None
    elapsed_seconds: float

    def statistics(self):
        valid = [point for point in self.points if point.matched]
        included = [point for point in self.points if point.use_for_fit and np.isfinite(point.z)]
        return {
            "total": len(self.points), "matched": len(valid),
            "rejected": len(self.points) - len(valid),
            "boundary": sum(point.boundary for point in self.points),
            "included": len(included), "excluded": len(self.points) - len(included),
            "elapsed_seconds": self.elapsed_seconds, "plane": fit_plane(self.points),
            "score_mean": float(np.mean([point.score for point in included])) if included else math.nan,
        }


@dataclass(frozen=True)
class ScanOrigin:
    origin: np.ndarray
    reference_rotation: np.ndarray
    center: tuple
    frame_shape: tuple
    preview_frame: np.ndarray
    color: str
    metric: str
    settings_key: tuple

    def __post_init__(self):
        for name in ("origin", "reference_rotation", "preview_frame"):
            value = np.array(getattr(self, name), copy=True)
            value.setflags(write=False)
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class FocusMeasurement:
    value: float
    center: tuple
    sigma_x: float
    sigma_y: float
    angle: float
    fit_error: float
    valid: bool
    message: str
    annotated_frame: np.ndarray


def _measurement_region(intensity, settings, anchor):
    x, y = anchor
    half, drift = settings.roi_size // 2, settings.max_drift
    if x - half - drift < 0 or y - half - drift < 0 or x + half + drift > intensity.shape[1] or y + half + drift > intensity.shape[0]:
        raise ValueError("Padded measurement ROI does not fit the frame")
    if drift:
        smoothed = cv2.GaussianBlur(intensity, (0, 0), 1.5)
        window = smoothed[y - drift:y + drift + 1, x - drift:x + drift + 1]
        yy, xx = np.indices(window.shape)
        window = np.where((xx - drift) ** 2 + (yy - drift) ** 2 <= drift ** 2, window, -np.inf)
        iy, ix = np.unravel_index(np.argmax(window), window.shape)
        x, y = int(x + ix - drift), int(y + iy - drift)
    return intensity[y - half:y + half, x - half:x + half], (x, y)


def _saturation_fraction(patch):
    background = float(np.percentile(patch, 10))
    foreground = patch > background + .2 * (float(np.max(patch)) - background)
    return np.count_nonzero((patch >= 254) & foreground) / max(1, np.count_nonzero(foreground))


def measure_focus(frame, settings, color, metric, anchor, cancel_check=None, raw_saturated=False,
                  warnings_only=False):
    """Fit a Gaussian core; warning-only mode retains any finite positive covariance."""
    if metric != "beam_width" or color not in ("red", "green"):
        raise ValueError("Select beam_width and red/green")
    if frame.dtype != np.uint8 or frame.ndim not in (2, 3):
        raise ValueError("Expected an 8-bit camera frame")
    if frame.ndim == 3 and frame.shape[2] < 3:
        raise ValueError("Expected a BGR camera image")
    intensity = frame.astype(np.float32) if frame.ndim == 2 else frame[:, :, 1 if color == "green" else 2].astype(np.float32)
    annotated = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR) if frame.ndim == 2 else frame.copy()
    warnings = []
    x, y = anchor
    half, drift = settings.roi_size // 2, settings.max_drift
    patch, (x, y) = _measurement_region(intensity, settings, anchor)
    anchor_x, anchor_y = anchor
    cv2.rectangle(annotated, (anchor_x - half - drift, anchor_y - half - drift),
                  (anchor_x + half + drift - 1, anchor_y + half + drift - 1), (255, 255, 0), 1)

    def reject(message, fit_error=math.nan):
        cv2.putText(annotated, message, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, .45,
                    (0, 0, 255), 1, cv2.LINE_AA)
        return FocusMeasurement(math.nan, (x, y), math.nan, math.nan, math.nan,
                                fit_error, False, message, annotated)

    cv2.rectangle(annotated, (x - half, y - half), (x + half - 1, y + half - 1), (0, 255, 255), 1)
    if raw_saturated:
        if not warnings_only:
            return reject("One or more raw captures saturated")
        warnings.append("One or more raw captures saturated")
    background = float(np.percentile(patch, 10))
    signal = float(np.max(cv2.GaussianBlur(patch, (0, 0), 1)) - background)
    if signal < settings.min_signal:
        if not warnings_only:
            return reject("Insufficient local signal")
        warnings.append("Insufficient local signal")
    if _saturation_fraction(patch) > settings.max_saturation:
        if not warnings_only:
            return reject("Measurement ROI is saturated")
        warnings.append("Measurement ROI is saturated")

    size = settings.roi_size
    yy, xx = np.indices(patch.shape, dtype=np.float64)
    data = (patch.astype(np.float64) - background) / max(signal, 1e-6)
    weights = np.exp(-((xx - half) ** 2 + (yy - half) ** 2) / (2 * (size * .3) ** 2))
    positive = np.maximum(data, 0) * weights
    total = max(float(np.sum(positive)), 1e-9)
    sx = math.sqrt(float(np.sum(positive * (xx - half) ** 2)) / total)
    sy = math.sqrt(float(np.sum(positive * (yy - half) ** 2)) / total)

    def model(parameters):
        amplitude, cx, cy, sigma_x, sigma_y, angle, offset = parameters
        dx, dy = xx - cx, yy - cy
        first = dx * np.cos(angle) + dy * np.sin(angle)
        second = -dx * np.sin(angle) + dy * np.cos(angle)
        return offset + amplitude * np.exp(-.5 * ((first / sigma_x) ** 2 + (second / sigma_y) ** 2))

    def residual(parameters):
        if cancel_check:
            cancel_check()
        return ((model(parameters) - data) * np.sqrt(weights)).ravel()

    initial = [1, half, half, np.clip(sx, 1, size / 4), np.clip(sy, 1, size / 4), 0, 0]
    lower = [.05, size / 4, size / 4, .8, .8, -math.pi, -.5]
    upper = [3, 3 * size / 4, 3 * size / 4, size / 3, size / 3, math.pi, .5]
    try:
        result = least_squares(residual, initial, bounds=(lower, upper), loss="soft_l1",
                               f_scale=.05, max_nfev=80, x_scale="jac")
    except (ValueError, RuntimeError, np.linalg.LinAlgError):
        if not warnings_only:
            raise
        return reject("Gaussian fit has no usable numerical result")
    if not np.isfinite(result.x).all() or min(result.x[3:5]) <= 0:
        return reject("Gaussian covariance is not finite and positive")
    amplitude, cx, cy, sx, sy, angle, offset = result.x
    fitted = model(result.x)
    support = fitted - offset >= .05 * amplitude
    # Score beam support so extra background cannot make a poor fit look better.
    fit_error = float(np.sqrt(np.mean((fitted[support] - data[support]) ** 2)) / amplitude)
    center = (float(x - half + cx), float(y - half + cy))
    cv2.ellipse(annotated, (center, (float(4 * sx), float(4 * sy)), math.degrees(angle)), (255, 0, 255), 1)
    cv2.drawMarker(annotated, tuple(round(value) for value in center), (255, 255, 255), cv2.MARKER_CROSS, 9, 1)
    if not result.success:
        if not warnings_only:
            return reject("Gaussian image fit did not converge", fit_error)
        warnings.append("Gaussian image fit did not converge")
    if result.active_mask[3] or result.active_mask[4] or min(sx, sy) < 1.0:
        if not warnings_only:
            return reject("Gaussian width is unresolved or solver-bound", fit_error)
        warnings.append("Gaussian width is unresolved or solver-bound")
    if fit_error > settings.max_beam_error:
        if not warnings_only:
            return reject("Beam is poorly described by a Gaussian core", fit_error)
        warnings.append("Beam is poorly described by a Gaussian core")
    displacement = math.hypot(center[0] - anchor[0], center[1] - anchor[1])
    if displacement > settings.max_drift + .75 or (settings.max_drift > 0 and displacement >= settings.max_drift - .25):
        if not warnings_only:
            return reject("Beam center at/outside drift boundary", fit_error)
        warnings.append("Beam center at/outside drift boundary")
    extent_x = 2.5 * math.sqrt((sx * math.cos(angle)) ** 2 + (sy * math.sin(angle)) ** 2)
    extent_y = 2.5 * math.sqrt((sx * math.sin(angle)) ** 2 + (sy * math.cos(angle)) ** 2)
    if min(cx - extent_x, cy - extent_y, size - 1 - cx - extent_x, size - 1 - cy - extent_y) < 2:
        if not warnings_only:
            return reject("Gaussian core clipped by ROI", fit_error)
        warnings.append("Gaussian core clipped by ROI")
    return FocusMeasurement(float(sx * sy), center, float(sx), float(sy), math.degrees(angle),
                            fit_error, True, "; ".join(warnings) if warnings else "Independent Gaussian core width", annotated)


class MappingScanner:
    """Capture and traverse a map; subclasses implement only the point search."""

    def __init__(self, hexapod, camera_manager, settings, color="red", metric="beam_width",
                 cancel_event=None, progress_callback=None, frame_callback=None,
                 point_started_callback=None, diagnostics_callback=None, status_callback=None):
        settings.validate()
        if color not in ("red", "green") or metric != "beam_width":
            raise ValueError("Select beam_width and a red or green beam")
        self.hexapod = hexapod
        self.camera = camera_manager
        self.settings = settings
        self.color = color
        self.metric = metric
        self.cancel_event = cancel_event or threading.Event()
        self.progress_callback = progress_callback
        self.frame_callback = frame_callback
        self.point_started_callback = point_started_callback
        self.diagnostics_callback = diagnostics_callback
        self.status_callback = status_callback
        self.last_frame = None
        self.last_annotated_frame = None
        self.last_diagnostics = None
        self.reference = None
        self.origin = None
        self.reference_rotation = None
        self.points = []
        self._center = None
        self._raw_saturated = False

    def _check_cancelled(self):
        if self.cancel_event.is_set():
            raise InterruptedError("Mapping scan cancelled")

    def _pose(self):
        self.hexapod.getState()
        status = self.hexapod.status_dict or {}
        bits = status.get("s_hexa_bits", {})
        if not bits.get("Control on") or not bits.get("Home complete"):
            raise RuntimeError("Hexapod must be homed with control enabled")
        if bits.get("Error") or bits.get("Motion restricted"):
            raise RuntimeError("Hexapod reports a fault or restricted motion")
        pose = np.array([status[f"s_mtp_t{axis}"] for axis in "xyz"], dtype=float)
        if not np.all(np.isfinite(pose)):
            raise RuntimeError("Hexapod returned a nonfinite target pose")
        return pose

    def _rotation(self):
        rotation = np.array([self.hexapod.status_dict[f"s_mtp_r{axis}"] for axis in "xyz"], dtype=float)
        if not np.all(np.isfinite(rotation)):
            raise RuntimeError("Hexapod returned a nonfinite rotation")
        return rotation

    def _ready(self):
        started = time.monotonic()
        while not self.hexapod.ready_for_commands:
            self._check_cancelled()
            if time.monotonic() - started > 120:
                raise TimeoutError("Timed out waiting for hexapod readiness")
            time.sleep(0.05)

    def _check_camera(self):
        capture_thread = getattr(self.camera, "capture_thread", None)
        if getattr(self.camera, "capture_running", False) or (
                capture_thread is not None and capture_thread.is_alive()):
            raise RuntimeError("Stop camera live capture before mapping")
        if self.camera.camera is None:
            raise RuntimeError("A connected camera is required (static test images are not valid)")

    def _channel(self, frame):
        if frame.dtype != np.uint8 or frame.ndim not in (2, 3):
            raise ValueError("Mapping requires 8-bit camera images")
        if frame.ndim == 2:
            return frame.astype(np.float32)
        if frame.shape[2] < 3:
            raise ValueError("Expected a BGR camera image")
        return frame[:, :, 1 if self.color == "green" else 2].astype(np.float32)

    def _annotate(self, frame):
        annotated = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR) if frame.ndim == 2 else frame.copy()
        if self._center is not None:
            x, y = self._center
            half = self.settings.roi_size // 2
            pad = self.settings.max_drift
            cv2.rectangle(annotated, (x - half - pad, y - half - pad),
                          (x + half + pad - 1, y + half + pad - 1), (255, 255, 0), 1)
            cv2.rectangle(annotated, (x - half, y - half),
                          (x + half - 1, y + half - 1), (0, 255, 255), 1)
        return annotated

    def _read_average(self):
        self._check_camera()
        self._raw_saturated = False
        # Discard buffered frames, including a possible exposure pending at motion.
        for _ in range(2):
            self._check_cancelled()
            if self.camera.capture_frame() is None:
                raise RuntimeError("Camera acquisition failed")
        total = None
        for _ in range(self.settings.samples):
            self._check_cancelled()
            frame = self.camera.capture_frame()
            if frame is None:
                raise RuntimeError("Camera acquisition failed")
            self._check_cancelled()
            intensity = self._channel(frame)
            if total is not None and frame.shape != total.shape:
                raise RuntimeError("Camera dimensions changed during acquisition")
            if self._center is not None:
                patch, _ = _measurement_region(intensity, self.settings, self._center)
                self._raw_saturated |= _saturation_fraction(patch) > self.settings.max_saturation
            total = frame.astype(np.float32) if total is None else total + frame
            self.last_frame = frame.copy()
            self.last_annotated_frame = self._annotate(frame)
            if self.frame_callback:
                self.frame_callback(self.last_annotated_frame)
        return np.rint(total / self.settings.samples).astype(np.uint8)

    def _translate(self, target, restoring):
        current = self._pose()
        delta = np.asarray(target, dtype=float) - current
        if np.max(np.abs(delta)) > 1e-9:
            move_and_wait(self.hexapod, lambda: self.hexapod.translate(delta),
                          cancel_event=self.cancel_event, allow_cancel=not restoring)
        actual = self._pose()
        if not np.allclose(actual, target, atol=0.0005, rtol=0):
            raise RuntimeError("Hexapod target pose does not match the requested position")
        if restoring:
            time.sleep(self.settings.settle_time)
        elif self.cancel_event.wait(self.settings.settle_time):
            self._check_cancelled()

    def _move(self, target, restoring=False):
        target = np.asarray(target, dtype=float)
        current = self._pose()
        if np.max(np.abs(target[:2] - current[:2])) > 1e-9 and abs(current[2] - self.origin[2]) > 1e-9:
            # Return Z at this XY before any lateral transit, including recovery.
            self._translate(np.array([current[0], current[1], self.origin[2]]), restoring)
        if np.max(np.abs(target[:2] - current[:2])) > 1e-9 and abs(target[2] - self.origin[2]) > 1e-9:
            self._translate(np.array([target[0], target[1], self.origin[2]]), restoring)
        self._translate(target, restoring)

    def capture_reference(self):
        """Capture the origin and padded ROI without moving the stage."""
        self._check_camera()
        self._ready()
        self.origin = self._pose()
        self.reference_rotation = self._rotation()
        self.reference = None
        self._center = None
        frame = self._read_average()
        if self.settings.roi_x >= 0:
            self._center = (self.settings.roi_x, self.settings.roi_y)
        else:
            _, _, _, self._center = cv2.minMaxLoc(cv2.GaussianBlur(self._channel(frame), (0, 0), 2))
        x, y = self._center
        half = self.settings.roi_size // 2 + self.settings.max_drift
        if x < half or y < half or x + half > frame.shape[1] or y + half > frame.shape[0]:
            raise ValueError("Padded ROI does not fit the camera frame; reduce ROI/drift or set center explicitly")
        self._check_cancelled()
        self.last_annotated_frame = self._annotate(frame)
        self.reference = ScanOrigin(self.origin, self.reference_rotation, self._center, frame.shape,
                                    self.last_annotated_frame, self.color, self.metric,
                                    self.settings.origin_key(self.color, self.metric))
        if self.frame_callback:
            self.frame_callback(self.last_annotated_frame)
        return self.reference

    def _search_point(self, x, y):
        raise NotImplementedError("A mapping algorithm must implement the point search")

    def run(self, reference=None, origin=None, reference_rotation=None):
        reference = reference if reference is not None else self.reference
        if reference is None:
            raise ValueError("Capture a reference before scanning")
        self.settings.validate()
        if reference.settings_key != self.settings.origin_key(self.color, self.metric):
            raise ValueError("ROI/acquisition mode changed; capture a new reference")
        for pose in (reference.origin, reference.reference_rotation):
            if pose.shape != (3,) or not np.all(np.isfinite(pose)):
                raise ValueError("Invalid scan origin pose")
        if (len(reference.frame_shape) not in (2, 3) or reference.preview_frame.ndim != 3
                or reference.preview_frame.shape[:2] != reference.frame_shape[:2]
                or reference.preview_frame.shape[2] < 3):
            raise ValueError("Reference camera dimensions are invalid")
        if len(reference.center) != 2 or not all(isinstance(value, (int, np.integer)) for value in reference.center):
            raise ValueError("Reference ROI center must be two integer pixel coordinates")
        x, y = reference.center
        half = self.settings.roi_size // 2 + self.settings.max_drift
        if x < half or y < half or x + half > reference.frame_shape[1] or y + half > reference.frame_shape[0]:
            raise ValueError("Origin ROI does not fit the camera frame")
        self._center = reference.center
        self._check_camera()
        self._ready()
        self.reference = reference
        self.origin = np.array(reference.origin if origin is None else origin, dtype=float, copy=True)
        self.reference_rotation = np.array(reference.reference_rotation if reference_rotation is None else reference_rotation,
                                           dtype=float, copy=True)
        if not np.allclose(self._pose(), self.origin, atol=0.0005, rtol=0):
            raise RuntimeError("Stage moved since reference capture; capture a new reference")
        if not np.allclose(self._rotation(), self.reference_rotation, atol=0.0005, rtol=0):
            raise RuntimeError("Stage rotated since reference capture; capture a new reference")
        self.points = []
        started = time.monotonic()
        restored = False
        restoration_error = None
        cancelled = False
        workflow_error = None
        try:
            xs = np.linspace(self.settings.x_min, self.settings.x_max, self.settings.x_points)
            ys = np.linspace(self.settings.y_min, self.settings.y_max, self.settings.y_points)
            for row, y in enumerate(ys):
                for x in (xs if row % 2 == 0 else xs[::-1]):
                    self._check_cancelled()
                    self._move(self.origin + [x, y, 0])
                    if self.point_started_callback is not None:
                        self.point_started_callback(float(x), float(y), len(self.points) + 1, len(xs) * len(ys))
                    point = self._search_point(float(x), float(y))
                    self.points.append(point)
                    if self.progress_callback:
                        self.progress_callback(point, len(self.points), len(xs) * len(ys))
        except InterruptedError:
            cancelled = True
        except Exception as exc:
            workflow_error = exc
        finally:
            try:
                # Never stack recovery commands on top of unresolved motion.
                if not self.hexapod.ready_for_commands:
                    raise RuntimeError("Motion is unresolved; automatic return was not attempted")
                self._move(self.origin, restoring=True)
                restored = True
            except Exception as exc:
                restoration_error = str(exc)
        if workflow_error is not None:
            outcome = (f"reference restoration FAILED: {restoration_error}"
                       if restoration_error else "reference pose restored")
            raise RuntimeError(f"{workflow_error}; {outcome}") from workflow_error
        return ScanResult(list(self.points), self.settings, self.origin.copy(), self.reference,
                          cancelled, restored, restoration_error, time.monotonic() - started)
