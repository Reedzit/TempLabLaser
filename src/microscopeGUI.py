import tkinter as tk
from tkinter import ttk
from instrumentManager import InstrumentInitialize
from src.gui_tabs import amplifierTab, hexapodTab, automationLaserTab, instrumentsTab, automationHexapodTab, automationManagementTab, rasteringTab, cameraControlTab#, sampleMappingTab
import os

# import pymeasure.instruments.srs.sr830 as lia

class MicroscopeGUI:
    instruments = InstrumentInitialize()
    hexapod = None

    def __init__(self, manager):

        def finish_closing():
            if self.AutomationThread is not None:
                self.AutomationThread.stop()
            if self.GraphingThread is not None:
                self.GraphingThread.stop()
            window.destroy()
            os._exit(0)

        def on_closing():
            if self._closing:
                return
            self._closing = True
            self.hexapodTabObject.close_covariance_mapping(finish_closing)

        self.AutomationThread = None
        self.GraphingThread = None
        self._closing = False
        self.covariance_mapping_active = False
        self.manager = manager

        # GUI global variables remain the same
        self.laser_gain = None
        self.file_path = None
        self.convergence_check = False
        self.step_count = 0
        self.laser_settings = None

        window = tk.Tk()
        window.geometry("1000x1000")
        window.title("Microscope GUI")

        # Create centered container frame with fixed size
        main_container = ttk.Frame(window)
        main_container.pack(expand=True)  # This centers the frame without making it expand

        # Create notebook with fixed size
        notebook = ttk.Notebook(main_container, width=1000, height=1000)
        notebook.pack(padx=20, pady=20)

        # Create frames for each tab
        laserAutomationFrame = ttk.Frame(notebook)
        hexapodAutomationFrame = ttk.Frame(notebook)
        generalAutomationFrame = ttk.Frame(notebook)
        rasteringFrame = ttk.Frame(notebook)
        cameraControlFrame = ttk.Frame(notebook)

        # Add frames to notebook
        notebook.add(laserAutomationFrame, text='Laser Automation')
        notebook.add(hexapodAutomationFrame, text='Hexapod Automation')
        notebook.add(generalAutomationFrame, text='Automation Finalization')
        notebook.add(rasteringFrame, text='Rastering')
        notebook.add(cameraControlFrame, text='Camera Control')

        # Create tab objects
        self.laserTabObject = automationLaserTab.AutomationTab(laserAutomationFrame, self.instruments, self)
        self.laserTabObject.manager = manager

        self.hexapodTabObject = automationHexapodTab.HexapodAutomationTab(hexapodAutomationFrame, self.instruments, self)
        
        self.automationTabObject = automationManagementTab.AutomationManagerTab(generalAutomationFrame, self.instruments, self)

        self.rasteringTabObject = rasteringTab.RasteringTab(rasteringFrame, self.instruments, self)

        self.cameraControlTabObject = cameraControlTab.CameraControlTab(cameraControlFrame, self.instruments, self)

        window.after(100, self.laserTabObject.schedule_automation_update)

        window.protocol("WM_DELETE_WINDOW", on_closing)
        window.mainloop()
    
