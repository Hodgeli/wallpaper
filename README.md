# WallpaperPicker

[![Release](https://img.shields.io/github/v/release/Hodgeli/wallpaper?label=release&color=2ea44f)](https://github.com/Hodgeli/wallpaper/releases/latest)
[![CI](https://github.com/Hodgeli/wallpaper/actions/workflows/ci.yml/badge.svg)](https://github.com/Hodgeli/wallpaper/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-lightgrey.svg)](#下载)

从 [wallhaven.cc](https://wallhaven.cc) 搜索、预览、下载壁纸，并设为 Windows 桌面背景。

用 wallhaven 的**官方 JSON API**（不解析网页），带完整的图形界面、下载历史管理、命令行模式，
还能一边用一边学你的口味。**仅支持 Windows 10 / 11（x64）**。

> ## ⚠️ 免责声明（请先读这一段）
>
> - **本项目是非官方的第三方工具，与 wallhaven.cc 及其运营方没有任何隶属、赞助或
>   合作关系**，"wallhaven" 仅用于指明它访问的服务。
> - **本项目不提供、不托管、不缓存任何壁纸图片**。图片的著作权属于各自的作者；
>   wallhaven 的服务条款明确写着上传者保留其内容的一切权利。本程序只负责把你
>   **自己选中**的图下载到**你自己的电脑**上。
> - **下载下来的图用于什么目的（个人当壁纸 / 再分发 / 商用）由你自行判断并承担
>   后果。** 请勿用它批量爬取图库、重新上传到别的站点或绕过速率限制。
> - 程序按 **"原样"** 提供，不附带任何担保；作者不对数据丢失、文件被覆盖、账号
>   被封禁等后果负责。
> - 完整说明见 [`DISCLAIMER.md`](DISCLAIMER.md)。
>
> 许可证：**MIT**（见 [`LICENSE`](LICENSE)）。第三方组件的许可证与分发义务见
> [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。

---

## 下载

到 [**Releases**](https://github.com/Hodgeli/wallpaper/releases/latest) 下载 `WallpaperPicker.exe`
（单文件、免安装，约 21 MB），双击即可。

```bat
WallpaperPicker.exe              启动界面
WallpaperPicker.exe --random     静默换一张随机壁纸（适合挂计划任务）
WallpaperPicker.exe --rollback   换回上一张壁纸（纯本地，不联网）
```

> **首次运行会被 SmartScreen 拦一下**：exe 没有代码签名，点「更多信息」→「仍要运行」。
> **中国大陆访问 wallhaven.cc 需要代理**：程序默认跟随系统代理，Clash 开着「系统代理」即可；
> 设置页有「测试连接」按钮可以直接验证。校验下载完整性：`sha256sum -c WallpaperPicker.exe.sha256`。

## 功能

### 搜索

- 关键词 + 分类 + 分辨率 + 比例 + 排序，五个条件一行摆开
- 分辨率默认「自适应」＝ 所有显示器中最大的宽 × 高，双屏不会漏掉大屏
- 无限滚动翻页（最多预取 2 页，避免撞限流），筛选条件下次打开还在
- **只看未下载**；**本地二次排序**（收藏 / 浏览 / 像素总数 / 文件大小，纯内存、不发请求）
- **多选 + 批量仅下载**：`Ctrl` 加选、`Shift` 连选；串行执行，跑起来后再点一次就是「停止」
- 支持 wallhaven 查询语法：`a b` 同时包含、`a -b` 排除、`@作者`、`type:png`、`like:<id>` 找相似

### 浏览与预览

- 缩略图网格随窗口宽度自适应列数，格子下标着分辨率和收藏数
- 单击选中 → 右侧预览面板显示大图，附分辨率 / 收藏 / 浏览 / 体积 / 配色
- 双击缩略图 = 下载并设为壁纸；右键有 `♥ 喜欢` / `✗ 不喜欢` / 设为壁纸 / 仅下载
- 预览先秒出缩略图再换原图（超过 25MB 自动跳过）；滚轮以鼠标为锚点缩放、拖拽平移、
  双击切「适应 ↔ 1:1」，最高 12×
- 「弹出大图」独立窗口，最大 82% 屏幕，`+` `-` `0` `1` `Esc` 全支持

### 历史与图库

- 记录每次下载：时间、关键词、分辨率、大小、文件；可按关键词 / 文件名 / 标签 / 时间范围筛选
- 列头三态排序（按真实值：分辨率比像素总数、大小比字节数），列宽可拖且记得住
- 双击一行看大图；多选可批量「重新下载」或「移到回收站」（可从回收站还原）
- 本地文件被删会标成「已丢失」，选中后「重新下载」即可找回；支持按关键词分组
- 改「保存目录」时已下载的壁纸自动搬迁并同步记录，不覆盖目标目录里的同名文件
- **断点续传**：中断的下载留在 `*.part`，下次从断点接着下，不会拼出坏文件

### 壁纸与回退

- 填充 / 适应 / 拉伸 / 居中 / 平铺五种，默认填充（等比铺满、裁掉溢出，不变形）
- 每次换壁纸时**被换掉的那张**进回退栈（上限 20 张，跨重启保留）
- 「回退上一张」纯本地：不联网、不下载，wallhaven 宕机或代理挂掉时照样能用
- 回退自己不压栈，连点不会在两张图之间来回弹；栈里的文件被删会自动跳过

### 偏好学习

出图后弹一个打分窗，点「不喜欢 / 还行 / 喜欢」就完事（`1`–`9` 给精确分，`Enter` 保存，`Esc` 跳过）。
窗口不抢焦点，60 秒不理会算「跳过」，人不在电脑前（5 分钟无键鼠输入）就不弹。

学五个维度：

| 维度 | 例子 | 来源 |
| --- | --- | --- |
| 主题 | `forest`、`city` | 详情接口 tags |
| 风格 | `minimalism`、`cyberpunk` | 详情接口 tags |
| 关键词 | 你配的那串词 | 配置 |
| 配色 | 偏蓝的暗色、亮红 | 搜索接口 `colors` |
| 分类 | 通用 / 动漫 / 人物 | 搜索接口 `category` |

选图分两层：**粗层**用 Thompson Sampling 决定「搜什么词」，**细层**用 softmax 加权决定
「这批里挑哪张」。三道防「越学越窄」的护栏：地板概率、冷启动（前 15 次完全均匀随机，
40 次后完全生效）、90 天半衰期衰减。

另有一条**反差探索**通道（默认 12%）：拿你评分高的主题 × 评分低或没试过的风格拼一条查询
（如 `forest anime`），不额外发请求，带冷却、自动降频和拉黑坏组合；推的图会在打分窗写明原因。

同一张图**再次打分时，新分数覆盖旧分数**（不会两边都记）。复用图库时尤其重要：
你对它的看法变了，统计就该跟着变。

> **打 ≤2 分 = 不要了**：记分后自动换回上一张，并把这张移入回收站（回退栈空时只记分、
> 不删文件）。历史上攒下的低分图，可以在设置页填一个分数，把评分 ≤ 它的壁纸
> **从磁盘上永久删除**（不进回收站、无法恢复；打分记录保留，正在桌面上的那张会跳过）。

### 随机与自动化

- 「随机换一张」按搜索页当前条件搜；关键词框留空时从「默认关键词」里随机挑一个（不改输入框）
- 按概率**复用本地图库**（默认 20%，设置页「偏好学习 → 高级参数」可改）：命中时
  不下载新图，直接从已下载的图里挑一张你打过 7 分以上的设为桌面；同样弹打分窗，
  再打分会覆盖它之前的分数。没指定关键词时才生效，挑不到合格图就照常下载
- 默认关键词**逗号分隔就是多个**（`cyberpunk, anime, space`），每次随机取一个；
  单个词里想表达「同时包含」用空格，别用逗号
- `--random --keyword cyberpunk --silent` 可临时覆盖关键词，只对这一次运行生效
- `--random` 配 `--silent` 挂计划任务可完全静默；`--download-only` 只攒图库、不换桌面
- 桌面右键菜单「随机换一张 / 换回上一张」用 `app/tools/install_context_menu.py` 注册
  （免管理员加 `--user`）

### 界面与错误处理

- 界面主题跟随系统（也可强制浅色 / 深色），配色是全局 ttk 样式
- 错误按类型分开报：网络不可达 / 代理失败 / 超时 / 404 / 401 / 403 / 429 限流 /
  解析失败 / 磁盘写入失败，每种给一句人话说明
- 连接类错误指数退避重试 1s / 2s / 4s；429 按 `Retry-After` 等待；同类错误 30 秒内不重复弹窗
- 日志按天切分保留 7 天；上游整体不可用时快速失败，不空转重试

## 数据放在哪

| 内容 | 位置 |
| --- | --- |
| 配置 | `%APPDATA%\auto_wallpaper\config.json` |
| 日志 | `%APPDATA%\auto_wallpaper\logs\wallpaper.log`（按天切分，留 7 天） |
| 缩略图缓存 | `%APPDATA%\auto_wallpaper\thumbcache\`（默认上限 200MB，自动清理最旧的） |
| 下载记录 | `%APPDATA%\auto_wallpaper\downloaded.json` |
| 偏好学习数据 | `%APPDATA%\auto_wallpaper\ratings.json` |
| 回退栈 | `%APPDATA%\auto_wallpaper\wallpaper_history.json` |
| 壁纸 | 设置页的「保存目录」，默认 `%USERPROFILE%\Pictures\Wallpapers` |

> **API Key 是明文存在 `config.json` 里的**（没有加密、没走系统凭据管理器）。任何能读到
> 这个文件的程序都能看到它：别把它传上网、别放进同步盘，**提 issue 时也不要贴出来**。
> 泄露了就到 wallhaven 账号设置里重新生成，旧 Key 会立即失效。

## 常见问题

**搜不到东西 / 一直转圈**
wallhaven 在国内基本需要代理。程序默认「自动跟随系统代理」，只要 Clash 开着系统代理就能用。
关键词只认英文，中文会返回空列表。

**换了一张不喜欢的怎么退回去**
搜索页「回退上一张」、桌面右键「换回上一张壁纸」，或 `WallpaperPicker.exe --rollback`。
纯本地、不联网，最多能退 20 步，重开程序还在。

**报错说 wallhaven 官方服务器不可用，是我网络的问题吗**
不是。程序会区分「对方挂了」和「你这边有问题」，前者不再重试并明确告诉你是对方的问题。
想在这种时候也有图换，到设置页打开「wallhaven 连不上时，改从本地已下载的图里换一张」（默认关闭）。

**历史里显示「已丢失」**
记录里的本地文件被删了或换过盘。选中后点「重新下载」按原图直链找回；整批清理用「清理失效记录」。

**觉得偏好学习学歪了**
设置页 →「偏好学习」→ 取消勾选「启用偏好学习」，立刻不再弹窗、选图回到纯随机；
或点「重新开始学习」清空统计。两个都**不会删除已下载的壁纸**。

**它会不会越学越窄，最后只推一种图**
不会：地板概率保证任何图 / 关键词都有最低被选中概率，90 天半衰期让老偏好回到中性分，
关键词层也带探索。

## 开发

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-dev.txt
.venv/Scripts/python.exe -m app        # 启动界面
```

运行时依赖只有 `requests` / `Pillow` / `certifi`（tkinter、ctypes、winreg 都是标准库）。
打包 exe、跑测试、注册右键菜单和代码风格约定见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 许可证

以 **MIT 许可证**发布，见 [`LICENSE`](LICENSE)（Copyright (c) 2018-2026 Hodge）。
第三方组件适用各自的许可证，清单与分发义务见 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)；
打包用的 PyInstaller 主体是 GPLv2+，但带 Bootloader 例外条款，因此本项目保持 MIT 即可。

使用前请读 [`DISCLAIMER.md`](DISCLAIMER.md)。版本变更见 [`CHANGELOG.md`](CHANGELOG.md)。
