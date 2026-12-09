"""内置模型架构准入预设模板库（领域层，Platform v2 M2-B）。

内置 LingBot-VLA v2 与 LeRobot 0.3/0.4/0.5/0.6+ 通用基础档位及空白模板，
供「从预置模板创建」与单测复用；模板只读，不在导入时访问数据库或磁盘。
"""

from rdp.models.schemas import CheckSpec, ManualChecklistItemDef, ModelTemplate

# LingBot-VLA v2 经典 VLA 5 项 L3 人工复核清单，与 L3 证据摘要包字段一一对应。
LINGBOT_VLA_MANUAL_CHECKLIST: tuple[ManualChecklistItemDef, ...] = (
    ManualChecklistItemDef(
        key="state_action_semantics",
        title="关节/末端维度语义与顺序",
        description="结合 L3 state_names/action_names 与各维分布范围，核对左右臂、底盘与关节/位姿排布是否与训练配置一致。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="gripper_direction_range",
        title="夹爪开合方向与数值量程",
        description="核对夹爪维度在 L3 范围统计中的极值与开合符号约定（如 0=闭合/1=张开 或物理行程），避免符号反转。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="camera_views_resolution",
        title="相机视角与分辨率",
        description="核对 L3 video_keys 的主视角/腕部视角命名、分辨率、画幅比与深度通道标记是否满足模型视觉输入。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="task_instruction_quality",
        title="任务指令质量",
        description="抽查 L3 sample_tasks 语言指令是否清晰准确、无乱码或无意义占位符，与实际演示动作语义一致。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="coordinate_unit_consistency",
        title="坐标与单位一致性",
        description="核对关节弧度/角度、末端米/毫米及坐标系定义（基座系/末端系/相对增量）是否符合架构预处理要求。",
        required=True,
    ),
)

# 通用机器人策略训练基础 3 项 L3 复核清单。
_GENERIC_LEROBOT_CHECKLIST: tuple[ManualChecklistItemDef, ...] = (
    ManualChecklistItemDef(
        key="state_action_semantics",
        title="状态与动作维度语义核对",
        description="核对 observation.state 与 action 的维度数量、名称顺序及取值范围是否与训练配置一致。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="camera_views_resolution",
        title="相机视角与分辨率核对",
        description="核对各路视频流编码、分辨率与视角对应关系是否满足模型输入要求。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="task_instruction_quality",
        title="任务指令质量核对",
        description="抽查任务指令文本是否非空、语意准确且与演示数据一致。",
        required=False,
    ),
)


def lingbot_vla_v2_spec() -> CheckSpec:
    """构造 LingBot-VLA v2 完整准入规范（支持 LeRobot 2.1/3.0、零 B 帧、标量解包、v3 字符串索引、3+ 相机与 5 项 L3 清单）。"""
    return CheckSpec(
        lerobot_profile="lerobot_0_4",
        allowed_versions=("2.1", "3.0"),
        forbid_path_whitespace=True,
        min_fps=1.0,
        max_fps_warn=60.0,
        max_state_dim_warn=32,
        require_zero_b_frames=True,
        require_scalar_columns_unwrapped=True,
        require_v3_tasks_string_index=True,
        sample_episodes=3,
        min_episode_frames_warn=50,
        min_cameras_warn=3,
        wide_aspect_ratio_warn=2.4,
        same_frame_overall_threshold=0.95,
        same_frame_dim_threshold=0.70,
        range_jump_ratio_warn=10.0,
        outlier_abs_warn=1e4,
        manual_checklist=LINGBOT_VLA_MANUAL_CHECKLIST,
    )


BUILTIN_TEMPLATES: tuple[ModelTemplate, ...] = (
    ModelTemplate(
        template_id="lingbot_vla_v2",
        slug="lingbot_vla_v2",
        name="LingBot-VLA v2",
        summary="完整 VLA 准入规则（LeRobot 2.1/3.0、禁路径空格、0 B-frames、标量列解包、单/双目 L2 提醒、5 项人工复核）",
        description=(
            "面向 LingBot-VLA v2 多视角机器人策略训练的完整准入模板："
            "L1 严格校验 LeRobot v2.1/v3.0、路径不含空格、视频零 B 帧、数值无 NaN/Inf、"
            "shape:[1] 标量列非列表存储、v3 tasks.parquet 字符串索引、无空白/占位假任务指令及 Parquet/视频文件对称性；"
            "少于 3 路相机（合法单/双目）在 L2 标为 warning 而非 L1 硬阻断，并提示 action==state 同帧拷贝与超宽画幅比，"
            "附带 5 项经典 VLA L3 人工复核清单。"
        ),
        lerobot_profile="lerobot_0_4",
        check_spec=lingbot_vla_v2_spec(),
    ),
    ModelTemplate(
        template_id="lerobot_0_3",
        slug="lerobot_0_3_base",
        name="LeRobot 0.3.x (v2.0)",
        summary="LeRobot 0.3.x / v2.0 通用基础准入档位",
        description="兼容 LeRobot 0.3.x（v2.0 JSONL 元数据与单集 parquet/mp4），默认放宽 B 帧与相机路数下限。",
        lerobot_profile="lerobot_0_3",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_3",
            allowed_versions=("2.0",),
            forbid_path_whitespace=True,
            min_fps=1.0,
            max_fps_warn=60.0,
            max_state_dim_warn=64,
            require_zero_b_frames=False,
            sample_episodes=3,
            min_episode_frames_warn=30,
            min_cameras_warn=1,
            wide_aspect_ratio_warn=2.6,
            manual_checklist=_GENERIC_LEROBOT_CHECKLIST,
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_4",
        slug="lerobot_0_4_base",
        name="LeRobot 0.4.x (v2.1)",
        summary="LeRobot 0.4.x / v2.1 通用基础准入档位",
        description="面向 LeRobot 0.4.x（v2.1 + episodes_stats.jsonl）的通用基础检测规则。",
        lerobot_profile="lerobot_0_4",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_4",
            allowed_versions=("2.1",),
            forbid_path_whitespace=True,
            min_fps=1.0,
            max_fps_warn=60.0,
            max_state_dim_warn=64,
            require_zero_b_frames=True,
            sample_episodes=3,
            min_episode_frames_warn=30,
            min_cameras_warn=1,
            wide_aspect_ratio_warn=2.4,
            manual_checklist=_GENERIC_LEROBOT_CHECKLIST,
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_5",
        slug="lerobot_0_5_base",
        name="LeRobot 0.5.x (v3.0)",
        summary="LeRobot 0.5.x / v3.0 合片格式通用基础准入档位",
        description="面向 LeRobot 0.5.x（v3.0 episodes parquet + tasks.parquet + 合片数据/视频）的通用基础检测规则。",
        lerobot_profile="lerobot_0_5",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_5",
            allowed_versions=("3.0",),
            forbid_path_whitespace=True,
            min_fps=1.0,
            max_fps_warn=60.0,
            max_state_dim_warn=64,
            require_zero_b_frames=True,
            sample_episodes=3,
            min_episode_frames_warn=30,
            min_cameras_warn=1,
            wide_aspect_ratio_warn=2.4,
            manual_checklist=_GENERIC_LEROBOT_CHECKLIST,
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_6_plus",
        slug="lerobot_0_6_plus_base",
        name="LeRobot 0.6.x+ (v3.0+/language)",
        summary="LeRobot 0.6.x+（含 language dtype / tools 扩展）通用基础档位",
        description="面向 LeRobot 0.6.x+ 演进格式（支持 v3.0/v3.1 与 language/tools 特征声明）的通用基础检测规则。",
        lerobot_profile="lerobot_0_6_plus",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_6_plus",
            allowed_versions=("3.0", "3.1"),
            forbid_path_whitespace=True,
            min_fps=1.0,
            max_fps_warn=60.0,
            max_state_dim_warn=64,
            require_zero_b_frames=True,
            sample_episodes=3,
            min_episode_frames_warn=30,
            min_cameras_warn=1,
            wide_aspect_ratio_warn=2.4,
            manual_checklist=_GENERIC_LEROBOT_CHECKLIST,
        ),
    ),
    ModelTemplate(
        template_id="blank",
        slug="custom_architecture",
        name="空白自定义模板",
        summary="最小默认约束，允许管理员从零自定义全部 L1/L2 阈值与人工复核清单",
        description="兼容 LeRobot v2.0/v2.1/v3.0 且关闭严苛可选门槛的空白起点模板。",
        lerobot_profile="custom",
        check_spec=CheckSpec(
            lerobot_profile="custom",
            allowed_versions=("2.0", "2.1", "3.0"),
            forbid_path_whitespace=False,
            min_fps=1.0,
            max_fps_warn=None,
            max_state_dim_warn=None,
            require_zero_b_frames=False,
            sample_episodes=3,
            min_episode_frames_warn=1,
            min_cameras_warn=0,
            wide_aspect_ratio_warn=4.0,
            manual_checklist=(),
        ),
    ),
)

_TEMPLATE_BY_ID: dict[str, ModelTemplate] = {item.template_id: item for item in BUILTIN_TEMPLATES}


def list_templates() -> tuple[ModelTemplate, ...]:
    """返回全部内置模型架构预设模板（只读元组）。"""
    return BUILTIN_TEMPLATES


def get_template(template_id: str) -> ModelTemplate | None:
    """按 template_id 查找内置预设模板；不存在返回 None。"""
    return _TEMPLATE_BY_ID.get(template_id)
