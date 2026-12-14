from dataclasses import asdict, dataclass
import math
import threading


class ObisError(RuntimeError):
    """Base error for OBIS communication and validation failures."""


class ObisProtocolError(ObisError):
    pass


class ObisIdentityError(ObisError):
    pass


@dataclass(frozen=True)
class ObisSnapshot:
    connected: bool
    port: str
    expected_model: str
    identity: str = "Unavailable"
    detected_model: str = "Unavailable"
    serial_number: str = "Unavailable"
    wavelength_nm: float | None = None
    minimum_power_mw: float | None = None
    maximum_power_mw: float | None = None
    setpoint_mw: float | None = None
    measured_power_mw: float | None = None
    emission: str = "UNKNOWN"
    modulation_source: str = "UNKNOWN"
    interlock: str = "UNKNOWN"
    fault: str = "UNKNOWN"
    controller_fault: str = "UNKNOWN"
    status: str = "UNKNOWN"
    controller_status: str = "UNKNOWN"
    baseplate_temperature: str = "Unavailable"
    error: str | None = None

    def to_dict(self):
        return asdict(self)


class CoherentObisLaser:
    """Thread-safe SCPI driver for one directly connected OBIS LX/LS laser."""

    BAUD_RATE = 115_200
    TERMINATOR = b"\r\n"
    VALID_MODES = {"CWP", "CWC", "DIGITAL", "ANALOG", "MIXED", "DIGSO", "MIXSO"}

    def __init__(
        self,
        port,
        expected_model,
        expected_wavelength_nm,
        expected_maximum_power_mw=None,
        device_index=1,
        serial_factory=None,
        timeout=0.75,
    ):
        self.port = port
        self.expected_model = expected_model
        self.expected_wavelength_nm = float(expected_wavelength_nm)
        self.expected_maximum_power_mw = (
            None if expected_maximum_power_mw is None else float(expected_maximum_power_mw)
        )
        self.device_index = int(device_index)
        self._serial_factory = serial_factory or self._default_serial_factory
        self._timeout = timeout
        self._serial = None
        self._lock = threading.RLock()
        self._identity = "Unavailable"
        self._detected_model = "Unavailable"
        self._serial_number = "Unavailable"
        self._wavelength_nm = None
        self._minimum_power_mw = None
        self._maximum_power_mw = None
        self._last_error = None

    @staticmethod
    def _default_serial_factory(**kwargs):
        try:
            import serial
        except ImportError as exc:
            raise ObisError("pyserial is required for Coherent OBIS control") from exc
        return serial.Serial(**kwargs)

    @property
    def connected(self):
        return self._serial is not None and bool(getattr(self._serial, "is_open", True))

    def connect(self):
        with self._lock:
            if self.connected:
                return self.snapshot()
            try:
                self._serial = self._serial_factory(
                    port=self.port,
                    baudrate=self.BAUD_RATE,
                    bytesize=8,
                    parity="N",
                    stopbits=1,
                    timeout=self._timeout,
                    write_timeout=self._timeout,
                    xonxoff=False,
                    rtscts=False,
                    dsrdtr=False,
                )
                reset_input = getattr(self._serial, "reset_input_buffer", None)
                if reset_input is not None:
                    reset_input()

                # Handshaking makes every transaction terminate with OK or ERR-<code>.
                self._write_line("SYST:COMM:HAND ON")
                self._read_ack(required=False)
                self._identity = self._query_device("*IDN?")
                self._detected_model = self._query_device("SYST:INF:MOD?")
                self._serial_number = self._query_device("SYST:INF:SNUM?")
                self._wavelength_nm = self._query_device_float("SYST:INF:WAV?")
                self._minimum_power_mw = self._watts_to_mw(
                    self._query_device_float("SOUR:POW:LIM:LOW?")
                )
                self._maximum_power_mw = self._watts_to_mw(
                    self._query_device_float("SOUR:POW:LIM:HIGH?")
                )
                self._validate_identity()
                self._last_error = None
                return self.snapshot()
            except Exception as exc:
                self._last_error = str(exc)
                self._close_serial()
                if isinstance(exc, ObisError):
                    raise
                raise ObisError(f"Unable to connect to {self.port}: {exc}") from exc

    def disconnect(self):
        with self._lock:
            self._close_serial()

    def _close_serial(self):
        serial_port, self._serial = self._serial, None
        if serial_port is not None:
            try:
                serial_port.close()
            except Exception:
                pass

    def query(self, command):
        with self._lock:
            self._require_connection()
            self._write_line(command)
            values = []
            while True:
                line = self._read_line()
                if line == "OK":
                    if not values:
                        continue
                    return values[0]
                if line.startswith("ERR-"):
                    raise ObisProtocolError(f"{command}: {line}")
                values.append(line)

    def command(self, command):
        with self._lock:
            self._require_connection()
            self._write_line(command)
            self._read_ack(required=True)

    def _write_line(self, command):
        payload = command.encode("ascii") + self.TERMINATOR
        written = self._serial.write(payload)
        if written is not None and written != len(payload):
            raise ObisProtocolError(f"Incomplete write for {command}")

    def _read_line(self):
        raw = self._serial.readline()
        if not raw:
            raise ObisProtocolError(f"Timed out waiting for {self.port}")
        line = raw.decode("ascii", errors="replace").strip()
        if not line:
            return self._read_line()
        return line

    def _read_ack(self, required):
        try:
            line = self._read_line()
        except ObisProtocolError:
            if required:
                raise
            return
        if line.startswith("ERR-"):
            raise ObisProtocolError(line)
        if line != "OK":
            raise ObisProtocolError(f"Unexpected OBIS acknowledgement: {line}")

    def _query_float(self, command):
        value = self.query(command)
        try:
            number = float(value)
        except ValueError as exc:
            raise ObisProtocolError(f"{command}: invalid number {value!r}") from exc
        if not math.isfinite(number):
            raise ObisProtocolError(f"{command}: non-finite number {value!r}")
        return number

    def _query_device(self, command):
        return self.query(self._indexed_command(command))

    def _command_device(self, command):
        return self.command(self._indexed_command(command))

    def _query_device_float(self, command):
        return self._query_float(self._indexed_command(command))

    def _indexed_command(self, command):
        if command.startswith("*"):
            name, separator, remainder = command.partition("?")
            return f"{name}{self.device_index}{separator}{remainder}"
        base, separator, remainder = command.partition(":")
        if base.upper() in {"SYST", "SYSTEM", "SOUR", "SOURCE"}:
            return f"{base}{self.device_index}{separator}{remainder}"
        raise ValueError(f"Cannot add OBIS device index to command: {command}")

    def _validate_identity(self):
        expected_model = self._normalize_model(self.expected_model)
        detected_model = self._normalize_model(self._detected_model)
        if detected_model != expected_model:
            raise ObisIdentityError(
                f"Expected {self.expected_model} on {self.port}, got {self._detected_model}"
            )
        if abs(self._wavelength_nm - self.expected_wavelength_nm) > 1.0:
            raise ObisIdentityError(
                f"Expected {self.expected_wavelength_nm:g} nm on {self.port}, "
                f"but connected device reports {self._wavelength_nm:g} nm"
            )
        if self._minimum_power_mw < 0 or self._maximum_power_mw <= self._minimum_power_mw:
            raise ObisIdentityError(f"Invalid power limits reported by {self.port}")
        if self.expected_maximum_power_mw is not None and not (
            0.75 * self.expected_maximum_power_mw
            <= self._maximum_power_mw
            <= 1.25 * self.expected_maximum_power_mw
        ):
            raise ObisIdentityError(
                f"Expected the {self.expected_maximum_power_mw:g} mW power class on {self.port}, "
                f"but connected device reports a {self._maximum_power_mw:g} mW limit"
            )

    @staticmethod
    def _normalize_model(model):
        normalized = "".join(character for character in str(model).upper() if character.isalnum())
        if normalized.startswith("OBIS"):
            normalized = normalized[4:]
        if normalized.startswith("LS"):
            normalized = normalized[2:]
        return normalized

    def get_emission(self):
        return self._query_device("SOUR:AM:STAT?").upper()

    def set_emission(self, enabled):
        requested = "ON" if enabled else "OFF"
        self._command_device(f"SOUR:AM:STAT {requested}")
        actual = self.get_emission()
        if actual != requested:
            raise ObisProtocolError(f"Emission verification failed: requested {requested}, got {actual}")
        return actual

    def get_modulation_source(self):
        return self._query_device("SOUR:AM:SOUR?").upper()

    def set_modulation_source(self, mode):
        mode = mode.upper()
        if mode not in self.VALID_MODES:
            raise ValueError(f"Unsupported OBIS modulation mode: {mode}")
        if mode in {"CWP", "CWC"}:
            self._command_device(f"SOUR:AM:INT {mode}")
        else:
            self._command_device(f"SOUR:AM:EXT {mode}")
        actual = self.get_modulation_source()
        if actual != mode:
            raise ObisProtocolError(f"Mode verification failed: requested {mode}, got {actual}")
        return actual

    def get_power_setpoint_mw(self):
        return self._watts_to_mw(self._query_device_float("SOUR:POW:LEV:IMM:AMPL?"))

    def get_measured_power_mw(self):
        return self._watts_to_mw(self._query_device_float("SOUR:POW:LEV?"))

    def set_power_mw(self, power_mw):
        power_mw = float(power_mw)
        if not math.isfinite(power_mw):
            raise ValueError("Power must be finite")
        if self._minimum_power_mw is None or self._maximum_power_mw is None:
            raise ObisError("Power limits are unavailable")
        if not self._minimum_power_mw <= power_mw <= self._maximum_power_mw:
            raise ValueError(
                f"Power must be between {self._minimum_power_mw:g} and "
                f"{self._maximum_power_mw:g} mW"
            )
        self._command_device(f"SOUR:POW:LEV:IMM:AMPL {power_mw / 1000:.6f}")
        actual = self.get_power_setpoint_mw()
        if not math.isclose(actual, power_mw, rel_tol=1e-4, abs_tol=1e-3):
            raise ObisProtocolError(
                f"Power verification failed: requested {power_mw:g} mW, got {actual:g} mW"
            )
        return actual

    def snapshot(self):
        with self._lock:
            if not self.connected:
                return ObisSnapshot(
                    connected=False,
                    port=self.port,
                    expected_model=self.expected_model,
                    identity=self._identity,
                    detected_model=self._detected_model,
                    serial_number=self._serial_number,
                    wavelength_nm=self._wavelength_nm,
                    minimum_power_mw=self._minimum_power_mw,
                    maximum_power_mw=self._maximum_power_mw,
                    error=self._last_error,
                )

            return ObisSnapshot(
                connected=True,
                port=self.port,
                expected_model=self.expected_model,
                identity=self._identity,
                detected_model=self._detected_model,
                serial_number=self._serial_number,
                wavelength_nm=self._wavelength_nm,
                minimum_power_mw=self._minimum_power_mw,
                maximum_power_mw=self._maximum_power_mw,
                setpoint_mw=self._safe_query(self.get_power_setpoint_mw),
                measured_power_mw=self._safe_query(self.get_measured_power_mw),
                emission=self._safe_query(self.get_emission, "UNKNOWN"),
                modulation_source=self._safe_query(self.get_modulation_source, "UNKNOWN"),
                interlock=self._safe_query(lambda: self.query("SYST:LOCK?"), "UNKNOWN"),
                fault=self._safe_query(lambda: self._query_device("SYST:FAULT?"), "UNKNOWN"),
                controller_fault=self._safe_query(
                    lambda: self.query("SYST:FAULT?"), "UNKNOWN"
                ),
                status=self._safe_query(lambda: self._query_device("SYST:STAT?"), "UNKNOWN"),
                controller_status=self._safe_query(
                    lambda: self.query("SYST:STAT?"), "UNKNOWN"
                ),
                baseplate_temperature=self._safe_query(
                    lambda: self._query_device("SOUR:TEMP:BASE?"), "Unavailable"
                ),
                error=self._last_error,
            )

    def _safe_query(self, operation, fallback=None):
        try:
            return operation()
        except Exception as exc:
            self._last_error = str(exc)
            return fallback

    def _require_connection(self):
        if not self.connected:
            raise ObisError(f"{self.expected_model} is not connected")

    @staticmethod
    def _watts_to_mw(power_watts):
        return power_watts * 1000.0
