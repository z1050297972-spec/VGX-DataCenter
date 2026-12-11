// 扫描忽略管理抽屉（管理员专属）：按存储根查看、新增与删除动态扫描忽略相对路径。
import { useState, type ReactElement } from "react";
import { Alert, Button, Drawer, Flex, Input, Table, Typography } from "antd";
import type { ScanIgnoreEntry, StorageRoot } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatDateTime } from "../time";
import {
  useAddStorageScanIgnore,
  useRemoveStorageScanIgnore,
  useStorageScanIgnores,
} from "./queries";

export interface ScanIgnoresDrawerProps {
  readonly root: StorageRoot | null;
  readonly onClose: () => void;
}

function validateRelPath(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "请输入要忽略的相对路径。";
  if (trimmed.startsWith("/") || trimmed.includes("\\")) {
    return "请填写不以 / 开头的相对 POSIX 路径，且不能包含反斜杠。";
  }
  const parts = trimmed.split("/").filter((part) => part.length > 0);
  if (parts.some((part) => part === "." || part === "..")) {
    return "相对路径不能包含 . 或 .. 段。";
  }
  return null;
}

function ScanIgnoresBody({ root }: { readonly root: StorageRoot }): ReactElement {
  const query = useStorageScanIgnores(root.name);
  const addMutation = useAddStorageScanIgnore();
  const removeMutation = useRemoveStorageScanIgnore();
  const [relPath, setRelPath] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);

  function handleAdd(): void {
    const error = validateRelPath(relPath);
    if (error) {
      setValidationError(error);
      return;
    }
    setValidationError(null);
    addMutation.mutate(
      { name: root.name, payload: { rel_path: relPath.trim() } },
      {
        onSuccess: () => {
          setRelPath("");
        },
      },
    );
  }

  const actionError = addMutation.error ?? removeMutation.error;

  return (
    <div className="storage-drawer-body">
      <div className="storage-drawer-banner">
        <Typography.Paragraph type="secondary" className="storage-table-note">
          登记在此处的相对路径将在存储根扫描与同步时自动跳过，不会删除磁盘文件。
        </Typography.Paragraph>

        <Flex gap="small" wrap="wrap" align="center">
          <Input
            aria-label="扫描忽略相对路径"
            className="storage-probe-path-input"
            placeholder="例如 tmp_backup 或 raw/corrupted_batch"
            value={relPath}
            onChange={(event) => {
              setRelPath(event.target.value);
              setValidationError(null);
            }}
          />
          <Button type="primary" loading={addMutation.isPending} onClick={handleAdd}>
            新增忽略路径
          </Button>
        </Flex>
      </div>

      {validationError && <Alert type="warning" showIcon title={validationError} />}
      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {actionError && <DiagnosticCard failure={toFailureView(actionError)} />}

      <Table<ScanIgnoreEntry>
        scroll={{ x: "max-content" }}
        rowKey="ignore_id"
        pagination={false}
        loading={query.isFetching}
        dataSource={query.data?.items ?? []}
        locale={{ emptyText: "暂无扫描忽略路径" }}
        columns={[
          {
            title: "相对路径",
            dataIndex: "rel_path",
            className: "storage-path",
          },
          {
            title: "创建时间",
            render: (_, row) => formatDateTime(row.created_at),
          },
          {
            title: "操作",
            render: (_, row) => (
              <Button
                aria-label="移除"
                danger
                size="small"
                loading={
                  removeMutation.isPending && removeMutation.variables.ignoreId === row.ignore_id
                }
                onClick={() => {
                  removeMutation.mutate({ name: root.name, ignoreId: row.ignore_id });
                }}
              >
                移除
              </Button>
            ),
          },
        ]}
      />
    </div>
  );
}

/** 扫描忽略管理抽屉壳层。 */
export function ScanIgnoresDrawer(props: ScanIgnoresDrawerProps): ReactElement {
  return (
    <Drawer
      open={props.root !== null}
      title={`扫描忽略：${props.root?.name ?? ""}`}
      size="large"
      destroyOnHidden
      onClose={props.onClose}
    >
      {props.root && <ScanIgnoresBody key={props.root.name} root={props.root} />}
    </Drawer>
  );
}
