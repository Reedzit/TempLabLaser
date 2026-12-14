import threading
import tkinter as tk
from tkinter import messagebox, ttk


class LaserControlPanel:
    """Manual controls for the red and green OBIS lasers."""

    def __init__(self, parent, laser_manager, workflow_locked=None):
        self.parent = parent
        self.laser_manager = laser_manager
        self.workflow_locked = workflow_locked or (lambda: False)
        self.closed = False
        self.panels = {}
        for column, name in enumerate(("red", "green")):
            self._build_laser_panel(name, column)

    def _build_laser_panel(self, name, column):
        config = self.laser_manager.CONFIG[name]
        frame = ttk.LabelFrame(
            self.parent,
            text=f"{name.title()} - {config['model']} ({config['port']})",
        )
        frame.grid(row=0, column=column, padx=8, pady=6, sticky="nsew")
        self.parent.grid_columnconfigure(column, weight=1)

        state = {
            "summary": tk.StringVar(value="Disconnected"),
            "details": tk.StringVar(value="Emission: UNKNOWN | Mode: UNKNOWN | Fault: UNKNOWN"),
            "power": tk.StringVar(value=""),
            "buttons": [],
        }
        ttk.Label(frame, textvariable=state["summary"], wraplength=420).grid(
            row=0, column=0, columnspan=6, padx=6, pady=(5, 2), sticky="w"
        )
        ttk.Label(frame, textvariable=state["details"], wraplength=420).grid(
            row=1, column=0, columnspan=6, padx=6, pady=2, sticky="w"
        )
        ttk.Label(frame, text="Manual power (mW):").grid(row=2, column=0, padx=6, pady=5)
        ttk.Entry(frame, width=9, textvariable=state["power"]).grid(row=2, column=1, padx=4, pady=5)

        actions = [
            ("Connect", lambda: self._run(name, "Connecting", self.laser_manager.connect, name)),
            ("Refresh", lambda: self._run(name, "Refreshing", self.laser_manager.snapshot, name)),
            ("Enable CW", lambda: self._confirm_enable(name)),
            ("Disable", lambda: self._run(name, "Disabling", self.laser_manager.manual_disable, name)),
            ("Disconnect", lambda: self._run(name, "Disconnecting", self.laser_manager.disconnect, name)),
        ]
        if name == "red":
            actions.insert(3, ("Analog Power", self._confirm_analog_power))
        for button_column, (label, command) in enumerate(actions):
            button = ttk.Button(frame, text=label, command=command)
            button.grid(row=3, column=button_column, padx=4, pady=(3, 7))
            state["buttons"].append(button)
        self.panels[name] = state

    def _confirm_enable(self, name):
        if self.workflow_locked():
            messagebox.showerror(
                "Instruments In Use",
                "Manual laser control is unavailable while a measurement workflow is running.",
                parent=self.parent,
            )
            return
        try:
            power_mw = float(self.panels[name]["power"].get())
        except ValueError:
            messagebox.showerror("Invalid Power", "Enter a numeric power in mW.", parent=self.parent)
            return
        if not messagebox.askyesno(
            "Enable Laser Emission",
            f"Enable the {name} laser at {power_mw:g} mW in internal CW mode?\n\n"
            "Confirm the beam path is secured and appropriate eye protection is in use.",
            icon="warning",
            parent=self.parent,
        ):
            return
        self._run(name, "Enabling emission", self.laser_manager.manual_enable, name, power_mw)

    def _confirm_analog_power(self):
        if not messagebox.askyesno(
            "Enable Analog Laser Power",
            "Switch the red laser to external analog control and enable emission?\n\n"
            "The signal generator channel 1 voltage will immediately control laser output. "
            "Confirm its settings, secure the beam path, and use appropriate eye protection.",
            icon="warning",
            parent=self.parent,
        ):
            return
        self._run(
            "red",
            "Handing control to signal generator",
            self.laser_manager.enable_analog_power,
            "red",
        )

    def _run(self, name, activity, operation, *args):
        self._set_busy(name, True)
        self.panels[name]["summary"].set(f"{activity}...")

        def worker():
            try:
                snapshot = operation(*args)
            except Exception as exc:
                self._schedule(lambda error=exc: self._operation_failed(name, error))
            else:
                self._schedule(lambda: self._show_snapshot(name, snapshot))

        threading.Thread(target=worker, daemon=True).start()

    def close(self):
        self.closed = True

    def _schedule(self, callback):
        if self.closed:
            return
        try:
            self.parent.after(0, lambda: None if self.closed else callback())
        except tk.TclError:
            pass

    def _operation_failed(self, name, error):
        self._set_busy(name, False)
        self.panels[name]["summary"].set(f"Error: {error}")
        messagebox.showerror(f"{name.title()} Laser", str(error), parent=self.parent)

    def _show_snapshot(self, name, snapshot):
        self._set_busy(name, False)
        state = self.panels[name]
        if not snapshot.connected:
            state["summary"].set("Disconnected")
            state["details"].set("Emission: UNKNOWN | Mode: UNKNOWN | Fault: UNKNOWN")
            return

        limits = ""
        if snapshot.minimum_power_mw is not None and snapshot.maximum_power_mw is not None:
            limits = f" | Limits: {snapshot.minimum_power_mw:g}-{snapshot.maximum_power_mw:g} mW"
        state["summary"].set(
            f"Connected | {snapshot.identity} | S/N {snapshot.serial_number}{limits}"
        )
        measured = self._format_power(snapshot.measured_power_mw)
        setpoint = self._format_power(snapshot.setpoint_mw)
        state["details"].set(
            f"Emission: {snapshot.emission} | Mode: {snapshot.modulation_source} | "
            f"Setpoint: {setpoint} | Measured: {measured} | Interlock: {snapshot.interlock} | "
            f"Laser fault: {snapshot.fault} | Controller fault: {snapshot.controller_fault} | "
            f"Temperature: {snapshot.baseplate_temperature}"
        )
        if not state["power"].get() and snapshot.setpoint_mw is not None:
            state["power"].set(f"{snapshot.setpoint_mw:g}")

    def _set_busy(self, name, busy):
        button_state = "disabled" if busy else "normal"
        for button in self.panels[name]["buttons"]:
            button.configure(state=button_state)

    @staticmethod
    def _format_power(value):
        return "Unavailable" if value is None else f"{value:g} mW"
