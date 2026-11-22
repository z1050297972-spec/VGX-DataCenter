"""仅在真实工具解释器的临时沙箱内重排微型源，构造段中静止与尾部静止两个反例。"""

import json
import runpy
import sys
from importlib import import_module
from pathlib import Path


def _arrange(root: Path, order: list[int], writer_path: Path) -> None:
    """同步重排传感器列和视频内容，时间轴及坐标列保持连续。"""
    pq = import_module("pyarrow.parquet")
    av = import_module("av")
    file = next(root.rglob("*.parquet"))
    table = pq.read_table(file)
    for name in ("action", "observation.state"):
        col = table.column_names.index(name)
        table = table.set_column(col, table.schema.field(col), table[name].take(order))
    pq.write_table(table, file)
    writer = runpy.run_path(str(writer_path))["_write_synthetic_mp4"]
    for video in root.rglob("*.mp4"):
        with av.open(str(video)) as stream:
            frames = [frame.to_ndarray(format="rgb24") for frame in stream.decode(video=0)]
        writer(video, [frames[i] for i in order])
    file = root / "meta/info.json"
    info = json.loads(file.read_bytes())
    for field in ("key_frame", "take_over", "instruction_segments"):
        info.pop(field)
    file.write_text(json.dumps(info))


if __name__ == "__main__":
    _arrange(Path(sys.argv[1]), list(reversed(range(160))), Path(sys.argv[3]))
    _arrange(Path(sys.argv[2]), list(range(140, 160)) + list(range(140)), Path(sys.argv[3]))
