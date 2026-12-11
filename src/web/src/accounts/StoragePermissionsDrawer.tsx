// 按账号视角配置存储根访问权限抽屉，以及新建普通成员弹窗内折叠的初始存储根权限配置组件。
import { useState, type ReactElement } from "react";
import { Alert, Button, Collapse, Drawer, Flex, Select, Space, Table, Tag, Typography } from "antd";
import type { Account, AccountStoragePermissionEntry } from "../api/accounts";
import {
  STORAGE_PERMISSION_LABELS,
  STORAGE_USAGE_KIND_LABELS,
  type StoragePermission,
} from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { formatDateTime } from "../time";
import {
  useAccountStoragePermissions,
  useStorageRoots,
  useUpdateAccountStoragePermissions,
} from "../storage/queries";

function permissionOptions(writable: boolean) {
  return (["none", "read", "read_write"] as const).map((value) => ({
    value,
    label: STORAGE_PERMISSION_LABELS[value],
    disabled: value === "read_write" && !writable,
  }));
}

export interface AccountStoragePermissionsDrawerProps {
  readonly account: Account | null;
  readonly onClose: () => void;
}

function AccountStoragePermissionsBody({ account }: { readonly account: Account }): ReactElement {
  const query = useAccountStoragePermissions(account.account_id);
  const saveMutation = useUpdateAccountStoragePermissions();
  const [overrides, setOverrides] = useState<Record<string, StoragePermission>>({});
  const [savedNotice, setSavedNotice] = useState<string | null>(null);

  const data = query.data;
  const items = data?.items ?? [];
  const isAdminTarget = (data?.role ?? account.role) === "administrator";

  const hasChanges = Object.entries(overrides).some(([rootName, nextPerm]) => {
    const base = items.find((item) => item.storage_root_name === rootName)?.permission;
    return base !== undefined && base !== nextPerm;
  });

  function handleSave(): void {
    const permissions: Record<string, StoragePermission> = {};
    for (const item of items) {
      const perm = overrides[item.storage_root_name] ?? item.permission;
      permissions[item.storage_root_name] = !item.writable && perm === "read_write" ? "read" : perm;
    }
    setSavedNotice(null);
    saveMutation.mutate(
      { accountId: account.account_id, payload: { permissions } },
      {
        onSuccess: () => {
          setOverrides({});
          setSavedNotice("存储根访问权限已保存并同步生效。");
        },
      },
    );
  }

  return (
    <div className="accounts-perm-drawer">
      <div className="accounts-drawer-banner">
        <Typography.Text strong>{account.display_name}</Typography.Text>
        <Typography.Text type="secondary">({account.login_name})</Typography.Text>
        <Tag>{isAdminTarget ? "管理员" : "成员"}</Tag>
      </div>

      {isAdminTarget && (
        <Alert
          type="info"
          showIcon
          title="管理员默认拥有全部权限，不可降权"
          description="管理员账号始终可访问全部在线存储根（只读根可读、可写根可读写）。"
        />
      )}

      {query.error && <DiagnosticCard failure={toFailureView(query.error)} />}
      {saveMutation.error && <DiagnosticCard failure={toFailureView(saveMutation.error)} />}
      {savedNotice && <Alert type="success" showIcon title={savedNotice} />}

      <Table<AccountStoragePermissionEntry>
        scroll={{ x: "max-content" }}
        rowKey="storage_root_name"
        pagination={false}
        loading={query.isFetching}
        dataSource={items}
        locale={{ emptyText: "当前尚未登记存储根" }}
        columns={[
          { title: "存储根", dataIndex: "storage_root_name" },
          { title: "路径", dataIndex: "path", className: "accounts-perm-path" },
          {
            title: "用途",
            render: (_, row) => <Tag>{STORAGE_USAGE_KIND_LABELS[row.usage_kind]}</Tag>,
          },
          {
            title: "许可",
            render: (_, row) => <Tag>{row.writable ? "可写" : "只读"}</Tag>,
          },
          {
            title: "访问权限",
            render: (_, row) => {
              if (isAdminTarget) {
                return <Tag>{STORAGE_PERMISSION_LABELS[row.permission]}</Tag>;
              }
              const value = overrides[row.storage_root_name] ?? row.permission;
              return (
                <Select<StoragePermission>
                  aria-label={`存储根 ${row.storage_root_name} 权限`}
                  className="accounts-perm-select"
                  value={value}
                  disabled={saveMutation.isPending}
                  options={permissionOptions(row.writable)}
                  onChange={(next) => {
                    setSavedNotice(null);
                    setOverrides((prev) => ({ ...prev, [row.storage_root_name]: next }));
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

      {!isAdminTarget && (
        <div className="accounts-drawer-footer">
          <Button
            type="primary"
            disabled={!hasChanges || saveMutation.isPending}
            loading={saveMutation.isPending}
            onClick={handleSave}
          >
            保存存储权限
          </Button>
        </div>
      )}
    </div>
  );
}

/** 管理员按人视角管理存储根访问权限的抽屉。 */
export function AccountStoragePermissionsDrawer(
  props: AccountStoragePermissionsDrawerProps,
): ReactElement {
  return (
    <Drawer
      open={props.account !== null}
      title={`存储权限：${props.account?.display_name ?? ""}`}
      size="large"
      destroyOnHidden
      onClose={props.onClose}
    >
      {props.account && (
        <AccountStoragePermissionsBody key={props.account.account_id} account={props.account} />
      )}
    </Drawer>
  );
}

export interface InitialStoragePermissionsSectionProps {
  readonly value: Record<string, StoragePermission>;
  readonly onChange: (next: Record<string, StoragePermission>) => void;
}

/**
 * 新建普通成员弹窗内的可折叠「初始存储根权限」配置项。
 * 仅在管理员手动展开面板时按需拉取 /api/storage-roots，避免未展开时增加账号页请求。
 */
export function InitialStoragePermissionsSection({
  value,
  onChange,
}: InitialStoragePermissionsSectionProps): ReactElement {
  const [expanded, setExpanded] = useState(false);
  const rootsQuery = useStorageRoots(expanded);
  const roots = Array.isArray(rootsQuery.data?.items) ? rootsQuery.data.items : [];

  return (
    <Collapse
      className="accounts-initial-perms"
      onChange={(keys) => {
        setExpanded(Array.isArray(keys) ? keys.length > 0 : Boolean(keys));
      }}
      items={[
        {
          key: "initial-storage-permissions",
          label: "初始存储根权限（可选，未配置项沿用存储根默认策略）",
          children: (
            <div className="accounts-initial-perms-body">
              {rootsQuery.error && <DiagnosticCard failure={toFailureView(rootsQuery.error)} />}
              {rootsQuery.isFetching && <Typography.Text>正在加载存储根列表…</Typography.Text>}
              {!rootsQuery.isFetching && roots.length === 0 && !rootsQuery.error && (
                <Typography.Text type="secondary">当前暂无已登记存储根。</Typography.Text>
              )}
              {roots.map((root) => {
                const effectivePerm = value[root.name] ?? root.default_member_permission;
                return (
                  <Flex
                    key={root.name}
                    justify="space-between"
                    align="center"
                    gap="small"
                    wrap="wrap"
                    className="accounts-initial-perm-row"
                  >
                    <Space size="small" wrap>
                      <Typography.Text strong>{root.name}</Typography.Text>
                      <Tag>{STORAGE_USAGE_KIND_LABELS[root.usage_kind]}</Tag>
                      <Tag>{root.writable ? "可写" : "只读"}</Tag>
                    </Space>
                    <Select<StoragePermission>
                      aria-label={`初始存储根 ${root.name} 权限`}
                      className="accounts-perm-select"
                      value={effectivePerm}
                      options={permissionOptions(root.writable)}
                      onChange={(next) => {
                        onChange({ ...value, [root.name]: next });
                      }}
                    />
                  </Flex>
                );
              })}
            </div>
          ),
        },
      ]}
    />
  );
}
