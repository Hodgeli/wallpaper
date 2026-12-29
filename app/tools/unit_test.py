"""纯逻辑单元测试：naming / config / store / api / 预览面板纯函数。

不联网、不开窗口、几秒跑完：

    .venv/Scripts/python.exe app/tools/unit_test.py

和 `feature_test.py` 的分工：那边测"整条链路串起来能不能跑"（要开窗口、要下载，
跑一遍几分钟）；这边测"纯函数在各种奇怪输入下还对不对"，改完随手就能跑。

退出码 0 表示全部通过。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

# APPDATA 必须在 import app.* 之前设好：`config.CONFIG_DIR` 是模块级算出来的，
# 一旦算成真实用户目录，后面 Config.save() / DownloadStore.save() 里的
# ensure_dirs() 就会往那里建目录。这是本文件唯一需要"隔离"的东西。
_TMP_APPDATA = Path(tempfile.mkdtemp(prefix="wp_unit_test_"))
os.environ["APPDATA"] = str(_TMP_APPDATA)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 控制台编码兜底：Windows 上 Python 的 stdout 跟着系统代码页走，中文机器是 cp936
# （打得出中文，所以本地一直没暴露），英文机器是 cp1252——打中文直接抛
# UnicodeEncodeError 把脚本带崩，CI 的 windows-latest 就是后者。
# 只把编码错误降级成替换字符，不改 encoding，本地中文显示照旧。
for _s in (sys.stdout, sys.stderr):
    if _s is not None and hasattr(_s, "reconfigure"):
        _s.reconfigure(errors="replace")

from app.api import (  # noqa: E402
    RATE_LIMIT_FALLBACK_WAIT,
    WallpaperError,
    _retry_after_seconds,
    resolve_proxies,
    system_proxy,
)
from app.config import (  # noqa: E402
    _GEOM_MAX,
    _GEOM_MIN,
    APP_DIR_NAME,
    APP_NAME,
    APP_VERSION,
    CONFIG_DIR,
    DEFAULT_CONFIG,
    Config,
    _appdata_root,
    _deep_merge,
    _roaming_appdata,
    _win_appdata,
    as_int,
)
from app.naming import (  # noqa: E402
    build_filename,
    build_subdir,
    clean_segment,
    guess_ext,
    primary_keyword,
    target_path,
)
from app.prefs import (  # noqa: E402
    NEUTRAL,
    REJECT_SCORE,
    REUSED_SCORE,
    PreferenceStore,
    PrefParams,
    Stat,
    apply_cap,
    apply_floor,
    apply_rating,
    classify_names,
    fit_score,
    get_prefs,
    idf_weight,
    reset_prefs_singleton,
    softmax_probs,
    split_tags,
    tag_bucket,
    warmup_cap,
)
from app.store import DownloadStore  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def check(label: str, got, want) -> None:
    global CHECKS
    CHECKS += 1
    ok = got == want
    print(f"  {'OK ' if ok else '!! '}{label}: {got!r}"
          + ("" if ok else f"  期望 {want!r}"))
    if not ok:
        FAILS.append(label)


def raises(fn, exc_type) -> bool:
    try:
        fn()
    except exc_type:
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  ~~ 期望 {exc_type.__name__}，实际 {type(exc).__name__}: {exc}")
        return False
    print(f"  ~~ 期望 {exc_type.__name__}，实际没抛")
    return False


# =================================================================== 1. 命名
def test_naming() -> None:
    print("=== 1. naming ===")
    # 空 / 全是垃圾 -> 兜底
    check("空串兜底", clean_segment(""), "wallpaper")
    check("全空白兜底", clean_segment("   "), "wallpaper")
    check("全是点兜底（去完首尾点就空了）", clean_segment(".."), "wallpaper")
    check("None 也兜底", clean_segment(None), "wallpaper")
    check("只有非法字符也兜底", clean_segment('*/:"<>|'), "wallpaper")

    # 清洗
    check("空格转下划线", clean_segment("digital art"), "digital_art")
    check("连续空白合并成一个下划线", clean_segment("a  \t b"), "a_b")
    check("非法字符直接删掉", clean_segment('a:b*c?d"e<f>g|h'), "abcdefgh")
    check("路径分隔符也删（防目录穿越）", clean_segment("a/../b"), "a..b")
    check("控制字符删掉", clean_segment("a\x00b\x1fc"), "abc")
    check("连续下划线合并", clean_segment("__a__b__"), "a_b")
    check("首尾的点/下划线/空格去掉", clean_segment(" ._a_. "), "a")
    check("中文原样保留", clean_segment("风景 壁纸"), "风景_壁纸")

    # 截断
    check("超长截到 max_len", clean_segment("a" * 40), "a" * 30)
    check("max_len 可指定", clean_segment("abcdef", 3), "abc")
    check("截断后落在点上的要削掉", clean_segment("a" * 29 + ".b"), "a" * 29)

    # Windows 保留设备名
    check("CON 加前缀", clean_segment("CON"), "_CON")
    check("小写 con 也认", clean_segment("con"), "_con")
    check("NUL 加前缀", clean_segment("NUL"), "_NUL")
    check("COM1 加前缀", clean_segment("COM1"), "_COM1")
    check("LPT9 加前缀", clean_segment("LPT9"), "_LPT9")
    check("COM10 不是保留名", clean_segment("COM10"), "COM10")
    check("带扩展名的 con 也算（看第一个点之前）", clean_segment("con.txt"), "_con.txt")

    # primary_keyword / build_subdir
    check("关键词只去首尾空白", primary_keyword("  digital art  "), "digital art")
    check("空关键词还是空", primary_keyword(""), "")
    check("子目录名走清洗", build_subdir("digital art"), "digital_art")
    check("子目录名兜底", build_subdir(""), "wallpaper")

    # build_filename
    check("默认命名方式",
          build_filename("nature", "3840x2160", "abc123", ".jpg"),
          "nature_3840x2160_abc123.jpg")
    check("ext 不带点也能处理",
          build_filename("nature", "1920x1080", "abc", "png"),
          "nature_1920x1080_abc.png")
    check("ext 为空退 .jpg",
          build_filename("nature", "1920x1080", "abc", ""),
          "nature_1920x1080_abc.jpg")
    check("仅 ID 模式",
          build_filename("nature", "3840x2160", "abc123", ".jpg", "id"),
          "abc123.jpg")
    check("日期模式",
          build_filename("nature", "3840x2160", "abc123", ".jpg",
                         "date_keyword_res_id", when=datetime(2026, 9, 15)),
          "20260915_nature_3840x2160_abc123.jpg")
    check("命名方式写错时退回默认",
          build_filename("nature", "3840x2160", "abc123", ".jpg", "不存在的模式"),
          "nature_3840x2160_abc123.jpg")
    check("分辨率缺失写 unknown",
          build_filename("nature", "", "abc123", ".jpg"),
          "nature_unknown_abc123.jpg")
    check("id 缺失写 noid",
          build_filename("nature", "1920x1080", "", ".jpg"),
          "nature_1920x1080_noid.jpg")
    check("关键词缺失走兜底",
          build_filename("", "1920x1080", "abc", ".jpg"),
          "wallpaper_1920x1080_abc.jpg")
    check("关键词里的空格不会进文件名",
          build_filename("digital art", "1920x1080", "abc", ".jpg"),
          "digital_art_1920x1080_abc.jpg")

    # guess_ext
    check("file_type 优先", guess_ext("image/jpeg", "http://x/a.png"), ".jpg")
    check("file_type 大小写不敏感", guess_ext("IMAGE/PNG", ""), ".png")
    check("webp 认得", guess_ext("image/webp", ""), ".webp")
    check("file_type 不认识时看 URL", guess_ext("", "http://x/a.webp"), ".webp")
    check("URL 带查询串也能取后缀", guess_ext("", "http://x/a.webp?w=1920"), ".webp")
    check("jpeg 后缀规整成 .jpg", guess_ext("", "http://x/a.jpeg"), ".jpg")
    check("URL 没后缀退 .jpg", guess_ext("", "http://x/a"), ".jpg")
    check("两个都没有退 .jpg", guess_ext("", ""), ".jpg")
    check("URL 后缀不在白名单也退 .jpg", guess_ext("", "http://x/a.exe"), ".jpg")

    # target_path
    p, sub, name = target_path(Path("D:/wp"), "digital art", "3840x2160",
                               "abc123", ".jpg", "keyword_res_id")
    check("子目录", sub, "digital_art")
    check("文件名", name, "digital_art_3840x2160_abc123.jpg")
    check("拼出来的完整路径", p, Path("D:/wp") / "digital_art" /
          "digital_art_3840x2160_abc123.jpg")


# =================================================================== 2. 配置
def test_config(tmp: Path) -> None:
    print("\n=== 2. config ===")

    # _deep_merge
    base = {"a": 1, "b": {"x": 1, "y": 2}, "c": 3}
    merged = _deep_merge(base, {"a": 9, "b": {"y": 8}, "未知键": 1})
    check("已知的标量被覆盖", merged["a"], 9)
    check("嵌套 dict 是逐键合并的", merged["b"], {"x": 1, "y": 8})
    check("没提到的键保持原值", merged["c"], 3)
    check("未知键被丢掉", "未知键" in merged, False)
    check("就地修改（返回的就是 base）", merged is base, True)

    base2 = {"a": {"x": 1}}
    check("类型不一致时直接覆盖",
          _deep_merge(base2, {"a": 5}), {"a": 5})

    # 数据目录解析：环境变量优先，取不到才问 Windows API。
    # 顺序反了会出两种事故，两种都要拦住：
    #   (a) 环境变量让位给 API → 测试/CI 的临时目录隔离失效，写进真实配置目录；
    #   (b) 环境变量为空时直接退回 ~/.auto_wallpaper → 换个启动方式（计划任务）
    #       数据目录就变了，用户看到"配置和评分凭空消失"。
    _real_env = os.environ.get("APPDATA")
    try:
        os.environ["APPDATA"] = str(tmp / "fake_appdata")
        check("环境变量优先于 API", _roaming_appdata(), tmp / "fake_appdata")
        check("拼出正确的配置子目录",
              _appdata_root(), tmp / "fake_appdata" / APP_DIR_NAME)

        # 环境变量为空：应当仍然拿到一个稳定路径，而不是退回隐藏目录
        os.environ.pop("APPDATA", None)
        got = _roaming_appdata()
        if os.name == "nt" and _win_appdata() is not None:
            check("环境变量为空时问 API 拿真实目录", got, _win_appdata())
            check("此时不退回 ~/.auto_wallpaper",
                  _appdata_root().name == APP_DIR_NAME, True)
            check("此时目录不在用户主目录下",
                  str(_appdata_root()).startswith(str(Path.home() / ("." + APP_DIR_NAME))),
                  False)
            check("环境变量与 API 两条路径指向同一处（不含环境变量时）",
                  str(got).lower() == str(_win_appdata()).lower(), True)
        else:
            print("  -- 跳过 API 兜底断言（非 Windows 或 API 不可用）")
    finally:
        if _real_env is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = _real_env

    # Config 读写
    p = tmp / "config.json"
    cfg = Config(p)
    check("不存在的配置用默认值", cfg.get("fill_mode"), DEFAULT_CONFIG["fill_mode"])
    check("读未知键回 None", cfg.get("根本没有这个键"), None)
    check("读未知键可给默认值", cfg.get("根本没有这个键", "兜底"), "兜底")

    cfg.set("default_keyword", "nature")
    cfg.update(ratio="16x9")
    cfg.save()
    check("存盘后能读回来", Config(p).get("default_keyword"), "nature")
    check("update 也存下来了", Config(p).get("ratio"), "16x9")
    check("存的是合法 JSON", isinstance(json.loads(p.read_text("utf-8")), dict), True)

    cfg.reset()
    check("reset 回到默认", cfg.get("default_keyword"), "")

    # 损坏的配置：**内容不能丢**，但也别原地留着——原文件名要空出来给新的默认
    # 配置，否则每次启动都撞同一个错、永远不自愈（而且任何一次 save() 都会把它
    # 整份覆盖掉）。所以改成"留证改名"，和 store / wallpaper_history 一个套路。
    broken = tmp / "broken.json"
    broken.write_text("{这不是 JSON", encoding="utf-8")
    bad = Config(broken)
    check("坏配置不抛异常，用默认值", bad.get("fill_mode"), DEFAULT_CONFIG["fill_mode"])
    saved_bad = sorted(tmp.glob("broken.json.bad-*"))
    check("坏配置的内容被留证（不是删掉）", len(saved_bad), 1)
    check("留证的那份内容一字不差", saved_bad[0].read_text("utf-8"), "{这不是 JSON")
    check("原文件名已空出来（下次启动会写新的默认配置）", broken.exists(), False)
    bad.set("fill_mode", "tile")
    bad.save()
    check("留证之后 save() 能正常写盘", broken.exists(), True)
    check("重建出来的配置带着这次改动",
          json.loads(broken.read_text("utf-8")).get("fill_mode"), "tile")

    # 未知键（theme 死键那个 bug 的根因就在这）
    legacy = tmp / "legacy.json"
    legacy.write_text(json.dumps({"theme": "dark", "fill_mode": "tile",
                                  "根本没有这个键": 1}), encoding="utf-8")
    old = Config(legacy)
    check("已知键读得到", old.get("fill_mode"), "tile")
    check("DEFAULT_CONFIG 里声明过的键读得到（P0 补的 theme）",
          old.get("theme"), "dark")
    check("没在 DEFAULT_CONFIG 里声明过的键读不到（老 bug 的根因）",
          "根本没有这个键" in old.as_dict(), False)

    # _migrate：老配置的窗口尺寸
    seq = [0]

    def load_window(raw: dict) -> dict:
        seq[0] += 1
        f = tmp / f"win_{seq[0]}.json"
        f.write_text(json.dumps(raw), encoding="utf-8")
        return Config(f).get("window")

    legacy_win = load_window({"ui_rev": 1, "window": {"w": 1280, "h": 820,
                                                      "x": 100, "y": 50}})
    check("旧默认窗口尺寸升到新默认", (legacy_win["w"], legacy_win["h"]), (1440, 900))
    check("升级时保留原来的位置", (legacy_win["x"], legacy_win["y"]), (100, 50))

    custom_win = load_window({"ui_rev": 1, "window": {"w": 1000, "h": 700}})
    check("用户自己调过的尺寸不动", (custom_win["w"], custom_win["h"]), (1000, 700))

    new_win = load_window({"ui_rev": 2, "window": {"w": 1280, "h": 820}})
    check("已经是新版就不再迁移", (new_win["w"], new_win["h"]), (1280, 820))

    no_rev = load_window({"window": {"w": 1280, "h": 820}})
    check("没有 ui_rev 的老配置按 1 处理", (no_rev["w"], no_rev["h"]), (1440, 900))

    weird = load_window({"ui_rev": "abc", "window": {"w": 1280, "h": 820}})
    check("ui_rev 是垃圾值时按 1 处理", (weird["w"], weird["h"]), (1440, 900))

    # 迁移会写回 ui_rev，下次不再重复迁移
    f = tmp / "win_migrated.json"
    f.write_text(json.dumps({"ui_rev": 1, "window": {"w": 1280, "h": 820}}),
                 encoding="utf-8")
    Config(f)
    check("迁移结果落了盘",
          json.loads(f.read_text("utf-8"))["ui_rev"], DEFAULT_CONFIG["ui_rev"])

    # 窗口尺寸被改坏（手改配置 / 别的版本写脏）时不能让程序起不来。
    # 真踩过：window_geometry() 里直接 int()，抛在 App.__init__ 路径上，
    # 打包版静默退出，用户只看到"双击没反应"。
    def geom(raw: dict):
        f = tmp / f"geom_{len(list(tmp.glob('geom_*.json')))}.json"
        f.write_text(json.dumps(raw), encoding="utf-8")
        return Config(f).window_geometry()

    check("窗口宽是 '1440px' 时只有它退回默认，高照用",
          geom({"window": {"w": "1440px", "h": 900}}), (1280, 900, None, None))
    check("窗口高是 '高' 时退回默认",
          geom({"window": {"w": 1440, "h": "高"}}), (1440, 820, None, None))
    check("窗口尺寸是 null 时退回默认",
          geom({"window": {"w": None, "h": None}}), (1280, 820, None, None))
    check("窗口尺寸是浮点数时取整",
          geom({"window": {"w": 1200.7, "h": 800.2}}), (1200, 800, None, None))
    check("位置是 '左' 时退回 None（居中）",
          geom({"window": {"w": 1200, "h": 800, "x": "左", "y": 30}}),
          (1200, 800, None, 30))
    check("window 整个是字符串时不炸",
          geom({"window": "1440x900"}), (1280, 820, None, None))
    check("没有 window 键时用默认窗口尺寸（DEFAULT_CONFIG 里是 1440x900）",
          geom({}), (1440, 900, None, None))

    # `as_int` 只保证"能转成 int"，不保证量级。下面这几条是 2026-09-21 review
    # 补的：`true` 是 `int` 的子类（→ 1 像素宽）、负数不是合法宽度、
    # `1e20` 会让 Tk 的 geometry() 直接抛 TclError —— 而"居中"那条分支
    # 就在启动路径上，抛出去打包版就是"双击没反应"。
    check("窗口宽是 true 时夹到下限（bool 是 int 的子类）",
          geom({"window": {"w": True, "h": True}}), (_GEOM_MIN, _GEOM_MIN, None, None))
    check("窗口尺寸是负数时夹到下限",
          geom({"window": {"w": -5, "h": -1}}), (_GEOM_MIN, _GEOM_MIN, None, None))
    check("窗口尺寸荒谬大时夹到上限",
          geom({"window": {"w": 1e20, "h": 999999}}),
          (_GEOM_MAX, _GEOM_MAX, None, None))
    check("窗口尺寸是 0 时夹到下限（0 不是合法宽度）",
          geom({"window": {"w": 0, "h": 0}}), (_GEOM_MIN, _GEOM_MIN, None, None))
    check("坐标允许为负（副屏在主屏左边），但不许离谱",
          geom({"window": {"x": -200, "y": 40}})[2:], (-200, 40))
    check("坐标离谱大时夹住，不连累另一个轴",
          geom({"window": {"x": -99999, "y": 40}})[2:], (-_GEOM_MAX, 40))
    check("坐标离谱大时夹住（正向）",
          geom({"window": {"x": 1e20, "y": 40}})[2:], (_GEOM_MAX, 40))

    # thumb_cache_mb 也是同样的坑（设置页在 App 初始化路径上读它）
    bad_cache = tmp / "bad_cache.json"
    bad_cache.write_text(json.dumps({"thumb_cache_mb": "200MB"}), encoding="utf-8")
    check("缓存上限是 '200MB' 时 as_int 兜底",
          as_int(Config(bad_cache).get("thumb_cache_mb") or 200, 200), 200)
    check("缓存上限是数字字符串时正常转换", as_int("512", 200), 512)
    check("缓存上限是 0 时保留 0（不是假值）", as_int(0, 200), 0)

    # ---------------------------------------------------------------- 配置读不到
    # 和 store / wallpaper_history 一个套路：**读不到时不许"当成默认值继续写"**。
    # 读不到（OSError）时文件可能完好，绝不能被"默认值 + 这一处改动"整份覆盖。
    # 用目录冒充配置文件最省事：`exists()` 为真，`read_text()` 抛 OSError。
    locked_dir = tmp / "locked_config.json"
    locked_dir.mkdir()
    cfg_locked = Config(locked_dir)
    check("读不到配置时用默认值继续跑",
          cfg_locked.get("theme"), DEFAULT_CONFIG["theme"])
    cfg_locked.set("theme", "dark")
    cfg_locked.save()
    check("读不到配置时 save() 拒绝写盘（目录还在，没被换成文件）",
          locked_dir.is_dir(), True)

    # 「恢复默认设置」是用户明确要求覆盖，不该被 `_read_ok` 拦着。
    # 先把 path 换成一个正常的文件路径：上面用"目录冒充文件"是为了制造读失败，
    # 但 `os.replace(文件, 目录)` 本来就必然失败，那样验不出"到底有没有拒绝写盘"。
    cfg_locked.path = tmp / "after_reset.json"
    cfg_locked.reset()
    cfg_locked.save()
    check("reset() 之后允许写盘（明确要覆盖，和读不到不是一回事）",
          cfg_locked.path.is_file(), True)
    check("reset() 写出来的是默认值",
          json.loads(cfg_locked.path.read_text("utf-8")).get("theme"),
          DEFAULT_CONFIG["theme"])

    # 派生值
    cfg2 = Config(tmp / "derived.json")
    cfg2.set("save_dir", "")
    check("save_dir 为空时退回默认",
          cfg2.save_dir, Path(DEFAULT_CONFIG["save_dir"]))
    cfg2.set("window", {})
    check("窗口几何全空时给兜底值", cfg2.window_geometry(), (1280, 820, None, None))

    # history_view：列宽 / 隐藏列 / 排序列的读写
    hv = Config(tmp / "hist_view.json")
    check("默认没有存过任何列宽", hv.history_view()["columns"], {})
    check("默认没有隐藏任何列", hv.history_view()["hidden"], [])
    check("hidden 已登记进 DEFAULT_CONFIG（漏了会被 _deep_merge 丢掉）",
          "hidden" in DEFAULT_CONFIG["history_view"], True)
    check("默认是默认排序（空串 = 设置时间倒序）", hv.history_view()["sort_by"], "")

    hv.set_history_view(columns={"#0": 84, "time": 222})
    check("列宽读得回来", hv.history_view()["columns"],
          {"#0": 84, "time": 222})
    hv.set_history_view(sort_by="size", sort_desc=False)
    check("改排序不会把列宽抹掉（set 是整键替换，必须读-改-写）",
          hv.history_view()["columns"], {"#0": 84, "time": 222})
    check("排序列读得回来", hv.history_view()["sort_by"], "size")
    check("排序方向读得回来", hv.history_view()["sort_desc"], False)
    hv.set_history_view(hidden=["views", "category"])
    check("隐藏列读得回来", hv.history_view()["hidden"], ["views", "category"])
    check("改隐藏列不会把列宽抹掉",
          hv.history_view()["columns"], {"#0": 84, "time": 222})
    check("改隐藏列不会把排序抹掉", hv.history_view()["sort_by"], "size")
    check("已经落盘了（新开一个实例还在）",
          Config(tmp / "hist_view.json").history_view()["hidden"],
          ["views", "category"])

    # 手改配置写脏了不能让历史页起不来
    dirty = tmp / "hist_dirty.json"
    dirty.write_text(json.dumps({
        "history_view": {"columns": {"time": "150px", "size": 0, "文件": -3},
                         "hidden": ["views", "", "  ", None, 3],
                         "sort_by": None, "sort_desc": "yes"},
    }), encoding="utf-8")
    dv = Config(dirty).history_view()
    check("列宽是 '150px' 时丢掉这条，不当成 0 宽", "time" in dv["columns"], False)
    check("列宽是 0 或负数时也丢掉", dv["columns"], {})
    check("sort_by 是 null 时退回默认排序", dv["sort_by"], "")
    check("sort_desc 是 'yes' 时按真值处理", dv["sort_desc"], True)
    # 空串 / None / 数字混在 hidden 里只保留有意义的字符串；
    # 「认不认得这个列名」是历史页的事（config 不该反过来 import 界面），
    # 所以 '3' 会留着，由历史页按 COLUMN_KEYS 过滤掉。
    check("hidden 里的空串和 None 被剔掉", dv["hidden"], ["views", "3"])
    str_view = tmp / "hist_str.json"
    str_view.write_text(json.dumps({"history_view": "wide"}), encoding="utf-8")
    check("history_view 整个是字符串时不炸",
          Config(str_view).history_view(),
          {"columns": {}, "hidden": [], "sort_by": "", "sort_desc": True})
    bad_hidden = tmp / "hist_bad_hidden.json"
    bad_hidden.write_text(json.dumps({"history_view": {"hidden": "views"}}),
                          encoding="utf-8")
    check("hidden 是字符串时按没隐藏处理",
          Config(bad_hidden).history_view()["hidden"], [])


# =================================================================== 3. 记录表
def test_store(tmp: Path) -> None:
    print("\n=== 3. store ===")
    p = tmp / "store.json"
    st = DownloadStore(p)

    rec = {"id": "a1", "keyword": "nature", "path": str(tmp / "a1.jpg")}
    st.upsert(rec)
    got = st.get("a1")
    check("新记录 use_count 从 1 开始", got["use_count"], 1)
    check("新记录有 added_at", bool(got.get("added_at")), True)
    check("新记录有 updated_at", bool(got.get("updated_at")), True)
    check("has 能查到", st.has("a1"), True)
    check("has 查不存在的", st.has("nope"), False)
    check("get 不存在的回 None", st.get("nope"), None)

    first_added = got["added_at"]

    # get 给的是副本，改它不该影响表里那条
    got["keyword"] = "改过了"
    check("get 返回的是副本（改它不影响表）", st.get("a1")["keyword"], "nature")

    st.upsert({"id": "a1", "keyword": "nature", "path": str(tmp / "a1.jpg")})
    got = st.get("a1")
    check("重复写入累加 use_count", got["use_count"], 2)
    check("重复写入保留首次 added_at", got["added_at"], first_added)

    st.upsert({"id": "a1"})
    check("再写一次变 3", st.get("a1")["use_count"], 3)

    st.upsert({"keyword": "没有 id"})
    check("没有 id 的记录被忽略", len(st.all()), 1)

    # update_fields：维护性改动不该算一次"使用"
    before_added = st.get("a1")["added_at"]
    before_use = st.get("a1")["use_count"]
    check("update_fields 返回 True", st.update_fields("a1", {"path": "新路径"}), True)
    check("字段确实改了", st.get("a1")["path"], "新路径")
    check("update_fields 不动 added_at", st.get("a1")["added_at"], before_added)
    check("update_fields 不动 use_count", st.get("a1")["use_count"], before_use)
    check("update_fields 查不到时回 False", st.update_fields("nope", {"a": 1}), False)

    # save=False 时不落盘
    st.save()
    snapshot = p.read_text("utf-8")
    st.update_fields("a1", {"keyword": "只改内存"}, save=False)
    check("save=False 时没写盘", p.read_text("utf-8"), snapshot)
    check("但内存里已经改了", st.get("a1")["keyword"], "只改内存")
    st.save()
    check("统一 save 之后落盘了", "只改内存" in p.read_text("utf-8"), True)

    # 排序 / 分页
    st2 = DownloadStore(tmp / "store2.json")
    for i, when in enumerate(["2026-01-01T00:00:00", "2026-03-01T00:00:00",
                              "2026-02-01T00:00:00"]):
        f = tmp / f"r{i}.jpg"
        f.write_bytes(b"x")
        st2.upsert({"id": f"r{i}", "added_at": when, "path": str(f)})
    check("all 按 added_at 倒序",
          [r["id"] for r in st2.all()], ["r1", "r2", "r0"])
    # 注：`recent_ids()` 的用例已随那个方法一起删掉（2026-09-24，全项目零调用，
    # 见 docs/fixed-defects.md D13）。以后要加"最近 N 条"的能力，别忘了同时补用例。

    # 文件存在性
    real = tmp / "real.jpg"
    real.write_bytes(b"x")
    st2.upsert({"id": "has_file", "path": str(real)})
    st2.upsert({"id": "no_file", "path": str(tmp / "没有这个文件.jpg")})
    check("文件在时返回路径", st2.existing_file("has_file"), real)
    check("文件不在时回 None", st2.existing_file("no_file"), None)
    check("记录都没有时回 None", st2.existing_file("nope"), None)
    check("prune_missing 只清掉丢失的", st2.prune_missing(), 1)
    check("存在的记录留下了", st2.has("has_file"), True)
    check("丢失的记录清掉了", st2.has("no_file"), False)
    check("再清一次是 0", st2.prune_missing(), 0)

    # remove
    st2.remove("has_file")
    check("remove 生效", st2.has("has_file"), False)
    st2.remove("根本不存在")
    check("remove 不存在的 id 不炸", True, True)

    # 兼容老的"裸 list"格式
    legacy = tmp / "legacy_store.json"
    legacy.write_text(json.dumps([{"id": "old1"}, {"id": "old2"},
                                  {"没有 id": 1}]), encoding="utf-8")
    lst = DownloadStore(legacy)
    check("裸 list 格式读得进来", sorted(r["id"] for r in lst.all()), ["old1", "old2"])
    check("没有 id 的条目被跳过", len(lst.all()), 2)

    # 损坏的记录表
    broken = tmp / "broken_store.json"
    broken.write_text("不是 JSON", encoding="utf-8")
    check("坏记录表不抛异常，从空开始", DownloadStore(broken).all(), [])

    # 落盘格式
    check("存的是带 version 的对象",
          isinstance(json.loads(p.read_text("utf-8")), dict), True)


# =================================================================== 4. api 纯函数
class _FakeKey:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeWinReg:
    """假的 winreg。

    `system_proxy()` 里是**函数内** `import winreg`，Python 会先查 `sys.modules`，
    所以换掉 `sys.modules["winreg"]` 就够了——不用为了可测性去改产品代码。
    """

    HKEY_CURRENT_USER = object()

    def __init__(self, values: dict, *, broken: bool = False) -> None:
        self.values = values
        self.broken = broken

    def OpenKey(self, root, path):      # noqa: N802 - 照抄 winreg 的命名
        if self.broken:
            raise OSError("测试用的假注册表错误")
        return _FakeKey()

    def QueryValueEx(self, key, name):  # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], 1


class _Resp:
    """`_retry_after_seconds` 只用到 `.headers.get`，不用真 Response。"""

    def __init__(self, headers: dict | None = None) -> None:
        self.headers = headers or {}


@contextlib.contextmanager
def fake_registry(values: dict, *, broken: bool = False):
    """临时把 `sys.modules["winreg"]` 换成假的，退出时还原。"""
    old = sys.modules.get("winreg")
    sys.modules["winreg"] = _FakeWinReg(values, broken=broken)
    try:
        yield
    finally:
        if old is None:
            sys.modules.pop("winreg", None)
        else:
            sys.modules["winreg"] = old


def test_api(tmp: Path) -> None:
    print("\n=== 4. api 纯函数 ===")
    import winreg  # noqa: F401 - 本机没有这个模块的话，下面测的全是假东西

    with fake_registry({"ProxyEnable": 0, "ProxyServer": "127.0.0.1:7890"}):
        check("系统代理关着时回 None", system_proxy(), None)

    with fake_registry({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7890"}):
        check("裸地址补上 http://", system_proxy(), "http://127.0.0.1:7890")

    with fake_registry({"ProxyEnable": 1, "ProxyServer": "http://127.0.0.1:7890"}):
        check("已有 scheme 就不重复加", system_proxy(), "http://127.0.0.1:7890")

    with fake_registry({"ProxyEnable": 1,
                        "ProxyServer": "http=127.0.0.1:7890;https=127.0.0.1:7891"}):
        check("http=/https= 格式优先取 https",
              system_proxy(), "http://127.0.0.1:7891")

    with fake_registry({"ProxyEnable": 1, "ProxyServer": "http=127.0.0.1:7890"}):
        check("只有 http= 时取 http", system_proxy(), "http://127.0.0.1:7890")

    with fake_registry({"ProxyEnable": 1,
                        "ProxyServer": "ftp=127.0.0.1:21;http=10.0.0.1:8080"}):
        check("跳过不认识的 scheme", system_proxy(), "http://10.0.0.1:8080")

    with fake_registry({"ProxyEnable": 1, "ProxyServer": "socks=127.0.0.1:1080"}):
        check("只有 socks= 时拿不到 http/https，回 None", system_proxy(), None)

    with fake_registry({"ProxyEnable": 1, "ProxyServer": ""}):
        check("ProxyServer 是空串回 None", system_proxy(), None)

    with fake_registry({"ProxyEnable": 1, "ProxyServer": "  127.0.0.1:7890  "}):
        check("首尾空白被 strip 掉", system_proxy(), "http://127.0.0.1:7890")

    with fake_registry({}, broken=True):
        check("注册表读不了时安静回 None", system_proxy(), None)

    with fake_registry({"ProxyEnable": 1}):
        check("没有 ProxyServer 这个值时回 None", system_proxy(), None)

    # resolve_proxies
    c = Config(tmp / "proxy.json")
    c.set("proxy_mode", "off")
    check("off 模式不走代理", resolve_proxies(c), None)
    c.set("proxy_mode", "manual")
    c.set("proxy_url", "")
    check("manual 但没填地址 = 直连", resolve_proxies(c), None)
    c.set("proxy_url", "127.0.0.1:7890")
    check("manual 裸地址补 scheme",
          resolve_proxies(c), {"http": "http://127.0.0.1:7890",
                               "https": "http://127.0.0.1:7890"})
    c.set("proxy_url", "socks5://127.0.0.1:1080")
    check("manual 支持 socks",
          resolve_proxies(c), {"http": "socks5://127.0.0.1:1080",
                               "https": "socks5://127.0.0.1:1080"})
    c.set("proxy_mode", "auto")
    check("auto 模式跟着系统代理（本机是什么就返回什么）",
          resolve_proxies(c), (lambda a: {"http": a, "https": a} if a else None)(
              system_proxy()))

    # _retry_after_seconds
    check("正常秒数", _retry_after_seconds(_Resp({"Retry-After": "5"})), 5)
    check("0 抬到下限 1", _retry_after_seconds(_Resp({"Retry-After": "0"})), 1)
    check("负数也抬到 1", _retry_after_seconds(_Resp({"Retry-After": "-5"})), 1)
    check("超大值压到上限 60", _retry_after_seconds(_Resp({"Retry-After": "999"})), 60)
    check("小数取整", _retry_after_seconds(_Resp({"Retry-After": "2.7"})), 2)
    check("非数字用兜底值",
          _retry_after_seconds(_Resp({"Retry-After": "稍等"})), RATE_LIMIT_FALLBACK_WAIT)
    check("没有这个头用兜底值", _retry_after_seconds(_Resp()), RATE_LIMIT_FALLBACK_WAIT)

    # 异常层级：DownloadAborted 故意不是 WallpaperError
    from app.images import DownloadAborted
    check("DownloadAborted 不是业务错误", issubclass(DownloadAborted, WallpaperError), False)
    check("DownloadAborted 是普通异常", issubclass(DownloadAborted, Exception), True)
    check("WallpaperError 能带 detail",
          WallpaperError("说明", "细节").detail, "细节")


# ============================================================== 4b. 上游整体不可用
def test_upstream_failure(tmp: Path) -> None:
    """上游宕机/维护时的识别、快速失败，以及可选的本地图库降级。

    背景（2026-09-20 实测）：wallhaven 整站宕机，`/` `/search` `/status` 返回
    官方维护页，而 `/api/v1/*` 统一返回 503 + Cloudflare 错误页（HTML，不是 JSON）。
    当时程序把它当普通 5xx 处理：内层退避重试 4 次 × 外层换页 4 次
    = 16 次请求、白等约 36 秒才报错，提示还是含混的「服务端错误（HTTP 503）」。
    """
    print("\n=== 4b. 上游不可用识别与降级 ===")
    import app.service as service_mod
    from app.api import (
        ServerError,
        ServiceMaintenance,
        _looks_like_upstream_page,
    )
    from app.service import (
        UPSTREAM_DOWN_KINDS,
        _apply_local_fallback,
        local_library_pick,
        random_wallpaper,
    )
    from app.tools.fakes import FakeClient, FakeDownloader

    # ---- 错误页识别
    real_503 = (
        "<html>\n<head><title>503 Service Temporarily Unavailable</title></head>\n"
        "<body><center><h1>503 Service Temporarily Unavailable</h1></center>\n"
        "<script>window.__CF$cv$params={r:'x'};s.src='/cdn-cgi/challenge-platform/"
        "scripts/precursor/main.js';</script></body>\n</html>"
    )
    check("真实 503 错误页被认出来", _looks_like_upstream_page(real_503), True)
    check("官方维护页原话被认出来",
          _looks_like_upstream_page("<p>wallhaven.cc's taking a little nap</p>"), True)
    check("Cloudflare 挑战页被认出来",
          _looks_like_upstream_page("Just a moment..."), True)
    check("正常 API JSON 不误判",
          _looks_like_upstream_page('{"data": [], "meta": {}}'), False)
    check("空响应体不误判", _looks_like_upstream_page(""), False)
    check("纯文本网关报错不误判",
          _looks_like_upstream_page("upstream connect error or disconnect"), False)

    check("维护态继承 ServerError（老的 except 仍兜得住）",
          issubclass(ServiceMaintenance, ServerError), True)
    check("维护态有自己的 kind", ServiceMaintenance("x").kind, "maintenance")
    check("维护态是业务错误", isinstance(ServiceMaintenance("x"), WallpaperError), True)
    check("维护态在「上游不可用」名单里", "maintenance" in UPSTREAM_DOWN_KINDS, True)
    check("notfound 不算上游不可用", "notfound" in UPSTREAM_DOWN_KINDS, False)

    # ---- 配置键回归：新键没登记进 DEFAULT_CONFIG，_deep_merge 会把它丢掉，
    #      界面里存了、重开就没了（`theme` 键死配置事件踩过这个坑）
    check("offline_fallback 已登记进 DEFAULT_CONFIG",
          "offline_fallback" in DEFAULT_CONFIG, True)
    check("offline_fallback 默认关闭", DEFAULT_CONFIG["offline_fallback"], False)
    _c = Config(tmp / "fb_key.json")
    _c.set("offline_fallback", True)
    _c.save()
    check("offline_fallback 存盘后读得回来",
          Config(tmp / "fb_key.json").get("offline_fallback"), True)

    # ---- 本地图库挑选
    save_dir = tmp / "fallback"
    save_dir.mkdir(parents=True, exist_ok=True)
    store = DownloadStore(tmp / "fb_store.json")
    paths: dict[str, Path] = {}
    for iid in ("f1", "f2", "f3"):
        p = save_dir / f"{iid}.jpg"
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 32)
        paths[iid] = p
        store.upsert({"id": iid, "path": str(p), "filename": p.name,
                      "subdir": "fallback", "keyword": "test"})

    check("能从本地图库挑到", local_library_pick(store) is not None, True)
    got = local_library_pick(store, exclude={str(paths["f1"]), str(paths["f2"])})
    check("排除后只剩没被排除的那张", got["id"], "f3")
    got = local_library_pick(store, exclude={str(paths["f1"]).upper(),
                                             str(paths["f2"]).upper()})
    check("排除路径大小写不敏感", got["id"], "f3")
    check("全被排除时仍能挑到（换回同一张也强过换不了）",
          local_library_pick(store, exclude={str(p) for p in paths.values()})
          is not None, True)

    paths["f3"].unlink()
    seen = {local_library_pick(store)["id"] for _ in range(40)}
    check("文件已删的记录不会被挑中", "f3" in seen, False)

    paths["f1"].unlink()
    paths["f2"].unlink()
    check("一张可用文件都没有时回 None", local_library_pick(store), None)

    # ---- _apply_local_fallback：真的设壁纸、真的累加 use_count、出错安静回 None
    cfg = Config(tmp / "fb_cfg.json")
    cfg.set("fill_mode", "fill")
    called: list[tuple[str, str]] = []
    real_set = service_mod.set_wallpaper
    service_mod.set_wallpaper = lambda path, mode="fill": called.append((str(path), mode))
    try:
        solo = save_dir / "solo.jpg"
        solo.write_bytes(b"\xff\xd8\xff")
        store2 = DownloadStore(tmp / "fb_store2.json")
        store2.upsert({"id": "solo", "path": str(solo), "filename": solo.name})

        rec = _apply_local_fallback(cfg, store2)
        check("降级确实设了壁纸", len(called), 1)
        check("降级把壁纸设成了挑中的那张", called[0][0], str(solo))
        check("降级沿用了配置的填充方式", called[0][1], "fill")
        check("降级返回的记录对得上", rec["id"], "solo")
        check("降级让 use_count 累加（这确实是一次使用）",
              store2.get("solo")["use_count"], 2)

        check("本地也没有图时回 None",
              _apply_local_fallback(cfg, DownloadStore(tmp / "fb_empty.json")), None)

        def _boom(*_a, **_k):
            raise OSError("模拟设壁纸失败")

        service_mod.set_wallpaper = _boom
        check("设壁纸失败也安静回 None（不盖掉原始错误）",
              _apply_local_fallback(cfg, store2), None)
    finally:
        service_mod.set_wallpaper = real_set

    # ---- random_wallpaper：上游不可用时不再换页重试，按开关决定要不要降级
    def _mk_cfg(name: str, fallback: bool) -> Config:
        c = Config(tmp / name)
        c.set("default_keyword", "nature")
        c.set("offline_fallback", fallback)
        return c

    service_mod.set_wallpaper = lambda path, mode="fill": called.append((str(path), mode))
    try:
        # 开关关着（默认）→ 只搜 1 次就抛错
        client = FakeClient(items=[], search_error=ServiceMaintenance("wallhaven 挂了"))
        c_off = _mk_cfg("fb_off.json", False)
        ok = raises(lambda: random_wallpaper(
            c_off, client=client, downloader=FakeDownloader(), store=store,
            prefs=None), ServiceMaintenance)
        check("开关关着时向上抛 ServiceMaintenance", ok, True)
        check("上游不可用时不再换页重试（只搜 1 次）", len(client.search_calls), 1)

        # 开关打开 → 换到本地图，且同样只搜 1 次
        local_rec = save_dir / "local.jpg"
        local_rec.write_bytes(b"\xff\xd8\xff")
        store3 = DownloadStore(tmp / "fb_store3.json")
        store3.upsert({"id": "local", "path": str(local_rec),
                       "filename": local_rec.name})
        client2 = FakeClient(items=[], search_error=ServiceMaintenance("wallhaven 挂了"))
        c_on = _mk_cfg("fb_on.json", True)
        rec = random_wallpaper(c_on, client=client2, downloader=FakeDownloader(),
                               store=store3, prefs=None)
        check("开关打开时换到本地图", rec["id"], "local")
        check("降级路径同样只搜 1 次", len(client2.search_calls), 1)

        # 显式参数优先于配置
        client3 = FakeClient(items=[], search_error=ServiceMaintenance("wallhaven 挂了"))
        ok = raises(lambda: random_wallpaper(
            c_on, client=client3, downloader=FakeDownloader(), store=store3,
            prefs=None, allow_local_fallback=False), ServiceMaintenance)
        check("显式 allow_local_fallback=False 能压过配置里的 True", ok, True)

        # 关键词搜不到（NoResult）属于"值得换一页再试"，不能被当成上游故障
        from app.api import NoResult
        client4 = FakeClient(items=[], search_error=NoResult("没有结果"))
        ok = raises(lambda: random_wallpaper(
            c_off, client=client4, downloader=FakeDownloader(), store=store,
            prefs=None), NoResult)
        check("搜不到结果仍然换页重试满 4 次", len(client4.search_calls), 4)
        check("搜不到结果不触发降级", ok, True)
    finally:
        service_mod.set_wallpaper = real_set


# ====================================================== 4c. 详情字段与存量回填
def test_detail_meta(tmp: Path) -> None:
    """详情字段采集（tags/作者/浏览数/分辨率）与存量回填。

    背景：搜索接口**不返回 tags、不返回 uploader**，只有详情接口
    `/api/v1/w{id}` 有（实测约 0.31s/次）。历史页要显示作者/点赞/浏览，
    所以下载和回填两条路都要把详情字段带上，且**一次请求补多个字段**——
    以前只补 tags，想再补作者和浏览数就得把同一个请求重发一遍。
    """
    print("\n=== 4c. 详情字段与存量回填 ===")
    import app.service as service_mod
    from app.api import NotFound, ServiceMaintenance
    from app.service import (
        BACKFILL_KEYS,
        DETAIL_FIELDS,
        _needs_backfill,
        backfill_meta,
        detail_fields,
        download_wallpaper,
        fetch_detail_fields,
        need_backfill,
    )
    from app.tools.fakes import FakeClient, FakeDownloader, make_detail, make_item

    # ------------------------------------------------------ detail_fields 纯函数
    full = make_detail("d1", tags=["nature", "sky", "cloud"], uploader="bob",
                       views=999, favorites=42, dimension_x=2560, dimension_y=1440)
    got = detail_fields(full)
    check("一次抽出全部字段",
          sorted(got), ["dimension_x", "dimension_y", "favorites", "tags",
                        "uploader", "views"])
    check("tags 只留名字", got["tags"], ["nature", "sky", "cloud"])
    check("uploader 取 username", got["uploader"], "bob")
    check("views 是整数", got["views"], 999)
    check("dimension 是整数", (got["dimension_x"], got["dimension_y"]), (2560, 1440))

    check("没有 tags 就不写这个键", "tags" in detail_fields(make_detail(tags=[])), False)
    check("uploader 是 None 就不写",
          "uploader" in detail_fields(make_detail(uploader=None)), False)
    check("uploader 不是对象就不写",
          "uploader" in detail_fields({"uploader": "bob"}), False)
    check("uploader 是空串就不写",
          "uploader" in detail_fields({"uploader": {"username": "  "}}), False)
    check("views=0 不写（0 和「没取到」分不开，别拿它覆盖旧值）",
          "views" in detail_fields(make_detail(views=0)), False)
    check("空字典进去空字典出来", detail_fields({}), {})
    check("字符串数字也认",
          detail_fields({"views": "123", "dimension_x": "800"})["views"], 123)
    check("数字是垃圾值时不写",
          "views" in detail_fields({"views": "很多"}), False)
    check("tags 里混字符串也认",
          detail_fields({"tags": [{"name": "a"}, "b", {"name": ""}]})["tags"], ["a", "b"])

    check("DETAIL_FIELDS 里没有 favorites 之外的搜索接口字段",
          "colors" in DETAIL_FIELDS, False)
    check("BACKFILL_KEYS 不含 favorites（搜索接口本来就给，拿它当触发条件是死循环）",
          "favorites" in BACKFILL_KEYS, False)
    check("BACKFILL_KEYS 都在 DETAIL_FIELDS 里",
          [k for k in BACKFILL_KEYS if k not in DETAIL_FIELDS], [])

    # ------------------------------------------- download_wallpaper 带上 extra
    save_dir = tmp / "meta_dl"
    save_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(tmp / "meta_cfg.json")
    cfg.set("save_dir", str(save_dir))
    store = DownloadStore(tmp / "meta_store.json")
    item = make_item("m1", resolution="3840x2160")

    dl = FakeDownloader()
    rec = download_wallpaper(item, "nature", cfg, dl, store,
                             apply=False, extra=detail_fields(full))
    check("extra 的 tags 落进记录", rec["tags"], ["nature", "sky", "cloud"])
    check("extra 的 uploader 落进记录", rec["uploader"], "bob")
    check("views 落进记录", rec["views"], 999)
    check("新下的文件标记为 fresh_download", rec["fresh_download"], True)
    check("fresh_download 不落盘（它是「这一次动作」的属性）",
          "fresh_download" in store.get("m1"), False)
    check("记录已落盘", store.get("m1")["uploader"], "bob")
    check("确实下了一次文件", len(dl.file_calls), 1)

    # 复用已有本地文件 → 不算新下载
    rec2 = download_wallpaper(item, "nature", cfg, dl, store,
                              apply=False, extra=detail_fields(full))
    check("复用本地文件时 fresh_download=False", rec2["fresh_download"], False)
    check("复用不重复下载（下载器只被调过 1 次）", len(dl.file_calls), 1)
    check("复用后 tags 还是那三个（没被拼长）", store.get("m1")["tags"],
          ["nature", "sky", "cloud"])

    # extra 缺键时沿用旧记录里的值，不能把回填好的数据覆盖成空
    rec3 = download_wallpaper(item, "nature", cfg, dl, store,
                              apply=False, extra={"views": 555})
    check("extra 没给的键沿用旧值（uploader）", rec3["uploader"], "bob")
    check("extra 没给的键沿用旧值（tags）", rec3["tags"], ["nature", "sky", "cloud"])
    check("extra 给的键会覆盖", rec3["views"], 555)

    # extra=None（比如"重新下载"这类不走详情接口的路径）也不能把旧值抹掉
    rec4 = download_wallpaper(item, "nature", cfg, dl, store, apply=False)
    check("extra=None 时旧值还在", rec4["uploader"], "bob")
    check("extra=None 时用搜索接口这次给的值（比旧记录里的新）", rec4["views"], 1000)

    # ------------------------------------------------ fetch_detail_fields
    item2 = make_item("m2")
    item2.pop("dimension_x", None)
    item2.pop("dimension_y", None)
    cli = FakeClient(detail=make_detail("m2", tags=["sea"], uploader="ann", views=7))
    extra = fetch_detail_fields(cli, item2, None)
    check("fetch_detail_fields 返回 tags", extra["tags"], ["sea"])
    check("fetch_detail_fields 返回 uploader", extra["uploader"], "ann")
    check("顺手把 dimension 补进 item（分辨率适配度要用）",
          (item2.get("dimension_x"), item2.get("dimension_y")), (3840, 2160))

    item3 = make_item("m3")
    item3.pop("dimension_x", None)
    item3.pop("dimension_y", None)
    cli_err = FakeClient(detail_error=ServiceMaintenance("挂了"))
    check("详情请求失败时返回空字典（绝不阻断换壁纸）",
          fetch_detail_fields(cli_err, item3, None), {})
    check("详情失败时也不会瞎写 item", item3.get("dimension_x"), None)
    check("详情失败也算「试过了」（发过 1 次请求）", len(cli_err.detail_calls), 1)

    no_id_cli = FakeClient(detail=full)
    check("没有 id 时返回空字典", fetch_detail_fields(no_id_cli, {}, None), {})
    check("没有 id 时确实一个请求都没发", len(no_id_cli.detail_calls), 0)

    # ------------------------------------------------------ need_backfill
    empty_store = DownloadStore(tmp / "meta_need.json")
    check("空库不用回填", need_backfill(cfg, empty_store), False)
    check("空库 _needs_backfill 也不该被调用", len(empty_store.all()), 0)

    empty_store.upsert({"id": "n1", "filename": "n1.jpg"})
    check("缺字段就要回填", need_backfill(cfg, empty_store), True)
    check("_needs_backfill 认得缺字段", _needs_backfill(empty_store.get("n1")), True)

    complete = {"id": "n2", "tags": ["a"], "uploader": "u", "views": 1,
                "dimension_x": 100, "dimension_y": 200}
    check("字段齐了就不用回填", _needs_backfill(complete), False)
    for key in BACKFILL_KEYS:
        part = dict(complete)
        part.pop(key)
        check(f"缺 {key} 就判定为需要回填", _needs_backfill(part), True)
    part = dict(complete)
    part.pop("favorites", None)
    check("缺 favorites 不算需要回填", _needs_backfill(part), False)

    # 关掉偏好学习也要回填（标签/作者是历史页要显示给人看的）
    no_pref = Config(tmp / "meta_nopref.json")
    no_pref.set("pref_enabled", False)
    check("pref_enabled=False 时仍然要回填", need_backfill(no_pref, empty_store), True)

    # ------------------------------------------------------ backfill_meta
    bf_store = DownloadStore(tmp / "meta_bf.json")
    for iid in ("b1", "b2"):
        bf_store.upsert({"id": iid, "filename": f"{iid}.jpg", "favorites": 12})
    cli = FakeClient(detail_by_id={
        "b1": make_detail("b1", tags=["cat", "night"], uploader="bob",
                          views=321, dimension_x=1920, dimension_y=1080),
        "b2": make_detail("b2", tags=["dog"], uploader="eve",
                          views=654, dimension_x=1280, dimension_y=720),
    })
    seen: list[str] = []
    stats = backfill_meta(cfg, cli, bf_store, on_progress=seen.append)
    check("回填统计 total", stats["total"], 2)
    check("回填统计 ok", stats["ok"], 2)
    check("回填统计 failed", stats["failed"], 0)
    check("回填统计 aborted", stats["aborted"], 0)
    check("**每条只发一次详情请求**（一次补多个字段）", len(cli.detail_calls), 2)
    check("b1 的 tags 补上了", bf_store.get("b1")["tags"], ["cat", "night"])
    check("b1 的 uploader 补上了", bf_store.get("b1")["uploader"], "bob")
    check("b1 的 views 补上了", bf_store.get("b1")["views"], 321)
    check("b1 的分辨率补上了",
          (bf_store.get("b1")["dimension_x"], bf_store.get("b1")["dimension_y"]),
          (1920, 1080))
    check("b1 的 favorites 被刷新成详情接口的最新值（点赞是会变的）",
          bf_store.get("b1")["favorites"], 100)
    check("b1 的 use_count 没被回填顶上去（回填不是一次「使用」）",
          bf_store.get("b1")["use_count"], 1)
    check("进度回调被调了", len(seen), 2)
    check("进度文案说的是补录信息", seen[0].startswith("补录信息"), True)
    check("回填完就不再需要回填了", need_backfill(cfg, bf_store), False)

    # 再次调用应该一条都不处理（不会白跑请求）
    cli2 = FakeClient(detail=make_detail())
    stats2 = backfill_meta(cfg, cli2, bf_store)
    check("第二次回填 total=0", stats2["total"], 0)
    check("第二次回填一个请求都不发", len(cli2.detail_calls), 0)

    # limit 只处理前 N 条
    lim_store = DownloadStore(tmp / "meta_lim.json")
    for iid in ("l1", "l2", "l3"):
        lim_store.upsert({"id": iid, "filename": f"{iid}.jpg"})
    cli3 = FakeClient(detail=make_detail())
    stats3 = backfill_meta(cfg, cli3, lim_store, limit=2)
    check("limit 生效（只处理 2 条）", stats3["ok"], 2)
    check("limit 时 total 仍是完整待办数", stats3["total"], 3)
    check("limit 时只发 2 次请求", len(cli3.detail_calls), 2)

    # 缺 id 的记录跳过，不发请求。
    # `upsert` 拒收没有 id 的记录，只能直接塞进内部表——这条分支只有在有人手工
    # 改过 downloaded.json（或者旧版本写坏过）时才会走到。
    bad_store = DownloadStore(tmp / "meta_bad.json")
    bad_store.upsert({"id": "keep", "filename": "keep.jpg"})
    with bad_store._lock:
        bad_store._items[""] = {"id": "", "filename": "no_id.jpg"}
    cli4 = FakeClient(detail=make_detail())
    stats4 = backfill_meta(cfg, cli4, bad_store)
    check("没有 id 的记录记为 skipped", stats4["skipped"], 1)
    check("没有 id 时不发请求（只给 keep 发了一次）", len(cli4.detail_calls), 1)

    # ------------------------------------- N1：上游整体不可用时早退，不再逐条硬撞
    down_store = DownloadStore(tmp / "meta_down.json")
    for iid in ("d1", "d2", "d3"):
        down_store.upsert({"id": iid, "filename": f"{iid}.jpg"})
    cli5 = FakeClient(detail_error=ServiceMaintenance("wallhaven 挂了"))
    stats5 = backfill_meta(cfg, cli5, down_store)
    check("上游挂了时只发 1 次请求就停手（N1）", len(cli5.detail_calls), 1)
    check("剩下的条数记进 aborted", stats5["aborted"], 3)
    check("上游故障不算 failed", stats5["failed"], 0)
    check("上游故障不算 ok", stats5["ok"], 0)
    check("上游挂了时没留下半截数据", need_backfill(cfg, down_store), True)

    # 但**单条**失败（比如图被删了）不能一刀切成早退——那才是换下一条就能解决的
    gone_store = DownloadStore(tmp / "meta_gone.json")
    for iid in ("g1", "g2", "g3"):
        gone_store.upsert({"id": iid, "filename": f"{iid}.jpg"})
    cli6 = FakeClient(detail_error=NotFound("这张图没了"))
    stats6 = backfill_meta(cfg, cli6, gone_store)
    check("单条 NotFound 不触发早退（3 条都试过）", len(cli6.detail_calls), 3)
    check("单条失败记进 failed", stats6["failed"], 3)
    check("单条失败时 aborted 为 0", stats6["aborted"], 0)
    check("错误明细留在 errors 里", len(stats6["errors"]), 3)

    # 上游恢复后能把剩下的补齐
    cli7 = FakeClient(detail=make_detail())
    stats7 = backfill_meta(cfg, cli7, down_store)
    check("上游恢复后剩下的补上了", stats7["ok"], 3)
    check("补完就不再需要回填", need_backfill(cfg, down_store), False)

    # 详情取到了但一个字段都没有 → 记为 ok 但记录仍然缺字段（已知取舍）
    # 取舍理由：这种情况只有"图被删/接口什么都不给"才会出现，实际几乎不会发生；
    # 为它加一个"已问过"的标记键，代价大于收益（每次启动最多白花一次请求）。
    thin_store = DownloadStore(tmp / "meta_thin.json")
    thin_store.upsert({"id": "t1", "filename": "t1.jpg"})
    cli8 = FakeClient(detail={"id": "t1", "tags": [], "uploader": None, "views": 0})
    stats8 = backfill_meta(cfg, cli8, thin_store)
    check("详情什么也没给时记为 ok", stats8["ok"], 1)
    check("记录没被写坏（还是缺字段）", _needs_backfill(thin_store.get("t1")), True)
    check("没写进空 tags", "tags" in thin_store.get("t1"), False)

    # prefs 登记：回填到的 tags 要进语料，带上 image_id 做幂等键
    class _FakePrefs:
        def __init__(self) -> None:
            self.calls: list[tuple[list[str], str]] = []
            self.saves = 0

        def note_tags(self, names, *, image_id: str = "") -> None:
            self.calls.append((list(names), image_id))

        def save(self) -> None:
            self.saves += 1

    fp = _FakePrefs()
    p_store = DownloadStore(tmp / "meta_prefs.json")
    p_store.upsert({"id": "p1", "filename": "p1.jpg"})
    cli9 = FakeClient(detail=make_detail("p1", tags=["sky", "sea"]))
    backfill_meta(cfg, cli9, p_store, prefs=fp)
    check("回填后把 tags 登记进语料", fp.calls[0][0], ["sky", "sea"])
    check("登记时带上 image_id（幂等键，防每次启动重复累加）", fp.calls[0][1], "p1")
    check("回填登记后落了盘（以前只存 store，prefs 没 save）", fp.saves, 1)

    # 再回填一次：记录已补齐、一条都不处理，也就不该再登记一遍
    cli9b = FakeClient(detail=make_detail("p1", tags=["sky", "sea"]))
    backfill_meta(cfg, cli9b, p_store, prefs=fp)
    check("第二次回填一条都不处理", len(cli9b.detail_calls), 0)
    check("第二次回填不再登记语料（幂等的第二道保险）", len(fp.calls), 1)

    # prefs 自己炸了也不能把回填带崩（数据已经写盘了）
    class _BoomPrefs:
        def note_tags(self, names, *, image_id: str = "") -> None:
            raise RuntimeError("语料库坏了")

    b_store = DownloadStore(tmp / "meta_prefs2.json")
    b_store.upsert({"id": "q1", "filename": "q1.jpg"})
    cli10 = FakeClient(detail=make_detail("q1", tags=["sun"]))
    stats10 = backfill_meta(cfg, cli10, b_store, prefs=_BoomPrefs())
    check("prefs 抛异常也不影响回填统计", stats10["ok"], 1)
    check("prefs 抛异常后数据照样写盘了", b_store.get("q1")["tags"], ["sun"])

    check("回填函数叫 backfill_meta（旧名字 backfill_tags 已不存在）",
          hasattr(service_mod, "backfill_tags"), False)


# ============================================================== 4d. 回退上一张
def test_wallpaper_history(tmp: Path) -> None:
    """回退栈（#25）：「换回上一张」。

    这里要锁住的行为，全是"看起来能用、实际会坏"的那几个点：

    * 压栈的是**被换掉的那张**，不是"下载过的最新一张"；
    * 设壁纸**失败**时不压栈（桌面没变，不该留一条假记录）；
    * 回退自己**不压栈**，否则 A/B 来回弹跳；
    * 文件被删掉的栈项在弹出时自动跳过，不卡住回退；
    * 栈有上限，且跨进程（重开程序）保留。
    """
    print("\n=== 4d. 回退上一张 ===")
    import app.service as service_mod
    from app.config import WALLPAPER_HISTORY_PATH
    from app.service import apply_wallpaper, rollback_wallpaper
    from app.wallpaper_history import (
        MAX_ENTRIES,
        WallpaperHistory,
        get_history,
        reset_history_singleton,
        same_path,
    )

    # ---- 路径比较（Windows 上大小写 / 分隔符都不敏感）
    check("同一路径相等", same_path(r"C:\a\b.jpg", r"C:\a\b.jpg"), True)
    check("大小写不敏感", same_path(r"C:\A\B.JPG", r"c:\a\b.jpg"), True)
    check("正反斜杠等价", same_path("C:/a/b.jpg", r"C:\a\b.jpg"), True)
    check("不同路径不等", same_path(r"C:\a\b.jpg", r"C:\a\c.jpg"), False)
    check("空串算不同（否则读不到当前壁纸会被当成没变过）",
          same_path("", ""), False)
    check("None 算不同", same_path(None, r"C:\a\b.jpg"), False)

    # ---- 栈的基本行为
    hpath = tmp / "history.json"
    h = WallpaperHistory(hpath)
    check("新栈是空的", len(h), 0)
    check("空栈 peek 回 None", h.peek(), None)
    check("空栈弹出回 None", h.pop_existing(), None)
    check("空栈不会凭空写出文件", hpath.exists(), False)

    files: dict[str, Path] = {}
    for name in ("a", "b", "c"):
        p = tmp / f"{name}.jpg"
        p.write_bytes(b"\xff\xd8\xff")
        files[name] = p

    check("压栈成功", h.push(str(files["a"])), True)
    check("压栈后长度为 1", len(h), 1)
    check("peek 看到的就是刚压进去的", h.peek(), str(files["a"]))

    check("连着压同一张不入栈", h.push(str(files["a"])), False)
    check("大小写不同也认作同一张", h.push(str(files["a"]).upper()), False)
    check("压重复后长度没变", len(h), 1)
    check("压空路径不入栈", h.push(""), False)
    check("压 None 不入栈", h.push(None), False)

    h.push(str(files["b"]))
    check("压第二张后长度为 2", len(h), 2)
    check("as_list 从老到新", [Path(p).name for p in h.as_list()], ["a.jpg", "b.jpg"])

    # ---- 持久化：换个实例重新读盘
    h2 = WallpaperHistory(hpath)
    check("重开读得回来", [Path(p).name for p in h2.as_list()], ["a.jpg", "b.jpg"])
    check("落盘的是 JSON", json.loads(hpath.read_text(encoding="utf-8"))["version"], 1)

    # ---- 弹出：末尾是栈顶
    got = h2.pop_existing()
    check("弹出的是栈顶（最近一次被换掉的）", Path(got).name, "b.jpg")
    check("弹完长度减 1", len(h2), 1)
    check("弹出的项已经不在栈里", Path(h2.peek()).name, "a.jpg")
    check("弹出后立刻落盘",
          [Path(p).name for p in WallpaperHistory(hpath).as_list()], ["a.jpg"])

    # ---- 失效路径自动跳过
    ghost = tmp / "ghost.jpg"
    h2.push(str(ghost))                       # 先压一个不存在的
    h2.push(str(files["c"]))
    check("peek 会跳过已失效的栈项", Path(h2.peek()).name, "c.jpg")
    check("弹出时跳过失效项，直接拿到可用的那张",
          Path(h2.pop_existing()).name, "c.jpg")
    # 失效项只在"轮到它"时才被丢弃：它下面那些还没轮到的**可能仍然有效**，
    # 顺手清掉就等于把还能用的回退点丢了。
    check("失效项只在被顶到时才丢弃，不顺手清下面的",
          [Path(p).name for p in h2.as_list()], ["a.jpg", "ghost.jpg"])
    check("再弹一次：失效项被跳过丢弃，拿到它下面那张",
          Path(h2.pop_existing()).name, "a.jpg")
    check("这时失效项才被清掉", len(h2), 0)

    # ---- 全是失效项时回 None，且栈被清空
    h3 = WallpaperHistory(tmp / "history3.json")
    h3.push(str(tmp / "gone1.jpg"))
    h3.push(str(tmp / "gone2.jpg"))
    check("栈里全是已删除文件时回 None", h3.pop_existing(), None)
    check("失效项已被清干净", len(h3), 0)

    # ---- 上限
    h4 = WallpaperHistory(tmp / "history4.json")
    for i in range(MAX_ENTRIES + 5):
        h4.push(str(tmp / f"cap_{i}.jpg"))
    check("超出上限被截到 MAX_ENTRIES", len(h4), MAX_ENTRIES)
    check("丢的是最老的那几张", Path(h4.as_list()[0]).name, "cap_5.jpg")
    check("最新的那张还在栈顶",
          Path(h4.as_list()[-1]).name, f"cap_{MAX_ENTRIES + 4}.jpg")

    # ---- 坏文件不炸
    bad = tmp / "history_bad.json"
    bad.write_text("{ 这不是 json", encoding="utf-8")
    check("回退栈文件损坏时不抛异常", len(WallpaperHistory(bad)), 0)
    # 兼容"裸列表"格式，免得以后手改文件就废了
    bare = tmp / "history_bare.json"
    bare.write_text(json.dumps([str(files["a"])]), encoding="utf-8")
    check("裸列表格式也读得进来", len(WallpaperHistory(bare)), 1)

    check("clear 清空并落盘", (h4.clear(), len(WallpaperHistory(h4.path))), (None, 0))

    # ---- 配置键登记：路径必须落在 CONFIG_DIR 下（否则测试隔离就失效了）
    check("回退栈文件放在 CONFIG_DIR 下",
          WALLPAPER_HISTORY_PATH.parent == CONFIG_DIR, True)

    # ---- apply_wallpaper：压栈语义
    cfg = Config(tmp / "hist_cfg.json")
    cfg.set("fill_mode", "stretch")
    applied: list[tuple[str, str]] = []
    real_set = service_mod.set_wallpaper
    real_get = service_mod.get_current_wallpaper
    service_mod.set_wallpaper = lambda path, mode="fill": applied.append(
        (str(path), mode))
    try:
        cur = tmp / "current.jpg"
        cur.write_bytes(b"\xff\xd8\xff")
        h5 = WallpaperHistory(tmp / "history5.json")

        service_mod.get_current_wallpaper = lambda: str(cur)
        apply_wallpaper(files["a"], cfg, history=h5)
        check("设壁纸用的是配置里的填充方式", applied[-1][1], "stretch")
        # 回归：WallpaperHistory 定义了 __len__，**空栈是 falsy 的**。早先写成
        # `history or get_history()`，显式传进来的空栈会被悄悄换成全局单例，
        # 于是"压栈"压到了另一个对象上——传进来的 h5 永远是空的，回退不了。
        check("显式传入的空栈不会被换成全局单例（falsy 陷阱）", len(h5), 1)
        check("把被换掉的那张压进了回退栈", Path(h5.peek()).name, "current.jpg")

        # 目标 == 当前：桌面没变，不该产生回退点
        service_mod.get_current_wallpaper = lambda: str(files["a"])
        apply_wallpaper(files["a"], cfg, history=h5)
        check("目标就是当前这张时不压栈", len(h5), 1)

        # 读不到当前壁纸：照样能换，只是记不了回退点
        def _boom_read():
            raise OSError("模拟读注册表失败")

        service_mod.get_current_wallpaper = _boom_read
        apply_wallpaper(files["b"], cfg, history=h5)
        check("读不到当前壁纸时仍然把壁纸换掉了",
              Path(applied[-1][0]).name, "b.jpg")
        check("读不到当前壁纸时不压栈", len(h5), 1)

        # remember=False（回退自己走这条路）
        service_mod.get_current_wallpaper = lambda: str(cur)
        apply_wallpaper(files["a"], cfg, remember=False, history=h5)
        check("remember=False 不压栈", len(h5), 1)

        # 设壁纸失败：不能留下"假的上一次"
        def _boom_set(*_a, **_k):
            raise OSError("模拟设壁纸失败")

        service_mod.set_wallpaper = _boom_set
        ok = raises(lambda: apply_wallpaper(files["a"], cfg, history=h5), OSError)
        check("设壁纸失败会往上抛", ok, True)
        check("设壁纸失败时不压栈", len(h5), 1)
        service_mod.set_wallpaper = lambda path, mode="fill": applied.append(
            (str(path), mode))

        # ---- rollback_wallpaper
        service_mod.get_current_wallpaper = lambda: str(cur)
        h5.clear()
        check("栈空时回退回 None", rollback_wallpaper(cfg, history=h5), None)

        h5.push(str(files["a"]))
        stages: list[str] = []
        result = rollback_wallpaper(cfg, history=h5, on_stage=stages.append)
        check("回退返回了换回的那张", Path(result["path"]).name, "a.jpg")
        check("回退返回带文件名", result["filename"], "a.jpg")
        check("回退真的设了壁纸", Path(applied[-1][0]).name, "a.jpg")
        check("回退有阶段提示", len(stages), 1)
        check("回退把栈项弹掉了", len(h5), 0)
        check("回退自己不压栈（否则 A/B 来回弹跳）", len(h5), 0)

        # 连点两次：第二次必须说"没得退了"，而不是又换回原来那张
        check("再点一次回退回 None", rollback_wallpaper(cfg, history=h5), None)

        # ---- 本地图库降级也要能回退（_apply_local_fallback 走的是 apply_wallpaper）
        from app.service import _apply_local_fallback

        fallback_dir = tmp / "hist_fallback"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        fb = fallback_dir / "fb.jpg"
        fb.write_bytes(b"\xff\xd8\xff")
        fb_store = DownloadStore(tmp / "hist_fb_store.json")
        fb_store.upsert({"id": "fb", "path": str(fb), "filename": fb.name})

        reset_history_singleton()
        singleton = get_history()
        singleton.clear()
        service_mod.get_current_wallpaper = lambda: str(cur)
        check("本地图库降级能换成功",
              (_apply_local_fallback(cfg, fb_store) or {}).get("id"), "fb")
        check("本地图库降级也压了回退点（降级之后同样能退回原图）",
              Path(singleton.peek() or "").name, "current.jpg")
        singleton.clear()
    finally:
        service_mod.set_wallpaper = real_set
        service_mod.get_current_wallpaper = real_get
        reset_history_singleton()


# ============================================== 4e. 换回上一张（丢弃刚下的那张）
def test_discard(tmp: Path) -> None:
    """打分窗「换回上一张」：回退 + 丢文件 + 撤记录 + 记跳过。

    这段逻辑最容易出的事故是**删错东西**，所以这里全部用桩：`set_wallpaper` /
    `get_current_wallpaper` / `move_to_recycle_bin` 都换成内存里的假函数。
    跑单测不该动真实桌面，更不该往真实回收站里塞东西。
    （真·回收站由 `build/_probe_recycle.py` 单独验——那个脚本会真的丢一个文件进去，
    并检查 `$Recycle.Bin` 里的 `$R` 条目数 +1。）

    要钉死的几条：
        · 栈空 → **什么都不做**，尤其不能删文件（否则桌面指向一个不存在的路径）；
        · 复用本地已有文件的那次（`fresh_download=False`）**不删**——那是图库里的
          老成员，不是这次产生的垃圾；
        · 回收站失败时**记录必须留着**，否则文件在盘上、库里没它，下次会被当成
          新图重新下一份；
        · 保存目录外的文件一个字节都不许动（`FOF_ALLOWUNDO` 在网络盘上是永久删除）。
    """
    print("\n=== 4e. 换回上一张（丢弃这张）===")
    import app.service as service_mod
    from app.service import _inside_save_dir, discard_wallpaper, download_wallpaper
    from app.tools.fakes import FakeDownloader, make_item
    from app.wallpaper_history import WallpaperHistory, reset_history_singleton

    # ---------------------------------------------------------- 路径护栏
    root = tmp / "guard_root"
    (root / "nature").mkdir(parents=True, exist_ok=True)
    check("保存目录底下的文件算在里面",
          _inside_save_dir(root / "nature" / "a.jpg", root), True)
    check("保存目录本身不算（判据要和函数名一致）",
          _inside_save_dir(root, root), False)
    check("同名前缀的兄弟目录不算在里面",
          _inside_save_dir(tmp / "guard_root2" / "a.jpg", root), False)
    check("目录外的文件不算", _inside_save_dir(tmp / "elsewhere.jpg", root), False)
    check("大小写不同仍认作在里面",
          _inside_save_dir(Path(str(root).upper()) / "a.jpg", root), True)

    # ---------------------------------------------------------- 场景 + 桩
    save_dir = tmp / "discard_lib"
    save_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(tmp / "discard_cfg.json")
    cfg.set("save_dir", str(save_dir))
    store = DownloadStore(tmp / "discard_store.json")
    prefs = PreferenceStore(tmp / "discard_prefs.json")

    prev_wall = tmp / "上一张.jpg"
    prev_wall.write_bytes(b"\xff\xd8\xff")

    applied: list[str] = []
    recycled: list[str] = []
    recycle_ok = [True]

    def _stub_set(path, mode="fill"):
        applied.append(str(path))

    real = (service_mod.set_wallpaper, service_mod.get_current_wallpaper,
            service_mod.move_to_recycle_bin)
    service_mod.set_wallpaper = _stub_set
    service_mod.get_current_wallpaper = lambda: str(prev_wall)

    def _stub_recycle(path):
        """假回收站：记一笔 + 真把文件删掉（真实现是移进回收站，效果一样：
        文件从原处消失）。返回 recycle_ok，好让"回收站失败"那条分支也测得到。"""
        recycled.append(str(path))
        if not recycle_ok[0]:
            return False
        Path(path).unlink(missing_ok=True)
        return True

    service_mod.move_to_recycle_bin = _stub_recycle
    try:
        # ------------------------------------------ download_wallpaper 的两个动作标记
        rec0 = download_wallpaper(make_item("d0"), "nature", cfg, FakeDownloader(),
                                  store, apply=False)
        check("仅下载时 applied=False（没动过桌面）", rec0["applied"], False)
        check("仅下载时 fresh_download=True（确实是新下的）",
              rec0["fresh_download"], True)
        check("applied 不落盘（和 fresh_download 同类）",
              "applied" in store.get("d0"), False)
        check("仅下载不会去动桌面", applied, [])

        rec = download_wallpaper(make_item("d1"), "nature", cfg, FakeDownloader(),
                                 store, apply=True)
        check("设为壁纸时 applied=True", rec["applied"], True)
        check("设为壁纸真的调了 set_wallpaper",
              [Path(p).name for p in applied], [Path(rec["path"]).name])
        target = Path(rec["path"])
        check("文件落在保存目录里", _inside_save_dir(target, save_dir), True)
        check("文件真的在盘上", target.is_file(), True)

        h = WallpaperHistory(tmp / "discard_h.json")
        h.push(str(prev_wall))
        n_applied, n_recycled, n_skip = len(applied), len(recycled), prefs.skip_count

        # ---------------------------------------------------------- 正常一次
        out = discard_wallpaper(rec, cfg, history=h, store=store, prefs=prefs)
        check("回退成功", out["rolled_back"], True)
        check("回退到的是上一张", Path(out["path"]).name, "上一张.jpg")
        check("桌面被换回去了", Path(applied[-1]).name, "上一张.jpg")
        check("多换了一次桌面", len(applied), n_applied + 1)
        check("刚下的那张进了回收站",
              [Path(p).name for p in recycled[n_recycled:]], [target.name])
        check("文件不在盘上了", target.is_file(), False)
        check("记录从图库里撤掉了", store.get("d1"), None)
        check("返回里说记录撤掉了", out["removed_record"], True)
        check("返回里说文件进回收站了", out["recycled"], True)
        check("返回里带了回收站文件名", out["recycled_name"], target.name)
        check("回退栈被弹掉了", len(h), 0)
        # 「换回上一张」在 2026-09-24 之前记的是一次「跳过」（NEUTRAL、不写明细），
        # 现在改成记一条**弱负反馈**（`rejected`）：它是"我看了、明确不要"，
        # 比"我没空看"信息量大得多（见 docs/fixed-defects.md 的 D5）。
        check("skip_count 不动（它不是「跳过」）", prefs.skip_count - n_skip, 0)
        check("写进评分明细了", len(prefs.ratings), 1)
        check("明细标了 rejected", prefs.ratings[-1]["rejected"], True)
        check("分数是 REJECT_SCORE（偏低但**不是** 0 分，免得连坐无辜标签）",
              prefs.ratings[-1]["total"], REJECT_SCORE)

        # ------------------------------------------ 复用本地已有文件：回退但不删
        h.push(str(prev_wall))
        rec2 = download_wallpaper(make_item("d0"), "nature", cfg, FakeDownloader(),
                                  store, apply=True)
        check("复用已有文件时 fresh_download=False", rec2["fresh_download"], False)
        check("复用已有文件时 applied=True（桌面确实动了）", rec2["applied"], True)
        d0_path = Path(rec2["path"])
        check("d0 的文件还在（复用，没重下）", d0_path.is_file(), True)
        n_recycled, n_skip, n_ratings = (len(recycled), prefs.skip_count,
                                        len(prefs.ratings))
        out2 = discard_wallpaper(rec2, cfg, history=h, store=store, prefs=prefs)
        check("复用的情况照样回退", out2["rolled_back"], True)
        check("复用的情况**不删文件**（那是图库里的老成员）",
              len(recycled), n_recycled)
        check("文件还在盘上", d0_path.is_file(), True)
        check("记录也留着（不是这次产生的）", store.get("d0") is not None, True)
        check("返回里说没删文件", out2["recycled"], False)
        check("复用的情况同样记一条 rejected 样本（跟删不删文件无关）",
              (prefs.skip_count - n_skip, len(prefs.ratings) - n_ratings), (0, 1))

        # ------------------------------------------ 回收站失败：记录必须留着
        rec3 = download_wallpaper(make_item("d2"), "nature", cfg, FakeDownloader(),
                                  store, apply=True)
        p3 = Path(rec3["path"])
        h.push(str(prev_wall))
        recycle_ok[0] = False
        out3 = discard_wallpaper(rec3, cfg, history=h, store=store, prefs=prefs)
        check("回收站失败仍然回退了桌面", out3["rolled_back"], True)
        check("返回里说没进回收站", out3["recycled"], False)
        check("文件还在盘上", p3.is_file(), True)
        check("记录**没有**被撤（否则文件成孤儿，下次会被当成新图重下一份）",
              store.get("d2") is not None, True)
        check("返回里说记录没撤", out3["removed_record"], False)
        recycle_ok[0] = True

        # ------------------------------------------ 保存目录外的文件一个都不许动
        outside = tmp / "别处的图.jpg"
        outside.write_bytes(b"\xff\xd8\xff")
        h.push(str(prev_wall))
        n_recycled = len(recycled)
        out4 = discard_wallpaper(
            {"id": "d3", "path": str(outside), "fresh_download": True,
             "applied": True},
            cfg, history=h, store=store, prefs=prefs)
        check("保存目录外的文件不删", len(recycled), n_recycled)
        check("保存目录外的文件还在", outside.is_file(), True)
        check("护栏只管删文件，桌面照样回退", out4["rolled_back"], True)

        # ------------------------------------------ 要丢的和要换回的是同一张
        same = save_dir / "同一张.jpg"
        same.write_bytes(b"\xff\xd8\xff")
        h2 = WallpaperHistory(tmp / "discard_h2.json")
        h2.push(str(same))
        n_recycled = len(recycled)
        out5 = discard_wallpaper(
            {"id": "d4", "path": str(same), "fresh_download": True, "applied": True},
            cfg, history=h2, store=store, prefs=prefs)
        check("要丢的和要换回的是同一张时不删", len(recycled), n_recycled)
        check("那张文件还在（宁可留个多余文件，也不能删桌面指着的那张）",
              same.is_file(), True)
        check("这种情况也算回退成功", out5["rolled_back"], True)

        # ------------------------------------------ 回退栈空：什么都不做
        rec6 = download_wallpaper(make_item("d5"), "nature", cfg, FakeDownloader(),
                                  store, apply=True)
        p6 = Path(rec6["path"])
        h3 = WallpaperHistory(tmp / "discard_h3.json")
        n_applied, n_recycled, n_skip = len(applied), len(recycled), prefs.skip_count
        out6 = discard_wallpaper(rec6, cfg, history=h3, store=store, prefs=prefs)
        check("栈空时不回退", out6["rolled_back"], False)
        check("栈空时不动桌面", len(applied), n_applied)
        check("栈空时不删文件", len(recycled), n_recycled)
        check("栈空时文件还在", p6.is_file(), True)
        check("栈空时记录还在", store.get("d5") is not None, True)
        check("栈空时不记跳过（什么都没发生）", prefs.skip_count - n_skip, 0)

        # ------------------------------------------ 设壁纸失败：不往外抛
        def _boom_set(*_a, **_k):
            raise OSError("模拟设壁纸失败")

        service_mod.set_wallpaper = _boom_set
        h4 = WallpaperHistory(tmp / "discard_h4.json")
        h4.push(str(prev_wall))
        n_recycled = len(recycled)
        out7 = discard_wallpaper(
            {"id": "d6", "path": str(prev_wall), "fresh_download": True,
             "applied": True},
            cfg, history=h4, store=store, prefs=prefs)
        check("设壁纸失败时不算回退成功（而且没往外抛异常）",
              out7["rolled_back"], False)
        check("设壁纸失败时也没删文件", len(recycled), n_recycled)
        service_mod.set_wallpaper = _stub_set

        # ------------------------------------------ 顺手确认它确实参与回退栈
        reset_history_singleton()
        from app.wallpaper_history import get_history
        singleton = get_history()
        singleton.clear()
        download_wallpaper(make_item("d7"), "nature", cfg, FakeDownloader(),
                           store, apply=True)
        check("download_wallpaper(apply=True) 会把被换掉的那张压进全局回退栈",
              Path(singleton.peek() or "").name, "上一张.jpg")

        # ------------------------------------------ 打分窗该不该给这个按钮
        # `_can_use_previous` 是纯函数（只读回退栈，不碰 Tk），所以在这儿测。
        from app.ui.rating import _can_use_previous

        check("「仅下载」不给按钮（桌面压根没变，点了会退到更早的某一张）",
              _can_use_previous({"applied": False}), False)
        check("没有 applied 字段（老记录 / 本地图库降级）也按不给处理",
              _can_use_previous({}), False)
        singleton.clear()
        check("动过桌面但回退栈空 → 不给",
              _can_use_previous({"applied": True}), False)
        singleton.push(str(prev_wall))
        check("动过桌面 + 栈里有可用的 → 给",
              _can_use_previous({"applied": True}), True)
        singleton.clear()
        singleton.push(str(tmp / "早就删掉的.jpg"))
        check("栈里只剩已失效的路径 → 不给（peek 会跳过它们）",
              _can_use_previous({"applied": True}), False)
    finally:
        (service_mod.set_wallpaper, service_mod.get_current_wallpaper,
         service_mod.move_to_recycle_bin) = real
        reset_history_singleton()


# ====================================================== 4f. 历史页单元格取值
def _does_raise(fn, *args) -> bool:
    """调一下，看炸不炸。用来批量确认「脏数据不会把界面带崩」。"""
    try:
        fn(*args)
    except Exception:      # noqa: BLE001 - 这里只关心"炸没炸"
        return True
    return False


def test_history_cells() -> None:
    """历史页每列的取值规则（纯函数，不用开窗口）。

    为什么值得单测：表格里的东西肉眼很难核。10 列排下去，只要有一处错位
    （"作者"格里显示点赞数）**不会报任何错**，只有人一行行看才发现得了。
    这里把每一格的取值钉死，界面那层（`feature_test.py`）只管"接上了没"。
    """
    print("\n=== 4f. 历史页单元格取值 ===")
    from app.config import DEFAULT_CONFIG
    from app.ui.history_tab import (
        CATEGORY_LABELS,
        CELL_FMT,
        COLUMN_KEYS,
        COLUMNS,
        DASH,
        SORT_VALUE,
        format_tag_list,
        group_row_values,
        row_values,
        tag_names,
    )

    check("列顺序（用户定稿）", list(COLUMN_KEYS),
          ["time", "rating", "keyword", "resolution", "size", "uploader",
           "favorites", "views", "category", "tags", "filename"])
    # 默认窗口宽度下 11 列必须塞得下——塞不下用户就得横向滚动才能看到「文件」列，
    # 而"内容看不见"这件事在 Treeview 里没有任何提示（只有一条不显眼的滚动条）。
    # 加列的时候这条会立刻拦下来。
    _win_w = int(DEFAULT_CONFIG["window"]["w"])
    _chrome = 12 * 2 + 20          # 左右留白 + 竖向滚动条
    check(f"默认窗口宽 {_win_w} 下 11 列塞得下（不用横向滚动）",
          sum(c[2] for c in COLUMNS) + 108 <= _win_w - _chrome, True)
    check("每个列 key 都有取值函数",
          [k for k in COLUMN_KEYS if k not in CELL_FMT], [])
    check("取值函数表里没有多余项",
          [k for k in CELL_FMT if k not in COLUMN_KEYS], [])
    check("标签列不给排序", "tags" in SORT_VALUE, False)
    check("可排序列 = 除标签外的全部",
          sorted(SORT_VALUE), sorted(k for k in COLUMN_KEYS if k != "tags"))

    full = {
        "id": "p", "added_at": "2026-09-20T10:00:00", "keyword": "forest",
        "resolution": "3840x2160", "file_size": 1048576,
        "uploader": "someone", "favorites": 1234, "views": 98765,
        "category": "anime", "tags": ["a", "b", "c"],
        "filename": "f.jpg", "path": "X:/f.jpg",
    }
    vals = row_values(full, exists=True)
    check("一行格数 == 列数（改列不会漏改行）", len(vals), len(COLUMN_KEYS))
    check("时间格", vals[0], "2026-09-20 10:00")
    check("评分格：没打过分显示占位符", vals[1], DASH)
    check("关键词格", vals[2], "forest")
    check("分辨率格", vals[3], "3840x2160")
    check("大小格", vals[4], "1.00 MB")
    check("作者格", vals[5], "someone")
    check("点赞格带千分位", vals[6], "1,234")
    check("浏览格带千分位", vals[7], "98,765")
    check("分类格翻成中文", vals[8], "动漫")
    check("标签格只显示个数", vals[9], "3 个标签")
    check("文件格", vals[10], "f.jpg")
    check("文件丢了会标出来", row_values(full, exists=False)[10], "[已丢失] f.jpg")
    check("评分格显示分数", row_values({"id": "r", "_rating": {"total": 8.0}},
                                       exists=True)[1], "8")
    check("满分评分格带星标", row_values({"id": "r", "_rating": {"total": 10.0}},
                                         exists=True)[1], "10 ★")

    check("缺字段一律显示占位符", list(row_values({"id": "e"}, exists=True)),
          [DASH] * len(COLUMN_KEYS))
    check("占位符是全角破折号", DASH, "—")

    # 计数列：**"0 个赞"和"不知道几个赞"必须分开**
    check("favorites=0 显示 0", row_values({"favorites": 0}, exists=True)[6], "0")
    check("views 缺字段显示占位符（老记录没存过）",
          row_values({"favorites": 0}, exists=True)[7], DASH)
    check("views=0 也显示 0", row_values({"views": 0}, exists=True)[7], "0")
    check("计数支持字符串数字", row_values({"views": "1234"}, exists=True)[7], "1,234")
    check("计数是垃圾值时当 0", row_values({"views": "很多"}, exists=True)[7], "0")

    # 标签列
    check("tags 是脏数据（字符串）时不当成列表遍历",
          row_values({"tags": "nature"}, exists=True)[9], DASH)
    check("tags 里混空串只算有内容的",
          row_values({"tags": ["a", "", None, "  "]}, exists=True)[9], "1 个标签")
    check("tags 是空列表显示占位符",
          row_values({"tags": []}, exists=True)[9], DASH)

    # 提示框里的标签列表：分隔符用顿号（标签本身可能含逗号），**后面跟一个空格**
    # ——Tk 的 wraplength 只在空白处折行，不加空格会从词中间硬断（实测
    # `locks、wo` / `od、apples`）。
    check("标签名提取：剔掉空串和 None", tag_names(["a", "", None, "  ", "b"]), ["a", "b"])
    check("标签名提取：两边去空白", tag_names(["  a  "]), ["a"])
    check("标签名提取：不是列表时给空列表", tag_names("nature"), [])
    check("标签名提取：数字也当字符串", tag_names([1, 2]), ["1", "2"])
    check("标签列表用顿号连接", format_tag_list(["a", "b"]), "a、 b")
    check("标签列表分隔符后确实有空格", "、 " in format_tag_list(["a", "b"]), True)
    check("标签列表只有一项时没有分隔符", format_tag_list(["a"]), "a")
    check("标签列表为空时是空串", format_tag_list([]), "")
    check("标签个数用 tag_names 数（跟提示里的数一致）",
          row_values({"tags": ["a", "", "b"]}, exists=True)[9],
          f"{len(tag_names(['a', '', 'b']))} 个标签")

    # 分类列
    check("分类三个都在", sorted(CATEGORY_LABELS), ["anime", "general", "people"])
    check("分类大小写都认", row_values({"category": "ANIME"}, exists=True)[8], "动漫")
    check("认不出来的分类原样显示（别吞掉新分类）",
          row_values({"category": "space"}, exists=True)[8], "space")
    check("分类两边有空格也认",
          row_values({"category": " anime "}, exists=True)[8], "动漫")

    # 文件列
    check("没有 filename 时退回 path 的文件名",
          row_values({"path": "D:/x/y/z.png"}, exists=True)[10], "z.png")
    check("连 path 都没有时显示占位符",
          row_values({"id": "e"}, exists=True)[10], DASH)

    # ---------------------------------------------------------------- 分组行
    gvals = group_row_values([{"file_size": 1048576}, {"file_size": 1048576}],
                             "▾ forest")
    check("分组行格数 == 列数", len(gvals), len(COLUMN_KEYS))
    check("分组行条数格", gvals[0], "共 2 张")
    check("分组行关键词格", gvals[2], "▾ forest")
    check("分组行总大小格", gvals[4], "2.0 MB")
    check("分组行其余格留空（聚合值语义有歧义，不给数）",
          [gvals[i] for i in (1, 3, 5, 6, 7, 8, 9, 10)], [""] * 8)
    check("空组也不炸", group_row_values([], "▾ x")[4], "0.0 MB")

    # ---------------------------------------------------------------- 排序取值
    check("按点赞排（数字，不是字符串）",
          SORT_VALUE["favorites"]({"favorites": 9}) < SORT_VALUE["favorites"]({"favorites": 10}),
          True)
    check("没有点赞时沉底", SORT_VALUE["favorites"]({}), None)
    check("点赞是 0 也沉底（0 和没有一样没意义）",
          SORT_VALUE["favorites"]({"favorites": 0}), None)
    check("按作者排忽略大小写",
          SORT_VALUE["uploader"]({"uploader": "Bob"}), "bob")
    check("没有作者时沉底", SORT_VALUE["uploader"]({}), None)
    check("按浏览排", SORT_VALUE["views"]({"views": 12}), 12)
    check("按分类排", SORT_VALUE["category"]({"category": "Anime"}), "anime")
    check("按文件排忽略大小写",
          SORT_VALUE["filename"]({"filename": "A.jpg"}), "a.jpg")
    # 排序取值返回 None 表示"这条没这个字段"，由 _sorted 统一沉底
    check("所有排序取值对空记录都不抛异常",
          [k for k, fn in SORT_VALUE.items() if _does_raise(fn, {})], [])
    check("所有单元格取值对空记录都不抛异常",
          [k for k, fn in CELL_FMT.items() if _does_raise(fn, {}, True)], [])


# ============================================================== 4g. 命令行参数
def test_cli_args() -> None:
    """命令行开关的互斥关系（`--random` / `--rollback`）。

    只测"解析结果"，不跑 `main()`——后者会真的开窗口或连网。
    """
    print("\n=== 4g. 命令行参数 ===")
    from app.main import build_parser

    parser = build_parser()
    check("--random 解析成 random", parser.parse_args(["--random"]).random, True)
    check("--rollback 解析成 rollback",
          parser.parse_args(["--rollback"]).rollback, True)
    check("不带参数时两个开关都是关的",
          (parser.parse_args([]).random, parser.parse_args([]).rollback),
          (False, False))
    check("--silent 对两个模式都通用",
          (parser.parse_args(["--rollback", "--silent"]).silent,
           parser.parse_args(["--random", "--silent"]).silent), (True, True))
    check("--keyword 默认是 None",
          parser.parse_args(["--random"]).keyword, None)

    # 互斥：同时给两个，先跑哪个都是错的，所以直接报参数错（退出码 2）。
    # 顺带把 argparse 的用法输出咽掉，别把测试输出刷花。
    import io
    with contextlib.redirect_stderr(io.StringIO()):
        ok = raises(lambda: parser.parse_args(["--random", "--rollback"]), SystemExit)
    check("--random 与 --rollback 互斥", ok, True)


def test_context_menu_command() -> None:
    """桌面右键菜单注册的两条命令行，`--silent` 的取舍是**相反**的。

    * **「随机换一张壁纸」不能带 `--silent`**（2026-09-23 修）。`--silent` 的语义是
      "全程不打扰"，它在 `_maybe_prompt_rating()` 开头直接 return —— 带上之后壁纸照换、
      打分窗永远不弹，用户看到的是"换了却没法打分"，像是打分功能坏了。
      而右键菜单恰恰是人坐在电脑前主动点的场景，必须弹。
    * **「换回上一张壁纸」必须带 `--silent`**（2026-09-24 加）。它不产生任何新东西，
      `run_rollback()` 本来就不弹打分窗；`--silent` 在这里只影响"失败时弹不弹错误框"。

    这两条断言存在的意义是：它是**字符串拼装**的决定，改错了不会有任何报错，
    只有真去点右键菜单才发现。锁住它比写注释管用。
    """
    print("\n=== 4h. 右键菜单注册命令 ===")
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parents[0] / "install_context_menu.py"
    text = src.read_text(encoding="utf-8")
    # 取 `cmd_xxx = f'...'` 那一行的字面量。**别用 `[^'"]*` 去否定引号字符** ——
    # 那行字面量本身就含 `"`（`f'"{exe}" --random'`），排除引号会导致匹配不到，
    # 断言于是永远报"找不到那一行"（第一次写就踩了，靠这条断言自己抓出来的）。
    m_random = re.search(r"cmd_random\s*=\s*f['\"](.*?)['\"]\s*$", text, re.M)
    m_rollback = re.search(r"cmd_rollback\s*=\s*f['\"](.*?)['\"]\s*$", text, re.M)
    check("能找到「随机换一张」的命令行", m_random is not None, True)
    check("能找到「换回上一张」的命令行", m_rollback is not None, True)
    if m_random:
        check("「随机换一张」确实是 --random", "--random" in m_random.group(1), True)
        check("「随机换一张」不带 --silent（带了打分窗永不弹）",
              "--silent" in m_random.group(1), False)
    if m_rollback:
        check("「换回上一张」确实是 --rollback",
              "--rollback" in m_rollback.group(1), True)
        check("「换回上一张」带 --silent（它不该弹任何框）",
              "--silent" in m_rollback.group(1), True)

    # 卸载必须按 MENU_ENTRIES 逐个删：写死某一个的话，加了新菜单项之后会留下一棵
    # 没人管的子树（用户以为卸干净了，右键菜单里还挂着一条会执行旧 exe 的项）。
    from app.tools.install_context_menu import MENU_ENTRIES, _key_path, menu_items
    names = [name for name, _text in MENU_ENTRIES]
    check("菜单项清单里有「随机换一张」", "WallhavenRandom" in names, True)
    check("菜单项清单里有「换回上一张」", "WallhavenRollback" in names, True)
    check("卸载循环用的是 MENU_ENTRIES", "for name, text in MENU_ENTRIES" in text, True)
    built = menu_items(Path("C:/x/a.exe"))
    check("menu_items 给每项都拼了命令行",
          [len(cmd) > 0 for _n, _t, cmd in built], [True, True])
    check("两条命令指向同一个 exe",
          all('"C:\\x\\a.exe"' in cmd or '"C:/x/a.exe"' in cmd
              for _n, _t, cmd in built), True)
    check("--user 时子键前面多一层 Software\\Classes",
          _key_path("WallhavenRollback", user=True).startswith("Software\\Classes\\"), True)
    check("不加 --user 时直接挂 DesktopBackground\\shell",
          _key_path("WallhavenRollback", user=False).startswith("DesktopBackground\\shell\\"),
          True)


# ============================================================== 5. exe 版本资源
def test_version_file() -> None:
    """打包时写进 exe 的版本资源，内容是照着 APP_VERSION 生成的。"""
    print("\n=== 5. exe 版本资源 ===")
    from app.tools.make_version_file import build_text, version_quad

    check("标准三段版本", version_quad("2.0.0"), (2, 0, 0, 0))
    check("四段版本原样保留", version_quad("1.2.3.4"), (1, 2, 3, 4))
    check("两段补零", version_quad("2.1"), (2, 1, 0, 0))
    check("带后缀的按数字部分算", version_quad("2.0.0-beta"), (2, 0, 0, 0))
    check("空串不炸", version_quad(""), (0, 0, 0, 0))
    check("全是字母不炸", version_quad("a.b.c"), (0, 0, 0, 0))
    check("超过四段只取前四段", version_quad("1.2.3.4.5"), (1, 2, 3, 4))

    text = build_text()
    check("版本号写进去了", f"'{APP_VERSION}'" in text, True)
    check("固定版本号写进去了", "(2, 0, 0, 0)" in text or
          f"({', '.join(str(n) for n in version_quad(APP_VERSION))})" in text, True)
    check("产品名写进去了", f"'{APP_NAME}'" in text, True)
    check("生成的是 VSVersionInfo", text.count("VSVersionInfo("), 1)
    check("括号配平（语法层面的最低保证）",
          text.count("(") - text.count(")"), 0)
    check("没有漏掉的占位符", "{" in text or "}" in text, False)
    for key in ("FileVersion", "ProductVersion", "ProductName", "OriginalFilename"):
        check(f"包含 {key}", key in text, True)


# ========================================================== 6. 预览面板纯函数
def test_preview_pane() -> None:
    """预览面板从 `search_tab.py` 拆出来之后，终于能这样测的两个函数。

    这是拆类的主要收益：`meta_text()` 和 `decode_bytes_obj()` 以前埋在
    `SearchTab` 里，想测就得开窗口、走完整条异步链路；现在它们只是两个
    收 dict / 收 bytes 的纯函数，这里一秒就能覆盖掉各种边角输入。
    """
    print("\n=== 6. 预览面板纯函数 ===")
    import io

    from PIL import Image

    import app.ui.preview_pane as pp
    from app.tools.fakes import jpeg_bytes, make_item, png_bytes

    # ---------------------------------------------------------- meta_text
    item = make_item("abc12345", resolution="3840x2160", category="general",
                     file_size=2 * 1024 * 1024, colors=["#111111", "#222222"],
                     favorites=42)
    lines = pp.meta_text(item).splitlines()
    check("有配色时是三行", len(lines), 3)
    check("分类翻了中文", "分类：通用" in lines[0], True)
    check("纯净度在里面", "纯净度：sfw" in lines[0], True)
    check("比例在里面", "比例：16x9" in lines[0], True)
    check("收藏数在里面", "收藏：42" in lines[1], True)
    check("浏览数在里面", "浏览：1000" in lines[1], True)
    check("体积按 MB 显示", "体积：2.00 MB" in lines[1], True)
    check("配色行", lines[2], "配色：#111111  #222222")

    check("没有配色就两行",
          len(pp.meta_text(make_item("x", colors=[])).splitlines()), 2)
    check("配色最多列 5 个",
          pp.meta_text(make_item("x", colors=["#1", "#2", "#3", "#4", "#5", "#6"])
                       ).splitlines()[2], "配色：#1  #2  #3  #4  #5")
    check("认不出的分类原样显示",
          "分类：weird" in pp.meta_text(make_item("x", category="weird")), True)
    check("没有分类显示破折号",
          "分类：—" in pp.meta_text({"id": "x"}), True)
    check("没有 file_size 不炸",
          "体积：0.00 MB" in pp.meta_text({"id": "x"}), True)
    check("file_size 是 None 也不炸",
          "体积：0.00 MB" in pp.meta_text({"id": "x", "file_size": None}), True)
    check("缺 favorites / views 时按 0 算",
          "收藏：0　浏览：0" in pp.meta_text({"id": "x"}), True)
    check("非字符串的配色值也能拼",
          pp.meta_text({"id": "x", "colors": [1, 2]}).splitlines()[2], "配色：1  2")

    # -------------------------------------------------- decode_bytes_obj
    img, over = pp.decode_bytes_obj(jpeg_bytes(40, 30, (10, 20, 30)))
    check("解码出正确的尺寸", img.size, (40, 30))
    check("没超上限就不标记", over, False)
    check("模式规整成 RGB", img.mode, "RGB")

    img, over = pp.decode_bytes_obj(png_bytes(24, 16))
    check("PNG 也能解", img.size, (24, 16))
    check("PNG 没超上限", over, False)

    buf = io.BytesIO()
    Image.new("L", (12, 12), 128).save(buf, format="PNG")
    img, _ = pp.decode_bytes_obj(buf.getvalue())
    check("单通道（L）被转成 RGB", img.mode, "RGB")   # tkinter 只认 RGB/RGBA

    # 像素上限：把上限临时压到 100，不然得现造一张 16MP 的图（又慢又占内存）。
    # 上限是函数里每次现读的模块级常量，所以改它立刻生效。
    old_limit = pp.FULL_PREVIEW_MAX_PIXELS
    pp.FULL_PREVIEW_MAX_PIXELS = 100
    try:
        img, over = pp.decode_bytes_obj(png_bytes(40, 40))     # 1600 像素
        check("超限的会被标记", over, True)
        check("PNG 缩到上限以内", img.width * img.height <= 100, True)
        check("PNG 宽高比没跑偏", img.size, (10, 10))

        img, over = pp.decode_bytes_obj(jpeg_bytes(40, 40))
        check("JPEG 走 draft 后也在上限内", img.width * img.height <= 100, True)
        check("JPEG 也标记为超限", over, True)

        img, over = pp.decode_bytes_obj(jpeg_bytes(8, 8))      # 64 像素
        check("没超限的图不动它", img.size, (8, 8))
        check("没超限时标记为 False", over, False)
    finally:
        pp.FULL_PREVIEW_MAX_PIXELS = old_limit
    check("上限已还原", pp.FULL_PREVIEW_MAX_PIXELS, old_limit)


# ================================================== 7. 断点续传用到的纯函数
def test_download_helpers(tmp: Path) -> None:
    """断点续传那几个纯函数：临时文件名、清理、从响应头算总长。"""
    print("\n=== 7. 下载续传的纯函数 ===")
    from app.images import (
        _expected_total,
        _part_path,
        _prune_stale_parts,
        _total_from_content_range,
    )

    dest = tmp / "dl" / "wall.jpg"
    dest.parent.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- _part_path
    a = _part_path(dest, "http://img/a.jpg")
    check("同一个地址每次算出来一样", _part_path(dest, "http://img/a.jpg"), a)
    check("换个地址就是另一个文件", a == _part_path(dest, "http://img/b.jpg"), False)
    check("就放在目标文件旁边", a.parent, dest.parent)
    check("保留原文件名（人一眼看得出是谁的）", a.name.startswith("wall.jpg."), True)
    check("以 .part 结尾", a.name.endswith(".part"), True)
    check("后缀是 .part，不会被当成真正的图片", a.suffix, ".part")

    # --------------------------------------------------- _prune_stale_parts
    stale = _part_path(dest, "http://img/old.jpg")
    stale.write_bytes(b"x" * 10)
    keep = _part_path(dest, "http://img/a.jpg")
    keep.write_bytes(b"y" * 10)
    other = dest.parent / "别的图.jpg.abc.part"
    other.write_bytes(b"z")
    _prune_stale_parts(dest, keep=keep)
    check("别的地址留下的 .part 被清掉", stale.exists(), False)
    check("这次要用的那个留着", keep.exists(), True)
    check("别的目标文件的 .part 不误伤", other.exists(), True)

    # --------------------------------------------- _total_from_content_range
    check("从 start-end/total 取总长",
          _total_from_content_range("bytes 100-999/1000"), 1000)
    check("416 的写法（* 占位）也能取",
          _total_from_content_range("bytes */1000"), 1000)
    check("没有斜杠取不到", _total_from_content_range("bytes 0-99"), None)
    check("总长位置是 * 时取不到", _total_from_content_range("bytes 0-99/*"), None)
    check("None 取不到", _total_from_content_range(None), None)
    check("空串取不到", _total_from_content_range(""), None)

    # ------------------------------------------------------- _expected_total
    class _R:
        def __init__(self, status: int, headers: dict) -> None:
            self.status_code = status
            self.headers = headers

    check("206：总长直接来自 Content-Range",
          _expected_total(_R(206, {"Content-Range": "bytes 100-999/1000"}), 100), 1000)
    check("206 没有 Content-Range 时用 start+Content-Length",
          _expected_total(_R(206, {"Content-Length": "900"}), 100), 1000)
    check("200：Content-Length 就是全长",
          _expected_total(_R(200, {"Content-Length": "1000"}), 0), 1000)
    check("拿不到长度就返回 0（进度条只显示已下字节）",
          _expected_total(_R(200, {}), 0), 0)
    check("Content-Length 是垃圾值时也返回 0",
          _expected_total(_R(200, {"Content-Length": "稍等"}), 0), 0)


def test_prefs(tmp: Path) -> None:
    """偏好学习：EWMA、时间衰减、tag 归类、IDF、softmax、封顶、持久化。"""
    print("\n[prefs] 偏好学习")

    cfg = Config(tmp / "prefs_cfg.json")
    p = PrefParams(cfg)

    # ---------------------------------------------------------- 配置兜底
    check("默认 alpha", p.alpha, 0.30)
    check("默认温度", p.temp, 2.0)
    check("默认地板概率", p.floor, 0.03)
    check("五个维度权重取自配置", p.weights(), (0.30, 0.25, 0.15, 0.20, 0.10))

    bad = Config(tmp / "prefs_bad.json")
    bad.set("pref_alpha", "不是数字")
    bad.set("pref_temp", 0)                 # 会被夹到下限 0.1
    bad.set("pref_floor", 999)              # 会被夹到上限 0.25
    bp = PrefParams(bad)
    check("alpha 坏值回默认", bp.alpha, 0.30)
    check("温度被夹到下限", bp.temp, 0.1)
    check("地板被夹到上限", bp.floor, 0.25)

    inf = Config(tmp / "prefs_inf.json")
    inf.set("pref_alpha", float("inf"))
    check("inf 回默认（否则后续会算出 nan 概率）", PrefParams(inf).alpha, 0.30)

    # ---------------------------------------------------------- EWMA
    s = Stat()
    check("初始为中性分", s.avg, NEUTRAL)
    s.update(10.0, 1.0, alpha=1.0)
    check("alpha=1 时直接变成评分", s.avg, 10.0)
    s2 = Stat()
    s2.update(10.0, 1.0, alpha=0.5)
    check("alpha=0.5 时走一半", s2.avg, 7.5)
    s2.update(0.0, 1.0, alpha=0.5)
    check("再来一次 0 分", s2.avg, 3.75)

    s3 = Stat()
    s3.update(10.0, 0.0)
    check("权重 0 不更新", s3.avg, NEUTRAL)
    check("权重 0 不计样本", s3.raw_count, 0)

    s4 = Stat()
    s4.update(10.0, 0.5, alpha=0.4)
    check("权重压低有效学习率（0.4*0.5=0.2）", s4.avg, NEUTRAL + 0.2 * 5.0)
    check("加权样本数", s4.count, 0.5)
    check("原始次数照常 +1", s4.raw_count, 1)

    s5 = Stat()
    s5.update(999, 1.0, alpha=1.0)
    check("评分被夹到 10", s5.avg, 10.0)
    s5.update(-5, 1.0, alpha=1.0)
    check("评分被夹到 0", s5.avg, 0.0)

    # ---------------------------------------------------------- 时间衰减
    from datetime import timedelta
    now = datetime.now()
    dec = Stat(avg=9.0, count=5.0, raw_count=5,
               updated_at=(now - timedelta(days=90)).isoformat(timespec="seconds"))
    check("半衰期 90 天，90 天后偏移减半", round(dec.decayed_avg(now, 90.0), 4),
          NEUTRAL + (9.0 - NEUTRAL) * 0.5)
    fresh = Stat(avg=9.0, updated_at=now.isoformat(timespec="seconds"))
    check("刚更新过不衰减", round(fresh.decayed_avg(now, 90.0), 4), 9.0)
    check("半衰期设 0 时关闭衰减", Stat(avg=9.0, updated_at="2000-01-01T00:00:00")
          .decayed_avg(now, 0.0), 9.0)
    check("时间戳是垃圾值时不衰减（不能因为解析失败就惩罚用户）",
          Stat(avg=9.0, updated_at="看不懂").decayed_avg(now, 90.0), 9.0)
    check("时间戳为空时不衰减", Stat(avg=9.0, updated_at="x").decayed_avg(now, 90.0),
          9.0)
    # 衰减只让"强烈偏好"变温和，不会把分数整体拉低
    check("衰减后仍在中性分之上", dec.decayed_avg(now, 90.0) > NEUTRAL, True)

    # ---------------------------------------------------------- tag 归类
    check("Nature 类归主题",
          tag_bucket({"name": "forest", "category": "Nature"}), "theme")
    check("Series 类整体排除（下面全是具体作品名，见下方回归）",
          tag_bucket({"name": "some series", "category": "Series"}), None)
    check("Digital 类归风格",
          tag_bucket({"name": "vector", "category": "Digital"}), "style")
    check("Photography 归风格",
          tag_bucket({"name": "bokeh", "category": "Photography"}), "style")
    check("Miscellaneous 整体丢弃（品牌名、杂项）",
          tag_bucket({"name": "某个牌子", "category": "Miscellaneous"}), None)
    # 关键回归：人物外观细节不能学成偏好
    check("blonde 被丢弃（否则会学成'喜欢金发'）",
          tag_bucket({"name": "blonde", "category": "People"}), None)
    check("blue eyes 被丢弃",
          tag_bucket({"name": "blue eyes", "category": "People"}), None)
    check("bangs 被丢弃",
          tag_bucket({"name": "bangs", "category": "Clothing"}), None)
    # 但"人像"作为明确题材要能学
    check("portrait 保留为主题（force 名单）",
          tag_bucket({"name": "portrait", "category": "People"}), "theme")
    check("minimalism 保留为风格（force 名单，分类不可靠）",
          tag_bucket({"name": "minimalism", "category": "Miscellaneous"}), "style")
    # 技术规格词
    check("4K 被丢弃（大小写不敏感）",
          tag_bucket({"name": "4K", "category": "Miscellaneous"}), None)
    check("looking at viewer 被丢弃",
          tag_bucket({"name": "looking at viewer", "category": "Other"}), None)
    check("artwork 被丢弃（出现率过高，会淹没其他风格信号）",
          tag_bucket({"name": "artwork", "category": "Miscellaneous"}), None)
    check("空名字丢弃", tag_bucket({"name": "  ", "category": "Nature"}), None)
    check("非 dict 不炸", tag_bucket("forest"), None)

    # 具体作品/角色名：一次性信号，学不到可推广的偏好（实测噪音形态）
    check("作品名被丢弃（Series 类整体排除）",
          tag_bucket({"name": "Cyberpunk: Edgerunners", "category": "Series"}), None)
    check("角色全名被丢弃（带括号的消歧写法）",
          tag_bucket({"name": "Lucyna Kushinada (Cyberpunk: Edgerunners)",
                      "category": "Characters"}), None)
    check("多词专有名词被丢弃（每个词都首字母大写）",
          tag_bucket({"name": "Straw Hat Pirates",
                      "category": "Fictional Characters"}), None)
    check("平台名被丢弃",
          tag_bucket({"name": "Netflix TV Series", "category": "Series"}), None)
    check("多词地名也被丢弃（为它放宽不值得）",
          tag_bucket({"name": "Mount Fuji", "category": "Location"}), None)
    check("单词地名保留",
          tag_bucket({"name": "Japan", "category": "Countries"}), "theme")
    check("全小写的多词风格词保留",
          tag_bucket({"name": "digital painting", "category": "Digital"}), "style")
    check("过长的名字被丢弃",
          tag_bucket({"name": "a" * 30, "category": "Nature"}), None)
    # force 名单要能救回 category 被排除的好题材
    check("samurai 被 force 名单救回（category 是 People）",
          tag_bucket({"name": "samurai", "category": "People"}), "theme")
    check("dragon 被 force 名单救回",
          tag_bucket({"name": "dragon", "category": "Miscellaneous"}), "theme")
    check("cyberpunk 归风格（force 名单）",
          tag_bucket({"name": "cyberpunk", "category": "Art & Design"}), "style")
    check("anime 归风格（force 名单）",
          tag_bucket({"name": "anime", "category": "Miscellaneous"}), "style")

    themes, styles = split_tags([
        {"name": "forest", "category": "Nature"},
        {"name": "blonde", "category": "People"},
        {"name": "minimalism", "category": "Miscellaneous"},
        {"name": "4K", "category": "Miscellaneous"},
        {"name": "One Piece", "category": "Series"},
    ])
    check("拆分后主题只剩有效项（One Piece 是作品名，被排除）",
          themes, ["forest"])
    check("拆分后风格只剩有效项", styles, ["minimalism"])
    check("空输入", split_tags([]), ([], []))
    check("None 输入", split_tags(None), ([], []))

    # ---------------------------------------------------------- IDF
    freq = {"artwork": 12, "digital art": 10, "landscape": 7, "nature": 5,
            "forest": 3, "rare thing": 1}
    check("样本不足时 IDF 不启用（回满权重）",
          idf_weight("artwork", 5, freq, p), 1.0)
    check("出现率过半的通用词压成 0",
          idf_weight("artwork", 19, freq, p), 0.0)
    check("出现率低的词给满权重",
          idf_weight("rare thing", 19, freq, p), 1.0)
    check("没见过的词给满权重",
          idf_weight("从没出现过", 19, freq, p), 1.0)
    # 关键回归：核心主题词不能被误压（第一版基线设在 8% 时踩过）
    check("forest(16%) 不被误压", idf_weight("forest", 19, freq, p), 1.0)
    check("nature(26%) 只轻微压", idf_weight("nature", 19, freq, p) > 0.9, True)
    check("landscape(37%) 压得比 nature 更狠",
          idf_weight("landscape", 19, freq, p)
          < idf_weight("nature", 19, freq, p), True)

    # ---------------------------------------------------------- softmax
    probs = softmax_probs([5.0, 8.0, 3.0, 6.0], 2.0)
    check("概率和为 1", round(sum(probs), 9), 1.0)
    check("最高分概率最大", max(range(4), key=lambda i: probs[i]), 1)
    check("全同分时退化为均匀", softmax_probs([5.0] * 4, 2.0), [0.25] * 4)
    check("空输入", softmax_probs([], 2.0), [])
    # 温度
    flat = softmax_probs([0.0, 10.0], 50.0)
    sharp = softmax_probs([0.0, 10.0], 0.1)
    check("温度高时接近均匀", abs(flat[0] - flat[1]) < 0.35, True)
    check("温度低时极度偏向高分", sharp[1] > 0.99, True)
    # 溢出保护：分数很大也不能炸
    huge = softmax_probs([5000.0, 5001.0], 2.0)
    check("大分数不溢出", round(sum(huge), 9), 1.0)
    check("大分数仍然是高分占优", huge[1] > huge[0], True)

    # ---------------------------------------------------------- 地板概率
    probs = softmax_probs([5.0, 9.0, 1.0], 2.0)
    floored = apply_floor(probs, 0.03)
    check("加地板后概率和仍为 1", round(sum(floored), 9), 1.0)
    check("最低分那张至少拿到地板概率", min(floored) >= 0.03 - 1e-9, True)
    check("地板不改变排序", max(range(3), key=lambda i: floored[i]), 1)
    check("地板为 0 时原样返回", apply_floor([0.5, 0.5], 0.0), [0.5, 0.5])
    check("地板高过均匀概率时被夹住（否则和凑不回 1）",
          round(sum(apply_floor([0.9, 0.1], 0.9)), 9), 1.0)
    check("空输入", apply_floor([], 0.03), [])

    # ---------------------------------------------------------- 权重封顶
    # 先造一个极度倾斜的分布：4 张图，一张几乎独占
    tilted = softmax_probs([0.0, 10.0, 0.0, 0.0], 0.5)
    check("封顶前最高项接近 1", tilted[1] > 0.99, True)
    capped = apply_cap(tilted, 4.0)
    check("封顶后概率和仍为 1", round(sum(capped), 9), 1.0)
    # cap=4 → 最高项最多 4 倍均匀概率 = 4/4 = 1.0，这里 1.0 已经不可能更低，
    # 所以换个更小的 cap 来验证"确实压下去了"
    capped2 = apply_cap(tilted, 2.0)
    check("cap=2 时最高项被压到 2 倍均匀概率（4 张图 → 0.5）",
          round(capped2[1], 6), 0.5)
    check("cap=2 时其余项被抬起来分掉多出的概率",
          round(sum(capped2), 9), 1.0)
    check("封顶后不再是原来的极端分布", capped2[1] < tilted[1], True)
    check("cap=1 时不封顶", apply_cap([0.9, 0.1], 1.0), [0.9, 0.1])
    check("单元素列表不封顶", apply_cap([1.0], 4.0), [1.0])
    check("全部超顶时退化为均匀",
          apply_cap([0.5, 0.5], 4.0), [0.5, 0.5])

    # 冷启动放开曲线
    check("冷启动期 cap=1（完全均匀）", warmup_cap(0, p), 1.0)
    check("刚好到阈值仍是 1", warmup_cap(14, p), 1.0)
    # 15→40 的 12/25 处：1 + 3 * 0.48
    check("过渡期按比例线性放开", round(warmup_cap(27, p), 4),
          round(1.0 + (4.0 - 1.0) * (12 / 25), 4))
    check("过渡期起点刚好放开一点点", warmup_cap(15, p), 1.0)
    check("过渡期终点前仍未满", warmup_cap(39, p) < 4.0, True)
    check("成熟期用配置上限", warmup_cap(100, p), 4.0)

    # ---------------------------------------------------------- 分辨率适配度
    mon = [{"width": 1920, "height": 1080}]
    check("恰好匹配满分", fit_score(1920, 1080, mon, "fill"), 1.0)
    check("同比例高分辨率也满分（够清晰且不裁）",
          fit_score(3840, 2160, mon, "fill"), 1.0)
    check("比例不对会因裁切扣分",
          fit_score(1080, 1920, mon, "fill") < 0.6, True)
    check("超宽图裁得比标准比例多",
          fit_score(8000, 5000, mon, "fill") < fit_score(3840, 2160, mon, "fill"),
          True)
    check("低于屏幕分辨率会因放大扣分",
          fit_score(1280, 720, mon, "fill") < 1.0, True)
    check("stretch 只看清晰度（比例无所谓）",
          fit_score(1920, 1080, mon, "stretch"), 1.0)
    check("fit 模式比例不符会扣分",
          fit_score(1080, 1920, mon, "fit") < 1.0, True)
    check("没有显示器信息时按 1920x1080 兜底",
          fit_score(1920, 1080, None, "fill"), 1.0)
    check("尺寸缺失回 0.5", fit_score(0, 0, mon, "fill"), 0.5)
    check("尺寸是垃圾值回 0.5", fit_score("宽", "高", mon, "fill"), 0.5)
    check("尺寸是 None 回 0.5", fit_score(None, None, mon, "fill"), 0.5)

    # ---------------------------------------------------------- 持久化往返
    store = PreferenceStore(tmp / "ratings.json")
    check("初始无评分", store.effective_ratings(), 0)
    store.note_tags(["forest", "minimalism", "forest"])   # 同一张图重复的只算一次
    check("语料计数 +1", store.total_images, 1)
    check("同一张图里重复 tag 只记一次", store.tag_doc_freq["forest"], 1)

    store.record_rating(image_id="a1", total=9, style=8, theme=9,
                        keyword="forest",
                        themes=["forest"], styles=["minimalism"],
                        tags=["forest", "minimalism"], cfg=cfg)
    check("评分计数 +1", store.effective_ratings(), 1)
    check("关键词统计建立", "forest" in store.keyword_stats, True)
    check("主题统计建立", "forest" in store.theme_stats, True)
    check("风格统计建立", "minimalism" in store.style_stats, True)
    check("评分明细落一条", len(store.ratings), 1)
    check("明细里总分保留", store.ratings[0]["total"], 9.0)
    # 关键回归：record_rating 内部会登记语料，不该和 note_tags 重复计数
    check("评分时语料只 +1（不重复计数）", store.total_images, 2)
    check("语料频次累加正确", store.tag_doc_freq["forest"], 2)

    # 继承语义：不传 style/theme 时用总分
    store.record_rating(image_id="a2", total=4, keyword="forest",
                        themes=["forest"], cfg=cfg)
    check("未指定风格时继承总分", store.ratings[1]["style"], 4.0)
    check("未指定主题时继承总分", store.ratings[1]["theme"], 4.0)
    check("继承标记为真", store.ratings[1]["style_inherited"], True)

    store.record_rating(image_id="a3", total=5, skipped=True, cfg=cfg)
    check("跳过不计入有效评分", store.effective_ratings(), 2)
    check("跳过单独计数", store.skip_count, 1)
    check("跳过不写明细", len(store.ratings), 2)
    check("跳过不登记语料", store.total_images, 3)

    store.save()
    check("落盘成功", (tmp / "ratings.json").is_file(), True)
    again = PreferenceStore(tmp / "ratings.json")
    check("重载后评分条数一致", again.effective_ratings(), 2)
    check("重载后主题统计保留", "forest" in again.theme_stats, True)
    check("重载后语料计数保留", again.total_images, 3)
    check("重载后跳过计数保留", again.skip_count, 1)

    # ---------------------------------------------------------- 语料幂等（N3）
    # 回填的语义是"每次启动把还缺字段的记录过一遍"，而登记语料时遍历的是
    # **全部带 tags 的记录**（不是本次补到的那些）——没有幂等键，每次启动都会
    # 把整批再累加一遍 doc_freq，而分母 total_images 不涨 → 出现率虚高 →
    # IDF 把词全压成 0 → 主题 / 风格层静默失效（`if w > 0` 才更新，不报错）。
    idem = PreferenceStore(tmp / "ratings_idem.json")
    idem.note_tags(["forest", "minimalism"], image_id="i1")
    check("带 id 首次登记：语料 +1", idem.total_images, 1)
    check("带 id 首次登记：频次累加", idem.tag_doc_freq["forest"], 1)
    idem.note_tags(["forest", "minimalism"], image_id="i1")
    check("同一个 id 再登记：total_images 不动", idem.total_images, 1)
    check("同一个 id 再登记：doc_freq 不动", idem.tag_doc_freq["forest"], 1)
    idem.note_tags(["sunset"], image_id="i2")
    check("换个 id 照常登记", idem.total_images, 2)
    idem.note_tags([], image_id="i3")
    check("空 tags 不算一张语料", idem.total_images, 2)
    check("空 tags 不占 id", "i3" in idem.corpus_ids, False)

    # 回填登记过、之后又被评分：同样不能记两次（那会分子 +2 而分母 +1）
    idem.record_rating(image_id="i1", total=8, keyword="forest",
                       themes=["forest"], styles=["minimalism"],
                       tags=["forest", "minimalism"], cfg=cfg)
    check("已登记过的图再评分：语料不重复计入", idem.total_images, 2)
    check("已登记过的图再评分：doc_freq 不动", idem.tag_doc_freq["forest"], 1)
    check("但主题统计照常学习（幂等只挡语料，不挡反馈）",
          "forest" in idem.theme_stats, True)

    # corpus_ids 必须落盘，否则重启后又开始重复累加
    idem.save()
    idem2 = PreferenceStore(tmp / "ratings_idem.json")
    check("corpus_ids 落盘后读得回来", sorted(idem2.corpus_ids), ["i1", "i2"])
    idem2.note_tags(["forest"], image_id="i1")
    check("重启后再登记同一个 id 仍然幂等", idem2.total_images, 2)

    # 老文件没有 corpus_ids 这个键：要能读进来（不迁移、不炸）
    legacy = tmp / "ratings_legacy.json"
    legacy.write_text(json.dumps({
        "version": 1,
        "corpus_stats": {"total_images": 3, "tag_doc_freq": {"forest": 2}},
        "ratings": [],
    }), encoding="utf-8")
    lg = PreferenceStore(legacy)
    check("老文件没有 corpus_ids 也能读", lg.total_images, 3)
    check("老文件读进来 corpus_ids 为空", lg.corpus_ids, set())

    # 坏文件不能炸
    broken = tmp / "ratings_broken.json"
    broken.write_text("{ 这不是 JSON", encoding="utf-8")
    check("坏文件回空统计而不抛异常",
          PreferenceStore(broken).effective_ratings(), 0)
    arr = tmp / "ratings_array.json"
    arr.write_text("[1,2,3]", encoding="utf-8")
    check("顶层不是对象也不炸", PreferenceStore(arr).effective_ratings(), 0)

    # ---------------------------------------------------------- 加权挑选
    pool_small = PreferenceStore(tmp / "ratings_small.json")
    items = [{"id": str(i), "dimension_x": 1920, "dimension_y": 1080}
             for i in range(10)]
    chosen = pool_small.pick_weighted(items, p)
    check("冷启动期能选出东西", chosen is not None, True)
    check("冷启动期返回的是候选之一", chosen in items, True)
    check("空列表返回 None", pool_small.pick_weighted([], p), None)
    check("单元素直接返回它", pool_small.pick_weighted([items[0]], p), items[0])

    # 攒够评分后应该开始有偏好，但仍不能锁死
    warm = PreferenceStore(tmp / "ratings_warm.json")
    for i in range(60):
        warm.record_rating(image_id=f"w{i}", total=10 if i % 2 else 2,
                           keyword="forest", themes=["forest"],
                           tags=["forest"], cfg=cfg)
    check("有效评分攒够", warm.effective_ratings(), 60)
    picked = [warm.pick_weighted(items, p) for _ in range(80)]
    check("成熟期仍能选出结果", all(x is not None for x in picked), True)
    distinct = len({x["id"] for x in picked})
    check("不会收敛到单一张图（地板概率在起作用）", distinct > 1, True)

    # Thompson Sampling
    kw_pool = ["forest", "cyberpunk", "space nebula"]
    cold = PreferenceStore(tmp / "ratings_cold.json")
    draws = {cold.sample_keyword(kw_pool, p) for _ in range(50)}
    check("冷启动期所有关键词都有机会被抽到",
          draws == set(kw_pool), True)
    check("空池返回空串", cold.sample_keyword([], p), "")
    check("单元素池直接返回", cold.sample_keyword(["only"], p), "only")

    # 关键回归：低分关键词不能被打入冷宫。
    # 纯 Thompson 下"评过很多次的低分词"分布会收得又窄又靠左，抽样必输——
    # 实测 1000 次里出现 0 次，等于永久拉黑。地板概率就是为了救这个。
    warm_kw = PreferenceStore(tmp / "ratings_kw.json")
    for i in range(20):
        warm_kw.record_rating(image_id=f"hi{i}", total=9, keyword="forest", cfg=cfg)
    for i in range(20):
        warm_kw.record_rating(image_id=f"lo{i}", total=1, keyword="荒芜星球", cfg=cfg)
    picks = [warm_kw.sample_keyword(["forest", "荒芜星球"], p) for _ in range(2000)]
    low_share = picks.count("荒芜星球") / len(picks)
    check("低分词仍有机会被抽到（地板概率生效）", low_share > 0.005, True)
    check("但低分词被明显压制（不会回到均匀）", low_share < 0.15, True)
    check("高分词仍占主导", picks.count("forest") / len(picks) > 0.7, True)

    # 没评过的词要保留充分的探索机会
    explore = PreferenceStore(tmp / "ratings_explore.json")
    for i in range(20):
        explore.record_rating(image_id=f"e{i}", total=9, keyword="已评高分", cfg=cfg)
    picks2 = [explore.sample_keyword(["已评高分", "从没评过"], p) for _ in range(2000)]
    new_share = picks2.count("从没评过") / len(picks2)
    check("没评过的词有充分探索机会（不确定性最大）", new_share > 0.10, True)

    # ---------------------------------------------------------- 展示用统计
    tops = warm.top_features("keyword", limit=5)
    check("能列出学到的关键词", len(tops) >= 1, True)
    check("返回三元组（名字/均分/样本数）", len(tops[0]) if tops else 0, 3)
    check("不存在的类型回空列表", warm.top_features("不存在的类型"), [])

    # ---------------------------------------------------------- 无 category 的归类
    th2, st2 = classify_names(["forest", "minimalism", "cyberpunk", "4K",
                               "Straw Hat Pirates", "digital art",
                               "digital painting", "Japan", "samurai"])
    check("无 category 时题材词仍归主题",
          [x for x in ("forest", "Japan", "samurai") if x in th2], ["forest", "Japan", "samurai"])
    check("force 名单里的风格词归风格",
          [x for x in ("minimalism", "cyberpunk") if x in st2],
          ["minimalism", "cyberpunk"])
    check("技术词与作品名仍被滤掉",
          any(x in th2 + st2 for x in ("4K", "Straw Hat Pirates", "digital art")), False)
    check("全小写多词短语猜成风格", "digital painting" in st2, True)
    check("空输入", classify_names([]), ([], []))

    # ---------------------------------------------------------- apply_rating 端到端
    applied = PreferenceStore(tmp / "ratings_apply.json")
    rec = {"id": "z1", "keyword": "forest",
           "tags": ["forest", "nature", "minimalism", "4K"],
           "dimension_x": 1920, "dimension_y": 1080}
    ok = apply_rating(rec,
                      {"total": 9, "style": 7, "theme": 10,
                       "style_inherited": False, "theme_inherited": False,
                       "skipped": False},
                      cfg, prefs=applied)
    check("打分成功写入", ok, True)
    check("有效评分 +1", applied.effective_ratings(), 1)
    check("关键词统计建立", "forest" in applied.keyword_stats, True)
    check("风格分用的是风格滑块的值（不是总分）",
          round(applied.style_stats["minimalism"].avg, 2),
          round(6.5, 2) if False else round(0.3 * 7 + 0.7 * 5, 2))
    check("主题分用的是主题滑块的值",
          round(applied.theme_stats["forest"].avg, 2), round(0.3 * 10 + 0.7 * 5, 2))
    check("技术词没被学进去", "4K" in applied.theme_stats
          or "4K" in applied.style_stats, False)

    ok2 = apply_rating(rec, {"skipped": True}, cfg, prefs=applied)
    check("跳过也算处理成功", ok2, True)
    check("跳过不增加有效评分", applied.effective_ratings(), 1)
    check("跳过计数 +1", applied.skip_count, 1)

    # ---- 三种"非评分"样本必须分开（2026-09-24，D5 + N23）
    #
    # 以前 `skipped` 一个通道吃掉了全部：弹窗超时/点「跳过」、「换回上一张」、
    # 从历史页复用。但三者语义完全不同——"我没空看"没有信息量、"我看了不要"
    # 是明确的否定、"我翻出来重新用"是明确的肯定。压在一起等于把最强的两个信号丢掉。
    base_ratings, base_skip = len(applied.ratings), applied.skip_count

    apply_rating(rec, {"rejected": True}, cfg, prefs=applied)
    row = applied.ratings[-1]
    check("rejected 进明细、skip_count 不动",
          (len(applied.ratings) - base_ratings, applied.skip_count - base_skip), (1, 0))
    check("rejected 的分数是 REJECT_SCORE", row["total"], REJECT_SCORE)
    check("rejected 标记落进明细", row["rejected"], True)

    apply_rating(rec, {"reused": True}, cfg, prefs=applied)
    row = applied.ratings[-1]
    check("reused 也进明细、skip_count 仍不动",
          (len(applied.ratings) - base_ratings, applied.skip_count - base_skip), (2, 0))
    check("reused 的分数是 REUSED_SCORE", row["total"], REUSED_SCORE)
    check("reused 标记落进明细", row["reused"], True)
    check("reused 不算 rejected", bool(row.get("rejected")), False)

    # 影响要"更轻"：同样分数下，reused 让统计移动得比正常评分少
    # （它是弱信号，不该压过用户真正打出来的分）
    alpha_a = PreferenceStore(tmp / "alpha_a.json")
    alpha_b = PreferenceStore(tmp / "alpha_b.json")
    alpha_a.record_rating(image_id="x", total=REUSED_SCORE, keyword="k1", cfg=cfg)
    alpha_b.record_rating(image_id="x", total=REUSED_SCORE, keyword="k1",
                          reused=True, cfg=cfg)
    check("reused 对统计的影响比正常评分小",
          alpha_b.keyword_stats["k1"].avg < alpha_a.keyword_stats["k1"].avg, True)

    # 异常输入绝不能抛（调用点在"壁纸已经换好了"之后）
    check("record 是空字典也不抛",
          apply_rating({}, {"total": 5}, cfg, prefs=applied), True)
    check("result 是空字典也不抛",
          apply_rating(rec, {}, cfg, prefs=applied), True)
    check("总分是垃圾值也不抛",
          apply_rating(rec, {"total": "很高"}, cfg, prefs=applied), True)

    off = Config(tmp / "prefs_off.json")
    off.set("pref_enabled", False)
    check("总开关关掉时不写入",
          apply_rating(rec, {"total": 9}, off, prefs=applied), False)

    # ---------------------------------------------------------- 重置
    warm.reset()
    check("重置后统计清空", warm.effective_ratings(), 0)
    check("重置后主题统计清空", warm.theme_stats, {})
    check("重置后语料清空", warm.total_images, 0)

    # ---------------------------------------------------------- 配置键回归
    # 踩过的坑：新键没登记进 DEFAULT_CONFIG，_deep_merge 会把它丢掉，
    # 界面里存了、重开就没了（`theme` 键死配置事件）。
    for key in ("pref_enabled", "pref_alpha", "pref_half_life_days",
                "pref_warmup_count", "pref_ramp_count", "pref_weight_cap",
                "pref_temp", "pref_floor", "pref_min_idf_images",
                "pref_idf_cutoff", "pref_w_theme", "pref_w_style",
                "pref_w_resolution", "pref_w_color", "pref_w_category",
                "pref_ask_timeout", "pref_quick_scores", "pref_favorite_boost",
                "resolution_mode", "thumb_size",
                "pref_explore_p", "pref_explore_cooldown",
                "pref_decay_mode", "pref_half_life_count",
                "workers_thumb", "workers_ui", "search_view",
                "pref_ask_only_if_active", "pref_skip_idle_ms",
                "pref_keep_ratings"):
        check(f"配置键 {key} 已登记", key in DEFAULT_CONFIG, True)

    # 单例
    reset_prefs_singleton()
    check("单例能拿到实例", get_prefs() is not None, True)
    reset_prefs_singleton()


def test_prefs_panel_helpers() -> None:
    """偏好面板的排版纯函数。

    这几个函数存在的理由是踩过坑：在「微软雅黑」下 `█` 和 `░` 实测宽度不同
    （9px vs 12px），画出来的进度条是一坨歪的灰块，完全看不出填了多少。
    所以面板改用等宽字体，而等宽的格子数必须自己算——中文占 2 格，
    不区分的话中文 tag 会把三栏顶出去。
    """
    from app.ui.prefs_panel import _bar, _display_width, _fit_width, _score_word

    # ---------------------------------------------------------- 显示宽度
    check("_display_width 纯英文", _display_width("cyberpunk"), 9)
    check("_display_width 含空格", _display_width("digital painting"), 16)
    check("_display_width 纯中文", _display_width("赛博朋克"), 8)
    check("_display_width 中英混排", _display_width("夜景 neon"), 9)
    check("_display_width 空串", _display_width(""), 0)
    check("_display_width 全角标点", _display_width("，。"), 4)

    # ---------------------------------------------------------- 截断
    check("_fit_width 短的不动", _fit_width("cyberpunk", 18), "cyberpunk")
    check("_fit_width 正好等于上限不截",
          _fit_width("a" * 18, 18), "a" * 18)
    check("_fit_width 超长要截断并加省略号",
          _fit_width("a" * 30, 18), "a" * 17 + "…")
    # 中文按 2 格算：限 18 格时最多放 8 个中文字 + 省略号（8*2+1=17）
    got = _fit_width("赛博朋克风格的城市夜景", 18)
    check("_fit_width 中文按 2 格截断", _display_width(got) <= 18, True)
    check("_fit_width 中文截断结果是省略号结尾", got.endswith("…"), True)
    check("_fit_width 截断后不超限（长英文）",
          _display_width(_fit_width("a very long tag name that wont fit", 18)) <= 18,
          True)
    # 边界：上限小到放不下省略号也不能崩，也不能死循环
    check("_fit_width 极小上限不抛异常", isinstance(_fit_width("abcdef", 1), str), True)
    check("_fit_width 上限 0 不抛异常", isinstance(_fit_width("abc", 0), str), True)

    # ---------------------------------------------------------- 方块条
    check("_bar 0 分全空", _bar(0.0), "░" * 10)
    check("_bar 10 分全满", _bar(10.0), "█" * 10)
    check("_bar 5 分半满", _bar(5.0), "█" * 5 + "░" * 5)
    check("_bar 条长恒为 10 格", len(_bar(7.7)), 10)
    check("_bar 超范围也夹住不崩", len(_bar(999.0)), 10)
    check("_bar 负数也夹住不崩", len(_bar(-99.0)), 10)
    check("_bar 只用两种字符", set(_bar(3.3)) <= {"█", "░"}, True)

    # ---------------------------------------------------------- 评价分档
    check("_score_word 满分", _score_word(10.0), "很喜欢")
    check("_score_word 8.5 边界", _score_word(8.5), "很喜欢")
    check("_score_word 8.49 不上升", _score_word(8.49), "喜欢")
    check("_score_word 7.0 边界", _score_word(7.0), "喜欢")
    check("_score_word 5.8 边界", _score_word(5.8), "还行")
    check("_score_word 4.2 边界", _score_word(4.2), "一般")
    check("_score_word 0 分", _score_word(0.0), "不太喜欢")
    # 中性分（5.0）落在「一般」档。这不是巧合：面板上大部分词的均分都是从
    # 5.0 慢慢爬起来的，显示成"一般"才符合直觉——写"还行"会让人以为已经
    # 有点喜欢了，而实际上那只是"还没有信息"。
    check("_score_word 中性分落在一般档", _score_word(NEUTRAL), "一般")

    # 所有分档都返回非空字符串（界面上不能出现空白列）
    for v in (0.0, 2.5, 5.0, 7.0, 9.9, 10.0):
        check(f"_score_word({v}) 非空", bool(_score_word(v)), True)


def main() -> int:
    print(f"配置目录：{CONFIG_DIR}")
    if CONFIG_DIR.parent == Path.home() / "AppData" / "Roaming":
        print("拒绝运行：APPDATA 还是真实用户目录。")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="wp_unit_tmp_"))
    print(f"临时目录：{tmp}\n")
    try:
        test_naming()
        test_config(tmp)
        test_store(tmp)
        test_api(tmp)
        test_upstream_failure(tmp)
        test_detail_meta(tmp)
        test_wallpaper_history(tmp)
        test_discard(tmp)
        test_history_cells()
        test_cli_args()
        test_context_menu_command()
        test_version_file()
        test_preview_pane()
        test_download_helpers(tmp)
        test_prefs(tmp)
        test_prefs_panel_helpers()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(_TMP_APPDATA, ignore_errors=True)

    print()
    print(f"共 {CHECKS} 项断言")
    print("全部通过" if not FAILS else f"!! 失败 {len(FAILS)} 项：{FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
