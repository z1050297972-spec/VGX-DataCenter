// 按盘配人抽屉（管理员专属）：针对单个存储根批量配置全体普通成员的访问权限。
import { useState, type ReactElement } from "react";
import { Alert, Button, Drawer, Select, Space, Table, Tag, Typography } from "antd";
import {
  STORAGE_PERMISSION_LABELS,
  type RootPermissionEntry,
  type StoragePermission,
  type StorageRoot,
} from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatDateTime } from "../time";
import { useStorageRootPermissions, useUpdateStorageRootPermissions } from "./queries";

export interface RootPermissionsDrawerProps {
  readonly root: StorageRoot | null;
  readonly onClose: () => void;
}

function RootPermissionsBody({ root }: { readonly root: StorageRoot }): ReactElement {
  const query = useStorageRootPermissions(root.name);
  const saveMutation = useUpdateStorageRootPermissions();
  const [overrides, setOverrides] = useState<Record<string, StoragePermission>>({});
  const [savedNotice, setSavedNotice] = useState<string | null>(null);

  const data = query.data;
  const items = data?.items ?? [];
  const writable = data?.writable ?? root.writable;

  const hasChanges = Object.entries(overrides).some(([accountId, nextPerm]) => {
    const base = items.find((item) => item.account_id === accountId)?.permission;
    return base !== undefined && base !== nextPerm;
  });

  function handleSave(): void {
    const payloadPermissions: Record<string, StoragePermission> = {};
    // 后端拒绝修改管理员账号权限，此处仅提交普通成员权限映射。
    for (const item of items) {
      if (item.role === "administrator") continue;
      const perm = overrides[item.account_id] ?? item.permission;
      payloadPermissions[item.account_id] = !writable && perm === "read_write" ? "read" : perm;
    }
    setSavedNotice(null);
    saveMutation.mutate(
      { name: root.name, payload: { permissions: payloadPermissions } },
      {
        onSuccess: () => {
          setOverrides({});
          setSavedNotice("访问权限已保存并同步刷新。");
        },
      },
    );
  }

  return (
    <div className="storage-drawer-body">
      <div className="storage-drawer-banner">
        <Space wrap size="small">
          <Tag>{writable ? "可写根" : "只读根（禁用读写授权）"}</Tag>
          <Tag>
            默认成员权限：
            {
              STORAGE_PERMISSION_LABELS[
                data?.default_member_permission ?? root.default_member_permission
              ]
            }
          </Tag>
        </Space>
      </div>

      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {saveMutation.error && <DiagnosticCard failure={toFailureView(saveMutation.error)} />}
      {savedNotice && <Alert type="success" showIcon title={savedNotice} />}

      <Table<RootPermissionEntry>
        scroll={{ x: "max-content" }}
        rowKey="account_id"
        pagination={false}
        loading={query.isFetching}
        dataSource={items}
        locale={{ emptyText: "暂无成员账号" }}
        columns={[
          {
            title: "账号",
            render: (_, row) => (
              <Space size="small" wrap>
                <Typography.Text strong>{row.display_name}</Typography.Text>
                <Typography.Text type="secondary">({row.login_name})</Typography.Text>
                {row.status === "disabled" && <Tag>已停用</Tag>}
              </Space>
            ),
          },
          {
            title: "角色",
            render: (_, row) => (row.role === "administrator" ? "管理员" : "成员"),
          },
          {
            title: "访问权限",
            render: (_, row) => {
              if (row.role === "administrator") {
                return <Tag>管理员默认拥有全部权限</Tag>;
              }
              const value = overrides[row.account_id] ?? row.permission;
              return (
                <Select<StoragePermission>
                  aria-label={`成员 ${row.display_name} 的访问权限`}
                  className="storage-perm-select"
                  value={value}
                  disabled={saveMutation.isPending}
                  options={(["none", "read", "read_write"] as const).map((perm) => ({
                    value: perm,
                    label: STORAGE_PERMISSION_LABELS[perm],
                    disabled: perm === "read_write" && !writable,
                  }))}
                  onChange={(next) => {
                    setSavedNotice(null);
                    setOverrides((prev) => ({ ...prev, [row.account_id]: next }));
                  }}
                />
              );
            },
          },
          {
            title: "更新时间",
            render: (_, row) => (row.updated_at ? formatDateTime(row.updated_at) : "沿用默认策略"),
          },
        ]}
      />

      <div className="storage-drawer-footer">
        <Button
          type="primary"
          disabled={!hasChanges || saveMutation.isPending}
          loading={saveMutation.isPending}
          onClick={handleSave}
        >
          保存权限
        </Button>
      </div>
    </div>
  );
}

/** 按存储根视角分配成员访问权限的抽屉。 */
export function RootPermissionsDrawer(props: RootPermissionsDrawerProps): ReactElement {
  return (
    <Drawer
      open={props.root !== null}
      title={`访问权限：${props.root?.name ?? ""}`}
      size="large"
      destroyOnHidden
      onClose={props.onClose}
    >
      {props.root && <RootPermissionsBody key={props.root.name} root={props.root} />}
    </Drawer>
  );
}
