// 第14张的只读排查说明：复用 antd 折叠与表格，内容不参与扫描或诊断判定。
import type { ReactElement } from "react";
import { Collapse, Table, Typography } from "antd";

const situations = [
  {
    situation: "数据块不存在（SOURCE_MISSING，需处理）",
    meaning: "登记的数据块在盘上找不到了",
    action: "数据还在别处：改成新路径；确实删了：从 原始路径.json 删掉这个数据块",
  },
  {
    situation: "链接断开 / 指向错误（LINK_*，需处理）",
    meaning: "软链接失效，或指向的目录与记录不符",
    action: "在数据集详情中选择“修改存放路径”，核对并更新路径",
  },
  {
    situation: "编号重复",
    meaning: "多个目录使用了同一数据集编号，或同一目录内的数据块、子任务编号重复",
    action: "核对原始记录并修正重复编号，再次排查",
  },
  {
    situation: "JSON 读不了 / 缺字段（JSON_*，需处理）",
    meaning: "导航文件损坏或格式不对",
    action: "从备份恢复，或手工修正后排查",
  },
  {
    situation: "顶层未登记（TOP_LEVEL_UNREGISTERED）",
    meaning: "/mnt/datasets 下有平台不认识的目录",
    action: "请先确认用途。无需保留在这里的内容可移至“已移除”目录。",
  },
  {
    situation: "引用文件不存在（*_REFERENCE_MISSING、SUMMARY_PATH_MISSING）",
    meaning: "文字或字段里提到的文件不在了",
    action: "删掉这条引用，或者把文件放回去；不影响数据本身",
  },
  {
    situation: "排除目录不存在（EXCLUDED_PATH_MISSING）",
    meaning: '登记为"排除"的目录已经没了',
    action: "从排除列表里删掉",
  },
  {
    situation: "目录下有未登记内容（ROOT_CONTENT_UNLINKED）",
    meaning: "目录中有文件或子目录尚未关联到数据集，也未列入排除清单",
    action: "需要使用的数据可添加软链接，脚本或环境目录可加入排除清单",
  },
  {
    situation: "下载残留（DOWNLOAD_INCOMPLETE）",
    meaning: "有 .aria2/.incomplete 文件，下载可能没完成",
    action: "核对文件是否完整，必要时重新下载，再删掉残留文件",
  },
  {
    situation: "数据盘离线（STORAGE_OFFLINE，需处理）",
    meaning: "数据盘没挂载或读不到",
    action: "检查硬盘和挂载，恢复后排查",
  },
];

/**
 * 显示默认折叠的排查原理、检查范围和处理说明。
 * @returns 可折叠说明卡片，标明需优先处理的问题。
 * @throws 无。
 * @sideEffects 无；展开只改变本地展示状态。
 * @timeSemantics 静态说明，不请求或轮询。
 */
export function ManualCheckHelp(): ReactElement {
  return (
    <Collapse
      items={[
        {
          key: "help",
          label: "排查说明",
          children: (
            <>
              <Typography.Title level={4}>检查范围</Typography.Title>
              <ul>
                <li>检查记录文件能否读取、必填项是否齐全、编号是否重复。</li>
                <li>核对软链接的实际存放路径，检查引用文件、排除目录和未登记的内容。</li>
                <li>对照 LeRobot 的 meta/info.json 检查机型和帧率，差异仅作提示。</li>
                <li>检查存储盘是否在线，以及是否有 .aria2 或 .incomplete 等未完成文件。</li>
              </ul>
              <p>排查只读取文件。修复问题后请再次排查，查看最新结果。</p>
              <Typography.Title level={4}>常见状况和处理</Typography.Title>
              <Typography.Paragraph>优先处理标为“需处理”的问题。</Typography.Paragraph>
              <Table
                rowKey="situation"
                pagination={false}
                scroll={{ x: "max-content" }}
                dataSource={situations}
                columns={[
                  { title: "状况", dataIndex: "situation" },
                  { title: "意思", dataIndex: "meaning" },
                  { title: "怎么处理", dataIndex: "action" },
                ]}
              />
            </>
          ),
        },
      ]}
    />
  );
}
