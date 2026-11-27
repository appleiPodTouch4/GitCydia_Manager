# GitCydia Manager

在 GitHub 上自动部署 **Cydia / Sileo / Zebra** 插件源的管理工具。

- **零服务器**：仓库即源，GitHub Actions 自动生成 `Packages` / `Release`，GitHub Pages 托管
- **主页一键加源**：访客打开源主页，点 Cydia / Sileo / Zebra 按钮即可自动添加
- **本地管理面板**：单个 `manager.html`，双击打开，拖拽上传 `.deb`、编辑描述、触发构建
- **不依赖 dpkg**：构建脚本用 Python 标准库自行解析 `.deb`（ar + tar，支持 gz/xz/zst/bz2）

> `debs/` 里目前有两个示例包（`com.example.demo`、`com.example.xzdemo`），用于验证部署链路。
> 确认部署正常后删掉它们，换成你自己的插件即可。

---

## 工作原理

```
本地 manager.html ──GitHub API──▶ 仓库(config/ + debs/ + icons/ + depictions/)
                                        │ push 触发
                                        ▼
                              GitHub Actions (build.yml)
                                        │ python3 scripts/build_repo.py
                                        ▼
                        public/ (Packages, Release, index.html …)
                                        │
                                        ▼
                                  GitHub Pages
                                        │
                    ┌───────────────────┴───────────────────┐
                    ▼                                       ▼
            Cydia / Sileo / Zebra 订阅源                源主页（一键加源）
```

## 目录结构

```
.
├── config/
│   ├── repo.json          # 源名称、描述、作者、图标、主题色
│   └── packages.json      # 每个插件的展示信息覆盖（可选）
├── debs/                  # 你的 .deb 文件，放在这里
├── icons/                 # 源图标与插件图标
├── depictions/            # 自定义描述页（可选，留空则自动生成）
├── templates/index.html   # 源主页模板
├── scripts/
│   ├── build_repo.py      # 构建脚本：解析 deb → Packages / Release / 主页
│   └── make_icon.py       # 生成默认源图标（可选）
├── manager.html           # 本地管理面板（不会部署到 Pages）
└── .github/workflows/build.yml
```

---

## 快速开始

### 1. 推到自己的仓库

```bash
cd GitCydia_Manager
git init
git add .
git commit -m "init cydia repo"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

### 2. 打开 GitHub Pages

仓库 **Settings → Pages → Build and deployment → Source** 选择 **GitHub Actions**。

再确认 **Settings → Actions → General → Workflow permissions** 为 **Read and write permissions**。

### 3. 等 Actions 跑完

第一次推送会自动触发 `Build & Deploy Repo`，约 30 秒后访问：

```
https://<你的用户名>.github.io/<仓库名>/
```

主页就出来了，点按钮即可加源。

### 4. 用管理面板管理插件

双击打开 `manager.html`，填入：

| 字段 | 说明 |
|---|---|
| 仓库 | `你的用户名/仓库名` |
| 分支 | `main` |
| Token | GitHub Personal Access Token（classic），勾选 `repo` 和 `workflow` |

Token 只存在本机浏览器的 localStorage，不会发给任何第三方，请求直接打到 `api.github.com`。

> 如果浏览器拦截了 `file://` 打开页面的请求，可以在该目录执行 `python3 -m http.server 8080`，
> 然后访问 `http://localhost:8080/manager.html`。

---

## 管理面板能做什么

界面是 macOS 系统设置风格：左侧可折叠边栏，支持浅色 / 深色 / 跟随系统三种主题（设置页或边栏底部切换）。

| 页面 | 功能 |
|---|---|
| **概览** | 插件数量、最近构建状态、源地址，以及快捷入口 |
| **插件管理** | 拖拽上传 `.deb`、搜索、编辑展示信息、置顶 / 隐藏、删除 |
| **描述页** | 为单个插件编辑自定义详情页 HTML，可实时预览 |
| **源设置** | 源名称、描述、作者、图标、主题色、友情链接、自定义域名 |
| **构建发布** | 查看源地址与构建状态、复制地址、手动触发构建 |
| **设置** | GitHub 连接、主题、边栏折叠、清除本地凭据 |

上传/修改后 GitHub Actions 会自动重建并部署，通常 30 秒内生效。

---

## 插件展示信息

构建时优先使用 `.deb` 自带 control 字段，`config/packages.json` 里的配置用于覆盖。
键可以是包标识符（推荐），也可以是 deb 文件名：

```json
{
  "com.example.demo": {
    "name": "Demo Tweak",
    "version": "1.0.0",
    "summary": "列表里显示的一句话描述",
    "description": "详细描述，支持多段落",
    "section": "Tweaks",
    "author": "YourName",
    "icon": "icons/demo.png",
    "depends": "mobilesubstrate",
    "screenshots": ["icons/shot1.png", "https://example.com/shot2.png"],
    "changelog": "1.0.0\n- 首个版本",
    "featured": true,
    "hidden": false
  }
}
```

| 字段 | 作用 |
|---|---|
| `name` | 覆盖 `Name` |
| `version` | 覆盖 `Version` |
| `summary` | 覆盖 `Description` 第一行 |
| `description` | 覆盖 `Description` 正文 |
| `icon` | 图标路径（相对仓库）或完整 URL |
| `screenshots` | 描述页截图列表 |
| `featured` | 主页置顶 |
| `hidden` | 不上架该包 |
| `depiction` | 自定义描述页路径，默认 `depictions/<标识符>.html` |

---

## 部署细节

**源地址**：`https://<用户名>.github.io/<仓库名>/`

生成的 APT 仓库是 flat repo：

| 文件 | 用途 |
|---|---|
| `Packages` / `Packages.gz` / `Packages.bz2` | 包索引 |
| `Release` | 源元数据 + 校验和 |
| `index.html` | 源主页（Cydia 内置浏览器可见） |
| `depictions/*.html` | 每个插件的详情页 |

**自定义域名**：在 `config/repo.json` 填 `baseUrl`（如 `https://repo.example.com`），
或在管理面板「源设置 → 自定义访问地址」里改。改了之后记得同步在仓库 Pages 设置里绑定域名。

**图标**：`icons/repo.png` 是源图标，可直接替换；也可以用 `python3 scripts/make_icon.py` 重新生成配色。

---

## 常见问题

**加了源但看不到插件**
先确认 `https://<用户名>.github.io/<仓库名>/Packages` 能直接打开且非空。如果 404，说明 Pages 还没部署成功，去 Actions 看构建日志。

**Cydia 里版本没更新**
Cydia 对 `Packages` 有缓存。下拉刷新源，或删除源重新添加。Sileo 一般刷新即可。

**Cydia 提示 Hash Sum mismatch**
说明 `Release` 与 `Packages` 不一致，通常是部署 CDN 缓存。等 1～2 分钟重试，或在源地址后加 `?t=时间戳` 强制刷新。

**上传时报 403 / 权限不足**
Token 需要 `repo` + `workflow` 权限；组织仓库可能还需要 SSO 授权。

**deb 太大传不上去**
GitHub 单文件限制 100 MB，仓库建议控制在 1 GB 内。大包建议拆分成多个小包，或改用 Release 附件托管（需要改 `Filename` 指向完整 URL）。

**私有仓库能用吗**
GitHub Pages 对私有仓库的支持取决于账户套餐，且 Pages 站点通常是公开的。插件源本身要公开才方便设备访问。

---

## 本地预览构建结果

```bash
python3 scripts/build_repo.py --base-url https://你的域名
python3 -m http.server 8080 --directory public
```

浏览器打开 `http://localhost:8080` 即可看到源主页。
