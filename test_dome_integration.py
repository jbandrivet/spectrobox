import sys
import unittest
from pathlib import Path
from PyQt6.QtWidgets import QApplication

# Add directory to sys.path to import spectrobox modules
sys.path.insert(0, str(Path(__file__).parent))
from spectrobox_core import AppMode
from spectrobox_ui import SpectroBox

# We need a QApplication instance for PyQt widgets to initialize
app = QApplication.instance()
if not app:
    app = QApplication(sys.argv)

class TestDomeIntegration(unittest.TestCase):
    def setUp(self):
        self.window = SpectroBox()

    def test_dome_device_role_added(self):
        """Test that DOME was successfully added to DEVICE_ROLES and self.devices."""
        roles = [r[0] for r in self.window.DEVICE_ROLES]
        self.assertIn("DOME", roles)
        self.assertIn("DOME", self.window.devices)
        self.assertIsNotNone(self.window.devices["DOME"]["driver"])
        self.assertIsNotNone(self.window.devices["DOME"]["device"])
        self.assertIsNotNone(self.window.devices["DOME"]["led"])

    def test_dome_state_initialization(self):
        """Test that the Dome state variables are correctly initialized."""
        self.assertFalse(self.window.dome_sync_enabled)
        self.assertEqual(self.window.dome_azimuth, 0.0)
        self.assertEqual(self.window.dome_target_azimuth, 0.0)
        self.assertFalse(self.window.dome_shutter_open)
        self.assertEqual(self.window.dome_shutter_state, "Closed")
        self.assertEqual(self.window.dome_shutter_progress, 0)

    def test_get_telescope_azimuth(self):
        """Test the RA/Dec to Azimuth conversion logic."""
        az = self.window._get_telescope_azimuth()
        self.assertTrue(0.0 <= az <= 360.0)

    def test_manual_slew(self):
        """Test that manual slew commands set the target azimuth."""
        self.window.spin_manual_az.setValue(125.5)
        self.window._on_dome_manual_slew()
        self.assertEqual(self.window.dome_target_azimuth, 125.5)

    def test_shutter_controls(self):
        """Test that opening and closing the shutter changes the states."""
        self.window._open_dome_shutter()
        self.assertEqual(self.window.dome_shutter_state, "Opening")
        
        self.window.dome_shutter_state = "Open"
        self.window._close_dome_shutter()
        self.assertEqual(self.window.dome_shutter_state, "Closing")

    def test_dome_state_simulation_tick(self):
        """Test that a state tick updates positions and progress."""
        # 1. Test Azimuth slewing simulation
        self.window.dome_azimuth = 100.0
        self.window.dome_target_azimuth = 120.0
        
        self.window._update_dome_state()
        self.assertTrue(self.window.is_dome_slewing)
        self.assertEqual(self.window.dome_azimuth, 108.0) # Slews by 8 degrees per tick

        # 2. Test Shutter progress simulation
        self.window.dome_shutter_state = "Opening"
        self.window.dome_shutter_progress = 20
        self.window._update_dome_state()
        self.assertEqual(self.window.dome_shutter_progress, 40)

if __name__ == "__main__":
    unittest.main()
