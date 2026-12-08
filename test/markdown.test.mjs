import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";
import { renderMarkdown } from "../assets/markdown.js";

test("removes active markup and rewrites relative references without breaking code", () => {
  const dom = new JSDOM("<!doctype html>");
  const content =
    '# Title\n\n[文档](references/guide.md)\n\n<script>alert(1)</script><img src=x onerror="alert(1)"><a href="javascript:alert(1)">bad</a><iframe src="https://evil.example"></iframe>\n\n```sh\necho "<script>"\n```';
  const fragment = renderMarkdown(
    content,
    "skills/demo/SKILL.md",
    "a".repeat(40),
    dom.window,
  );
  assert.equal(fragment.querySelector("script,iframe,[onerror]"), null);
  assert.equal(
    fragment.querySelector("a").href,
    `https://github.com/general10/st-skills/blob/${"a".repeat(40)}/skills/demo/references/guide.md`,
  );
  assert.equal(fragment.querySelector("a").rel, "noopener noreferrer");
  assert.equal(fragment.querySelectorAll("a")[1].hasAttribute("href"), false);
  assert.match(fragment.querySelector("pre code").textContent, /<script>/);
  dom.window.close();
});
