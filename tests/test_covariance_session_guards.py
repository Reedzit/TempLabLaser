import unittest
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.automationManager import AutomationManager
from src.gui_tabs.automationLaserTab import AutomationTab
from src.gui_tabs.automationManagementTab import AutomationManagerTab
from src.gui_tabs.cameraControlTab import CameraControlTab
from src.gui_tabs.rasteringTab import RasteringTab


class CovarianceSessionGuardTests(unittest.TestCase):
    def test_camera_handlers_have_no_side_effects_during_session(self):
        handlers = (
            'connect_camera', 'disconnect_camera', 'capture_frame', 'start_stream',
            'load_test_image', 'apply_exposure_time', 'apply_gain', 'apply_gamma',
            'apply_target_capture_fps', 'start_autofocus', 'start_focus_laser',
        )
        for name in handlers:
            with self.subTest(handler=name):
                tab = CameraControlTab.__new__(CameraControlTab)
                tab.main_gui = SimpleNamespace(covariance_mapping_active=True)
                tab.camera_manager = Mock()
                tab.update_status = Mock()
                tab.stop_stream = Mock()
                with patch('src.gui_tabs.cameraControlTab.tk.filedialog.askopenfilename') as dialog:
                    getattr(tab, name)()
                self.assertEqual([], tab.camera_manager.mock_calls)
                tab.update_status.assert_not_called()
                tab.stop_stream.assert_not_called()
                dialog.assert_not_called()

    def test_direct_camera_setting_is_guarded(self):
        tab = CameraControlTab.__new__(CameraControlTab)
        tab.main_gui = SimpleNamespace(covariance_mapping_active=True)
        setter = Mock()
        tab.apply_camera_setting(setter, 10)
        setter.assert_not_called()

    def test_focus_controls_stay_disabled_until_session_ends(self):
        tab = CameraControlTab.__new__(CameraControlTab)
        tab.main_gui = SimpleNamespace(covariance_mapping_active=True)
        tab.autofocus_running = False
        tab.focus_laser_running = False
        tab.autofocus_button = {}
        tab.focus_laser_button = {}
        tab.update_hexapod_command_controls(True)
        self.assertEqual('disabled', tab.autofocus_button['state'])
        self.assertEqual('disabled', tab.focus_laser_button['state'])
        tab.main_gui.covariance_mapping_active = False
        tab.update_hexapod_command_controls(True)
        self.assertEqual('normal', tab.autofocus_button['state'])
        self.assertEqual('normal', tab.focus_laser_button['state'])

    def test_raster_handlers_do_not_validate_or_access_devices_during_session(self):
        tab = RasteringTab.__new__(RasteringTab)
        tab.main_gui = SimpleNamespace(covariance_mapping_active=True)
        tab.validate_parameters = Mock()
        tab.get_hexapod = Mock()
        tab.start_raster_scan()
        tab.return_to_origin()
        tab.validate_parameters.assert_not_called()
        tab.get_hexapod.assert_not_called()
        self.assertFalse(hasattr(tab, 'scan_thread'))
        self.assertFalse(hasattr(tab, 'return_thread'))

    def test_automation_tabs_have_no_side_effects_during_session(self):
        management = AutomationManagerTab.__new__(AutomationManagerTab)
        management.main_gui = SimpleNamespace(covariance_mapping_active=True)
        management.manager = Mock()
        management.start_automation()
        management.runFocussingCycle()
        self.assertEqual([], management.manager.mock_calls)

        laser = AutomationTab.__new__(AutomationTab)
        laser.main_gui = management.main_gui
        laser.instruments = Mock()
        with patch('src.gui_tabs.automationLaserTab.os.makedirs') as mkdir:
            laser.begin_automation()
            laser.begin_automation(begin=True)
        mkdir.assert_not_called()
        self.assertEqual([], laser.instruments.mock_calls)

    def test_manager_session_guard_runs_before_any_setup(self):
        for name in ('beginAutomation', 'runFocussingCycle'):
            with self.subTest(handler=name):
                manager = AutomationManager.__new__(AutomationManager)
                manager.main_gui = SimpleNamespace(covariance_mapping_active=True)
                with patch('src.automationManager.threading.Thread') as thread:
                    getattr(manager, name)()
                thread.assert_not_called()
                self.assertFalse(hasattr(manager, 'automationThread'))

    def test_manager_refuses_duplicate_and_legacy_threads_before_setup(self):
        for name in ('beginAutomation', 'runFocussingCycle'):
            for attribute in ('automationThread', 'AutomationThread'):
                with self.subTest(handler=name, active_thread=attribute):
                    manager = AutomationManager.__new__(AutomationManager)
                    active = Mock()
                    active.is_alive.return_value = True
                    setattr(manager, attribute, active)
                    with patch('src.automationManager.threading.Thread') as thread:
                        getattr(manager, name)()
                    thread.assert_not_called()
                    active.join.assert_not_called()
                    self.assertIs(active, getattr(manager, attribute))

    def test_manager_retains_started_thread_and_allows_completed_thread(self):
        for name in ('beginAutomation', 'runFocussingCycle'):
            with self.subTest(handler=name):
                manager = AutomationManager.__new__(AutomationManager)
                manager.hexapod = Mock()
                manager.runAutomationCycle = Mock()
                manager.instruments = SimpleNamespace(workflow_lock=threading.Lock())
                manager.running = False
                manager.cancel_rotation = threading.Event()
                completed = Mock()
                completed.is_alive.return_value = False
                manager.automationThread = completed
                manager.AutomationThread = None
                with patch('src.workflowControl.threading.Thread') as thread:
                    getattr(manager, name)()
                attribute = 'AutomationThread' if name == 'beginAutomation' else 'automationThread'
                self.assertIs(thread.return_value, getattr(manager, attribute))
                thread.return_value.start.assert_called_once_with()
                self.assertTrue(manager.instruments.workflow_lock.locked())
                manager.runAutomationCycle.assert_not_called()
                self.assertEqual([], manager.hexapod.mock_calls)
                # Run the dispatched wrapper and verify the shared reservation is
                # released even when a workflow fails after dispatch.
                if name == 'beginAutomation':
                    thread.call_args.kwargs['target']()
                    manager.runAutomationCycle.assert_called_once_with(False, save_image=None)
                else:
                    with patch('src.automationManager.np.array', side_effect=RuntimeError('worker failed')):
                        with self.assertRaisesRegex(RuntimeError, 'worker failed'):
                            thread.call_args.kwargs['target']()
                self.assertFalse(manager.instruments.workflow_lock.locked())

    def test_return_to_origin_retains_started_thread_without_main_gui(self):
        tab = RasteringTab.__new__(RasteringTab)
        tab.instruments = SimpleNamespace(workflow_lock=threading.Lock())
        hexapod = Mock(ready_for_commands=True)
        tab.get_hexapod = Mock(return_value=hexapod)
        tab.progressText = Mock()
        with patch('src.workflowControl.threading.Thread') as thread:
            tab.return_to_origin()
        self.assertIs(thread.return_value, tab.return_thread)
        thread.return_value.start.assert_called_once_with()
        self.assertEqual([], hexapod.mock_calls)

    def test_missing_main_gui_preserves_camera_and_management_behavior(self):
        camera = CameraControlTab.__new__(CameraControlTab)
        camera.instruments = SimpleNamespace(workflow_lock=threading.Lock())
        camera.camera_manager = Mock()
        camera.camera_manager.capture_frame.return_value = None
        camera.update_status = Mock()
        camera.capture_frame()
        camera.camera_manager.capture_frame.assert_called_once_with()
        setter = Mock(return_value=(True, 'Applied'))
        camera.apply_camera_setting(setter, 10)
        setter.assert_called_once_with(10)

        management = AutomationManagerTab.__new__(AutomationManagerTab)
        management.manager = Mock()
        management.rotation_screenshots = Mock(get=lambda: False)
        management.main_gui = SimpleNamespace(cameraControlTabObject=Mock())
        management.start_automation()
        management.runFocussingCycle()
        management.manager.beginAutomation.assert_called_once_with(save_image=None)
        management.manager.runFocussingCycle.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
