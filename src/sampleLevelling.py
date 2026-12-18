"""Sample-plane levelling with an optional calibrated laser pivot.

Controller-pivot rotation may shift the sample position and optical focus.
Laser-pivot compensation uses the existing calibrated face-plane model.
Callers must serialize access to the stage and recapture after levelling.
"""

import numpy as np

from src.hexapod.laserGeometry import rotation_matrix, rotation_compensation_for_face_spot
from src.mappingSupport import fit_plane, move_and_wait


def _vector(value, name):
    value = np.asarray(value, dtype=float)
    if value.shape != (3,) or not np.all(np.isfinite(value)):
        raise ValueError(f"{name} must contain three finite values")
    return value


def _wrapped(angles):
    return (angles + 180.0) % 360.0 - 180.0


def calculate_levelling_rotation(normal, reference_rotation, max_tilt_degrees=5.0) -> np.ndarray:
    """Return relative Rx, Ry, Rz degrees aligning a measured world normal to +Z.

    With R = Rz @ Ry @ Rx, the result satisfies
    R(reference + delta) @ R(reference).T @ unit(normal) == [0, 0, 1].
    The tilt limit bounds the physical normal-to-up rotation, not individual
    Euler increments. Singular reference or final Euler poses are rejected.
    """
    normal = _vector(normal, "Normal")
    reference = _vector(reference_rotation, "Reference rotation")
    limit = np.asarray(max_tilt_degrees, dtype=float)
    if limit.shape != () or not np.isfinite(limit) or not 0 <= limit < 90:
        raise ValueError("Maximum tilt must be finite and in [0, 90) degrees")
    # Scaling first also permits finite normals whose naive norm overflows.
    scale = np.max(np.abs(normal))
    if scale == 0 or normal[2] <= 0:
        raise ValueError("Normal must be nonzero and upward-facing")
    normal = normal / scale
    normal /= np.linalg.norm(normal)
    tilt = np.degrees(np.arctan2(np.linalg.norm(normal[:2]), normal[2]))
    if tilt > float(limit) + 1e-12:
        raise ValueError("Measured tilt exceeds the maximum tilt limit")
    reference = _wrapped(reference)
    if abs(np.cos(np.radians(reference[1]))) < 1e-8:
        raise ValueError("Reference rotation is at an Euler gimbal singularity")

    # Rodrigues' shortest rotation: v = normal cross +Z, cos(theta) = nz.
    x, y, z = np.cross(normal, [0.0, 0.0, 1.0])
    skew = np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]])
    correction = np.eye(3) + skew + skew @ skew / (1.0 + normal[2])
    final = correction @ rotation_matrix(*reference)
    cos_pitch = np.hypot(final[0, 0], final[1, 0])
    if cos_pitch < 1e-8:
        raise ValueError("Final rotation is at an Euler gimbal singularity")
    principal = np.degrees([
        np.arctan2(final[2, 1], final[2, 2]),
        np.arctan2(-final[2, 0], cos_pitch),
        np.arctan2(final[1, 0], final[0, 0]),
    ])
    alternate = np.array([principal[0] + 180, 180 - principal[1], principal[2] + 180])
    deltas = _wrapped(np.array([principal, alternate]) - reference)
    return deltas[np.argmin(np.linalg.norm(deltas, axis=1))].copy()


def preview_levelling(result, reference_rotation, points=None, max_tilt_degrees=5.0) -> np.ndarray:
    """Fit included scan points and return a correction without accessing hardware.

    Only a completed, restored scan is eligible. An explicit points selection
    overrides result.points and follows mappingSupport.fit_plane inclusion rules.
    """
    if not result.restored or result.cancelled or result.restoration_error is not None:
        raise ValueError("Levelling requires a restored, non-cancelled scan without restoration errors")
    plane = fit_plane(result.points if points is None else points)
    if plane is None or not all(np.all(np.isfinite(value)) for value in plane.values()):
        raise ValueError("Levelling requires a finite valid plane from at least three non-collinear points")
    return calculate_levelling_rotation(plane["normal"], reference_rotation, max_tilt_degrees)


def _ready_pose(hexapod):
    if not hexapod.ready_for_commands:
        raise RuntimeError("Hexapod is not ready for commands")
    hexapod.getState()
    status = hexapod.status_dict or {}
    bits = status.get("s_hexa_bits", {})
    if not bits.get("Control on") or not bits.get("Home complete"):
        raise RuntimeError("Hexapod must be homed with control on")
    if bits.get("Error", True) or bits.get("Motion restricted", True):
        raise RuntimeError("Hexapod reports an error, restriction, or unknown fault status")
    pose = np.array([status[f"s_mtp_{kind}{axis}"]
                     for kind in "tr" for axis in "xyz"], dtype=float)
    if pose.shape != (6,) or not np.all(np.isfinite(pose)):
        raise RuntimeError("Hexapod returned a nonfinite six-axis pose")
    if not hexapod.ready_for_commands:
        raise RuntimeError("Hexapod is not ready for commands")
    return pose


def _pose_matches(actual, expected):
    return (np.allclose(actual[:3], expected[:3], atol=0.002, rtol=0)
            and np.all(np.abs(_wrapped(actual[3:] - expected[3:])) <= 0.002))


def apply_levelling(hexapod, result, reference_rotation, points=None,
                    cancel_event=None, max_tilt_degrees=5.0,
                    about_laser=False) -> np.ndarray:
    """Validate capture pose, rotate about the selected pivot, verify, return delta.

    Cancellation before submission raises InterruptedError without motion. Once
    submitted, motion is not interrupted by cancellation. Any command/readback
    failure leaves state uncertain: no rollback is attempted. Inspect the stage
    and recapture before retrying. With about_laser=True, calibrated compensation
    preserves the modelled material spot at the endpoint using one compound move.
    This is not a guarantee about intermediate controller trajectory or accuracy
    on a sample that differs from the calibrated face plane.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("Levelling cancelled before command")
    delta = preview_levelling(result, reference_rotation, points, max_tilt_degrees)
    expected = np.concatenate((_vector(result.origin, "Captured origin"),
                               _vector(reference_rotation, "Reference rotation")))
    if not _pose_matches(_ready_pose(hexapod), expected):
        raise RuntimeError("Stage pose is stale; inspect the stage and recapture before levelling")
    pivot = calibration = None
    if about_laser:
        if getattr(hexapod, "laser_position", None) is None:
            raise ValueError("Calibrate the laser position before laser-spot levelling")
        pivot = _vector(hexapod.get_rotation_pivot(), "Calibrated laser pivot").copy()
        calibration = getattr(hexapod, "calibration_reference_pose", None)
        if calibration is not None:
            calibration = np.array(calibration, dtype=float, copy=True)
    attempted = False
    target = None

    def command():
        nonlocal attempted, target
        # Recheck after any readiness wait; never apply a stale relative move.
        current = _ready_pose(hexapod)
        if not _pose_matches(current, expected):
            raise RuntimeError("Stage pose is stale; inspect the stage and recapture before levelling")
        translation = np.zeros(3)
        if about_laser:
            translation = np.array(rotation_compensation_for_face_spot(
                pivot, current, delta, calibration))
        target = current + np.concatenate((translation, delta))
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Levelling cancelled before command")
        attempted = True
        if about_laser:
            return hexapod.compoundMove(translation, delta)
        return hexapod.rotate(delta)

    try:
        move_and_wait(hexapod, command, cancel_event=cancel_event)
        if not _pose_matches(_ready_pose(hexapod), target):
            raise RuntimeError("Pose readback does not match the requested levelling pose")
    except Exception as exc:
        if attempted:
            raise RuntimeError(
                f"Levelling state is uncertain: {exc}. No rollback attempted; "
                "inspect the stage and recapture before further motion."
            ) from exc
        raise
    return delta
