// 解绑存储根二次确认弹窗（管理员专属）：醒目声明绝不删磁盘文件，展示实时影响并强校验手动输入根名。
import { useState, type ReactElement } from "react";
import { Alert, Button, Flex, Input, Modal, Space, Tag, Typography } from "antd";
import type { DeleteStorageRootResult, StorageRoot, StorageRootImpact } from "../api/storage";
import { toFailureView } from "../api/problems";
import { DiagnosticCard } from "../DiagnosticCard";
import { useDeleteStorageRoot, useStorageRootImpact } from "./queries";

export interface DeleteRootModalProps {
  readonly root: StorageRoot | null;
  readonly onClose: () => void;
  readonly onDeleted: (result: DeleteStorageRootResult) => void;
}

function hasDeleteBlockers(impact: StorageRootImpact | undefined): boolean {
  if (!impact) return true;
  return (
    !impact.can_delete ||
    impact.active_jobs.length > 0 ||
    impact.model_architectures.length > 0 ||
    impact.model_weights.length > 0
  );
}

function DeleteImpactSummary({ impact }: { readonly impact: StorageRootImpact }): ReactElement {
  const hasModelRefs = impact.model_architectures.length > 0 || impact.model_weights.length > 0;
  const archList = impact.model_architectures.map((a) => `${a.name} (${a.slug})`).join("、");
  return (
    <div className="storage-impact-box">
      <Typography.Text strong>解绑前影响摘要</Typography.Text>
      <Space wrap size="small">
        <Tag>关联数据集：{impact.affected_dataset_count}</Tag>
        <Tag>引用模型架构：{impact.model_architectures.length}</Tag>
        <Tag>引用模型权重：{impact.model_weights.length}</Tag>
        <Tag>扫描忽略项：{impact.scan_ignore_count}</Tag>
        <Tag>可写成员：{impact.write_member_count}</Tag>
      </Space>

      {impact.active_jobs.length > 0 && (
        <Alert
          type="error"
          showIcon
          title="存在活跃占用作业，无法解绑"
          description={impact.active_jobs
            .map((job) => `#${job.job_id}（${job.job_type} · ${job.status}）`)
            .join("；")}
        />
      )}

      {hasModelRefs && (
        <Alert
          type="error"
          showIcon
          title="存在模型架构或权重引用，硬阻断解绑"
          description={`引用架构：${archList || "无"}；引用权重：${String(impact.model_weights.length)} 个`}
        />
      )}

      {impact.delete_block_reasons.length > 0 && (
        <Alert
          type="error"
          showIcon
          title="解绑阻断原因"
          description={impact.delete_block_reasons.join("；")}
        />
      )}
    </div>
  );
}

function DeleteRootBody({
  root,
  onClose,
  onDeleted,
}: {
  readonly root: StorageRoot;
  readonly onClose: () => void;
  readonly onDeleted: (result: DeleteStorageRootResult) => void;
}): ReactElement {
  const [confirmName, setConfirmName] = useState("");
  const deleteMutation = useDeleteStorageRoot();
  const impactQuery = useStorageRootImpact(
    root.name,
    0,
    !deleteMutation.isPending && !deleteMutation.isSuccess,
  );
  const impact = impactQuery.data;
  const blocked = impactQuery.isFetching || hasDeleteBlockers(impact);
  const canConfirm = !blocked && confirmName === root.name && !deleteMutation.isPending;

  return (
    <div className="storage-modal-body">
      <Alert
        type="info"
        showIcon
        title="仅解绑平台登记，绝对不会删除磁盘上的任何真实文件"
        description="解绑后平台会停止扫描和写入该路径，宿主机本地磁盘或 NAS 共享目录中的任何文件均保持原样不受影响。"
      />

      {impactQuery.isPending && (
        <Typography.Text type="secondary">正在评估解绑影响…</Typography.Text>
      )}
      {impactQuery.error && <DiagnosticCard failure={toFailureView(impactQuery.error)} />}
      {deleteMutation.error && <DiagnosticCard failure={toFailureView(deleteMutation.error)} />}
      {impact && <DeleteImpactSummary impact={impact} />}

      <div className="storage-field">
        <Typography.Text>
          请输入存储根名称 <code>{root.name}</code> 以解锁解绑确认：
        </Typography.Text>
        <Input
          aria-label="输入存储根名称确认解绑"
          placeholder={`请输入 ${root.name}`}
          value={confirmName}
          disabled={blocked || deleteMutation.isPending}
          onChange={(event) => {
            setConfirmName(event.target.value);
          }}
        />
      </div>

      <Flex justify="end" gap="small">
        <Button aria-label="取消" disabled={deleteMutation.isPending} onClick={onClose}>
          取消
        </Button>
        <Button
          danger
          type="primary"
          disabled={!canConfirm}
          loading={deleteMutation.isPending}
          onClick={() => {
            deleteMutation.mutate(
              { name: root.name, confirmName },
              {
                onSuccess: (result) => {
                  onDeleted(result);
                },
              },
            );
          }}
        >
          确认解绑存储根
        </Button>
      </Flex>
    </div>
  );
}

/** 解绑存储根弹窗壳层。 */
export function DeleteRootModal(props: DeleteRootModalProps): ReactElement {
  return (
    <Modal
      open={props.root !== null}
      title={`解绑存储根：${props.root?.name ?? ""}`}
      footer={null}
      destroyOnHidden
      onCancel={props.onClose}
    >
      {props.root && (
        <DeleteRootBody
          key={props.root.name}
          root={props.root}
          onClose={props.onClose}
          onDeleted={props.onDeleted}
        />
      )}
    </Modal>
  );
}
