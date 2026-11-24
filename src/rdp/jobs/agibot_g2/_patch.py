"""将实际 lite 与同级补包在私有目录配对；源数据的相机、统计和原集身份必须一致。"""

import hashlib
import json
import shutil
from dataclasses import asdict
from pathlib import Path

from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._io import reader
from rdp.jobs.agibot_g2._stage import Stage
from rdp.jobs.agibot_g2.evidence import InputGroup
from rdp.jobs.downloads._ingest_receipt import atomic_json

type Part = tuple[InputGroup, Path]


def combine(stage: Stage, base: Part, patch: Part) -> Path:
    """复制完整输入文件而非硬链接；原生补包检查只在成对的工作副本上运行。"""
    identity = json.dumps(
        [asdict(base[0]), asdict(patch[0]), stage.work.depth], default=str, sort_keys=True
    )
    slot = stage.work.private_root / ("input-pair-" + hashlib.sha256(identity.encode()).hexdigest())
    slot.mkdir(mode=0o700)
    for (_, source), name in ((base, "lite"), (patch, "lite_depth_patch")):
        for stamp in snapshot(source):
            relative = Path(stamp.relative)
            if any(p.startswith(".") and p != ".depth-skipped" for p in relative.parts):
                continue
            dest = slot / name / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            with reader(source / relative) as stream, dest.open("xb") as out:
                shutil.copyfileobj(stream, out)
    stage.invoke("patch", {"source": str(slot / "lite_depth_patch"), "depth": stage.work.depth})
    (slot / "lite_depth_patch" / ".depth-skipped").unlink(missing_ok=True)
    (slot / "lite" / ".depth-skipped").unlink(missing_ok=True)
    atomic_json(slot / "complete.json", identity)
    return slot / "lite"
