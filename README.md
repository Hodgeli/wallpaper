# WallpaperPicker

从 [wallhaven.cc](https://wallhaven.cc) 搜索、预览、下载壁纸并设为 Windows 桌面背景的桌面工具。
使用 wallhaven 官方 JSON API，提供图形界面、下载历史、命令行模式与偏好学习。
仅支持 Windows 10 / 11（x64）。

## 功能概览

- **搜索与预览**：关键词、分类、分辨率（至少 / 精确，含官网全部预置与自定义）、比例（官网全部分组，含竖屏与竖屏快捷开关）、排序；缩略图网格与大图预览；右键快捷评分（♥ 喜欢 / ★ 特别喜欢 / ✓ 不喜欢）
- **下载与历史**：记录每次下载，支持筛选、排序、分组、重新下载、移入回收站；断点续传
- **壁纸与回退**：填充 / 适应 / 拉伸 / 居中 / 平铺五种方式；回退栈最多 20 张，纯本地换回上一张
- **偏好学习**：打分窗（含 ★ 直接打 10 分），学习主题、风格、配色、分类与关键词；10 分壁纸的标签在搜索时加权；支持在历史页重新打分
- **命令行**：`--random` 随机换一张、`--rollback` 换回上一张、`--download-only` 仅下载、`--silent` 静默、`--keyword` 临时指定关键词、`--version` 查看版本

## 使用

到 [Releases](https://github.com/Hodgeli/wallpaper/releases/latest) 下载 `WallpaperPicker.exe`（单文件免安装），双击运行。

```bat
WallpaperPicker.exe              启动界面
WallpaperPicker.exe --random     随机换一张壁纸
WallpaperPicker.exe --rollback   换回上一张壁纸（纯本地，不联网）
```

- **搜索页**：设置条件后搜索，双击缩略图下载并设为壁纸，或右键快捷评分 / 仅下载
- **历史页**：查看和管理已下载的壁纸，可重新设为壁纸、重新打分、重新下载或移入回收站
- **设置页**：保存目录、主题、wallhaven API Key、偏好学习参数等

配置、日志、下载记录与偏好数据保存在 `%APPDATA%\auto_wallpaper\`；壁纸默认保存到
`%USERPROFILE%\Pictures\Wallpapers`。API Key 以明文保存在 `config.json` 中，请勿公开分享
配置文件或包含个人路径、关键词的日志。

## 开发

需要 Python 3.12 和 [uv](https://docs.astral.sh/uv/)：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-dev.txt
.venv/Scripts/python.exe -m app        # 启动界面
```

运行时依赖只有 `requests` / `Pillow` / `certifi`。测试、打包 exe 与右键菜单注册见
[`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 免责声明

- 本项目是**非官方的第三方工具**，与 wallhaven.cc 及其运营方没有任何隶属、赞助或合作关系。
- 本项目**不提供、不托管、不缓存任何壁纸图片**；图片著作权属于各自作者，下载后的使用责任由使用者自行承担。
- 程序按**“原样”**提供，不附带任何担保；作者不对数据丢失、文件被覆盖、账号受限等后果负责。
- 使用前请阅读完整 [`DISCLAIMER.md`](DISCLAIMER.md)。

## 开源许可

本项目以 **MIT 许可证**发布，见 [`LICENSE`](LICENSE)。

第三方组件适用各自的许可证，清单与分发义务见 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。
