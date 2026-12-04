"""一键部署的独立进程边界；临时源码副本和HOME隔离所有写入与外部命令。"""

import hashlib
import io
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rdp.ops.cli import Console, parse_command
from tests._paths import REPO_ROOT


@dataclass
class SetupCase:
    """保存单次测试资源；不执行真实仓库中的安装入口。"""

    root: Path
    source: Path
    home: Path
    binary: Path

    def environment(self, overrides: dict[str, str] | None = None) -> dict[str, str]:
        """给所有子进程前置假命令，明确HOME和临时文件位置。"""
        environment = dict(os.environ)
        environment.pop("RDP_CONFIG", None)
        environment.update(
            HOME=str(self.home),
            PATH=str(self.binary),
            TMPDIR=str(self.root / "tmp"),
            SETUP_TEST_ROOT=str(self.root),
        )
        environment.update(overrides or {})
        return environment

    def run(
        self,
        *args: str,
        overrides: dict[str, str] | None = None,
        stop_signal: int = signal.SIGTERM,
    ) -> subprocess.CompletedProcess[str]:
        """固定脚本副本入口，最长十秒；超时由subprocess回收子进程。"""
        process = subprocess.Popen(  # noqa: S603  # 理由：固定bash与临时副本，外部命令全部替换。
            ["/bin/bash", str(self.source / "scripts/setup.sh"), *args],
            cwd=self.root,
            env=self.environment(overrides),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            output, errors = _wait_setup(
                process, foreground="--no-systemd" in args, stop_signal=stop_signal
            )
            self._verify_rdp_contracts()
            return subprocess.CompletedProcess(process.args, process.returncode, output, errors)
        finally:
            _reap_group(process)

    def interactive(
        self,
        *args: str,
        answers: str = "n\n",
        prompts: tuple[str, ...] = (),
        overrides: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """用PTY只承载输入；有界等待并在失败时kill/wait，不安装测试进程信号处理器。"""
        master, slave = pty.openpty()
        process = subprocess.Popen(  # noqa: S603  # 理由：固定脚本副本和临时命令环境。
            ["/bin/bash", str(self.source / "scripts/setup.sh"), *args],
            cwd=self.root,
            env=self.environment(overrides),
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            prefix = ""
            if prompts:
                assert process.stdout is not None
                deadline = time.monotonic() + 10
                for prompt, answer in zip(prompts, answers.splitlines(), strict=True):
                    while prompt not in prefix:
                        remaining = deadline - time.monotonic()
                        if (
                            remaining <= 0
                            or not select.select([process.stdout], [], [], remaining)[0]
                        ):
                            raise TimeoutError("交互提示超时：" + prefix)
                        chunk = os.read(process.stdout.fileno(), 4096)
                        if not chunk:
                            raise AssertionError("进程提前结束：" + prefix)
                        prefix += chunk.decode()
                    os.write(master, (answer + "\n").encode())
                    prefix = prefix.replace(prompt, "", 1)
            else:
                os.write(master, answers.encode())
            output, _ = _wait_setup(process, foreground="--no-systemd" in args)
            output = prefix + output
            self._verify_rdp_contracts()
            return subprocess.CompletedProcess(process.args, process.returncode, output, "")
        finally:
            _reap_group(process)
            os.close(master)
            os.close(slave)

    def config(self, path: Path | None = None, *, gpus: str = "[]") -> Path:
        """只在临时HOME写合法已有配置，不初始化状态目录或挂载根。"""
        target = path or self.home / ".config/rdp/config.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f'state_dir = "~/state"\nnav_root = "~/nav"\n[jobs]\ngpus = {gpus}\n[web]\nhost = "127.0.0.1"\nport = 9123\n'
        )
        target.chmod(0o600)
        return target

    def _verify_rdp_contracts(self) -> None:
        """在当前 pytest 进程集中核对所有快速通道 rdp 调用均符合真实 CLI 语法。"""
        log = self.root / "calls.jsonl"
        if not log.exists():
            return
        for line in log.read_text().splitlines():
            call = json.loads(line)
            if call["command"] == "rdp":
                try:
                    parse_command(
                        call["args"], console=Console(io.StringIO(), io.StringIO(), lambda _: "")
                    )
                except SystemExit as exc:
                    if "--help" not in call["args"] or exc.code != 0:
                        raise

    def calls(self, command: str | None = None) -> list[dict[str, Any]]:
        """只读取测试自有JSONL调用记录。"""
        log = self.root / "calls.jsonl"
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self._verify_rdp_contracts()
        return [call for call in calls if command is None or call["command"] == command]


def _wait_setup(
    process: subprocess.Popen[str], *, foreground: bool, stop_signal: int = signal.SIGTERM
) -> tuple[str, str]:
    """前台就绪后发TERM模拟操作者停止；全程十秒上限，保留完整诊断。"""
    deadline = time.monotonic() + 10
    stopping = False
    while time.monotonic() < deadline:
        try:
            output, errors = process.communicate(timeout=0.05)
            return output, errors or ""
        except subprocess.TimeoutExpired as error:
            partial = error.output or b""
            if foreground and not stopping and "部署健康".encode() in partial:
                process.send_signal(stop_signal)
                stopping = True
    raise TimeoutError("部署测试超过十秒")


def _reap_group(process: subprocess.Popen[str]) -> None:
    """清理测试创建的整个会话，包括脚本异常退出留下的替身子进程。"""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=2)


def setup_case(root: Path) -> SetupCase:
    """创建脚本副本、用户目录和拒绝未知操作的命令替身。"""
    source, home, binary = root / "source 中文", root / "home", root / "bin"
    for path in (source / "scripts", home, binary, root / "tmp"):
        path.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts/setup.sh", source / "scripts/setup.sh")
    contracts = root / "contracts"
    contracts.mkdir()
    shutil.copyfile(REPO_ROOT / "scripts/install.sh", contracts / "install.sh")
    # 白名单提供无副作用基础工具；系统管理/硬件/下载命令绝无真实PATH后备。
    for name in (
        "bash",
        "dirname",
        "readlink",
        "mktemp",
        "mkdir",
        "rm",
        "mv",
        "ln",
        "chmod",
        "stat",
        "head",
        "awk",
        "wc",
        "cp",
        "sha256sum",
        "tar",
        "gzip",
        "timeout",
        "flock",
        "cat",
    ):
        (binary / name).symlink_to(Path("/usr/bin") / name)
    dispatcher = binary / "dispatch"
    dispatcher.write_text("#!/bin/bash\n" + _build_dispatcher_script())
    dispatcher.chmod(0o700)
    for name in (
        "git",
        "uv",
        "node",
        "pnpm",
        "curl",
        "systemctl",
        "loginctl",
        "nvidia-smi",
        "findmnt",
        "ip",
        "rdp",
        "uname",
        "getconf",
        "id",
        "python",
        "install.sh",
        "sleep",
    ):
        (binary / name).symlink_to(dispatcher)
    (source / "scripts/install.sh").write_text('#!/bin/bash\nexec install.sh "$@"\n')
    return SetupCase(root, source, home, binary)


def tool_downloads(case: SetupCase, *, corrupt: bool = False, traversal: bool = False) -> None:
    """本地构造官方响应形状与可执行工具替身，不读取真实发行归档。"""
    payload = (
        b'#!/bin/sh\nprintf "%s" "node" > "$SETUP_TEST_ROOT/executed-tool"\n'
        b'if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then printf "v22.23.2\\n"; '
        b'else exec /usr/bin/node "$@"; fi\n'
    )
    archive = case.root / "node.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        entry = tarfile.TarInfo("../escape" if traversal else "node-v22.23.2-linux-x64/bin/node")
        entry.mode, entry.size = 0o755, len(payload)
        stream.addfile(entry, io.BytesIO(payload))
    digest = "0" * 64 if corrupt else hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = case.root / "SHASUMS256.txt"
    manifest.write_text(digest + "  node-v22.23.2-linux-x64.tar.gz\n")
    (case.root / "downloads.json").write_text(
        json.dumps(
            {
                "https://nodejs.org/dist/v22.23.2/SHASUMS256.txt": str(manifest),
                "https://nodejs.org/dist/v22.23.2/node-v22.23.2-linux-x64.tar.gz": str(archive),
            }
        )
    )


def release_url(tool: str, machine: str = "x86_64") -> str:
    """独立构造测试期望的官方发行地址，不读取生产脚本生成期望。"""
    if tool == "uv":
        return f"https://github.com/astral-sh/uv/releases/download/0.13.5/uv-{machine}-unknown-linux-gnu.tar.gz"
    arch = "x64" if machine == "x86_64" else "arm64"
    return f"https://github.com/pnpm/pnpm/releases/download/v11.22.0/pnpm-linux-{arch}.tar.gz"


def pin_release_digest(
    case: SetupCase, tool: str, *, machine: str = "x86_64", digest: str | None = None
) -> None:
    """只替换临时脚本副本的摘要来核验本地归档；生产四个摘要由独立测试逐字核对。"""
    asset = case.root / release_url(tool, machine).rsplit("/", 1)[1]
    expected = hashlib.sha256(asset.read_bytes()).hexdigest() if digest is None else digest
    script = case.source / "scripts/setup.sh"
    pattern = r"(\[" + re.escape(tool + ":" + machine) + r"\]=')[^']*(')"
    text, count = re.subn(pattern, lambda match: match[1] + expected + match[2], script.read_text())
    assert count == 1, "临时脚本必须恰有一个对应摘要项"
    script.write_text(text)


def release_downloads(
    case: SetupCase,
    tool: str,
    *,
    digest: str | None = "valid",
    package_layout: str = "root",
    machine: str = "x86_64",
) -> None:
    """本地构造两种归档结构并固定测试副本摘要；curl只返回这些归档，不模拟API元数据。"""
    version = "0.13.5" if tool == "uv" else "11.22.0"
    url = release_url(tool, machine)
    display_version = f"uv {version} ({machine}-unknown-linux-gnu)" if tool == "uv" else version
    executable = (
        f"#!/bin/sh\nif [ \"$1\" = --version ]; then printf '%s\n' '{display_version}'; "
        f'else exec "$SETUP_TEST_ROOT/bin/{tool}" "$@"; fi\n'
    ).encode()
    asset = case.root / url.rsplit("/", 1)[1]
    with tarfile.open(asset, "w:gz") as stream:
        name = (
            f"uv-{machine}-unknown-linux-gnu/uv"
            if tool == "uv"
            else ("pnpm" if package_layout == "root" else package_layout + "/pnpm")
        )
        entry = tarfile.TarInfo(name)
        entry.mode, entry.size = 0o755, len(executable)
        stream.addfile(entry, io.BytesIO(executable))
    pin_release_digest(
        case, tool, machine=machine, digest=None if digest == "valid" else (digest or "")
    )
    mappings_file = case.root / "downloads.json"
    mappings: dict[str, str] = (
        json.loads(mappings_file.read_text()) if mappings_file.exists() else {}
    )
    mappings[url] = str(asset)
    mappings_file.write_text(json.dumps(mappings))


_CURL_SCRIPT = """import json, os, shutil, sys, time
from pathlib import Path
root = Path(os.environ["SETUP_TEST_ROOT"])
args = sys.argv[1:]
url = args[-1]
assert not url.startswith("https://api.github.com/"), "部署禁止请求GitHub API"
scenario = root / "responses.json"
responses = json.loads(scenario.read_text()).get(url, []) if scenario.exists() else []
calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
index = sum(call["command"] == "curl" and call["args"][-1] == url for call in calls) - 1
response = responses[min(index, len(responses) - 1)] if responses else {}
time.sleep(response.get("delay_s", 0))
code = str(response.get("code", "200"))
if "--dump-header" in args:
    Path(args[args.index("--dump-header") + 1]).write_text(
        "HTTP/2 " + code + "\\n" + response.get("headers", "") + "\\n")
if response.get("exit"):
    print(response.get("code", "000")); print("模拟TLS连接错误", file=sys.stderr); sys.exit(response["exit"])
destination = Path(args[args.index("--output") + 1])
if "body" in response:
    destination.write_text(response["body"])
else:
    mappings = json.loads((root / "downloads.json").read_text())
    if url not in mappings: sys.exit(22)
    shutil.copyfile(mappings[url], destination)
if "--write-out" in args:
    redirect = response.get("redirect") or os.environ.get("FAKE_REDIRECT")
    if redirect:
        print("302\\n" + redirect)
    else:
        print(code)
"""

_CREATE_ADMIN_SCRIPT = """import getpass, os, sys
from pathlib import Path
first = getpass.getpass("密码：", stream=sys.stderr)
second = getpass.getpass("再次密码：", stream=sys.stderr)
if first != second:
    sys.exit(1)
Path(os.environ["SETUP_TEST_ROOT"], "admin-audit").write_text("one operation")
"""


def _build_dispatcher_script() -> str:
    """生成纯 Bash 极速命令分发器，消除数千次子进程冷导入 SQLAlchemy/Pydantic 的开销。"""
    py = sys.executable
    src_dir = str(REPO_ROOT / "src")
    return (
        f'PY_EXEC="{py}"\n'
        f'RDP_SRC_DIR="{src_dir}"\n'
        + r"""set -euo pipefail

_json_quote() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  REPLY="\"$s\""
}

_json_env() {
  local name="$1"
  if [ -n "${!name+set}" ]; then
    _json_quote "${!name}"
  else
    REPLY="null"
  fi
}

root="$SETUP_TEST_ROOT"
command="${0##*/}"
cwd="$(pwd -P)"

_json_quote "$command"; j_cmd="$REPLY"
j_args="["
sep=""
for arg in "$@"; do
  _json_quote "$arg"
  j_args="${j_args}${sep}${REPLY}"
  sep=", "
done
j_args="${j_args}]"
_json_quote "$cwd"; j_cwd="$REPLY"
_json_quote "$HOME"; j_home="$REPLY"
_json_env RDP_CONFIG; j_cfg="$REPLY"
_json_env UV_PROJECT_ENVIRONMENT; j_venv="$REPLY"
_json_env VIRTUAL_ENV; j_virt="$REPLY"
_json_env HTTPS_PROXY; j_proxy="$REPLY"

printf '{"command": %s, "args": %s, "cwd": %s, "home": %s, "config": %s, "venv": %s, "virtual_env": %s, "proxy": %s}\n' \
  "$j_cmd" "$j_args" "$j_cwd" "$j_home" "$j_cfg" "$j_venv" "$j_virt" "$j_proxy" >> "$root/calls.jsonl"

if [[ $command == uname ]]; then
  if [[ $# -eq 1 && $1 == -s ]]; then
    printf '%s\n' "${FAKE_OS-Linux}"
  else
    printf '%s\n' "${FAKE_ARCH-x86_64}"
  fi
  exit 0
fi

if [[ $command == getconf ]]; then
  printf 'glibc 2.39\n'
  exit 0
fi

if [[ $command == git ]]; then
  if [[ ${1:-} == -C ]]; then shift 2; fi
  if [[ $# -eq 2 && $1 == rev-parse && $2 == --show-toplevel ]]; then
    printf '%s\n' "$root/source 中文"
    exit 0
  fi
  if [[ $# -ge 2 && $1 == rev-parse && $2 == --verify ]]; then
    printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'
    exit 0
  fi
  if [[ $# -eq 3 && $1 == worktree && $2 == list && $3 == --porcelain ]]; then
    printf 'worktree %s\n' "$root/home/.local/opt/rdp"
    exit 0
  fi
  if [[ ${1:-} == archive ]]; then
    dest=""
    prev=""
    for a in "$@"; do
      if [[ $prev == --output ]]; then dest="$a"; break; fi
      prev="$a"
    done
    stage_dir="$("$root/bin/mktemp" -d "$root/tmp/git-arch.XXXXXX")"
    printf ' ' > "$stage_dir/pyproject.toml"
    printf ' ' > "$stage_dir/uv.lock"
    files=(pyproject.toml uv.lock)
    if [[ -z ${FAKE_NO_QUERIES-} ]]; then
      "$root/bin/mkdir" -p "$stage_dir/src/rdp/ops"
      printf ' ' > "$stage_dir/src/rdp/ops/setup_queries.py"
      files+=(src/rdp/ops/setup_queries.py)
    fi
    "$root/bin/tar" -cf "$dest" -C "$stage_dir" "${files[@]}"
    "$root/bin/rm" -rf "$stage_dir"
    exit 0
  fi
fi

if [[ $# -eq 1 && $1 == --version ]]; then
  case "$command" in
    node) printf '%s\n' "${FAKE_VERSION_NODE-v22.23.2}"; exit 0 ;;
    uv) printf '%s\n' "${FAKE_VERSION_UV-uv 0.13.5 (x86_64-unknown-linux-gnu)}"; exit 0 ;;
    pnpm) printf '%s\n' "${FAKE_VERSION_PNPM-11.22.0}"; exit 0 ;;
  esac
fi

if [[ $command == sleep ]]; then
  exit 0
fi

if [[ $command == node ]]; then
  exec /usr/bin/node "$@"
fi

if [[ $command == uv && $# -eq 3 && $1 == sync && $2 == --frozen && $3 == --no-dev ]]; then
  "$root/bin/mkdir" -p "$UV_PROJECT_ENVIRONMENT/bin"
  "$root/bin/ln" -s "$root/bin/python" "$UV_PROJECT_ENVIRONMENT/bin/python"
  exit 0
fi

if [[ $command == curl ]]; then
  if [[ $# -ge 1 && ${@: -1} == http://* ]]; then
    out_file=""
    prev=""
    for a in "$@"; do
      if [[ $prev == --output ]]; then out_file="$a"; break; fi
      prev="$a"
    done
    default_health='{"status":"ok"}'
    printf '%s' "${FAKE_HEALTH_BODY-$default_health}" > "$out_file"
    printf '%s\n' "${FAKE_HEALTH_STATUS-200}"
    exit 0
  fi
  exec "$PY_EXEC" -I -S -c '"""
        + _CURL_SCRIPT
        + r"""' "$@"
fi

if [[ $command == id && $# -eq 1 && $1 == -un ]]; then
  printf 'operator\n'
  exit 0
fi

if [[ $command == systemctl ]]; then
  if [[ $# -eq 2 && $1 == --user && $2 == show-environment ]]; then
    [[ -n ${FAKE_BUS_FAIL-} ]] && exit 1 || exit 0
  fi
  if [[ $# -eq 4 && $1 == --user && $2 == is-active && $3 == rdp-web.service && $4 == rdp-worker.service ]]; then
    code="${FAKE_UNITS_STATUS-0}"
    if (( code == 0 )); then
      printf 'active\nactive\n'
    else
      printf 'inactive\ninactive\n'
    fi
    exit "$code"
  fi
  if [[ $# -ge 4 && $1 == --user && $2 == is-active && $3 == --quiet ]]; then
    [[ ${FAKE_SERVICE_FAIL-} == "${@: -1}" ]] && exit 1 || exit 0
  fi
  if [[ $# -ge 3 && $1 == --user && $2 == stop ]]; then
    for u in "${@:3}"; do
      [[ $u == rdp-web.service || $u == rdp-worker.service ]] || exit 97
    done
    exit 0
  fi
fi

if [[ $command == loginctl ]]; then
  if [[ $# -eq 4 && $1 == show-user && $2 == operator && $3 == --property=Linger && $4 == --value ]]; then
    printf '%s\n' "${FAKE_LINGER-yes}"
    exit 0
  fi
  if [[ $# -eq 2 && $1 == enable-linger && $2 == operator ]]; then
    [[ -n ${FAKE_LINGER_FAIL-} ]] && exit 1 || exit 0
  fi
fi

if [[ $command == python ]]; then
  export PYTHONPATH="$RDP_SRC_DIR${PYTHONPATH:+:$PYTHONPATH}"
  if [[ ${1:-} == -c ]]; then
    exec "$PY_EXEC" "$@"
  fi
  if [[ $# -ge 3 && $1 == -m && $2 == rdp.ops.setup_queries ]]; then
    if [[ $3 == validate-config && -n ${FAKE_CONFIG_RACE-} ]]; then
      rc=0
      "$PY_EXEC" "$@" || rc=$?
      cfg="$root/home/.config/rdp/config.toml"
      "$root/bin/mkdir" -p "$("$root/bin/dirname" -- "$cfg")"
      if [[ $FAKE_CONFIG_RACE == symlink ]]; then
        printf '%s' "other owner" > "$root/protected"
        "$root/bin/ln" -s "$root/protected" "$cfg"
      else
        printf '%s' "other owner" > "$cfg"
      fi
      exit "$rc"
    fi
    if [[ $3 == administrator ]]; then
      if [[ $# -eq 5 && $4 == --database && -n $5 && $5 != -* ]]; then
        default_admin="database_missing"
        [[ -e $root/installed ]] && default_admin="absent"
        _json_quote "${FAKE_ADMIN-$default_admin}"
        printf '{"status": %s}\n' "$REPLY"
        exit 0
      fi
      exec "$PY_EXEC" -c 'import sys; from io import StringIO; from pathlib import Path; from rdp.ops.setup_queries import run_setup_query; sys.exit(run_setup_query(sys.argv[1:], home=Path.home(), stdout=StringIO(), stderr=sys.stderr))' "${@:3}"
    fi
    default_toml=$'state_dir = "~/state"\nnav_root = "~/nav"\n[jobs]\ngpus = []\n[web]\nhost = "127.0.0.1"\nport = 9123\n'
    default_ip_line=$'[{"ifname":"eth0","addr_info":[{"family":"inet","local":"192.0.2.55","scope":"global"}]}]\n'
    if [[ $3 == validate-config && $# -eq 5 && $4 == --config && -f $5 && ! -L $5 && $5 == /* && $HOME == /* && ! $HOME =~ [[:cntrl:]] && /$HOME/ != */../* ]]; then
      IFS= read -r -d '' cfg_raw < "$5" || true
      if [[ $cfg_raw == "$default_toml" ]]; then
        _json_quote "$5"; j_cf="$REPLY"
        _json_quote "$HOME/state"; j_sd="$REPLY"
        _json_quote "$HOME/nav"; j_nr="$REPLY"
        printf '{"config_file": %s, "state_dir": %s, "nav_root": %s, "web": {"host": "127.0.0.1", "port": 9123}, "gpus": [], "storage_roots": []}\n' "$j_cf" "$j_sd" "$j_nr"
        exit 0
      fi
    fi
    if [[ $3 == urls && $# -eq 7 && $4 == --config && $6 == --input && -f $5 && ! -L $5 && -f $7 && ! -L $7 && $5 == /* && $HOME == /* ]]; then
      IFS= read -r -d '' cfg_raw < "$5" || true
      IFS= read -r -d '' in_raw < "$7" || true
      if [[ $cfg_raw == "$default_toml" && ( $in_raw == "[]" || $in_raw == "$default_ip_line" ) ]]; then
        printf '{"urls": ["http://127.0.0.1:9123/"]}\n'
        exit 0
      fi
    fi
    exec "$PY_EXEC" "$@"
  fi
fi

if [[ $command == install.sh ]]; then
  /bin/bash -c 'source "$1"; shift; operation=install; _parse_arguments "$@"' parse-install "$root/contracts/install.sh" "$@" || exit $?
  deploy=""
  has_force=false
  prev=""
  for a in "$@"; do
    if [[ $prev == --deploy-dir ]]; then deploy="$a"; fi
    if [[ $a == --force ]]; then has_force=true; fi
    prev="$a"
  done
  if [[ -e $deploy || -L $deploy ]]; then
    if $has_force; then
      "$root/bin/rm" -rf -- "$deploy"
    else
      exit 1
    fi
  fi
  "$root/bin/mkdir" -p -- "$deploy/.venv/bin"
  "$root/bin/ln" -s -- "$root/bin/rdp" "$deploy/.venv/bin/rdp"
  "$root/bin/ln" -s -- "$root/bin/python" "$deploy/.venv/bin/python"
  printf '{"commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' > "$deploy/rdp-build.json"
  printf '%s' "$deploy" > "$root/installed"
  if [[ -n ${FAKE_INSTALL_FAIL-} ]]; then
    printf '%s' "preserve" > "$deploy/backup"
    exit 17
  fi
  exit 0
fi

if [[ $command == ip && $# -eq 3 && $1 == -j && $2 == address && $3 == show ]]; then
  [[ -n ${FAKE_IP_FAIL-} ]] && exit 7
  default_ip='[{"ifname":"eth0","addr_info":[{"family":"inet","local":"192.0.2.55","scope":"global"}]}]'
  printf '%s\n' "${FAKE_IP-$default_ip}"
  exit 0
fi

if [[ $command == findmnt ]]; then
  default_mounts='{"filesystems":[]}'
  printf '%s\n' "${FAKE_MOUNTS-$default_mounts}"
  exit 0
fi

if [[ $command == nvidia-smi ]]; then
  [[ -n ${FAKE_GPU_FAIL-} ]] && exit 8
  default_gpus=$'0\n2'
  printf '%s\n' "${FAKE_GPUS-$default_gpus}"
  exit 0
fi

if [[ $command == rdp ]]; then
  if [[ $# -eq 1 && $1 == --version ]]; then
    [[ -n ${FAKE_STATUS_FAIL-} ]] && exit 19
    printf '0.1.0 (aaaaaaa)\n'
    exit 0
  fi
  if [[ $# -eq 2 && $1 == status && $2 == --worker-stopped ]]; then
    exit "${FAKE_WORKER_STATUS-3}"
  fi
  if [[ $# -eq 2 && $1 == status && $2 == --active-jobs ]]; then
    exit "${FAKE_ACTIVE_STATUS-0}"
  fi
  if [[ $# -eq 1 && $1 == status ]]; then
    printf '平台版本：0.1.0 (aaaaaaa)\n'
    exit 0
  fi
  if [[ $# -eq 3 && $1 == create-admin && -n $2 && -n $3 && $2 != -* && $3 != -* ]]; then
    exec "$PY_EXEC" -I -S -c '"""
        + _CREATE_ADMIN_SCRIPT
        + r"""'
  fi
  if [[ $# -eq 2 && $2 == --no-stderr && ( $1 == web || $1 == worker ) ]]; then
    name="$1"
    if [[ ${FAKE_CHILD_FAIL-} == "$name" ]]; then
      peer="web"
      [[ $name == worker ]] || peer="worker"
      tries=0
      while [[ ! -e $root/$peer.pid ]]; do
        tries=$((tries + 1))
        (( tries <= 300 )) || exit 98
        /usr/bin/sleep 0.01
      done
      exit 19
    fi
    /usr/bin/sleep 20 </dev/null >/dev/null 2>&1 &
    sleeper_pid=$!
    if [[ ${FAKE_IGNORE_TERM-} == "$name" ]]; then
      trap '' TERM INT
    else
      trap 'kill "$sleeper_pid" 2>/dev/null || true; wait "$sleeper_pid" 2>/dev/null || true; printf "%s" "0" > "$root/'"$name"'.stopped"; exit 0' TERM INT
    fi
    printf '%s' "$$" > "$root/$name.pid"
    wait "$sleeper_pid" || true
    exit 20
  fi
  export PYTHONPATH="$RDP_SRC_DIR${PYTHONPATH:+:$PYTHONPATH}"
  "$PY_EXEC" -c 'import sys; from rdp.ops.cli import Console, parse_command; parse_command(sys.argv[1:], console=Console(sys.stdout, sys.stderr, lambda _: ""))' "$@" || exit $?
fi

printf '拒绝未声明假命令：%s %s\n' "$command" "$*" >&2
exit 97
"""
    )
