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
│   ├── repo.json          # 源名称、描述、作者、图标、主题色、分类配置
│   └── packages.json      # 每个插件的展示信息覆盖（可选）
├── debs/                  # 你的 .deb 文件
│   ├── tweaks/            # └─ 子目录即分类，目录名会写进 Packages 的 Section
│   └── themes/
├── icons/                 # 源图标与插件图标
├── depictions/            # 自定义描述页（可选，留空则自动生成）
├── templates/index.html   # 源主页模板
├── scripts/
│   ├── build_repo.py      # 构建脚本：解析 deb → Packages / Release / 主页
│   ├── manager_server.py  # 本地面板服务：打开 manager.html 并自动填入本机 Token
│   └── make_icon.py       # 生成默认源图标（可选）
├── manager.html           # 本地管理面板（不会部署到 Pages）
├── start_manager.command  # macOS 双击启动面板（内部调 scripts/manager_server.py）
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

**想省掉手填 Token：**

```bash
python3 scripts/manager_server.py       # macOS 也可以直接双击根目录的 start_manager.command
```

它会在 `127.0.0.1:8787` 起一个只监听本机的小服务，把面板页面提供出来，并尝试从
`GITHUB_TOKEN` / `gh auth token` / git 凭据（系统钥匙串）/ `~/.config/gh/hosts.yml`
依次取到本机已登录的 Token 自动填入。Token 只在内存里，不落盘、不外传。

也可以手动拼地址：`manager.html#token=ghp_xxx&slug=owner/repo`，页面读完后会立刻把 hash 从地址栏抹掉。

---

## 多人协作：让别人也能提交插件

分类、移动、上传全部走 GitHub API，所以**协作者不需要你的 Token**，他自己有账号就行。

### 你（仓库所有者）要做的

1. 仓库 **Settings → Collaborators → Add people**，输入对方 GitHub 用户名，权限选 **Write**
   （面板设置页的「邀请协作者」按钮直接跳到这个页面）
2. 对方收到邮件 / 通知后**必须点接受邀请**，否则他的 Token 依然只有只读权限
3. 把 `manager.html`（或整个仓库）发给他，让他用自己的账号打开

### 对方要做的

1. 打开 `https://github.com/settings/tokens/new?scopes=repo,workflow`（面板「申请 Token」按钮就是这个链接），
   生成一个 classic token，勾 `repo` + `workflow`
2. 双击根目录的 `start_manager.command`（或 `python3 scripts/manager_server.py`）打开面板，
   Token 会被自动填入；也可以手动填
3. 面板右上角会显示 `owner/repo · 读写` —— 显示 **只读** 说明邀请还没被接受，或权限给的是 Read

### 面板为此做的适配

| 能力 | 说明 |
|---|---|
| 默认仓库 | `manager.html` 里的 `DEFAULT_SLUG` 常量，打开就填好，协作者不用记 `owner/repo` |
| 权限识别 | 连接后读仓库的 `permissions.push`，右上角与设置页都标「读写 / 只读」，只读时上传、删除、提交、改设置都会被提前拦住并提示去接受邀请 |
| 自动读 Token | 本机小服务 + `#token=` 两种方式，见上一节 |
| 并发提交 | 提交前先比对 `refs/heads/<branch>` 的 head，发现别人推过就先同步远端状态再提交；万一在你按下的瞬间对方也提交了，会撞上 `422 not a fast forward`，面板自动重读 head 再提交一次，并把对方已经搬走/删掉的条目跳过（状态行会写「跳过 N 项（远端已变化：xxx.deb）」） |

> **不会覆盖别人的提交**：面板所有写操作都走 `force: false`，GitHub 只接受 fast-forward，
> 任何「基于旧快照的覆盖」都会被 422 直接拒绝；同时提交用 `base_tree + 增量 ops`，
> 只描述「我这几个文件怎么变」，不会把别人的文件删掉。

> 注意：GitHub 的 Contents API 有约 60 秒缓存，对方刚提交完你可能还看到旧列表，等一会儿或重连即可。

---

## 管理面板能做什么

界面是 macOS 系统设置风格：左侧可折叠边栏，支持浅色 / 深色 / 跟随系统三种主题（设置页或边栏底部切换）。

| 页面 | 功能 |
|---|---|
| **概览** | 插件数量、最近构建状态、源地址，以及快捷入口 |
| **插件管理** | 拖拽上传 `.deb`（带进度条与速度显示，默认进「未分类」）、按越狱环境筛选、搜索、编辑展示信息、移动分类、置顶 / 隐藏、删除 |
| **分类管理** | Finder 风格：图标 / 列表视图、双击进出文件夹、拖拽归类、批量移动、新建 / 重命名 / 删除 |
| **描述页** | 为单个插件编辑自定义详情页 HTML，可实时预览 |
| **源设置** | 源名称、描述、作者、图标、主题色、友情链接、自定义域名（一键绑定 Pages + DNS 检查） |
| **构建发布** | 查看源地址与构建状态、复制地址、手动触发构建 |
| **设置** | GitHub 连接、主题、边栏折叠、清除本地凭据 |

上传/修改后 GitHub Actions 会自动重建并部署，通常 30 秒内生效。

---

## 系统版本兼容提示

描述页顶部会有一条提示条，自动把**包的 iOS 要求**和**当前设备系统**比一次：

```
😀 系统版本：iOS 15.5 · 兼容该软件包
越狱类型：Rootless · 与本包一致
```

- 要求来自 `Depends` 里的 `firmware (>= 15.0)` 这类约束，支持 `>=` `<=` `<<` `>>`，也能表达区间（如 ControlCenter18 的 `>= 16.0, << 18.0`）
- 当前系统版本在描述页里用 JS 读 UA 得到，不联网、不收集任何信息
- 不满足时整条变红：`⚠️ 系统版本：iOS 14.8 · 需要 iOS ≥ 15.0，不兼容`
- 作者没写 `firmware` 的包会显示灰色提醒「作者没声明支持的 iOS 版本」
- 越狱类型浏览器读不到，所以给三个小按钮让用户点一次（`Rootless` / `Rootful` / `RootHide`），选择存在 localStorage，之后每页复用；与本包不一致时变橙并提示「可能装不上或装了没效果」

同样的版本要求也会显示在主页每个插件卡片的元信息行末尾（如 `系统美化 · iphoneos-arm64 · 396.4 KB · iOS ≥ 15.0`）。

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

## 分类（目录）管理

**子目录就是分类**，不需要额外配置：把 deb 放进 `debs/tweaks/`，它就会出现在 Cydia 的 `Tweaks` 分类下。

```
debs/
├── uncategorized/            → 上传的默认落点，Section = 未分类
│   └── com.example.x.deb     → Section = 未分类
├── tweaks/
│   └── com.example.a.deb     → Section = Tweaks
├── themes/
│   └── com.example.b.deb     → Section = Themes
└── com.example.loose.deb     → 没进分类文件夹，同样算「未分类」
```

`Section` 的取值优先级：**`packages.json` 的 `section` 覆盖 > 所在目录 > 根目录（未分类）**。

**deb 自带的 `Section` 不再参与判定**。很多包喜欢在 control 里写「杂七杂八」「插件」之类的分类，
如果沿用它，源里就会凭空多出一堆你没法管理的分类。现在分类完全由目录决定，
根目录下的包一律显示为「未分类」，想分类就把它拖进对应文件夹。

### 自定义分类名称

目录名只能用小写英文（Cydia 下载路径对中文/空格不友好），显示名单独配在 `config/repo.json`：

```json
{
  "categories": [
    { "slug": "tweaks", "name": "功能插件", "order": 1 },
    { "slug": "themes", "name": "主题美化", "order": 2 }
  ]
}
```

| 字段 | 作用 |
|---|---|
| `slug` | 对应 `debs/` 下的目录名，只用小写字母、数字、`-`、`_` |
| `name` | Cydia 里显示的 Section 名称，可以用中文 |
| `order` | 显示顺序，数字小的靠前；没配置的分类排在后面按名称排 |

没写进 `categories` 的目录也会被自动识别，显示名由目录名推导（`my-tweaks` → `My Tweaks`）。

### 在面板里管理（Finder 风格）

打开管理面板 → **分类管理**，它长得跟 macOS Finder 一样：

- **图标 / 列表** 两种视图，点工具条右侧切换
- **双击文件夹**进入，左上角 `‹` 或面包屑返回
- **拖拽归类**：把插件图标拖到文件夹上就完成移动；在文件夹里拖到空白处则移回 `debs/` 根目录
- **单击选中**，`⌘`/`Ctrl` 点击多选；底部状态栏会出现「移动到…」下拉，可批量搬迁
- 选中文件夹后可 **重命名 / 删除**（只能删空文件夹）
- **新建文件夹** 会依次问你显示名（可中文）和目录名（英文小写）
- **插件管理**页顶部可以选「上传到」哪个分类，默认是 **未分类**

> 上传默认落到 `debs/uncategorized/`，所以在 Cydia 里统一显示为「未分类」，
> 不会再被 deb control 里自带的 `Section` 自动分走。传完到分类页拖进目标文件夹即可。

`未分类` 是上传的默认落点，面板里不允许删除它。

主页会自动生成分类筛选条：分类数量大于 1 时才显示，点一下只显示该分类的插件，和搜索框可以叠加使用。

> 分类改名后记得重新触发一次构建，`Packages` 里的 `Section` 才会更新。

---

## 越狱环境识别（rootful / rootless / roothide）

构建时会读每个 deb 的 `data.tar` 布局，判断它面向哪种越狱环境：

| 环境 | 文件落盘位置 | 识别依据 |
|---|---|---|
| Rootful | 系统根目录 `/Library`、`/usr`、`/Applications` | 根级目录 + `Architecture: iphoneos-arm` |
| Rootless | `/var/jb/...` | 路径以 `var/jb/` 开头 |
| RootHide | 随机 jbroot（`/var/containers/Bundle/Application/.jbroot-xxx/`） | 包里出现 `.jbroot` 标记；或根级路径 + `arm64/arm64e` |
| 未识别 | 纯元包，没有数据文件 | 没有路径可依据 |

判定优先级：**`packages.json` 的 `jailbreak` 覆盖 > `data.tar` 路径 > 架构推断 > 未识别**。

> roothide 为什么要看架构：roothide 把安装脚本的运行根设成 jbroot，所以**包里的路径和 rootful 长得一模一样**，只能靠 `.jbroot` 标记（二进制用 `@loader_path/.jbroot/...` 链接库）和 `iphoneos-arm64(e)` 架构区分。

识别结果会体现在：

- `Packages` 的 `Jailbreak: rootless`（非标准字段，apt / Cydia 会忽略，方便其他工具读取）
- `repo-data.json` 每个包的 `jailbreak` 与 `jailbreakBy`（判定依据）
- 源主页插件名后的彩色徽标，以及「全部环境 / Rootful / Rootless / RootHide」筛选条（多于一种环境时才出现，可与分类、搜索叠加）
- 描述页的「环境」一行

### 手动指定

自动识别不适用时（纯元包，或想强制标注），写进 `config/packages.json`：

```json
{
  "com.example.tweak": { "jailbreak": "rootless" }
}
```

或在面板里编辑插件 → **越狱环境** 下拉框选好保存（写入同一个字段）。留在「自动识别」就是交给构建脚本判断。

> 面板端只有在 `control.tar` 和 `data.tar` 都是 gzip 时才能本地识别；xz 压缩的包会先显示「未识别」，构建完成后点「同步线上」就会显示真实结果。

---

## 32 位 / 64 位识别

`Architecture` 字段只代表越狱环境（`iphoneos-arm` = 传统 rootful，`iphoneos-arm64` = rootless），**跟 32/64 位没有必然关系**——很多 64 位 rootful 包写的也是 `iphoneos-arm`。所以判断位数只能看 deb 里真实的可执行文件：

1. 打开 `data.tar`，跳过图片、plist、字体等资源，只读 Mach-O 文件头（`0xfeedface` / `0xfeedfacf` / `0xcafebabe` 通用二进制）；
2. 取**体积最大的那个可执行文件**作为主体，主体是 `arm64/arm64e` 就是 64 位，只有 `armv6/armv7/armv7s` 就是纯 32 位；
3. 主体本身就是 32+64 通用二进制 → 通用；主体是单架构、但包里还有一个 ≥ 主体一半体积的另一种位数组件 → 也算通用；
4. 包里没有可执行文件（主题、字体、汉化补丁）→ 未识别，不回退误判。

> 为什么不把所有切片取并集：`CoolBooter` 这种 32 位包里塞了个 200KB 的 `xpwntool-arm`（带 arm64 切片），取并集会被判成「通用」，按最大文件判就是正确的 32 位。

识别结果会出现在：

- `repo-data.json` 每个包的 `bits`（`32` / `64` / `universal` / `unknown`）和 `archText`
- 源主页插件名后的位数徽标，以及「全部位数 / 64 位 / 通用 32+64 / 纯 32 位」筛选条
- 描述页「架构」一行（`iphoneos-arm64 · 64 位 · arm64 · arm64e`）
- 管理面板每行的徽标 + 「全部位数」筛选下拉

### 32 位包怎么处理：`bits32`

`config/repo.json` 里的 `bits32` 有三个值，面板 **设置 → 高级 → 纯 32 位插件** 对应同一个字段：

| 值 | 行为 | 老设备（iOS ≤ 10） | 新设备（iOS 11+，全 arm64） |
|---|---|---|---|
| `cap`（默认） | 进索引，补一条 `firmware (<< 11.0)` | 正常显示、可安装 | 判为不兼容，装不上 |
| `hide` | 从 `Packages` 系列里剔除 | 看不到 | 看不到 |
| `show` | 原样进索引 | 正常 | 能看到，装了会闪退 |

`cap` 是推荐值，也是 Chariz 这类大源的实际做法：不拆索引、不开子源，让每个包自己声明系统上界，客户端按依赖判断兼容性。32 位设备的系统天花板是 iOS 10.3.3，所以 `<< 11.0` 正好把它们全包住，同时把 11 以上的 arm64 设备挡在外面。

构建时会给纯 32 位包的 `Depends` 追加一段，例如：

```
Depends: firmware (>= 5.1), mobilesubstrate, preferenceloader, applist, firmware (<< 11.0)
```

作者自己已经写了更严上界的包（如 Classic YouTube 的 `firmware (<= 7.0)`）不会被重复追加。

上界版本号可以改 `bits32Max`（默认 `"11.0"`），一般不需要动。

> 为什么不用「分架构索引」：APT 的 `Architecture` 只有 `iphoneos-arm` / `iphoneos-arm64` 两级，前者同时装着 64 位 rootful 包和 32 位老包，没法按位数拆；`dists/` 布局虽然能按架构分文件，但 iOS 6 的老 Cydia 兼容性很差。所以位数只能靠依赖约束，这也是蚂蚁源、Chariz 都在用的路子。

三种状态都**不会删除 deb**：文件始终留在 `debs/` 里，网页列表照样列出来（32 位包标「仅 iOS < 11.0 可装」或「不在源索引」），可以直接点进去下载；管理面板里也能正常编辑、移动分类。

### 多人协作：新旧面板混用会不会打架

`manager.html` 是本地文件（不在 `public/` 里，Pages 站点上没有它），所以协作者手上的版本可能比你旧。混用时**数据不会被改坏**：

- 保存设置走的是 `Object.assign({}, state.repo, {…})`，老面板不认识的 `bits32` / `bits32Max` 会被原样保留；
- 构建只认 `bits32`，老面板写回来的 `hide32` 一律忽略，所以别人无法静默把你的「加系统上界」改成「隐藏」；
- 提交都带文件 SHA，撞车会被拒（422）而不是覆盖；
- 上传、移动、删除、编辑插件走 Git Data API，与这次改动无关，老面板照常用。

唯一会让人困惑的是：**老面板上「隐藏 32 位」复选框会假生效**——勾不勾构建都按 `bits32` 走。为此加了两处兜底：

1. 老面板保存设置时会写入 `hide32`，构建检测到 `bits32` 与 `hide32` 并存会在日志里打警告；
2. 新版面板保存设置时会主动 `delete hide32`，谁先在新面板点一次保存，残留就被清掉。

让协作者 `git pull` 更新 `manager.html` 即可；只想改包不动设置的话，旧面板也能继续用。

### 面板自动更新

面板打开时会自己去仓库里读 `manager.html`，和本地这份的版本号比对，发现有新版就在顶部弹一条提示，点「立即更新」直接换掉本地文件并刷新。

**版本号从哪来**：`manager.html` 顶部的 `window.PANEL_VERSION`，格式 `YYYY.MM.DD.N`。**改这个文件就要把它 +1**，否则别人不会收到更新提醒（改动本身不会有任何问题，只是没人被通知）。

**怎么判断**：走 GitHub API 读仓库里的 `manager.html`（不是读站点地址——GitHub Pages 不返回 CORS 头，跨源 `fetch` 会被浏览器直接拦掉）。这种方式在 `file://` 下也能用，还顺带绕开 CDN 缓存。

**检查时机**：启动 2.5 秒后静默查一次，6 小时内不重复；设置 → 高级 → 「面板版本」右边可以手动「检查更新」。点过提示条上的 `×` 会记住这个版本，同一个版本不再打扰。

**一键更新做了三件事**：

1. 调本地服务的 `/api/panel/update`，先把现有文件备份成 `manager.html.bak`；
2. 写临时文件再 `os.replace` 原子替换，写一半断掉也不会留下半个 HTML；
3. 成功后自动 `location.reload()`。

本地服务只接受 `Origin` 为 `127.0.0.1` / `localhost` 的写入请求，其他来源一律 403，避免任意网页把面板替换掉。

**没有本地服务时**（直接双击 `manager.html` 用 `file://` 打开）：改不了文件，会退化成下载一份新的 `manager.html`，用它覆盖仓库里那份即可。

**给别人一份最新的**：构建时会把面板一起发布到站点根目录，直接访问 `https://<你的域名>/manager.html` 就能下载最新版，不用 `git pull`。

> 旧面板没有这个功能，所以第一次升级还是得手动 `git pull` 一次（或从上面那个地址下载覆盖）。装上新版之后就会自己提醒了。

自动识别不准（比如主体判断错）可以手动指定，写 `config/packages.json`：

```json
{
  "com.example.tweak": { "bits": "32" }
}
```

或在面板编辑插件 → **32 / 64 位** 下拉框选择，保存后写入同一字段。留在「自动识别」就交给构建脚本。

---

## 部署细节

**源地址**：`https://<用户名>.github.io/<仓库名>/`，绑定自定义域名后以域名为准。

构建时地址按这个优先级决定：`--base-url` 参数 → `customDomain` → `baseUrl` → 从 `GITHUB_REPOSITORY` 自动推断。所以换仓库名不用改配置。

生成的 APT 仓库是 flat repo：

| 文件 | 用途 |
|---|---|
| `Packages` / `Packages.gz` / `Packages.bz2` | 包索引 |
| `Release` | 源元数据 + 校验和 |
| `index.html` | 源主页（Cydia 内置浏览器可见） |
| `depictions/*.html` | 每个插件的详情页 |

### 自定义域名

把源挂到自己的域名下，比如 `repo.example.com`。

**面板里操作（推荐）**

1. 打开 **源设置 → 自定义域名**，填 `repo.example.com`。只填域名，不要带 `https://` 和路径，带了也会被自动清洗。中文域名会自动转成 Punycode（`域名.com` → `xn--eqrt2g.com`），因为 GitHub 只认这种形式
2. 点 **「保存并绑定到 Pages」**：一次完成两件事——写入 `config/repo.json` 的 `customDomain`，并调用 GitHub Pages API 绑定域名
3. 到域名商后台加 DNS 记录：

   | 场景 | 记录类型 | 值 |
   |---|---|---|
   | 子域名 `repo.example.com` | `CNAME` | `<用户名>.github.io` |
   | 根域名 `example.com` | `A` | `185.199.108.153`<br>`185.199.109.153`<br>`185.199.110.153`<br>`185.199.111.153` |

   CNAME 的值**只填 `<用户名>.github.io`，不要带仓库名**，带了会 404。
4. 点 **「检查 DNS」** 确认记录已经生效（浏览器里查不到时，用 `dig repo.example.com CNAME +short`）
5. 重新触发一次构建，让 `Packages`、主页按钮、depiction 里的地址全部切到新域名

**为什么是调 API，而不是生成 CNAME 文件**

因为本项目用 GitHub Actions 部署。官方文档明确说明：从自定义 Actions 工作流发布时，**任何 CNAME 文件都会被忽略**，域名必须配置在仓库的 Pages 设置里。所以面板那个按钮走的是 `PUT /repos/{owner}/{repo}/pages` 接口。

构建脚本依然会在 `public/` 下生成一份 `CNAME`（内容就是域名），它只在你以后改回「从分支部署」时才有用，不影响 Actions 部署。

**HTTPS**

DNS 生效后 GitHub 会自动申请证书，最长约 1 小时。等绑定状态里的「证书签发中」变成「证书已签发」，再去 Pages 设置勾选 **Enforce HTTPS**，提前勾会失败。

**手动方式**

```bash
curl -X PUT \
  -H "Authorization: Bearer <token>" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/<owner>/<repo>/pages \
  -d '{"cname":"repo.example.com"}'
```

解绑传 `{"cname":null}`。也可以直接在 `config/repo.json` 里写 `"customDomain": "repo.example.com"`——构建时源地址会自动变成 `https://repo.example.com`，但**域名绑定仍然要在 Pages 设置里做**，否则访问还是走 `.github.io`。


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

**绑定了自定义域名，访问还是 404**
按这个顺序查：① DNS 有没有生效（面板点「检查 DNS」，或 `dig 域名 CNAME +short`，应该返回 `<用户名>.github.io`）；② CNAME 记录里是不是误带了仓库名（带了会 404，去掉）；③ Pages 设置里 Custom domain 是不是同一个域名。DNS 刚改完通常要等几分钟到几小时。

**面板绑定域名报 422 / already in use**
这个域名已经被别的仓库或别的 GitHub 账号占用了。GitHub Pages 的自定义域名全局唯一。要么先去旧仓库解绑，要么换个子域名。另外根域名不能同时又被别的站点用。

**域名绑好了但 Packages 里的链接还是 .github.io**
域名绑定不会自动重写已部署的文件。面板点「立即触发构建」跑一次，构建脚本会按 `customDomain` 重新生成全部链接。

**开启 Enforce HTTPS 失败**
证书还没签发完。刚绑定的域名 GitHub 要申请 Let's Encrypt 证书，最长 1 小时。等绑定状态显示「证书已签发」再勾选。用了 CAA 记录的话，必须有一条值为 `letsencrypt.org`。

**分类不生效 / 插件跑到别的分类里**
按优先级排查：① `config/packages.json` 里这个包有没有写 `section`，它会盖掉目录分类；② deb 是不是还放在 `debs/` 根目录（根目录一律算「未分类」，不进你自己建的分类）；③ 改完目录后有没有重新触发构建。用 `python3 scripts/build_repo.py` 本地跑一次，控制台会按分类列出每个目录下有几个包。

**目录名能不能用中文**
不建议。目录名会进入 `Filename`，Cydia 下载时对非 ASCII 路径处理不稳定。中文只放在 `categories` 的 `name`（显示名）里，目录保持英文小写。

---

## 本地预览构建结果

```bash
# 有自定义域名时不用传 --base-url，会读 config/repo.json 的 customDomain
python3 scripts/build_repo.py
# 想临时换个地址预览就加参数
python3 scripts/build_repo.py --base-url https://你的域名
python3 -m http.server 8080 --directory public
```

浏览器打开 `http://localhost:8080` 即可看到源主页。
