import { load as loadYaml, JSON_SCHEMA } from "./vendor/yaml.js";
import {
  API_BASE,
  BRANCH,
  CACHE_KEY,
  CACHE_TTL_MS,
  FETCH_CONCURRENCY,
  RAW_BASE,
  REQUEST_TIMEOUT_MS,
  SKILL_FILE_PATTERN,
  SKILL_NAME_PATTERN,
} from "./config.js";

export function parseSkill(raw, path) {
  const normalized = raw.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
  const match = normalized.match(/^---\n([\s\S]*?)\n---(?:\n|$)/);
  if (!match) throw new Error("缺少 YAML 元信息");
  const meta = loadYaml(match[1], { schema: JSON_SCHEMA });
  if (
    !meta ||
    typeof meta.name !== "string" ||
    !SKILL_NAME_PATTERN.test(meta.name) ||
    meta.name.length > 64
  ) {
    throw new Error("name 必须是小写字母、数字及连字符组成的技能名称");
  }
  if (typeof meta.description !== "string" || !meta.description.trim())
    throw new Error("缺少 description");
  const body = normalized.slice(match[0].length);
  const title = body.match(/^#\s+(.+)$/m)?.[1]?.trim() || meta.name;
  return {
    name: meta.name,
    description: meta.description.trim(),
    title,
    body,
    raw,
    path,
    version: String(meta.metadata?.version || "—"),
  };
}

export function filterSkills(skills, query) {
  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  return skills.filter((skill) =>
    terms.every((term) =>
      `${skill.name} ${skill.title} ${skill.description}`
        .toLocaleLowerCase()
        .includes(term),
    ),
  );
}

async function mapLimit(items, mapper) {
  const output = new Array(items.length);
  let next = 0;
  await Promise.all(
    Array.from(
      { length: Math.min(FETCH_CONCURRENCY, items.length) },
      async () => {
        while (next < items.length) {
          const index = next++;
          output[index] = await mapper(items[index]);
        }
      },
    ),
  );
  return output;
}

function decodeSnapshot(value) {
  if (
    !value ||
    !/^[a-f0-9]{40}$/.test(value.revision) ||
    !Number.isFinite(value.updatedAt) ||
    !Array.isArray(value.skills) ||
    !Array.isArray(value.errors)
  )
    return null;
  const skills = value.skills.map((item) => {
    if (typeof item.raw !== "string" || !SKILL_FILE_PATTERN.test(item.path))
      throw new Error("Invalid cache");
    return parseSkill(item.raw, item.path);
  });
  return {
    ...value,
    skills,
    errors: value.errors.filter((item) => typeof item === "string"),
  };
}

export function createCatalogLoader({
  fetcher = fetch,
  storage,
  now = Date.now,
} = {}) {
  let memory;
  let pending;
  function readCache() {
    if (memory) return memory;
    try {
      memory = decodeSnapshot(
        JSON.parse(storage?.getItem(CACHE_KEY) || "null"),
      );
    } catch {
      /* Untrusted or unavailable storage. */
    }
    return memory;
  }
  async function request(url, json = true) {
    let response;
    try {
      response = await fetcher(url, {
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
        cache: "no-cache",
      });
    } catch {
      throw new Error("暂时无法连接 GitHub，请稍后刷新");
    }
    if (!response.ok) {
      if (response.status === 403 || response.status === 429)
        throw new Error("GitHub 请求暂时受限，请稍后刷新");
      throw new Error(`GitHub 内容读取失败（${response.status}），请稍后刷新`);
    }
    return json ? response.json() : response.text();
  }
  async function refresh() {
    const previous = readCache();
    try {
      const ref = await request(`${API_BASE}/git/ref/heads/${BRANCH}`);
      const revision = ref.object?.sha;
      if (!/^[a-f0-9]{40}$/.test(revision || ""))
        throw new Error("GitHub 返回了无效的版本信息");
      let snapshot;
      if (previous?.revision === revision && previous.errors.length === 0) {
        snapshot = { ...previous, updatedAt: now() };
      } else {
        const tree = await request(
          `${API_BASE}/git/trees/${revision}?recursive=1`,
        );
        if (tree.truncated || !Array.isArray(tree.tree))
          throw new Error("GitHub 未返回完整目录，请稍后重试");
        const paths = tree.tree
          .filter(
            (item) =>
              item.type === "blob" &&
              item.mode !== "120000" &&
              SKILL_FILE_PATTERN.test(item.path),
          )
          .map((item) => item.path)
          .sort();
        const errors = [];
        const parsed = await mapLimit(paths, async (path) => {
          const raw = await request(
            `${RAW_BASE}/${revision}/${path.split("/").map(encodeURIComponent).join("/")}`,
            false,
          );
          try {
            return parseSkill(raw, path);
          } catch (error) {
            errors.push(`${path}：${error.message}`);
            return null;
          }
        });
        const names = new Set();
        const skills = parsed.filter((skill) => {
          if (!skill) return false;
          if (names.has(skill.name)) {
            errors.push(`${skill.path}：技能名称 ${skill.name} 重复`);
            return false;
          }
          names.add(skill.name);
          return true;
        });
        snapshot = { revision, skills, errors, updatedAt: now() };
      }
      memory = snapshot;
      try {
        storage?.setItem(CACHE_KEY, JSON.stringify(snapshot));
      } catch {
        /* Memory cache still works. */
      }
      return { ...snapshot, stale: false };
    } catch (error) {
      if (previous) return { ...previous, stale: true, error: error.message };
      throw error;
    }
  }
  return {
    load(force = false) {
      if (pending) return pending;
      const cached = readCache();
      if (
        !force &&
        cached &&
        now() >= cached.updatedAt &&
        now() - cached.updatedAt < CACHE_TTL_MS
      )
        return Promise.resolve({ ...cached, stale: false });
      pending = refresh().finally(() => {
        pending = undefined;
      });
      return pending;
    },
  };
}
