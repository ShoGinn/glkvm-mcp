from __future__ import annotations

import unittest

import onnxruntime
from PIL import Image

from glkvm_mcp.vision import Engine


class OcrRuntimeSmokeTests(unittest.TestCase):
    def test_bundled_ocr_models_run_on_a_deterministic_blank_frame(self) -> None:
        onnxruntime.disable_telemetry_events()
        detections, elapsed_ms = Engine().run(Image.new("RGB", (640, 240), "white"))

        self.assertEqual(detections, [])
        self.assertGreaterEqual(elapsed_ms, 0)


if __name__ == "__main__":
    unittest.main()
