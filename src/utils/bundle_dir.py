import sys
import os

if getattr(sys, "frozen", False):
    BUNDLE_DIR = os.path.dirname(sys.executable)
else:
    BUNDLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")

APP_ICON_PATH = os.path.join(BUNDLE_DIR, "resources", "velide.ico")
