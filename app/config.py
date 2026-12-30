"""WallpaperPicker —— 应用常量、路径与配置读写。"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

APP_NAME = "WallpaperPicker"

# 这个模块**不能** import logsetup：logsetup 反过来要 import config，会成环。
# 所以日志直接走标准库，logger 名字和 logsetup 的命名规则保持一致（能继承配置）。
_log = logging.getLogger(f"{APP_NAME}.config")
APP_DIR_NAME = "auto_wallpaper"
APP_VERSION = "2.7.1"

# 低分线（2026-12-10）。打到这个分数及以下的壁纸会被判为"不要了"：
# 打分当场就回退桌面 + 把这张移入回收站，历史遗留的靠设置页「清理低分壁纸」批量清。
# 放在 config 里而不是 service 里，是因为打分窗也要用它来写提示文案——
# 那个模块不该为了一个数字去 import 整个 service（会连带 api / images / winwall）。
# 定在 2 分是为了和打分窗「不喜欢」快捷档的默认分数（`pref_quick_scores="2,5,8"`）对齐。
LOW_SCORE_MAX = 2.0


def _win_appdata() -> Path | None:
    """问 Windows 要 Roaming AppData 目录（不看环境变量）。"""
    try:
        import ctypes
        from ctypes import wintypes

        CSIDL_APPDATA = 0x001A          # Roaming
        SHGFP_TYPE_CURRENT = 0x0000
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        if ctypes.windll.shell32.SHGetFolderPathW(
                None, CSIDL_APPDATA, None, SHGFP_TYPE_CURRENT, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:  # noqa: BLE001 - 非 Windows / 受限环境一律走兜底
        pass
    return None


def _roaming_appdata() -> Path | None:
    """取 Roaming AppData 目录：环境变量优先，取不到才问 Windows API。

    **顺序不能反**。环境变量优先有两个理由：

    1. 测试与 CI 靠设 `APPDATA` 把数据重定向到临时目录（`unit_test.py` /
       `feature_test.py` 都这么做）。环境变量一旦让位给 API，这套隔离就失效，
       测试会直接写进用户的真实配置目录。
    2. 用户手动设 `APPDATA` 想换个数据位置时，应该被尊重。

    而问 API 是为了兜底一个**很隐蔽的故障**：`%APPDATA%` 环境变量在部分启动
    方式下是**空的**——计划任务、某些服务宿主、以及从 Bash/CI 之类的非 Explorer
    环境拉起时都会缺。这时若直接退回 `~/.auto_wallpaper`，同一个程序换个启动
    方式就会换一个数据目录，用户看到的是"我的配置/评分记录凭空消失了"。
    API 调用不看环境变量，任何启动方式下结果都一致。
    """
    base = os.environ.get("APPDATA")
    if base:
        return Path(base)
    return _win_appdata()


def _appdata_root() -> Path:
    """配置目录：%APPDATA%\\auto_wallpaper，取不到时退回用户主目录下的隐藏目录。"""
    base = _roaming_appdata()
    if base:
        return base / APP_DIR_NAME
    return Path.home() / ("." + APP_DIR_NAME)


CONFIG_DIR = _appdata_root()
CONFIG_PATH = CONFIG_DIR / "config.json"
LOG_DIR = CONFIG_DIR / "logs"
THUMB_CACHE_DIR = CONFIG_DIR / "thumbcache"
STORE_PATH = CONFIG_DIR / "downloaded.json"
RATINGS_PATH = CONFIG_DIR / "ratings.json"     # 偏好学习：统计 + 评分明细
# 回退栈：「换回上一张」。是**状态**不是设置，所以单独放一个文件，
# 不混进用户会手改、设置页会整份重写的 config.json。
WALLPAPER_HISTORY_PATH = CONFIG_DIR / "wallpaper_history.json"

DEFAULT_SAVE_DIR = Path.home() / "Pictures" / "Wallpapers"

# ---------------------------------------------------------------- 壁纸填充方式
# 对应注册表 HKCU\Control Panel\Desktop 的 WallpaperStyle / TileWallpaper
FILL_MODES: dict[str, tuple[str, str]] = {
    "fill": ("10", "0"),      # 填充：等比放大铺满，裁掉溢出，不变形（Windows 默认）
    "fit": ("6", "0"),        # 适应：完整显示，可能留黑边
    "stretch": ("2", "0"),    # 拉伸：会变形（原脚本的行为）
    "center": ("0", "0"),     # 居中：原始尺寸居中
    "tile": ("0", "1"),       # 平铺
}
FILL_MODE_LABELS = {
    "fill": "填充（推荐）",
    "fit": "适应（可能留黑边）",
    "stretch": "拉伸（会变形）",
    "center": "居中（原始尺寸）",
    "tile": "平铺",
}
FILL_LABEL_TO_KEY = {v: k for k, v in FILL_MODE_LABELS.items()}

# ---------------------------------------------------------------- 偏好衰减方式（N22）
# 「按时间」= 每 N 天向中性分回归一半；「按次数」= 每 N 次有效评分回归一半。
# 后者是给低频用户的：一周换两次的话，90 天半衰期几乎等于不衰减，
# 而口味变化在低频用户身上反而更明显。
DECAY_MODES = {
    "time": "按时间（看遗忘半衰期）",
    "count": "按次数（看「按次数半衰期」）",
}
DECAY_LABEL_TO_KEY = {v: k for k, v in DECAY_MODES.items()}

# ---------------------------------------------------------------- 界面主题
THEME_MODES = {
    "auto": "自动（跟随系统）",
    "light": "浅色",
    "dark": "深色",
}
THEME_LABEL_TO_KEY = {v: k for k, v in THEME_MODES.items()}

# ---------------------------------------------------------------- 文件命名方式
NAMING_MODES = {
    "keyword_res_id": "关键词 + 分辨率 + ID",
    "date_keyword_res_id": "日期 + 关键词 + 分辨率 + ID",
    "id": "仅 ID",
}
NAMING_LABEL_TO_KEY = {v: k for k, v in NAMING_MODES.items()}

# ---------------------------------------------------------------- 搜索筛选项
CATEGORY_CHOICES = {
    "全部": "111",
    "通用": "100",
    "动漫": "010",
    "人物": "001",
}

# 比例分组（与 wallhaven 官网搜索面板一致）：
# 每组：(分组名, ((API 值, 显示名), ...))
RATIO_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("横屏", (("16x9", "16:9"), ("16x10", "16:10"))),
    ("超宽", (("21x9", "21:9"), ("32x9", "32:9"), ("48x9", "48:9"))),
    ("竖屏", (("9x16", "9:16"), ("10x16", "10:16"), ("9x18", "9:18"))),
    ("方形 / 其他", (("1x1", "1:1"), ("3x2", "3:2"), ("4x3", "4:3"), ("5x4", "5:4"))),
)
RATIO_LANDSCAPE = "landscape"     # 官网「All Wide」
RATIO_PORTRAIT = "portrait"       # 官网「All Portrait」
RATIO_AUTO = "auto"               # 跟随最大显示屏的比例
RATIO_WIDE_MEMBERS = frozenset({"16x9", "16x10", "21x9", "32x9", "48x9"})
RATIO_LANDSCAPE_ASPECT = RATIO_WIDE_MEMBERS | frozenset({"3x2", "4x3", "5x4"})
RATIO_PORTRAIT_MEMBERS = frozenset({"9x16", "10x16", "9x18"})
RATIO_PRESET_VALUES: tuple[str, ...] = tuple(
    v for _g, items in RATIO_GROUPS for v, _l in items)
RATIO_LABELS: dict[str, str] = {
    **{v: label for _g, items in RATIO_GROUPS for v, label in items},
    RATIO_LANDSCAPE: "全部横屏",
    RATIO_PORTRAIT: "全部竖屏",
}
RATIO_VALID_VALUES = frozenset(RATIO_LABELS) | {RATIO_AUTO}
RATIO_OLD_DEFAULT = "16x9,16x10"


def ratio_tokens(raw: Any) -> list[str]:
    """把配置里的 ratio 字符串拆成合法 token 列表（去重、保持顺序）。"""
    if raw is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        token = part.strip().lower()
        if token in RATIO_VALID_VALUES and token not in seen:
            seen.add(token)
            out.append(token)
    return out


def ratio_orientation(raw: Any) -> str:
    """由比例 token 推方向：`landscape` / `portrait` / `any`。

    `auto` 需要先解析成具体比例（见 `winwall.resolve_ratio_value`）；未解析时
    按 `any` 处理，宁可用保守下限也不要猜错方向。
    """
    tokens = ratio_tokens(raw)
    if not tokens or RATIO_AUTO in tokens:
        return "any"
    portrait = all(t == RATIO_PORTRAIT or t in RATIO_PORTRAIT_MEMBERS for t in tokens)
    landscape = all(t == RATIO_LANDSCAPE or t in RATIO_LANDSCAPE_ASPECT for t in tokens)
    if portrait and not landscape:
        return "portrait"
    if landscape and not portrait:
        return "landscape"
    return "any"


# 分辨率模式与官网预置（官网搜索面板的 At Least / Exactly 与 23 个预置值）
RESOLUTION_MODES: dict[str, str] = {"atleast": "至少", "exact": "精确"}
RESOLUTION_MODE_BY_LABEL: dict[str, str] = {v: k for k, v in RESOLUTION_MODES.items()}
RESOLUTION_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("超宽", ("2560x1080", "3440x1440", "3840x1600")),
    ("16:9", ("1280x720", "1600x900", "1920x1080", "2560x1440", "3840x2160")),
    ("16:10", ("1280x800", "1600x1000", "1920x1200", "2560x1600", "3840x2400")),
    ("4:3", ("1280x960", "1600x1200", "1920x1440", "2560x1920", "3840x2880")),
    ("5:4", ("1280x1024", "1600x1280", "1920x1536", "2560x2048", "3840x3072")),
)
RESOLUTION_PRESET_VALUES: tuple[str, ...] = tuple(
    v for _g, values in RESOLUTION_GROUPS for v in values)
RESOLUTION_LABEL_BY_VALUE: dict[str, str] = {
    v: f"{v}（{group}）"
    for group, values in RESOLUTION_GROUPS for v in values
}
RESOLUTION_VALUE_BY_LABEL: dict[str, str] = {
    label: value for value, label in RESOLUTION_LABEL_BY_VALUE.items()
}
RESOLUTION_MODE_DEFAULT = "atleast"

SORTING_CHOICES = {
    "收藏数": ("favorites", "desc"),
    "相关度": ("relevance", "desc"),
    "最新": ("date_added", "desc"),
    "浏览量": ("views", "desc"),
    "随机": ("random", "desc"),
    "点赞榜": ("toplist", "desc"),
}

# 关键词留空时的内置回落分类。
#
# 2026-12-10 按本机 92 条评分明细重排过一次（用 `prefs.suggest_keywords()` 算的，
# 设置页的「按偏好优化」按钮走的是同一个函数）：
#   · 淘汰了 16 个"搜出来的图普遍打低分"的词——`steampunk`（3.6 分 / 7 次）、
#     `statue`（3.1 / 2）、`concept art`（3.5 / 2）、`digital art`（3.7 / 3）、
#     `nature`（3.8 / 4，作为搜索词太泛）、`landscape mountain`（4.3 / 4）、
#     `aurora`、`milky way`、`astronaut`、`dog portrait`、`sci-fi`、`space nebula`、
#     `sculpture`、`instrument`、`cyberpunk city`、`ocean`；
#   · 留下的 5 个是关键词层均分 ≥ 6 的：`cyberpunk anime`（7.5 / 7）、
#     `one piece`（6.6 / 9）、`forest`（6.7 / 6）、`anime landscape`（6.0 / 6）、
#     `studio ghibli`（5.9 / 4）；
#   · 补进来的按"高分标签"挑：`anime girls`（风格 7.6 / 16）、`cyberpunk`（7.6 / 13）、
#     `anime`（7.0 / 16）、`manga`、`monochrome`、`clouds`（6.4 / 17）、
#     `mountains`（6.1 / 17）、`cityscape`、`landscape`、`sky`、`video game art`、
#     `sword`、`city`。
# ⚠️ 别把 tag 里那些"描述图片"的词加进来（`smiling` / `centered` / `watermarked`）：
# 它们均分很高，但拿去搜索只会搜出废图——理由见 `prefs.SEARCHABLE_TAGS`。
FALLBACK_KEYWORDS = [
    "cyberpunk anime", "anime landscape", "anime girls", "anime", "studio ghibli",
    "one piece", "manga", "cyberpunk", "forest", "mountains", "clouds", "sky",
    "landscape", "cityscape", "city", "monochrome", "video game art", "sword",
]

# 首屏快捷标签
QUICK_TAGS = ["nature", "cyberpunk", "anime", "space", "mountains", "digital art", "robot", "cat"]

# 搜索页缩略图大小（目标行高，见 ThumbGrid.THUMB_TARGET_H）
THUMB_SIZE_CHOICES = {"小": "small", "中": "medium", "大": "large"}
THUMB_SIZE_LABELS = {v: k for k, v in THUMB_SIZE_CHOICES.items()}

DEFAULT_CONFIG: dict[str, Any] = {
    # 保存位置
    "save_dir": str(DEFAULT_SAVE_DIR),
    # 默认搜索配置：「随机换一张」（含 --random）使用
    # default_keyword 支持逗号分隔的多个关键词，每次随机取一个
    "default_keyword": "",
    "resolution": "auto",          # auto 或 "1920x1080" 这类字面量
    "resolution_mode": "atleast",  # atleast（至少）/ exact（精确）
    "ratio": "auto",               # auto = 跟随最大显示屏的比例；或比例 CSV
    "sorting": "favorites",
    "order": "desc",
    "category": "111",
    "color": "",                   # 形如 "0066cc"，空表示不筛
    # 界面主题：auto 跟随系统 / light / dark。改完要重启程序才生效
    "theme": "auto",
    # 壁纸
    "fill_mode": "fill",
    "naming": "keyword_res_id",
    # 上游不可用时（wallhaven 宕机 / 网络不通 / 代理挂了）是否退回本地图库换一张。
    # 默认**关闭**：「换一张新的」和「换回旧的」是两种意图，不能替用户做主。
    # 注意：这个键必须登记在这里，_deep_merge 只覆盖 base 里已有的键，漏了会被丢掉。
    "offline_fallback": False,
    # 内容与账号
    "api_key": "",
    "nsfw": False,
    # 网络代理：auto 跟随 Windows 系统代理（Clash 等「系统代理」模式）/ off 直连 / manual 手动
    "proxy_mode": "auto",
    "proxy_url": "",
    # 缓存
    "thumb_cache_mb": 200,
    # 搜索页缩略图大小：small / medium / large
    "thumb_size": "medium",
    # 并发数（backlog #19）。默认值对多数网络环境已经合适；
    # 调大要小心 `workers_ui`——它的每个任务都可能解码图片。
    "workers_thumb": 6,            # 缩略图下载并发
    "workers_ui": 8,               # 界面后台任务池大小
    # 历史页是否按关键词分组
    "history_grouped": False,
    # 搜索页上次用的筛选条件（N15）。**只存"键"不存显示文案**——
    # 「自适应（2880x1800）」这种是运行时算出来的，换台机器/换分辨率就废了。
    "search_view": {
        "keyword": "",
        "category": "111",
        "resolution": "auto",          # auto / "1920x1080" / "custom"
        "resolution_mode": "atleast",  # atleast / exact
        "custom_resolution": "",
        "ratio": "auto",               # auto = 跟随最大显示屏的比例
        "sorting": "favorites",
        "order": "desc",
        "only_fresh": False,           # #23 只看未下载
        "local_sort": "",              # #22 本地二次排序（空 = 按服务端顺序）
        "local_desc": True,
    },
    # 历史页视图状态。columns 按列 key 存像素宽（空 = 全用默认列宽）；
    # hidden 是被用户隐藏的列 key（空 = 全部显示）；sort_by 为空串表示
    # **默认排序**（设置时间倒序），此时计数行不提排序。
    "history_view": {
        "columns": {},
        "hidden": [],
        "sort_by": "",
        "sort_desc": True,
    },
    # 窗口几何（首次为 None，由程序决定）
    "window": {"w": 1440, "h": 900, "x": None, "y": None, "zoomed": False},
    # 界面版本号：用于把老配置里的窗口尺寸 / 旧默认比例一次性升上来
    "ui_rev": 3,

    # ------------------------------------------------------------ 偏好学习
    # 「随机换一张」出图后弹窗请你打分，用 EWMA 学习各维度偏好，再反过来影响选取。
    # 注意：这些键必须登记在这里，_deep_merge 只覆盖 base 里已有的键，漏了就会被丢掉。
    "pref_enabled": True,            # 总开关
    "pref_alpha": 0.30,              # EWMA 学习率：越大越"喜新厌旧"
    "pref_half_life_days": 90,       # 时间衰减半衰期：老偏好向中性分回归
    # 衰减方式（N22）：time = 按时间（默认）/ count = 按次数。
    #
    # 为什么要有"按次数"：`pref_half_life_days=90` 对"一周换 2 次"的人是**几乎不衰减**
    # ——而口味变化在低频用户身上反而更明显（季节、心境）。按次数就是"每 N 次有效
    # 评分向中性分回归一半"，和日历无关。
    "pref_decay_mode": "time",
    "pref_half_life_count": 20,      # 按次数模式下，每多少次评分回归一半
    "pref_warmup_count": 15,         # 冷启动期阈值（有效评分数），期间完全均匀随机
    "pref_ramp_count": 40,           # 过渡期终点：到这次数后权重上限完全放开
    "pref_weight_cap": 4.0,          # 成熟期权重上限（相对均匀概率的倍数）
    "pref_temp": 2.0,                # softmax 温度：越大越接近均匀
    "pref_floor": 0.03,              # 地板概率：保证任何一张都有机会被抽中
    "pref_keyword_floor": 0.05,      # 关键词层地板概率：防止低分词被永久拉黑
    # 「反差探索」（意外惊喜）：以小概率用「你喜欢的主题 × 你评分低 / 没试过的风格」
    # 拼一条查询去搜（wallhaven 的空格 = AND），例如 `forest anime`。
    # **不动 API 调用次数**，只是换了个 q 参数。上限 0.25——再高就不叫惊喜了。
    "pref_explore_p": 0.12,          # 走探索通道的概率，0 = 关掉
    "pref_explore_cooldown": 3,      # 两次探索之间至少隔几次普通换图
    # 「随机换一张」时**不下载新图**、直接从本地图库里复用一张的概率与最低分
    # （2026-12-14）。复用只挑"你打过 `pref_reuse_min_score` 分及以上"的图，
    # 而且只在你没有指定关键词时发生——指定了主题却给你一张别的，等于没按你说的做。
    "pref_reuse_p": 0.20,            # 0 = 关掉，只在本地图库挑
    "pref_reuse_min_score": 7.0,     # 复用的最低评分（0-10）
    # 满分（10 分）壁纸的 tag 属性在搜索打分里的权重倍数上限。
    # 只在读取时生效：某特征的历史评分里满分占比越高，它在内容分里的权重越接近这个倍数。
    # 1.0 = 不加权；默认 1.5（满分占比 100% 时 ×1.5）。
    "pref_favorite_boost": 1.5,
    # 从已下载图库自动挖掘关键词（2026-12-16）。高分图的 tags 与人工维护的
    # `SEARCHABLE_TAGS` 取交集、排除回声/负面标签后，增量并入 `learned_keywords`
    # （与手填的 `default_keyword` 分区，手动词永不被自动删）。
    "learned_keywords": "",          # 自动维护区（逗号分隔），生效池 = default + learned
    "pref_auto_keywords": False,     # 自动维护开关（默认关：先走建议模式）
    "pref_auto_keyword_max": 5,      # 自动词数量上限
    "pref_auto_keyword_add": 2,      # 每轮最多新增几个
    "pref_auto_keyword_cooldown": 10,  # 两次自动更新之间至少隔多少条新评分
    "pref_mine_min_score": 7.0,      # 标签挖掘的正向样本最低分（0-10）
    "pref_keyword_pool_max": 24,     # 生效关键词池上限（手动词不计入淘汰）
    "pref_min_idf_images": 10,       # 样本少于这个数时 IDF 过滤不启用
    "pref_idf_cutoff": 0.5,          # 出现率超过这个比例视为通用词，权重压成 0
    # 内容分五个维度的权重（绝对值不重要，`_weighted_mean` 按"实际存在的维度"
    # 重新归一化，起作用的是它们之间的比例）。
    #
    # ⚠️ 主题 / 风格来自 tags，而 tags **只有详情接口才有**——搜索接口不返回，
    # 所以给 24 张候选打分时这两维通常缺席。配色 / 分类在搜索结果里就有，
    # **每张候选都算得出来**，所以它们才是细层在真实数据下的主力。
    # 这也是把分辨率从 0.20 降到 0.15 的原因：它曾经是唯一在场的维度，
    # 于是"按内容分挑图"实际等于"按分辨率挑图"（见 docs/fixed-defects.md D4）。
    "pref_w_theme": 0.30,            # 内容分里"主题"的权重（画的是什么）
    "pref_w_style": 0.25,            # 内容分里"风格"的权重（怎么画的）
    "pref_w_resolution": 0.15,       # 内容分里"分辨率适配"的权重
    "pref_w_color": 0.20,            # 内容分里"配色"的权重（搜索接口免费）
    "pref_w_category": 0.10,         # 内容分里"分类"的权重（搜索接口免费）
    "pref_ask_timeout": 60,          # 打分弹窗超时秒数（超时视为跳过）
    # 打分窗上三个大按钮（不喜欢 / 还行 / 喜欢）各自的分数，逗号分隔、必须升序。
    # 解析不出来就回默认值——这个键写坏绝不能让打分窗弹不出来（见 rating.parse_quick_scores）。
    "pref_quick_scores": "2,5,8",
    "pref_ask_only_if_active": True,  # 用户不在电脑前（5 分钟无输入）则不弹
    "pref_skip_idle_ms": 300000,     # "不在电脑前"的判定阈值（毫秒）
    "pref_keep_ratings": 500,        # 评分明细最多保留多少条
}

# 旧的默认窗口尺寸。老配置里如果是这个值，说明用户没手动调过，可以安全升级。
_LEGACY_WINDOW = (1280, 820)
_CURRENT_WINDOW = (1440, 900)

# 窗口几何的合法区间。上限不是"屏幕最大分辨率"，而是"再大就一定不是人手写的"
# ——Tk 拿到一个荒谬的数字会在 `geometry()` 上抛 TclError，那是启动路径。
_GEOM_MIN = 1
_GEOM_MAX = 10000

_lock = threading.RLock()


def _clamp(value: int, low: int, high: int) -> int:
    return low if value < low else (high if value > high else value)


def ensure_dirs() -> None:
    """确保配置目录、日志目录、缩略图缓存目录存在。"""
    for d in (CONFIG_DIR, LOG_DIR, THUMB_CACHE_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


class Config:
    """JSON 配置。读取时与默认值深合并，写入用原子替换，避免半截文件。"""

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self.path = Path(path)
        self._data: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        # 读到过一份能用的内容吗。False 时 **save() 一律拒绝写盘**——见 load()。
        self._read_ok = False
        self.load()

    # ------------------------------------------------------------ 读写
    def load(self) -> None:
        """读配置。**读不到时不许"当成默认值继续写"**。

        这个类最容易写错的地方：用默认值接着跑、下一次 `save()` 把磁盘上那份
        整份覆盖掉。用户会看到保存目录、主题、偏好参数全被重置，而日志里一个字
        都没有；`save_dir` 被重置还会让新壁纸落到别的目录、和 `downloaded.json`
        里记的旧路径对不上。`os.replace` 的原子性救不了这种**语义性**覆盖。

        所以两种失败分开处理（和 `store.py` / `wallpaper_history.py` 一个套路）：
          · **读的时候出错**（`OSError`，同步盘/杀软正占着句柄）——文件本身可能
            是完好的，**绝不覆盖**，本次会话不写盘（设置改动这次不落盘，
            但也没破坏任何东西，下次启动读到就好）；
          · **内容确实不是合法 JSON**（`ValueError`）——磁盘那份已经没有可解析的
            数据了，留证（`.bad-<时间戳>`）后照常重建。
        """
        with _lock:
            self._read_ok = False
            if not self.path.exists():
                self._read_ok = True          # 首次运行，没有文件是正常的
                return
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError as exc:
                _log.error("配置文件读取失败（本次会话不写盘，免得用默认值把它"
                           "整份覆盖掉）：%s：%s", self.path, exc)
                return
            try:
                raw = json.loads(text)
            except ValueError as exc:
                backup = self._backup_bad_file()
                _log.error("配置文件内容不是合法 JSON，已%s并改用默认值：%s：%s",
                           f"另存为 {backup.name}" if backup else "保留原样",
                           self.path, exc)
                self._read_ok = True
                return
            # 解析成功 = 读到了一份能用的内容，之后允许写盘
            self._read_ok = True
            if isinstance(raw, dict):
                self._data = _deep_merge(json.loads(json.dumps(DEFAULT_CONFIG)), raw)
                self._migrate(raw)

    def _backup_bad_file(self) -> Path | None:
        """把读不动的那份配置改名留证。改名失败就保持原样（不删、不覆盖）。"""
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.bad-{stamp}")
            os.replace(self.path, backup)
            return backup
        except OSError as exc:
            _log.warning("备份损坏的配置文件失败（保持原样）：%s", exc)
            return None

    def _migrate(self, raw: dict[str, Any]) -> None:
        """把老配置升到当前界面版本。

        注意要读**原始**配置里的 ui_rev：_deep_merge 只覆盖 base 里已有的键，
        新加的 ui_rev 会被默认值填上，看 self._data 就永远是新版了。

        只在窗口尺寸**恰好等于旧默认值**时才动它——那说明用户从没手动调过窗口大小，
        可以安全地放大到新默认；用户自己调过的尺寸一律保留。
        """
        try:
            rev = int(raw.get("ui_rev") or 1)
        except (TypeError, ValueError):
            rev = 1
        if rev >= 3:
            return
        if rev < 2:
            win = raw.get("window")
            if not isinstance(win, dict):
                win = {}
            try:
                size = (int(win.get("w") or 0), int(win.get("h") or 0))
            except (TypeError, ValueError):
                size = (0, 0)
            if size == _LEGACY_WINDOW:
                self._data["window"] = {
                    "w": _CURRENT_WINDOW[0], "h": _CURRENT_WINDOW[1],
                    "x": win.get("x"), "y": win.get("y"), "zoomed": False,
                }
        # v2 → v3：默认比例改为「自动（跟随最大显示屏）」。
        # 只迁移**恰好等于旧默认值**的配置，用户手动选过的不动。
        if raw.get("ratio") == RATIO_OLD_DEFAULT:
            self._data["ratio"] = RATIO_AUTO
        view = raw.get("search_view")
        if isinstance(view, dict) and view.get("ratio") == RATIO_OLD_DEFAULT:
            merged_view = self._data.get("search_view")
            if isinstance(merged_view, dict):
                self._data["search_view"] = {**merged_view, "ratio": RATIO_AUTO}
        self._data["ui_rev"] = DEFAULT_CONFIG["ui_rev"]
        self.save()

    def save(self) -> None:
        with _lock:
            if not self._read_ok:
                _log.error("配置这次没读到一份能用的内容，**拒绝写盘**"
                           "（否则会用默认值覆盖磁盘上的原文件）：%s", self.path)
                return
            ensure_dirs()
            tmp = self.path.with_suffix(".json.tmp")
            try:
                tmp.write_text(
                    json.dumps(self._data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(tmp, self.path)
            except OSError:
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------ 访问
    def get(self, key: str, default: Any = None) -> Any:
        with _lock:
            return self._data.get(key, DEFAULT_CONFIG.get(key, default))

    def set(self, key: str, value: Any) -> None:
        with _lock:
            self._data[key] = value

    def update(self, **kwargs: Any) -> None:
        with _lock:
            self._data.update(kwargs)

    def as_dict(self) -> dict[str, Any]:
        with _lock:
            return json.loads(json.dumps(self._data))

    def reset(self) -> None:
        with _lock:
            self._data = json.loads(json.dumps(DEFAULT_CONFIG))
            # 「恢复默认设置」是用户**明确**要求覆盖，这时候不该被 `_read_ok`
            # 拦着——它是"我知道要丢掉旧的"，和"读不到就悄悄丢"是两回事。
            self._read_ok = True

    # ------------------------------------------------------------ 派生值
    @property
    def save_dir(self) -> Path:
        return Path(self.get("save_dir") or DEFAULT_SAVE_DIR)

    def window_geometry(self) -> tuple[int, int, int | None, int | None]:
        """窗口几何。任何一项不是数字、或者数字离谱到不能当坐标用，就退回默认值。

        配置文件是手改得动的：把 w 写成 `"1440px"` 不该让程序起不来。
        （真踩过：原来这里直接 `int(w.get("w"))`，抛出的 ValueError 是在
        `WallpaperPickerApp.__init__` → `_restore_geometry()` 里，没人接，
        程序静默退出——`--noconsole` 的打包版连报错都看不到。）

        **光"能转成 int"还不够**。`as_int` 只保证类型，不保证量级：
        - `"w": -5` → 负数；
        - `"w": true` → `bool` 是 `int` 的子类，得到 `1`，窗口 1 像素宽；
        - `"w": 1e20` → 一个合法但荒谬的整数，`geometry()` 直接抛 `TclError`，
          而**居中那条分支外面没有 try**，启动即崩。

        所以这里统一夹到 `[_GEOM_MIN, _GEOM_MAX]`，让调用方拿到的一定是个
        能塞进 geometry 字符串的数。

        `x` / `y` **各自独立**兜底（单测锁着这个契约）：只坏了一个的话，坏的那个
        是 None、另一个照常返回。"半对坐标就别用"是调用方的事——
        `ui/app.py::_restore_geometry` 本来就要求两个都非 None 才用，
        只给一个就自动居中，两边不重复做同一件事。
        """
        w = self.get("window")
        if not isinstance(w, dict):     # 被改成了字符串/数字之类，当没设置
            w = {}
        width = _clamp(as_int(w.get("w"), 1280), _GEOM_MIN, _GEOM_MAX)
        height = _clamp(as_int(w.get("h"), 820), _GEOM_MIN, _GEOM_MAX)
        x = as_opt_int(w.get("x"))
        y = as_opt_int(w.get("y"))
        if x is not None:
            # 坐标允许是负的（副屏在主屏左边），但同样不能离谱
            x = _clamp(x, -_GEOM_MAX, _GEOM_MAX)
        if y is not None:
            y = _clamp(y, -_GEOM_MAX, _GEOM_MAX)
        return width, height, x, y

    def window_maximized(self) -> bool:
        """上次关闭时主窗口是否处于最大化状态。

        单独一个方法而不是塞进 `window_geometry()` 的返回值：那个 4 元组
        是单测锁着的契约，改签名会牵动一圈调用点。键没登记/被手改坏时按 False。
        """
        w = self.get("window")
        return bool(w.get("zoomed")) if isinstance(w, dict) else False

    def history_view(self) -> dict[str, Any]:
        """历史页的视图状态（列宽 / 隐藏的列 / 排序列 / 排序方向）。

        跟 window_geometry() 一个道理：这些值是"用户拖得动、也可能被别的版本
        写坏"的，读的时候一律兜底，别让一个 `"150px"` 把历史页带崩。

        `hidden` 只做"字符串列表"这一层校验；**认不认得这些列名是历史页的事**
        （列定义在 `ui/history_tab.py`，config 不该反过来 import 界面）。
        """
        raw = self.get("history_view")
        if not isinstance(raw, dict):
            raw = {}
        cols = raw.get("columns")
        if not isinstance(cols, dict):
            cols = {}
        widths: dict[str, int] = {}
        for key, value in cols.items():
            width = as_int(value, 0)
            if width > 0:
                widths[str(key)] = width
        hidden = raw.get("hidden")
        if not isinstance(hidden, (list, tuple)):
            hidden = []
        return {
            "columns": widths,
            "hidden": [str(k) for k in hidden if str(k or "").strip()],
            "sort_by": str(raw.get("sort_by") or ""),
            "sort_desc": bool(raw.get("sort_desc", True)),
        }

    def set_history_view(self, **changes: Any) -> None:
        """改历史页视图状态并落盘。

        `set()` 是整键替换（没有嵌套 update），所以要读-改-写，否则改列宽会把
        排序列一起抹掉。
        """
        raw = self.get("history_view")
        if not isinstance(raw, dict):
            raw = {}
        merged = dict(raw)
        merged.update(changes)
        self.set("history_view", merged)
        self.save()

    def search_view(self) -> dict[str, Any]:
        """搜索页上次用的筛选条件（N15）。

        跟 `history_view()` 一个道理：这些值是"用户改得动、也可能被别的版本写坏"的，
        读的时候一律兜底——类型不对就回默认值，别让一个 `"sorting": 123`
        把搜索页带崩。**认不认得这些值由搜索页负责**（config 不该反过来 import 界面）。
        """
        raw = self.get("search_view")
        if not isinstance(raw, dict):
            raw = {}
        defaults: dict[str, Any] = DEFAULT_CONFIG["search_view"]
        out: dict[str, Any] = {}
        for key, default in defaults.items():
            value = raw.get(key, default)
            # 类型对不上就当没写过。bool 要单独判：`isinstance(True, int)` 是 True，
            # 反过来 `isinstance(1, bool)` 是 False —— 这里 default 是 bool 的键
            # 只有两个，用严格类型比对就够。
            if isinstance(default, bool):
                out[key] = value if isinstance(value, bool) else default
            elif isinstance(value, type(default)):
                out[key] = value
            else:
                out[key] = default
        return out

    def set_search_view(self, **changes: Any) -> None:
        """改搜索页筛选条件并落盘。读-改-写，理由同 `set_history_view`。"""
        merged = self.search_view()
        merged.update(changes)
        self.set("search_view", merged)
        self.save()


def as_int(value: Any, fallback: int) -> int:
    """能转成 int 就用它，否则用兜底值。不抛异常。

    配置项是"用户手改得动、也可能被别的版本写坏"的，读的时候一律走这里，
    别直接 `int(...)`——`int("1440px")` 抛的 ValueError 如果发生在启动路径上，
    打包版（`--noconsole`）会静默退出，用户只看到"双击没反应"。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def as_opt_int(value: Any) -> int | None:
    """同上，但没值/转不了就回 None（表示"让程序自己决定"）。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_float(value: Any, fallback: float) -> float:
    """同 as_int，但用于浮点配置项（学习率、温度、权重这类）。

    额外拒绝 nan/inf：JSON 里手写一个 `1e999` 会解析成 inf，后面拿它算 softmax
    会得到 nan 概率，`random.choices` 直接抛异常。
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return fallback
    if out != out or out in (float("inf"), float("-inf")):   # nan / inf
        return fallback
    return out


def clamp(value: float, low: float, high: float) -> float:
    """夹到 [low, high]。配置项可以从界面手改，用它兜住越界值。"""
    if value < low:
        return low
    if value > high:
        return high
    return value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """把 override 合并进 base：只覆盖 base 里已有的键，忽略未知键。"""
    for k, v in override.items():
        if k not in base:
            continue
        if isinstance(base[k], dict) and isinstance(v, dict):
            base[k] = _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


_cfg: Config | None = None


def get_config() -> Config:
    """全局单例配置。"""
    global _cfg
    with _lock:
        if _cfg is None:
            _cfg = Config()
        return _cfg
