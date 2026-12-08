import {
  CACHE_TTL_MS,
  COPY_FEEDBACK_MS,
  REPOSITORY,
  REPOSITORY_URL,
  BRANCH,
  installationCommand,
  githubFileUrl,
} from "./config.js";
import { createCatalogLoader, filterSkills } from "./catalog.js";
import { renderMarkdown } from "./markdown.js";

const $ = (id) => document.getElementById(id);
let storage;
try {
  storage = localStorage;
} catch {
  /* Storage may be disabled. */
}
const loader = createCatalogLoader({ storage });
let catalog;
let loading = false;
let failure = "";
let toastTimer;
const copyIcon =
  '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/></svg>';

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function notify(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => {
    $("toast").hidden = true;
  }, COPY_FEEDBACK_MS);
}

async function copyCommand(command, button) {
  try {
    await navigator.clipboard.writeText(command);
    button.dataset.copied = "true";
    notify("安装命令已复制");
    setTimeout(() => {
      delete button.dataset.copied;
    }, COPY_FEEDBACK_MS);
  } catch {
    const range = document.createRange();
    range.selectNodeContents(button.querySelector("code"));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    notify("自动复制不可用，已选中命令，请手动复制");
  }
}

function commandButton(command) {
  const button = element("button", "command");
  button.type = "button";
  button.setAttribute("aria-label", "复制安装命令");
  const prompt = element("span", "prompt", "$");
  prompt.setAttribute("aria-hidden", "true");
  button.append(prompt, element("code", "", command));
  const icon = document.createElement("span");
  icon.innerHTML = copyIcon;
  button.append(icon);
  button.addEventListener("click", () => copyCommand(command, button));
  return button;
}

function noticeText() {
  if (failure) return failure;
  if (!catalog) return "";
  return [
    catalog.stale ? `${catalog.error}。当前显示上次缓存内容。` : "",
    ...catalog.errors,
  ]
    .filter(Boolean)
    .join("；");
}

function renderList() {
  const container = $("skill-list");
  container.replaceChildren();
  container.setAttribute("aria-busy", String(loading));
  const notice = noticeText();
  $("catalog-notice").textContent = notice;
  $("catalog-notice").hidden = !notice;
  $("refresh").disabled = loading;
  $("refresh").textContent = loading ? "正在刷新…" : "刷新目录 ↻";
  if (!catalog) {
    $("skill-count").textContent = "—";
    $("sync-label").textContent = failure ? "连接暂时不可用" : "正在读取仓库";
    container.append(
      element(
        "div",
        "empty-state",
        failure
          ? "暂时无法读取技能，请点击「刷新目录」重试。"
          : "正在发现技能…",
      ),
    );
    return;
  }
  const skills = filterSkills(catalog.skills, $("search").value);
  $("skill-count").textContent = String(catalog.skills.length);
  $("sync-label").textContent =
    `${catalog.stale ? "缓存于" : "同步于"} ${new Date(catalog.updatedAt).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}`;
  if (!skills.length) {
    container.append(
      element(
        "div",
        "empty-state",
        $("search").value.trim()
          ? "没有找到匹配的技能，试试其他关键词。"
          : catalog.errors.length
            ? "技能文件暂时无法展示，请查看上方提示。"
            : "这里即将迎来第一个 Skill。",
      ),
    );
  }
  for (const [index, skill] of skills.entries()) {
    const row = element("a", "skill-row");
    row.href = `#/skills/${encodeURIComponent(skill.name)}`;
    const number = element(
      "span",
      "row-number",
      String(index + 1).padStart(2, "0"),
    );
    const content = element("div", "row-content");
    const title = element("div", "row-title");
    title.append(
      element("h3", "", skill.name),
      element("span", "row-source", REPOSITORY),
    );
    content.append(title, element("p", "row-description", skill.description));
    const arrow = element("span", "row-arrow", "↗");
    arrow.setAttribute("aria-hidden", "true");
    row.append(
      number,
      content,
      element("span", "row-version", skill.version),
      arrow,
    );
    container.append(row);
  }
}

function renderDetail(name) {
  const detail = $("detail");
  detail.replaceChildren();
  const breadcrumb = element("nav", "breadcrumb");
  breadcrumb.setAttribute("aria-label", "面包屑");
  const home = element("a", "", "全部技能");
  home.href = "#/";
  breadcrumb.append(
    home,
    element("span", "", "/"),
    element("span", "", name || "技能详情"),
  );
  detail.append(breadcrumb);
  const skill = catalog?.skills.find((item) => item.name === name);
  if (!skill) {
    const title = element(
      "h1",
      "detail-title",
      !catalog && loading
        ? "正在读取技能…"
        : failure
          ? "暂时无法读取技能"
          : "未找到这个技能",
    );
    detail.append(
      title,
      element(
        "p",
        "muted",
        failure ||
          (!catalog && loading
            ? "正在连接公开仓库。"
            : "该技能可能已移除，或链接不正确。"),
      ),
    );
    const retry = element("button", "text-button", "刷新重试 ↻");
    retry.type = "button";
    retry.disabled = loading;
    retry.addEventListener("click", () => refresh(true));
    detail.append(retry);
    return;
  }
  document.title = `${skill.name} — ST Skills`;
  const title = element("h1", "detail-title", skill.name);
  title.tabIndex = -1;
  detail.append(title, element("p", "detail-subtitle", skill.title));
  const grid = element("div", "detail-grid");
  const body = element("div", "detail-body");
  const install = element("section", "install-section");
  install.append(
    element("h2", "eyebrow section-rule", "安装 / INSTALLATION"),
    commandButton(installationCommand(skill.name)),
  );
  const mdSection = element("section", "markdown-section");
  const heading = element("div", "markdown-heading section-rule");
  heading.append(element("h2", "eyebrow", "SKILL.md"));
  const tabs = element("div", "view-tabs");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "文档视图");
  const renderedButton = element("button", "", "阅读");
  renderedButton.type = "button";
  renderedButton.setAttribute("aria-pressed", "true");
  const rawButton = element("button", "", "原文");
  rawButton.type = "button";
  rawButton.setAttribute("aria-pressed", "false");
  tabs.append(renderedButton, rawButton);
  heading.append(tabs);
  const article = element("article", "markdown");
  article.append(renderMarkdown(skill.body, skill.path, catalog.revision));
  const raw = element("pre", "raw-markdown");
  raw.hidden = true;
  raw.append(element("code", "", skill.raw));
  function setView(showRaw) {
    raw.hidden = !showRaw;
    article.hidden = showRaw;
    rawButton.setAttribute("aria-pressed", String(showRaw));
    renderedButton.setAttribute("aria-pressed", String(!showRaw));
  }
  renderedButton.addEventListener("click", () => setView(false));
  rawButton.addEventListener("click", () => setView(true));
  mdSection.append(heading, article, raw);
  body.append(install, mdSection);
  const aside = element("aside", "skill-sidebar");
  const facts = element("dl", "skill-facts");
  for (const [label, value] of [
    ["来源 / REPOSITORY", REPOSITORY],
    ["版本 / VERSION", skill.version],
    ["目录 / LOCATION", skill.path.replace("/SKILL.md", "")],
  ]) {
    facts.append(element("dt", "eyebrow", label));
    const dd = element("dd");
    if (value === REPOSITORY) {
      const a = element("a", "", `${value} ↗`);
      a.href = REPOSITORY_URL;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      dd.append(a);
    } else dd.textContent = value;
    facts.append(dd);
  }
  aside.append(facts);
  const source = element("a", "source-link", "查看源文件 ↗");
  source.href = githubFileUrl(skill.path);
  source.target = "_blank";
  source.rel = "noopener noreferrer";
  aside.append(source);
  const retry = element(
    "button",
    "text-button",
    loading ? "正在刷新…" : "刷新内容 ↻",
  );
  retry.type = "button";
  retry.disabled = loading;
  retry.addEventListener("click", () => refresh(true));
  aside.append(retry);
  if (noticeText()) aside.append(element("p", "notice", noticeText()));
  grid.append(body, aside);
  detail.append(grid);
}

function route() {
  const match = location.hash.match(/^#\/skills\/([^/]+)$/);
  const home = !match;
  $("home").hidden = !home;
  $("detail").hidden = home;
  if (home) {
    document.title = "ST Skills — 为你的 Agent 添一项技能";
    renderList();
  } else {
    let name;
    try {
      name = decodeURIComponent(match[1]);
    } catch {
      name = "";
    }
    renderDetail(name);
  }
}

async function refresh(force = false) {
  if (loading) return;
  loading = true;
  failure = "";
  route();
  try {
    catalog = await loader.load(force);
  } catch (error) {
    failure = error.message;
  } finally {
    loading = false;
    route();
  }
}

for (const link of document.querySelectorAll("[data-repository-link]"))
  link.href = REPOSITORY_URL;
for (const link of document.querySelectorAll("[data-skills-link]"))
  link.href = `${REPOSITORY_URL}/tree/${BRANCH}/skills`;
$("install-all").textContent = installationCommand();
$("copy-all").addEventListener("click", () =>
  copyCommand(installationCommand(), $("copy-all")),
);
$("search").addEventListener("input", renderList);
$("refresh").addEventListener("click", () => refresh(true));
window.addEventListener("hashchange", () => {
  route();
  window.scrollTo(0, 0);
  ($("detail").hidden ? $("main") : $("detail").querySelector("h1"))?.focus({
    preventScroll: true,
  });
});
document.addEventListener("keydown", (event) => {
  if (
    event.key === "/" &&
    !$("home").hidden &&
    !["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName) &&
    !event.metaKey &&
    !event.ctrlKey
  ) {
    event.preventDefault();
    $("search").focus();
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden) refresh();
}, CACHE_TTL_MS);
refresh();
