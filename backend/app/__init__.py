
"""Local processing defaults: disable optional model runtime telemetry."""
import os

# Must be present before ONNX Runtime's native module is initialized.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
