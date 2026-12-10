# 安全策略

## 支持范围

只对**最新 Release**（以及 master 上的当前代码）接受安全修复。旧版本请先升级。

## 报告漏洞

**请不要开公开 issue。** 用 GitHub 的私密报告入口：

<https://github.com/Hodgeli/wallpaper/security/advisories/new>

请尽量带上：受影响的版本、复现步骤、影响范围（能读到什么 / 能执行什么）。
一般 7 天内回复。

## 这个程序会碰到什么

心里有数才好判断风险边界：

- 它**只访问 wallhaven.cc 的 API 和图片服务器**，不向任何第三方上报数据，没有遥测。
- 配置（含 API Key）以**明文**存在 `%APPDATA%\auto_wallpaper\config.json`，没有加密，
  也没走 Windows 凭据管理器。任何能读这个文件的进程都能看到 Key。
- 下载的文件只写进你自己设的「保存目录」；删除走**回收站**，不直接抹盘。
- 右键菜单注册脚本会写注册表 `HKEY_CURRENT_USER\Software\Classes\DesktopBackground\shell`
  （加 `--user` 时）或 `HKEY_CLASSES_ROOT`（管理员运行时）。

## API Key 泄露了怎么办

到 wallhaven.cc → My Account → Settings → API Key 重新生成一个，旧 Key 会立即失效。
然后检查这个 Key 有没有被贴进过 issue、提交或公开仓库。

## 不属于安全问题的

- **wallhaven 服务本身的问题**（接口变更、限流、站点故障）请提普通 issue。
- **图片内容的版权问题**见 [`DISCLAIMER.md`](DISCLAIMER.md)。
- **exe 没有代码签名**、首次运行被 SmartScreen 拦，是已知情况，不是漏洞。
