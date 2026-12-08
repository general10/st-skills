import assert from "node:assert/strict";
import test from "node:test";
import {
  createCatalogLoader,
  filterSkills,
  parseSkill,
} from "../assets/catalog.js";
import { CACHE_TTL_MS, installationCommand } from "../assets/config.js";

const md = (name, description = "并发处理轨迹") =>
  `---\nname: ${name}\ndescription: ${description}\nmetadata:\n  version: "1.2.0"\n---\n# 测试技能\n\nBody`;
function fixture() {
  const values = new Map();
  let time = 1000000;
  let revision = "a".repeat(40);
  let offline = false;
  let limited = false;
  let documents = { "skills/first/SKILL.md": md("first") };
  const requests = [];
  const storage = {
    getItem: (key) => values.get(key),
    setItem: (key, value) => values.set(key, value),
  };
  const fetcher = async (url) => {
    requests.push(url);
    if (offline) throw new Error("offline");
    if (limited) return new Response("", { status: 403 });
    if (url.includes("/git/ref/"))
      return Response.json({ object: { sha: revision } });
    if (url.includes("/git/trees/"))
      return Response.json({
        truncated: false,
        tree: Object.keys(documents).map((path) => ({
          type: "blob",
          mode: "100644",
          path,
        })),
      });
    const path = url.split(`/${revision}/`)[1];
    return new Response(documents[path], {
      status: documents[path] === undefined ? 404 : 200,
    });
  };
  return {
    storage,
    fetcher,
    now: () => time,
    requests,
    advance: () => {
      time += CACHE_TTL_MS + 1;
    },
    change: (next) => {
      documents = next;
      revision = "b".repeat(40);
    },
    offline: () => {
      offline = true;
    },
    limit: () => {
      limited = true;
    },
  };
}

test("parses YAML, supports Chinese search, rejects malformed metadata", () => {
  const skill = parseSkill(md("first"), "skills/first/SKILL.md");
  assert.equal(skill.version, "1.2.0");
  assert.equal(filterSkills([skill], "并发 轨迹").length, 1);
  assert.equal(filterSkills([skill], "not found").length, 0);
  assert.throws(() => parseSkill("no frontmatter", "x"));
  assert.throws(() => parseSkill(md("x;echo"), "x"));
  assert.equal(
    installationCommand("first"),
    "npx skills add general10/st-skills --skill first",
  );
});

test("loads additions, edits and removals from a consistent new revision", async () => {
  const f = fixture();
  const loader = createCatalogLoader(f);
  const first = await loader.load();
  assert.deepEqual(
    first.skills.map((s) => s.name),
    ["first"],
  );
  f.change({ "skills/second/SKILL.md": md("second", "更新内容") });
  f.advance();
  const second = await loader.load();
  assert.deepEqual(
    second.skills.map((s) => s.name),
    ["second"],
  );
  assert.equal(second.skills[0].description, "更新内容");
  assert.ok(
    f.requests.some((url) =>
      url.includes(`${"b".repeat(40)}/skills/second/SKILL.md`),
    ),
  );
  f.change({});
  // A genuine subsequent commit is required for remote content to change.
  const another = fixture();
  another.change({});
  const empty = await createCatalogLoader(another).load();
  assert.deepEqual(empty.skills, []);
});

test("cache avoids requests, manual refresh bypasses TTL, outage preserves prior content", async () => {
  const f = fixture();
  const loader = createCatalogLoader(f);
  await loader.load();
  const count = f.requests.length;
  await loader.load();
  assert.equal(f.requests.length, count);
  await loader.load(true);
  assert.equal(f.requests.length, count + 1);
  f.offline();
  f.advance();
  const stale = await loader.load();
  assert.equal(stale.stale, true);
  assert.equal(stale.skills[0].name, "first");
  const restored = await createCatalogLoader(f).load();
  assert.equal(restored.stale, true);
  assert.equal(restored.skills.length, 1);
});

test("initial outage and rate limiting remain errors, invalid skill is reported", async () => {
  const offline = fixture();
  offline.offline();
  await assert.rejects(createCatalogLoader(offline).load(), /连接/);
  const limited = fixture();
  limited.limit();
  await assert.rejects(createCatalogLoader(limited).load(), /受限/);
  const f = fixture();
  f.change({
    "skills/invalid/SKILL.md": "invalid",
    "skills/good/SKILL.md": md("good"),
  });
  const catalog = await createCatalogLoader(f).load();
  assert.equal(catalog.skills.length, 1);
  assert.equal(catalog.errors.length, 1);
});

test("concurrent loads coalesce and restricted storage remains usable", async () => {
  const f = fixture();
  const loader = createCatalogLoader({
    ...f,
    storage: {
      getItem() {
        throw new Error("blocked");
      },
      setItem() {
        throw new Error("full");
      },
    },
  });
  const [a, b] = await Promise.all([loader.load(), loader.load()]);
  assert.equal(a.revision, b.revision);
  assert.equal(f.requests.length, 3);
  await loader.load();
  assert.equal(f.requests.length, 3);
});
