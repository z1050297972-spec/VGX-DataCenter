"""数据集查询与个人偏好（领域层，M1-03），不依赖作业登记、执行或存储访问。

身份重验由兼容入口传入只读事务授权回调；回调只调用M0账号授权，不携带作业或文件能力。
索引使用SQLAlchemy，导航只读取请求选中的文件，全部时间由请求显式传入。
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError, DiagnosticObject
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.dataset_browser import (
    _classification,
    _collection,
    _custom_vocab,
    _documents,
    _index,
    _lineage,
    _listing,
    _panel,
    _preferences,
    _scope,
)
from rdp.jobs.dataset_browser.preference_models import DatasetLayoutPreferenceRow
from rdp.jobs.dataset_browser.schemas import (
    DataOrigin,
    DatasetDetailResponse,
    DatasetFilterOptions,
    DatasetListQuery,
    DatasetListResponse,
    DatasetPanelResponse,
    FilterOption,
    Layout,
    LayoutResponse,
)
from rdp.jobs.datasets import vocabulary
from rdp.storage_access.acl import (
    denied_root_paths,
    is_acl_enforced_for_member,
    is_entry_visible_for_member,
    readable_root_names,
    readable_root_paths,
    redact_denied_text,
    require_dataset_visible,
    storage_access_denied,
)


@dataclass(frozen=True)
class QueryAccess:
    """查询事务的授权能力，身份来自入口而非用户参数。

    Attributes:
        now: 请求唯一aware时刻，UTC微秒。
        authorize: 账号授权回调，传当前Session并返回当前账号正整数编号；只读查询可直通入口已认证编号，写事务在回调内重验会话。
        role: 可选账号角色（administrator/member）；省略时在事务内按 account_id 查询数据库。
    """

    now: datetime
    authorize: Callable[[Session], int]
    role: str | None = None


@dataclass(frozen=True)
class SubtasksDocument:
    """单独传输的子任务原字节和响应头信息，不放进详情 JSON 或响应模型编码器。

    Attributes:
        content: 导航层普通文件的完整原字节，0至MAX_DOCUMENT_BYTES字节；不截断、不重排键。
        sha256: 只描述这份content的64位小写SHA-256摘要，不参与索引或入库核验。
        index_stale: 兼容响应字段，固定False；当前查看不做历史指纹比较。
        observed_at: 请求注入的UTC时刻，非文件mtime，非多文件原子观察保证。
    """

    content: bytes
    sha256: str
    index_stale: bool
    observed_at: datetime


class DatasetQueries:
    """持有只读查询依赖；布局写入使用同一账号范围，不包含作业提交能力。"""

    def __init__(
        self,
        engine: Engine,
        nav_root: Path,
    ) -> None:
        """绑定索引与导航根，不取得作业提交能力。

        Args:
            engine: 受管SQLite引擎，须已迁移；调用者负责生命周期。
            nav_root: 配置中的绝对导航目录，不含..；仅保存路径，不检查存储根。

        Returns:
            无；得到可被多个请求共用的无请求状态服务。

        Raises:
            DefectError: 引擎不受管、路径不是绝对路径。

        Side Effects:
            仅保存依赖；不连接数据库、不读导航、不创建线程或登记作业。

        Time Semantics:
            启动期同步构造，无时钟、锁等待或后台轮询。
        """
        if not nav_root.is_absolute() or ".." in nav_root.parts:
            raise DefectError()
        self.engine = engine
        self.nav_root = nav_root

    def list(self, request: QueryAccess, query: DatasetListQuery) -> DatasetListResponse:
        """按规范入口的索引信息筛选并分页返回数据集和损坏入口。

        Args:
            request: 已认证身份与同请求时刻/来源，按账号权限确定范围。
            query: 共享筛选及offset、limit；上限分别MAX_SCAN_ENTRIES和BROWSER_PAGE_LIMIT。

        Returns:
            按名称、dataset_id、入口路径排序；同编号只一行，无编号入口各一行。
            型号匹配规范信息去首尾空白后的文本；unlabeled 匹配未标注。
            分类取自唯一数据集目录，数据格式取自当前账号可见的数据块。
            当前筛选匹配任一入口即入选，响应entries仍含全部位置；不返回JSON正文。
            型号、FPS、来源、场景和任务从数据集信息读取；场景精确匹配，任务多选取交集。
            unlabeled 仅匹配无标注。

        Raises:
            DatasetQueryError: 分页或筛选组合非法；拒绝负FPS、绝对或穿越路径。
            InputError: 索引字段损坏，不能造空对象替代。
            AuthenticationError: 当前会话在读取时失效。
            PasswordChangeRequiredError: 当前账号必须改密。
            ConflictError: 分页查询锁超时。
            ExternalError: 列表索引读取失败。
            DefectError: 查询投影违反展示模型。

        Side Effects:
            只读索引，total和items在同一读事务；不刷新索引或写查看日志。

        Time Semantics:
            行保留自身索引代次时间；分页跨请求不承诺固定快照，扫描发布后前端重新取首页。
            同步查询，数据库锁最多BUSY_TIMEOUT_MS，无无限等待或自动重试。
        """
        _listing.validate(query)
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            index = _index.filter_for_acl(
                session, _index.load(session), account_id=account_id, role=request.role
            )
            rows = tuple(
                item
                for item in _listing.items(index)
                if _listing.matches(item, query, index.collections.get(item.dataset_id or ""))
            )
        return DatasetListResponse(
            items=rows[query.offset : query.offset + query.limit],
            total=len(rows),
            offset=query.offset,
            limit=query.limit,
            indexed_at=next((scan.committed_at for scan in index.scans if scan.is_current), None),
        )

    def filter_options(self, request: QueryAccess) -> DatasetFilterOptions:
        """返回两个视角共用的标注和采集筛选候选及计数。

        Args:
            request: 当前账号的会话、唯一UTC时刻和请求来源。

        Returns:
            全索引的型号、FPS、来源、场景、任务选项和计数，未标注或未知项即使为零也保留。
            FPS用正整数十进制文本传候选，型号保持大小写；来源按索引稳定编码计数。
            采集状态使用固定编码，方式、用途和机器人使用编号文本，名称取当前登记表；unlabeled 最后。

        Raises:
            AuthenticationError: 身份失效，不能提供索引统计。
            PasswordChangeRequiredError: 当前账号须先改密。
            InputError: 索引元信息违反已合并字段约束。
            ConflictError: 候选聚合读锁超限。
            ExternalError: 索引数据库不可读。
            DefectError: 候选投影违约或时钟不是aware。

        Side Effects:
            只查规范信息索引，不读取meta/info.json或14项Markdown。

        Time Semantics:
            每次读同一事务快照；重新扫描发布后下一请求生效。
        """
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            index = _index.filter_for_acl(
                session, _index.load(session), account_id=account_id, role=request.role
            )
            collection_options = _collection.options(session, index)
        custom_scenes, custom_tasks = _custom_vocab.load_custom_terms(self.engine)
        items = _listing.items(index)
        scenes, matrix = _classification.distribution(items, custom_scenes)
        return DatasetFilterOptions(
            **collection_options,
            robot_models=_classification.options(
                tuple((row.robot_model,) if row.robot_model else () for row in items), ()
            ),
            storage_roots=_classification.options(tuple(row.storage_roots for row in items), ()),
            fps=_options([set(row.fps) for row in items]),
            total_datasets=len(items),
            total_known_bytes=sum(item.size.size_bytes or 0 for item in items),
            formats=_classification.format_options(items),
            scenes=scenes,
            scene_task_counts=matrix,
            tasks=_classification.options(
                tuple(tuple(row.tasks) for row in items),
                vocabulary.TASKS,
                custom_tasks,
            ),
            scene_vocabulary=_classification.terms(vocabulary.SCENES),
            task_vocabulary=_classification.terms(vocabulary.TASKS),
            data_origins=tuple(
                FilterOption(
                    value=origin.value,
                    label=label,
                    count=sum(row.data_origin == origin.value for row in items),
                )
                for origin, label in zip(
                    DataOrigin,
                    ("真机采集", "UMI采集", "ego采集", "仿真生成", "开源下载", "未知"),
                    strict=True,
                )
            ),
        )

    def upsert_custom_vocabulary(
        self,
        request: QueryAccess,
        *,
        kind: _custom_vocab.ClassificationKind,
        code: str,
        name: str | None = None,
    ) -> DatasetFilterOptions:
        """校验登录身份后新增或更新自定义场景/任务词表项，并返回最新筛选候选快照。"""
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            request.authorize(session)
        _custom_vocab.upsert_custom_term(self.engine, kind=kind, code=code, name=name)
        return self.filter_options(request)

    def delete_custom_vocabulary(
        self,
        request: QueryAccess,
        *,
        kind: _custom_vocab.ClassificationKind,
        code: str,
    ) -> DatasetFilterOptions:
        """校验登录身份后从预建自定义词表删除指定编码，并返回最新筛选候选快照。"""
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            request.authorize(session)
        _custom_vocab.remove_custom_term(self.engine, kind=kind, code=code)
        return self.filter_options(request)

    def panel(self, request: QueryAccess, dataset_id: str | None) -> DatasetPanelResponse:
        """读取四组两级聚合发现以及最近扫描的存储根顶部提示。

        Args:
            request: 已登录账号请求上下文，不要求管理员。
            dataset_id: 非空永久编号；None查全局面板，指定时只取该数据集发现并保留全局根提示。

        Returns:
            按PanelGroup/PanelSeverity声明顺序、来源和规则排序的发现；总数为全量，
            样例按对象路径排序后取DIAGNOSTIC_SAMPLE_LIMIT条；不按样例数重算总数。
            最近扫描根状态online=False提示离线，None提示未检查，保留原checked_at。

        Raises:
            DatasetNotFoundError: 指定编号不在索引。
            DatasetQueryError: 非空范围编号形状不合法。
            AuthenticationError: 读取时会话已撤销。
            PasswordChangeRequiredError: 强制改密未完成。
            InputError: 已存发现、根状态或计数损坏。
            ConflictError: 面板聚合事务锁竞争。
            ExternalError: 索引发现读取失败。
            DefectError: 五段诊断或聚合映射违反类型契约。

        Side Effects:
            只读发现和扫描元数据；不运行检查、不将面板问题算成新作业失败、不访问根路径。

        Time Semantics:
            发现可能来自各数据集不同代次；只在下次扫描发布后变化，不宣称实时检查。
        """
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            _scope.require_dataset(session, dataset_id)
            if dataset_id is not None:
                require_dataset_visible(
                    session, dataset_id, account_id=account_id, role=request.role
                )
            return _panel.snapshot(session, dataset_id, account_id=account_id, role=request.role)

    def detail(self, request: QueryAccess, entry_path: str) -> DatasetDetailResponse:
        """读取选中入口及规范信息，复用原始路径原文投影数据块。

        Args:
            request: 可信会话和请求UTC时刻；原始请求不含文件系统根或操作者声明。
            entry_path: 索引返回的导航相对入口路径；不允许绝对路径、..、NUL或任意文件名。

        Returns:
            选中入口原始路径/信息的原文、独立规范信息、当前原文的数据块推导值与核验标签；
            原文保留未知字段和空白，解析失败仍可查看文本，缺失/非普通文件带五段诊断。
            无法读取时返回文件诊断；子任务仅返回请求定位，不含正文。
            provenance 返回规范入口血缘文件状态，缺文件与坏文件分态表达。
            collection 返回采集索引和数据库当前名称，未知编号 name=None、status=missing。
            lineage 返回所有记录的上下游索引投影，未知数据集名称和规范入口为 None。
            links与大小来自索引。只有本次读取的原始路径或信息文档不可用时标index_stale=True；
            不读取其他入口做内容比较，不据此保证索引与当前文件同步。

        Raises:
            DatasetNotFoundError: entry_path未入索引；已入索引但文件消失仍返回带诊断详情。
            DatasetQueryError: 路径文本越界或不符合入口定位约束。
            AuthenticationError: 读事务中会话失效。
            PasswordChangeRequiredError: 账号须先改密。
            InputError: 索引损坏或数据块路径违反读取契约。
            ConflictError: 查询索引时数据库忙。
            ExternalError: 索引读取失败；单文件失败局部降级。
            DefectError: 推导字段、时刻或依赖装配违反契约。

        Side Effects:
            先读索引并关闭事务，再经O_NOFOLLOW描述符边界读取所选普通文件；不跟随链接目标。
            数据块投影与原文使用同一次解析结果，不读取子任务或枚举其他入口，不拿worker锁。

        Time Semantics:
            文件I/O不占数据库事务；沿用单文件MAX_DOCUMENT_BYTES预算。
            不重试，无法保证多个文件原子快照；读期间改变按该文档不可用处理。
        """
        _moment(request.now)
        cropped = False
        readable_names: frozenset[str] = frozenset()
        readable_paths: tuple[Path, ...] = ()
        denied_paths: tuple[Path, ...] = ()
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            entry_path = _documents.resolve_entry(entry_path)
            index = _index.load_for_entry(session, entry_path)
            row = _documents.selected(index, entry_path)
            if is_acl_enforced_for_member(session, account_id=account_id, role=request.role):
                if row.dataset_id is None:
                    raise storage_access_denied("当前账号无权访问无编号损坏入口")
                scope = require_dataset_visible(
                    session, row.dataset_id, account_id=account_id, role=request.role
                )
                if scope.cropped:
                    if not is_entry_visible_for_member(
                        session, row.path, account_id=account_id, role=request.role
                    ):
                        raise storage_access_denied(
                            "当前账号无权访问该数据集的禁访根入口",
                            objects=(DiagnosticObject(key="dataset_id", value=row.dataset_id),),
                        )
                    cropped = True
                    readable_names = readable_root_names(
                        session, account_id=account_id, role=request.role
                    )
                    readable_paths = tuple(
                        root_path
                        for _, root_path in readable_root_paths(
                            session, account_id=account_id, role=request.role
                        )
                    )
                    denied_paths = denied_root_paths(
                        session, account_id=account_id, role=request.role
                    )
                    index = _index.filter_for_acl(
                        session, index, account_id=account_id, role=request.role
                    )
            collection = _collection.detail(session, index.collections.get(row.dataset_id or ""))
            links = _documents.links(session, row.path)
            lineage = _lineage.detail(
                session, row.dataset_id, account_id=account_id, role=request.role
            )
            item = next(
                item
                for item in _listing.items(index)
                if any(entry.entry_path == row.path for entry in item.entries)
            )
        original, manifest = _documents.document(self.nav_root, row, "原始路径.json")
        information, _ = _documents.document(self.nav_root, row, "数据集信息.json")
        canonical_row = row if row.path == item.canonical_entry_path else None
        sources = _documents.project(row, manifest)
        if cropped:
            links = _documents.crop_links(
                links,
                readable_names=readable_names,
                readable_paths=readable_paths,
                denied_paths=denied_paths,
            )
            sources = _documents.crop_sources(
                sources,
                readable_paths=readable_paths,
                denied_paths=denied_paths,
            )
            original = _documents.crop_original_document(
                original,
                readable_paths=readable_paths,
                denied_paths=denied_paths,
            )
            information = _documents.redact_document(information, denied_paths=denied_paths)
        canonical = information if canonical_row is not None else None
        documents = (original, information)
        stale = any(not document.usable for document in documents)
        return DatasetDetailResponse(
            collection=collection,
            lineage=lineage,
            provenance=_documents.provenance(self.nav_root, canonical_row),
            entry=_listing.entry(row),
            entries=item.entries,
            canonical_entry_path=item.canonical_entry_path,
            original_paths=original,
            information=information,
            canonical_information=canonical,
            sources=sources,
            links=links,
            formats=item.formats,
            dataset_size=item.size,
            subtasks_entry_path=row.path,
            index_stale=stale,
            indexed_at=item.indexed_at,
            observed_at=_moment(request.now),
            diagnostics=tuple(issue for document in documents for issue in document.diagnostics),
        )

    def subtasks(self, request: QueryAccess, entry_path: str) -> SubtasksDocument:
        """独立读取子任务原字节，提供有界的大文件传输内容和过期标记。

        Args:
            request: 当前账号身份与UTC时刻，在文件读取前完成事务身份重验。
            entry_path: 已入索引的相对入口路径，文件名固定子任务.json，不接受目标路径。

        Returns:
            SubtasksDocument；约14MB文件一次完整读取后返回原字节，最多MAX_DOCUMENT_BYTES。
            不经Pydantic JSON序列化、不包进JSON字符串；未知schema或坏JSON原文仍交查看器。
            sha256只描述本次已读内容；index_stale兼容字段固定False，不额外读取其他文件做比较。

        Raises:
            DatasetNotFoundError: 入口未入索引；文件缺失使用InputError，不混同不存在的数据集。
            DatasetQueryError: 路径非法、越界或含控制分量。
            InputError: 子任务缺失、非普通文件、非法UTF-8或超MAX_DOCUMENT_BYTES；不返回部分正文。
            AuthenticationError: 会话失效或账号不可用。
            PasswordChangeRequiredError: 账号强制改密。
            ConflictError: 索引查询锁超时，或文件在读取期间改变，尚未发送任何正文。
            ExternalError: 文件权限/磁盘I/O或数据库失败。
            DefectError: 文件摘要、时刻或服务装配错误。

        Side Effects:
            只读导航；先完成受限读取和检查，再交HTTP发送，失败仍能走五段诊断。
            拒绝目录/JSON软链接及FIFO；不以FileResponse重新按路径打开文件，避免检查后换链。

        Time Semantics:
            同步读取在FastAPI线程池，单文件预算32MiB来自第01张，约14MB不是新上限。
            无压缩、后台任务或自动重试；客户端收到text/plain后在工作线程解析。
        """
        _moment(request.now)
        cropped_denied_paths: tuple[Path, ...] = ()
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            entry_path = _documents.resolve_entry(entry_path)
            index = _index.load_for_entry(session, entry_path)
            row = _documents.selected(index, entry_path)
            if is_acl_enforced_for_member(session, account_id=account_id, role=request.role):
                if row.dataset_id is None:
                    raise storage_access_denied("当前账号无权访问无编号损坏入口")
                scope = require_dataset_visible(
                    session, row.dataset_id, account_id=account_id, role=request.role
                )
                if scope.cropped:
                    if not is_entry_visible_for_member(
                        session, row.path, account_id=account_id, role=request.role
                    ):
                        raise storage_access_denied(
                            "当前账号无权访问该数据集的禁访根入口",
                            objects=(DiagnosticObject(key="dataset_id", value=row.dataset_id),),
                        )
                    cropped_denied_paths = denied_root_paths(
                        session, account_id=account_id, role=request.role
                    )
        content = _documents.subtasks_bytes(self.nav_root, row)
        if cropped_denied_paths:
            redacted = redact_denied_text(content.decode("utf-8"), cropped_denied_paths)
            content = redacted.encode("utf-8")
        return SubtasksDocument(
            content,
            hashlib.sha256(content).hexdigest(),
            False,
            _moment(request.now),
        )

    def get_layout(self, request: QueryAccess) -> LayoutResponse:
        """读取当前账号跨会话共用的最后一次布局选择。

        Args:
            request: 当前已认证账号身份；账号编号从重验的会话得到，不能由查询参数指定。

        Returns:
            已保存的A/B/C及UTC修改时刻；没有记录时A、updated_at=None，不创建默认行。

        Raises:
            AuthenticationError: 账号停用、删除或会话无效。
            PasswordChangeRequiredError: 当前账号须先改密。
            InputError: 已保存布局不是A/B/C或时间字段损坏。
            ConflictError: 偏好读锁竞争超过普通预算。
            ExternalError: 布局表未迁移或数据库I/O失败，不伪装为默认A。
            DefectError: 引擎或注入时刻不满足契约。

        Side Effects:
            只读当前账号的一行，不触碰数据集索引、导航层或其他账号偏好，不记查看日志。

        Time Semantics:
            换会话下一次读取立即可见已提交选择；读锁沿用BUSY_TIMEOUT_MS，不缓存会话副本。
        """
        _moment(request.now)
        with session_scope(self.engine, read_only=True) as session:
            account_id = request.authorize(session)
            return _preferences.read(session, account_id)

    def set_layout(self, request: QueryAccess, layout: Layout) -> LayoutResponse:
        """原子保存当前账号的个人布局偏好，不写操作日志。

        Args:
            request: 身份、唯一UTC时刻和必填审计上下文，写事务内再次重验账号。
            layout: 严格A/B/C之一；大小写不自动修正，不存筛选或当前选中项。

        Returns:
            已提交布局和updated_at；同值请求保持原时刻且不重复写入；首次保存A也建行。

        Raises:
            DatasetQueryError: 布局不是允许值。
            AuthenticationError: 写事务内账号已停用/删除或会话失效。
            PasswordChangeRequiredError: 事务内强制改密。
            InputError: 原偏好或账号数据损坏。
            ConflictError: 写锁、外键或唯一约束竞争。
            ExternalError: 偏好写入失败，整体回滚，保留原选择。
            DefectError: 请求时刻或领域装配错误。

        Side Effects:
            BEGIN IMMEDIATE内重验身份后upsert当前账号一行；失败不改变偏好，不写操作日志。
            删除账号级联删除偏好；重建数据集索引不删除偏好。

        Time Semantics:
            最后成功串行提交者生效，不按客户端时刻排序；UTC墙钟回拨时updated_at保留原值最大值。
            普通锁5秒；不跨请求持Session，不在事务内做文件I/O。
        """
        layout = _preferences.choice(layout)
        moment = _moment(request.now)
        with session_scope(self.engine) as session:
            account_id = request.authorize(session)
            _preferences.read(session, account_id)  # 写入前先验证旧记录与表可用性。
            row = session.get(DatasetLayoutPreferenceRow, account_id)
            if row is None:
                session.add(
                    DatasetLayoutPreferenceRow(
                        account_id=account_id, layout=layout, updated_at=moment
                    )
                )
            elif row.layout != layout:
                # 事务串行决定最后选择，墙钟回拨不能倒退原修改时间。
                row.layout = layout
                row.updated_at = max(row.updated_at, moment)
            session.flush()
            result = _preferences.read(session, account_id)
        return result


def _options(groups: list[set[str | int | None]]) -> tuple[FilterOption, ...]:
    """候选来自完整索引，未知选项始终保留且置于最后。"""
    values: set[str | int | None] = {value for group in groups for value in group}
    values.add(None)
    ordered = sorted(values, key=lambda value: (value is None, isinstance(value, str), value or 0))
    return tuple(
        FilterOption(
            value="unknown" if value is None else str(value),
            label="未知" if value is None else str(value),
            count=sum(value in group for group in groups),
        )
        for value in ordered
    )


def _moment(value: datetime) -> datetime:
    """非法注入时刻是装配缺陷，不能把naive时间默认为本地时间或归为用户参数错误。"""
    try:
        return ensure_utc(value)
    except (AttributeError, TypeError, ValueError, OverflowError) as error:
        raise DefectError() from error
