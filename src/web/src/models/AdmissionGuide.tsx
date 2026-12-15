// 数据集检查页（/models?tab=admission）静态展开式引导说明：
// 说明 LeRobot 12 项校验内容、操作步骤与可写盘/只读盘替代命令行约束，默认展开以便首屏可见。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";

const ADMISSION_FLOW_STEPS = [
  {
    step: "1",
    title: "选择数据集与偏差率",
    badge: "搜索与配置",
    detail: "在上方选择目标数据集，并确认时间步长与视频帧率允许偏差比例 rate_tol（默认 0.001）。",
  },
  {
    step: "2",
    title: "点击「开始检查」",
    badge: "后台全检",
    detail:
      "提交 dataset_validation 后台作业，由 Worker 逐子集执行校验；运行中界面展示 incomplete（正在执行）。",
  },
  {
    step: "3",
    title: "切换路径查看原样报告",
    badge: "查看 JSON",
    detail:
      "完成后按子集路径查看原样 report.json（仅含 pass / warn），重点核对 verdict、coverage 与 l1_checks 明细。",
  },
] as const;

const LEROBOT_TWELVE_CHECKS = [
  {
    title: "目录与核心文件",
    detail: "目录可读，info、episodes、tasks、data 及声明视频时的 videos 齐备。",
  },
  {
    title: "权限与残留文件",
    detail: "核查文件读取权限、空文件以及传输或编辑残留文件。",
  },
  {
    title: "Parquet 分片与 MP4 逐流解码帧数比对",
    detail:
      "全量解析 Parquet 分片与 MP4，逐个视频流比对实际解码帧数与声明帧数，不符时告警（warn）。",
  },
  {
    title: "info / 集表 / 帧表一致性",
    detail: "核对 info、集表（episodes）与帧表（data）的集数和帧数一致。",
  },
  {
    title: "集编号连续与行隔离",
    detail: "集编号从 0 开始连续递增，且每集的数据行不交错。",
  },
  {
    title: "帧号、索引与分片对齐",
    detail: "集内帧号、全局索引、半开区间与分片位置严格对齐。",
  },
  {
    title: "任务编号与非空文本",
    detail: "每帧引用的任务编号有效且文本去空白后非空（未引用占位任务不影响结论）。",
  },
  {
    title: "Schema 一致性",
    detail: "数据分片列名、数据类型与向量维度一致，无空值或变长行。",
  },
  {
    title: "splits 区间有效",
    detail: "校验 splits 划分区间格式正确且不越界。",
  },
  {
    title: "时间戳严格递增",
    detail: "每集内相邻时间戳保持严格递增。",
  },
  {
    title: "步长 1/fps 与视频帧率对齐",
    detail:
      "相邻时间差与 1/fps 一致，且数据集视频流实际帧率与声明相符（允许偏差由 rate_tol 指定）。",
  },
  {
    title: "特征 names 声明完整",
    detail:
      "meta/info.json 中所有键名含 observation 或 action 的条目均须声明有效 names（不含缺失或 null）。",
  },
] as const;

/**
 * 展示数据集检查的操作步骤、LeRobot 12 项校验清单及可写/只读存储盘约束。
 * 默认展开核心内容，避免首次进入页面时下方空白；用户可按需收起。
 */
export function AdmissionGuide(): ReactElement {
  return (
    <Collapse
      defaultActiveKey={["admission-guide"]}
      className="models-guide-collapse"
      items={[
        {
          key: "admission-guide",
          label: (
            <div className="models-guide-header">
              <Typography.Text strong>数据集检查说明：LeRobot 12 项校验与注意事项</Typography.Text>
              <span className="models-guide-badges">
                <span className="models-guide-pill">统一执行 LeRobot 12 项校验</span>
                <span className="models-guide-pill">仅可写盘可写入 report.json</span>
                <span className="models-guide-pill">只读盘改用 rdp inspect-lerobot</span>
              </span>
            </div>
          ),
          children: (
            <div className="models-guide-body">
              <div className="models-guide-section">
                <div className="models-guide-section-head">
                  <Typography.Text strong>一、你需要做什么</Typography.Text>
                </div>
                <div className="models-guide-flow-grid">
                  {ADMISSION_FLOW_STEPS.map((item) => (
                    <div key={item.step} className="models-guide-flow-card">
                      <div className="models-guide-flow-head">
                        <span className="models-step-num" aria-hidden="true">
                          {item.step}
                        </span>
                        <Typography.Text strong>{item.title}</Typography.Text>
                      </div>
                      <span className="models-guide-flow-badge">{item.badge}</span>
                      <p className="models-guide-flow-desc">{item.detail}</p>
                    </div>
                  ))}
                </div>
              </div>

              <div className="models-guide-columns">
                <div className="models-guide-panel">
                  <Typography.Text strong>二、都会检查哪些内容（LeRobot 12 项）</Typography.Text>
                  <p className="models-guide-lead">
                    统一调用独立工具{" "}
                    <code className="models-guide-inline-code">lerobot_validator</code> 执行全部 12
                    项校验（支持 LeRobot v2.x/v3.x，按批解码 Parquet 与逐流解码
                    MP4，不修改原始数据，也无需绑定模型架构），逐子集在根目录生成原始{" "}
                    <code className="models-guide-inline-code">report.json</code>：
                  </p>
                  <ol className="models-guide-checks">
                    {LEROBOT_TWELVE_CHECKS.map((item) => (
                      <li key={item.title}>
                        <strong>{item.title}</strong>：{item.detail}
                      </li>
                    ))}
                  </ol>
                </div>

                <div className="models-guide-panel models-guide-panel-accent">
                  <Typography.Text strong>三、你要注意什么</Typography.Text>
                  <ul className="models-guide-list">
                    <li>
                      <strong>必须位于可写存储盘且具备读写权限</strong>：网页检查需要将{" "}
                      <code className="models-guide-inline-code">report.json</code>{" "}
                      原子写入每个子集根目录，因此目标数据集必须位于
                      <strong>可写存储盘</strong>（如{" "}
                      <code className="models-guide-inline-code">nas_platform</code>
                      ），且当前账号具备该盘<strong>「读写」权限</strong>。
                    </li>
                    <li>
                      <strong>只读存储盘无法在网页写入报告</strong>：位于只读存储盘（如{" "}
                      <code className="models-guide-inline-code">dataset1</code>、
                      <code className="models-guide-inline-code">dataset2</code>）的数据集
                      <strong>无法在网页写入 report.json</strong>
                      （即使管理员授权也无法写入），请改用终端只读命令检查具体的 LeRobot
                      子集目录，或先将数据迁移/转换到可写盘后检查：
                      <pre className="models-path-code models-guide-cmd">
                        rdp inspect-lerobot --deep &lt;数据集目录&gt; --rate-tol 0.001
                      </pre>
                      <span className="models-sub-caption">
                        多实例部署时请在命令前指定{" "}
                        <code className="models-guide-inline-code">
                          RDP_CONFIG=&lt;配置文件路径&gt;
                        </code>
                        （只读直检不修改原数据，也不需要连接数据库）。
                      </span>
                    </li>
                    <li>
                      <strong>仅检查 LeRobot 格式链接</strong>：仅检查登记为 LeRobot
                      （或未标注格式的 LeRobot 目录）的数据链接，非 LeRobot 链接会被跳过。
                    </li>
                    <li>
                      <strong>完整解码耗时较长</strong>：逐片解码 Parquet 与逐流解码 MP4
                      耗时较长，可在上方进度横幅观察子集完成情况。
                    </li>
                    <li>
                      <strong>单子集失败不覆盖旧报告</strong>：某个子集失败不会中断其余子集，也
                      <strong>不会覆盖</strong>该子集已有的{" "}
                      <code className="models-guide-inline-code">report.json</code>
                      ，完成后仅展示本次成功写出的报告路径。
                    </li>
                  </ul>
                </div>
              </div>
            </div>
          ),
        },
      ]}
    />
  );
}
