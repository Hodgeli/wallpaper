# 参与开发

感谢愿意花时间。这个项目是 Windows 专用的小工具，代码量不大，改动门槛不高。

## 环境

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-dev.txt

.venv/Scripts/python.exe -m app              # 启动界面
.venv/Scripts/python.exe -m app --random     # 静默换一张
.venv/Scripts/python.exe -m app --rollback   # 换回上一张（纯本地）
```

运行时依赖只有 `requests` / `Pillow` / `certifi`。**不接受新增运行时依赖**——
tkinter、ctypes、winreg 都是标准库，够用了。

## 目录

```
app/
├─ main.py        入口与参数解析
├─ config.py      常量、路径、配置读写（新配置键必须登记进 DEFAULT_CONFIG）
├─ api.py         wallhaven 客户端（错误分类、重试、代理）
├─ images.py      缩略图缓存与原图下载（含断点续传）
├─ service.py     业务逻辑（下载 / 设壁纸 / 随机 / 回退 / 低分清理）
├─ prefs.py       偏好学习（EWMA / IDF / Thompson Sampling / softmax）
├─ winwall.py     显示器探测、填充方式、设置壁纸（纯 ctypes）
├─ store.py       下载记录与去重
├─ ui/            Tk 界面：主窗口、搜索页、历史页、设置页、打分窗、预览
└─ tools/         图标 / 版本资源 / 右键菜单 / 测试脚本
```

## 改完先跑这些

```bash
.venv/Scripts/python.exe -m ruff check .        # lint，几秒
.venv/Scripts/python.exe app/tools/unit_test.py # 纯函数单测，不联网不开窗口
```

动了界面或整条链路（保存目录迁移 / 重新下载 / 历史分组）再加：

```bash
.venv/Scripts/python.exe app/tools/feature_test.py --no-net   # 跳过真联网的两节
```

它会把自己重开到一个临时 `APPDATA`，不会碰你真实的配置和壁纸目录。退出码 0 表示通过。

> ⚠️ `feature_test.py` 会真的把测试临时文件丢进回收站，属预期。

## 本地打包 exe

正式发布由 `.github/workflows/release.yml` 在打 tag 时自动完成，平时要本地验证产物才需要手动跑：

```bash
ROOT=$(cygpath -m "$PWD")                                  # Git Bash 下必须转一次
.venv/Scripts/python.exe app/tools/make_icon.py             # 源图 -> app/assets/icon.ico
.venv/Scripts/python.exe app/tools/make_version_file.py     # 生成 exe 版本资源
.venv/Scripts/python.exe -m PyInstaller --noconfirm --clean --onefile --noconsole \
  --name WallpaperPicker \
  --icon "$ROOT/app/assets/icon.ico" \
  --version-file "$ROOT/build/version_info.txt" \
  --add-data "$ROOT/app/assets/icon.ico;app/assets" \
  --collect-data certifi \
  --optimize 2 \
  --exclude-module PIL._avif \
  --exclude-module PIL._imagingcms \
  --exclude-module setuptools \
  --exclude-module pkg_resources \
  --exclude-module packaging \
  --exclude-module pydoc \
  --exclude-module pydoc_data \
  --exclude-module doctest \
  --exclude-module unittest \
  --exclude-module xml \
  --exclude-module xmlrpc \
  --exclude-module lib2to3 \
  --exclude-module distutils \
  --exclude-module test \
  --distpath dist --workpath build --specpath build \
  run.py

.venv/Scripts/python.exe app/tools/smoke_test.py            # 启动 exe、确认窗口出来了、日志无 ERROR
```

几个必须注意的点：

- `--icon` 和 `--add-data` 都要**绝对路径**。加了 `--specpath` 之后相对路径以 spec 目录为基准解析。
- Git Bash 里 `$PWD` 是 `/d/...` 这种 MSYS 形式，直接拼会被拼成 `\d\...`，要用 `cygpath -m` 转。
- 必须带 `--collect-data certifi`，否则程序一联网就抛 `Could not find a suitable TLS CA certificate bundle`。
- **不要用 `--collect-submodules PIL`**：它会把 PIL 全部插件和依赖都打进去（`_avif.pyd` 一个就 7.7MB，还连带拉入 setuptools/packaging），exe 从 14MB 涨到 22MB。PyInstaller 自带的 `hook-PIL.Image` 已经会收集所有 ImagePlugin，解码不受影响；上面的 exclude 列表是精简后的定稿（21.9MB → 14.1MB）。**注意不能排除 `PIL._imagingft`**：缩略图底部文字条用 `ImageFont` 画中文，缺了它中文会编码报错、缩略图全灰。
- 换图标改的是 `app/assets/icon-source.png`（源图），不是 `icon.ico`。

## 桌面右键菜单

```bash
python app/tools/install_context_menu.py --user      # 写 HKCU，免管理员
python app/tools/install_context_menu.py --uninstall # 移除
```

注册完要重启一次 `explorer.exe` 才会出现。exe 挪过位置就得重跑一次，注册表里存的是绝对路径。

> 那条菜单的 `--random` **不能**带 `--silent`：`--silent` 是"全程不打扰"，会让打分窗永不弹出。

## 提交

- 一次提交做一件事，message 写清"改了什么、为什么"（例如 `修复：设壁纸同步广播导致打分窗延迟 13 秒`）
- 不要提交 `dist/`、`build/`、`docs/`、`.workbuddy-ai/`——都在 `.gitignore` 里
- 发版只改两处：`app/config.py` 的 `APP_VERSION`、`CHANGELOG.md` 的版本段。然后打 tag：

```bash
git tag v2.4.1 && git push origin v2.4.1
```

CI 会校验 tag 与 `APP_VERSION` 一致，不一致直接失败。

## 几个容易踩的坑

- **`--onefile --noconsole` 下 stdout/stderr 全废**：新路径必须 `try/except` + 写日志，启动路径漏异常就是"双击没反应"。
- **新配置键必须登记进 `DEFAULT_CONFIG`**，否则合并配置时会被丢掉；但**改默认值对老用户无效**（老配置里已经冻结了当时的默认值）。
- **打分结果的判定只有 `service.handle_rating_result()` 一处**，界面和 `--random` 都调它。别各写一遍。
- **设壁纸只能用 `SPIF_UPDATEINIFILE`**，加上 `SPIF_SENDWININICHANGE` 会同步广播给所有窗口，本机实测卡 13 秒。
- 改了壁纸相关逻辑的验证脚本必须自己写还原逻辑，别把别人的桌面留在测试图上。
