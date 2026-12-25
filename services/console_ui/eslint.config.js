import js from "@eslint/js";
import { defineConfig } from "eslint/config";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

// The two config files are plain Node scripts outside the app's tsconfig.
// `tsc -p tsconfig.node.json` typechecks vite.config.ts; they are linted
// here without type information.
const CONFIG_FILES = ["eslint.config.js", "vite.config.ts"];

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
  {
    files: CONFIG_FILES,
    extends: [tseslint.configs.disableTypeChecked],
    languageOptions: { globals: globals.node },
  },
);
