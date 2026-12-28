"""Platform-independent behavior layer: kinematics, Bézier trajectories, and Wubi encoding."""

from .kinematics import Kinematics, KinematicsRecorder, DEFAULT_KINEMATICS
from .bezier import generate_motion_path, generate_mouse_path
from .wubi import WubiEncoder, register_wubi_override, segment_text

__all__ = [
    "Kinematics",
    "KinematicsRecorder",
    "DEFAULT_KINEMATICS",
    "generate_mouse_path",
    "generate_motion_path",
    "WubiEncoder",
    "register_wubi_override",
    "segment_text",
]
