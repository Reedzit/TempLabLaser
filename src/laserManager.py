import threading

from src.coherentObisLaser import CoherentObisLaser, ObisError


class LaserManager:
    """Owns the two OBIS lasers and enforces safe manual-control transitions."""

    CONFIG = {
        "red": {
            "port": "COM5",
            "model": "OBIS 660-75FP",
            "wavelength_nm": 660,
            "maximum_power_mw": 75,
            "normal_mode": "ANALOG",
        },
        "green": {
            "port": "COM4",
            "model": "OBIS LS 532-120",
            "wavelength_nm": 532,
            "maximum_power_mw": 120,
            "normal_mode": None,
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
        self._manual_workflow_owner = None
        self._workflow_lock = workflow_lock or threading.Lock()
        self._lock = threading.RLock()

    def connect(self, name):
        return self._laser(name).connect()

    def disconnect(self, name):
        with self._lock:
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
            self._release_manual_workflow(name)
            return laser.snapshot()

    def snapshot(self, name):
        return self._laser(name).snapshot()

    def snapshots(self):
        return {name: laser.snapshot().to_dict() for name, laser in self.lasers.items()}

    def manual_enable(self, name, power_mw):
        """Temporarily enter CWP mode, set power, and enable emission."""
        with self._lock:
            laser = self._laser(name)
            if not laser.connected:
                raise ObisError(f"{name.title()} laser is not connected")
            if not self._workflow_lock.acquire(blocking=False):
                raise ObisError("Instruments are in use by another workflow")
            self._manual_workflow_owner = name

            try:
                snapshot = laser.snapshot()
                if not self._fault_is_clear(snapshot.fault):
                    raise ObisError(f"{name.title()} laser reports fault {snapshot.fault}")
                if not self._fault_is_clear(snapshot.controller_fault, controller=True):
                    raise ObisError(
                        f"{name.title()} laser controller reports fault "
                        f"{snapshot.controller_fault}"
                    )
                if not self._interlock_is_closed(snapshot.interlock):
                    raise ObisError(
                        f"{name.title()} laser interlock is not confirmed closed: {snapshot.interlock}"
                    )

                prior_mode = laser.get_modulation_source()
                expected_mode = self.CONFIG[name]["normal_mode"]
                if expected_mode and prior_mode != expected_mode:
                    raise ObisError(
                        f"{name.title()} laser must be in {expected_mode} mode before manual control; "
                        f"reported {prior_mode}"
                    )

                self._manual_prior_modes[name] = prior_mode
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
                self._release_manual_workflow(name)
                raise

    def manual_disable(self, name):
        with self._lock:
            self._stop_and_restore(name)
            self._release_manual_workflow(name)
            return self._laser(name).snapshot()

    def _stop_and_restore(self, name):
        laser = self._laser(name)
        errors = []
        try:
            laser.set_emission(False)
        except Exception as exc:
            errors.append(f"disable failed: {exc}")

        prior_mode = self._manual_prior_modes.pop(name, None)
        if prior_mode is not None:
            try:
                laser.set_modulation_source(prior_mode)
            except Exception as exc:
                errors.append(f"restore {prior_mode} failed: {exc}")

        if errors:
            raise ObisError("; ".join(errors))

    def close(self):
        errors = []
        for name, laser in self.lasers.items():
            if laser.connected:
                try:
                    self._stop_and_restore(name)
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
            laser.disconnect()
            self._release_manual_workflow(name)
        return errors

    def _laser(self, name):
        try:
            return self.lasers[name]
        except KeyError as exc:
            raise ValueError(f"Unknown laser: {name}") from exc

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

    def _release_manual_workflow(self, name):
        if self._manual_workflow_owner == name:
            self._manual_workflow_owner = None
            self._workflow_lock.release()
