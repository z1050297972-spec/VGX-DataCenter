// Tab 2 数据准入矩阵「批量检查与清单导出」折叠使用说明：纯静态说明，无接口请求与副作用。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";

/** 展示默认收起的使用说明，用自然易懂的中文讲清各按钮用途、筛选规则与推荐用法。 */
export function AdmissionGuide(): ReactElement {
  return (
    <Collapse
      size="small"
      items={[
        {
          key: "admission-guide",
          label: "使用说明：这些按钮分别干什么？该怎么选？",
          children: (
            <div className="models-stack">
              <div>
                <Typography.Text strong>一般怎么用？（4 步走）</Typography.Text>
                <ol className="models-guide-list">
                  <li>
                    先在上方选好要用的模型架构，点 <strong>批量检查未检数据集</strong>
                    （或在下方表格勾选几个，点 <strong>快速抽样检查</strong>），先把数据大致过一遍。
                  </li>
                  <li>
                    点每一行右边的 <strong>审核抽屉</strong>
                    ，查看检查报告里有没有问题，再选一个人工结论（
                    <code>可进管线</code>、<code>需适配</code> 或 <code>不适用</code>
                    ）。准备正式拿去训练的重点数据，建议再勾选跑一次 <strong>深度全检</strong>。
                  </li>
                  <li>
                    以后数据改过、或者架构规则调过，列表里会出现「数据已变更 /
                    规则已升级」的提示，这时候点 <strong>一键重检过期数据集</strong>{" "}
                    就能重新查一遍。
                  </li>
                  <li>
                    选好下面的筛选条件，确认「将要导出」这行提示没问题，就可以下载清单，或者直接{" "}
                    <strong>保存至服务器 / 送往 L4 工具</strong> 给训练流程用。
                  </li>
                </ol>
              </div>

              <div>
                <Typography.Text strong>
                  第一步的 4 个检查按钮有什么区别？（只看不改，不会动原数据，也不会清掉人工审核）
                </Typography.Text>
                <ul className="models-guide-list">
                  <li>
                    <strong>快速抽样检查（默认）</strong>：检查表格里<strong>已勾选</strong>
                    的数据集。如果一个数据集里子目录太多（超过 32 个），会均匀抽 12
                    个来查；每个子目录也只抽开头、中间、结尾几段数据。
                    <strong>优点是快，适合日常先筛一遍。</strong>
                  </li>
                  <li>
                    <strong>深度全检</strong>：检查表格里<strong>已勾选</strong>
                    的数据集，把里面所有子目录、每一段数据<strong>从头到尾全查一遍</strong>。
                    <strong>
                      耗时较长但最稳妥，适合正式训练前把关，或快速检查报警告后仔细核对。
                    </strong>
                  </li>
                  <li>
                    <strong>一键重检过期数据集</strong>
                    ：不用手动勾选，自动把当前列表里「数据变过 /
                    规则改过」的旧记录全挑出来，用快速抽样重查一遍（超过 200 条会自动分批）。
                  </li>
                  <li>
                    <strong>批量检查未检数据集</strong>
                    ：不用手动勾选，自动把当前列表里还没查过的数据全挑出来，用快速抽样批量开查（同样支持超
                    200 条自动分批）。
                  </li>
                </ul>
              </div>

              <div>
                <Typography.Text strong>第二步的筛选条件和 3 种导出方式怎么选？</Typography.Text>
                <ul className="models-guide-list">
                  <li>
                    <strong>默认规则（不用勾选也会生效）</strong>
                    ：只导出自动检查通过的数据；没查过、不通过、报错或已移除的数据都不会导出来；你没有权限访问的存储目录也会自动滤掉。
                  </li>
                  <li>
                    <strong>仅导出已勾选 (N)</strong>
                    ：只有在下方表格勾选了行才会出现。勾上就只导选中的这几个；取消勾选就会把当前架构下所有符合条件的数据一起导出来。
                  </li>
                  <li>
                    <strong>仅已审核「可进管线」</strong>
                    ：勾上后，只导出人工确认过「可进管线」的数据；不勾的话，还没来得及人工审、但自动检查通过的数据也会导出。
                  </li>
                  <li>
                    <strong>排除已过期数据/规则</strong>
                    ：勾上后，只导出最新查过、还没过期的数据，避免把数据或规则变动前的旧结果混进去。
                  </li>
                  <li>
                    <strong>仅严格通过（不含告警）</strong>
                    ：勾上后，只保留完全没有警告的数据；不勾的话，带轻微警告（比如帧率、相机路数提醒）的也会一并导出。
                  </li>
                  <li>
                    <strong>下载 JSON 清单</strong>
                    ：把完整清单文件下载到电脑本地（含筛选条件、数据版本标识与通过子目录路径），适合留档、发给同事或自写脚本读取。
                  </li>
                  <li>
                    <strong>下载 release-input.tsv</strong>：下载一个 5
                    列表格文件到电脑本地，用于数据打包发布。其中 <code>robot_config</code>
                    （机器人配置）一列会故意留空，避免系统乱猜，下载后按实际情况补填即可。
                  </li>
                  <li>
                    <strong>保存至服务器 / 送往 L4 工具</strong>
                    ：直接把 JSON
                    清单存到服务器上并显示路径，方便复制给服务器上的训练脚本；同时下方会出现快捷入口，一键跳转到工具箱继续做管线验收、归一化统计或导出纯路径{" "}
                    <code>.txt</code> 列表。
                  </li>
                </ul>
              </div>
            </div>
          ),
        },
      ]}
    />
  );
}
