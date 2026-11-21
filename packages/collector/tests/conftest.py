import os

# Run Qt without a display so tests work headless, including in CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
