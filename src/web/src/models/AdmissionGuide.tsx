// Tab 2 数据准入矩阵「批量检查与清单导出」展开式使用说明：包含页面操作说明与「从导出到传上远端训练集群」完整 5 步交付流程。
import type { ReactElement } from "react";
import { Typography } from "antd";

const CLUSTER_DELIVERY_STEPS = [
  {
    step: "1",
    title: "本页导出两份清单",
    badge: "当前按钮完成",
    detail:
      "勾选「仅已审核『可进管线』」，点「保存至服务器 / 送往 L4 工具」将 JSON 清单存到当前工作站；再点「下载 release-input.tsv」补填每行的 robot_config 机型配置名。",
  },
  {
    step: "2",
    title: "封版、统计与真链路验收",
    badge: "工具箱 L4",
    detail:
      "点保存后弹出的快捷入口跳到工具箱（lingbot_pretrain_utils），按需补齐 .dataset_seal.json 封条（seal）、计算归一化统计（norm_stats）、跑真训练读取验收（verify_group / smoke-test）。",
  },
  {
    step: "3",
    title: "本地新数据归档 NAS",
    badge: "仅本地盘新数据",
    detail:
      "已在 NAS 上的数据直接跳过；若数据刚在工作站本地盘洗好需先归档上 NAS，在工具箱跑 publish-nas，经隐藏目录 .incoming/ 核验封条无误后原子转正并自动写入上传队列。",
  },
  {
    step: "4",
    title: "构建发布并传训练集群",
    badge: "6 路断点续传",
    detail:
      "用填好机型的 TSV 跑 build-release 生成训练总表与上传表；NAS 主力数据由 NAS 上传守护（nas-upload）读封条并发 rsync 传上远端 GPU 集群，本地盘数据可用工具箱 upload 直传。",
  },
  {
    step: "5",
    title: "集群实读签收与改路径开训",
    badge: "防缺漏闭环",
    detail:
      "每传完一套数据，上传器自动在集群端执行 cluster-verify 逐文件核对大小与 SHA-256 指纹并写入 verified 回执；全部签收后在集群跑一次 rewrite-root 替换集群根路径即可开训。",
  },
] as const;

/** 渲染三栏式使用说明与「从导出清单到传上远端训练集群」完整 5 步交付流程面板。 */
export function AdmissionGuidePanel(): ReactElement {
  return (
    <div className="models-guide-panel">
      <div className="models-stack">
        <div className="models-guide-grid">
          <div className="models-guide-col">
            <Typography.Text strong>如何检查并导出数据集</Typography.Text>
            <ol className="models-guide-list">
              <li>
                先选好上方的模型架构，点 <strong>批量检查未检数据集</strong>（或勾选几行点{" "}
                <strong>快速抽样检查</strong>），完成初筛。
              </li>
              <li>
                检查完成后，点击 <strong>智能初审待复核</strong>
                ，系统会自动把
                必过基础项（L1）全过的数据放行「可进管线」，未过项标为「需适配」；也可点行内{" "}
                <strong>审核抽屉</strong> 人工微调，多子集数据集导出前建议执行一次{" "}
                <strong>深度全检</strong>。
              </li>
              <li>
                数据改过或规则升级后出现过期提示时，点 <strong>一键重检过期数据集</strong>{" "}
                刷新结果。
              </li>
              <li>
                按需勾选右侧导出条件，确认「将要导出」标签后，下载清单或直接{" "}
                <strong>保存至服务器 / 送往 L4 工具</strong>。
              </li>
            </ol>
          </div>

          <div className="models-guide-col">
            <Typography.Text strong>如何选择检查方式</Typography.Text>
            <ul className="models-guide-list">
              <li>
                <strong>快速抽样检查（默认）</strong>：查表格<strong>已勾选</strong>
                项；子目录超过 32 个时均匀抽 12 个、每个子目录抽首中尾几段，速度快，适合初筛。
              </li>
              <li>
                <strong>深度全检</strong>：查表格<strong>已勾选</strong>
                项；全量扫完所有子目录和每一段数据，正式导出全量子集清单前建议跑一次。
              </li>
              <li>
                <strong>一键重检过期 / 批量检查未检</strong>
                ：无需勾选，自动挑出当前列表里的旧记录或未检查项批量检查（超 200 条自动分批）。
              </li>
              <li>
                <strong>智能初审待复核</strong>
                ：只处理已完成检查但仍「待人工审核」的记录，绝不覆盖人工已审过的结论。
              </li>
            </ul>
          </div>

          <div className="models-guide-col">
            <Typography.Text strong>第二步的筛选与 3 种导出方式</Typography.Text>
            <ul className="models-guide-list">
              <li>
                <strong>默认过滤</strong>
                ：只导出检查通过的数据；未检、不通过、报错、已移除及你无权访问的目录都会自动排除。
              </li>
              <li>
                <strong>推荐勾选</strong>
                ：正式训练前建议勾选 <strong>仅已审核「可进管线」</strong>
                （不勾「仅严格通过」，这样带轻微告警但 L1 合规的数据也会正常纳入）。
              </li>
              <li>
                <strong>保存至服务器 / 送往 L4 工具</strong>
                ：仅将 JSON 清单存到<strong>当前 8601 工作站</strong>
                （不会直接往远端训练集群推数据），并弹出工具箱快捷入口。
              </li>
              <li>
                <strong>下载 JSON 清单 / release-input.tsv</strong>
                ：JSON 适合本地留档或脚本读取；5 列 TSV 的 <code>robot_config</code>{" "}
                故意留空，下载后按实际配置补填即可用于正式发版上集群。
              </li>
            </ul>
          </div>
        </div>

        <div className="models-delivery-section">
          <div className="models-delivery-head">
            <Typography.Text strong>
              从本页导出到传上远端 GPU 训练集群：完整 5 步交付流程
            </Typography.Text>
            <span className="models-step-pill-note">
              提示：点「保存至服务器」仅完成第 1 步，第 2～5 步在工具箱与上传队列按阶段触发
            </span>
          </div>
          <div className="models-delivery-grid">
            {CLUSTER_DELIVERY_STEPS.map((item) => (
              <div key={item.step} className="models-delivery-card">
                <div className="models-delivery-card-head">
                  <span className="models-step-num" aria-hidden="true">
                    {item.step}
                  </span>
                  <Typography.Text strong>{item.title}</Typography.Text>
                </div>
                <span className="models-delivery-badge">{item.badge}</span>
                <p className="models-delivery-desc">{item.detail}</p>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
