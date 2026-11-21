// A1 入口骨架：阶段 B 从公开详情组件验证用户在未选深度时不能发起预览。
import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { AgibotWorkflow } from "./AgibotWorkflow";

it.skip("未选择深度时不能预览，也没有手动筛选任务或修改区间的控件", () => {
  render(<AgibotWorkflow datasetId="alpha-fixture" />);
  expect(screen.getByRole("button", { name: "预览" }).hasAttribute("disabled")).toBe(true);
  expect(screen.queryByRole("combobox", { name: /任务|子集|型号|Episode/ })).toBeNull();
  expect(screen.queryByRole("spinbutton", { name: /区间/ })).toBeNull();
});
