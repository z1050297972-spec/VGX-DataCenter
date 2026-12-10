// Tab 2 数据准入矩阵「批量检查与清单导出」展开式使用说明：纯静态说明，无接口请求与副作用。
import type { ReactElement } from "react";
import { Typography } from "antd";

/** 渲染三栏式使用说明面板，由卡片右上角「使用说明」按钮控制展开与收起。 */
export function AdmissionGuidePanel(): ReactElement {
  return (
    <div className="models-guide-panel">
      <div className="models-guide-grid">
        <div className="models-guide-col">
          <Typography.Text strong>一般怎么用？（4 步走）</Typography.Text>
          <ol className="models-guide-list">
            <li>
              先选好上方的模型架构，点 <strong>批量检查未检数据集</strong>（或勾选几行点{" "}
              <strong>快速抽样检查</strong>），先过一遍。
            </li>
            <li>
              点行内 <strong>审核抽屉</strong> 看检查报告，给数据集打人工结论（
              <code>可进管线 / 需适配 / 不适用</code>）；重点数据放行前再跑{" "}
              <strong>深度全检</strong>。
            </li>
            <li>
              数据改过或规则升级后出现过期提示时，点 <strong>一键重检过期数据集</strong> 刷新结果。
            </li>
            <li>
              按需勾选右侧导出条件，确认「将要导出」标签后，下载清单或直接{" "}
              <strong>保存至服务器 / 送往 L4 工具</strong>。
            </li>
          </ol>
        </div>

        <div className="models-guide-col">
          <Typography.Text strong>第一步的 4 个检查按钮怎么选？</Typography.Text>
          <ul className="models-guide-list">
            <li>
              <strong>快速抽样检查（默认）</strong>：查表格<strong>已勾选</strong>
              项；子目录超过 32 个时均匀抽 12 个、每个子目录抽首中尾几段，速度快，适合初筛。
            </li>
            <li>
              <strong>深度全检</strong>：查表格<strong>已勾选</strong>
              项；全量扫完所有子目录和每一段数据，耗时较长但最稳妥，适合正式训练前把关。
            </li>
            <li>
              <strong>一键重检过期 / 批量检查未检</strong>
              ：无需勾选，自动挑出当前列表里的旧记录或未查项，按快速抽样批量开查（超 200
              条自动分批）。
            </li>
            <li>所有检查都只看不改，不会动原文件，也不会清掉人工审核结论。</li>
          </ul>
        </div>

        <div className="models-guide-col">
          <Typography.Text strong>第二步的筛选与 3 种导出方式</Typography.Text>
          <ul className="models-guide-list">
            <li>
              <strong>默认过滤</strong>
              ：只导出检查通过的数据；未检、不通过、报错、已移除及你无权访问的目录都会自动滤掉。
            </li>
            <li>
              <strong>4 个勾选项</strong>
              ：分别控制是否限定已勾选行、是否只要人工标过「可进管线」、是否排除过期旧结果、是否去掉带轻微警告的数据。
            </li>
            <li>
              <strong>下载 JSON 清单</strong>：下载完整文件到本机，适合留档、交接或自写脚本读取。
            </li>
            <li>
              <strong>下载 release-input.tsv</strong>：下载 5 列表格给打包发布用（
              <code>robot_config</code> 故意留空，下载后按实际配置补填）。
            </li>
            <li>
              <strong>保存至服务器 / 送往 L4 工具</strong>
              ：直接存到服务器并给出路径，下方可一键跳工具箱做管线验收、归一化统计或导出{" "}
              <code>.txt</code>。
            </li>
          </ul>
        </div>
      </div>
    </div>
  );
}
