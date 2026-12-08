import { marked } from "./vendor/marked.js";
import createDOMPurify from "./vendor/purify.js";
import { githubFileUrl } from "./config.js";

export function renderMarkdown(
  markdown,
  skillPath,
  revision,
  browserWindow = window,
) {
  const purifier = createDOMPurify(browserWindow);
  const fragment = purifier.sanitize(
    marked.parse(markdown, { gfm: true, breaks: false }),
    {
      RETURN_DOM_FRAGMENT: true,
      USE_PROFILES: { html: true },
      FORBID_TAGS: [
        "style",
        "form",
        "input",
        "button",
        "textarea",
        "select",
        "video",
        "audio",
        "iframe",
      ],
      FORBID_ATTR: ["style", "id", "name"],
    },
  );
  const base = githubFileUrl(skillPath, revision);
  for (const link of fragment.querySelectorAll("a[href]")) {
    const href = link.getAttribute("href");
    try {
      const url = new URL(href, base);
      if (!["https:", "http:", "mailto:"].includes(url.protocol)) {
        link.removeAttribute("href");
        continue;
      }
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    } catch {
      link.removeAttribute("href");
    }
  }
  for (const image of fragment.querySelectorAll("img")) {
    const src = image.getAttribute("src") || "";
    try {
      const url = new URL(src, base.replace("/blob/", "/raw/"));
      if (url.protocol !== "https:") {
        image.remove();
        continue;
      }
      image.src = url.href;
      image.loading = "lazy";
      image.referrerPolicy = "no-referrer";
    } catch {
      image.remove();
    }
  }
  for (const table of [...fragment.querySelectorAll("table")]) {
    const wrapper = browserWindow.document.createElement("div");
    wrapper.className = "table-scroll";
    wrapper.tabIndex = 0;
    wrapper.setAttribute("role", "region");
    wrapper.setAttribute("aria-label", "表格，可横向滚动");
    table.replaceWith(wrapper);
    wrapper.append(table);
  }
  return fragment;
}
