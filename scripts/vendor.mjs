import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises";

const packages = {
  marked: ["lib/marked.esm.js", "marked.js", "LICENSE"],
  dompurify: ["dist/purify.es.mjs", "purify.js", "LICENSE"],
  "js-yaml": ["dist/js-yaml.mjs", "yaml.js", "LICENSE"],
};
await mkdir("assets/vendor", { recursive: true });
const versions = {};
for (const [name, [source, target, license]] of Object.entries(packages)) {
  await copyFile(`node_modules/${name}/${source}`, `assets/vendor/${target}`);
  await copyFile(
    `node_modules/${name}/${license}`,
    `assets/vendor/${name}.LICENSE`,
  );
  const pkg = JSON.parse(
    await readFile(`node_modules/${name}/package.json`, "utf8"),
  );
  versions[name] = pkg.version;
}
await writeFile(
  "assets/vendor/versions.json",
  `${JSON.stringify(versions, null, 2)}\n`,
);
