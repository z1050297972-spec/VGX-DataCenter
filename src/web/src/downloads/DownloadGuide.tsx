// 开源下载页静态展开式说明：解释 rdp-dl 工作原理、6 项防呆与可靠性措施，以及「平台在线预检（inspect）」的作用。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";

const FLOW_STEPS = [
  {
    step: "1",
    title: "解析固定版本与清单",
    badge: "联网探清单",
    detail:
      "连接 hf-mirror.com 或官方接口，把分支或标签锁定为具体 commit 号，拉取完整文件树、每个文件的字节大小与官方哈希指纹。",
  },
  {
    step: "2",
    title: "本地先按条件裁剪",
    badge: "只下需要的",
    detail:
      "正式拉取前先在本地按子目录、单目录剥离前缀、跳过视频、剔除多余机位相机及通配规则，筛出真正要下的目标文件列表。",
  },
  {
    step: "3",
    title: "多线程并发流式拉取",
    badge: "边下边校验",
    detail:
      "并发写入 .part 临时文件，边下载边流式核对字节大小与 LFS SHA-256 / Git SHA-1 指纹，全部吻合后才原子改名转正。",
  },
  {
    step: "4",
    title: "写血缘回执与秒级入库",
    badge: "免重算哈希",
    detail:
      "落盘自动生成 .download_receipt.json 回执与逐文件哈希清单；自动入库或扫描同步时直接认出「开源下载」，无需对几十 GB 数据重算哈希。",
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
              <Typography.Text strong>下载工具原理、防呆措施与「平台在线预检」说明</Typography.Text>
              <span className="downloads-guide-badges">
                <span className="downloads-guide-pill">终端与平台共用 rdp-dl</span>
                <span className="downloads-guide-pill">6 项断点与校验保护</span>
                <span className="downloads-guide-pill">预检只探路不落盘</span>
              </span>
            </div>
          ),
          children: (
            <div className="downloads-guide-body">
              <div className="downloads-guide-section">
                <div className="downloads-guide-section-head">
                  <Typography.Text strong>
                    一、平台的下载工具是什么原理？（终端优先、平台轻调度）
                  </Typography.Text>
                </div>
                <p className="downloads-guide-lead">
                  底层统一调用本机零第三方依赖的独立下载程序 <code>rdp-dl</code>（纯 Python 3
                  标准库）。右侧「<strong>2. 终端执行命令</strong>」与「
                  <strong>3. 平台后台运行</strong>」执行的是<strong>同一个 rdp-dl 工具</strong>
                  ——平台不再单独维护另一套下载器，只作为轻量调度壳：托管后台子进程、每 500
                  毫秒实时回传终端日志、通过子进程环境变量安全传入管理员配置的 <code>HF_TOKEN</code>
                  （密钥绝不出现在页面命令或日志里），并在数据集下完后同盘秒级改名入库。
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
                  <Typography.Text strong>二、添加了哪些防呆与可靠性措施？</Typography.Text>
                  <ul className="downloads-guide-list">
                    <li>
                      <strong>国内镜像直连与公开仓零代理耗损</strong>：默认走{" "}
                      <code>hf-mirror.com</code> 且启用 <code>--proxy none</code>{" "}
                      直连，自动绕开服务器上可能残留的失效系统代理；识别到公开仓库时自动匿名拉取并拦截跳回海外官方
                      CDN 的重定向，防止误耗代理流量。
                    </li>
                    <li>
                      <strong>.part 临时文件隔离与断点续传</strong>：未下完的文件一律先写{" "}
                      <code>.part</code> 临时文件，绝不把半截残缺文件当成完好数据；支持 HTTP{" "}
                      <code>Range</code> 断点续传，断网或按 <code>Ctrl+C</code>{" "}
                      中断后重跑同一命令直接接着下。
                    </li>
                    <li>
                      <strong>掉速自动换连接与尾轮补拉</strong>：内置 <code>429</code> 限流退避与
                      NFSv3
                      瞬时抖动重试；遇到个别连接尾部掉速会自动断开换新连接续传，主队列跑完后还会对偶发失败的文件自动补拉一轮。
                    </li>
                    <li>
                      <strong>流式哈希防传损 + 离线复查</strong>
                      ：下载时同步核对文件大小与 SHA-256 / SHA-1
                      指纹，杜绝镜像站静默传错；落盘后随时可执行{" "}
                      <code>rdp-dl verify &lt;目录&gt; --hash</code> 不联网离线复查全部文件。
                    </li>
                    <li>
                      <strong>令牌安全隔离与跨域剥离</strong>
                      ：平台后台运行时仅通过子进程环境变量传入 <code>HF_TOKEN</code>
                      ，不留命令行与日志痕迹；发生跨出镜像站的重定向时自动剥离请求头中的令牌防泄露。
                    </li>
                    <li>
                      <strong>存储根用途防呆与防断连控制</strong>
                      ：页面按「数据集 /
                      模型权重」自动过滤匹配的存储盘防下错目录；支持并发线程数与全局限速调节，超大数据可开启{" "}
                      <code>systemd 后台</code> 开关防 SSH 断开中断。
                    </li>
                  </ul>
                </div>

                <div className="downloads-guide-panel downloads-guide-panel-accent">
                  <Typography.Text strong>
                    三、「平台在线预检（inspect）」是什么意思？
                  </Typography.Text>
                  <p className="downloads-guide-lead">
                    就是正式开下前的<strong>「只读探路」</strong>。点击右下角「
                    <strong>平台在线预检（inspect）</strong>
                    」后，平台会在后台临时目录跑一次 <code>rdp-dl inspect</code>{" "}
                    只读作业并跳到作业日志页展示结果——
                    <strong>
                      不会下载任何真实大文件，不占用目标存储盘空间，也不会改动任何正式目录
                    </strong>
                    。
                  </p>
                  <ul className="downloads-guide-list">
                    <li>
                      <strong>测连通与看真实版本</strong>
                      ：确认当前镜像站与网络能否连上目标仓库，并查看分支当前对应的真实固定{" "}
                      <code>commit</code> 号。
                    </li>
                    <li>
                      <strong>验受限仓 Token 授权</strong>
                      ：遇到需要网页签署协议的受限（Gated）或私有仓库，自动做一次单文件{" "}
                      <code>HEAD</code> 授权探测，提前告知平台配置的 <code>HF_TOKEN</code>{" "}
                      是否已获准访问，避免正式开下才整批报 <code>403</code>。
                    </li>
                    <li>
                      <strong>算文件总数与占用体积</strong>
                      ：列出仓库内文件总数（LFS
                      大文件与普通小文件各多少）及总大小，先看清目标存储盘装不装得下再动手。
                    </li>
                    <li>
                      <strong>看 LeRobot 相机与子目录</strong>：自动读取远端轻量的{" "}
                      <code>meta/info.json</code>
                      ，列出版本、机型、集数/帧数/帧率、<strong>全部相机视角名称</strong>
                      及多任务仓的子目录——方便回来填「仅下载指定子目录」或「排除指定相机」精准瘦身（若想预览填好筛选条件后的裁剪体积，也可直接复制右侧第
                      2 条终端探测命令运行）。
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
