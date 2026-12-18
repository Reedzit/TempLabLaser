import unittest
from unittest.mock import Mock, patch

from src.cameraManager import CameraManager


class CameraAcquisitionTimeoutTests(unittest.TestCase):
    def test_rotation_capture_times_out_waiting_for_live_capture_lock(self):
        manager = CameraManager()
        with patch.object(manager, "_camera_read_lock") as lock:
            lock.acquire.return_value = False
            with self.assertRaisesRegex(RuntimeError, "Timed out waiting for camera acquisition"):
                manager.capture_rotation_frame()
            lock.acquire.assert_called_once_with(timeout=3.0)
            lock.release.assert_not_called()

    def test_sdk_acquisition_uses_timeout_and_releases_lock_after_missing_frame(self):
        manager = CameraManager()
        stream = Mock()
        stream.get_image.return_value = None
        manager.camera = Mock(data_stream=[stream])

        with self.assertRaisesRegex(RuntimeError, "No camera image received"):
            manager.capture_rotation_frame()

        stream.get_image.assert_called_once_with(timeout=1000)
        self.assertFalse(manager._camera_read_lock.locked())


if __name__ == "__main__":
    unittest.main()
