"""导航层写锁执行边界（领域层，ADR 0005）；锁在 worker 实例内，不是模块单例。

标准库 threading.Lock 提供进程内互斥；传入 nav_root 时额外叠加基于 fcntl.flock 的跨进程文件锁，
使共享同一导航根的多 worker（如 8600/8601）严格串行。框架只控制顺序，预览核对与实际写入由作业类型提供。
"""

import errno
import fcntl
import hashlib
import os
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, get_ident

from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.jobs import _storage, policy
from rdp.jobs._clock import ClockReader
from rdp.jobs.progress import ProgressReporter
from rdp.jobs.scheduling_types import ResourceDisplay
from rdp.jobs.types import WaitReason


def navigation_lock_path(nav_root: Path) -> Path:
    """按导航根真实路径的 SHA-256 前 16 位推导跨进程锁文件路径。

    优先落在 /run/user/<uid>/，目录不可用或不可写时回退系统临时目录。
    """
    canonical = os.path.realpath(nav_root)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    filename = f"rdp-nav-{digest}.lock"
    run_user = Path(f"/run/user/{os.getuid()}")
    if run_user.is_dir() and os.access(run_user, os.W_OK | os.X_OK):
        return run_user / filename
    return Path(tempfile.gettempdir()) / filename


class NavigationWriter:
    """整个导航层共用的一把非可重入锁，执行上下文由 worker 注入同一对象。"""

    def __init__(self, nav_root: Path | None = None) -> None:
        """构造一个尚无人持有的导航层写锁。

        Args:
            nav_root: 导航层根目录；默认 None 仅使用进程内 Lock（完全兼容既有单测），
                传入路径时同时启用跨进程 flock 锁文件。

        Returns:
            无；每次构造互相隔离，worker 仅构造一次。

        Raises:
            无。

        Side Effects:
            建立进程内 Lock；若传入 nav_root 仅计算锁文件路径，实际打开/加锁发生在 run 期间。

        Time Semantics:
            在线程启动之前调用，进程退出后内存锁与 flock 文件锁均由内核自动回收。
        """
        self._lock = Lock()
        self._owner_lock = Lock()
        self._owner: tuple[int, int] | None = None
        self._nav_root = nav_root
        self._lock_path: Path | None = None if nav_root is None else navigation_lock_path(nav_root)
        self._file_lock_fd: int | None = None

    @property
    def lock_path(self) -> Path | None:
        """当前实例绑定的跨进程锁文件路径；未启用跨进程锁时为 None。"""
        return self._lock_path

    def run[T](
        self,
        reporter: ProgressReporter,
        verify: Callable[[], None],
        write: Callable[[], T],
    ) -> T:
        """拿锁后核对预览状态，只有核对通过才调用写入。

        Args:
            reporter: 当前作业的上报/取消及资源副本对象，关联唯一 job_id。
            verify: 同步无参数核对；不改业务数据，冲突抛 ConflictError，诊断由类型查明最后修改者 #N。
            write: 同步无参数写入；返回任意类型 T，不可递归取锁，不可启动异步写入后提前返回。
                每个阻塞操作有界，持锁段应能在 worker 三十秒共同停止预算内完成。

        Returns:
            write 的原返回值；核对失败或等待取消时 write 一次也不会调用。

        Raises:
            JobCancelledError: 等锁前/期间或拿锁后进入保护区前收到取消；保护区内延后至放锁后的下一检查点。
            WorkerStoppingError: 等锁期间或进入保护区前停止；持锁期间同样延后，不能中断半次写入。
            ConflictError: 达到 NAVIGATION_LOCK_TIMEOUT_S=300 秒仍未获得锁，诊断包含当前作业编号、
                单调累计实际等待秒数、超时时观察到的持锁作业编号（释放竞争时明确无人持有）、
                等待上限、未执行写入的后果及下一步；或 verify 判定预览已失效。
            ExternalError: 回调中的外部写入、资源展示或日志出现不可跳过的 I/O 失败。
            InputError: 回调拒绝业务输入或资源存储损坏。
            DefectError: 嵌套取锁、非法回调/依赖，或回调其他异常；原异常交执行器收口，不在此重复报告。

        Side Effects:
            锁内维护持有人 job_id，取得后登记、finally 释放时清空；超时身份来自实例内存，不信任滞后数据库副本。
            顺序为设置等待原因→有界分段拿锁→清等待并标持锁→verify→write→finally 放锁并清持锁。
            资源副本短锁忙只延后补写；不能为显示等待持有数据库事务或阻塞调度。
            持锁段通过 reporter.defer_cancellation 屏蔽人为取消及停止控制异常；普通异常照常传播。
            verify 或 write 抛异常、worker 停止时均 finally 释放；清副本失败不能阻止释放或掩盖原异常。
            不自动回滚 write 已产生的产物，其失败残留由类型契约约束；不在放锁时主动检查取消以免掩盖写入异常。
            只保护本次调用显式捕获的主异常；正常写完后的清理故障照常传播，不给调用方正在处理的无关异常加备注。

        Time Semantics:
            每次 acquire 最多 NAVIGATION_LOCK_POLL_S=0.05 秒，总等待最多 300 秒，使用注入单调时钟。
            等待期间补写进度和资源；持锁期间上报仍可运行，取消信号保留不清除，下一检查点才响应。
            线程不协作导致超出停止预算时，worker 单实例锁按第 8 张保留到进程退出，不提前宣称导航锁已释放。
        """
        if not callable(verify) or not callable(write):
            raise DefectError()
        _storage.identifier(reporter.job_id, internal=True)
        with self._owner_guard():
            if self._owner is not None and self._owner[0] == get_ident():
                raise DefectError()
        self._acquire(reporter)
        owned = True
        primary: BaseException | None = None
        try:
            reporter.check_cancelled()
            with reporter.defer_cancellation():
                try:
                    reporter.set_resource_display(ResourceDisplay(None, True))
                    verify()
                    return write()
                except BaseException as error:
                    primary = error
                    raise
                finally:
                    owned = False
                    self._finish_release(reporter, primary)
        except BaseException as error:
            primary = error
            raise
        finally:
            if owned:
                self._finish_release(reporter, primary)

    def _acquire(self, reporter: ProgressReporter) -> None:
        """先拿进程内线程锁，再按需非阻塞轮询跨进程 flock；取消在每次轮询前检查。"""
        reader = ClockReader(reporter.clock)
        started = reader.read()
        deadline = started + policy.NAVIGATION_LOCK_TIMEOUT_S
        acquired = False
        file_fd: int | None = None
        try:
            reporter.check_cancelled()
            reporter.set_resource_display(ResourceDisplay(WaitReason.NAVIGATION_LOCK, False))
            while True:
                reporter.check_cancelled()
                now = reader.read()
                remaining = deadline - now
                if remaining <= 0:
                    raise self._timeout(reporter.job_id, now - started)
                if self._lock.acquire(timeout=min(policy.NAVIGATION_LOCK_POLL_S, remaining)):
                    acquired = True
                    break
            if self._lock_path is not None:
                file_fd = self._acquire_file_lock(reporter, reader, started, deadline)
                self._file_lock_fd = file_fd
            with self._owner_guard():
                self._owner = (get_ident(), reporter.job_id)
        except BaseException as error:
            if file_fd is not None:
                self._file_lock_fd = None
                self._unlock_and_close_file_lock(file_fd)
            if acquired:
                self._lock.release()
            _clear_display(reporter, error)
            raise

    def _acquire_file_lock(
        self,
        reporter: ProgressReporter,
        reader: ClockReader,
        started: float,
        deadline: float,
    ) -> int:
        """非阻塞轮询获取跨进程 flock(LOCK_EX | LOCK_NB)，共用总超时与取消检查点。"""
        lock_path = self._lock_path
        if lock_path is None:
            raise DefectError()
        try:
            # O_CLOEXEC 防止子进程继承锁句柄；不删除锁文件避免多进程 inode 竞争。
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise self._file_lock_error(reporter.job_id, lock_path, error) from error
        try:
            while True:
                reporter.check_cancelled()
                now = reader.read()
                remaining = deadline - now
                if remaining <= 0:
                    raise self._timeout(reporter.job_id, now - started, cross_process=True)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    pass
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN):
                        raise self._file_lock_error(reporter.job_id, lock_path, error) from error
                sleep_s = min(policy.NAVIGATION_LOCK_POLL_S, remaining)
                if sleep_s > 0:
                    time.sleep(sleep_s)
        except BaseException:
            os.close(fd)
            raise

    def _unlock_and_close_file_lock(self, fd: int) -> OSError | None:
        """对称解除 flock 并关闭原始 fd；记录 I/O 错误但不中断线程锁释放。"""
        failure: OSError | None = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as error:
            failure = error
        finally:
            try:
                os.close(fd)
            except OSError as error:
                if failure is None:
                    failure = error
        return failure

    def _finish_release(self, reporter: ProgressReporter, primary: BaseException | None) -> None:
        """释放只尝试一次；持有人清理和展示清理的故障都不能替换业务原异常。"""
        cleanup_primary = primary
        try:
            self._release()
        except BaseException as error:
            if cleanup_primary is None:
                cleanup_primary = error
                raise
            cleanup_primary.add_note("导航锁已释放，持有人信息清理失败")
        finally:
            _clear_display(reporter, cleanup_primary)

    def _release(self) -> None:
        """所有异常路径都对称释放跨进程文件锁与进程内写锁，避免锁永久占用。"""
        file_error: OSError | None = None
        try:
            with self._owner_guard():
                self._owner = None
        finally:
            fd = self._file_lock_fd
            self._file_lock_fd = None
            if fd is not None:
                file_error = self._unlock_and_close_file_lock(fd)
            self._lock.release()
        if file_error is not None and self._lock_path is not None:
            raise self._file_lock_error(0, self._lock_path, file_error) from file_error

    @contextmanager
    def _owner_guard(self) -> Generator[None]:
        """持有人信息只在无I/O的小临界区读写，超时读取不依赖滞后数据库。"""
        if not self._owner_lock.acquire(timeout=policy.NAVIGATION_LOCK_POLL_S):
            raise DefectError()
        try:
            yield
        finally:
            self._owner_lock.release()

    def _timeout(
        self, job_id: int, elapsed_s: float, *, cross_process: bool = False
    ) -> ConflictError:
        """超时诊断记录这一刻观察到的内存持有者或跨进程持锁状态及实际单调等待时长。"""
        with self._owner_guard():
            holder = None if self._owner is None else self._owner[1]
        if cross_process and holder is None:
            holder_obj = "其他进程"
            holder_desc = "其他进程"
        else:
            holder_obj = "无人持有" if holder is None else str(holder)
            holder_desc = "无人持有" if holder is None else f"#{holder}"
        objects: list[DiagnosticObject] = [
            DiagnosticObject(key="job_id", value=str(job_id)),
            DiagnosticObject(key="holder_job_id", value=holder_obj),
        ]
        if cross_process and self._lock_path is not None:
            objects.append(DiagnosticObject(key="lock_file", value=str(self._lock_path)))
        return ConflictError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.CONFLICT,
                    stage="等待导航层写锁",
                    source="平台",
                    objects=tuple(objects),
                    rule="导航层写锁等待不得超过上限",
                    actual=f"已等待{elapsed_s:.6f}秒；当前持有者：{holder_desc}",
                    expected=f"在{policy.NAVIGATION_LOCK_TIMEOUT_S:g}秒内获得写锁",
                    consequence="本作业未调用核对或写入函数",
                    next_step="检查持锁作业进度，必要时取消或处理后重新提交",
                ),
            )
        )

    def _file_lock_error(self, job_id: int, lock_path: Path, error: OSError) -> ExternalError:
        """包装跨进程导航锁文件的系统 I/O 失败。"""
        objects: list[DiagnosticObject] = [DiagnosticObject(key="lock_file", value=str(lock_path))]
        if job_id > 0:
            objects.insert(0, DiagnosticObject(key="job_id", value=str(job_id)))
        return ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="等待导航层写锁",
                    source="平台",
                    objects=tuple(objects),
                    rule="跨进程导航层写锁文件必须可访问",
                    actual=f"导航写锁文件操作失败：{type(error).__name__}（{error.errno}）",
                    expected="可正常创建、加锁和释放跨进程锁文件",
                    consequence="本次未能安全获取或释放跨进程导航锁",
                    next_step="检查 /run/user 或系统临时目录权限与磁盘空间后重试",
                ),
            )
        )


def _clear_display(reporter: ProgressReporter, primary: BaseException | None) -> None:
    """清空副本失败时保留回调原异常；实际锁已释放，终态事务仍会强制清空。"""
    try:
        reporter.set_resource_display(ResourceDisplay(None, False))
    except Exception:
        if primary is None:
            raise
        primary.add_note("导航锁已释放，资源展示清空失败，终态事务需强制清空")
