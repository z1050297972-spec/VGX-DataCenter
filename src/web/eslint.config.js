// 前端检查配置（2026-12-03 松绑：保留 strictTypeChecked、react-hooks 与传输边界，
// 放宽复杂度/参数上限，移除对 React 组件过严的 max-statements、内联样式禁令与强制六段 JSDoc）。
import tseslint from "typescript-eslint";
import reactHooks from "eslint-plugin-react-hooks";
import eslintComments from "@eslint-community/eslint-plugin-eslint-comments";

export default tseslint.config(
  {
    // 生成类型不手改（规范 8.2），由过期检查验证；依赖和构建产物不作源码检查。
    ignores: ["node_modules/**", "dist/**", "src/api/schema.d.ts"],
  },
  { linterOptions: { reportUnusedDisableDirectives: "error" } },
  {
    files: ["**/*.{ts,tsx}"],
    extends: [tseslint.configs.strictTypeChecked, reactHooks.configs.flat.recommended],
    languageOptions: {
      parserOptions: { project: "./tsconfig.json", tsconfigRootDir: import.meta.dirname },
      // no-restricted-globals 检查对象属性时需已登记的全局；只登记浏览器入口，不新增 globals 依赖。
      globals: { window: "readonly", self: "readonly" },
    },
    plugins: { "eslint-comments": eslintComments },
    rules: {
      complexity: ["error", 20],
      "max-params": ["error", 7],
      "no-console": "error",
      "no-restricted-globals": [
        "error",
        {
          globals: [{ name: "fetch", message: "请求必须通过 api/client 的客户端工厂。" }],
          // 同样拦截 window.fetch 和 globalThis.fetch，避免绕过统一请求边界。
          checkGlobalObject: true,
        },
      ],
      "eslint-comments/no-unlimited-disable": "error",
      "eslint-comments/require-description": "error",
      "@typescript-eslint/ban-ts-comment": [
        "error",
        {
          "ts-ignore": true,
          "ts-expect-error": "allow-with-description",
          "ts-nocheck": true,
          "ts-check": false,
          minimumDescriptionLength: 3,
        },
      ],
    },
  },
);
