export const REPOSITORY = "general10/st-skills";
export const BRANCH = "main";
export const REPOSITORY_URL = `https://github.com/${REPOSITORY}`;
export const API_BASE = `https://api.github.com/repos/${REPOSITORY}`;
export const RAW_BASE = `https://raw.githubusercontent.com/${REPOSITORY}`;
export const CACHE_TTL_MS = 5 * 60 * 1000;
export const REQUEST_TIMEOUT_MS = 15000;
export const FETCH_CONCURRENCY = 4;
export const CACHE_KEY = `st-skills:v1:${REPOSITORY}:${BRANCH}`;
export const COPY_FEEDBACK_MS = 1800;
export const SKILL_FILE_PATTERN = /^skills\/[^/]+\/SKILL\.md$/;
export const SKILL_NAME_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

export function installationCommand(name) {
  return `npx skills add ${REPOSITORY}${name ? ` --skill ${name}` : ""}`;
}

export function githubFileUrl(path, revision = BRANCH) {
  return `${REPOSITORY_URL}/blob/${revision}/${path.split("/").map(encodeURIComponent).join("/")}`;
}
