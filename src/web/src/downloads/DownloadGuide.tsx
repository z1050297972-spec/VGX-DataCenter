// 开源下载页静态展开式说明：解释 rdp-dl 工作原理、6 项防呆与可靠性措施，以及「平台在线预检（inspect）」的作用。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";

const FLOW_STEPS = [
  {
    step: "1",
    title: "确认版本和文件清单",
    badge: "获取清单",
    detail: "从镜像站或官方网站获取指定版本的文件清单、大小和校验值。",
  },
  {
    step: "2",
    title: "选择下载范围",
    badge: "筛选文件",
    detail: "按目录、相机或文件名筛选。也可以跳过视频，或只保留所选子目录里的内容。",
  },
  {
    step: "3",
    title: "并行下载文件",
    badge: "同步校验",
    detail: "文件先保存为 .part 临时文件。下载完成且大小和校验值都一致后，才会恢复原文件名。",
  },
  {
    step: "4",
    title: "记录来源并归档入库",
    badge: "保留校验结果",
    detail:
      "下载完成后会保存来源记录和文件校验清单。选择自动入库时，同一存储盘上只需改名，无需重复搬运或重新校验。",
  },
] as const;

/**
 * 展示默认收起的下载工具原理、防呆保护措施与「平台在线预检」说明面板。
 * @returns 基于 Ant Design Collapse 的双层说明面板。
 * @throws 无。
 * @sideEffects 无；展开或收起仅改变本地视图状态，不发起任何网络请求。
 * @timeSemantics 纯静态展示组件。
 */
export function DownloadGuide(): ReactElement {
  return (
    <Collapse
      className="downloads-guide-collapse"
      items={[
        {
          key: "download-guide",
          label: (
            <div className="downloads-guide-header">
              <Typography.Text strong>下载流程、文件校验与在线预检</Typography.Text>
              <span className="downloads-guide-badges">
                <span className="downloads-guide-pill">终端与平台共用 rdp-dl</span>
                <span className="downloads-guide-pill">6 项断点与校验保护</span>
                <span className="downloads-guide-pill">预检不下载数据文件</span>
              </span>
            </div>
          ),
          children: (
            <div className="downloads-guide-body">
              <div className="downloads-guide-section">
                <div className="downloads-guide-section-head">
                  <Typography.Text strong>一、如何下载文件</Typography.Text>
                </div>
                <p className="downloads-guide-lead">
                  终端和平台后台都使用 <code>rdp-dl</code>{" "}
                  下载文件。选择在平台运行时，可以在作业页实时查看日志。后台会使用已配置的访问令牌，命令和日志中不会显示令牌内容。
                </p>
                <div className="downloads-flow-grid">
                  {FLOW_STEPS.map((item) => (
                    <div key={item.step} className="downloads-flow-card">
                      <div className="downloads-flow-card-head">
                        <span className="downloads-step-num" aria-hidden="true">
                          {item.step}
                        </span>
                        <Typography.Text strong>{item.title}</Typography.Text>
                      </div>
                      <span className="downloads-flow-badge">{item.badge}</span>
                      <p className="downloads-flow-desc">{item.detail}</p>
                    </div>
                  ))}
                </div>
              </div>

              <div className="downloads-guide-columns">
                <div className="downloads-guide-panel">
                  <Typography.Text strong>二、如何续传和校验文件</Typography.Text>
                  <ul className="downloads-guide-list">
                    <li>
                      <strong>镜像与代理</strong> 默认直连
                      hf-mirror.com。公开仓库可匿名下载，受限仓库需要访问权限。
                    </li>
                    <li>
                      <strong>.part 临时文件隔离与断点续传</strong>{" "}
                      中断后，重新运行原命令即可从上次的位置继续下载。
                    </li>
                    <li>
                      <strong>自动重试</strong>{" "}
                      网络短暂中断或仓库限流时，程序会等待并重试，最后再尝试下载失败的文件。
                    </li>
                    <li>
                      <strong>文件校验</strong> 下载时会核对文件大小和校验值。需要离线复查时，可运行{" "}
                      <code>rdp-dl verify &lt;目录&gt; --hash</code>。
                    </li>
                    <li>
                      <strong>令牌保护</strong> 跳转到其他网站时，程序会移除请求中的访问令牌。
                    </li>
                    <li>
                      <strong>存储与后台运行</strong> 页面只列出用途匹配的存储盘。通过 SSH
                      下载大文件时，可选择在 systemd 后台运行，避免断开连接时中断下载。
                    </li>
                  </ul>
                </div>

                <div className="downloads-guide-panel downloads-guide-panel-accent">
                  <Typography.Text strong>三、在线预检会检查什么</Typography.Text>
                  <p className="downloads-guide-lead">
                    点击“平台在线预检”后，在作业日志里查看仓库信息。预检只读取必要的元数据，不会下载数据文件或修改目标目录。
                  </p>
                  <ul className="downloads-guide-list">
                    <li>
                      <strong>网络和版本</strong> 确认仓库是否可访问，以及分支对应的版本号。
                    </li>
                    <li>
                      <strong>检查访问权限</strong> 下载受限或私有仓库前，确认令牌是否有权读取文件。
                    </li>
                    <li>
                      <strong>文件数量和大小</strong> 根据预计下载量检查存储盘的剩余空间。
                    </li>
                    <li>
                      <strong>相机和子目录</strong> 对于 LeRobot
                      数据，可查看机型、帧率和相机列表，再选择所需目录或排除相机。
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
