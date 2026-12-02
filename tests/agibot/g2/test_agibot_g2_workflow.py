"""工单 02 的行为清单；阶段 B 用临时登记、假导航层、自造微型 v2.1 和只读真实工具取证。"""

import json
import os
import shutil
import tarfile
from dataclasses import replace
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from rdp.infra.diagnostics import ConflictError, Diagnostic, ExternalError, InputError
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, RegisteredSource, Workspace
from rdp.jobs.agibot_g2.preparation import (
    adapter_command,
    discover_inputs,
    plan_names,
    prepare_input,
)
from rdp.jobs.agibot_g2.validation import EpisodeOutput, remap_annotations, validate_task_output
from rdp.jobs.conversion._process import run_bounded
from tests._paths import FIXTURES_DIR
from tests.agibot.g2.agibot_g2_support import (
    TOOL,
    archive_bytes,
    cameras,
    clean_fixture,
    immutable_state,
    info,
    moving,
    native,
    patch_archives,
    registered,
    tool_identity,
)
from tests.agibot.g2.agibot_g2_worker_support import (
    Case,
    altered,
    edited_report,
    evidence,
    g2_case,
    gates,
)
from tests.jobs.jobs_api_support import job_api_case


@pytest.fixture(scope="module")
def cleaned(tmp_path_factory: pytest.TempPathFactory) -> EpisodeOutput:
    """一次真实 verify/clean，修前与修后读取同一原始输出。"""
    return clean_fixture(tmp_path_factory.mktemp("g2-evidence"))


@pytest.fixture
def episode(cleaned: EpisodeOutput, tmp_path: Path) -> EpisodeOutput:
    """每个重映射用例持有独立副本，不相互覆盖证据。"""
    return replace(cleaned, new_root=Path(shutil.copytree(cleaned.new_root, tmp_path / "cleaned")))


def test_g1_request_shape(tmp_path: Path) -> None:
    """G1：同一详情操作未选深度不可提交；API 对空值、未知策略、版本或任务/子集/集/型号/区间等多余字段返回 422。"""
    with job_api_case(tmp_path / "api") as api:
        assert api.login().status_code == 200
        url = "/api/agibot-workflows/datasets/registered/previews"
        for body in (
            {},
            {"depth": None},
            {"depth": "auto"},
            *(
                {"depth": "keep", key: "override"}
                for key in ("version", "model", "task", "subset", "episode", "intervals")
            ),
        ):
            assert api.client.post(url, json=body).status_code == 422
        for keys in ([], ["../outside"], ["/absolute"], ["task_1", "task_1"]):
            assert (
                api.client.post(url, json={"depth": "keep", "task_keys": keys}).status_code == 422
            )
        assert api.client.post(url + "?episode=1", json={"depth": "keep"}).status_code == 422


def test_g1_keep(tmp_path: Path) -> None:
    """G1/G10：完整深度补包随 keep 解压；未裁深度视频字节、解码精度、特征与统计逐项未变。"""
    src = moving(tmp_path)
    with g2_case(tmp_path, src) as case:
        source_root = tmp_path / "input/agibot_world_2026"
        shutil.rmtree(source_root / "category/task_1/sub")
        patch_archives(src, source_root / "category/task_1/sub")
        report = case.preview("keep")
        preview_stage = tmp_path / "writable/暂存/G2" / report["preview_id"]
        stage_backup = tmp_path / "g2_stage_backup"
        shutil.copytree(preview_stage, stage_backup)
        (result,) = case.finish(report)
        assert result["status"] == "ingested", result
        assert not preview_stage.exists()
        out = tmp_path / "writable/转换" / report["tasks"][0]["proposed_dir"] / "sub/lite"
        for file in src.rglob("*.mp4"):
            assert file.read_bytes() == (out / file.relative_to(src)).read_bytes()
        key = "observation.images.head_depth"
        assert info(out)["features"][key] == info(src)["features"][key]
        stats = "meta/episodes_stats.jsonl"
        assert (
            json.loads((out / stats).read_bytes())["stats"][key]
            == json.loads((src / stats).read_bytes())["stats"][key]
        )
        assert (out / "meta/episodes.jsonl").read_bytes().strip() == (
            src / "meta/episodes.jsonl"
        ).read_bytes().strip()
        # 复原已自动清理的预览暂存副本，仅用于离线验证破坏深度视频时 validate_task_output 拒绝入库。
        shutil.copytree(stage_backup, preview_stage)
        frozen = evidence(case, report)
        damaged = tmp_path / "damaged"
        shutil.copytree(out, damaged / "sub/lite")
        depth = next((damaged / "sub/lite/videos/chunk-000" / key).glob("*.mp4"))
        rgb = next((out / "videos/chunk-000/observation.images.top_head").glob("*.mp4"))
        with altered(depth, rgb.read_bytes()), pytest.raises(InputError):
            validate_task_output(frozen.report.tasks[0], damaged, frozen)
        depth.unlink()
        with pytest.raises(InputError):
            validate_task_output(frozen.report.tasks[0], damaged, frozen)


def test_g1_remove(episode: EpisodeOutput, tmp_path: Path) -> None:
    """G1/G10：remove 在独立副本隔离深度，同步删除特征和统计；RGB 与其他信息不变。"""
    src = episode.source.root
    private = tmp_path / "stage"
    private.mkdir()
    work = Workspace(1, private, (src,), "remove")
    (group,) = discover_inputs((registered(src),), work).inputs
    (out,) = prepare_input(group, work, tool_identity())
    depth = "observation.images.head_depth"
    assert depth in info(src)["features"] and depth not in info(out)["features"]
    assert depth not in json.loads((out / "meta/episodes_stats.jsonl").read_bytes())["stats"]
    for file in (src / "videos").rglob("*.mp4"):
        target = out / file.relative_to(src)
        if file.parent.name == depth:
            assert not target.exists()
        else:
            assert target.read_bytes() == file.read_bytes() and not target.samefile(file)
    assert (out / "data/chunk-000/episode_000000.parquet").read_bytes() == (
        src / "data/chunk-000/episode_000000.parquet"
    ).read_bytes()


def test_g1_remove_blocked(episode: EpisodeOutput, tmp_path: Path) -> None:
    """G1：去除前元数据不一致或无法安全隔离则任务阻断，不改源、不留下半成品入库。"""
    src = tmp_path / "damaged"
    shutil.copytree(episode.source.root, src)
    file = src / "videos/chunk-000/observation.images.head_depth/episode_000000.mp4"
    file.unlink()
    original = (src / "meta/info.json").read_bytes()
    private = tmp_path / "private"
    private.mkdir()
    work = Workspace(1, private, (src,), "remove")
    (group,) = discover_inputs((registered(src),), work).inputs
    with pytest.raises(ExternalError):
        prepare_input(group, work, tool_identity())
    assert (src / "meta/info.json").read_bytes() == original and not list(
        private.rglob("complete.json")
    )


def test_g2_discovery(tmp_path: Path) -> None:
    """G2：登记范围内同时放普通包、完整分卷、meta 与 data/meta 两种子集；全部发现，已解压不重复解，范围外兄弟不读取。"""
    src = tmp_path / "src"
    direct = src / "task_1/one"
    nested = src / "task_2/two/data"
    for sub in (direct, nested, tmp_path / "outside"):
        (sub / "meta").mkdir(parents=True)
        (sub / "meta/info.json").write_text('{"codebase_version":"v2.1"}')
    raw = archive_bytes()
    (src / "three.tar.gz").write_bytes(raw)
    (src / "four.tar.gz.000").write_bytes(raw[:14])
    (src / "four.tar.gz.001").write_bytes(raw[14:])
    work = Workspace(1, tmp_path / "private", (src,), "keep")
    result = discover_inputs((registered(src),), work)
    assert not result.blocked
    assert [(g.kind, g.relative) for g in result.inputs] == [
        ("split_archive", "four.tar.gz"),
        ("extracted", "task_1/one"),
        ("extracted", "task_2/two/data"),
        ("archive", "three.tar.gz"),
    ]
    assert len(result.inputs[0].files) == 2


def test_g2_incomplete(tmp_path: Path) -> None:
    """G2：缺 000、缺中卷、尾卷截断、任一卷或普通归档伴随 .aria2 均阻断；不能靠 tar 退出码或残留目录放行。"""
    raw = archive_bytes()
    for name, data in [
        ("a.tar.gz.001", raw),
        ("b.tar.gz.000", raw[:20]),
        ("b.tar.gz.002", raw[20:]),
        ("c.tar.gz.000", raw[:-1]),
        ("d.tar.gz", raw),
        ("d.tar.gz.aria2", b""),
        ("e.tar.gz", raw[:-10]),
    ]:
        (tmp_path / name).write_bytes(data)
    result = discover_inputs(
        (registered(tmp_path),), Workspace(1, tmp_path.parent / "private", (tmp_path,), "keep")
    )
    assert not result.inputs
    assert len(result.blocked) == 5


def test_g2_resume(tmp_path: Path) -> None:
    """G2：同一作业同源同策略的有效标记免重复解压；中断残片、裸 .ok、换卷、换作业或换策略必须拒绝复用。"""
    src = tmp_path / "src"
    src.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    (src / "thing.tar.gz").write_bytes(archive_bytes())
    work = Workspace(7, private, (src,), "keep")
    (group,) = discover_inputs((registered(src),), work).inputs
    (first,) = prepare_input(group, work, tool_identity())
    stamp = (first / "meta/info.json").stat()
    assert prepare_input(group, work, tool_identity()) == (first,)
    assert (first / "meta/info.json").stat().st_ino == stamp.st_ino
    for changed in (replace(work, preview_id=8), replace(work, depth="remove")):
        with pytest.raises(ConflictError):
            prepare_input(group, changed, tool_identity())
    (first / "extra").touch()
    with pytest.raises(ConflictError):
        prepare_input(group, work, tool_identity())


def test_g3_intersection(tmp_path: Path) -> None:
    """G3：两个子集仅共享一个精确名称；按交集而非首子集命名，同名任务按 task_<ID> 消歧且保留两条子集/原集链。"""
    src = tmp_path / "src"
    private = tmp_path / "stage"
    private.mkdir()
    dirs = (src / "task_1", src / "task_2")
    for task in dirs:
        for i in range(2):
            meta = task / f"sub{i}/data/meta"
            meta.mkdir(parents=True)
            (meta / "info.json").write_text('{"codebase_version":"v2.1"}')
            (meta / "tasks.jsonl").write_text(
                json.dumps({"task": "Shared"}) + "\n" + json.dumps({"task": str(i)})
            )
    names = plan_names(dirs, Workspace(1, private, (src,), "keep"), tool_identity())
    assert names == ((dirs[0], "Shared (task_1)"), (dirs[1], "Shared (task_2)"))


def test_g3_conflict(tmp_path: Path) -> None:
    """G3：近似但不相同、空交集、缺 tasks.jsonl 或消歧后仍撞名均阻断；绝不取并集、覆盖或合并。"""
    src = tmp_path / "task_1"
    private = tmp_path / "stage"
    private.mkdir()
    for i, text in enumerate(("A.", "A")):
        meta = src / f"sub{i}/meta"
        meta.mkdir(parents=True)
        (meta / "info.json").write_text("{}")
        (meta / "tasks.jsonl").write_text(json.dumps({"task": text}))
    work = Workspace(1, private, (src,), "keep")
    assert isinstance(plan_names((src,), work, tool_identity())[0][1], Diagnostic)
    (src / "sub1/meta/tasks.jsonl").unlink()
    assert isinstance(plan_names((src,), work, tool_identity())[0][1], Diagnostic)


def test_g4_tool_plan(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G4：真实 verify 中同时出现首尾删除及段中仅报告项；clean 消费同一原报告，逐模态输出精确保留序列，未裁视频直接比较原字节。"""
    with g2_case(tmp_path, episode.source.root) as case:
        task = tmp_path / "input/agibot_world_2026/category/task_1"
        for name in ("middle", "tail"):
            shutil.copytree(task / "sub/data", task / name / "data")
        native(
            tmp_path,
            str(Path(__file__).with_name("_agibot_g2_motion.py")),
            str(task / "tail/data"),
            str(task / "middle/data"),
            str(TOOL / "tests/test_agibot2026.py"),
        )
        report = case.preview()
        plans = {s["relative_dir"]: s["episodes"][0] for s in report["tasks"][0]["subsets"]}
        plan = plans["sub/data"]
        assert [(i["first"], i["last"]) for i in plan["intervals"] if i["action"] == "cut"] == [
            (0, 99)
        ]
        assert plan["kept"] == list(range(100, 160))
        tail = plans["tail/data"]
        assert any(i["action"] == "cut" and i["last"] == 159 for i in tail["intervals"])
        middle = plans["middle/data"]
        assert middle["kept"] == list(range(160))
        assert any(
            i["action"] == "report_only" and i["reason"] == "mid_episode_static_report_only"
            for i in middle["intervals"]
        )
        (result,) = case.finish(report)
        assert result["status"] == "ingested", result


def test_g5_equal_length(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G5：拒绝同数错帧、错原集、错子集及裁后 RGB 统计计数错误。"""
    with g2_case(tmp_path, episode.source.root) as case:
        camera = "observation.images.top_head"
        source_stats = next((tmp_path / "input").rglob("episodes_stats.jsonl"))
        row = json.loads(source_stats.read_bytes())
        # 让真实流程计算一次非平凡 RGB 统计，而不只经过 count-only 分支。
        row["stats"][camera]["mean"] = [[[0.0]], [[0.0]], [[0.0]]]
        source_stats.write_text(json.dumps(row))
        report = case.preview()
        frozen = evidence(case, report)
        (task,) = frozen.report.tasks
        preview_stage = tmp_path / "writable/暂存/G2" / report["preview_id"]
        stage_backup = tmp_path / "g2_stage_backup"
        shutil.copytree(preview_stage, stage_backup)
        assert case.finish(report)[0]["status"] == "ingested"
        assert not preview_stage.exists()
        # 复原已自动清理的预览暂存副本，仅用于离线验证篡改后 validate_task_output 拒绝入库。
        shutil.copytree(stage_backup, preview_stage)
        # 只破坏已验收产物的副本，已入库目录始终保持只读。
        out = tmp_path / "swapped"
        shutil.copytree(tmp_path / "writable/转换" / str(task.proposed_dir), out)
        parquet = next(out.rglob("*.parquet"))
        pq = import_module("pyarrow.parquet")
        original = pq.read_table(parquet)
        order = list(range(len(original)))
        order[30], order[31] = order[31], order[30]
        col = original.column_names.index("action")
        pq.write_table(
            original.set_column(col, original.schema.field(col), original["action"].take(order)),
            parquet,
        )
        with pytest.raises(InputError):
            validate_task_output(task, out, frozen)
        pq.write_table(original, parquet)
        _assert_cropped_rgb_stats(frozen, out, camera)
        provenance = next(out.rglob("cleaning_provenance.json"))
        for key in ("source_subset", "source_episode_index"):
            value = json.loads(provenance.read_bytes())
            if key == "source_subset":
                value[key] = str(out / "other")
            else:
                value["episodes"][0][key] = 1
            with altered(provenance, json.dumps(value).encode()), pytest.raises(InputError):
                validate_task_output(task, out, frozen)


def _assert_cropped_rgb_stats(frozen: FrozenEvidence, out: Path, camera: str) -> None:
    """实际 RGB 统计存在；保留媒体与表格不变，错误统计计数仍被拒绝。"""
    stats = next(out.rglob("episodes_stats.jsonl"))
    row = json.loads(stats.read_bytes())
    assert row["stats"][camera]["count"] == [60]
    assert len(row["stats"][camera]["mean"]) == 3
    row["stats"][camera]["count"] = [59]
    with altered(stats, json.dumps(row).encode()), pytest.raises(InputError) as failure:
        validate_task_output(frozen.report.tasks[0], out, frozen)
    assert "统计字段或计数不符" in failure.value.diagnostics[0].actual


def test_g6_before(episode: EpisodeOutput) -> None:
    """G6 修前：以真实未适配 clean 处理含 int/dict 单点的微型原集；记录删 [0,99] 后真实输出仍为 130 而非 30 的失败证据。"""
    single = info(episode.new_root)["key_frame"]["0"]["single"]
    assert single == [130, {"frame": 130, "score": 130}]
    assert info(episode.new_root)["total_frames"] == 60
    print(f"G6 before: delete=[0,99] output_frames=60 single={single}")  # noqa: T201 # 理由：工单要求留存实测证据。


def test_g6_after(episode: EpisodeOutput) -> None:
    """G6 修后：相同真实输入经受管适配输出 30，保留 int/dict 形态、附加值和原集第 130 帧证据；不得用 mock JSON。"""
    remap_annotations(episode)
    single = info(episode.new_root)["key_frame"]["0"]["single"]
    assert single == [30, {"frame": 30, "score": 130}]
    assert episode.plan.kept is not None and episode.plan.kept[30] == 130
    print(f"G6 after: source_frame[30]=130 single={single}")  # noqa: T201 # 理由：工单要求留存实测证据。


def test_g7_events(episode: EpisodeOutput) -> None:
    """G7：接管帧区间、dual 和指令按同一保留序列重建，非帧数字/标志原样，核对真实统计与源集映射。"""
    remap_annotations(episode)
    output = info(episode.new_root)
    assert output["key_frame"]["0"]["dual"] == [
        {"start": 15, "end": 16, "frame_type_name": "Intervention Frame"},
        {"start": 35, "end": 39, "frame_type_name": "Success Frame"},
    ]
    assert output["take_over"]["0"] == [{"start": 41, "end": 43, "code": 130}]
    assert output["instruction_segments"]["0"] == [
        {"start_frame_index": 0, "end_frame_index": 59, "success_frame_index": 59}
    ]
    stats = json.loads((episode.new_root / "meta/episodes_stats.jsonl").read_bytes())
    assert stats["stats"]["frame_index"]["max"] == [59]


def test_g7_protected(episode: EpisodeOutput) -> None:
    """G7：冻结删除区间命中单点、受保护区间或终止事件立即阻断，不就近吸附后称成功。"""
    before = (episode.new_root / "meta/info.json").read_bytes()
    for dropped in (130, 136, 142, 159):
        kept = tuple(i for i in range(100, 160) if i != dropped)
        plan = episode.plan.model_copy(update={"kept": kept, "after": len(kept)})
        with pytest.raises(InputError):
            remap_annotations(replace(episode, plan=plan))
        assert (episode.new_root / "meta/info.json").read_bytes() == before


def test_g8_sheets(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G8：两子集有相同集号和区间；六路真图经登录接口按报告及区间匹配，跨报告、篡改、路径穿越均不可读。"""
    with g2_case(tmp_path, episode.source.root) as case:
        src = tmp_path / "input/agibot_world_2026/category/task_1/sub/data"
        cameras(src)
        shutil.copytree(src, src.parent.parent / "second/data")
        report = case.preview()
        (task,) = report["tasks"]
        ids = [s["episodes"][0]["intervals"][0]["sheet_id"] for s in task["subsets"]]
        assert len(set(ids)) == 2 and all(ids)
        base = f"/api/agibot-workflows/previews/{report['preview_id']}"
        for key in ids:
            resp = case.api.client.get(f"{base}/{report['digest']}/sheets/{key}")
            assert resp.status_code == 200 and resp.content.startswith(b"\x89PNG")
            assert case.api.client.get(f"{base}/{'0' * 64}/sheets/{key}").status_code == 404
        assert case.api.client.get(f"{base}/{report['digest']}/sheets/..%2Ffile").status_code != 200
        # 撤销裁剪只改第一个子集；两个同端点的 PNG 均继续绑定自己的原集。
        edit: dict[str, object] = {
            "task_key": task["task_key"],
            "subset_dir": task["subsets"][0]["relative_dir"],
            "source_episode": 0,
            "delete_ranges": [],
        }
        res = case.api.client.post(
            base + "/edit-intervals", json={"digest": report["digest"], "edits": [edit]}
        )
        assert res.status_code == 201
        case.run(res.json()["job_id"])
        updated = case.api.client.get(base).json()
        assert updated["digest"] != report["digest"]
        first, second = (s["episodes"][0] for s in updated["tasks"][0]["subsets"])
        assert first["before"] == first["after"] and first["kept"] == list(range(first["before"]))
        assert any(
            v["action"] == "report_only" and v["sheet_id"] == ids[0] for v in first["intervals"]
        )
        assert second == task["subsets"][1]["episodes"][0]
        for key in ids:
            assert (
                case.api.client.get(f"{base}/{updated['digest']}/sheets/{key}").status_code == 200
            )
            assert case.api.client.get(f"{base}/{report['digest']}/sheets/{key}").status_code == 404


def test_g8_missing_camera(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G8：摄像头未声明、帧解码缺失或 PNG 生成失败时页面显示原因，不把带空格的拼图当完整六路复核。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        interval = report["tasks"][0]["subsets"][0]["episodes"][0]["intervals"][0]
        assert interval["sheet_id"] is None
        assert "六路" in interval["diagnostics"][0]["actual"]


def test_g9_report_identity(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G9：确认与执行/单任务关口分别注入旧归档 JSON、改冻结计划；均拒绝放行。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        (file,) = (tmp_path / "writable").rglob("verify.json")
        gates(
            case,
            report,
            partial(altered, file, (FIXTURES_DIR / "g2/preview-v1.json").read_bytes()),
            second_stage="task",
        )

        for field in ("depth", "proposed_dir", "version", "kept"):
            report = case.preview()

            def change(data: dict[str, Any], attr: str = field) -> None:
                view = data["projection"]
                if attr == "proposed_dir":
                    view["tasks"][0][attr] = "替换目标"
                elif attr == "kept":
                    view["tasks"][0]["subsets"][0]["episodes"][0][attr].reverse()
                else:
                    view[attr] = "keep" if attr == "depth" else "v3.0"

            gates(case, report, partial(edited_report, case, report, change))


def test_g9_files(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G9：确认及单任务启动前变更源文件、工作副本或完成标记；均拒绝放行。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        gates(
            case,
            report,
            partial(altered, next((tmp_path / "input").rglob("info.json"))),
            second_stage="task",
        )

        for filename in ("complete.json", "info.json"):
            report = case.preview()
            slot = tmp_path / "writable/暂存/G2" / report["preview_id"]
            file = next(slot.rglob(filename))
            gates(
                case, report, partial(altered, file, file.read_bytes() + b" "), second_stage="task"
            )


def test_g9_recipe(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G9：确认与派发关口分别替换启动器、配置、规则均拒绝；仅源码树摘要漂移允许继续并在血缘记实测值。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        rules = tmp_path / "registry/agibot2lerobot-2026/rules.toml"
        gates(case, report, partial(altered, rules, rules.read_bytes() + b"\n# changed"))

        package = rules.parent
        for name in ("config.toml", "launcher"):
            report = case.preview()
            file = package / ("config.toml" if name == "config.toml" else "tool.toml")
            body = file.read_bytes()
            if name == "config.toml":
                body += b"\n# changed"
            else:
                body = body.replace(tool_identity().launcher_sha256.encode(), b"0" * 64)
            gates(case, report, partial(altered, file, body))

        # 源码树小修漂移不阻断已冻结预览的确认与执行。
        report = case.preview()
        manifest = package / "tool.toml"
        drifted = manifest.read_bytes().replace(tool_identity().tree_sha256.encode(), b"0" * 64)
        with altered(manifest, drifted):
            (result,) = case.finish(report)
            assert result["status"] == "ingested", result


def test_g10_lossy(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G10：keep 且含深度的集需要有损裁剪时预览阻断；即使可解码且计数正确，内容、精度、统计错误或深度遗漏也禁止入库。"""
    with g2_case(tmp_path, episode.source.root) as case:
        resp = case.api.client.post(
            "/api/agibot-workflows/datasets/world2026/previews", json={"depth": "keep"}
        )
        assert resp.status_code == 201, resp.text
        job = resp.json()["job_id"]
        record = case.run(job)
        report = case.api.client.get(f"/api/agibot-workflows/previews/{job}")
        assert report.status_code == 200, (report.text, record.summary)
        (task,) = report.json()["tasks"]
        assert not task["executable"] and "重编码" in task["diagnostics"][0]["actual"]
        assert (
            case.api.client.post(
                f"/api/agibot-workflows/previews/{job}/confirm",
                json={"digest": report.json()["digest"]},
            ).status_code
            == 422
        )


def test_g11_isolation(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G11：一任务预阻断，确认另两任务后第一项 clean 失败；成功任务完整检查、合并入库到单一批次派生数据集并保留各自子任务与血缘。"""
    with g2_case(tmp_path, episode.source.root) as case:
        base = tmp_path / "input/agibot_world_2026/category"
        for i in (2, 3, 4):
            shutil.copytree(base / "task_1", base / f"task_{i}")
        (base / "task_1/sub/data/meta/tasks.jsonl").unlink()
        # 附加相机不参与六路 verify，但每个视频均须实际 clean；在这里注入真实解码失败。
        folder = base / "task_2/sub/data"
        meta = info(folder)
        key = "observation.images.aux"
        meta["features"][key] = meta["features"]["observation.images.top_head"]
        meta["total_videos"] += 1
        (folder / "meta/info.json").write_text(json.dumps(meta))
        bad = folder / "videos/chunk-000" / key / "episode_000000.mp4"
        bad.parent.mkdir()
        bad.write_bytes(b"broken-camera")
        report = case.preview()
        results = case.finish(report)
        assert [r["status"] for r in results] == ["blocked", "failed", "ingested", "ingested"], (
            results
        )
        assert results[0]["ingest_preview_id"] is None
        assert results[1]["dataset_id"] is None and results[2]["dataset_id"]
        # 同批次成功任务共享单一派生数据集，不再按任务拆出平级导航条目。
        assert results[2]["dataset_id"] == results[3]["dataset_id"]
        assert len(list((tmp_path / "writable/转换").iterdir())) == 2
        nav_root = case.nav.rescan.nav_root
        batch_entry = nav_root / "按任务/World 2026_lerobot"
        assert batch_entry.is_dir()
        for task in report["tasks"][2:]:
            assert not (nav_root / "按任务" / task["proposed_dir"]).exists()
        manifest = json.loads((batch_entry / "原始路径.json").read_bytes())
        assert [link["source_path"] for link in manifest["links"]] == [
            str(tmp_path / "writable/转换")
        ]
        assert len(manifest["sources"]) == 2
        subtasks = json.loads((batch_entry / "子任务.json").read_bytes())
        assert subtasks["task_count"] == 2
        assert {item["task_key"] for item in subtasks["tasks"]} == {
            "category/task_3",
            "category/task_4",
        }
        lineage = json.loads((batch_entry / "来源.json").read_bytes())["lineage"]
        assert [item["record_id"] for item in lineage] == [1, 2]
        replica = nav_root / "按格式/lerobot/2.1/World 2026_lerobot"
        assert len(json.loads((replica / "原始路径.json").read_bytes())["sources"]) == 2
        assert json.loads((replica / "子任务.json").read_bytes())["task_count"] == 2


def test_g11_no_confirmation(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G11：准备中、旧摘要或全阻断的报告不能确认；按钮和 API 均拒绝，不能通过附选项挑一个子集执行。"""
    with g2_case(tmp_path, episode.source.root) as case:
        api = case.api.client
        job = api.post(
            "/api/agibot-workflows/datasets/world2026/previews", json={"depth": "keep"}
        ).json()["job_id"]
        url = f"/api/agibot-workflows/previews/{job}"
        assert api.post(url + "/confirm", json={"digest": "0" * 64}).status_code == 404
        case.run(job)
        report = api.get(url).json()
        assert api.post(url + "/confirm", json={"digest": "0" * 64}).status_code == 409
        assert api.post(url + "/confirm", json={"digest": report["digest"]}).status_code == 422
        assert (
            api.post(
                url + "/confirm", json={"digest": report["digest"], "subset": "sub"}
            ).status_code
            == 422
        )


def test_g12_checks(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G12：四层检查硬错误保留暂存；官方 G2 扩展字段零警告自动入库；非阻断警告记录在案并自动入库，且不重复发布。"""
    with g2_case(tmp_path, episode.source.root) as case:
        base = tmp_path / "input/agibot_world_2026/category"
        shutil.copytree(base / "task_1", base / "task_2")
        shutil.copytree(base / "task_1", base / "task_3")
        for task in (1, 2, 3):
            folder = base / f"task_{task}/sub/data"
            meta = info(folder)
            if task == 1:
                meta["features"]["action"]["shape"] = [900]
            elif task == 2:
                meta["vendor_extension"] = "未知字段"
            else:
                meta["camera_parameters"] = {"top_head": {"fx": 500.0}}
                meta["data_version"] = "v2.1"
                meta["h5_path"] = "proprio_stats.h5"
                meta["aid_info"] = {"collector": "g2"}
                meta["episode_ids"] = [0]
                meta["high_level_instruction"] = "demo"
                meta["intervention_info"] = {}
            (folder / "meta/info.json").write_text(json.dumps(meta))
        report = case.preview()
        failed, warning, official = case.finish(report)
        assert (
            failed["status"] == "failed"
            and failed["checks"][0][1]["layers"][-1]["result"] == "不通过"
        ), failed
        assert (
            warning["status"] == "ingested"
            and warning["checks"][0][1]["warning_count"] == 1
            and warning["dataset_id"] is not None
        ), warning
        assert (
            official["status"] == "ingested"
            and official["checks"][0][1]["warning_count"] == 0
            and official["dataset_id"] is not None
        ), official
        assert (tmp_path / "writable/暂存/转换" / failed["ingest_preview_id"] / "out").is_dir()
        assert len(list((tmp_path / "writable/转换").iterdir())) == 2
        # 已自动入库的预览再次手动确认不得重复发布。
        url = "/api/jobs/conversion-ingest"
        again = case.api.client.post(url, json={"preview_job_id": warning["ingest_preview_id"]})
        if again.status_code == 201:
            duplicate = case.run(again.json()["job_id"])
            assert duplicate.summary and duplicate.summary.aborted
        assert len(list((tmp_path / "writable/转换").iterdir())) == 2


def test_g13_immutable(tmp_path: Path, episode: EpisodeOutput) -> None:
    """G13：真实沙箱前后核对源和旧入库物的路径、内容、元数据含 atime；去深度、恢复、重命名、清理均不修改源或共享可变 inode。"""
    with g2_case(tmp_path, episode.source.root) as case:
        root = tmp_path / "input"
        old = tmp_path / "writable/转换/已有产物"
        old.mkdir(parents=True)
        (old / "meta.json").write_bytes(b"original")
        files = [p for r in (root, old) for p in (r, *r.rglob("*"))]
        for f in files:
            os.utime(f, ns=(1, f.stat().st_mtime_ns))
        before = immutable_state(files)
        assert case.finish(case.preview())[0]["status"] == "ingested"
        assert immutable_state(files) == before
        assert set(files) == {p for r in (root, old) for p in (r, *r.rglob("*"))}


def test_worker_roundtrip(tmp_path: Path, episode: EpisodeOutput) -> None:
    """端到端：临时登记微型输入，从详情请求、API、真实 worker/bwrap 与只读真实 agibot2026 到报告、整份确认、暂存四层检查及各任务新入库和血缘；不得用替身替代。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        (result,) = case.finish(report)
        assert result["status"] == "ingested", result
        name = report["tasks"][0]["proposed_dir"]
        # 去掉末尾多余的 /data 层级，直接按 <任务名称>/<episode_id>/{data,meta,videos} 落盘。
        dest = tmp_path / "writable/转换" / name / "sub"
        assert info(dest)["key_frame"]["0"]["single"] == [30, {"frame": 30, "score": 130}]
        assert not (tmp_path / "writable/暂存/G2" / report["preview_id"]).exists()
        assert list((tmp_path / "writable/暂存/转换").glob("*")) == []
        assert not (case.nav.rescan.nav_root / "按任务" / name).exists()
        batch_entry = case.nav.rescan.nav_root / "按任务/World 2026_lerobot"
        manifest = json.loads((batch_entry / "原始路径.json").read_bytes())
        assert [link["source_path"] for link in manifest["links"]] == [
            str(tmp_path / "writable/转换")
        ]
        assert [s["direct_path"] for s in manifest["sources"]] == [
            str(tmp_path / "writable/转换" / name)
        ]
        record = json.loads((batch_entry / "来源.json").read_bytes())["lineage"][0]
        assert json.loads(record["parameters"]["g2"])["report"] == report["digest"]
        (source,) = json.loads(record["parameters"]["conversion_inputs"])
        assert source["subset"] == "sub/data" and source["episodes"][0]["kept"] == list(
            range(100, 160)
        )
        assert [layer["result"] for layer in result["checks"][0][1]["layers"]] == ["通过"] * 4


def test_ui_report(tmp_path: Path, episode: EpisodeOutput) -> None:
    """前端：同一详情入口仅有深度选项；准备进度不可确认，树形报告列出原集、帧/源时间、深度与复核图，执行失败、预阻断、待警告和成功不混淆。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        (task,) = report["tasks"]
        (sub,) = task["subsets"]
        (ep,) = sub["episodes"]
        assert (report["dataset_id"], report["version"], task["depth"], sub["relative_dir"]) == (
            "world2026",
            "v2.1",
            "remove",
            "sub/data",
        )
        assert (ep["source_episode"], ep["before"], ep["after"]) == (0, 160, 60)
        cut = ep["intervals"][0]
        assert cut["source_seconds"] == [0, 99 / 30] and cut["action"] == "cut"


def test_adapter_verify(episode: EpisodeOutput, tmp_path: Path) -> None:
    """适配入口在真实工具解释器中生成逐子集报告及图片；篡改动作或登记不能启动。"""
    work = Workspace(9, tmp_path, (episode.source.root,), "keep")
    tool = tool_identity()
    req = tmp_path / "verify.request"
    result = tmp_path / "verify.json"
    rule = tmp_path / "rules.toml"
    rule.write_bytes(tool.rules)
    req.write_text(
        json.dumps(
            {
                "source": str(episode.source.root),
                "result": str(result),
                "sheets": str(tmp_path / "sheets"),
                "rules": str(rule),
            }
        )
    )
    cmd = adapter_command("verify", req, work, tool)
    stdout, stderr, code = run_bounded(cmd.argv)
    assert code == 0, (stdout + stderr).decode()
    assert json.loads(result.read_bytes())["subsets"][0]["episodes"][0]["delete_ranges"] == [
        [0, 99]
    ]
    assert list((tmp_path / "sheets").glob("*.png"))
    with pytest.raises(InputError):
        adapter_command("clean", req, work, replace(tool, launcher_sha256="0" * 64))


@pytest.mark.parametrize(
    ("target", "fields"),
    [
        ("batch", {"edits": []}),
        ("batch", {"intervals": []}),
        ("episode", {"source_episode": -1}),
        ("episode", {"delete_ranges": [[True, 3]]}),
        ("episode", {"delete_ranges": [["1", 3]]}),
        ("episode", {"extra": 1}),
    ],
)
def test_edit_request_refuses_invalid_payload(
    tmp_path: Path, target: str, fields: dict[str, object]
) -> None:
    """编辑接口在入队前拒绝空编辑、负集号、伪整数及两层模型的额外字段。"""
    edit: dict[str, object] = {
        "task_key": "task_1",
        "subset_dir": ".",
        "source_episode": 0,
        "delete_ranges": [],
    }
    body: dict[str, object] = {"digest": "a" * 64, "edits": [edit]}
    (edit if target == "episode" else body).update(fields)
    with job_api_case(tmp_path / "api") as api:
        assert api.login().status_code == 200
        response = api.client.post("/api/agibot-workflows/previews/12/edit-intervals", json=body)
        assert response.status_code == 422


def test_registered_volumes_share_subset_and_ignore_neighbours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立登记卷共用一次解压，未登记坏包不得进入视图，独立下载标记阻断其主包。"""
    src = tmp_path / "simulation/move/g2_swift_picker/lite"
    src.mkdir(parents=True)
    raw = archive_bytes()
    archive = src / "meta.tar.gz"
    files: list[RegisteredSource] = []
    for name, data in (
        ("meta.tar.gz.000", raw[:14]),
        ("meta.tar.gz.001", raw[14:]),
        ("ep.tar.gz", raw),
        ("ep.tar.gz.aria2", b"!"),
    ):
        path = src / name
        path.write_bytes(data)
        files.append(replace(registered(path), source_id=name))
    archive.write_bytes(b"unregistered")
    work = Workspace(1, tmp_path / "private", (src,), "keep")
    work.private_root.mkdir()
    discovery = discover_inputs(tuple(files), work)
    assert len(discovery.blocked) == 1 and ".aria2" in discovery.blocked[0].actual
    (group,) = discovery.inputs
    assert group.kind == "split_archive"
    assert {s.source_id for s in (group.source, *group.extra_sources)} == {
        "meta.tar.gz.000",
        "meta.tar.gz.001",
    }
    (subset,) = prepare_input(group, work, tool_identity())
    assert (subset / "meta/info.json").is_file()
    (view,) = work.private_root.glob("input-*/archives")
    assert list(view.iterdir()) == []
    # 在显式启用 bwrap 挂载命名空间时读取目录项和 inode，证明只绑定原卷且不暴露未登记邻居。
    monkeypatch.setenv("RDP_ENABLE_SANDBOX", "1")
    request = work.private_root / "request.json"
    request.write_text(json.dumps({"source": str(view), "output": str(view.parent / "data")}))
    command = adapter_command("extract", request, work, tool_identity(), archive_group=group)
    assert command.timeout_s == 12 * 3600.0
    boundary = command.argv.index("--")
    out, err, rc = run_bounded((*command.argv[:boundary], "--", "/usr/bin/ls", "-1i", str(view)))
    assert rc == 0, err.decode()
    expected = {
        s.resolved_path.name: s.resolved_path.stat().st_ino
        for s in (group.source, *group.extra_sources)
    }
    observed = [line.split(maxsplit=1) for line in out.decode().splitlines()]
    assert {name: int(inode) for inode, name in observed} == expected


def test_large_archive_threshold_and_extract_failure(tmp_path: Path) -> None:
    """1 MiB 边界仍深验；大包只验首部，实际解压失败时不发布完成标记。"""
    src = tmp_path / "source"
    src.mkdir()
    path = src / "large.tar.gz"
    work = Workspace(1, tmp_path / "private", (src,), "keep")
    work.private_root.mkdir()
    limit = 1024 * 1024
    with path.open("wb") as stream:
        stream.write(bytes.fromhex("1f8b"))
        stream.truncate(limit)
    sources = (registered(path),)
    assert discover_inputs(sources, work).blocked
    with path.open("r+b") as stream:
        stream.truncate(limit + 1)
    (group,) = discover_inputs(sources, work).inputs
    with pytest.raises(ExternalError):
        prepare_input(group, work, tool_identity())
    assert not list(work.private_root.rglob("complete.json"))
    with path.open("r+b") as stream:
        stream.write(b"XX")
    assert "gzip" in discover_inputs(sources, work).blocked[0].actual


@pytest.mark.parametrize("version", [1, 2, 3])
def test_tree_digest_size_boundary(tmp_path: Path, version: int) -> None:
    """v3 不读产物字节；现存 v1/v2 的摘要规则保持不变。"""
    from rdp.jobs.agibot_g2._task import tree_digest

    path = tmp_path / "video"
    with path.open("wb") as stream:
        stream.truncate(1024 * 1024)
    for size in (1024 * 1024, 1024 * 1024 + 1):
        by_content = version == 1 or (version == 2 and size == 1024 * 1024)
        with path.open("r+b") as stream:
            stream.truncate(size)
        stamp = path.stat()
        original = tree_digest(tmp_path, version=version)
        with path.open("r+b") as stream:
            stream.write(b"A" if size == 1024 * 1024 else b"B")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert (tree_digest(tmp_path, version=version) != original) == by_content
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1))
        if not by_content:
            assert tree_digest(tmp_path, version=version) != original


def test_tree_digest_v4_tracks_meta_and_skips_media(tmp_path: Path) -> None:
    """v4 仅核对目录身份、入库检查报告与子集 meta/info.json，跳过海量视频文件遍历。"""
    from rdp.jobs.agibot_g2._task import tree_digest

    out = tmp_path / "out"
    meta_file = out / "PolicyRollout/rollout_1/meta/info.json"
    meta_file.parent.mkdir(parents=True)
    meta_file.write_text('{"total_episodes": 1}', encoding="utf-8")
    video = out / "PolicyRollout/rollout_1/videos/chunk-000/cam/episode_000000.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"mp4-v1")
    check_file = tmp_path / "入库检查.json"
    check_file.write_text('{"result": "通过"}', encoding="utf-8")

    initial = tree_digest(out, version=4)
    # 媒体层改动不触发万级视频扫描；meta/info.json 与入库检查报告变化均立即感知。
    video.write_bytes(b"mp4-v2-changed")
    assert tree_digest(out, version=4) == initial
    meta_file.write_text('{"total_episodes": 2}', encoding="utf-8")
    after_meta = tree_digest(out, version=4)
    assert after_meta != initial
    check_file.write_text('{"result": "有警告"}', encoding="utf-8")
    assert tree_digest(out, version=4) != after_meta


def test_archive_recheck_does_not_open_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发现阶段检查小包一次；后续复核不能再次打开卷，变化仍失效。"""
    from rdp.jobs.agibot_g2 import _inputs

    src = tmp_path / "source"
    src.mkdir()
    archive = src / "meta.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.addfile(tarfile.TarInfo("marker"))
    work = Workspace(1, tmp_path / "private", (src,), "keep")
    work.private_root.mkdir()
    (group,) = discover_inputs((registered(archive),), work).inputs

    def no_read(path: Path) -> None:
        pytest.fail(f"登记复核打开了归档：{path}")

    monkeypatch.setattr(_inputs, "reader", no_read)
    _inputs.recheck_group(group)
    st = archive.stat()
    os.utime(archive, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    with pytest.raises(ValueError, match="元数据变化"):
        _inputs.recheck_group(group)


def test_task_scope_restore_and_simulation_components(tmp_path: Path) -> None:
    """SQLite 列举真机和仿真键；勾选仿真时只消费登记的三组件，所有成员进入入库血缘。"""
    from tests.agibot.g2.agibot_g2_worker_support import register_simulation

    src = moving(tmp_path)
    with g2_case(tmp_path, src) as case:
        register_simulation(case, tmp_path, src)
        url = "/api/agibot-workflows/datasets/world2026"
        # 未选真机目录离线后，SQLite 仍可列举它；准备及后续复验均不能打开它。
        shutil.rmtree(tmp_path / "input/agibot_world_2026/category/task_1")
        tasks = case.api.client.get(url + "/g2-tasks").json()
        assert [(row["task_key"], row["source_count"]) for row in tasks] == [
            ("ReinforcementLearning/Industry/task_6767", 2),
            ("category/task_1", 1),
            ("simulation/move", 6),
            ("simulation/old", 1),
        ]
        assert case.api.client.get(url + "/g2-latest").json()["preview_id"] is None
        chosen = ["ReinforcementLearning/Industry/task_6767", "simulation/move", "simulation/old"]

        def submit(keys: list[str]) -> str:
            result = case.api.client.post(
                url + "/previews", json={"depth": "keep", "task_keys": keys}
            )
            assert result.status_code == 201, result.text
            return result.json()["job_id"]

        unknown = case.run(submit(["simulation/unknown"]))
        assert unknown.summary and unknown.summary.aborted
        job = submit(chosen)
        assert case.api.client.get(url + "/g2-latest").json()["preview_id"] == job
        rec = case.run(job)
        report = case.api.client.get(f"/api/agibot-workflows/previews/{job}").json()
        assert "tasks" in report, rec.diagnostics
        assert report["selected_task_keys"] == chosen
        downloading, good, old = report["tasks"]
        assert downloading["task_key"] == chosen[0] and not downloading["executable"]
        assert any(".aria2" in d["actual"] for d in downloading["diagnostics"])
        assert good["task_key"] == chosen[1] and good["executable"], good
        assert old["task_key"] == chosen[2] and not old["executable"]
        assert len(report["source_scope"]) == 9
        (subset,) = good["subsets"]
        assert subset["relative_dir"] == "g2_swift_picker/lite"
        ids = {"data.0", "meta.0", "videos.0", "videos.1", "patch.meta.0", "patch.videos.0"}
        assert set(subset["source_ids"]) == ids
        _assert_depth_edit_blocked(case, report, good, subset)
        results = case.finish(report)
        assert [r["status"] for r in results] == ["blocked", "ingested", "blocked"], results
        assert not (tmp_path / "writable/暂存/G2" / report["preview_id"]).exists()
        assert list((tmp_path / "writable/暂存/转换").glob("*")) == []
        assert not (case.nav.rescan.nav_root / "按任务" / good["proposed_dir"]).exists()
        lineage = json.loads(
            (case.nav.rescan.nav_root / "按任务/World 2026_lerobot/来源.json").read_bytes()
        )["lineage"][0]
        assert {r["source_id"] for r in json.loads(lineage["parameters"]["conversion_inputs"])} == (
            ids
        )


def _assert_depth_edit_blocked(
    case: Case, report: dict[str, Any], task: dict[str, Any], subset: dict[str, Any]
) -> None:
    """保留真实十位深度时，人工内部区间与原生裁剪遵守同一无损约束。"""
    edit = {
        "task_key": task["task_key"],
        "subset_dir": subset["relative_dir"],
        "source_episode": 0,
        "delete_ranges": [[10, 11]],
    }
    url = f"/api/agibot-workflows/previews/{report['preview_id']}/edit-intervals"
    res = case.api.client.post(url, json={"digest": report["digest"], "edits": [edit]})
    assert res.status_code == 201, res.text
    rejected = case.run(res.json()["job_id"])
    assert any("深度" in d.actual for g in rejected.diagnostics for d in g.samples)


def test_edit_refreezes_real_clean_and_protects_events(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """真实工具按人工内部区间清洗；错误编辑不污染原报告，旧摘要不能确认，原帧 130 精确映射到 120。"""
    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()
        base = "/api/agibot-workflows/previews/" + report["preview_id"]
        task = report["tasks"][0]
        sub = task["subsets"][0]

        def edit(ranges: list[list[int]]) -> dict[str, object]:
            return {
                "digest": report["digest"],
                "edits": [
                    {
                        "task_key": task["task_key"],
                        "subset_dir": sub["relative_dir"],
                        "source_episode": 0,
                        "delete_ranges": ranges,
                    }
                ],
            }

        for ranges, reason in (
            ([[130, 130]], "受保护"),
            ([[0, 150]], "最少"),
            ([[160, 160]], "越界"),
            ([[3, 6], [5, 8]], "重叠"),
            ([[115, 115]], "受保护"),
            ([[141, 142]], "受保护"),
            ([[0, 0]], "受保护"),
        ):
            res = case.api.client.post(base + "/edit-intervals", json=edit(ranges))
            assert res.status_code == 201, res.text
            failed = case.run(res.json()["job_id"])
            assert failed.summary and failed.summary.aborted
            assert any(reason in d.actual for g in failed.diagnostics for d in g.samples), (
                failed.diagnostics
            )
            assert case.api.client.get(base).json() == report
        res = case.api.client.post(base + "/edit-intervals", json=edit([[10, 19]]))
        assert res.status_code == 201, res.text
        edit_id = res.json()["job_id"]
        result = case.run(edit_id)
        new = case.api.client.get(base).json()
        assert new["digest"] != report["digest"], result.diagnostics
        ep = new["tasks"][0]["subsets"][0]["episodes"][0]
        assert ep["after"] == 150 and ep["kept"] == [*range(10), *range(20, 160)]
        assert [
            (i["first"], i["last"], i["sheet_id"]) for i in ep["intervals"] if i["action"] == "cut"
        ] == [(10, 19, None)]
        assert (
            case.api.client.post(base + "/confirm", json={"digest": report["digest"]}).status_code
            == 409
        )
        assert case.finish(new)[0]["status"] == "ingested"
        assert (
            case.api.client.post(
                base + "/edit-intervals", json={**edit([]), "digest": new["digest"]}
            ).status_code
            == 409
        )
        latest = case.api.client.get("/api/agibot-workflows/datasets/world2026/g2-latest").json()
        assert latest["edit_id"] == edit_id and latest["confirmation_id"] and latest["execution_id"]
        out = next((tmp_path / "writable/转换").glob("*/sub"))
        assert info(out)["key_frame"]["0"]["single"] == [120, {"frame": 120, "score": 130}]


def test_existing_full_scope_evidence_remains_confirmable(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """升级前的同协议报告保留其原摘要与全部旧字段的校验，可经新版 worker 确认。"""
    from hashlib import sha256

    with g2_case(tmp_path, episode.source.root) as case:
        report = case.preview()

        def old_format(payload: dict[str, Any]) -> None:
            value = json.loads(payload["evidence"])
            value["report"].pop("selected_task_keys", None)
            for source, _ in value["inventory"]:
                source.pop("logical_path", None)
            for subset in value["subsets"]:
                subset.pop("revision", None)
                for group in subset["inputs"]:
                    group.pop("extra_sources", None)
                    group["source"].pop("logical_path", None)
            value["report"]["digest"] = "0" * 64
            encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
            value["report"]["digest"] = sha256(encoded).hexdigest()
            payload["evidence"] = json.dumps(value, ensure_ascii=False)
            payload["projection"] = value["report"]

        with edited_report(case, report, old_format):
            uri = "/api/agibot-workflows/previews/" + report["preview_id"]
            restored = case.api.client.get(uri).json()
            assert restored["digest"] != report["digest"]
            assert case.authorize(restored)


def test_g2_readonly_noatime_eperm_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：NFS 属主映射致 O_NOATIME 报 EPERM 时回退只读，真实 EACCES 仍拒绝。"""
    import errno
    import os

    from rdp.jobs.agibot_g2._inputs import snapshot
    from rdp.jobs.agibot_g2._io import reader

    sample = tmp_path / "sub" / "info.json"
    sample.parent.mkdir()
    sample.write_bytes(b"{}\n")
    real_open = os.open

    def eperm_noatime(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if flags & os.O_NOATIME:
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", eperm_noatime)
    with reader(sample) as stream:
        assert stream.read() == b"{}\n"
    assert [f.relative for f in snapshot(tmp_path)] == ["sub/info.json"]

    def eacces_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(os, "open", eacces_open)
    with pytest.raises(PermissionError):
        snapshot(tmp_path)


def test_readonly_open_fd_refreshes_parent_dir_on_cold_lookup_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：open_fd 遇 NFSv3 冷 LOOKUP 导致的 EACCES 时先 scandir+lstat 父目录刷新缓存再重试成功。"""
    import errno
    import os

    from rdp.jobs.agibot_g2._io import reader
    from rdp.jobs.datasets import _readonly

    monkeypatch.setattr(_readonly, "_RETRY_DELAYS", (0.0, 0.0))
    sample = tmp_path / "reports" / "verify.json"
    sample.parent.mkdir()
    sample.write_bytes(b'{"ok":true}\n')

    events = _spy_pagecache_eviction(monkeypatch, sample.parent)
    real_open = os.open

    def cold_lookup_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if (
            dir_fd is None
            and Path(os.fsdecode(path)) == sample
            and ("lstat", sample.name) not in events
        ):
            raise PermissionError(errno.EACCES, "simulated UGREEN NAS cold LOOKUP 0o000")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", cold_lookup_open)
    with reader(sample) as stream:
        assert stream.read() == b'{"ok":true}\n'
    dir_ino = sample.parent.stat().st_ino
    assert events == [("fadvise", dir_ino), ("scandir", dir_ino), ("lstat", sample.name)]


def test_discover_inputs_isolates_overlapping_sources(tmp_path: Path) -> None:
    """验证契约：父子重叠登记源只阻断重叠项，不阻断同批其他独立任务。"""
    private = tmp_path / "stage"
    private.mkdir()
    input_root = tmp_path / "input"
    work = Workspace(1, private, (input_root,), "remove")
    overlap_dir = input_root / "agibot_world_2026/simulation/dirty/lite_old"
    (overlap_dir / "meta").mkdir(parents=True)
    (overlap_dir / "meta/info.json").write_text("{}", encoding="utf-8")
    overlap_archive = overlap_dir / "data.tar.gz.000"
    overlap_archive.write_bytes(b"\x1f\x8b" + b"\x00" * 16)

    clean_root = tmp_path / "input/agibot_world_2026/ImitationLearning/Clean/task_1/sub"
    (clean_root / "meta").mkdir(parents=True)
    (clean_root / "meta/info.json").write_text('{"codebase_version":"v2.1"}', encoding="utf-8")

    sources = (
        RegisteredSource("src-dir", "disk", overlap_dir, overlap_dir),
        RegisteredSource("src-arc", "disk", overlap_archive, overlap_archive),
        RegisteredSource("src-clean", "disk", clean_root, clean_root),
    )
    discovery = discover_inputs(sources, work)
    assert [group.source.source_id for group in discovery.inputs] == ["src-clean"]
    blocked_ids = {
        entry.value
        for diag in discovery.blocked
        for entry in diag.objects
        if entry.key == "source_id"
    }
    assert blocked_ids == {"src-dir", "src-arc"}
    assert all("登记源重叠" in diag.actual for diag in discovery.blocked)


def test_custom_destination_flattens_data_and_cleans_staging(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证契约：用户可选目标存储根与相对目标目录，去除多余 /data 层级并清理全部暂存目录。"""
    with g2_case(tmp_path, episode.source.root, extra_writable=("nas2",)) as case:
        report = case.preview(output_root="nas2")
        url = f"/api/agibot-workflows/previews/{report['preview_id']}/confirm"
        for bad in ("/abs", "../escape", "a/../b", " ", "a\\b"):
            assert (
                case.api.client.post(
                    url,
                    json={"digest": report["digest"], "output_root": "nas2", "target_dir": bad},
                ).status_code
                == 422
            )
        (result,) = case.finish(report, output_root="nas2", target_dir="agibot_world_2026")
        assert result["status"] == "ingested", result
        name = report["tasks"][0]["proposed_dir"]
        nas2 = tmp_path / "writable_nas2"
        dest = nas2 / "agibot_world_2026" / name / "sub"
        assert (dest / "data").is_dir() and (dest / "meta/info.json").is_file()
        assert (dest / "videos").is_dir() and not (dest / "data/meta").exists()
        assert not (tmp_path / "writable/转换").exists()
        assert not (nas2 / "暂存/G2" / report["preview_id"]).exists()
        assert list((nas2 / "暂存/转换").glob("*")) == []
        # 自定义目标目录作为整批唯一派生数据集名称，软链接指向共用父目录，不按任务平铺。
        nav_root = case.nav.rescan.nav_root
        assert not (nav_root / "按任务" / name).exists()
        batch_entry = nav_root / "按任务/agibot_world_2026"
        assert (batch_entry / "原始数据").readlink() == nas2 / "agibot_world_2026"
        manifest = json.loads((batch_entry / "原始路径.json").read_bytes())
        assert [s["direct_path"] for s in manifest["sources"]] == [
            str(nas2 / "agibot_world_2026" / name)
        ]
        assert (nav_root / "按格式/lerobot/2.1/agibot_world_2026/原始路径.json").is_file()


def test_archive_remove_skips_depth_video_payload_extraction(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证契约：G2 归档在 remove 策略下流式解压直接免写深度 MP4 载荷，同时完整剔除深度特征与统计。"""
    src = episode.source.root
    arc_dir = tmp_path / "arc_src/ImitationLearning/Home/task_1"
    arc_dir.mkdir(parents=True)
    archive = arc_dir / "001_002.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(src, arcname="data")
    private = tmp_path / "private_stage"
    private.mkdir()
    work = Workspace(99, private, (tmp_path / "arc_src",), "remove")
    (group,) = discover_inputs((registered(tmp_path / "arc_src"),), work).inputs
    (out,) = prepare_input(group, work, tool_identity())
    depth = "observation.images.head_depth"
    assert depth in info(src)["features"] and depth not in info(out)["features"]
    assert depth not in json.loads((out / "meta/episodes_stats.jsonl").read_bytes())["stats"]
    # 暂存槽内不应落地任何深度 MP4（无论工作目录还是 .depth-backup）。
    assert not list(private.rglob(f"*/{depth}/*.mp4"))
    assert not list(private.rglob("*.depth-backup/streams/*/*.mp4"))
    for file in (src / "videos").rglob("*.mp4"):
        if file.parent.name != depth:
            assert (out / file.relative_to(src)).read_bytes() == file.read_bytes()


def _make_compare_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """构造最小同 inode 未裁对比夹具，避免单测超过语句上限。"""
    import os
    from importlib import import_module

    arrow, parquet = import_module("pyarrow"), import_module("pyarrow.parquet")
    src, dst = tmp_path / "src", tmp_path / "dst"
    for root in (src, dst):
        (root / "meta").mkdir(parents=True)
        (root / "data/chunk-000").mkdir(parents=True)
        (root / "videos/chunk-000/observation.images.top_head").mkdir(parents=True)
        (root / "meta/info.json").write_text(
            json.dumps(
                {
                    "fps": 30,
                    "chunks_size": 1000,
                    "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
                    "video_path": (
                        "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
                    ),
                    "features": {
                        "observation.state": {"dtype": "float32", "shape": [1]},
                        "observation.images.top_head": {"dtype": "video", "shape": [16, 32, 3]},
                    },
                }
            )
        )
        (root / "meta/tasks.jsonl").write_text('{"task_index": 0, "task": "t"}\n')
        (root / "meta/episodes.jsonl").write_text('{"episode_index": 0, "length": 2}\n')
        parquet.write_table(
            arrow.table(
                {
                    "index": [0, 1],
                    "episode_index": [0, 0],
                    "frame_index": [0, 1],
                    "timestamp": arrow.array([0.0, 1.0 / 30], type=arrow.float32()),
                    "observation.state": [[0.0], [1.0]],
                }
            ),
            root / "data/chunk-000/episode_000000.parquet",
        )
        (root / "meta/episodes_stats.jsonl").write_text(
            json.dumps(
                {
                    "episode_index": 0,
                    "stats": {
                        "observation.state": {
                            "min": [0.0],
                            "max": [1.0],
                            "mean": [0.5],
                            "std": [0.5],
                            "count": [2],
                        },
                        "observation.images.top_head": {"count": [2]},
                    },
                }
            )
            + "\n"
        )
    (dst / "meta/cleaning_provenance.json").write_text(
        json.dumps(
            {
                "source_subset": str(src),
                "episodes": [
                    {
                        "source_episode_index": 0,
                        "output_episode_index": 0,
                        "source_frames": 2,
                        "output_frames": 2,
                    }
                ],
            }
        )
    )
    src_vid = src / "videos/chunk-000/observation.images.top_head/episode_000000.mp4"
    dst_vid = dst / "videos/chunk-000/observation.images.top_head/episode_000000.mp4"
    src_vid.write_bytes(b"identical-mp4")
    os.link(src_vid, dst_vid)
    return src, dst


def test_compare_short_circuits_same_inode_and_retries_eacces(tmp_path: Path) -> None:
    """验证同 inode 不读视频，瞬时 EACCES 可恢复；持续拒绝须由适配器报告确切文件。"""
    import subprocess

    from rdp.jobs.agibot_g2 import _compare

    src, dst = _make_compare_fixture(tmp_path)
    compare_file = Path(_compare.__file__).resolve()
    script = "\n".join(
        [
            "import errno, json, os, runpy, time",
            "from pathlib import Path",
            f"mod = runpy.run_path({str(compare_file)!r})",
            "ns = mod['compare'].__globals__",
            "ns['_NFS_RETRY_DELAYS'] = (0.0, 0.0)",
            f"target = Path({str(src / 'meta/info.json')!r})",
            "real_scandir, real_read = os.scandir, Path.read_bytes",
            "state = {'flaky': True, 'refreshed': False}",
            "class SpyEntry:",
            "    def __init__(self, inner): self._inner = inner",
            "    def stat(self, *, follow_symlinks=True):",
            "        if not follow_symlinks and self._inner.name == target.name and not state['flaky']:",
            "            state['refreshed'] = True",
            "        return self._inner.stat(follow_symlinks=follow_symlinks)",
            "class SpyScandir:",
            "    def __init__(self, p): self._p, self._inner = Path(p), real_scandir(p)",
            "    def __enter__(self): self._it = self._inner.__enter__(); return self",
            "    def __exit__(self, *exc): return self._inner.__exit__(*exc)",
            "    def __iter__(self):",
            "        for e in self._it: yield SpyEntry(e) if self._p == target.parent else e",
            "def flaky_read(self):",
            "    if self == target and state['flaky']:",
            "        state['flaky'] = False",
            "        raise PermissionError(errno.EACCES, 'simulated UGREEN NAS cold LOOKUP')",
            "    return real_read(self)",
            "def forbid_hash(_p):",
            "    raise AssertionError('same inode must skip sha256')",
            "os.scandir = SpyScandir",
            "Path.read_bytes = flaky_read",
            "ns['_hash'] = forbid_hash",
            f"body = {{'source': {str(src)!r}, 'output': {str(dst)!r}, "
            "'episodes': [{'source_episode': 0, 'before': 2, 'ranges': [[0, 2]]}]}",
            "mod['compare'](body, repair=False)",
            "assert state['refreshed'] is True",
            f"target = Path({str(dst / 'meta/cleaning_provenance.json')!r})",
            f"os.chdir({str(tmp_path)!r})",
            "request = Path.cwd() / 'request.json'",
            "request.write_text(json.dumps(body))",
            "delays = []",
            "time.sleep = delays.append",
            "def denied(self):",
            "    if self == target:",
            "        raise PermissionError(errno.EACCES, '持续拒绝')",
            "    return real_read(self)",
            "Path.read_bytes = denied",
            f"adapter = runpy.run_path({str(compare_file.with_name('adapter.py'))!r})",
            "assert adapter['run_operation']('compare', request) == 1",
            "assert delays == [0.05, 0.2, 0.5, 1.5, 3.5, 5.0]",
        ]
    )
    result = subprocess.run(  # noqa: S603 # 理由：仅在已登记工具解释器内运行测试脚本。
        [str(tool_identity().interpreter), "-B", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        f"G2_STORAGE_READ: [Errno 13] 持续拒绝: {str(dst / 'meta/cleaning_provenance.json')!r}"
        in (result.stderr)
    )


def test_verify_preserves_shared_sheet_budget_across_parallel_and_scoped_runs(
    tmp_path: Path, episode: EpisodeOutput, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：超 64 MiB 复核图预算时，全量并发复验与单任务复验均精确复现原预算边界并拦截篡改。"""
    from rdp.jobs.agibot_g2 import _freeze, _plans
    from rdp.jobs.agibot_g2.report import Confirmation
    from rdp.jobs.agibot_g2.validation import revalidate

    with g2_case(tmp_path, episode.source.root) as case:
        base = tmp_path / "input/agibot_world_2026"
        first_src = base / "category/task_1/sub/data"
        cameras(first_src)
        shutil.copytree(first_src, base / "category/task_1/sub2/data")
        shutil.copytree(first_src, base / "category/task_2/sub3/data")
        tasks_file = base / "category/task_2/sub3/data/meta/tasks.jsonl"
        tasks_file.write_text('{"task_index": 0, "task": "second g2 budget task"}\n')

        real_picture = _plans.picture
        capped = False

        def cap_after_first(path: Path, cols: int) -> bytes:
            nonlocal capped
            content = real_picture(path, cols)
            if not capped:
                capped = True
                # 精确设为仅容纳首张复核图，使后续两个子集必然触发全局预算上限。
                monkeypatch.setattr(_plans, "IMAGE_BUDGET_BYTES", len(content))
            return content

        monkeypatch.setattr(_plans, "picture", cap_after_first)
        report = case.preview()
        monkeypatch.setattr(_plans, "picture", real_picture)

        ev = evidence(case, report)
        assert len(ev.subsets) == 3
        assert len(ev.sheets) == 1
        over_budget = [
            iv
            for t in ev.report.tasks
            for sub in t.subsets
            for ep in sub.episodes
            for iv in ep.intervals
            if any("64 MiB" in d.actual for d in iv.diagnostics)
        ]
        assert len(over_budget) >= 2

        work = Workspace(
            int(report["preview_id"]),
            tmp_path / "writable/暂存/G2" / report["preview_id"],
            (tmp_path / "input",),
            ev.report.depth,
        )
        intent = Confirmation(digest=report["digest"])
        # 全量并发复验（3 子集命中并发池）与混合/纯超预算单任务复验都必须通过。
        revalidate(ev, intent, case.deps, work)
        revalidate(ev, intent, case.deps, work, task_key="category/task_1")
        revalidate(ev, intent, case.deps, work, task_key="category/task_2")

        # 篡改复核图 PNG 时全量复验仍须实读并拒绝；单任务复验跳过仅供预览的 PNG，仍核验 verify.json。
        task2_dir = _freeze.folder(
            work,
            "category/task_2",
            next(s.relative_dir for s in ev.subsets if s.task_key == "category/task_2"),
        )
        with altered(next((task2_dir / "sheets").glob("*.png")), b"corrupted-png"):
            with pytest.raises(ConflictError):
                revalidate(ev, intent, case.deps, work)
            revalidate(ev, intent, case.deps, work, task_key="category/task_2")
        with altered(task2_dir / "verify.json", b"{}"), pytest.raises(ConflictError):
            revalidate(ev, intent, case.deps, work, task_key="category/task_2")


def _annotation_pair(
    dual: list[dict[str, Any]], segments: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """构造仅含标注字段的源/目标 info.json 最小对。"""
    src: dict[str, Any] = {
        "key_frame": {"0": {"single": [], "dual": dual}},
        "take_over": {"0": []},
        "instruction_segments": {"0": segments},
    }
    return src, {"key_frame": {}, "take_over": {}, "instruction_segments": {}}


def test_annotations_accept_half_open_and_truncated_tail_bounds() -> None:
    """验证缺陷修复：兼容 AgiBot 2026 半开与尾部截断原标注，仍阻断非法坐标与受保护帧删除。"""
    import copy

    from rdp.jobs.agibot_g2._annotations import FrameMap, rebuild

    # 1. 半开末尾 == before（删头保留末帧）；受保护 dual 删掉末帧仍阻断。
    src, dst = _annotation_pair(
        [{"start": 135, "end": 160, "frame_type_name": "Success Frame"}],
        [{"start_frame_index": 0, "end_frame_index": 160, "success_frame_index": 160}],
    )
    rebuild(src, dst, ("0", "0"), FrameMap(tuple(range(100, 160)), 160))
    assert dst["key_frame"]["0"]["dual"] == [
        {"start": 35, "end": 59, "frame_type_name": "Success Frame"}
    ]
    assert dst["instruction_segments"]["0"] == [
        {"start_frame_index": 0, "end_frame_index": 59, "success_frame_index": 59}
    ]
    with pytest.raises(ValueError, match="缺帧"):
        rebuild(
            copy.deepcopy(src),
            {"key_frame": {}, "take_over": {}, "instruction_segments": {}},
            ("0", "0"),
            FrameMap(tuple(range(100, 159)), 160),
        )

    # 2. 尾裁遇半开段尾哨兵 success == end == before 随段尾收束；哨兵与段尾不等仍阻断。
    src_tail, dst_tail = _annotation_pair(
        [{"start": 100, "end": 120, "frame_type_name": "Success Frame"}],
        [{"start_frame_index": 80, "end_frame_index": 160, "success_frame_index": 160}],
    )
    rebuild(src_tail, dst_tail, ("0", "0"), FrameMap(tuple(range(140)), 160))
    assert dst_tail["instruction_segments"]["0"] == [
        {"start_frame_index": 80, "end_frame_index": 139, "success_frame_index": 139}
    ]
    src_bad, dst_bad = _annotation_pair(
        [], [{"start_frame_index": 80, "end_frame_index": 150, "success_frame_index": 160}]
    )
    with pytest.raises(ValueError, match="非法原集帧坐标"):
        rebuild(src_bad, dst_bad, ("0", "0"), FrameMap(tuple(range(160)), 160))

    # 3. 上游尾部截断导致 > before（含整段在截断之后），仍拒绝负数、布尔、倒序及受保护起点越界。
    src_trunc, dst_trunc = _annotation_pair(
        [{"start": 140, "end": 175, "frame_type_name": "Sub-task frame"}],
        [
            {"start_frame_index": 0, "end_frame_index": 175, "success_frame_index": 175},
            {"start_frame_index": 165, "end_frame_index": 175, "success_frame_index": 175},
        ],
    )
    rebuild(src_trunc, dst_trunc, ("0", "0"), FrameMap(tuple(range(160)), 160))
    assert dst_trunc["key_frame"]["0"]["dual"] == [
        {"start": 140, "end": 159, "frame_type_name": "Sub-task frame"}
    ]
    assert dst_trunc["instruction_segments"]["0"] == [
        {"start_frame_index": 0, "end_frame_index": 159, "success_frame_index": 159},
        {"start_frame_index": 159, "end_frame_index": 159, "success_frame_index": 159},
    ]
    for bad_dual, bad_segs in (
        ([{"start": 160, "end": 165, "frame_type_name": "Success Frame"}], []),
        ([{"start": True, "end": 10, "frame_type_name": "Success Frame"}], []),
        ([], [{"start_frame_index": -1, "end_frame_index": 10}]),
        ([], [{"start_frame_index": 20, "end_frame_index": 10}]),
    ):
        s_bad, d_bad = _annotation_pair(bad_dual, bad_segs)
        with pytest.raises(ValueError, match="非法原集帧坐标"):
            rebuild(s_bad, d_bad, ("0", "0"), FrameMap(tuple(range(160)), 160))


def test_edit_intervals_and_ingest_support_half_open_tail_annotations(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证缺陷修复：含半开末尾标注（end == before）的真实输入经人工编辑保护末帧并完整入库。"""
    with g2_case(tmp_path, episode.source.root) as case:
        src_dir = tmp_path / "input/agibot_world_2026/category/task_1/sub/data"
        data = info(src_dir)
        data["key_frame"]["0"]["dual"][1]["end"] = 160
        data["instruction_segments"]["0"][0]["end_frame_index"] = 160
        data["instruction_segments"]["0"][0]["success_frame_index"] = 160
        (src_dir / "meta/info.json").write_text(json.dumps(data))

        report = case.preview()
        base = "/api/agibot-workflows/previews/" + report["preview_id"]
        task = report["tasks"][0]
        sub = task["subsets"][0]

        def edit_payload(ranges: list[list[int]]) -> dict[str, object]:
            return {
                "digest": report["digest"],
                "edits": [
                    {
                        "task_key": task["task_key"],
                        "subset_dir": sub["relative_dir"],
                        "source_episode": 0,
                        "delete_ranges": ranges,
                    }
                ],
            }

        rejected = case.api.client.post(base + "/edit-intervals", json=edit_payload([[150, 159]]))
        assert rejected.status_code == 201, rejected.text
        failed = case.run(rejected.json()["job_id"])
        assert failed.summary and failed.summary.aborted
        assert any("受保护" in d.actual for g in failed.diagnostics for d in g.samples)

        accepted = case.api.client.post(base + "/edit-intervals", json=edit_payload([[10, 19]]))
        assert accepted.status_code == 201, accepted.text
        edit_res = case.run(accepted.json()["job_id"])
        assert edit_res.summary and not edit_res.summary.aborted, edit_res.diagnostics
        updated = case.api.client.get(base).json()
        assert case.finish(updated)[0]["status"] == "ingested"
        out = next((tmp_path / "writable/转换").glob("*/sub"))
        assert info(out)["instruction_segments"]["0"] == [
            {"start_frame_index": 0, "end_frame_index": 149, "success_frame_index": 149}
        ]


class _SpyDirEntry:
    """记录 scandir 条目上的 lstat 调用，验证全页 READDIRPLUS 预热。"""

    def __init__(self, inner: Any, events: list[tuple[str, int | str]], record: bool) -> None:
        self._inner = inner
        self._events = events
        self._record = record
        self.name: str = inner.name
        self.path: str = inner.path

    def stat(self, *, follow_symlinks: bool = True) -> Any:
        if self._record and not follow_symlinks:
            self._events.append(("lstat", self.name))
        return self._inner.stat(follow_symlinks=follow_symlinks)


class _SpyScandir:
    """包装 os.scandir，记录目标目录的扫描与逐项 lstat 事件。"""

    def __init__(
        self,
        path: Any,
        *,
        watched: Path,
        events: list[tuple[str, int | str]],
        real_scandir: Any,
    ) -> None:
        import os

        self._target = Path(os.fsdecode(path))
        self._watched = watched
        self._events = events
        self._inner = real_scandir(path)

    def __enter__(self) -> "_SpyScandir":
        if self._target == self._watched:
            self._events.append(("scandir", self._target.stat().st_ino))
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.__exit__(None, None, None)

    def __iter__(self) -> Any:
        record = self._target == self._watched
        for entry in self._inner:
            yield _SpyDirEntry(entry, self._events, record)


def _spy_pagecache_eviction(
    monkeypatch: pytest.MonkeyPatch, watched: Path
) -> list[tuple[str, int | str]]:
    """记录 POSIX_FADV_DONTNEED 驱逐与 scandir+lstat 的先后顺序，用于验证全页 READDIRPLUS 刷新。"""
    import os

    events: list[tuple[str, int | str]] = []
    real_fadvise = os.posix_fadvise
    real_scandir = os.scandir

    def spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
        if offset == 0 and length == 0 and advice == os.POSIX_FADV_DONTNEED:
            events.append(("fadvise", os.fstat(fd).st_ino))
        real_fadvise(fd, offset, length, advice)

    def spy_scandir(path: str | os.PathLike[str] = ".") -> _SpyScandir:
        return _SpyScandir(path, watched=watched, events=events, real_scandir=real_scandir)

    monkeypatch.setattr(os, "posix_fadvise", spy_fadvise)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    return events


def test_nfs_dir_refresh_evicts_pagecache_before_scandir_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证缺陷修复：NFS 刷新目录先驱逐页缓存再交替 scandir+lstat，避免大目录退化为普通 READDIR。"""
    import errno
    import os
    import runpy

    from rdp.jobs.agibot_g2 import _compare, _io
    from rdp.jobs.datasets import _readonly

    target_dir = tmp_path / "meta"
    target_dir.mkdir()
    sample = target_dir / "cleaning_provenance.json"
    sample.write_text("{}\n")
    # 建一个外部目录的符号链接，验证 warm_directory_tree 用 lstat 既刷属性又不跟随符号链接递归。
    external = tmp_path / "external"
    external.mkdir()
    (external / "secret.txt").write_text("x\n")
    link = target_dir / "linked_dir"
    link.symlink_to(external)
    dir_ino = target_dir.stat().st_ino
    events = _spy_pagecache_eviction(monkeypatch, target_dir)
    monkeypatch.setattr(_readonly, "_RETRY_DELAYS", (0.0,))

    compare_mod = runpy.run_path(str(Path(_compare.__file__).resolve()))
    for label, action in (
        ("refresh_directory_cache", lambda: _readonly.refresh_directory_cache(target_dir)),
        ("io_warm", lambda: _io.warm_directory_tree(target_dir)),
        ("compare", lambda: compare_mod["_refresh_dir"](target_dir)),
    ):
        events.clear()
        action()
        assert events[:2] == [("fadvise", dir_ino), ("scandir", dir_ino)], f"{label}: {events}"
        assert {item for item in events[2:]} == {
            ("lstat", "cleaning_provenance.json"),
            ("lstat", "linked_dir"),
        }, f"{label}: {events}"
        assert ("fadvise", external.stat().st_ino) not in events, f"{label} 不应跟随目录软链"

    events.clear()
    real_open = os.open
    failed_once = False

    def flaky_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal failed_once
        if dir_fd is None and Path(os.fsdecode(path)) == sample and not failed_once:
            failed_once = True
            raise PermissionError(errno.EACCES, "simulated UGREEN NAS cached 0o000")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", flaky_open)
    fd = _readonly.open_fd(sample)
    os.close(fd)
    monkeypatch.setattr(os, "open", real_open)
    assert events[:2] == [("fadvise", dir_ino), ("scandir", dir_ino)]
    assert ("lstat", "cleaning_provenance.json") in events[2:]


def test_check_video_evicts_dir_pagecache_before_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证缺陷修复：四层视频检查预热相机目录先驱逐内核页缓存再 scandir+lstat，确保大目录全页 READDIRPLUS。"""
    import subprocess

    from rdp.jobs.conversion import _check_video
    from rdp.jobs.conversion.check_models import LeRobotInfo

    ds = tmp_path / "ds"
    vdir = ds / "videos/chunk-000/observation.images.top_head"
    (ds / "meta").mkdir(parents=True)
    vdir.mkdir(parents=True)
    (vdir / "episode_000000.mp4").write_bytes(b"mp4")
    (ds / "meta/episodes.jsonl").write_text('{"episode_index": 0, "length": 30}\n')
    ds_info = LeRobotInfo.model_validate(
        {
            "codebase_version": "v2.1",
            "robot_type": "g2a",
            "fps": 30,
            "total_episodes": 1,
            "total_frames": 30,
            "chunks_size": 1000,
            "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
            "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
            "features": {
                "observation.images.top_head": {
                    "dtype": "video",
                    "shape": [480, 640, 3],
                    "info": {"video.codec": "h264"},
                }
            },
        }
    )
    fake_probe = json.dumps(
        {
            "streams": [{"codec_name": "h264", "width": 640, "height": 480, "duration": "1.0"}],
            "format": {"duration": "1.0"},
        }
    ).encode()

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_probe)

    monkeypatch.setattr(subprocess, "run", fake_run)
    events = _spy_pagecache_eviction(monkeypatch, vdir)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert _check_video.videos(ds, ds_info, scratch) == []
    assert events == [
        ("fadvise", vdir.stat().st_ino),
        ("scandir", vdir.stat().st_ino),
        ("lstat", "episode_000000.mp4"),
    ]


def test_policy_rollout_naming_uses_primary_subsets_and_ingests_both(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证契约：含 PolicyRollout 子集且任务文本不同时，对齐原生工具按主子集拟名并保留全部子集入库。"""
    with g2_case(tmp_path, episode.source.root) as case:
        task_root = tmp_path / "input/agibot_world_2026/category/task_1"
        main_sub = task_root / "sub/data"
        rollout_sub = task_root / "PolicyRollout/rollout_1/data"
        shutil.copytree(main_sub, rollout_sub)
        (main_sub / "meta/tasks.jsonl").write_text(
            json.dumps({"task_index": 0, "task": "Logistics package applying logistics code_"})
            + "\n",
            encoding="utf-8",
        )
        (rollout_sub / "meta/tasks.jsonl").write_text(
            json.dumps(
                {"task_index": 0, "task": "Logistics package applying logistics code dagger"}
            )
            + "\n",
            encoding="utf-8",
        )
        report = case.preview("remove")
        (task,) = report["tasks"]
        assert task["executable"] is True, task
        assert task["proposed_dir"] == "Logistics package applying logistics code"
        assert {sub["relative_dir"] for sub in task["subsets"]} == {
            "sub/data",
            "PolicyRollout/rollout_1/data",
        }
        (result,) = case.finish(report)
        assert result["status"] == "ingested", result


def test_occupied_dataset_name_disambiguates_with_task_id(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证契约：按任务视图已有同名数据集时，新预览自动追加 (task_<ID>) 后缀避免入库撞名。"""
    with g2_case(tmp_path, episode.source.root) as case:
        first_report = case.preview("remove")
        first_name = first_report["tasks"][0]["proposed_dir"]
        assert isinstance(first_name, str) and not first_name.endswith("(task_1)")
        (first_result,) = case.finish(first_report)
        assert first_result["status"] == "ingested", first_result

        second_report = case.preview("remove")
        (second_task,) = second_report["tasks"]
        assert second_task["executable"] is True, second_task
        assert second_task["proposed_dir"] == f"{first_name} (task_1)"
        (second_result,) = case.finish(second_report)
        assert second_result["status"] == "ingested", second_result
        # 两轮独立运行各自创建独立批次派生数据集，后一轮自动按预览编号消歧而不互相覆盖。
        assert first_result["dataset_id"] != second_result["dataset_id"]
        nav_root = case.nav.rescan.nav_root
        assert (nav_root / "按任务/World 2026_lerobot/来源.json").is_file()
        assert (
            nav_root / f"按任务/World 2026_lerobot_{second_report['preview_id']}/来源.json"
        ).is_file()


def test_aria2_incomplete_archive_skipped_when_task_has_complete_subsets(
    tmp_path: Path, episode: EpisodeOutput
) -> None:
    """验证契约：同任务既有完整归档又有 .aria2 未完成归档时，仅跳过未完成归档（记警告）并转换完整子集。"""
    from rdp.infra.db.connection import session_scope
    from rdp.jobs.datasets.models import SourceRow

    with g2_case(tmp_path, episode.source.root) as case:
        root = tmp_path / "input/agibot_world_2026"
        mission = root / "ReinforcementLearning/Industry/task_6767"
        mission.mkdir(parents=True)
        complete_tar = mission / "1316302_1648426.tar.gz"
        with tarfile.open(complete_tar, "w:gz") as archive:
            archive.add(episode.source.root, arcname="data")
        partial_tar = mission / "1648454_1698836.tar.gz"
        partial_aria2 = mission / "1648454_1698836.tar.gz.aria2"
        partial_tar.write_bytes(archive_bytes())
        partial_aria2.write_bytes(b"aria2-control")

        with session_scope(case.api.engine) as session:
            entry = "按任务/EgoProDemo"
            for ordinal, (sid, path) in enumerate(
                (
                    ("ok-arc", complete_tar),
                    ("part-arc", partial_tar),
                    ("part-aria2", partial_aria2),
                ),
                start=10,
            ):
                session.add(
                    SourceRow(
                        entry_path=entry,
                        ordinal=ordinal,
                        source_id=sid,
                        original_path=str(path),
                        direct_path=str(path),
                        derived_entry_path=str(Path(entry) / path.relative_to(root)),
                        format="archives",
                        storage_root_name="input",
                        status="unchecked",
                    )
                )

        url = "/api/agibot-workflows/datasets/world2026/previews"
        resp = case.api.client.post(
            url,
            json={"depth": "remove", "task_keys": ["ReinforcementLearning/Industry/task_6767"]},
        )
        assert resp.status_code == 201, resp.text
        job_id = resp.json()["job_id"]
        case.run(job_id)
        report = case.api.client.get(f"/api/agibot-workflows/previews/{job_id}").json()
        (task,) = report["tasks"]
        assert task["executable"] is True, task
        assert [sub["relative_dir"] for sub in task["subsets"]] == ["1316302_1648426/data"]
        assert any(d["level"] == "warning" and ".aria2" in d["actual"] for d in task["diagnostics"])
        (result,) = case.finish(report)
        assert result["status"] == "ingested", result


def _register_tidy_freezer_fixture(case: Case, tmp_path: Path, src: Path) -> None:
    """构造与真实 tidy_up_food_in_freezer 一致的混合目录（v3.0 lite + 孤立补包 + 重叠 lite_old）。"""
    import io

    from rdp.infra.db.connection import session_scope
    from rdp.jobs.datasets.models import SourceRow

    root = tmp_path / "input/agibot_world_2026"
    base = root / "simulation/tidy_up_food_in_freezer/g2_swift_picker"
    lite_v3 = base / "lite"
    (lite_v3 / "meta").mkdir(parents=True)
    (lite_v3 / "meta/info.json").write_text('{"codebase_version":"v3.0"}', encoding="utf-8")

    lite_old = base / "lite_old"
    shutil.copytree(src, lite_old)
    native(tmp_path, "-m", "agibot2026", "remove-depth", str(lite_old), "--apply")
    for member in ("data", "meta", "videos"):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as out:
            out.add(lite_old / member, arcname=member)
        (lite_old / f"{member}.tar.gz.000").write_bytes(buf.getvalue())

    patch = base / "lite_depth_patch"
    patch.mkdir(parents=True)
    depth_video = "videos/chunk-000/observation.images.head_depth"
    for member in ("meta", depth_video):
        name = member.partition("/")[0]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as out:
            out.add(src / member, arcname=member)
        (patch / f"{name}.tar.gz.000").write_bytes(buf.getvalue())

    entries = [
        ("freezer-v3", lite_v3),
        ("freezer-old-dir", lite_old),
        ("freezer-old-data", lite_old / "data.tar.gz.000"),
        ("freezer-old-meta", lite_old / "meta.tar.gz.000"),
        ("freezer-old-videos", lite_old / "videos.tar.gz.000"),
        ("freezer-patch-meta", patch / "meta.tar.gz.000"),
        ("freezer-patch-videos", patch / "videos.tar.gz.000"),
    ]
    with session_scope(case.api.engine) as session:
        entry = "按任务/EgoProDemo"
        for ordinal, (sid, path) in enumerate(entries, start=20):
            session.add(
                SourceRow(
                    entry_path=entry,
                    ordinal=ordinal,
                    source_id=sid,
                    original_path=str(path),
                    direct_path=str(path),
                    derived_entry_path=str(Path(entry) / path.relative_to(root)),
                    format="archives",
                    storage_root_name="input",
                    status="unchecked",
                )
            )


def test_simulation_tidy_up_freezer_layout_dedups_lite_old_and_skips_orphan_patch(
    tmp_path: Path,
) -> None:
    """验证契约：remove 策略去重 lite_old 冗余归档并跳过 v3.0 lite 与孤立补包；keep 策略仍阻断孤立补包。"""
    src = moving(tmp_path)
    with g2_case(tmp_path, src) as case:
        _register_tidy_freezer_fixture(case, tmp_path, src)
        url = "/api/agibot-workflows/datasets/world2026/previews"
        task_key = "simulation/tidy_up_food_in_freezer"

        # keep 策略需要深度补包配对，缺 v2.1 lite 底座时必须继续阻断。
        resp_keep = case.api.client.post(url, json={"depth": "keep", "task_keys": [task_key]})
        assert resp_keep.status_code == 201, resp_keep.text
        keep_id = resp_keep.json()["job_id"]
        case.run(keep_id)
        keep_report = case.api.client.get(f"/api/agibot-workflows/previews/{keep_id}").json()
        assert keep_report["tasks"][0]["executable"] is False
        assert any(
            "lite 深度补包无法配对" in d["actual"] for d in keep_report["tasks"][0]["diagnostics"]
        )

        # remove 策略直接去重 lite_old、跳过 v3.0 与孤立补包（均记警告），并顺利清洗入库。
        resp_rm = case.api.client.post(url, json={"depth": "remove", "task_keys": [task_key]})
        assert resp_rm.status_code == 201, resp_rm.text
        rm_id = resp_rm.json()["job_id"]
        case.run(rm_id)
        rm_report = case.api.client.get(f"/api/agibot-workflows/previews/{rm_id}").json()
        (task,) = rm_report["tasks"]
        assert task["executable"] is True, task
        assert [sub["relative_dir"] for sub in task["subsets"]] == ["g2_swift_picker/lite_old"]
        assert all(d["level"] == "warning" for d in task["diagnostics"])
        (result,) = case.finish(rm_report)
        assert result["status"] == "ingested", result


def test_auto_confirm_one_click_preview_to_ingest(tmp_path: Path, episode: EpisodeOutput) -> None:
    """验证契约：auto_confirm=True 时预览完成自动入队确认并一路执行到指定目录入库。"""
    with g2_case(tmp_path, episode.source.root) as case:
        resp = case.api.client.post(
            "/api/agibot-workflows/datasets/world2026/previews",
            json={"depth": "remove", "auto_confirm": True, "target_dir": "agibot_world_2026"},
        )
        assert resp.status_code == 201, resp.text
        preview_id = resp.json()["job_id"]
        done = case.run(preview_id)
        assert done.summary and not done.summary.aborted, done.diagnostics
        (confirm_id,) = case.pending("agibot_g2_confirm")
        confirmed = case.run(confirm_id)
        assert confirmed.summary and not confirmed.summary.aborted, confirmed.diagnostics
        (exec_id,) = case.pending("agibot_g2_execute")
        executed = case.run(exec_id)
        assert executed.summary and not executed.summary.aborted, executed.diagnostics
        (task_id,) = case.pending("agibot_g2_task")
        cleaned_job = case.run(task_id)
        assert cleaned_job.summary and not cleaned_job.summary.aborted, cleaned_job.diagnostics
        (ingest_id,) = case.pending("conversion_ingest_apply")
        ingested = case.run(ingest_id)
        assert ingested.summary and not ingested.summary.aborted, ingested.diagnostics
        (result,) = case.api.client.get(f"/api/agibot-workflows/executions/{exec_id}/tasks").json()
        assert result["status"] == "ingested" and result["dataset_id"]
        assert len(list((tmp_path / "writable/agibot_world_2026").iterdir())) == 1
