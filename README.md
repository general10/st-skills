# ST Skills

可复用的 Agent 技能目录。网站使用纯 HTML、CSS 和 JavaScript，发布于 GitHub Pages。

## 安装

```bash
npx skills add general10/st-skills --list
npx skills add general10/st-skills --skill ags-codex-sandbox
```

安装只下载技能文件；技能需要的运行环境、服务账号和凭据按其使用说明准备。

## 添加技能

在 `skills/<name>/` 中添加 `SKILL.md` 和该技能需要的资源。文件头至少包含：

```yaml
---
name: my-skill
description: 技能的用途和适用场景。
metadata:
  version: "1.0.0"
---
```

名称使用小写字母、数字和连字符，并保持唯一。资源放在技能目录内，以相对路径引用。发布前清理真实凭据、个人路径和运行记录。

推送到 `main` 后，网页自动读取最新仓库内容；本地缓存有效期为五分钟，也可以点击刷新。无需修改手工目录或运行构建。网站通过 GitHub API 获取目录，通过固定提交地址读取技能原文；遇到限流或连接失败会显示提示，并优先保留已有缓存。

## 本地维护

使用 Node.js 22.20 以上版本和 Python 3：

```bash
npm ci
npm run validate
npm test
npm run lint
npm run format:check
npm run serve
```

打开 `http://127.0.0.1:4173`。页面读取远端仓库，尚未推送的技能通过 `npm run validate` 在本地检查；测试使用独立的模拟仓库。

浏览器依赖已固定版本并收录在 `assets/vendor/`，许可证随附。更新依赖后运行 `npm run vendor`，复查产物、测试和版本清单后再提交。网站运行时无需 npm，也不从第三方 CDN 加载脚本。

## GitHub Pages

仓库设置中选择 **Pages → Deploy from a branch → main → / (root)**。`.nojekyll` 让静态资源直接发布，不需要自定义 Actions 工作流。

自定义域名在 Pages 设置中绑定，DNS 的 CNAME 指向账号的 `github.io` 地址。域名与证书验证通过后开启 **Enforce HTTPS**。技能详情使用 hash 路由，可直接打开和刷新。网站仅公开展示技能，不保存服务凭据，也不执行技能。

每次修改同步维护 `docs/CHANGELOG.md`，记录最终行为和后续影响。
