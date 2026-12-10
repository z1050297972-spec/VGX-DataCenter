// Tab 2 数据准入矩阵「批量检查与清单导出」折叠操作指南：纯静态说明，无接口请求与副作用。
import type { ReactElement } from "react";
import { Collapse, Typography } from "antd";

/** 展示默认收起的准入批量检查与清单导出操作指南，帮助成员理解各按钮差异、筛选标准与推荐流程。 */
export function AdmissionGuide(): ReactElement {
  return (
    <Collapse
      size="small"
      items={[
        {
          key: "admission-guide",
          label: "操作指南：各按钮含义、筛选标准与推荐顺序",
          children: (
            <div className="models-stack">
              <div>
                <Typography.Text strong>推荐操作顺序</Typography.Text>
                <ol className="models-guide-list">
                  <li>
                    先选定上方「目标模型架构」，点 <strong>批量检查未检数据集</strong>
                    （或在下方表格勾选目标数据集后点 <strong>快速抽样检查</strong>）完成初筛。
                  </li>
                  <li>
                    点行内 <strong>审核抽屉</strong> 查看自动检查明细与抽样证据，填写人工结论（
                    <code>可进管线 / 需适配 / 不适用</code>）；重要数据集放行前可勾选并执行{" "}
                    <strong>深度全检</strong>。
                  </li>
                  <li>
                    若数据内容变动或架构规则升级（出现「数据已变更 / 规则已升级」角标），点{" "}
                    <strong>一键重检过期数据集</strong> 刷新结果。
                  </li>
                  <li>
                    按需要勾选下方导出筛选条件，确认「当前导出范围」提示无误后，下载清单或直接{" "}
                    <strong>保存至服务器 / 送往 L4 工具</strong>。
                  </li>
                </ol>
              </div>

              <div>
                <Typography.Text strong>
                  步骤 1：4 个检查按钮的区别（严格只读，不改原数据，不覆盖人工审核结论）
                </Typography.Text>
                <ul className="models-guide-list">
                  <li>
                    <strong>快速抽样检查（默认）</strong>：作用于<strong>表格中已勾选</strong>
                    的数据集。单数据集超过 32 个子集时均匀抽样 12 个，每个子集抽检首/中/末少量
                    episode（按架构规则 <code>sample_episodes</code>），速度快，适合日常普查。
                  </li>
                  <li>
                    <strong>深度全检</strong>：作用于<strong>表格中已勾选</strong>
                    的数据集。全量扫描所有子集与全部
                    episode，耗时较长但覆盖最完整，适合正式放行前终审或告警复核。
                  </li>
                  <li>
                    <strong>一键重检过期数据集</strong>：作用于<strong>当前列表</strong>
                    中新鲜度为「数据已变更 / 规则已升级 / 均变更」的数据集，按快速抽样模式重检（超
                    200 条自动分批）。
                  </li>
                  <li>
                    <strong>批量检查未检数据集</strong>：作用于<strong>当前列表</strong>
                    中尚未检测过的数据集，按快速抽样模式批量检查（超 200 条自动分批）。
                  </li>
                </ul>
              </div>

              <div>
                <Typography.Text strong>步骤 2：清单导出筛选标准与 3 种产物对比</Typography.Text>
                <ul className="models-guide-list">
                  <li>
                    <strong>默认基础门槛（始终生效）</strong>
                    ：仅汇总自动结论为「通过 / 部分通过 /
                    告警」的数据集中通过的子集（自动排除不通过、异常、未检及已移除数据集，并按当前账号存储根权限自动裁剪无权路径）。
                  </li>
                  <li>
                    <strong>仅导出已勾选 (N)</strong>
                    ：勾选表格行后出现；勾选时只从已勾数据集筛选，取消勾选则面向当前架构全部可见且已检通过的数据集。
                  </li>
                  <li>
                    <strong>仅已审核「可进管线」</strong>
                    ：叠加要求人工审核结论为「可进管线」（不勾则「待审核」等状态只要自动通过也会导出）。
                  </li>
                  <li>
                    <strong>排除已过期数据/规则</strong>
                    ：仅保留新鲜度为「最新」的检查结果，剔除数据或规则变动后尚未重检的旧记录。
                  </li>
                  <li>
                    <strong>仅严格通过（不含告警）</strong>
                    ：勾选后只保留纯「通过」子集；不勾则把「通过」与带「告警」的子集一并纳入。
                  </li>
                  <li>
                    <strong>下载 JSON 清单</strong>：下载结构化 JSON 到本机（含筛选条件、
                    <code>data_signature</code> 与通过子集路径），适合存档、交接或自写脚本读取。
                  </li>
                  <li>
                    <strong>下载 release-input.tsv</strong>：下载 5 列制表符表（
                    <code>
                      source_group / robot_config / storage_root / source_rel / target_rel
                    </code>
                    ）到本机；<code>robot_config</code> 刻意留空不猜测，补填实际 YAML 后供{" "}
                    <code>build-release</code> 发布打包使用。
                  </li>
                  <li>
                    <strong>保存至服务器 / 送往 L4 工具</strong>
                    ：将同口径 JSON 落盘到服务器受控目录并给出绝对路径，可直接复制或一键跳转工具箱{" "}
                    <code>lingbot_pretrain_utils</code> 执行 <code>verify_group</code>（L4 验收）、
                    <code>norm_stats</code>（归一化统计）与 <code>export_txt</code>（导出 .txt
                    路径列表）。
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
