"""程序入口。

用法：
    WallpaperPicker.exe                  启动图形界面
    WallpaperPicker.exe --random         抓一张随机壁纸并设为桌面（可挂计划任务）
    WallpaperPicker.exe --random --silent  全程不打扰：失败不弹错误框、成功不弹打分窗
    WallpaperPicker.exe --rollback       换回上一张壁纸（纯本地，不联网）
    WallpaperPicker.exe --random --download-only  只下载，不动桌面（攒图库用）
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import logging
import sys

from .config import (
    APP_NAME,
    APP_VERSION,
    LOG_DIR,
    as_int,
    ensure_dirs,
    get_config,
)
from .logsetup import setup_logging
from .store import get_store

MB_ICONERROR = 0x10
MB_TOPMOST = 0x40000


def _message_box(text: str, title: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, MB_ICONERROR | MB_TOPMOST)
    except Exception:
        pass


def run_random(silent: bool = False, keyword: str | None = None,
               download_only: bool = False) -> int:
    """--random：抓一张随机壁纸并设为桌面，不弹界面。

    `download_only=True`（命令行 `--download-only`，backlog #28）只下到保存目录、
    **不动桌面**。攒图库时用得上——顺带也不会弹打分窗（那张图用户根本没看到）。
    """
    from .api import WallpaperError
    from .service import random_wallpaper

    cfg = get_config()
    log = logging.getLogger(f"{APP_NAME}.random")
    try:
        # `keyword` 作为**参数**传下去，不去改全局配置的 `default_keyword`。
        # 以前这里是 `cfg.set("default_keyword", keyword)`，靠"这条路径上恰好
        # 没人调 `cfg.save()`"来保证临时关键词不落盘——那是个隐式契约，
        # 将来任何一处新增的配置回写都会把它永久写进配置（见 fixed-defects.md D6）。
        record = random_wallpaper(cfg, store=get_store(), keyword_override=keyword,
                                  apply=not download_only,
                                  on_stage=lambda text: log.info("%s", text))
    except WallpaperError as exc:
        log.error("随机换壁纸失败：%s", exc)
        if not silent:
            _message_box(f"{exc.message}\n\n日志：{LOG_DIR}", "随机换壁纸失败")
        return 1
    except Exception as exc:  # noqa: BLE001 - 计划任务里绝不能崩栈
        log.exception("随机换壁纸出现未预期错误")
        if not silent:
            _message_box(f"未预期的错误：{exc}\n\n日志：{LOG_DIR}", "随机换壁纸失败")
        return 1

    if record.get("_library_reuse"):
        log.info("完成（复用本地图库，未下载）：%s", record.get("path"))
    else:
        log.info("完成：%s", record.get("path"))
    _maybe_prompt_rating(record, silent=silent)
    return 0


def run_rollback(silent: bool = False) -> int:
    """--rollback：换回上一张壁纸。

    这条路**完全不联网**，所以上游宕机、代理挂掉时它照样能跑——这正是它
    值得单独做成命令行开关的原因：把它挂到快捷键上，就是"换到不喜欢的图，
    一键退回去"。成功返回 0；回退栈空了、或设壁纸失败返回 1。
    """
    from .api import WallpaperError
    from .service import rollback_wallpaper

    log = logging.getLogger(f"{APP_NAME}.rollback")
    try:
        result = rollback_wallpaper(get_config(),
                                    on_stage=lambda text: log.info("%s", text))
    except WallpaperError as exc:
        log.error("回退上一张壁纸失败：%s", exc)
        if not silent:
            _message_box(f"{exc.message}\n\n日志：{LOG_DIR}", "回退上一张壁纸失败")
        return 1
    except Exception as exc:  # noqa: BLE001 - 快捷键调起时绝不能崩栈
        log.exception("回退上一张壁纸出现未预期错误")
        if not silent:
            _message_box(f"未预期的错误：{exc}\n\n日志：{LOG_DIR}", "回退上一张壁纸失败")
        return 1

    if not result:
        log.info("没有可回退的上一张壁纸了")
        if not silent:
            _message_box("回退栈里没有可用的上一张壁纸了。\n\n"
                         "（换过壁纸之后才会有东西可退）", "没有可回退的壁纸")
        return 1

    log.info("已换回上一张：%s", result.get("path"))
    return 0


def _maybe_prompt_rating(record: dict, *, silent: bool = False) -> None:
    """`--random` 路径下弹打分窗。

    这里是**没有主窗口**的场景（计划任务 / 右键菜单），所以要自己起一个
    隐藏的 Tk 根窗口。整个过程极保守：任何一步失败都直接放弃打分，
    绝不能让"壁纸已经换好了"这件事看起来是失败的。

    `--silent` 时完全跳过——那个开关的语义就是"别打扰我"。

    弹窗里的「换回上一张」在这里**同样可用**，而且特别有用：`--random` 是"我人
    在电脑前、想换一张"的场景，抽到不喜欢的立刻退回去比在界面里操作更快。
    所以那段逻辑放在 `service.discard_wallpaper()`，界面和这里共用一份。
    """
    if silent:
        return

    logger = logging.getLogger(f"{APP_NAME}.random")
    try:
        from .config import get_config
        cfg = get_config()
        if not cfg.get("pref_enabled", True):
            return

        from .ui.rating import prompt_rating, should_prompt
        if not should_prompt(cfg):
            return

        import tkinter as tk

        from .ui.theme import apply_theme

        # 隐藏根窗口：评分窗需要有个 master，但我们不想多出一个空白主窗。
        root = tk.Tk()
        root.withdraw()
        try:
            apply_theme(root, cfg.get("theme"))
        except Exception:      # noqa: BLE001 - 主题套不上也要能弹
            pass

        def _submitted(result: dict) -> None:
            try:
                # 记分 + 要不要撤图，和界面共用 `service.handle_rating_result()`。
                # 这条路没有状态栏，收据只能写日志。
                from .service import handle_rating_result
                res = handle_rating_result(record, result, cfg)
                kw_info = res.get("keywords")
                if kw_info and kw_info.get("changed"):
                    logger.info("默认关键词已自动更新：新增 %s / 淘汰 %s",
                                kw_info.get("added"), kw_info.get("dropped"))
                outcome = res.get("outcome") or {}
                if res["reason"] == "reverted":
                    if outcome.get("rolled_back"):
                        logger.info("已换回上一张：%s（丢弃 %s）",
                                    outcome.get("filename"),
                                    outcome.get("recycled_name") or "（未删文件）")
                    else:
                        logger.warning("请求换回上一张，但回退栈里没有可用的壁纸，未做改动")
                elif res["reason"] == "low_score":
                    if outcome.get("rolled_back"):
                        logger.info("已记录 %g 分：换回上一张 %s（丢弃 %s）",
                                    res["score"], outcome.get("filename"),
                                    outcome.get("recycled_name") or "（未删文件）")
                    else:
                        logger.warning("已记录 %g 分，但没有可回退的上一张，文件保留",
                                       res["score"])
            except Exception as exc:      # noqa: BLE001
                logger.error("记录评分失败：%s", exc)
            finally:
                try:
                    root.quit()
                except Exception:      # noqa: BLE001
                    pass

        dlg = prompt_rating(root, record, cfg, on_submit=_submitted,
                            on_close=root.quit)
        if dlg is None:
            # `prompt_rating` 返回 None = "这次不适合弹"（它内部已经判过一次
            # `should_prompt`，还可能因为建窗失败而返回 None）。
            # **这里必须留一条日志**：整条路上这是唯一一条"静默 return"，
            # 一旦没日志，排查的人只能看到"完成：<path>"之后什么都没有，
            # 完全不知道弹窗是被权限、主题还是别的什么拦掉的。2026-09-23 实踩。
            logger.info("这次不弹打分窗（prompt_rating 返回 None）")
            root.destroy()
            return

        # 硬超时兜底：只在 on_close 万一没触发时用。留 30 秒余量——
        # 打分窗自己有 `pref_ask_timeout` 的倒计时，正常情况下它先结束。
        # 这个兜底存在的意义是：绝不让 --random 进程在计划任务里永久挂住。
        guard = as_int(cfg.get("pref_ask_timeout"), 60) + 30
        root.after(max(30, guard) * 1000, root.quit)
        root.mainloop()
        try:
            root.destroy()
        except Exception:      # noqa: BLE001
            pass
        logger.info("打分流程结束")
    except Exception as exc:      # noqa: BLE001 - 打分失败不影响换壁纸
        logger.error("打分弹窗失败（不影响壁纸）：%s", exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="从 wallhaven 搜索、下载并设置 Windows 桌面壁纸。",
    )
    # --random 和 --rollback 是互斥的：同时给两个的话，先跑哪个都是错的，
    # 所以让 argparse 直接报错，而不是静默挑一个执行。
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--random", action="store_true",
                        help="不打开主界面，直接抓一张随机壁纸并设为桌面"
                             "（适合计划任务；换完会弹打分窗，除非同时给 --silent）")
    action.add_argument("--rollback", action="store_true",
                        help="不打开界面，换回上一张壁纸（纯本地，不联网）")
    parser.add_argument("--download-only", action="store_true",
                        help="配合 --random 使用：只下载到保存目录，不设为桌面壁纸"
                             "（攒图库用；也不会弹打分窗）")
    parser.add_argument("--keyword", default=None,
                        help="配合 --random 使用，临时指定搜索关键词")
    parser.add_argument("--silent", action="store_true",
                        help="配合 --random / --rollback 使用：全程不打扰"
                             "（失败不弹错误框，成功也不弹打分窗）。"
                             "适合计划任务等无人值守场景")
    parser.add_argument("--debug", action="store_true", help="输出调试日志")
    parser.add_argument("--version", action="version",
                        version=f"{APP_NAME} {APP_VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # argparse 把"为什么不行"写到了 stderr，而 `--noconsole` 下 stderr 是空的。
    # 所以先把它截下来，连同我们自己的提示一起写进日志。
    # 不这么做的话，`--random --rollback`（互斥）会只留下"无法识别的参数"，
    # 把人误导到"是不是命令行末尾多了个换行"上去——那个坑真发生过。
    usage_text = io.StringIO()
    try:
        with contextlib.redirect_stderr(usage_text):
            args = build_parser().parse_args(raw)
    except SystemExit as exc:
        # argparse 报错时只往 stderr 打一行用法。打包成 --noconsole 的 exe 之后
        # stderr 是空的，用户什么都看不到——右键菜单里点一下完全没反应、
        # 日志里也一个字没有，根本无从查起。真发生过：注册表里的命令行末尾
        # 粘进了一个换行，`--silent\n` 被当成未知参数。
        # 所以这里往日志里留一条，并且用 %r 打出原样参数（能看出空白字符）。
        if exc.code not in (0, None):   # -h / --version 是 0，不用记
            lines = [ln for ln in usage_text.getvalue().strip().splitlines() if ln.strip()]
            reason = lines[-1] if lines else "（argparse 没给出原因）"
            setup_logging(level=logging.INFO, to_stderr=False).error(
                "命令行参数无法接受：%r。argparse 给出的原因：%s。"
                "参数是按原样传入的，注册表 / 快捷方式 / 计划任务里的尾随空格或换行"
                "同样会导致失败。",
                raw, reason,
            )
        raise

    # 无界面的两个模式都不挂 stderr handler：打包成 --noconsole 之后
    # `sys.stderr` 是 None，往里挂 StreamHandler 只会白搭（这个项目踩过）。
    setup_logging(
        level=logging.DEBUG if args.debug else logging.INFO,
        to_stderr=not (args.random or args.rollback),
    )
    ensure_dirs()
    # 无界面模式也要先开 DPI 感知：否则 list_monitors() 拿到的是系统缩放后的
    # 虚拟化分辨率，「自动比例 / 自适应分辨率」会按错的值算。
    try:
        from .winwall import enable_dpi_awareness
        enable_dpi_awareness()
    except Exception:      # noqa: BLE001 - 非 Windows / API 缺失不该挡住启动
        pass

    if args.random:
        return run_random(silent=args.silent, keyword=args.keyword,
                          download_only=args.download_only)

    if args.rollback:
        return run_rollback(silent=args.silent)

    # 延迟导入：--random 模式不需要加载 tkinter / Pillow
    from .ui.app import run_gui

    return run_gui(get_config())


if __name__ == "__main__":
    sys.exit(main())
