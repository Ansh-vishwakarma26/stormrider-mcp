import os
import unittest
from unittest.mock import patch

import reflex_act
import reflex_overlay as overlay


class OverlayTests(unittest.TestCase):
    def test_boxes_use_xywh(self):
        self.assertEqual(overlay.normalize_bbox([100, 200, 30, 40]), (100, 200, 130, 240))
        self.assertEqual(overlay.normalize_bbox([-20, 5, 10, 8]), (-20, 5, -10, 13))
        self.assertEqual(overlay.normalize_bbox({"left": 2, "top": 3, "right": 8, "bottom": 9}),
                         (2, 3, 8, 9))
        for box in (None, [], [1, 2, -3, 4], [1, 2, float("nan"), 4], {}):
            self.assertIsNone(overlay.normalize_bbox(box))

    def test_opt_in_and_delay(self):
        with patch.object(overlay, "IS_WINDOWS", True), patch.dict(os.environ, {}, clear=True):
            self.assertFalse(overlay.is_enabled())
            os.environ["REFLEX_OVERLAY"] = "1"
            self.assertTrue(overlay.is_enabled())
            os.environ["REFLEX_OVERLAY_DELAY_MS"] = "900"
            self.assertEqual(overlay.get_delay_ms(), 500)
            os.environ["REFLEX_OVERLAY_DELAY_MS"] = "invalid"
            self.assertEqual(overlay.get_delay_ms(), 150)
            os.environ["REFLEX_OVERLAY_DELAY_MS"] = "-1"
            self.assertEqual(overlay.get_delay_ms(), 0)

    def test_disabled_preview_never_starts_thread(self):
        with patch.object(overlay, "IS_WINDOWS", False), patch.object(overlay._overlay, "show") as show:
            self.assertFalse(overlay.show_target(10, 20))
            show.assert_not_called()

    def test_preview_failure_does_not_block_input(self):
        with patch.object(overlay, "show_target", side_effect=RuntimeError("unavailable")):
            reflex_act.preview_target(10, 20, [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
