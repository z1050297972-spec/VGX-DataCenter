"""托管 Pika 工具和平台共用的固定布局与读取上限。"""

FPS = 30
POSE_NAMES = ("pika_l", "pika_r")
DEPTH_NAMES = ("pikaDepthCamera_l", "pikaDepthCamera_r")
COLOR_NAMES = (*DEPTH_NAMES, "pikaFisheyeCamera_l", "pikaFisheyeCamera_r")
HEIGHT, WIDTH = 480, 640
STATE_DIMS = ("x", "y", "z", "r00", "r10", "r20", "r01", "r11", "r21", "gripper_angle_rad")
PROVENANCE = "out/meta/conversion_provenance.json"
# 一小时的 30 fps 示教；长度和引用预算也限制数据量很小的异常输入。
MAX_EPISODES = 4096
MAX_EPISODE_NUMBER = 2**31 - 1
MAX_EPISODE_FRAMES = 108_000
MAX_CAMERA_REFERENCES = 10_000_000
MAX_HDF5_BYTES = 256 * 1024**2
MAX_PROVENANCE_BYTES = 4 * 1024**2
MAX_SCAN_RESULT_BYTES = 16 * 1024**2
CONFIG_BYTES = 1024**2
DIAGNOSTIC_TEXT = 256
