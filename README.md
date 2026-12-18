# TempLab Laser

Microscope and hardware automation GUI for the TempLab setup. The application coordinates the laser, function generators, hexapod, and measurement logging.

## Repository layout

- `main.py` - application entry point
- `src/` - GUI tabs, instrument managers, and automation logic
- `res/` - sample metadata and other shared resources
- `src/matlab/` - MATLAB analysis helpers and example data

## Run

```bash
python main.py
```

## Installation

Install the Python dependencies first:

```bash
pip install pyvisa pyvisa-py matplotlib numpy tk subprocess paramiko zeroconf psutil pandas fonttools
```

For the camera tab, install the camera display dependencies:

```bash
pip install opencv-contrib-python pillow
```

The contrib build provides the ArUco marker detection used by the camera controls.

If you use MATLAB analysis, install the MATLAB Engine API from your MATLAB installation:

```bash
cd "matlabroot\extern\engines\python"
python -m pip install .
```

## Measurement workflow

1. Configure the instruments.
2. Connect and home the hexapod if needed.
3. Select the sample and measurement parameters.
4. Start automation from the laser tab.

Each measurement run writes its data into a dedicated folder and generates a measurement README alongside the collected files.

## Computer vision

The camera tab includes the following computer vision and image-analysis tools:

- Live and captured-image previews with original-frame cursor pixel coordinates.
- A bottom-right scale bar showing the approximate physical-length range implied by the camera's `0.023-0.034` microns/pixel conversion range. This is an estimate, not a calibrated measurement.
- Red and green laser-spot detection using HSV color masks and fitted contours, including spot centers, ellipse dimensions, and separation in pixels.
- ArUco Original marker detection, with contrast and adaptive-threshold preprocessing fallbacks for difficult images.
- Hexapod-assisted autofocus using variance of the image Laplacian as the sharpness score.
- Hexapod-assisted laser focus scanning based on detected beam size and circularity.

Camera controls support Daheng camera capture as well as loaded test images, so detection and preview features can be exercised without connected camera hardware.

## Coherent OBIS laser controls

The Laser Automation tab can connect manually to the two USB lasers:

- Red OBIS 660-75FP on `COM5`
- Green OBIS LS 532-120 on `COM4`

Close Coherent Connection before connecting because it holds the serial ports open. Connecting only reads and validates device state; it does not change emission, power, or modulation mode.

Both lasers can connect in any supported modulation mode. **Enable CW** temporarily selects internal constant-power mode. **Disable** turns emission off and restores the mode that was active before manual CW control. You can start rotation with either laser already emitting. Rotation reserves the instruments through the final move and keeps the selected laser settings for each measurement. With rotation screenshots enabled, it temporarily uses 1 mW CW before each sweep and restores both lasers before collecting data.

On the red panel, **Analog Power** hands power control to signal generator channel 1. Check the generator settings before confirming. The GUI switches emission off, selects external analog mode, then enables emission. The existing generator voltage can produce laser output immediately. Once the laser confirms the handoff, measurement workflows can use the generator. **Disable** turns emission off.

Before first hardware use, block the beam paths and verify identity, wavelength, power limits, interlock state, emission state, and modulation mode using Refresh. Physical interlocks and laboratory laser-safety procedures remain authoritative; GUI shutdown is only a best-effort software safeguard.

## Covariance Mapping

Covariance mapping is the retained sample-surface mapping workflow. Contour,
reference Z-stack and independent local-focus mapping variants are not included.

1. Start the application with `python main.py`.
2. Connect the hexapod in **Hexapod Automation**, then home it and enable control
   if necessary. Connect the camera in **Camera Control**.
3. Finish other scans, autofocus, automation and center-finder sessions.
4. In **Hexapod Automation**, select **Covariance Mapping...**. It reuses the
   connected stage and camera, stops camera preview, and opens one modal window.
   Close the mapping window before using other hardware controls. Closing it
   leaves the main application's devices connected; preview is not restarted.
5. Manually focus at the desired starting pose, then **Capture Gaussian Reference**.
   Capture records the pose, ROI and Gaussian without moving Z.
6. Check the XY grid and hard Z travel envelope before **Start Covariance Scan**.
   **Test Here** runs the same Z search at the captured reference XY only.

The standalone launcher is also available from the repository root:

```powershell
python -m src.utilities.covarianceMappingGUI
```

Do not connect standalone and main-app controllers to the same hardware at the
same time. Standalone connections never home or enable control automatically.

### Search And Results

Matching compares the sorted eigenvalues of fitted Gaussian spatial covariance,
ignoring ellipse orientation and centroid. The score is the worst relative
variance error, not an uncertainty estimate or a relative beam-width error.
The default match warning threshold is 0.10 and rejection limit is 0.50.

Each location starts from the included-point plane prediction, the nearest
included successful neighbor, or the origin. Coarse samples and golden-section
refinement search local minima within the local Z range, clipped to the **hard
Z envelope relative to the captured origin**. Defaults are a local half-range of
0.15 mm and hard limits of -0.5 to +0.5 mm; these are not a collision model.
The iteration setting applies per basin, not to the whole point search.

Signal, saturation, Gaussian fit and search-boundary flags are warnings when a
usable numerical Gaussian remains. Review diagnostics and check/uncheck Point
Details estimates to control plane fitting and subsequent predictions. A finite
optical fit does not prove physical sample topography. Validate repeatability
and known Z displacements before interpreting the map as geometry.

The surface plot and covariance diagnostics update after each completed XY
point, not after every Z evaluation. Camera frames and status update during a
search. Selecting an older diagnostics-history entry stops following new points;
select the latest entry to follow again.

Cancellation waits for in-flight operations and attempts to restore the captured
pose. Restoration failures are reported explicitly. Main-window shutdown also
waits for mapping cleanup and unresolved hexapod command resolution. Scan data is
currently in memory only; plot toolbar saving exports images, not numerical scans.

### Sample Levelling

After a completed scan with successful pose restoration, **Level Sample...**
previews a correction aligning the included-point plane normal with stage +Z.
It accounts for the captured orientation using `Rz @ Ry @ Rx`, rejects tilt above
5 degrees and stale poses, and requires explicit confirmation.

Rotation defaults to the **controller pivot**, which can shift sample position
and focus. Enable **Level about laser spot** for one compensated XYZ-and-rotation
move using the saved laser calibration, calibration reference pose and XY pivot
bias. Missing or invalid calibration prevents motion without falling back to
the controller pivot. Compensation preserves the modelled spot at the endpoint;
it does not guarantee a fixed-spot intermediate trajectory, and accuracy depends
on calibration and the sample matching the calibrated face-plane model.

Levelling changes no saved calibration. After either mode, manually refocus,
capture a new reference and rescan to verify alignment. Cancellation does not
interrupt an in-flight move. A motion/readback failure does not automatically
roll back; inspect the stage before further motion.

## Notes

- Python cache files and local data artifacts are ignored by default.
- The generated measurement README now mirrors the simpler, structured style used in the sister unified codebase.
