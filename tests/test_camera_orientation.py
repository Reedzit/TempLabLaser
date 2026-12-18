import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from src.cameraManager import CameraManager


class CameraOrientationTests(unittest.TestCase):
    def test_loaded_image_is_flipped_once_and_retains_bgr_channels(self):
        image = np.arange(4 * 5 * 3, dtype=np.uint8).reshape(4, 5, 3)
        camera = CameraManager()
        with patch("src.cameraManager.cv2.imread", return_value=image):
            self.assertTrue(camera.load_test_image("test.png"))

        expected = image[::-1]
        np.testing.assert_array_equal(camera.get_latest_frame(), expected)
        for _ in range(2):
            np.testing.assert_array_equal(camera.capture_frame(), expected)
        np.testing.assert_array_equal(image[0], np.arange(15).reshape(5, 3))

    def test_camera_frames_are_flipped_before_publication_and_rgb_conversion(self):
        for shape in ((4, 5, 3), (4, 5)):
            with self.subTest(shape=shape):
                image = np.arange(np.prod(shape), dtype=np.uint8).reshape(shape)
                raw = Mock()
                raw.convert.return_value = raw
                raw.get_numpy_array.return_value = image
                stream = Mock()
                stream.get_image.return_value = raw
                camera = CameraManager()
                camera.camera = SimpleNamespace(data_stream=[stream])

                expected = image[::-1, :, ::-1] if image.ndim == 3 else image[::-1]
                for _ in range(2):
                    np.testing.assert_array_equal(camera.capture_frame(), expected)
                    np.testing.assert_array_equal(camera.get_latest_frame(), expected)


if __name__ == "__main__":
    unittest.main()
