from contextlib import contextmanager
import threading
import time

from src.coherentObisLaser import CoherentObisLaser, ObisError


class LaserManager:
    """Owns the two OBIS lasers and enforces safe manual-control transitions."""

    CONFIG = {
        "red": {
            "port": "COM5",
            "model": "OBIS 660-75FP",
            "wavelength_nm": 660,
            "maximum_power_mw": 75,
        },
        "green": {
            "port": "COM4",
            "model": "OBIS LS 532-120",
            "wavelength_nm": 532,
            "maximum_power_mw": 120,
        },
    }

    def __init__(self, laser_factory=CoherentObisLaser, workflow_lock=None):
        self.lasers = {
            name: laser_factory(
                config["port"],
                config["model"],
                config["wavelength_nm"],
                config["maximum_power_mw"],
            )
            for name, config in self.CONFIG.items()
        }
        self._manual_prior_modes = {}
        self._workflow_lock = workflow_lock or threading.Lock()
        self._lock = threading.RLock()

    def connect(self, name):
        with self._manual_command():
            return self._laser(name).connect()

    def disconnect(self, name):
        with self._manual_command():
            laser = self._laser(name)
            error = None
            try:
                if laser.connected:
                    self._stop_and_restore(name)
            except Exception as exc:
                error = exc
            finally:
                laser.disconnect()
            if error is not None:
                raise error
            return laser.snapshot()

    def snapshot(self, name):
        return self._laser(name).snapshot()

    def snapshots(self):
        return {name: laser.snapshot().to_dict() for name, laser in self.lasers.items()}

    def manual_enable(self, name, power_mw):
        """Temporarily enter CWP mode, set power, and enable emission."""
        with self._manual_command():
            laser = self._laser(name)
            if not laser.connected:
                raise ObisError(f"{name.title()} laser is not connected")

            try:
                snapshot = laser.snapshot()
                self._validate_emission_ready(name, snapshot)

                prior_mode = laser.get_modulation_source()
                self._manual_prior_modes.setdefault(name, prior_mode)
                laser.set_emission(False)
                if prior_mode != "CWP":
                    laser.set_modulation_source("CWP")
                laser.set_power_mw(power_mw)
                laser.set_emission(True)
                return laser.snapshot()
            except Exception as original_error:
                try:
                    self._stop_and_restore(name)
                except Exception as cleanup_error:
                    raise ObisError(
                        f"{original_error}; cleanup also failed: {cleanup_error}"
                    ) from original_error
                raise

    def enable_analog_power(self, name):
        """Hand red-laser power control to the external analog input."""
        if name != "red":
            raise ObisError("Analog power control is only configured for the red laser")

        with self._manual_command():
            laser = self._laser(name)
            if not laser.connected:
                raise ObisError("Red laser is not connected")

            try:
                self._validate_emission_ready(name, laser.snapshot())
                laser.set_emission(False)
                laser.set_modulation_source("ANALOG")
                laser.set_emission(True)
                snapshot = laser.snapshot()
                self._validate_emission_ready(name, snapshot)
                if snapshot.emission != "ON" or snapshot.modulation_source != "ANALOG":
                    raise ObisError("Red laser did not confirm emission in ANALOG mode")
                self._manual_prior_modes.pop(name, None)
            except Exception as original_error:
                try:
                    self._stop_and_restore(name)
                except Exception as cleanup_error:
                    raise ObisError(
                        f"{original_error}; cleanup also failed: {cleanup_error}"
                    ) from original_error
                raise

            return snapshot

    def capture_rotation_image(self, save_image, path):
        """Run inside the measurement workflow lock, before the frequency sweep."""
        with self.low_power_illumination(workflow_reserved=True):
            save_image(path)

    @contextmanager
    def low_power_illumination(self, workflow_reserved=False):
        """Temporarily illuminate with both lasers at 1.5 mW in constant-power mode.

        Only callers already owning the workflow reservation may pass True.
        """
        with self._lock if workflow_reserved else self._manual_command():
            previous = {}
            for name, laser in self.lasers.items():
                state = laser.snapshot()
                if not state.connected:
                    raise ObisError(f"{name.title()} laser is disconnected")
                self._validate_emission_ready(name, state)
                if (state.emission not in {"ON", "OFF"}
                        or state.modulation_source not in CoherentObisLaser.VALID_MODES
                        or state.setpoint_mw is None):
                    raise ObisError(f"Cannot read the {name} laser settings for restoration")
                if (state.minimum_power_mw is None or state.maximum_power_mw is None
                        or not state.minimum_power_mw <= 1.5 <= state.maximum_power_mw
                        or not state.minimum_power_mw <= state.setpoint_mw <= state.maximum_power_mw):
                    raise ObisError(f"{name.title()} laser power limits prevent capture or restoration")
                previous[name] = state

            try:
                for laser in self.lasers.values():
                    laser.set_emission(False)
                for name, laser in self.lasers.items():
                    if previous[name].modulation_source != "CWP":
                        laser.set_modulation_source("CWP")
                    laser.set_power_mw(1.5)
                for laser in self.lasers.values():
                    laser.set_emission(True)
                deadline = time.monotonic() + 30.0
                while True:
                    waiting = []
                    for name, laser in self.lasers.items():
                        state = laser.snapshot()
                        self._validate_emission_ready(name, state)
                        # Allow +/- 1 mW of measured output error at the 1.5 mW setpoint.
                        if (state.emission != "ON" or state.measured_power_mw is None
                                or not 0.5 <= state.measured_power_mw <= 2.5):
                            waiting.append(f"{name} ({state.measured_power_mw!r} mW, {state.emission})")
                    if not waiting:
                        break
                    if time.monotonic() >= deadline:
                        raise ObisError(
                            f"Timed out waiting for 1.5 mW laser emission (0.5-2.5 mW): {', '.join(waiting)}"
                        )
                    time.sleep(0.1)
                yield

                for laser in self.lasers.values():
                    laser.set_emission(False)
                for name, laser in self.lasers.items():
                    state = previous[name]
                    laser.set_power_mw(state.setpoint_mw)
                    if state.modulation_source != "CWP":
                        laser.set_modulation_source(state.modulation_source)
                for name, laser in self.lasers.items():
                    if previous[name].emission == "ON":
                        self._validate_emission_ready(name, laser.snapshot())
                        laser.set_emission(True)
            except Exception as exc:
                errors = []
                for name, laser in self.lasers.items():
                    try:
                        laser.set_emission(False)
                    except Exception as stop_error:
                        errors.append(f"{name}: {stop_error}")
                if errors:
                    raise ObisError(f"{exc}. Could not verify emission off for {', '.join(errors)}") from exc
                raise

    def manual_disable(self, name):
        with self._manual_command():
            self._stop_and_restore(name)
            return self._laser(name).snapshot()

    def _stop_and_restore(self, name):
        laser = self._laser(name)
        laser.set_emission(False)
        prior_mode = self._manual_prior_modes.get(name)
        if prior_mode is not None:
            laser.set_modulation_source(prior_mode)
            del self._manual_prior_modes[name]

    def close(self):
        with self._lock:
            errors = []
            for name, laser in self.lasers.items():
                if laser.connected:
                    try:
                        self._stop_and_restore(name)
                    except Exception as exc:
                        errors.append(f"{name}: {exc}")
                laser.disconnect()
            return errors

    def _laser(self, name):
        try:
            return self.lasers[name]
        except KeyError as exc:
            raise ValueError(f"Unknown laser: {name}") from exc

    def _validate_emission_ready(self, name, snapshot):
        if not self._fault_is_clear(snapshot.fault):
            raise ObisError(f"{name.title()} laser reports fault {snapshot.fault}")
        if not self._fault_is_clear(snapshot.controller_fault, controller=True):
            raise ObisError(
                f"{name.title()} laser controller reports fault {snapshot.controller_fault}"
            )
        if not self._interlock_is_closed(snapshot.interlock):
            raise ObisError(
                f"{name.title()} laser interlock is not confirmed closed: {snapshot.interlock}"
            )

    @staticmethod
    def _fault_is_clear(fault, controller=False):
        normalized = str(fault).strip().upper()
        if normalized in {"NO FAULT", "NO ERROR", '0,"NO ERROR"'}:
            return True
        try:
            value = int(normalized.removeprefix("0X"), 16)
        except ValueError:
            return False
        if controller:
            value &= 0x7FFFFFFF
        return value == 0

    @staticmethod
    def _interlock_is_closed(interlock):
        return str(interlock).strip().upper() in {"ON", "1", "CLOSED"}

    @contextmanager
    def _manual_command(self):
        if not self._workflow_lock.acquire(blocking=False):
            raise ObisError("Instruments are in use by another workflow")
        try:
            with self._lock:
                yield
        finally:
            self._workflow_lock.release()
