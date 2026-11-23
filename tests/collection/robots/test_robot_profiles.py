"""M5-01 验收：只读仓库说明档，经真实应用验证读取；不连接机器人。"""

from pathlib import Path

import pytest
from pydantic import SecretStr

from rdp.api.robot_profiles import configure_robot_profiles
from rdp.collection.profile import find_profile_by_model, load_robot_profiles
from rdp.infra.diagnostics import InputError
from tests._paths import REPO_ROOT
from tests.accounts.account_api_support import add_actor, api_case

PROFILES = REPO_ROOT / "profiles"


@pytest.mark.parametrize("invalid", ["missing_join", "node_name"])
def test_ros_node_condition_requires_join_and_full_node_name(tmp_path: Path, invalid: str) -> None:
    """M5-11 验收 4：完整节点名可加载，缺少加入环境或节点名不合法则拒绝整份说明档。"""
    source = (PROFILES / "r1lite.toml").read_text()
    source = source.replace(
        "readiness = [",
        'readiness = [\n  { check = "ros_node_visible", value = "/HDAS", reason = "节点须报到" },',
    )
    path = tmp_path / "r1lite.toml"
    path.write_text(source)
    assert load_robot_profiles(tmp_path)[0].ros.readiness[0].value == "/HDAS"
    if invalid == "missing_join":
        start = source.index("[ros.join]")
        end = source.index("[[joint_group]]", start)
        source = source[:start] + source[end:]
        expected = "ros.join"
    else:
        source = source.replace('value = "/HDAS"', 'value = "HDAS; echo injected"')
        expected = "完整节点名"
    path.write_text(source)
    with pytest.raises(InputError) as caught:
        load_robot_profiles(tmp_path)
    assert expected in caught.value.diagnostics[0].actual


def test_member_reads_profiles_and_paired_joint_sources(tmp_path: Path) -> None:
    """验收 1：登录成员可读两份正式文件，R1 Lite 四组来源成对，AutoLife 有未知事实。"""
    with api_case(tmp_path) as case:
        configure_robot_profiles(case.app, profiles_dir=PROFILES)
        assert case.client.get("/api/robot-profiles").status_code == 401
        add_actor(case)
        assert case.login("member", SecretStr("member-updated-value")).status_code == 200
        response = case.client.get("/api/robot-profiles")
        assert response.status_code == 200
        items = {item["profile"]: item for item in response.json()["items"]}
        assert set(items) == {"autolife", "r1lite"}
        assert items["autolife"]["unknown_count"] > 0
        assert items["r1lite"]["model"] == "Galaxea R1 Lite"
        assert items["r1lite"]["version"] == 4
        response = case.client.get("/api/robot-profiles/r1lite")
        assert response.status_code == 200
        groups = {group["name"]: group for group in response.json()["joint_group"]}
        for name, count, observation, target in (
            (
                "left_arm",
                6,
                "/hdas/feedback_arm_left",
                "/motion_target/target_joint_state_arm_left",
            ),
            (
                "right_arm",
                6,
                "/hdas/feedback_arm_right",
                "/motion_target/target_joint_state_arm_right",
            ),
            (
                "left_gripper",
                1,
                "/hdas/feedback_gripper_left",
                "/motion_target/target_position_gripper_left",
            ),
            (
                "right_gripper",
                1,
                "/hdas/feedback_gripper_right",
                "/motion_target/target_position_gripper_right",
            ),
        ):
            assert groups[name]["joint_count"] == count
            assert groups[name]["observation"]["topic"] == observation
            assert groups[name]["target"]["topic"] == target
        assert {"torso", "chassis"} <= groups.keys()
        assert {camera["name"] for camera in response.json()["camera"]} == {
            "head_left",
            "head_right",
            "wrist_left",
            "wrist_right",
        }
        cameras = {camera["name"]: camera for camera in response.json()["camera"]}
        assert (cameras["head_left"]["stereo_eye"], cameras["head_left"]["stereo_partner"]) == (
            "left",
            "head_right",
        )
        assert (cameras["head_right"]["stereo_eye"], cameras["head_right"]["stereo_partner"]) == (
            "right",
            "head_left",
        )
        assert case.client.get("/api/robot-profiles/autolife").status_code == 200


@pytest.mark.parametrize("invalid", ["extra", "missing_dimension"])
def test_bad_profile_rejects_loading_with_file_and_key(tmp_path: Path, invalid: str) -> None:
    """验收 2：未知键或关节名和个数均缺使整批读取失败，诊断指出文件和键路径。"""
    source = (PROFILES / "r1lite.toml").read_text(encoding="utf-8")
    if invalid == "extra":
        source = 'unexpected = "not-a-profile-fact"\n' + source
        expected_key = "unexpected"
    else:
        source = source.replace("joint_count = 6\n", "", 1)
        expected_key = "joint_group.0"
    path = tmp_path / "broken.toml"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(InputError) as caught:
        load_robot_profiles(tmp_path)
    diagnostic = caught.value.diagnostics[0]
    assert {item.key: item.value for item in diagnostic.objects} == {
        "file": str(path),
        "key": expected_key,
    }
    assert diagnostic.rule.startswith("robot_profile.")
    assert diagnostic.actual and diagnostic.expected


def test_find_profile_by_registered_model() -> None:
    """验收 3：按登记的型号精确匹配；没有 Profile 的型号返回 None。"""
    profiles = load_robot_profiles(PROFILES)
    profile = find_profile_by_model(profiles, "Galaxea R1 Lite")
    assert profile is not None and profile.profile == "r1lite"
    assert find_profile_by_model(profiles, "unknown-model") is None


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (
            'stereo_eye = "left"\nstereo_partner = "missing"',
            'stereo_eye = "right"\nstereo_partner = "left"',
        ),
        (
            'stereo_eye = "left"\nstereo_partner = "right"',
            'stereo_eye = "left"\nstereo_partner = "left"',
        ),
        (
            'stereo_eye = "left"\nstereo_partner = "right"',
            'stereo_eye = "right"\nstereo_partner = "missing"',
        ),
        ('stereo_eye = "left"', ""),
        ('stereo_partner = "right"', ""),
    ],
    ids=["missing-partner", "same-eye", "not-reciprocal", "eye-only", "partner-only"],
)
def test_stereo_pair_requires_existing_opposite_reciprocal_camera(
    tmp_path: Path, left: str, right: str
) -> None:
    """双目事实契约：字段成对出现，伙伴存在、目别相反且互相指回，否则拒绝加载。"""
    source = (PROFILES / "r1lite.toml").read_text(encoding="utf-8").split("[[camera]]", 1)[0]
    path = tmp_path / "stereo.toml"
    path.write_text(
        source + f'[[camera]]\nname = "left"\n{left}\n[[camera]]\nname = "right"\n{right}\n',
        encoding="utf-8",
    )
    with pytest.raises(InputError) as caught:
        load_robot_profiles(tmp_path)
    assert "双目" in caught.value.diagnostics[0].actual
