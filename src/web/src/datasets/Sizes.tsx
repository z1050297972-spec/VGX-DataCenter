// 大小共享部件（11 Q10、M1-04）；只显示实测大小，离线仍保留原统计时间。
import type { ReactElement, ReactNode } from "react";
import { Flex, Typography } from "antd";
import type { DatasetDetail } from "../api/datasets";
import { exactBytes, formatBytes } from "./formatBytes";
import { formatDateTime } from "../time";
interface Props {
  /** 数据集目录的数据集大小快照，单位字节。 */ size: DatasetDetail["dataset_size"];
  /** 与大小相关的操作入口。 */ actions: ReactNode;
}
/**
 * 展示实测大小、口径和统计时间。
 * @param props - 接口提供的大小快照；null明确表示未知或未统计。
 * @returns 数据集目录口径的大小分节，不叠加其他记录。
 * @throws 无。
 * @sideEffects 无。
 * @timeSemantics 统计时间属于最后一次统计作业，转换为浏览器本地时间显示。
 */
export function DatasetSizeSummary(props: Props): ReactElement {
  const size = props.size;
  return (
    <section>
      <Flex
        justify="space-between"
        align="center"
        gap="middle"
        wrap
        className="browser-size-heading"
      >
        <Typography.Title level={5}>数据集大小</Typography.Title>
        <Flex gap="small" wrap className="browser-size-actions">
          {props.actions}
        </Flex>
      </Flex>
      <Typography.Paragraph title={exactBytes(size.size_bytes)}>
        统计大小：{size.size_bytes === null ? "未统计" : formatBytes(size.size_bytes)}
        {" · LeRobot 只计 parquet、mp4 和 meta；其他格式计全部大小"}
      </Typography.Paragraph>
      <Typography.Paragraph type="secondary">
        新建数据集、新增软链或修改存放路径后会自动重新统计受影响的数据集；也可点击“统计大小”按需立即统计。
      </Typography.Paragraph>
      <Typography.Paragraph>
        统计时间：
        {size.size_checked_at ? formatDateTime(size.size_checked_at) : "未统计"}
      </Typography.Paragraph>
    </section>
  );
}
