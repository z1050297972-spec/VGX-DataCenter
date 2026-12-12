// 存储盘页面的静态接入说明：复用 antd 折叠展示，不执行命令或修改平台配置。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";
import "./storage.css";

/**
 * 展示默认收起的 NAS 接入流程，供成员与管理员查阅。
 * @returns 包含 NAS 共享、工作站挂载和平台登记步骤的折叠面板。
 * @throws 无。
 * @sideEffects 无；展开只改变本地展示状态。
 * @timeSemantics 静态说明，以 2026-11-11 的接入操作为例，不请求或轮询。
 */
export function NasGuide(): ReactElement {
  return (
    <Collapse
      className="storage-nas-guide"
      items={[
        {
          key: "nas-guide",
          label: "NAS 接入流程",
          children: (
            <>
              <Typography.Paragraph>
                平台只认挂到工作站上的 ext4 盘或 NFS 共享；NAS 厂商的客户端（如“绿联云”）和 SMB
                共享不算。NAS 自身的文件系统（如 btrfs）不影响。下面以 2026-11-11 接入的数据集共享
                nas_platform 为例，并补充独立模型权重共享（如 rdp-model）的接入与用途设置说明。
              </Typography.Paragraph>
              <Typography.Title level={4}>
                第 1 步　NAS 端：开 NFS 共享（在 NAS 管理页面操作）
              </Typography.Title>
              <ul>
                <li>
                  新建平台专用的共享文件夹：例如数据集用 <code>rdp-dataset</code>（导出路径{" "}
                  <code>/volume1/rdp-dataset</code>），模型权重用 <code>rdp-model</code>
                  （导出路径 <code>/volume1/rdp-model</code>）。
                </li>
                <li>开启 NFS 服务。</li>
                <li>
                  为<strong>每个</strong>要接入的共享文件夹分别加 NFS
                  权限：客户端填工作站所在网段（本例 <code>192.168.0.0/24</code>
                  ），读写，squash 选“映射所有用户为 admin”，否则平台用户写不进去。若后续{" "}
                  <code>showmount -e</code>{" "}
                  看不到某个共享目录，说明该共享文件夹尚未开启或放行当前网段的 NFS 权限。
                </li>
              </ul>
              <Typography.Title level={4}>
                第 2 步　工作站：挂载（需要 sudo，在终端里做）
              </Typography.Title>
              <Typography.Paragraph>
                如果是工作站本地已挂载的 ext4 盘或本地目录，可跳过第 1、2 步直接进入第 3 步。接入
                NAS 共享时先安装工具并确认导出列表：
              </Typography.Paragraph>
              <pre className="storage-nas-code">{`sudo apt install nfs-common
showmount -e 192.168.0.247
sudo mkdir -p /mnt/nas_platform`}</pre>
              <Typography.Paragraph>在 /etc/fstab 末尾加一行（先备份）：</Typography.Paragraph>
              <pre className="storage-nas-code">
                {
                  "192.168.0.247:/volume1/rdp-dataset  /mnt/nas_platform  nfs  rw,vers=3,noatime,hard,_netdev,nofail  0  0"
                }
              </pre>
              <pre className="storage-nas-code">{`sudo systemctl daemon-reload
sudo mount /mnt/nas_platform
findmnt -no SOURCE,FSTYPE,OPTIONS /mnt/nas_platform`}</pre>
              <Typography.Paragraph>
                补充示例——独立接入模型权重共享（<code>rdp-model</code> → <code>/mnt/nas_model</code>
                ）：
              </Typography.Paragraph>
              <pre className="storage-nas-code">{`sudo mkdir -p /mnt/nas_model`}</pre>
              <Typography.Paragraph>在 /etc/fstab 末尾再加一行：</Typography.Paragraph>
              <pre className="storage-nas-code">
                {
                  "192.168.0.247:/volume1/rdp-model  /mnt/nas_model  nfs  rw,vers=3,noatime,hard,_netdev,nofail  0  0"
                }
              </pre>
              <pre className="storage-nas-code">{`sudo systemctl daemon-reload
sudo mount /mnt/nas_model
findmnt -no SOURCE,FSTYPE,OPTIONS /mnt/nas_model`}</pre>
              <Typography.Paragraph>选项说明：</Typography.Paragraph>
              <ul>
                <li>vers=3：用 NFSv3。这台 NAS 用 nfs4 挂会报 “No such file or directory”。</li>
                <li>hard：网络断了就等恢复，不让写入悄悄出错。</li>
                <li>_netdev：等网络起来再挂。</li>
                <li>nofail：NAS 不在线时不卡开机。</li>
                <li>noatime：读文件时不更新访问时间。</li>
              </ul>
              <Typography.Paragraph>
                注意：不要加 x-systemd.automount（会多一层
                autofs，平台判为叠加挂载）；挂载点不能放在别的存储盘或 /mnt/datasets 里面。
              </Typography.Paragraph>
              <Typography.Title level={4}>
                第 3 步　平台页面：检测挂载路径并登记（免重启即时生效）
              </Typography.Title>
              <Typography.Paragraph>
                宿主机完成挂载后，管理员无需手动修改配置文件或重启服务，直接在当前页面即可完成登记并即时生效：
              </Typography.Paragraph>
              <ul>
                <li>
                  在本页「检测挂载路径」面板选择宿主机已挂载盘，或手动输入目标绝对路径（支持独立挂载点及已挂载盘下的非嵌套兄弟子目录，如{" "}
                  <code>/mnt/nas/rdp_datasets</code> 与 <code>/mnt/nas/rdp_models</code>）。
                </li>
                <li>
                  勾选是否可写并点击「检测挂载路径」，核对 5
                  项可视化检查清单（目录存在、挂载身份、挂载方式与响应、实际写入权限、路径冲突预检）。
                </li>
                <li>
                  检测通过后点击「一键带入添加存储盘」，自动回填路径、祖先挂载点与 UUID/NFS
                  身份；确认<strong>用途</strong>、<strong>可写</strong>
                  与默认成员权限后提交即可免重启生效，并自动触发重扫。
                </li>
              </ul>
              <Typography.Title level={4}>用途选择与模型权重存储盘说明</Typography.Title>
              <ul>
                <li>
                  <strong>数据集</strong>
                  ：仅用于存放与同步数据集，不会出现在「模型与权重 → 架构与规则 →
                  默认权重存储盘」的下拉列表中。
                </li>
                <li>
                  <strong>模型权重</strong>
                  ：专用于存放模型架构目录与权重文件；登记时须选择「模型权重」并勾选
                  <strong>可写</strong>，提交后即可在「架构与规则」中设为默认权重存储盘。
                </li>
                <li>
                  <strong>混合</strong>
                  ：同一挂载点同时存放数据集与模型权重；勾选<strong>可写</strong>
                  后两处均可使用。如果暂时不想单独挂新共享，也可以直接点击已有可写根（如{" "}
                  <code>nas_platform</code>）的「编辑」，将用途从「数据集」改为「混合」。
                </li>
              </ul>
              <Typography.Title level={4}>以后要改时</Typography.Title>
              <ul>
                <li>
                  NAS 换了地址：先更新 /etc/fstab 并重新挂载，再回到本页点击对应存储盘的「编辑」，
                  重新检测挂载路径并保存即可免重启生效。建议在路由器里给 NAS 绑定固定地址。
                </li>
                <li>
                  再加一个共享文件夹或兄弟子目录：完成宿主机挂载（或在已挂载盘下新建子目录）后，
                  直接在本页检测并添加存储盘。
                </li>
              </ul>
            </>
          ),
        },
      ]}
    />
  );
}
