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

Rotation measurements are grouped by position, then by rotation step:

```text
<measurement folder>/
  README.md
  x_<x>_y_<y>/
    step_001_0_degrees/
      README.md
      0.0_degrees.csv
      step_001_0_degrees.png
    step_002_10_degrees/
      README.md
      10.0_degrees.csv
      step_002_10_degrees.png
```

Each step's README records its sweep angle and freshly collected measurement metadata. The angle uses the sweep's existing convention, starting at zero. PNG files are saved only when rotation screenshots are enabled. Step numbers keep separate measurements distinct even when their angle labels round to the same value.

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

## Notes

- Python cache files and local data artifacts are ignored by default.
- The generated measurement README now mirrors the simpler, structured style used in the sister unified codebase.
