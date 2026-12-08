import { readdir, readFile, lstat } from "node:fs/promises";
import { resolve, dirname, relative } from "node:path";
import { parseSkill } from "../assets/catalog.js";

const names = new Set();
const directories = await readdir("skills", { withFileTypes: true });
let checked = 0;
for (const directory of directories) {
  if (!directory.isDirectory()) continue;
  const root = resolve("skills", directory.name);
  const path = `${root}/SKILL.md`;
  const raw = await readFile(path, "utf8");
  const skill = parseSkill(raw, relative(process.cwd(), path));
  if (skill.name !== directory.name || names.has(skill.name))
    throw new Error(`Duplicate or mismatched skill name: ${directory.name}`);
  names.add(skill.name);
  async function walk(folder) {
    for (const entry of await readdir(folder, { withFileTypes: true })) {
      const file = resolve(folder, entry.name);
      const stat = await lstat(file);
      if (stat.isSymbolicLink())
        throw new Error(`Symlink not allowed in public skill: ${file}`);
      if (entry.isDirectory()) {
        await walk(file);
        continue;
      }
      if (
        entry.name === "AGENTS.md" ||
        entry.name.startsWith(".") ||
        /\.(?:key|pem|db|sqlite3?)$/.test(entry.name)
      )
        throw new Error(`Private material in skill: ${file}`);
      if (!/\.(md|txt|py|sh|json|yaml|yml)$/.test(file)) continue;
      const content = await readFile(file, "utf8");
      if (
        /(?:gh[pousr]_|github_pat_|sk_live_)[A-Za-z0-9_]{16,}/.test(content) ||
        /(?:api_key|token|password|secret)\s*[=:]\s*["'][A-Za-z0-9_-]{20,}["']/i.test(
          content,
        )
      )
        throw new Error(`Possible credential in ${file}`);
      if (/\.(md|txt)$/.test(file)) {
        for (const match of content.matchAll(/\]\(([^\s)]+)\)/g)) {
          const target = match[1];
          if (/^(?:[a-z]+:|#|\/)/i.test(target)) continue;
          const local = resolve(dirname(file), target.split("#")[0]);
          if (!local.startsWith(`${root}/`))
            throw new Error(`Resource outside skill: ${file}`);
          await lstat(local);
        }
      }
    }
  }
  await walk(root);
  checked++;
}
if (!checked) throw new Error("No skills found");
console.log(
  `Validated ${checked} skill(s): metadata, names, resources, credential patterns.`,
);
