"""部署脚本的外部命令替身；所有写入限定在测试临时目录，未知命令直接失败。"""

import io
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from rdp.ops.cli import Console, parse_command
from tests._paths import REPO_ROOT


class Call(TypedDict):
    """外部命令的独立可观察调用记录。"""

    command: str
    args: list[str]
    cwd: str
    home: str
    virtual_env: str | None
    config: str | None
    program: str


@dataclass
class DeploymentCase:
    """一次测试拥有的源码副本、假命令、部署目标和独立HOME。"""

    root: Path
    source: Path
    home: Path
    bin: Path
    log: Path
    deploy: Path

    def run(
        self, script: str, *args: str, answer: str = "y\n", overrides: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """执行源码副本中的脚本，显式隔离HOME/PATH，子进程最多十秒。"""
        environment = dict(os.environ)
        environment.pop("RDP_CONFIG", None)
        environment.update(
            HOME=str(self.home),
            PATH=f"{self.bin}:/usr/bin:/bin",
            DEPLOY_TEST_ROOT=str(self.root),
            TMPDIR=str(self.root / "tmp"),
        )
        if script == "upgrade.sh":
            environment["FAKE_TARGET"] = "c" * 40
        environment.update(overrides or {})
        # 参数来自测试固定脚本名；所有部署外部命令由临时PATH替换。
        return subprocess.run(  # noqa: S603
            ["/bin/bash", str(self.source / "scripts" / script), *args],
            cwd=self.root,
            env=environment,
            input=answer,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    def calls(self) -> list[Call]:
        """读取假命令追加的JSON行，并在当前进程校验rdp命令行契约。"""
        if not self.log.exists():
            return []
        parsed = [cast(Call, json.loads(line)) for line in self.log.read_text().splitlines()]
        for call in parsed:
            if call["command"] == "rdp":
                parse_command(
                    call["args"], console=Console(io.StringIO(), io.StringIO(), lambda _: "")
                )
        return parsed


def deployment_case(root: Path) -> DeploymentCase:
    """复制待测脚本与单元；不复制真实仓库、虚拟环境或用户配置。"""
    source, home, binary = root / "source", root / "home", root / "bin"
    for path in (source / "scripts/systemd", home, binary, root / "tmp"):
        path.mkdir(parents=True)
    repository = REPO_ROOT
    for name in (
        "install.sh",
        "upgrade.sh",
        "systemd/rdp-web.service",
        "systemd/rdp-worker.service",
    ):
        shutil.copyfile(repository / "scripts" / name, source / "scripts" / name)
    dispatcher = binary / "fake-command"
    dispatcher.write_text("#!/bin/bash\n" + _FAKE_COMMAND)
    dispatcher.chmod(0o700)
    for name in ("git", "uv", "pnpm", "systemctl", "rdp", "loginctl"):
        (binary / name).symlink_to(dispatcher)
    return DeploymentCase(root, source, home, binary, root / "calls.jsonl", home / ".local/opt/rdp")


# 纯 Bash 替身消除数千次 Python 冷启动；所有写入限定在 DEPLOY_TEST_ROOT，未知命令直接失败。
_FAKE_COMMAND = r"""set -euo pipefail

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

root="$DEPLOY_TEST_ROOT"
program="$0"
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
_json_env VIRTUAL_ENV; j_venv="$REPLY"
_json_env RDP_CONFIG; j_cfg="$REPLY"
_json_quote "$program"; j_prog="$REPLY"

printf '{"command": %s, "args": %s, "cwd": %s, "home": %s, "virtual_env": %s, "config": %s, "program": %s}\n' \
  "$j_cmd" "$j_args" "$j_cwd" "$j_home" "$j_venv" "$j_cfg" "$j_prog" >> "$root/calls.jsonl"

failure="${FAKE_FAIL:-}"
if [[ -n $failure ]]; then
  if [[ $command == uv && $failure == uv ]]; then exit 17; fi
  if [[ $command == pnpm ]]; then
    if [[ ${1:-} == install && $failure == pnpm-install ]]; then exit 17; fi
    if [[ ${1:-} != install && $failure == vite ]]; then exit 17; fi
  fi
fi

if [[ $command == mv ]]; then
  incoming="${@: -2:1}"
  destination="${@: -1}"
  abs_root="$(/usr/bin/readlink -m -- "$root")"
  abs_in="$(/usr/bin/readlink -m -- "$incoming")"
  abs_dst="$(/usr/bin/readlink -m -- "$destination")"
  [[ $abs_in == "$abs_root/"* && $abs_dst == "$abs_root/"* ]] || exit 92
  if [[ ${destination##*/} == rdp-build.json ]]; then
    [[ $abs_in != "$abs_dst" && $(/usr/bin/dirname -- "$abs_in") == "$(/usr/bin/dirname -- "$abs_dst")" ]] || exit 92
    if [[ -e $destination ]]; then
      IFS= read -r -d '' before_raw < "$destination" || true
      _json_quote "$before_raw"
      before_json="$REPLY"
    else
      before_json="null"
    fi
    after_raw="$(<"$incoming")"
    printf '{"before": %s, "after": %s}' "$before_json" "$after_raw" > "$root/atomic-observation.json"
    [[ $failure == publish ]] && exit 20
  fi
  /usr/bin/mv -f -- "$incoming" "$destination"
  exit 0
fi

source_dir="$root/source"
target="${FAKE_TARGET-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb}"

if [[ $command == git ]]; then
  git_cwd="$cwd"
  if [[ ${1:-} == -C ]]; then
    git_cwd="$2"
    shift 2
  fi
  if [[ $# -eq 2 && $1 == rev-parse && $2 == --show-toplevel ]]; then
    /usr/bin/readlink -f -- "$git_cwd"
    exit 0
  fi
  if [[ $# -eq 4 && $1 == status && $2 == --porcelain && $3 == --untracked-files=all && $4 == -z ]]; then
    printf '%s\0' "${FAKE_DIRTY-?? rdp-build.json}"
    exit 0
  fi
  if [[ $# -eq 2 && $1 == rev-parse && $2 == HEAD ]]; then
    printf '%s\n' "$(<"$root/head")"
    exit 0
  fi
  if [[ $# -eq 4 && $1 == worktree && $2 == list && $3 == --porcelain && $4 == -z ]]; then
    deploy="$(<"$root/deployment")"
    printf 'worktree %s\0branch refs/heads/main\0\0worktree %s\0detached\0\0' "$source_dir" "$deploy"
    exit 0
  fi
  if [[ $# -eq 2 && $1 == worktree && $2 == prune ]]; then
    exit 0
  fi
  if [[ $# -ge 2 && $1 == rev-parse && $2 == --verify ]]; then
    printf '%s\n' "$target"
    exit 0
  fi
  if [[ $# -ge 2 && $1 == checkout && $2 == --detach ]]; then
    [[ $(/usr/bin/readlink -m -- "$git_cwd") == "$(/usr/bin/readlink -m -- "$(<"$root/deployment")")" ]] || exit 92
    printf '%s' "${@: -1}" > "$root/head"
    exit 0
  fi
  if [[ $# -ge 2 && $1 == worktree && $2 == add ]]; then
    deploy="${@: -2:1}"
    abs_root="$(/usr/bin/readlink -m -- "$root")"
    abs_dep="$(/usr/bin/readlink -m -- "$deploy")"
    [[ $abs_dep == "$abs_root/"* ]] || exit 92
    /usr/bin/mkdir -p -- "$deploy/scripts"
    /usr/bin/cp -rf -- "$source_dir/scripts/." "$deploy/scripts/"
    printf '%s' "$deploy" > "$root/deployment"
    printf '%s' "$target" > "$root/head"
    exit 0
  fi
fi

if [[ $command == uv && $# -eq 2 && $1 == sync && $2 == --frozen ]]; then
  /usr/bin/mkdir -p -- "$cwd/.venv/bin" "$cwd/src/web"
  [[ -e $cwd/.venv/bin/rdp || -L $cwd/.venv/bin/rdp ]] || /usr/bin/ln -s -- "$root/bin/rdp" "$cwd/.venv/bin/rdp"
  exit 0
fi

if [[ $command == pnpm ]]; then
  if [[ $# -eq 2 && $1 == install && $2 == --frozen-lockfile ]] || [[ $# -eq 3 && $1 == exec && $2 == vite && $3 == build ]]; then
    exit 0
  fi
fi

if [[ $command == rdp ]]; then
  _check_build() {
    local dep content expected
    dep="$(<"$root/deployment")"
    expected="$(<"$root/head")"
    content="$(<"$dep/rdp-build.json")"
    [[ $content =~ ^\{\"commit\":[[:space:]]*\"([^\"]+)\"\}[[:space:]]*$ ]] || exit 93
    [[ ${BASH_REMATCH[1]} == "$expected" ]] || exit 93
    REPLY="$expected"
  }
  if [[ $# -eq 1 && $1 == --version ]]; then
    _check_build
    printf '0.1.0 (%s)\n' "${REPLY:0:7}"
    exit 0
  fi
  if [[ $# -eq 2 && $1 == status && $2 == --active-jobs ]]; then
    count=0
    [[ -f $root/active-count ]] && count="$(<"$root/active-count")"
    printf '%s' "$((count + 1))" > "$root/active-count"
    IFS=',' read -r -a codes <<< "${FAKE_ACTIVE-0}"
    idx=$(( count < ${#codes[@]} - 1 ? count : ${#codes[@]} - 1 ))
    exit "${codes[$idx]}"
  fi
  if [[ $# -eq 2 && $1 == status && $2 == --worker-stopped ]]; then
    exit "${FAKE_WORKER_CODE-0}"
  fi
  if [[ $# -eq 2 && $1 == drain && $2 == --wait ]]; then
    code="${FAKE_DRAIN_CODE-0}"
    if (( code == 0 )); then
      printf '%s' "inactive" > "$root/rdp-worker.service"
    fi
    exit "$code"
  fi
  if [[ $# -eq 2 && $1 == drain && $2 == --clear ]]; then
    exit 0
  fi
  if [[ $# -eq 1 && $1 == migrate ]] || [[ $# -eq 2 && $1 == status && $2 == --check-port ]]; then
    _check_build
    if [[ $1 == migrate && $failure == migrate ]]; then
      dep="$(<"$root/deployment")"
      printf '%s' "backup evidence" > "$dep/migration-backup"
      exit 19
    fi
    if [[ $1 == status ]]; then
      exit "${FAKE_PORT_CODE-0}"
    fi
    exit 0
  fi
fi

if [[ $command == systemctl ]]; then
  if [[ $# -eq 3 && $1 == --user && ( $2 == stop || $2 == start ) ]]; then
    [[ $3 == rdp-web.service || $3 == rdp-worker.service ]] || exit 94
    [[ $failure == "$2-$3" ]] && exit 18
    if [[ $2 == stop ]]; then
      printf '%s' "inactive" > "$root/$3"
    else
      printf '%s' "active" > "$root/$3"
    fi
    exit 0
  fi
  if [[ $# -eq 5 && $1 == --user && $2 == show && $3 == --property=ActiveState && $4 == --value ]]; then
    if [[ ${FAKE_STILL_ACTIVE-} == "$5" ]]; then
      printf 'active\n'
    else
      printf '%s\n' "$(<"$root/$5")"
    fi
    exit 0
  fi
  if [[ $# -eq 2 && $1 == --user && $2 == daemon-reload ]] || [[ $# -eq 5 && $1 == --user && $2 == enable && $3 == --now && $4 == rdp-worker.service && $5 == rdp-web.service ]]; then
    units="$HOME/.config/systemd/user"
    [[ -f $units/rdp-web.service && -f $units/rdp-worker.service ]] || exit 95
    if [[ $2 == enable ]]; then
      printf '%s' "active" > "$root/rdp-worker.service"
      [[ $failure == enable ]] && exit 18
      printf '%s' "active" > "$root/rdp-web.service"
    fi
    exit 0
  fi
fi

printf 'unexpected fake command %s %s\n' "$command" "$*" >&2
exit 91
"""
