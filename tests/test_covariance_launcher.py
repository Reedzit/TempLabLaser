import threading
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.gui_tabs.automationHexapodTab import HexapodAutomationTab
from src.cameraManager import CameraManager


class CovarianceLauncherTests(unittest.TestCase):
    def setUp(self):
        self.tab = HexapodAutomationTab.__new__(HexapodAutomationTab)
        self.root = Mock()
        self.root.grab_current.return_value = None
        self.tab.parent = Mock()
        self.tab.parent.winfo_toplevel.return_value = self.root
        self.tab.hexapod = SimpleNamespace(
            ssh_API=SimpleNamespace(ssh_obj=SimpleNamespace(connected=True)),
            ready_for_commands=True,
        )
        self.camera = SimpleNamespace(camera=object(), capture_running=False, capture_thread=None)
        self.camera_tab = SimpleNamespace(camera_manager=self.camera, stop_stream=Mock())
        self.tab.main_gui = SimpleNamespace(
            cameraControlTabObject=self.camera_tab, covariance_mapping_active=False,
            rasteringTabObject=SimpleNamespace(scan_running=False),
            automationTabObject=SimpleNamespace(manager=SimpleNamespace()),
        )
        self.tab.instruments = SimpleNamespace(automation_running=False, workflow_lock=threading.Lock())
        self.tab._mapping_lock = threading.Lock()
        self.tab._covariance_popup = None
        self.tab._center_finder_popup = None
        self.tab.update_command_controls = Mock()
        self.popup = Mock()
        self.popup.winfo_exists.return_value = True
        self.launch = self.enterContext(patch(
            "src.utilities.covarianceMappingGUI.launch_covariance_mapping_popup", return_value=self.popup))
        self.errors = self.enterContext(patch("src.gui_tabs.automationHexapodTab.messagebox.showerror"))

    def test_launch_borrows_devices_and_reserves_modal_session(self):
        self.assertIs(self.tab.open_covariance_mapping(), self.popup)
        self.launch.assert_called_once_with(
            parent=self.root, hexapod=self.tab.hexapod, camera_manager=self.camera,
            workflow_lock=self.tab._mapping_lock)
        self.camera_tab.stop_stream.assert_called_once()
        self.popup.grab_set.assert_called_once()
        self.assertTrue(self.tab.main_gui.covariance_mapping_active)
        self.assertTrue(self.tab.instruments.workflow_lock.locked())
        self.errors.assert_not_called()

    def test_launch_reuses_existing_window(self):
        self.tab._covariance_popup = self.popup
        self.tab.open_covariance_mapping()
        self.popup.lift.assert_called_once()
        self.launch.assert_not_called()
        self.camera_tab.stop_stream.assert_not_called()

    def test_disconnected_devices_do_not_create_owned_connections(self):
        for device in ("stage", "camera"):
            with self.subTest(device=device):
                self.tab.hexapod.ssh_API.ssh_obj.connected = device != "stage"
                self.camera.camera = None if device == "camera" else object()
                self.tab.open_covariance_mapping()
        self.assertEqual(self.errors.call_count, 2)
        self.launch.assert_not_called()

    def test_busy_workflows_block_launch_even_when_stage_is_ready(self):
        for owner, name, value in (
            (self.tab.main_gui.rasteringTabObject, "scan_running", True),
            (self.camera_tab, "autofocus_running", True),
            (self.camera_tab, "focus_laser_running", True),
            (self.tab.instruments, "automation_running", True),
            (self.tab.main_gui.automationTabObject.manager, "automationThread", Mock(is_alive=lambda: True)),
            (self.tab.main_gui.rasteringTabObject, "return_thread", Mock(is_alive=lambda: True)),
            (self.tab, "_center_finder_popup", self.popup),
        ):
            with self.subTest(name=name):
                setattr(owner, name, value)
                self.tab.open_covariance_mapping()
                setattr(owner, name, None)
        self.assertEqual(self.errors.call_count, 7)
        self.launch.assert_not_called()

    def test_still_running_preview_blocks_launch(self):
        self.camera.capture_running = True
        self.tab.open_covariance_mapping()
        self.launch.assert_not_called()
        self.assertFalse(self.tab.main_gui.covariance_mapping_active)

    def test_slow_preview_stop_keeps_thread_visible_for_handoff(self):
        camera = CameraManager()
        worker = Mock()
        worker.is_alive.return_value = True
        camera.capture_thread = worker
        camera.capture_running = True
        camera.stop_capture()
        worker.join.assert_called_once_with(timeout=1.0)
        self.assertIs(camera.capture_thread, worker)
        self.assertFalse(camera.start_capture())
        worker.is_alive.return_value = False
        camera.stop_capture()
        self.assertIsNone(camera.capture_thread)

    def test_destroy_of_popup_only_releases_session(self):
        self.tab.open_covariance_mapping()
        released = self.popup.bind.call_args.args[1]
        released(SimpleNamespace(widget=object()))
        self.assertTrue(self.tab.main_gui.covariance_mapping_active)
        self.assertTrue(self.tab.instruments.workflow_lock.locked())
        released(SimpleNamespace(widget=self.popup))
        self.assertFalse(self.tab.main_gui.covariance_mapping_active)
        self.assertIsNone(self.tab._covariance_popup)
        self.assertFalse(self.tab.instruments.workflow_lock.locked())

    def test_launch_failure_releases_session(self):
        self.launch.side_effect = RuntimeError("window failed")
        self.tab.open_covariance_mapping()
        self.assertFalse(self.tab.main_gui.covariance_mapping_active)
        self.assertIsNone(self.tab._covariance_popup)
        self.errors.assert_called_once()
        self.assertFalse(self.tab.instruments.workflow_lock.locked())

    def test_instrument_reservation_blocks_mapping_launch(self):
        self.tab.instruments.workflow_lock.acquire()
        self.tab.open_covariance_mapping()
        self.launch.assert_not_called()
        self.errors.assert_called_once()
        self.assertTrue(self.tab.instruments.workflow_lock.locked())
        self.assertFalse(self.tab.main_gui.covariance_mapping_active)

    def test_main_commands_blocked_for_entire_mapping_session(self):
        self.tab.main_gui.covariance_mapping_active = True
        command = Mock()
        self.tab.run_hexapod_command(command)
        with patch("src.gui_tabs.automationHexapodTab.launch_center_finder_popup") as center:
            self.tab.open_center_finder()
        command.assert_not_called()
        center.assert_not_called()

    def test_main_close_waits_for_mapping_cleanup(self):
        self.tab._covariance_popup = self.popup
        done = Mock()
        self.tab.close_covariance_mapping(done)
        self.popup._on_close.assert_called_once()
        done.assert_not_called()
        wait = self.tab.parent.after.call_args.args[1]
        wait()
        done.assert_not_called()
        self.popup.winfo_exists.return_value = False
        wait()
        done.assert_called_once()

    def test_main_close_without_mapping_is_immediate(self):
        done = Mock()
        self.tab.close_covariance_mapping(done)
        done.assert_called_once()


class CovarianceLauncherTkTests(unittest.TestCase):
    def test_automation_tab_button_opens_one_borrowed_modal_popup(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        parent = tk.Frame(root)
        parent.pack()
        camera = SimpleNamespace(camera=object(), capture_running=False, capture_thread=None)
        camera_tab = SimpleNamespace(camera_manager=camera, stop_stream=Mock(),
                                     update_hexapod_command_controls=Mock())
        main_gui = SimpleNamespace(cameraControlTabObject=camera_tab, covariance_mapping_active=False)
        instruments = SimpleNamespace(automation_running=False, workflow_lock=threading.Lock())
        # Drive readiness explicitly instead of leaving the tab's recurring
        # status timer attached to a root destroyed by this test.
        with patch.object(tk.Label, "after"):
            tab = HexapodAutomationTab(parent, instruments, main_gui)
        tab.hexapod = SimpleNamespace(
            ssh_API=SimpleNamespace(ssh_obj=SimpleNamespace(connected=True)),
            ready_for_commands=True, position=None,
        )
        tab.update_command_controls(True, True)
        self.assertEqual(tab.covarianceMappingButton.cget("text"), "Covariance Mapping...")
        tab.covarianceMappingButton.invoke()
        root.update()
        popup = tab._covariance_popup
        self.assertIsNotNone(popup)
        self.assertIs(popup.hexapod, tab.hexapod)
        self.assertIs(popup.camera_manager, camera)
        self.assertIs(root.grab_current(), popup)
        self.assertEqual(str(tab.manualRotationButton.cget("state")), "disabled")
        self.assertIs(tab.open_covariance_mapping(), popup)
        done = Mock()
        tab.close_covariance_mapping(done)
        deadline = time.monotonic() + 5
        while not done.called:
            root.update()
            if time.monotonic() > deadline:
                self.fail("Popup cleanup did not complete")
            time.sleep(.01)
        self.assertFalse(main_gui.covariance_mapping_active)
        self.assertIsNone(tab._covariance_popup)
        self.assertFalse(instruments.workflow_lock.locked())


if __name__ == "__main__":
    unittest.main()
