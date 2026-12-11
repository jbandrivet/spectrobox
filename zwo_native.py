import os
import sys
import logging
import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

try:
    import zwoasi as asi
    HAS_ZWOASI = True
except ImportError:
    HAS_ZWOASI = False

logger = logging.getLogger(__name__)

class ZwoNativeCamera(QThread):
    """
    Gestionnaire natif pour les caméras ZWO via le SDK officiel (zwoasi).
    Ce thread remplace l'appel à INDI pour la capture d'images.
    """
    new_image_sig = pyqtSignal(np.ndarray)
    error_sig = pyqtSignal(str)

    def __init__(self, lib_path="/usr/lib/aarch64-linux-gnu/libASICamera2.so"):
        super().__init__()
        self.lib_path = lib_path
        self._camera = None
        self.camera_id = 0
        self.exposure_ms = 1000
        self.gain = 100
        self._is_running = False
        self._initialized = False

    def initialize(self):
        try:
            if not HAS_ZWOASI:
                self.error_sig.emit("zwoasi n'est pas installé.")
                return False
            if getattr(asi, "zwolib", None) is None:
                if not os.path.exists(self.lib_path):
                    # Essayer le chemin standard x86_64 si on n'est pas sur Pi
                    self.lib_path = "/usr/lib/x86_64-linux-gnu/libASICamera2.so"
                asi.init(self.lib_path)
            
            num_cameras = asi.get_num_cameras()
            if num_cameras == 0:
                self.error_sig.emit("Aucune caméra ZWO détectée en USB.")
                return False

            # Prendre la première caméra par défaut
            self._camera = asi.Camera(self.camera_id)
            self._camera.set_image_type(asi.ASI_IMG_RAW16)
            self._initialized = True
            logger.info(f"Caméra ZWO Native initialisée : {self._camera.get_camera_property()['Name']}")
            return True

        except Exception as e:
            logger.error(f"Erreur d'initialisation du SDK ZWO : {e}")
            self.error_sig.emit(f"Erreur SDK ZWO : {e}")
            return False

    def set_exposure(self, exp_ms):
        self.exposure_ms = exp_ms

    def set_gain(self, gain):
        self.gain = gain

    def capture_single(self):
        """Lance une capture asynchrone dans le thread"""
        if self.isRunning():
            return
        if not self._initialized:
            if not self.initialize():
                return
        self.start()

    def run(self):
        if not self._camera:
            return
            
        try:
            # Configuration de la caméra avant la pose
            self._camera.set_control_value(asi.ASI_EXPOSURE, int(self.exposure_ms * 1000)) # en microsecondes
            self._camera.set_control_value(asi.ASI_GAIN, int(self.gain))
            
            # Capture de l'image
            logger.debug(f"ZWO: Démarrage de la pose ({self.exposure_ms} ms)")
            # capture() renvoie directement le tableau numpy (H, W) au format
            # et à la taille de la ROI courante (RAW16 → uint16)
            img_np = self._camera.capture()
            img_np = np.ascontiguousarray(img_np).copy()

            # Emission du signal pour l'UI SpectroBox
            self.new_image_sig.emit(img_np)
            logger.debug("ZWO: Image capturée et envoyée.")
            
        except Exception as e:
            logger.error(f"Erreur pendant la capture ZWO : {e}")
            self.error_sig.emit(f"Erreur capture ZWO : {e}")

