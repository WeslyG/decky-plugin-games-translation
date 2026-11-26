import { execFileSync } from "node:child_process";
import { readFileSync, readdirSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, relative, resolve, sep } from "node:path";
import commonjs from "@rollup/plugin-commonjs";
import { nodeResolve } from "@rollup/plugin-node-resolve";
import replace from "@rollup/plugin-replace";
import externalGlobals from "rollup-plugin-external-globals";

const manifest = JSON.parse(readFileSync("plugin.json", "utf8"));
const sourceDir = resolve("src/frontend");
const emitDir = resolve(".build");
const require = createRequire(import.meta.url);
const tsc = join(dirname(require.resolve("typescript/package.json")), "bin", "tsc");

const typescript = {
  name: "typescript-cli",
  buildStart() {
    this.addWatchFile(resolve("tsconfig.json"));
    for (const file of readdirSync(sourceDir, { recursive: true })) {
      if (/\.tsx?$/.test(file)) this.addWatchFile(join(sourceDir, file));
    }
    execFileSync(
      process.execPath,
      [tsc, "--outDir", emitDir, "--sourceMap", "--inlineSources", "--noEmitOnError"],
      { stdio: "inherit" },
    );
  },
  load(id) {
    const file = relative(sourceDir, id);
    if (file.startsWith(".." + sep) || !/\.tsx?$/.test(file)) return null;

    const output = join(emitDir, file.replace(/\.tsx?$/, ".js"));
    const map = JSON.parse(readFileSync(output + ".map", "utf8"));
    map.sources = [id];
    const code = readFileSync(output, "utf8").replace(/\n\/\/# sourceMappingURL=[^\r\n]*\s*$/, "");
    return { code, map };
  },
};

export default {
  input: "src/frontend/index.tsx",
  context: "window",
  external: ["react", "react-dom", "@decky/ui"],
  plugins: [
    typescript,
    commonjs(),
    nodeResolve({ browser: true, extensions: [".mjs", ".js", ".json", ".node", ".ts", ".tsx"] }),
    externalGlobals({
      react: "SP_REACT",
      "react/jsx-runtime": "SP_JSX",
      "react-dom": "SP_REACTDOM",
      "@decky/ui": "DFL",
      "@decky/manifest": JSON.stringify(manifest),
    }),
    replace({
      preventAssignment: false,
      "process.env.NODE_ENV": JSON.stringify(process.env.NODE_ENV || "production"),
    }),
  ],
  treeshake: {
    pureExternalImports: { pure: ["@decky/ui", "@decky/api"] },
    preset: "smallest",
  },
  output: {
    dir: "dist",
    format: "esm",
    sourcemap: true,
    sourcemapPathTransform: (path) => path.replace(
      /^\.\.\//,
      "decky://decky/plugin/" + encodeURIComponent(manifest.name) + "/",
    ),
    exports: "default",
  },
};
