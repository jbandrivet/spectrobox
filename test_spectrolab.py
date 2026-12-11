#!/usr/bin/env python3
import sys
import unittest
import numpy as np
from pathlib import Path

# Add directory to sys.path to import astrobox
sys.path.insert(0, str(Path(__file__).parent))

import spectrobox_core as spectrobox
from spectrobox_core import (
    PIDConfig,
    HighFiSimulators,
    SlitDetector,
    NasaImageLoader,
    FocusState,
)

class TestSpectroLabLogic(unittest.TestCase):

    def test_pid_config(self):
        """Test the PIDConfig initialization and validation."""
        pid = PIDConfig(kp=1.5, ki=0.1, kd=0.2)
        self.assertEqual(pid.kp, 1.5)
        self.assertEqual(pid.ki, 0.1)
        self.assertEqual(pid.kd, 0.2)

    def test_focus_state(self):
        """Test FocusState model and range logic."""
        fs = FocusState()
        self.assertEqual(fs.position, 25000)
        self.assertAlmostEqual(fs.error, 0.0)
        
        # Change position
        fs.set_position(27000)
        self.assertEqual(fs.position, 27000)
        # error = (27000 - 25000) / 5000 = 2000 / 5000 = 0.4
        self.assertAlmostEqual(fs.error, 0.4)

    def test_generate_star_field(self):
        """Test synthetic star field generation."""
        img = HighFiSimulators.generate_star_field(h=100, w=150)
        self.assertEqual(img.shape, (100, 150))
        self.assertEqual(img.dtype, np.float32)
        self.assertTrue((img >= 0).all())
        self.assertTrue((img <= 65535).all())

    def test_generate_2d_spectrum(self):
        """Test synthetic 2D spectrum generation."""
        img = HighFiSimulators.generate_2d_spectrum(h=50, w=100)
        self.assertEqual(img.shape, (50, 100))
        self.assertEqual(img.dtype, np.float32)
        self.assertTrue((img >= 0).all())

    def test_measure_fwhm(self):
        """Test FWHM measurement on a synthetic star."""
        # 1. Blank image should return None
        blank = np.zeros((100, 100), dtype=np.float32)
        self.assertIsNone(HighFiSimulators.measure_fwhm(blank))

        # 2. Perfect Gaussian star at center
        h, w = 100, 100
        yy, xx = np.indices((h, w))
        cx, cy = 50, 50
        amp = 40000.0
        sigma = 5.0  # FWHM = 2.355 * sigma = 11.775
        star_img = amp * np.exp(-((xx - cx)**2 + (yy - cy)**2) / (2 * sigma**2))
        star_img = star_img.astype(np.float32)
        
        fwhm = HighFiSimulators.measure_fwhm(star_img)
        self.assertIsNotNone(fwhm)
        # Measured FWHM along X axis at cy=50
        # Should be approximately 11-13 pixels
        self.assertGreater(fwhm, 8.0)
        self.assertLess(fwhm, 15.0)

    def test_shift_image(self):
        """Test image shifting behavior."""
        # Create a single bright pixel
        img = np.zeros((10, 10), dtype=np.float32)
        img[5, 5] = 1000.0
        
        # Shift right by 2 pixels, down by 1 pixel
        # Note: dx is cols (X), dy is rows (Y)
        shifted = HighFiSimulators.shift_image(img, dx_px=2, dy_px=1)
        self.assertEqual(shifted.shape, (10, 10))
        self.assertAlmostEqual(shifted[6, 7], 1000.0)
        self.assertAlmostEqual(shifted[5, 5], 0.0)

    def test_apply_slit_overlay(self):
        """Test overlaying a dark physical slit."""
        # Uniform bright image
        img = np.ones((100, 100), dtype=np.float32) * 1000.0
        
        # Apply vertical slit in the middle (cx=50, width=4)
        slit_img = HighFiSimulators.apply_slit_overlay(
            img, cx=50, cy=50, angle_deg=0.0, length_px=80, width_px=4, transmission=0.1
        )
        
        # Check inside slit (middle, within length 80)
        # At x=50, y=50, it should be attenuated to 10%
        self.assertAlmostEqual(slit_img[50, 50], 100.0)
        # Outside slit length (e.g. y=5, x=50)
        self.assertAlmostEqual(slit_img[5, 50], 1000.0)
        # Outside slit width (e.g. y=50, x=30)
        self.assertAlmostEqual(slit_img[50, 30], 1000.0)

    def test_slit_detection(self):
        """Test detecting a vertical slit using SlitDetector."""
        if not spectrobox.HAS_SKIMAGE:
            self.skipTest("scikit-image is not installed, skipping slit detection test.")
            
        # Create image with a prominent vertical slit at center
        base_img = np.ones((200, 200), dtype=np.float32) * 50000.0
        # Add some random background noise
        base_img += np.random.normal(0, 1000.0, base_img.shape)
        base_img = np.clip(base_img, 0, 65535)
        
        # Apply a long dark vertical slit at cx=100
        slit_img = HighFiSimulators.apply_slit_overlay(
            base_img, cx=100, cy=100, angle_deg=0.0, length_px=180, width_px=6, transmission=0.05
        )
        
        result = SlitDetector.detect(slit_img, min_length=50, max_gap=5, threshold=10, blur_sigma=2.0)
        self.assertTrue(result.found, f"Slit detection failed: {result.error}")
        self.assertEqual(result.orientation, "verticale")
        self.assertAlmostEqual(result.cx, 100.0, delta=5.0)

    def test_nasa_image_loader_cache(self):
        """Test NASA Image Loader cache hits and LRU limit."""
        # Mock classmethod _download to avoid actual network calls
        original_download = NasaImageLoader._download
        dummy_img = np.zeros((10, 10), dtype=np.float32)
        NasaImageLoader._download = classmethod(lambda cls, ra_deg, dec_deg, radius_deg, survey: dummy_img)

        try:
            # Clean cache first
            with NasaImageLoader._lock:
                NasaImageLoader._cache.clear()
                
            # Call load multiple times with same coordinates
            img1 = NasaImageLoader.load(ra_deg=10.0, dec_deg=20.0, survey="DSS2 Red")
            img2 = NasaImageLoader.load(ra_deg=10.0, dec_deg=20.0, survey="DSS2 Red")
            
            np.testing.assert_array_equal(img1, img2)
            
            # Verify cache contains 1 entry
            with NasaImageLoader._lock:
                self.assertEqual(len(NasaImageLoader._cache), 1)
                
            # Fill cache past the limit (NASA_CACHE_MAX is 32)
            for i in range(40):
                NasaImageLoader.load(ra_deg=float(i), dec_deg=20.0, survey="DSS2 Red")
                
            # Verify cache size is capped at 32
            with NasaImageLoader._lock:
                self.assertEqual(len(NasaImageLoader._cache), 32)
        finally:
            # Restore original _download
            NasaImageLoader._download = original_download

if __name__ == "__main__":
    unittest.main()
