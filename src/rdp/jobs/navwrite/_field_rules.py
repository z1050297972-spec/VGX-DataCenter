"""字段编辑的纯规则（M1.5-02）：统一可编辑白名单及分页投影，拒绝身份、路径和推导字段。

标准库容器即可表达局部修改；不引入 JSON Patch 依赖，避免把任意 JSON 路径变成写入权限。
"""

import copy
from pathlib import PurePosixPath
from typing import cast

from sqlalchemy import Engine

from rdp.collection._references import references as collection_references
from rdp.collection.information import CollectionInformation, read_collection
from rdp.collection.models import MethodRow
from rdp.infra.db.connection import session_scope
from rdp.jobs.datasets.reading import scene_values
from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.datasets.vocabulary import UNLABELED
from rdp.jobs.errors import JobInputError
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.field_models import (
    EditableField,
    FieldEdit,
    FieldEditParameters,
    FieldValue,
)
from rdp.jobs.navwrite.policy import DATA_ORIGINS

# 信息文件按14项固定顺序登记，第4项由统计作业计算，不接受文字覆盖（M1.5-07）。
SIZE_FIELD_INDEX = 3

INFO_LABELS = (
    ("title", "标题"),
    ("robot_model", "机器人型号"),
    ("scene", "场景"),
    ("tasks", "任务"),
    ("subtask_notes", "子任务"),
    ("fps", "FPS"),
    ("data_origin", "数据来源"),
    ("collection", "采集信息"),
)
TASK_LABELS = (("display_name", "任务名"), ("description", "描述"), ("source_ids", "关联数据块"))
SOURCE_LABELS = (
    ("source_role", "数据块用途"),
    ("validation_status", "人工核验结论"),
    ("notes", "数据块说明"),
)


def objects(document: JsonObject, key: str) -> list[JsonObject]:
    """拒绝坏数组，不跳过坏条目冒充完整表单。"""
    values = document.get(key)
    if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
        raise nav_input_error("NAV_FIELDS", f"{key} 必须是对象数组")
    return cast(list[JsonObject], values)


def page_fields(
    document: str, payload: JsonObject, offset: int, limit: int
) -> tuple[int, tuple[EditableField, ...]]:
    """只投影请求页的可编辑值，保留绝对条目下标用于后续补丁定位。"""
    fields: list[EditableField] = []
    if document == "数据集信息.json":
        if offset:
            return 1, ()
        for key, label in INFO_LABELS:
            fields.append(
                _field(
                    (key,),
                    label,
                    list(scene_values(payload.get(key)))
                    if key == "scene"
                    else payload.get(
                        key, [] if key == "tasks" else "未知" if key == "data_origin" else ""
                    ),
                    multiple=key in {"scene", "tasks"},
                )
            )
        for index, item in enumerate(objects(payload, "fields")):
            if item.get("number") == 4 and item.get("name") == "数据大小":
                continue
            fields.append(
                _field(
                    ("fields", index, "value_markdown"),
                    f"第 {item.get('number', index + 1)} 项：{item.get('name', '')}",
                    item.get("value_markdown"),
                )
            )
        return 1, tuple(fields)
    array = "tasks" if document == "子任务.json" else "sources"
    rows = objects(payload, array)
    labels = TASK_LABELS if array == "tasks" else SOURCE_LABELS
    for index, item in enumerate(rows[offset : offset + limit], offset):
        for key, label in labels:
            value: JsonValue = item.get(key, "")
            if key == "source_ids":
                value = [
                    str(ref["source_id"])
                    for ref in objects(item, "sources")
                    if isinstance(ref.get("source_id"), str)
                ]
            fields.append(
                _field(
                    (array, index, key),
                    f"{index + 1} · {item.get('task_key', item.get('source_id', ''))} · {label}",
                    value,
                    multiple=key == "source_ids" or isinstance(value, list),
                )
            )
    if array == "sources" and offset == 0:
        fields.append(
            _field(
                ("notes",),
                "入口说明",
                payload.get("notes", []),
                multiple=isinstance(payload.get("notes", []), list),
            )
        )
        excluded_raw = payload.get("excluded_from_navigation", [])
        if isinstance(excluded_raw, list):
            fields.append(
                _field(
                    ("excluded_from_navigation",),
                    "排除未建链路径",
                    excluded_raw,
                    multiple=True,
                )
            )
    if array == "tasks" and offset == 0:
        archive_details = payload.get("archive_instruction_details")
        if isinstance(archive_details, dict) and isinstance(
            archive_details.get("metadata_source"), str
        ):
            fields.append(
                _field(
                    ("archive_instruction_details", "metadata_source"),
                    "包内元数据来源说明",
                    archive_details["metadata_source"],
                )
            )
    return len(rows), tuple(fields)


def apply_edit(
    payload: JsonObject, edit: FieldEdit, known: dict[str, JsonObject]
) -> tuple[JsonValue | None, JsonValue]:
    """分类去空格、任务去重保序后写入；关系编辑只接受已存在引用的 source_id。"""
    path = edit.path
    normalized = _classification_value(edit)
    value: JsonValue = (
        cast(JsonObject, normalized.model_dump(mode="json"))
        if isinstance(normalized, CollectionInformation)
        else list(normalized)
        if isinstance(normalized, tuple)
        else normalized
    )
    target = payload
    key = str(path[-1])
    if len(path) == 2 and path == ("archive_instruction_details", "metadata_source"):
        details = payload.get("archive_instruction_details")
        if not isinstance(details, dict):
            raise nav_input_error("NAV_FIELDS", "当前子任务文件不含包内元数据来源结构")
        if not isinstance(value, str):
            raise nav_input_error("NAV_FIELDS", "包内元数据来源说明必须是文字")
        target = cast(JsonObject, details)
    elif len(path) == 3 and isinstance(path[1], int):
        array = str(path[0])
        rows = objects(payload, array)
        if path[1] >= len(rows):
            raise nav_input_error("NAV_FIELDS", "编辑条目不存在")
        target = rows[path[1]]
        if key == "source_ids":
            if not isinstance(value, list):
                raise nav_input_error("NAV_FIELDS", "关联数据块必须是编号数组")
            if len(set(cast(list[str], value))) != len(value) or any(
                str(identifier) not in known for identifier in value
            ):
                raise nav_input_error(
                    "NAV_FIELDS", "关联数据块必须已在数据集记录中登记，且不能重复"
                )
            before: JsonValue = [ref.get("source_id") for ref in objects(target, "sources")]
            target["sources"] = [copy.deepcopy(known[str(identifier)]) for identifier in value]
            return before, value
        if key != "notes" and not isinstance(value, str):
            raise nav_input_error("NAV_FIELDS", "说明字段必须是文字")
    before = target.get(key)
    target[key] = value
    return before, value


def _field(
    path: tuple[str | int, ...], label: str, value: JsonValue | None, *, multiple: bool = False
) -> EditableField:
    """接受文本、文本数组及 FPS 正整数；坏值明确报错，避免保存时被空值覆盖。"""
    if path == ("collection",):
        return EditableField(path=path, label=label, value=read_collection(value))
    if path == ("fps",) and type(value) is int and value > 0:
        return EditableField(path=path, label=label, value=value)
    if isinstance(value, str):
        return EditableField(path=path, label=label, value=value, multiple=multiple)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return EditableField(
            path=path, label=label, value=tuple(cast(list[str], value)), multiple=multiple
        )
    raise nav_input_error("NAV_FIELDS", "可编辑字段不是文字或文字数组")


def check_shape(edit: FieldEdit) -> None:
    """入队前校验路径、形状和分类值；形状失败交给 Pydantic，分类失败抛 JobInputError。"""
    path = edit.path
    if edit.document == "数据集信息.json" and path == ("collection",):
        if edit.value is not None and not isinstance(edit.value, CollectionInformation):
            raise ValueError("采集信息必须是对象或 null")
        return
    key = str(path[-1])
    array_value = isinstance(edit.value, tuple)
    if len(path) == 1:
        allowed = (
            {name for name, _ in INFO_LABELS}
            if edit.document == "数据集信息.json"
            else {"notes", "excluded_from_navigation"}
            if edit.document == "原始路径.json"
            else set[str]()
        )
        valid = key in allowed and (
            key == "notes"
            or (key == "excluded_from_navigation" and array_value)
            or (
                key not in {"notes", "excluded_from_navigation"}
                and array_value == (key in {"scene", "tasks"})
            )
        )
    elif len(path) == 2:
        valid = (
            edit.document == "子任务.json"
            and path == ("archive_instruction_details", "metadata_source")
            and not array_value
        )
    elif len(path) == 3 and isinstance(path[1], int):
        allowed = (
            {"value_markdown"}
            if edit.document == "数据集信息.json"
            and path[0] == "fields"
            and path[1] != SIZE_FIELD_INDEX
            else {name for name, _ in TASK_LABELS}
            if edit.document == "子任务.json" and path[0] == "tasks"
            else {name for name, _ in SOURCE_LABELS}
            if edit.document == "原始路径.json" and path[0] == "sources"
            else set[str]()
        )
        valid = key in allowed and (key == "notes" or array_value == (key == "source_ids"))
    else:
        valid = False
    if not valid:
        raise ValueError("字段路径或值类型不属于编辑范围")
    if edit.document == "数据集信息.json" and path == ("fps",):
        if type(edit.value) is not int or edit.value <= 0:
            raise ValueError("FPS 必须是正整数")
    elif not isinstance(edit.value, (str, tuple)):
        raise ValueError("字段必须是文字或文字数组")
    if (
        edit.document == "数据集信息.json"
        and path == ("data_origin",)
        and edit.value not in DATA_ORIGINS
    ):
        raise ValueError("数据来源不在取值表里")
    _classification_value(edit)


def _classification_value(edit: FieldEdit) -> FieldValue:
    """推荐词表允许自定义；分类值去空格，拒绝保留字及空项，数组去重保序。"""
    if (
        edit.document == "数据集信息.json"
        and edit.path == ("robot_model",)
        and isinstance(edit.value, str)
    ):
        return edit.value.strip()
    if (
        edit.document == "原始路径.json"
        and edit.path == ("excluded_from_navigation",)
        and isinstance(edit.value, tuple)
    ):
        cleaned = tuple(dict.fromkeys(item.strip() for item in edit.value))
        if any(
            not item
            or not item.startswith("/")
            or "\x00" in item
            or ".." in PurePosixPath(item).parts
            for item in cleaned
        ):
            raise JobInputError(
                nav_input_error(
                    "NAV_FIELDS", "排除未建链路径必须是非空绝对路径且不含 .."
                ).diagnostics
            )
        return cleaned
    if edit.document != "数据集信息.json" or edit.path not in {("scene",), ("tasks",)}:
        return edit.value
    return normalize_classification(edit.value)


def normalize_classification(value: FieldValue) -> FieldValue:
    """新建与编辑共用分类规则：场景和任务去重保序且拒绝空项与保留字，空数组可清空。"""
    if isinstance(value, str):
        normalized = value.strip()
        invalid = normalized == UNLABELED
    elif isinstance(value, tuple):
        normalized = tuple(dict.fromkeys(item.strip() for item in value))
        invalid = any(not item or item == UNLABELED for item in normalized)
    else:
        raise ValueError("分类必须是文字或文字数组")
    if invalid:
        # 与普通形状校验一样在入队前拒绝，同时保留导航字段诊断码供调用方定位。
        raise JobInputError(
            nav_input_error(
                "NAV_FIELDS", "场景和任务不能使用未标注保留字，场景和任务项不能为空"
            ).diagnostics
        )
    return normalized


def source_references(manifest: JsonObject, subtasks: JsonObject) -> dict[str, JsonObject]:
    """按编辑前数据集记录构造关联候选；同批移交不会被前一项清空影响。"""
    existing = {
        str(ref["source_id"]): ref
        for task in objects(subtasks, "tasks")
        for ref in objects(task, "sources")
        if isinstance(ref.get("source_id"), str)
    }
    result: dict[str, JsonObject] = {}
    for source in objects(manifest, "sources"):
        identifier = str(source["source_id"])
        # 有原引用时保留其范围和证据；首次建立关联只声明整块引用，不猜测episode或视频边界。
        result[identifier] = copy.deepcopy(
            existing.get(
                identifier,
                {
                    "source_id": identifier,
                    "root": source.get("direct_path"),
                    "scope": "whole_root",
                    "format": source.get("format"),
                    "version": source.get("version"),
                    "entry_path": source.get("entry_path"),
                },
            )
        )
    return result


def prepare_collection(
    engine: Engine, information: JsonObject, parameters: FieldEditParameters
) -> None:
    """只在修改采集字段时验证新值，历史停用项按同一字段的原编号放行。"""
    edit = next(
        (
            item
            for item in parameters.changes
            if item.document == "数据集信息.json" and item.path == ("collection",)
        ),
        None,
    )
    if edit is None or not isinstance(edit.value, CollectionInformation):
        return
    explicit_origin = any(
        item.document == "数据集信息.json" and item.path == ("data_origin",)
        for item in parameters.changes
    )
    prepare_collection_value(
        engine, information, edit.value, explicit_origin=explicit_origin, rule="NAV_FIELDS"
    )


def prepare_collection_value(
    engine: Engine,
    information: JsonObject,
    value: CollectionInformation,
    *,
    explicit_origin: bool,
    rule: str,
) -> None:
    """创建与编辑共用编号校验及来源带出；information 中的旧采集信息决定停用项能否保留。"""
    previous = read_collection(information.get("collection"))
    old_ids = {field: ids for field, _, ids in collection_references(previous)} if previous else {}
    with session_scope(engine, read_only=True) as session:
        for field, model, identifiers in collection_references(value):
            for identifier in identifiers:
                row = session.get(model, identifier)
                if row is None:
                    raise nav_input_error(
                        rule, f"collection.{field} 引用的编号 {identifier} 不存在"
                    )
                if row.status == "retired" and identifier not in old_ids.get(field, ()):
                    raise nav_input_error(
                        rule,
                        f"collection.{field} 不能新选停用的编号 {identifier}（{row.name}）",
                    )
        # 显式提交的来源优先，包括主动改回未知；自动补值必须出现在同一份预览差异中。
        origin = information.get("data_origin")
        empty_origin = origin is None or isinstance(origin, str) and origin.strip() in {"", "未知"}
        if value.method_id is not None and empty_origin and not explicit_origin:
            method = session.get(MethodRow, value.method_id)
            if method is not None:
                information["data_origin"] = method.data_origin
