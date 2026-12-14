"""内置模型架构准入预设模板库（领域层，Platform v2 M2-B）。

内置 LingBot-VLA v2 与 LeRobot 0.3/0.4/0.5/0.6+ 通用基础档位及空白模板，
供「从预置模板创建」与单测复用；模板只读，不在导入时访问数据库或磁盘。
"""

from rdp.models.schemas import CheckSpec, ManualChecklistItemDef, ModelTemplate

# LingBot-VLA v2 经典 VLA 5 项 L3 人工复核清单，仅供人工核对。
LINGBOT_VLA_MANUAL_CHECKLIST: tuple[ManualChecklistItemDef, ...] = (
    ManualChecklistItemDef(
        key="state_action_semantics",
        title="关节/末端维度语义与顺序",
        description="核对左右臂、底盘与关节/位姿排布是否与训练配置一致。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="gripper_direction_range",
        title="夹爪开合方向与数值量程",
        description="核对夹爪维度的极值与开合符号约定（如 0=闭合/1=张开 或物理行程），避免符号反转。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="camera_views_resolution",
        title="相机视角与分辨率",
        description="核对主视角/腕部视角命名、分辨率、画幅比与深度通道标记是否满足模型视觉输入。",
        required=True,
    ),
    ManualChecklistItemDef(
        key="task_instruction_quality",
        title="任务指令质量",
        description="抽查语言指令是否清晰准确、无乱码或无意义占位符，与实际演示动作语义一致。",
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
    """保留已有人工清单，架构模板不再选择自动校验规则。"""
    return CheckSpec(manual_checklist=LINGBOT_VLA_MANUAL_CHECKLIST)


BUILTIN_TEMPLATES: tuple[ModelTemplate, ...] = (
    ModelTemplate(
        template_id="lingbot_vla_v2",
        slug="lingbot_vla_v2",
        name="LingBot-VLA v2",
        summary="统一 11 项校验，5 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="lerobot_0_4",
        check_spec=lingbot_vla_v2_spec(),
    ),
    ModelTemplate(
        template_id="lerobot_0_3",
        slug="lerobot_0_3_base",
        name="LeRobot 0.3.x (v2.0)",
        summary="统一 11 项校验，3 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="lerobot_0_3",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_3", manual_checklist=_GENERIC_LEROBOT_CHECKLIST
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_4",
        slug="lerobot_0_4_base",
        name="LeRobot 0.4.x (v2.1)",
        summary="统一 11 项校验，3 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="lerobot_0_4",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_4", manual_checklist=_GENERIC_LEROBOT_CHECKLIST
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_5",
        slug="lerobot_0_5_base",
        name="LeRobot 0.5.x (v3.0)",
        summary="统一 11 项校验，3 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="lerobot_0_5",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_5", manual_checklist=_GENERIC_LEROBOT_CHECKLIST
        ),
    ),
    ModelTemplate(
        template_id="lerobot_0_6_plus",
        slug="lerobot_0_6_plus_base",
        name="LeRobot 0.6.x+ (v3.0+/language)",
        summary="统一 11 项校验，3 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="lerobot_0_6_plus",
        check_spec=CheckSpec(
            lerobot_profile="lerobot_0_6_plus", manual_checklist=_GENERIC_LEROBOT_CHECKLIST
        ),
    ),
    ModelTemplate(
        template_id="blank",
        slug="custom_architecture",
        name="空白自定义模板",
        summary="统一 11 项校验，0 项人工核对",
        description="所有架构使用相同的 LeRobot 校验工具。模板只提供架构信息和人工核对清单。",
        lerobot_profile="custom",
        check_spec=CheckSpec(lerobot_profile="custom"),
    ),
)

_TEMPLATE_BY_ID: dict[str, ModelTemplate] = {item.template_id: item for item in BUILTIN_TEMPLATES}


def list_templates() -> tuple[ModelTemplate, ...]:
    """返回全部内置模型架构预设模板（只读元组）。"""
    return BUILTIN_TEMPLATES


def get_template(template_id: str) -> ModelTemplate | None:
    """按 template_id 查找内置预设模板；不存在返回 None。"""
    return _TEMPLATE_BY_ID.get(template_id)
