"""Permissive, orientation-independent Gaussian covariance matching."""

from dataclasses import dataclass, replace
import math

import numpy as np

from src.mappingSupport import MappingScanner, ScanPoint, fit_plane, measure_focus


@dataclass(frozen=True)
class CovarianceSettings:
    x_min: float = -1.0
    x_max: float = 1.0
    y_min: float = -1.0
    y_max: float = 1.0
    x_points: int = 3
    y_points: int = 3
    z_range: float = 0.15
    z_min: float = -0.5
    z_max: float = 0.5
    coarse_points: int = 7
    max_iterations: int = 12
    z_tolerance: float = 0.002
    settle_time: float = 0.2
    samples: int = 3
    roi_size: int = 64
    max_drift: int = 30
    roi_x: int = -1
    roi_y: int = -1
    min_signal: float = 5.0
    max_saturation: float = 0.05
    max_beam_error: float = 0.12
    match_tolerance: float = 0.10
    error_limit: float = 0.50
    tie_tolerance: float = 0.01

    def validate(self):
        if not all(math.isfinite(value) for value in vars(self).values()):
            raise ValueError("All covariance settings must be finite")
        for name, lower, upper in (
            ("x_points", 1, 50), ("y_points", 1, 50), ("coarse_points", 3, 51),
            ("max_iterations", 1, 50), ("samples", 1, 25), ("roi_size", 16, 256),
            ("max_drift", 0, 100), ("roi_x", -1, 100000), ("roi_y", -1, 100000),
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or not lower <= value <= upper:
                raise ValueError(f"{name} must be an integer in [{lower}, {upper}]")
        for axis in ("x", "y"):
            lower, upper, count = (getattr(self, axis + suffix) for suffix in ("_min", "_max", "_points"))
            if (count == 1 and lower != upper) or (count > 1 and lower >= upper):
                raise ValueError("One XY point needs equal bounds; a grid needs positive extent")
        if self.coarse_points % 2 != 1 or self.roi_size % 2:
            raise ValueError("Coarse point count must be odd and ROI size even")
        if (self.roi_x == -1) != (self.roi_y == -1):
            raise ValueError("Use two ROI coordinates or -1/-1 for automatic centering")
        if not 0 < self.z_tolerance < self.z_range:
            raise ValueError("Z stop tolerance must be positive and smaller than the local half range")
        if not self.z_min <= 0 <= self.z_max or self.z_min >= self.z_max:
            raise ValueError("Hard Z travel limits must bracket the captured origin Z")
        if self.settle_time < 0 or self.min_signal <= 0:
            raise ValueError("Settling must be nonnegative and minimum signal positive")
        if not 0 < self.max_saturation < 1 or not 0 < self.max_beam_error < 1:
            raise ValueError("Gaussian warning thresholds must be between 0 and 1")
        if not 0 <= self.match_tolerance <= self.error_limit or self.error_limit <= 0:
            raise ValueError("Covariance warning tolerance must not exceed the positive error limit")
        if not 0 <= self.tie_tolerance <= self.error_limit:
            raise ValueError("Equivalent-match tolerance must be between zero and the error limit")

    def origin_key(self, color, metric=None):
        return (color, "covariance", self.roi_size, self.max_drift, self.roi_x, self.roi_y,
                self.samples, self.settle_time, self.min_signal, self.max_saturation, self.max_beam_error)


@dataclass(frozen=True)
class GaussianReference:
    origin: np.ndarray
    reference_rotation: np.ndarray
    center: tuple
    frame_shape: tuple
    preview_frame: np.ndarray
    color: str
    metric: str
    settings_key: tuple
    covariance: np.ndarray
    eigenvalues: np.ndarray
    warning: str

    def __post_init__(self):
        for name in ("origin", "reference_rotation", "preview_frame", "covariance", "eigenvalues"):
            value = np.array(getattr(self, name), copy=True)
            value.setflags(write=False)
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class CovarianceDiagnostics:
    x: float
    y: float
    positions: np.ndarray
    errors: np.ndarray
    eigenvalues: np.ndarray
    fit_errors: np.ndarray
    selected_z: float
    selected_eigenvalues: np.ndarray
    reference_eigenvalues: np.ndarray
    predicted_z: float
    prediction_source: str
    lower: float
    upper: float
    accepted: bool
    warning: str
    message: str
    covariances: np.ndarray | None = None
    selected_covariance: np.ndarray | None = None
    sample_warnings: tuple = ()
    start_z: float | None = None


def gaussian_covariance(measurement):
    if not measurement.valid or not np.all(np.isfinite((measurement.sigma_x, measurement.sigma_y, measurement.angle))):
        raise ValueError("No usable numerical Gaussian covariance")
    if min(measurement.sigma_x, measurement.sigma_y) <= 0:
        raise ValueError("Gaussian covariance must be positive")
    angle = math.radians(measurement.angle)
    rotation = np.array([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]])
    covariance = rotation @ np.diag([measurement.sigma_x ** 2, measurement.sigma_y ** 2]) @ rotation.T
    return covariance, np.linalg.eigvalsh(covariance)


def covariance_error(eigenvalues, reference_eigenvalues):
    """Worst relative variance error, independent of ellipse orientation."""
    eigenvalues, reference_eigenvalues = np.sort(eigenvalues), np.sort(reference_eigenvalues)
    if eigenvalues.shape != (2,) or reference_eigenvalues.shape != (2,) or not np.all(
            np.isfinite(np.r_[eigenvalues, reference_eigenvalues])) or min(*eigenvalues, *reference_eigenvalues) <= 0:
        raise ValueError("Covariance eigenvalues must be finite, positive pairs")
    return float(np.max(np.abs(eigenvalues / reference_eigenvalues - 1)))


class CovarianceMapper(MappingScanner):
    def __init__(self, hexapod, camera_manager, settings, color="red", metric="beam_width",
                 cancel_event=None, progress_callback=None, frame_callback=None, point_started_callback=None,
                 diagnostics_callback=None, status_callback=None, prediction_points_callback=None):
        super().__init__(hexapod, camera_manager, settings, color, "beam_width", cancel_event,
                         progress_callback, frame_callback, point_started_callback, diagnostics_callback, status_callback)
        self.prediction_points_callback = prediction_points_callback

    def capture_reference(self):
        anchor = super().capture_reference()
        self.reference = None
        frame = self._read_average()
        if frame.shape != anchor.frame_shape:
            raise RuntimeError("Camera dimensions changed during Gaussian reference capture")
        measurement = measure_focus(frame, self.settings, self.color, "beam_width", self._center,
                                    self._check_cancelled, raw_saturated=self._raw_saturated, warnings_only=True)
        covariance, eigenvalues = gaussian_covariance(measurement)
        self._check_cancelled()
        warning = "" if measurement.message == "Independent Gaussian core width" else measurement.message
        self.last_annotated_frame = measurement.annotated_frame
        self.reference = GaussianReference(anchor.origin, anchor.reference_rotation, anchor.center,
                                           anchor.frame_shape, measurement.annotated_frame, self.color, "covariance",
                                           self.settings.origin_key(self.color), covariance, eigenvalues, warning)
        if self.frame_callback:
            self.frame_callback(self.last_annotated_frame)
        return self.reference

    def run(self, reference=None, origin=None, reference_rotation=None):
        reference = reference if reference is not None else self.reference
        if reference is None:
            raise ValueError("Capture a Gaussian reference before scanning")
        for supplied, captured in ((origin, reference.origin), (reference_rotation, reference.reference_rotation)):
            if supplied is not None and (np.asarray(supplied).shape != (3,) or not np.allclose(
                    supplied, captured, atol=1e-9, rtol=0)):
                raise ValueError("Origin/rotation overrides must match the captured Gaussian reference pose")
        if reference.covariance.shape != (2, 2) or not np.all(np.isfinite(reference.covariance)):
            raise ValueError("Reference covariance is invalid")
        if not np.allclose(reference.covariance, reference.covariance.T, atol=1e-9, rtol=0):
            raise ValueError("Reference covariance must be symmetric")
        actual = np.linalg.eigvalsh(reference.covariance)
        covariance_error(actual, reference.eigenvalues)
        if not np.allclose(actual, reference.eigenvalues, rtol=1e-6, atol=1e-10):
            raise ValueError("Reference covariance and eigenvalues disagree")
        return super().run(reference, reference.origin, reference.reference_rotation)

    def _move(self, target, restoring=False):
        anchor = self.reference.origin if isinstance(self.reference, GaussianReference) else self.origin
        offset = float(np.asarray(target)[2] - anchor[2])
        if not self.settings.z_min - 1e-9 <= offset <= self.settings.z_max + 1e-9:
            raise ValueError("Requested Z is outside the hard travel envelope")
        super()._move(target, restoring)

    def _prediction(self, x, y):
        overrides = {}
        if self.prediction_points_callback:
            overrides = {(point.x, point.y): point.use_for_fit for point in self.prediction_points_callback()}
        points = [replace(point, included=overrides.get((point.x, point.y), point.use_for_fit))
                  for point in self.points]
        points = [point for point in points if point.use_for_fit and np.all(np.isfinite((point.x, point.y, point.z)))]
        plane = fit_plane(points)
        if plane is not None:
            return float(plane["intercept"] + plane["slope_x"] * x + plane["slope_y"] * y), "plane"
        if points:
            index = min(range(len(points)), key=lambda i: ((points[i].x - x) ** 2 + (points[i].y - y) ** 2, -i))
            return float(points[index].z), "neighbor"
        return 0.0, "origin"

    def _search_point(self, x, y):
        settings = self.settings
        predicted, source = self._prediction(x, y)
        lower, upper = max(settings.z_min, predicted - settings.z_range), min(settings.z_max, predicted + settings.z_range)
        start = float(np.clip(predicted, lower, upper)) if lower <= upper else predicted
        records = []
        cache = {}
        selected = None
        warnings = []
        numerical_slack = 64 * np.finfo(float).eps * max(1.0, settings.error_limit)
        rejection_limit = settings.error_limit + numerical_slack
        if self.reference.warning:
            warnings.append("Reference: " + self.reference.warning)
        if start != predicted:
            warnings.append(f"Predicted Z {predicted:.5f} clipped to allowed interval")

        def evaluate(z):
            z = float(z)
            key = round(z, 12)
            if key in cache:
                return cache[key]
            self._check_cancelled()
            if not lower - 1e-9 <= z <= upper + 1e-9:
                raise RuntimeError("Search attempted to leave its bounded interval")
            self._move(self.origin + [x, y, z])
            frame = self._read_average()
            if frame.shape != self.reference.frame_shape:
                raise RuntimeError("Camera dimensions changed since Gaussian reference capture")
            measurement = measure_focus(frame, settings, self.color, "beam_width", self._center,
                                        self._check_cancelled, raw_saturated=self._raw_saturated, warnings_only=True)
            covariance, eigenvalues, error = np.full((2, 2), np.nan), np.full(2, np.nan), math.inf
            try:
                covariance, eigenvalues = gaussian_covariance(measurement)
                error = covariance_error(eigenvalues, self.reference.eigenvalues)
            except ValueError:
                pass
            warning = "" if measurement.message == "Independent Gaussian core width" else measurement.message
            record = (z, error, eigenvalues, covariance, measurement.fit_error, warning)
            records.append(record)
            cache[key] = record
            self.last_annotated_frame = measurement.annotated_frame
            if self.frame_callback:
                self.frame_callback(self.last_annotated_frame)
            if self.status_callback:
                self.status_callback(f"Covariance X={x:.4f}, Y={y:.4f}; Z={z:.5f} mm; error={error:.4f}; {source} bounds")
            return record

        if lower <= upper:
            initial = np.unique(np.r_[np.linspace(lower, upper, settings.coarse_points), start])
            for z in sorted(initial, key=lambda value: abs(value - start)):
                evaluate(z)
            coarse = sorted(records, key=lambda record: record[0])
            minima = []
            for i, record in enumerate(coarse):
                if not np.isfinite(record[1]):
                    continue
                left_error = coarse[i - 1][1] if i else math.inf
                right_error = coarse[i + 1][1] if i < len(coarse) - 1 else math.inf
                if record[1] <= left_error and record[1] <= right_error and (
                        record[1] < left_error or record[1] < right_error):
                    minima.append(i)
            finite_coarse = [i for i, record in enumerate(coarse) if np.isfinite(record[1])]
            if finite_coarse and np.ptp([coarse[i][1] for i in finite_coarse]) <= 1e-9:
                minima = [min(finite_coarse, key=lambda i: abs(coarse[i][0] - start))]
            if not minima and any(np.isfinite(record[1]) for record in coarse):
                minima = [min(range(len(coarse)), key=lambda i: (coarse[i][1], abs(coarse[i][0] - start)))]
            candidates = []
            for index in sorted(minima, key=lambda i: abs(coarse[i][0] - start)):
                a, b = coarse[max(0, index - 1)][0], coarse[min(len(coarse) - 1, index + 1)][0]
                basin_lower, basin_upper = a, b
                ratio = (math.sqrt(5) - 1) / 2
                c, d = b - ratio * (b - a), a + ratio * (b - a)
                fc, fd = evaluate(c)[1], evaluate(d)[1]
                for _ in range(settings.max_iterations):
                    if b - a <= settings.z_tolerance:
                        break
                    if fc <= fd:
                        b, d, fd = d, c, fc
                        c = b - ratio * (b - a)
                        fc = evaluate(c)[1]
                    else:
                        a, c, fc = c, d, fd
                        d = a + ratio * (b - a)
                        fd = evaluate(d)[1]
                if b - a > settings.z_tolerance:
                    warnings.append("Refinement iteration limit reached")
                basin = [record for record in records if basin_lower <= record[0] <= basin_upper and np.isfinite(record[1])]
                if basin:
                    minimum = min(record[1] for record in basin)
                    equivalent = [record for record in basin if record[1] <= minimum + 1e-9]
                    candidates.append(min(equivalent, key=lambda record: abs(record[0] - start)))
            if candidates:
                acceptable = [record for record in candidates if record[1] <= rejection_limit]
                if acceptable:
                    minimum = min(record[1] for record in acceptable)
                    equivalent = [record for record in acceptable if record[1] <= minimum + settings.tie_tolerance]
                    selected = min(equivalent, key=lambda record: (abs(record[0] - start), record[1]))
                    if any(abs(record[0] - selected[0]) > 2 * settings.z_tolerance for record in equivalent):
                        warnings.append("Multiple comparable matches; selected nearest starting Z")
                else:
                    selected = min(records, key=lambda record: (record[1], abs(record[0] - start)))
            elif records and any(np.isfinite(record[1]) for record in records):
                selected = min(records, key=lambda record: (record[1], abs(record[0] - start)))
        else:
            warnings.append("Predicted interval has no usable overlap with hard Z limits")

        accepted = False
        boundary = False
        if selected is not None:
            z, error, eigenvalues, covariance, _, selected_warning = selected
            accepted = error <= rejection_limit
            boundary = min(abs(z - lower), abs(z - upper)) <= settings.z_tolerance
            if selected_warning:
                warnings.append(selected_warning)
            if boundary:
                warnings.append("Closest covariance candidate is at a search boundary")
            if error > settings.match_tolerance + numerical_slack:
                warnings.append("Covariance error exceeds warning tolerance")
            finite_errors = [record[1] for record in records if np.isfinite(record[1])]
            if finite_errors and np.ptp(finite_errors) <= 1e-6:
                warnings.append("Covariance response is flat; Z is weakly identified")
            message = ("Covariance candidate retained" if accepted else
                       "Covariance error exceeds rejection limit; closest candidate retained")
        else:
            z, error, eigenvalues, covariance = math.nan, math.inf, np.full(2, np.nan), np.full((2, 2), np.nan)
            message = "No finite positive Gaussian covariance in the allowed interval"
        warning = "; ".join(dict.fromkeys(warnings))
        if warning:
            message += "; " + warning
        ordered = sorted(records, key=lambda record: record[0])
        diagnostics = CovarianceDiagnostics(
            x, y, np.array([record[0] for record in ordered]), np.array([record[1] for record in ordered]),
            np.array([record[2] for record in ordered]).reshape(-1, 2),
            np.array([record[4] for record in ordered]), z, eigenvalues.copy(), self.reference.eigenvalues.copy(),
            predicted, source, lower, upper, accepted, warning, message,
            np.array([record[3] for record in ordered]).reshape(-1, 2, 2), covariance.copy(),
            tuple(record[5] for record in ordered), start)
        self.last_diagnostics = diagnostics
        if self.diagnostics_callback:
            self.diagnostics_callback(diagnostics)
        return ScanPoint(x, y, z, None, error, accepted and not warning, boundary, len(records), message,
                         included=bool(accepted))
