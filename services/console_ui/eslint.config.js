import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

// The two config files are plain Node scripts outside the app's tsconfig.
// `tsc -p tsconfig.node.json` typechecks vite.config.ts; they are linted
// here without type information.
const CONFIG_FILES = ["eslint.config.js", "vite.config.ts"];

function forbidImports(files, group, message) {
  return {
    files,
    rules: { "no-restricted-imports": ["error", { patterns: [{ group, message }] }] },
  };
}

export default defineConfig(
  { ignores: ["dist", "node_modules"] },
  js.configs.recommended,
  tseslint.configs.strictTypeChecked,
  reactHooks.configs.flat.recommended,
  {
    languageOptions: {
      globals: globals.browser,
      parserOptions: {
        projectService: { allowDefaultProject: CONFIG_FILES },
        tsconfigRootDir: import.meta.dirname,
      },
    },
    rules: {
      // Types from the generated contract are type-only by construction:
      // a value import of "@relayport/types" would not resolve at build time.
      "@typescript-eslint/consistent-type-imports": "error",
      "@typescript-eslint/restrict-template-expressions": ["error", { allowNumber: true }],
    },
  },
  // Shared code knows no type of notifier, and components/ no feature at all.
  forbidImports(
    ["src/notifiers/tradeQueue/**", "src/notifiers/sandboxCode/**"],
    ["**/googleSheet/**", "**/webhook/**"],
    "This folder is shared by every type of notifier: have the type pass what it needs.",
  ),
  forbidImports(
    ["src/components/**"],
    ["**/notifiers/**", "**/googleAccounts/**", "**/auth/**", "**/shell/**"],
    "A shared component does not import from a feature.",
  ),
  {
    files: CONFIG_FILES,
    extends: [tseslint.configs.disableTypeChecked],
    languageOptions: { globals: globals.node },
  },
);
