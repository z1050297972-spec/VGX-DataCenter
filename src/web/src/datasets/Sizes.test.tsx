// M1.5-16 大小说明验收；直接验证共用大小区域的用户可见内容。
import { expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { DatasetSizeSummary } from "./Sizes";
import { detail } from "./testSupport";

// 契约：统计大小区域给出简洁准确的按需/增量统计说明，不再包含过期定时或编辑字段误导文案。
it("大小区域展示简洁准确的按需与增量统计说明", () => {
  try {
    render(<DatasetSizeSummary size={detail.dataset_size} actions={null} />);
    const hint = screen.getByText(
      /新建数据集、新增软链或修改存放路径后会自动重新统计受影响的数据集/,
    );
    expect(hint.textContent).toContain("统计大小");
    expect(document.body.textContent).not.toContain("凌晨 03:00");
    expect(document.body.textContent).not.toContain("例如编辑字段之后");
    expect(document.body.textContent).not.toContain("回填");
  } finally {
    cleanup();
  }
});
