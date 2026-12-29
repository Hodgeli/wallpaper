"""偏好学习：打分统计、EWMA 更新、IDF 过滤、softmax 加权抽样、Thompson Sampling。

设计文档见 docs/preference-learning-design.md。这里只放纯逻辑——不碰 UI、
不碰网络、不碰配置文件的落盘，方便单元测试。

三层结构：
    Stat            —— 单个特征（某个 tag / 某个关键词）的带权 EWMA + 时间衰减
    PreferenceStore —— 全部统计的容器 + ratings.json 持久化
    BanditPool      —— Thompson Sampling，决定"这次搜哪个关键词"
    pick_weighted() —— softmax 软权重，决定"搜回来的这批里挑哪张"

**这个模块里任何异常都不允许冒泡到换壁纸主流程**（打包版是 --noconsole，
栈一崩用户只看到"双击没反应"）。调用方一律走 `safe_*` 包装，或自己 try/except。
"""
from __future__ import annotations

import colorsys
import json
import math
import os
import random
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .config import (
    DEFAULT_CONFIG,
    RATINGS_PATH,
    Config,
    as_float,
    as_int,
    clamp,
    ensure_dirs,
    get_config,
)
from .logsetup import get_logger

log = get_logger("prefs")

RATINGS_VERSION = 2

# 中性分：没有信息时的默认值，也是时间衰减的回归目标
NEUTRAL = 5.0

# 满分：打分窗的星标 / 10 分。这类评分会给相关特征的 fav_count 记一笔，
# 搜索打分时按"满分占比"放大该特征的权重（见 favorite_multiplier）。
FAVORITE_SCORE = 10.0

# 「换回上一张」记的弱负分，以及它用的 α 缩放。
#
# 为什么是"偏低的分数 + 减半的 α"而不是 0 分：0 分会连坐这张图上那些其实无辜的
# 标签（比如 `nature`），一次误触就能把一个主题整体压下去；而完全不记（NEUTRAL）
# 又等于把"我看了、明确不要"这个信号扔掉。折中成"有方向、但很轻"。
REJECT_SCORE = 3.0
REJECT_ALPHA_SCALE = 0.5

# 「从历史页翻出来重新用」记的弱正样本（N23）。
#
# 它**不是一次评分**："我复用了它"不等于"我给它打 7 分"——所以用一个固定的
# 偏正分数 + 更小的 α（0.3），让它能慢慢影响统计、但压不过真正的评分。
REUSED_SCORE = 7.0
REUSED_ALPHA_SCALE = 0.3

# 「负向组合」的门槛：总分不超过它就算"这组主题 × 风格被否掉了"。
# 取 4 而不是 5：5 分是"还行"，不该当成否定——把它算进去会让组合表迅速变脏。
COMBO_NEG_SCORE = 4.0

# 同一个坏组合累计到这个次数就**不再拿它做探索**。
# 2 次：一次可能是偶然（那批图整体质量差），两次就值得认了。
COMBO_NEG_LIMIT = 2

# 反差探索的素材门槛。
EXPLORE_THEME_MIN_AVG = 7.5      # 主题均分到这个数才算"你喜欢的"
EXPLORE_THEME_MIN_COUNT = 3      # 而且至少要有这么多个有效样本，别拿一次高分当结论
EXPLORE_STYLE_MAX_AVG = 5.5      # 风格均分不超过它算"你不喜欢的"
EXPLORE_STYLE_MAX_COUNT = 1.0    # 样本少于这个数算"你还没试过的"（一样值得探索）

# 「按偏好优化默认关键词」用的候选词表（2026-12-10 加）。
#
# ⚠️ 为什么**必须人工维护**、不能直接从 `theme_stats` / `style_stats` 里挑词：
# tag 里有一大半是"描述这张图"而不是"能拿来搜的词"——`smiling`（7.55 分）、
# `centered`（7.03）、`ArtStation`、`watermarked`、`signature`、`standing`。
# 它们均分很高（因为多半出现在好图上），但拿去做搜索关键词只会搜出一堆废图，
# 甚至 `watermarked` 会**专门搜出带水印的图**。所以这里只放"确定能被 wallhaven
# 当搜索词用、且语义上值得要"的词，评分只用来给它们排序。
SEARCHABLE_TAGS: tuple[str, ...] = (
    # 动漫 / 二次元（本机统计里最强的一档）
    "anime", "anime girls", "anime landscape", "manga", "studio ghibli", "one piece",
    # 赛博 / 科幻
    "cyberpunk", "cyberpunk anime", "sci-fi", "futuristic", "robot", "mecha",
    "steampunk", "space", "nebula", "planet", "stars", "spaceship",
    # 自然 / 风景
    "nature", "landscape", "mountains", "forest", "trees", "sky", "clouds",
    "snow", "winter", "autumn", "ocean", "lake", "river", "water", "sunset",
    "sunrise", "night", "aurora", "milky way", "desert", "flowers", "rain",
    # 城市 / 建筑
    "city", "cityscape", "city lights", "architecture", "abstract",
    # 画法 / 风格
    "minimalism", "monochrome", "digital art", "concept art", "watercolor",
    "pixel art", "photography", "long exposure", "macro", "video game art",
    # 其他常见题材
    "cat", "dog", "animals", "birds", "portrait", "samurai", "sword", "fantasy",
)


# 语料 / 偏好统计的默认值都从 DEFAULT_CONFIG 取，**不再各写一份**。
# 以前 DEFAULT_CONFIG、PrefParams、设置页面板三处各写一遍默认值，改一处
# 另外两处不报错、只是静默不一致（见 docs/fixed-defects.md D11）。
_D = DEFAULT_CONFIG

# --------------------------------------------------------------------- tag 分类
# wallhaven 的每个 tag 都带 category，这是"主题"和"风格"能分开建模的基础。
# 归类依据是实测样本（docs/preference-learning-design.md §2.3）。

# 主题：画的是什么
THEME_CATEGORIES = frozenset({
    "Nature", "Landscapes", "Cities", "Plants", "Animals", "People",
    "Architecture", "Space", "Games", "Countries", "Location",
    "History", "Music", "Objects", "Vehicles", "Sports", "Weapons",
    "Technology",
})

# 风格：怎么画的
STYLE_CATEGORIES = frozenset({
    "Art & Design", "Digital", "Traditional", "Photography", "Artists",
})

# 整个类目都不参与学习的 tag category。
#
# 为什么需要这一条（实测教训）：`People` 和 `Clothing` 下面的 tag 几乎全是
# 人物的外观细节——`blonde` / `bangs` / `blue eyes` / `crying` / `bare shoulders`
# / `necklace`。搜 `steampunk` 出来的一张图，24 个 tag 里有 17 个是这类词。
# 它们出现率很低（不像 `artwork` 那样到处都是），所以 IDF 抓不住它们：
# 一个只出现过 1 次的 `blonde` 会被 IDF 判为"很有区分度"从而给满分权重，
# 结果就是系统认真学会了"你喜欢金发"。
#
# `Series` / `Fictional Characters` / `Characters` 同理排除，理由是实测发现
# 这些类目下全是**具体作品名和角色全名**：`Cyberpunk: Edgerunners`、
# `Lucyna Kushinada (Cyberpunk: Edgerunners)`、`Straw Hat Pirates`、
# `Princess Mononoke`。它们每个都只会出现一次，学不到任何可推广的偏好
# ——"喜欢《赛博朋克：边缘行者》"不是一个能用来挑图的信号，
# 真正有用的是 `cyberpunk` 这种风格词（它在 Art & Design 类，归风格）。
#
# 代价：人物/人像作为一个"题材"确实学不到了。这是有意的取舍——比起学会
# "喜欢 blonde"这种伪偏好，丢掉"喜欢人像"这个尚可接受的偏好更划算。
EXCLUDED_CATEGORIES = frozenset({
    "People", "Clothing", "Miscellaneous", "Companies & Logos",
    "Other", "Other Figures", "Series", "Fictional Characters", "Characters",
})

# 名字里带括号的 tag 一律丢弃。这类基本都是 `角色名 (作品名)` 的消歧写法，
# 是一次性信号，学它没意义。实测这类词占 3%。
_TAG_NAME_MAX_LEN = 24

# 无条件丢弃的 tag（精确匹配，大小写不敏感）。
# 这些是"技术规格"和"构图指令"，不是题材也不是风格，学了只会污染偏好。
# 注意 artwork / digital art / illustration 本来就是有效的风格信号，但它们
# 在实测里出现率过高（19 条里各出现 8 次），会淹没更细的风格差异，所以也丢。
TAG_BLOCKLIST = frozenset({
    # 分辨率 / 技术规格
    "4k", "8k", "1080p", "2k", "5k", "high resolution", "hd wallpaper",
    "wallpaper", "dual monitor", "ultrawide", "16:9", "16:10", "21:9",
    # 构图指令
    "looking at viewer", "simple background", "white background",
    "black background", "blurry background", "gradient background",
    "close-up", "full body", "upper body", "from behind",
    # 无区分度
    "artwork", "digital art", "illustration", "anime screenshot",
    "fan art", "concept art", "render", "3d", "oc",
})

# 一些 tag 的分类不明确/易变，但语义上确定属于某一维。硬编码兜底。
# 这些词优先于 EXCLUDED_CATEGORIES 生效——它们的 category 可能是 People
# 之类被整体排除的类目，但语义上是很明确的题材/风格，不该跟着陪葬。
_FORCE_STYLE = frozenset({
    "minimalism", "minimalist", "abstract", "surreal", "impressionism",
    "watercolor", "vector", "pixel art", "line art", "monochrome",
    "flat design", "low poly", "cyberpunk", "steampunk", "vaporwave",
    "synthwave", "retro", "vintage", "photorealistic", "realistic",
    "photography", "anime", "manga", "comic", "sketch", "painting",
})
_FORCE_THEME = frozenset({
    "landscape", "nature", "forest", "mountains", "ocean", "sky", "space",
    "city", "cityscape", "architecture", "portrait", "sci-fi", "fantasy",
    "samurai", "knight", "warrior", "sword", "dragon", "robot", "mecha",
    "astronaut", "spaceship", "planet", "nebula", "galaxy", "cat", "dog",
    "bird", "wolf", "fox", "deer", "horse", "flower", "tree", "waterfall",
    "sunset", "sunrise", "night", "winter", "autumn", "snow", "rain",
})


# --------------------------------------------------------------------- 配色 / 分类
# 这两个维度存在的唯一理由：**搜索接口免费返回它们**。
#
# tags 只有详情接口才有，而给 24 张候选各发一次详情会直接撞 45 次/分钟限流。
# 所以"这批里挑哪张"（细层 softmax）过去实际只能按分辨率排序——主题和风格的
# 权重整段失效。配色（`colors`）和分类（`category`）都在搜索结果里，
# 每张候选都算得出来，于是细层第一次能真正参与挑选。
#
# 键都带前缀，避免和 tag 名字撞车：wallhaven 真有叫 `blue` / `anime` 的 tag，
# 而 `tag_doc_freq` 里存的是 tag 名——不加前缀的话两边的统计会互相污染。
COLOR_PREFIX = "color:"
CATEGORY_PREFIX = "cat:"

# 12 个色相（每 30°）× 3 档明度 = 36 个桶。
#
# 为什么不直接学 hex：取值空间是 1600 万，永远攒不出统计意义；而人对颜色的
# 感知本来就是粗粒度的（"偏蓝的暗色"，不是 "#1a2b3c"）。
COLOR_HUES = ("red", "orange", "yellow", "lime", "green", "teal",
              "cyan", "azure", "blue", "violet", "magenta", "pink")

# 只有这三类（wallhaven 的 `category` 字段）。它们不参与 IDF——
# 三个类别各占约三分之一，"出现率"没有区分度可言。
CATEGORY_NAMES = frozenset({"general", "anime", "people"})


def color_bucket(hex_color: Any) -> str | None:
    """一个 hex 色值 → 桶名（如 `color:blue_dark`）。解析不了返回 None。

    解析不了就当"这张图没有这个颜色"，绝不抛异常——配色只是加分项，
    不该因为它把一次打分弄丢。

    **幂等**：喂进来的已经是桶名（`color:xxx`）时原样返回。`record_rating()`
    收的两种都认（原始 hex 或已分桶的名字），调用方多归一化一次也不会出岔子——
    不然"键对不上"这种事只会表现为"统计里永远没有数据"，不报错（真踩到过）。
    """
    text = str(hex_color or "").strip()
    if text.startswith(COLOR_PREFIX):
        return text
    text = text.lstrip("#")
    if len(text) == 3:                       # `#abc` 是 `#aabbcc` 的简写
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return None
    try:
        r, g, b = (int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None
    try:
        h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    except (ValueError, ZeroDivisionError):
        return None
    # 饱和度太低就是灰阶，色相没有意义（黑白灰在 HSV 里的 h 是任意的）
    hue = "gray" if s < 0.15 else COLOR_HUES[int(h * 12) % 12]
    tone = "dark" if v < 0.33 else ("mid" if v < 0.72 else "light")
    return f"{COLOR_PREFIX}{hue}_{tone}"


def color_buckets(colors: Iterable[Any]) -> list[str]:
    """一串色值 → 去重后的桶名列表（顺序保留）。

    同一张图里重复的桶只留一个：wallhaven 一张图最多给 5 个主色，
    同色系的两三个色值常常落进同一个桶。原始 hex 和已分桶的名字都能喂进来。
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in colors or ():
        name = color_bucket(raw)
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def category_key(category: Any) -> str:
    """`category` 字段 → 统计键（`cat:anime`）。认不出来的返回空串。

    **幂等**：喂进来的已经是 `cat:anime` 时原样返回——`record_rating()` 收的
    就是归一化后的键（和明细里存的一致），调用方多归一化一次不该出岔子。
    """
    name = str(category or "").strip().lower()
    if name.startswith(CATEGORY_PREFIX):
        name = name[len(CATEGORY_PREFIX):]
    return f"{CATEGORY_PREFIX}{name}" if name in CATEGORY_NAMES else ""



# --------------------------------------------------------------------- Stat
class Stat:
    """单个特征的带权 EWMA 统计。

    存 `avg`（平均分，0~10）和 `count`（加权有效样本数），不存全历史——
    EWMA 的意义就在这里：增量更新，O(1)，内存恒定。
    """

    __slots__ = ("avg", "count", "raw_count", "updated_at", "updated_seq",
                 "fav_count")

    def __init__(self, avg: float = NEUTRAL, count: float = 0.0,
                 raw_count: int = 0, updated_at: str = "",
                 updated_seq: int = 0, fav_count: float = 0.0) -> None:
        self.avg = avg
        self.count = count
        self.raw_count = raw_count
        self.updated_at = updated_at or _now()
        # 上次被更新时"这是第几次有效评分"。**只给"按次数衰减"用**（N22）：
        # 时间模式看 `updated_at`，次数模式看它。两个都存着，切换模式不用迁移。
        self.updated_seq = updated_seq
        # 满分（10 分）样本的加权计数。读取时按 fav_count/count 的衰减后占比
        # 放大该特征的搜索权重；老文件没有这个键，默认 0 即"还没记过满分"。
        self.fav_count = fav_count

    # ---------------------------------------------------------- 更新
    def update(self, score: float, weight: float = 1.0, alpha: float = 0.30,
               seq: int = 0, *, favorite: bool = False) -> None:
        """吃进一次评分。

        weight 是特征的置信权重（IDF 算出来，0~1）。权重低 → 有效学习率低，
        即"这个词不够有区分度，别太当真"。它同时压低 count 的增长，
        让这个特征在后面被当作"样本不足"对待。

        `favorite=True`（总分 10）时额外累加 `fav_count`，供读取时的满分加权用；
        avg/count 的更新与普通评分完全一致（满分本身也照常把均分往 10 推）。

        `seq` 是当前的评分序号（见 `Stat.updated_seq`）。
        """
        if weight <= 0:
            return
        score = clamp(float(score), 0.0, 10.0)
        eff_alpha = clamp(alpha * weight, 0.0, 1.0)
        self.avg = eff_alpha * score + (1.0 - eff_alpha) * self.avg
        self.count += weight
        if favorite:
            self.fav_count += weight
        self.raw_count += 1
        self.updated_at = _now()
        if seq > 0:
            self.updated_seq = seq

    # ---------------------------------------------------------- 读取
    def decayed_avg(self, now: datetime | None = None,
                    half_life_days: float = 90.0, *,
                    seq: int | None = None,
                    half_life_count: float = 0.0) -> float:
        """带衰减的平均分：长期没被碰过的偏好向中性分 5.0 回归。

        惰性衰减——只在读取时算，不遍历全部统计去重写，省开销。
        注意乘的是 (avg - NEUTRAL)，所以衰减只是让"强烈的偏好"变温和，
        不会把分数整体拉低；`d` 永不归零，偏好不会丢失。

        两种模式（N22）：

        * **按时间**（默认）：`half_life_days` 天回归一半。适合天天用的人。
        * **按次数**：每 `half_life_count` 次有效评分回归一半。给低频用户
          ——一周换两次的话，90 天半衰期几乎等于不衰减，而口味变化在低频
          用户身上反而更明显。

        传了 `seq` 且 `half_life_count > 0` 才走次数模式；否则回落到时间模式
        （这样老的调用点一行都不用改）。
        """
        return NEUTRAL + (self.avg - NEUTRAL) * self.decay_factor(
            now, half_life_days, seq=seq, half_life_count=half_life_count)

    def decay_factor(self, now: datetime | None = None,
                     half_life_days: float = 90.0, *,
                     seq: int | None = None,
                     half_life_count: float = 0.0) -> float:
        """当前衰减系数 d（0~1）。时间 / 次数两种模式的判断只在这里写一遍。

        `decayed_avg` 和 `favorite_multiplier` 共用它——各写一份的话，
        切到"按次数"时总有一处会悄悄沿用时间模式。
        """
        if seq is not None and half_life_count > 0:
            span = int(seq) - int(self.updated_seq)
            if span <= 0:
                return 1.0
            return 0.5 ** (span / half_life_count)
        if half_life_days <= 0:
            return 1.0
        return _decay_factor(self.updated_at, now, half_life_days)

    def to_dict(self) -> dict[str, Any]:
        return {
            "avg": round(self.avg, 4),
            "count": round(self.count, 4),
            "raw_count": self.raw_count,
            "updated_at": self.updated_at,
            "updated_seq": self.updated_seq,
            "fav_count": round(self.fav_count, 4),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Stat:
        if not isinstance(raw, dict):
            return cls()
        return cls(
            avg=as_float(raw.get("avg"), NEUTRAL),
            count=as_float(raw.get("count"), 0.0),
            raw_count=int(as_int(raw.get("raw_count"), 0)),
            updated_at=str(raw.get("updated_at") or ""),
            # 老文件没有这个键 → 0 = "从没按次数衰减过"，正是该有的初始值
            updated_seq=int(as_int(raw.get("updated_seq"), 0)),
            fav_count=as_float(raw.get("fav_count"), 0.0),
        )


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_dt(text: str) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _decay_factor(updated_at: str, now: datetime | None,
                  half_life_days: float) -> float:
    """0.5 ** (days / half_life)。时间戳读不出来就当没衰减（d=1）。"""
    then = _parse_dt(updated_at)
    if then is None:
        return 1.0
    ref = now or datetime.now()
    try:
        days = (ref - then).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return 1.0
    if days <= 0:
        return 1.0
    return 0.5 ** (days / half_life_days)


# --------------------------------------------------------------------- tag 归类
def _looks_like_proper_noun(name: str) -> bool:
    """判断 tag 是不是"具体作品/角色名"这类一次性信号。

    实测的噪音形态：
        作品名     Cyberpunk: Edgerunners · Netflix TV Series · Princess Mononoke
        角色名     Lucyna Kushinada (Cyberpunk: Edgerunners) · Straw Hat Pirates
        人物名     Ismail Inceoglu（画师名，在 Artists 类，另有用途）

    共同特征是**每个词首字母大写**——wallhaven 的题材/风格词都是全小写
    （`forest` / `minimalism` / `digital art`），专有名词则保持原写法。
    所以"词数 ≥ 2 且每个词都首字母大写"是个很干净的判据。

    例外：`Mount Fuji` / `New York` 这类地名也是首字母大写，它们其实是有用的
    题材。但 `Countries` / `Location` 类目下面的地名大多单词（`Japan`），
    而多词地名相对少见，为它放宽判据不值得——宁可漏学几个地名，
    也不要让统计表被一次性作品名塞满。
    """
    if "(" in name:
        return True
    words = [w for w in name.replace("-", " ").split() if w]
    if len(words) < 2:
        return False
    return all(w[:1].isupper() for w in words if w[:1].isalpha())


def tag_bucket(tag: dict[str, Any]) -> str | None:
    """判断一个 tag 属于 'theme' / 'style' / None（丢弃）。

    tag 是 wallhaven 详情接口返回的结构：{"name": ..., "category": ...}。
    传进来的东西不一定是 dict（接口结构变化、旧版本写坏了数据），一律兜底。
    """
    if not isinstance(tag, dict):
        return None

    name = str(tag.get("name") or "").strip()
    if not name or name.lower() in TAG_BLOCKLIST:
        return None
    # 一次性信号：`角色名 (作品名)` 这种消歧写法，以及过长的具体作品名。
    # 它们每个只会出现一次，学了只会让统计表膨胀，学不到可推广的偏好。
    if len(name) > _TAG_NAME_MAX_LEN or _looks_like_proper_noun(name):
        return None

    cat = str(tag.get("category") or "").strip()

    lowered = name.lower()
    # force 名单优先于 category 排除：少数词的分类不可靠，但语义明确。
    # 注意这里的顺序——先看 force 名单，再看 EXCLUDED_CATEGORIES。
    if lowered in _FORCE_STYLE:
        return "style"
    if lowered in _FORCE_THEME:
        return "theme"

    # 整个类目排除（人物外观细节等伪偏好，见 EXCLUDED_CATEGORIES 的说明）
    if cat in EXCLUDED_CATEGORIES:
        return None

    if cat in STYLE_CATEGORIES:
        return "style"
    if cat in THEME_CATEGORIES:
        return "theme"
    return None


def split_tags(tags: Iterable[Any]) -> tuple[list[str], list[str]]:
    """把详情接口的 tags 列表拆成 (主题名列表, 风格名列表)。"""
    themes: list[str] = []
    styles: list[str] = []
    for tag in tags or []:
        if not isinstance(tag, dict):
            continue
        bucket = tag_bucket(tag)
        name = str(tag.get("name") or "").strip()
        if not name:
            continue
        if bucket == "theme":
            themes.append(name)
        elif bucket == "style":
            styles.append(name)
    return themes, styles


def tag_names(tags: Iterable[Any]) -> list[str]:
    """只取名字，用于存进 downloaded.json。"""
    out: list[str] = []
    for tag in tags or []:
        if isinstance(tag, dict):
            name = str(tag.get("name") or "").strip()
            if name:
                out.append(name)
        elif isinstance(tag, str) and tag.strip():
            out.append(tag.strip())
    return out


# --------------------------------------------------------------------- 分辨率适配度
def fit_score(dimension_x: Any, dimension_y: Any,
              monitors: list[dict] | None = None,
              fill_mode: str = "fill") -> float:
    """客观的"分辨率适配度"，0~1。

    这不是品味判断，是信息损失的量化：一张 8000x5000 的图在 fill 模式下填进
    1920x1080，会被裁掉一大半；一张 1280x720 的图会被拉伸模糊。两种损失都能算。

    权重上更看重"裁掉多少"（0.6）而不是"够不够清晰"（0.4）——裁切丢掉的内容
    是找不回来的，而略低于屏幕分辨率在观看距离上通常看不出来。
    """
    try:
        dx = float(dimension_x or 0)
        dy = float(dimension_y or 0)
    except (TypeError, ValueError):
        return 0.5
    if dx <= 0 or dy <= 0:
        return 0.5

    if monitors:
        # 选一台和图片方向匹配的显示器（竖图优先匹配竖屏显示器），而不是
        # 跨显示器各取最大宽/最大高——后者在横竖屏混用时拼出一个两边都不存在
        # 的分辨率，会把竖屏壁纸的适配度算歪。
        def _area(m: dict) -> int:
            return max(0, int(m.get("width") or 0)) * max(0, int(m.get("height") or 0))

        matching = [
            m for m in monitors
            if _area(m) > 0 and (
                (dx > dy and int(m.get("width") or 0) > int(m.get("height") or 0))
                or (dy > dx and int(m.get("height") or 0) > int(m.get("width") or 0))
                or (dx == dy and int(m.get("width") or 0) == int(m.get("height") or 0))
            )
        ]
        pool = matching or monitors
        best = max(pool, key=lambda m: (_area(m), bool(m.get("primary"))))
        tw = int(best.get("width") or 0)
        th = int(best.get("height") or 0)
    else:
        tw = th = 0
    if tw <= 0 or th <= 0:
        tw, th = 1920, 1080
    target_ar = tw / th

    img_ar = dx / dy
    scale = min(dx / tw, dy / th)
    sharp = clamp(scale, 0.0, 1.0)      # >=1 表示像素够用，满分

    mode = (fill_mode or "fill").strip().lower()
    if mode == "fill":
        # 等比铺满 + 裁掉溢出：看保留了多少面积
        keep = (target_ar / img_ar) if img_ar >= target_ar else (img_ar / target_ar)
        return clamp(0.6 * clamp(keep, 0.0, 1.0) + 0.4 * sharp, 0.0, 1.0)
    if mode in ("fit", "center"):
        # 完整显示 + 留黑边：看比例差多少
        ar_pen = 1.0 - abs(img_ar - target_ar) / target_ar
        return clamp(0.6 * clamp(ar_pen, 0.0, 1.0) + 0.4 * sharp, 0.0, 1.0)
    if mode == "stretch":
        # 强制拉伸：比例无所谓，只看会不会被放大
        return clamp(sharp, 0.0, 1.0)
    # tile：够大就行
    return 1.0 if dx >= tw else 0.5


def fit_score_cached(dimension_x: Any, dimension_y: Any,
                     fill_mode: str = "fill") -> float:
    """带显示器缓存的版本——list_monitors() 每次要枚举 Win32 显示器，
    在给 24 张候选打分时不该调 24 次。"""
    global _monitor_cache
    if _monitor_cache is None:
        try:
            from .winwall import list_monitors
            _monitor_cache = list_monitors()
        except Exception:      # 非 Windows / 枚举失败
            _monitor_cache = []
    return fit_score(dimension_x, dimension_y, _monitor_cache, fill_mode)


_monitor_cache: list[dict] | None = None
# 显示器列表只缓存一次（进程生命周期内）。换屏 / 改分辨率之后要重启程序——
# 原来有个 `reset_monitor_cache()` 是干这个的，但**从来没有人调用**，
# 留着只会让人以为"这里会跟着变"。真要支持热插拔，得在 UI 那边监听显示变更，
# 而不是留一个没人调的复位函数。


# --------------------------------------------------------------------- 配置读取
# 设置页「高级参数」的**唯一规格**：键 → (显示名, 下限, 上限, 步长, 说明)。
#
# 为什么放这里而不是放 `ui/prefs_panel.py`：这些上下限就是 `PrefParams` 的夹取
# 范围，两边各写一份迟早会不一致（面板允许填 20、PrefParams 夹到 10，用户会看到
# "填了没用"）。以前面板内部还把它抄了两遍（渲染 Spinbox 一份、提交校验一份），
# 现在是同一份（见 docs/fixed-defects.md D11）。
ADV_PARAM_SPECS: tuple[tuple[str, str, float, float, float, str], ...] = (
    ("pref_alpha", "学习率 α", 0.01, 1.0, 0.05,
     "越大越「喜新厌旧」，只记得最近几次评分；越小越稳，但要更久才能学会。"),
    ("pref_half_life_days", "遗忘半衰期（天）", 1, 3650, 10,
     "老偏好过多久向中性分 5.0 回归一半。填 0 表示永不遗忘。"),
    ("pref_warmup_count", "冷启动样本数", 0, 500, 1,
     "这么多有效评分之前保持完全均匀随机，不会被少量数据带偏。"),
    ("pref_weight_cap", "权重上限（倍）", 1.0, 20.0, 0.5,
     "最高分的那一项最多比均匀概率高多少倍。越大越「胆子大」。"),
    ("pref_temp", "softmax 温度", 0.1, 20.0, 0.5,
     "越大越接近均匀（温和）；越小越集中在高分项（激进）。"),
    ("pref_floor", "地板概率", 0.0, 0.25, 0.01,
     "每一张图的最低被抽中概率，防止信息茧房。"),
    ("pref_keyword_floor", "关键词地板概率", 0.0, 0.5, 0.01,
     "每个关键词的最低被选中概率，防止某个词被永久拉黑。"),
    ("pref_explore_p", "惊喜概率", 0.0, 0.25, 0.01,
     "以多大概率走「反差探索」：用你喜欢的主题 × 你评分低的风格去搜一批图。"
     "0 = 关掉。上限 0.25——再高就不叫惊喜，叫系统坏了。"),
    ("pref_explore_cooldown", "惊喜冷却（次）", 0, 50, 1,
     "两次惊喜之间至少隔几次普通换图。连着两张跨界图会让人觉得它不懂你。"),
    ("pref_reuse_p", "复用图库概率", 0.0, 1.0, 0.05,
     "「随机换一张」时以多大概率**不下载新图**，直接从本地图库里挑一张你打过"
     "高分的。0 = 关掉；1.0 = 每次都复用（调试用）。只在你没指定关键词时生效。"),
    ("pref_reuse_min_score", "复用图库的最低分", 0.0, 10.0, 0.5,
     "只有评分不低于这个分数的图才会被复用。低于它的图你其实不想再看。"),
    ("pref_favorite_boost", "满分加权倍数", 1.0, 3.0, 0.1,
     "满分（10 分）壁纸的标签在搜索打分里最多放大多少倍权重。"
     "按该特征历史评分中满分所占比例线性生效；1.0 = 不加权。"),
    ("pref_mine_min_score", "标签挖掘最低分", 0.0, 10.0, 0.5,
     "从已下载图库挖关键词时，只有评分不低于这个分数的图才提供正面证据。"),
    ("pref_auto_keyword_max", "自动关键词上限", 1, 20, 1,
     "偏好自动维护区（learned_keywords）最多保留几个词。手填的默认关键词不占这个名额。"),
    ("pref_auto_keyword_add", "每轮最多新增", 1, 10, 1,
     "每次自动更新最多往自动维护区加几个新词，防止关键词池一次膨胀。"),
    ("pref_auto_keyword_cooldown", "自动更新冷却（次）", 0, 200, 1,
     "两次自动更新之间至少隔多少次新评分。0 = 每次评分后都检查。"),
    ("pref_keyword_pool_max", "关键词池上限", 1, 100, 1,
     "手填 + 自动关键词合计的目标上限；超出手动词数时不再自动追加。"),
    # 这一项不归 `PrefParams` 管（它只服务打分窗，不参与选图），上下限写在这里
    # 是为了让面板的校验和打分窗自己的夹取**同一份**。
    ("pref_ask_timeout", "打分窗超时（秒）", 5, 600, 5,
     "打分窗多少秒没被理会就自动跳过（跳过不参与学习）。倒计时显示在标题旁边，"
     "最后 10 秒会变色提醒。"),
)

# 内容分的五个维度。顺序就是 `PrefParams.weights()` 的返回顺序。
CONTENT_WEIGHT_KEYS: tuple[str, ...] = (
    "pref_w_theme", "pref_w_style", "pref_w_resolution",
    "pref_w_color", "pref_w_category",
)


class PrefParams:
    """把配置里的偏好参数一次性读出来并夹到合法范围。

    每次随机都读一遍，所以这里的成本必须低；同时所有越界值都要兜住——
    用户在设置页拖滑块、或者手改 JSON，都可能写出 `alpha=5.0` 这种值。

    ⚠️ **默认值一律从 `DEFAULT_CONFIG` 取**（`_D[...]`），不要在这里再写一遍
    字面量：`Config.get()` 的第二参数在"键已登记"时永远不会生效，写在这里的
    数字只是"复述"，改了 DEFAULT_CONFIG 这边不会跟着变（见 D11）。
    """

    __slots__ = (
        "enabled", "alpha", "half_life_days", "warmup_count", "ramp_count",
        "weight_cap", "temp", "floor", "min_idf_images", "idf_cutoff",
        "w_theme", "w_style", "w_resolution", "w_color", "w_category",
        "keyword_floor", "explore_p", "explore_cooldown",
        "reuse_p", "reuse_min_score", "favorite_boost",
        "decay_mode", "half_life_count",
    )

    def __init__(self, cfg: Config) -> None:
        self.enabled = bool(cfg.get("pref_enabled", _D["pref_enabled"]))
        # alpha 上限 1.0：等于 1 就是"只记最后一次评分"，再大没有意义
        self.alpha = clamp(as_float(cfg.get("pref_alpha"), _D["pref_alpha"]),
                           0.01, 1.0)
        self.half_life_days = clamp(
            as_float(cfg.get("pref_half_life_days"), _D["pref_half_life_days"]),
            0.0, 3650.0)
        self.warmup_count = clamp(
            as_int(cfg.get("pref_warmup_count"), _D["pref_warmup_count"]), 0, 10000)
        self.ramp_count = clamp(as_int(cfg.get("pref_ramp_count"),
                                       _D["pref_ramp_count"]),
                                self.warmup_count + 1, 100000)
        self.weight_cap = clamp(as_float(cfg.get("pref_weight_cap"),
                                         _D["pref_weight_cap"]), 1.0, 100.0)
        # 温度下限 0.1：趋近 0 会变成"永远只挑最高分那张"，直接锁死探索
        self.temp = clamp(as_float(cfg.get("pref_temp"), _D["pref_temp"]), 0.1, 50.0)
        # 地板概率上限 0.25：再高就明显破坏偏好学习了
        self.floor = clamp(as_float(cfg.get("pref_floor"), _D["pref_floor"]), 0.0, 0.25)
        self.min_idf_images = clamp(
            as_int(cfg.get("pref_min_idf_images"), _D["pref_min_idf_images"]), 0, 100000)
        self.idf_cutoff = clamp(as_float(cfg.get("pref_idf_cutoff"),
                                         _D["pref_idf_cutoff"]), 0.1, 1.0)
        self.w_theme = clamp(as_float(cfg.get("pref_w_theme"), _D["pref_w_theme"]),
                             0.0, 10.0)
        self.w_style = clamp(as_float(cfg.get("pref_w_style"), _D["pref_w_style"]),
                             0.0, 10.0)
        self.w_resolution = clamp(
            as_float(cfg.get("pref_w_resolution"), _D["pref_w_resolution"]), 0.0, 10.0)
        self.w_color = clamp(as_float(cfg.get("pref_w_color"), _D["pref_w_color"]),
                             0.0, 10.0)
        self.w_category = clamp(
            as_float(cfg.get("pref_w_category"), _D["pref_w_category"]), 0.0, 10.0)
        # 关键词层的地板概率，比细层小得多（关键词换一个就是换一整批图，
        # 代价比换一张图大）
        self.keyword_floor = clamp(
            as_float(cfg.get("pref_keyword_floor"), _D["pref_keyword_floor"]),
            0.0, 0.5)
        # 「反差探索」的概率与冷却。上限 0.25 是硬约束：再高就不叫惊喜了。
        self.explore_p = clamp(as_float(cfg.get("pref_explore_p"),
                                        _D["pref_explore_p"]), 0.0, 0.25)
        self.explore_cooldown = clamp(as_int(cfg.get("pref_explore_cooldown"),
                                            _D["pref_explore_cooldown"]), 0, 50)
        # 「随机换一张」时直接从本地图库复用的概率与门槛（2026-12-14）。
        # 上限 1.0 就是"永远复用"，调试时有用；下限 0 = 关掉这条通道。
        self.reuse_p = clamp(as_float(cfg.get("pref_reuse_p"),
                                      _D["pref_reuse_p"]), 0.0, 1.0)
        self.reuse_min_score = clamp(
            as_float(cfg.get("pref_reuse_min_score"), _D["pref_reuse_min_score"]),
            0.0, 10.0)
        # 满分（10 分）标签的权重倍数上限。夹到 1.0~3.0：1.0 = 关掉加权，
        # 再大就会让少数满分样本压过整体偏好。
        self.favorite_boost = clamp(
            as_float(cfg.get("pref_favorite_boost"), _D["pref_favorite_boost"]),
            1.0, 3.0)
        # 衰减方式（N22）：认不出来的值一律回默认的 "time"，别让一个手改坏的
        # 字符串把"衰减"整个变成空操作。
        mode = str(cfg.get("pref_decay_mode") or _D["pref_decay_mode"]).strip().lower()
        self.decay_mode = mode if mode in ("time", "count") else _D["pref_decay_mode"]
        self.half_life_count = clamp(
            as_float(cfg.get("pref_half_life_count"), _D["pref_half_life_count"]),
            0.0, 10000.0)

    def decay_kwargs(self) -> dict[str, float]:
        """`Stat.decayed_avg()` 该收的衰减参数（不含 `seq`，那个由 store 给）。

        集中在这里，免得每个调用点各写一遍"模式判断"——漏一处就是"某个维度
        悄悄不按新方式衰减了"，而那种不一致**看不出来**。
        """
        if self.decay_mode == "count" and self.half_life_count > 0:
            return {"half_life_days": self.half_life_days,
                    "half_life_count": self.half_life_count}
        return {"half_life_days": self.half_life_days}

    def weights(self) -> tuple[float, float, float, float, float]:
        """五个维度的权重：(主题, 风格, 分辨率, 配色, 分类)。

        全为 0 时退回均分，否则内容分会恒等于 0。
        """
        total = (self.w_theme + self.w_style + self.w_resolution
                 + self.w_color + self.w_category)
        if total <= 0:
            return (1.0, 1.0, 1.0, 1.0, 1.0)
        return (self.w_theme, self.w_style, self.w_resolution,
                self.w_color, self.w_category)


# --------------------------------------------------------------------- IDF
def idf_weight(tag: str, total_images: int, doc_freq: dict[str, int],
               p: PrefParams) -> float:
    """出现率越高的 tag 权重越低；超过 cutoff 直接压成 0。

    为什么不用"白名单 category"过滤噪音：实测里 `blonde` / `blue eyes` 这类词
    出现在 People/Clothing 类，白名单会连"人像题材"这个合法偏好一起误杀。
    IDF 是按"这个词有多常见"来判的，`blonde` 在人物图里高频就会被自动压掉，
    而在 `dog portrait` 里不会出现，不影响。

    曲线形态（关键，实测调出来的）：

        出现率 ≤ 25%   → 权重 1.0，完全信任
        25% ~ cutoff   → 线性压到 0.15，再往上直接 0

    为什么基线取 25% 而不是更低：本项目语料规模很小（实测存量只有 19 条），
    分母小的时候比例的统计噪声很大。第一版把基线设在 8%，结果 `nature`(26%)
    / `forest`(16%) 这些**真正的主题词**也被压到 0.4~0.75 —— 它们是用户的核心
    偏好，被压掉等于学不到东西。而真正该压的是 `artwork`(42%) / `digital art`
    (42%) 那种"几乎每张图都带"的通用词。25% 这条线能把这两类分开。
    """
    if total_images < p.min_idf_images:
        return 1.0                       # 样本太少，IDF 不可靠，不启用
    n_has = doc_freq.get(tag, 0)
    if n_has <= 0:
        return 1.0
    ratio = n_has / total_images
    if ratio >= p.idf_cutoff:
        return 0.0
    low = 0.25
    if ratio <= low:
        return 1.0
    span = max(1e-6, p.idf_cutoff - low)
    return clamp(1.0 - (ratio - low) / span * 0.85, 0.0, 1.0)


# --------------------------------------------------------------------- 打分聚合
def _weighted_mean(pairs: list[tuple[float, float]]) -> float:
    """[(分数, 权重)] 的加权平均。权重全 0 或列表为空时回中性分。"""
    total = sum(w for _, w in pairs)
    if total <= 0:
        return NEUTRAL
    return sum(s * w for s, w in pairs) / total


def _dimension_score(names: Iterable[str], table: dict[str, Stat],
                     prefs: PreferenceStore, p: PrefParams,
                     now: datetime | None, *, use_idf: bool = True) -> float | None:
    """一个维度内部的加权平均分。没有任何可用样本时返回 None（该维度不参与）。

    `use_idf=False` 给配色 / 分类用：它们**不参与 IDF**。配色是 36 个桶、
    分类只有 3 个，而且它们的键带前缀、压根不在 `tag_doc_freq` 里——
    走 IDF 只会拿到恒等的 1.0，白绕一圈。
    """
    pairs: list[tuple[float, float]] = []
    for name in names:
        stat = table.get(name)
        if stat is None:
            continue
        w = prefs.idf_for(name, p) if use_idf else 1.0
        if w > 0:
            # 满分加权：该特征历史评分里 10 分占比越高，权重越靠近
            # `pref_favorite_boost`；没有满分记录时乘数恒为 1，行为不变。
            w *= prefs.favorite_multiplier(stat, p, now)
            pairs.append((prefs.decayed(stat, p, now), w))
    if not pairs:
        return None
    return _weighted_mean(pairs)


def content_score(item: dict[str, Any], themes: list[str], styles: list[str],
                  prefs: PreferenceStore, p: PrefParams,
                  now: datetime | None = None, *, fill_mode: str = "fill") -> float:
    """一张候选图的内容分（0~10）。五个维度加权平均，缺失的维度不参与。

    这就是"把偏好融入随机选取"的细粒度部分：分数高的图在 softmax 里概率更大。

    ⚠️ **"缺失的维度不参与" + `_weighted_mean` 按现有维度重新归一化**，意味着
    只拿到分辨率时主题 / 风格的权重会**整段失效**（分数恒等于 `fit_score × 10`）。
    搜索接口不返回 tags，所以这在历史上是常态——2026-09-24 起补上
    `colors` / `category` 两个**搜索接口免费返回**的维度，细层才第一次真正对
    "这批里挑哪张"起作用（见 docs/fixed-defects.md D4）。
    """
    parts: list[tuple[float, float]] = []
    w_theme, w_style, w_res, w_color, w_cat = p.weights()

    # 主题 / 风格：只有详情接口才有 tags，所以候选图上常常是空的
    if themes and w_theme > 0:
        score = _dimension_score(themes, prefs.theme_stats, prefs, p, now)
        if score is not None:
            parts.append((score, w_theme))
    if styles and w_style > 0:
        score = _dimension_score(styles, prefs.style_stats, prefs, p, now)
        if score is not None:
            parts.append((score, w_style))

    # 配色 / 分类：搜索结果里就有，**每张候选都算得出来**
    if w_color > 0:
        score = _dimension_score(_item_colors(item), prefs.color_stats,
                                 prefs, p, now, use_idf=False)
        if score is not None:
            parts.append((score, w_color))
    if w_cat > 0:
        cat = _item_category(item)
        stat = prefs.category_stats.get(cat) if cat else None
        if stat is not None:
            parts.append((prefs.decayed(stat, p, now),
                          w_cat * prefs.favorite_multiplier(stat, p, now)))

    # 分辨率：客观分，不依赖历史，任何一张图都能算
    if w_res > 0:
        fs = fit_score_cached(item.get("dimension_x"), item.get("dimension_y"),
                              fill_mode or "fill")
        parts.append((fs * 10.0, w_res))

    if not parts:
        return NEUTRAL
    return _weighted_mean(parts)


# --------------------------------------------------------------------- softmax 抽样
def softmax_probs(scores: list[float], temp: float) -> list[float]:
    """softmax，带最大值平移防止 exp 溢出。"""
    if not scores:
        return []
    t = max(0.1, temp)
    top = max(scores)
    exps = [math.exp((s - top) / t) for s in scores]
    total = sum(exps)
    if total <= 0 or not math.isfinite(total):
        n = len(scores)
        return [1.0 / n] * n
    return [e / total for e in exps]


def apply_floor(probs: list[float], floor: float) -> list[float]:
    """给每一项一个最低概率，从超出部分等比例扣除。

    地板概率是防"信息茧房"的关键：高分图被反复选中 → 更容易得高分 → 权重更高。
    没有地板的话，模型会迅速收敛到少数几张图上，永远看不到别的。
    """
    n = len(probs)
    if n == 0:
        return []
    floor = clamp(floor, 0.0, 1.0 / n)        # 地板不能高过均匀概率
    if floor <= 0:
        return probs
    # 可从"高于地板的部分"里扣的总量
    above = sum(p - floor for p in probs if p > floor)
    scale = (1.0 - floor * n) / above if above > 0 else 0.0
    out = []
    for p in probs:
        out.append(floor + (p - floor) * scale if p > floor else floor)
    total = sum(out)
    return [p / total for p in out] if total > 0 else [1.0 / n] * n


def apply_cap(probs: list[float], cap: float) -> list[float]:
    """把最大概率压到不超过 cap × 均匀概率，多出来的分给没被封顶的项。

    冷启动期的保护：刚开始学的时候数据少、方差大，不该让某一项一上来就
    拿到压倒性的概率。随着有效评分数增长，cap 从 1.0 平滑放到配置值。
    """
    n = len(probs)
    if n <= 1 or cap <= 1.0:
        return probs
    uniform = 1.0 / n
    cap_p = cap * uniform
    over = [i for i, p in enumerate(probs) if p > cap_p]
    if not over:
        return probs
    under = [i for i in range(n) if i not in over]
    excess = sum(probs[i] - cap_p for i in over)
    out = list(probs)
    for i in over:
        out[i] = cap_p
    if not under:
        # 全都被封顶 → 退化为均匀，否则总和凑不回 1
        return [uniform] * n
    share = excess / len(under)
    for i in under:
        out[i] += share
    total = sum(out)
    return [p / total for p in out] if total > 0 else [uniform] * n


def warmup_cap(cfg_count: int, p: PrefParams) -> float:
    """按有效评分数线性放开权重上限。

    冷启动期（< warmup_count）返回 1.0，即完全均匀——这时行为与没有本功能时
    一模一样，用户不用担心"刚开始就被带偏"。
    """
    if cfg_count < p.warmup_count:
        return 1.0
    if cfg_count >= p.ramp_count:
        return p.weight_cap
    span = max(1, p.ramp_count - p.warmup_count)
    progress = (cfg_count - p.warmup_count) / span
    return 1.0 + (p.weight_cap - 1.0) * progress


# --------------------------------------------------------------------- 持久化
class PreferenceStore:
    """偏好统计的容器 + ratings.json 的读写。

    线程安全（RLock）：GUI 主线程读、后台下载线程写。
    """

    def __init__(self, path: Path = RATINGS_PATH) -> None:
        self._init_state(Path(path))
        self._load_safe()

    # ---------------------------------------------------------- 构造
    def _init_state(self, path: Path) -> None:
        """把全部字段初始化成空状态。**唯一的初始化入口。**

        单独拆出来是为了让 `empty()` 能复用：以前 `get_prefs()` 的兜底分支用
        `__new__` 手工填字段，漏了 `corpus_ids`，于是那个实例上一写就
        `AttributeError`（评分被静默丢掉）。两条构造路径共享同一份初始化，
        才不会"加个字段就漏一处"（见 docs/fixed-defects.md D3）。
        """
        self.path = path
        self._lock = threading.RLock()
        self.keyword_stats: dict[str, Stat] = {}
        self.theme_stats: dict[str, Stat] = {}
        self.style_stats: dict[str, Stat] = {}
        # 配色 / 分类：搜索接口免费返回，所以它们能参与**每一张候选**的打分。
        self.color_stats: dict[str, Stat] = {}
        self.category_stats: dict[str, Stat] = {}
        self.tag_doc_freq: dict[str, int] = {}
        self.total_images = 0
        # 已经登记进语料的图 id。**没有它就一定会重复计数**：回填是"每次启动
        # 把所有带 tags 的记录重跑一遍"的语义，不记 id 就会每次都累加一遍，
        # 而分母 total_images 不涨 → 出现率被系统性高估 → IDF 把词全压成 0。
        self.corpus_ids: set[str] = set()
        # 负向组合（`主题|风格` → 次数）。两个来源都记在这里：
        #   · 这个组合被打低分（"我试过了，不喜欢"）
        #   · 探索查询搜不出结果（"这个词组合根本不存在"）
        # 用途只有一个：**别再重复推荐同一个坏组合**（见 `pick_explore_query`）。
        self.combo_neg: dict[str, int] = {}
        # 上次走探索通道时 `effective_ratings()` 的值。用来做冷却判断
        # （"连着两张跨界图"会让人觉得系统不懂自己）。
        self.explore_last_at = 0
        # 有效评分的序号（只数非跳过的）。**"按次数衰减"（N22）靠它算跨度**——
        # 不另存"某个 Stat 上次更新是第几次"，那样两个计数器迟早对不上。
        self.rating_seq = 0
        # 自动维护关键词的状态（2026-12-16）：last_seq 用于冷却判断，
        # auto_words 是最近一次写入 `learned_keywords` 的自动词列表。
        self.keyword_auto: dict[str, Any] = {}
        self.ratings: list[dict[str, Any]] = []
        self.skip_count = 0
        self._dirty = False
        # 读到过一份能用的内容吗。False 时 **save() 一律拒绝写盘**——见 load()。
        self._read_ok = False

    @classmethod
    def empty(cls, path: Path = RATINGS_PATH) -> PreferenceStore:
        """构造一个**不读盘**的空实例（初始化失败时的兜底）。"""
        obj = cls.__new__(cls)
        obj._init_state(Path(path))
        return obj

    def _load_safe(self) -> None:
        """读盘，但**绝不让异常冒出去**。

        `load()` 本身已经把所有已知失败都处理成"空统计 + `_read_ok=False`"，
        这里再兜一层是为了防"读到一半抛了没见过的东西"——构造路径上抛异常，
        `get_prefs()` 就得走兜底分支，而那条路以前是坏的。
        异常时 `_read_ok` 保持 False → 本次会话不写盘，磁盘上那份不会被覆盖。
        """
        try:
            self.load()
        except Exception as exc:      # noqa: BLE001 - 宁可不学也不能崩
            log.error("偏好数据加载异常，本次运行以空统计继续（不写盘）：%s", exc)

    # ---------------------------------------------------------- 读写
    def load(self) -> None:
        """读偏好数据。**读不到时不许"当成空统计继续写"**。

        这个类最容易写错的地方（也是 2026-09-24 修掉的 D2）：用空统计接着跑、
        下一次 `save()` 把磁盘上那份整份覆盖掉。丢的是 `ratings.json`，
        而里面**既有学到的统计，也有用户一条条手动打出来的评分明细**。

        所以两种失败分开处理（和 `store.py` / `config.py` / `wallpaper_history.py`
        一个套路）：

          · **读的时候出错**（`OSError`，同步盘 / 杀软正占着句柄）——文件本身
            可能是完好的，**绝不覆盖**，本次会话不写盘（这次评分不落盘，
            但也没破坏任何东西，下次启动读到就好）；
          · **内容确实不是合法 JSON**（`ValueError`）——磁盘那份已经没有可解析
            的数据了，留证（`.bad-<时间戳>`）后照常重建。
        """
        with self._lock:
            self._read_ok = False
            if not self.path.exists():
                self._read_ok = True          # 首次运行，没有文件是正常的
                return
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError as exc:
                log.error("偏好数据读取失败（本次会话不写盘，免得用空统计把它"
                          "整份覆盖掉）：%s：%s", self.path, exc)
                return
            try:
                raw = json.loads(text)
            except ValueError as exc:
                backup = self._backup_bad_file()
                log.error("偏好数据内容不是合法 JSON，已%s并改用空统计：%s：%s",
                          f"另存为 {backup.name}" if backup else "保留原样",
                          self.path, exc)
                self._read_ok = True
                return
            # 解析成功 = 读到了一份能用的内容，之后允许写盘
            self._read_ok = True
            if not isinstance(raw, dict):
                log.warning("偏好数据的顶层不是对象（是 %s），按空统计处理",
                            type(raw).__name__)
                return
            self.keyword_stats = _load_stats(raw.get("keyword_stats"))
            self.theme_stats = _load_stats(raw.get("theme_stats"))
            self.style_stats = _load_stats(raw.get("style_stats"))
            self.color_stats = _load_stats(raw.get("color_stats"))
            self.category_stats = _load_stats(raw.get("category_stats"))
            corpus = raw.get("corpus_stats")
            if isinstance(corpus, dict):
                self.total_images = as_int(corpus.get("total_images"), 0)
                freq = corpus.get("tag_doc_freq")
                if isinstance(freq, dict):
                    self.tag_doc_freq = {
                        str(k): as_int(v, 0) for k, v in freq.items()
                        if as_int(v, 0) > 0
                    }
                ids = corpus.get("corpus_ids")
                if isinstance(ids, list):
                    self.corpus_ids = {str(i) for i in ids if str(i)}
                # 老文件没有 corpus_ids（这一版才加的）。这里**刻意不做迁移**：
                # 光凭 doc_freq 反推不出"是哪些图登记过"，硬猜只会猜错。
                # 代价是旧文件在下次回填时多累加一遍——一次性，之后 id 就齐了。
            items = raw.get("ratings")
            if isinstance(items, list):
                self.ratings = [r for r in items if isinstance(r, dict)]
            self.skip_count = as_int(raw.get("skip_count"), 0)
            # 探索通道的状态（2026-09-24 加）。老文件没有这两个键，取默认值即可
            # ——"还没探索过"正是它们该有的初始值。
            combo = raw.get("combo_neg")
            if isinstance(combo, dict):
                self.combo_neg = {
                    str(k): as_int(v, 0) for k, v in combo.items()
                    if as_int(v, 0) > 0
                }
            self.explore_last_at = as_int(raw.get("explore_last_at"), 0)
            self.rating_seq = as_int(raw.get("rating_seq"), 0)
            auto = raw.get("keyword_auto")
            if isinstance(auto, dict):
                self.keyword_auto = {
                    "last_seq": as_int(auto.get("last_seq"), 0),
                    "auto_words": [str(w) for w in (auto.get("auto_words") or [])
                                   if str(w).strip()],
                    "updated_at": str(auto.get("updated_at") or ""),
                }
            # v1 → v2：给已有的满分评分补记 fav_count。只补字段、不重放统计，
            # 免得把老明细里没存 colors/category 的那些维度整段清空。
            version = as_int(raw.get("version"), 1)
            if version < RATINGS_VERSION:
                self._backfill_favorite_counts()
                self.save()

    def _backfill_favorite_counts(self) -> None:
        """按评分明细给已有统计补记满分计数（v1 → v2 迁移）。

        权重口径与 `_apply_stats` 一致：关键词 / 配色 / 分类按 1.0，主题 / 风格
        按当前 IDF。任何失败都只记日志——迁移失败不能挡住程序启动。
        """
        try:
            p = PrefParams(get_config())
        except Exception as exc:      # noqa: BLE001
            log.warning("补记满分权重时读取配置失败（跳过迁移）：%s", exc)
            return
        with self._lock:
            for row in self.ratings:
                if not isinstance(row, dict):
                    continue
                if row.get("skipped") or row.get("rejected") or row.get("reused"):
                    continue
                try:
                    total = float(row.get("total"))
                except (TypeError, ValueError):
                    continue
                if total < FAVORITE_SCORE:
                    continue
                kw = str(row.get("keyword") or "")
                if kw:
                    stat = self.keyword_stats.get(kw)
                    if stat is not None:
                        stat.fav_count += 1.0
                for name in row.get("styles") or []:
                    stat = self.style_stats.get(str(name))
                    if stat is not None:
                        w = self.idf_for(str(name), p)
                        if w > 0:
                            stat.fav_count += w
                for name in row.get("themes") or []:
                    stat = self.theme_stats.get(str(name))
                    if stat is not None:
                        w = self.idf_for(str(name), p)
                        if w > 0:
                            stat.fav_count += w
                for name in row.get("colors") or []:
                    stat = self.color_stats.get(str(name))
                    if stat is not None:
                        stat.fav_count += 1.0
                cat = str(row.get("category") or "")
                if cat:
                    stat = self.category_stats.get(cat)
                    if stat is not None:
                        stat.fav_count += 1.0

    def _backup_bad_file(self) -> Path | None:
        """把读不动的那份偏好数据改名留证。改名失败就保持原样（不删、不覆盖）。"""
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.bad-{stamp}")
            os.replace(self.path, backup)
            return backup
        except OSError as exc:
            log.warning("备份损坏的偏好数据失败（保持原样）：%s", exc)
            return None

    def save(self) -> None:
        with self._lock:
            if not self._read_ok:
                log.error("偏好数据这次没读到一份能用的内容，**拒绝写盘**"
                          "（否则会用空统计覆盖磁盘上的原文件）：%s", self.path)
                return
            ensure_dirs()
            payload = {
                "version": RATINGS_VERSION,
                "updated_at": _now(),
                "corpus_stats": {
                    "total_images": self.total_images,
                    "tag_doc_freq": self.tag_doc_freq,
                    "corpus_ids": sorted(self.corpus_ids),
                },
                "keyword_stats": {k: v.to_dict() for k, v in self.keyword_stats.items()},
                "theme_stats": {k: v.to_dict() for k, v in self.theme_stats.items()},
                "style_stats": {k: v.to_dict() for k, v in self.style_stats.items()},
                "color_stats": {k: v.to_dict() for k, v in self.color_stats.items()},
                "category_stats": {k: v.to_dict() for k, v in self.category_stats.items()},
                "ratings": self.ratings,
                "skip_count": self.skip_count,
                "combo_neg": self.combo_neg,
                "explore_last_at": self.explore_last_at,
                "rating_seq": self.rating_seq,
                "keyword_auto": self.keyword_auto,
            }
            tmp = self.path.with_suffix(".json.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                               encoding="utf-8")
                os.replace(tmp, self.path)
                self._dirty = False
            except OSError as exc:
                log.error("偏好数据写入失败：%s", exc)
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ---------------------------------------------------------- IDF 查询
    def idf_for(self, tag: str, p: PrefParams) -> float:
        return idf_weight(tag, self.total_images, self.tag_doc_freq, p)

    def decayed(self, stat: Stat, p: PrefParams,
                now: datetime | None = None) -> float:
        """按当前配置的衰减模式算一个 Stat 的衰减后均分。

        **所有读统计的地方都该走这里**，而不是直接
        `stat.decayed_avg(now, p.half_life_days)`：后者写死了时间模式，
        切到"按次数"（N22）时那个维度会**悄悄不按新方式衰减**，而
        这种不一致看不出来。`rating_seq` 只有 store 知道，所以放在这里。
        """
        return stat.decayed_avg(
            now, p.half_life_days,
            seq=self.rating_seq,
            half_life_count=(p.half_life_count if p.decay_mode == "count" else 0.0),
        )

    def favorite_multiplier(self, stat: Stat, p: PrefParams,
                            now: datetime | None = None) -> float:
        """满分加权的读取乘数：1 + (boost - 1) × 衰减后的满分占比。

        分母用 `stat.count`（样本总量，不衰减），分子 `fav_count` 用与 avg
        相同的衰减系数——老偏好会随时间/次数淡出，不会永久霸占权重。
        没有任何满分样本（或 boost=1）时恒为 1.0。
        """
        boost = float(getattr(p, "favorite_boost", 1.0))
        if boost <= 1.0 or stat is None or stat.fav_count <= 0 or stat.count <= 0:
            return 1.0
        d = stat.decay_factor(
            now, p.half_life_days, seq=self.rating_seq,
            half_life_count=(p.half_life_count if p.decay_mode == "count" else 0.0))
        share = clamp(stat.fav_count * d / stat.count, 0.0, 1.0)
        return 1.0 + (boost - 1.0) * share

    def latest_ratings(self) -> dict[str, dict[str, Any]]:
        """每张图最近一条**真实评分**（跳过 / 复用 / 拒绝都不算）。

        给历史页显示评分列、预填重新打分用。`reused`（历史页设为壁纸的弱正
        样本）不覆盖用户原来打的分；同一张图多次真实评分时后写的生效。
        """
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for row in self.ratings:
                if not isinstance(row, dict) or row.get("skipped"):
                    continue
                if row.get("reused") or row.get("rejected"):
                    continue
                iid = str(row.get("image_id") or "").strip()
                if not iid:
                    continue
                try:
                    total = float(row.get("total"))
                except (TypeError, ValueError):
                    continue
                out[iid] = {
                    "total": total,
                    "rated_at": str(row.get("rated_at") or ""),
                    "favorite": total >= FAVORITE_SCORE,
                }
        return out

    # ---------------------------------------------------------- 语料统计
    def note_tags(self, tags: Iterable[str], *, image_id: str = "") -> None:
        """登记**一张图**的 tag，用于 IDF。同一张图里重复的 tag 只算一次。

        `image_id` 是**幂等键**：同一个 id 再登记一次会被整个跳过，一个字都不改。

        这个幂等是必须的，不是锦上添花：回填（`service.backfill_meta`）的语义是
        "每次启动把还缺字段的记录过一遍"，而它登记语料时是**遍历全部带 tags 的
        记录**——没有幂等键，每次启动都会把整批再累加一遍 `tag_doc_freq`，可分母
        `total_images` 并不跟着涨。分子虚高、分母不动 → 每个 tag 的出现率被系统性
        高估 → `idf_weight` 最后把词全压成 0 → 主题 / 风格层**静默失效**
        （`record_rating` 里是 `if w > 0` 才更新，压成 0 就跳过，不报错）。

        不传 `image_id` 就退回"不去重"（给拿不到 id 的场合），内部调用一律传。

        历史上这里有过一个 `count_image=False` 开关（见 history 第 53 条，当年给
        "打开打分窗先记一次 tag"用的）。那条路径早就没了，开关却留着被回填复用，
        于是"一张图的 tags 进了分子、这张图却不进分母"——出现率直接算高。**已删**：
        图"是不是新下的"和"要不要算进语料"是两回事，去重交给 `image_id`。
        """
        with self._lock:
            if image_id and image_id in self.corpus_ids:
                return                        # 登记过了，一个字都不改
            names = set(tags)
            if not names:
                return                        # 没 tag 的图不算一张语料，也不占 id
            self.total_images += 1
            for name in names:
                self.tag_doc_freq[name] = self.tag_doc_freq.get(name, 0) + 1
            if image_id:
                self.corpus_ids.add(image_id)

    # ---------------------------------------------------------- 评分写入
    def record_rating(self, *, image_id: str, total: float,
                      style: float | None = None, theme: float | None = None,
                      style_inherited: bool = True, theme_inherited: bool = True,
                      fit: float | None = None, skipped: bool = False,
                      rejected: bool = False,
                      explore: bool = False,
                      explore_pair: Iterable[str] = (),
                      reused: bool = False,
                      keyword: str = "", themes: Iterable[str] = (),
                      styles: Iterable[str] = (), tags: Iterable[str] = (),
                      colors: Iterable[str] = (), category: str = "",
                      cfg: Config | None = None) -> None:
        """吃进一次打分，更新全部统计并记一条明细。

        这是整个学习过程的唯一入口——所有统计变化都在这里发生，
        所以"删掉一条评分后重算"（`rebuild_from_ratings`）能靠重放它实现。

        `colors` / `category` 收原始值或**已经归一化的键**都行
        （`color_bucket()` / `category_key()` 都是幂等的），明细里存的统一是
        归一化后的键——重放历史时才能原样喂回来。
        `rejected` 是"换回上一张"：看了、明确不要，记一条**弱负反馈**
        （`REJECT_SCORE` + 减半的 α），而不是 NEUTRAL 的跳过。
        """
        cfg = cfg or get_config()
        p = PrefParams(cfg)
        now = datetime.now()

        with self._lock:
            if skipped:
                # 真正的"我没看"：不加权、不进明细，只计一个数
                self.skip_count += 1
                return

            total = clamp(float(total), 0.0, 10.0)
            style_score = total if style is None else clamp(float(style), 0.0, 10.0)
            theme_score = total if theme is None else clamp(float(theme), 0.0, 10.0)
            color_names = color_buckets(colors)
            cat = category_key(category)
            self.rating_seq += 1

            self._apply_stats(
                p=p, total=total, style_score=style_score, theme_score=theme_score,
                keyword=str(keyword or ""), themes=[str(t) for t in themes or ()],
                styles=[str(s) for s in styles or ()],
                colors=color_names, category=cat, rejected=bool(rejected),
                reused=bool(reused), seq=self.rating_seq,
            )

            # 语料统计（IDF 的数据基础）。统一走 note_tags，带上 id 做幂等——
            # 否则"回填时登记过、之后又被评分"的那张图会记两次：分子 +2 而
            # 分母 +1，它的每个 tag 出现率直接翻倍。
            #
            # `rejected` 也要登记：这张图确实出现在用户眼前过，它身上的 tag
            # 出现率就该算它一份（否定的是"这张"，不是"这个词从没出现过"）。
            all_names = list(tags) or (list(themes) + list(styles))
            self.note_tags(all_names, image_id=image_id)

            # 明细
            self.ratings.append({
                "image_id": str(image_id),
                "rated_at": now.isoformat(timespec="seconds"),
                "total": round(total, 1),
                "style": round(style_score, 1),
                "theme": round(theme_score, 1),
                "style_inherited": bool(style_inherited),
                "theme_inherited": bool(theme_inherited),
                "fit_score": round(float(fit), 4) if fit is not None else None,
                "keyword": str(keyword or ""),
                "themes": [str(t) for t in themes or ()],
                "styles": [str(s) for s in styles or ()],
                "colors": color_names,
                "category": cat,
                "rejected": bool(rejected),
                # 「反差探索」推荐出来的那张（见 `pick_explore_query`）。
                # 标记出来是为了能分开算账：探索组的均分 vs 利用组的均分，
                # 是"这条路通不通"的唯一依据。
                "explore": bool(explore),
                "explore_pair": [str(x) for x in explore_pair or ()],
                "reused": bool(reused),
                "skipped": False,
            })
            keep = clamp(as_int(cfg.get("pref_keep_ratings"),
                                _D["pref_keep_ratings"]), 10, 100000)
            if len(self.ratings) > keep:
                self.ratings = self.ratings[-keep:]
            self._dirty = True

    def _apply_stats(self, *, p: PrefParams, total: float, style_score: float,
                     theme_score: float, keyword: str, themes: list[str],
                     styles: list[str], colors: list[str], category: str,
                     rejected: bool, reused: bool = False, seq: int = 0) -> None:
        """把一次评分落到各维度统计上。**不落盘、不记明细、不动语料。**

        单独拆出来是为了让 `rebuild_from_ratings()` 能重放历史——重放只该改
        统计，不该把明细再 append 一遍。

        `rejected`（"换回上一张"）用**减半的 α** 吃一个偏低的分数：它是明确的
        否定信号，但一次误触不该和"主动打 2 分"等价（见 docs/fixed-defects.md D5）。
        `reused`（"从历史页翻出来重新用"，N23）用**更小的 α**（0.3）：它是
        一个很弱的正信号——"我复用了它"不等于"我给它打了 7 分"。

        `seq` 是这次评分的序号，喂给 `Stat.update()` 供"按次数衰减"（N22）用。
        """
        alpha = p.alpha * (REJECT_ALPHA_SCALE if rejected else 1.0)
        if reused:
            alpha *= REUSED_ALPHA_SCALE
        # 满分（10 分）标记：从总分本身推出来，`record_rating` 与
        # `rebuild_from_ratings` 都走这里，重放历史时自动一致。
        favorite = total >= FAVORITE_SCORE

        # 1) 关键词层（Thompson Sampling 用的就是这个）
        if keyword:
            self._stat(self.keyword_stats, keyword).update(
                total, 1.0, alpha, seq, favorite=favorite)

        # 2) 风格层
        for name in styles:
            w = self.idf_for(name, p)
            if w > 0:
                self._stat(self.style_stats, name).update(
                    style_score, w, alpha, seq, favorite=favorite)

        # 3) 主题层
        for name in themes:
            w = self.idf_for(name, p)
            if w > 0:
                self._stat(self.theme_stats, name).update(
                    theme_score, w, alpha, seq, favorite=favorite)

        # 4) 配色 / 分类。**权重恒为 1**，不走 IDF：配色是 36 个桶、分类只有 3 个，
        #    "出现率"没有区分度；而且它们的键带前缀，压根不在 `tag_doc_freq` 里。
        #    两者都用总分——它们不像"风格 / 主题"那样有独立的主观评分。
        for name in colors:
            self._stat(self.color_stats, name).update(
                total, 1.0, alpha, seq, favorite=favorite)
        if category:
            self._stat(self.category_stats, category).update(
                total, 1.0, alpha, seq, favorite=favorite)

        # 5) 负向组合：这一组「主题 × 风格」被明确否掉了。
        #
        #    只在**两个维度同时在场**时才记：单看主题、单看风格已经有各自的统计，
        #    组合表的唯一价值是"别再重复推荐同一个坏搭配"（见 `pick_explore_query`）。
        #    阈值：`total <= COMBO_NEG_SCORE` 或 `rejected`——"还行"（5 分）不算否定。
        if themes and styles and (rejected or total <= COMBO_NEG_SCORE):
            for theme in themes:
                for style in styles:
                    key = _combo_key(theme, style)
                    self.combo_neg[key] = self.combo_neg.get(key, 0) + 1

    # ---------------------------------------------------------- 重算 / 撤回
    def rebuild_from_ratings(self, cfg: Config | None = None) -> int:
        """按 `ratings` 明细重放一遍统计，返回重放的条数。

        两个用途（2026-09-24 加）：

        * 用户在设置页改了 `pref_alpha` / 半衰期之后，把历史按新参数重算——
          以前改完只对"以后"生效，而面板把参数暴露出来了，用户会以为它生效了；
        * 评分明细里删掉一条打错的评分之后，让统计跟得上
          （EWMA 没法单独撤回一次更新，只能重放）。

        **只重放统计，不动语料**（`tag_doc_freq` / `total_images` / `corpus_ids`）：
        语料统计是"见过多少张图"，与评分无关，清掉它会让 IDF 从头再来。
        也**不动 `ratings` 明细本身**。

        ⚠️ 本版之前的老明细没有 `colors` / `category` 字段，重放后这两个维度会
        比之前更空——这是对的（它们本来就没学到东西，只是老数据里没记录）。
        """
        cfg = cfg or get_config()
        p = PrefParams(cfg)
        with self._lock:
            rows = list(self.ratings)
            self.keyword_stats.clear()
            self.theme_stats.clear()
            self.style_stats.clear()
            self.color_stats.clear()
            self.category_stats.clear()
            # 负向组合也是**从评分明细推出来的**，所以要一起重放（不清会越积越多）
            self.combo_neg.clear()
            for idx, r in enumerate(rows, 1):
                total = _opt_float(r.get("total"), NEUTRAL)
                self._apply_stats(
                    p=p, total=total,
                    style_score=_opt_float(r.get("style"), total),
                    theme_score=_opt_float(r.get("theme"), total),
                    keyword=str(r.get("keyword") or ""),
                    themes=[str(x) for x in (r.get("themes") or [])],
                    styles=[str(x) for x in (r.get("styles") or [])],
                    colors=[str(x) for x in (r.get("colors") or [])],
                    category=str(r.get("category") or ""),
                    rejected=bool(r.get("rejected")),
                    reused=bool(r.get("reused")),
                    # 重放时序号就是行号——重放后 `rating_seq` 要跟着对齐，
                    # 否则"按次数衰减"的跨度会算成一个荒谬的大数。
                    seq=idx,
                )
            # 重放后序号要跟着对齐（上面每条都按行号喂了 `seq`）。不重置的话，
            # 下一次真评分的跨度会从"重放前那个大序号"接着涨——
            # "按次数衰减"会算出一个荒谬的大跨度，把偏好一次打到中性分。
            self.rating_seq = len(rows)
            self._dirty = True
        log.info("已按 %d 条评分明细重算偏好统计", len(rows))
        return len(rows)

    def drop_rating(self, index: int) -> bool:
        """删掉明细里第 `index` 条（0 起，正序）。返回是否真的删掉了。

        调用方**必须**跟着调 `rebuild_from_ratings()`——否则统计里还留着那条
        评分的影响，明细和统计就对不上了。
        """
        with self._lock:
            if not (0 <= index < len(self.ratings)):
                return False
            del self.ratings[index]
            self._dirty = True
            return True

    def drop_ratings_for(self, image_id: str) -> int:
        """删掉**同一张图**的全部评分明细，返回删了几条。

        给"再次打分覆盖旧数据"用（2026-12-14）：一张图既留 8 分又留 2 分的话，
        统计会被两次更新来回拉扯，而用户看到的是"我把它改成了 2 分"。
        调用方**必须**跟着调 `rebuild_from_ratings()`——否则统计里还留着旧分数。
        """
        iid = str(image_id or "").strip()
        if not iid:
            return 0
        with self._lock:
            before = len(self.ratings)
            self.ratings = [
                r for r in self.ratings
                if str(r.get("image_id") or "").strip() != iid
            ]
            removed = before - len(self.ratings)
            if removed:
                self._dirty = True
            return removed

    # ---------------------------------------------------------- 反差探索
    def _theme_candidates(self, p: PrefParams, now: datetime) -> list[str]:
        """能当"你喜欢的主题"用的词。"""
        out: list[str] = []
        for name, stat in self.theme_stats.items():
            if stat.raw_count < EXPLORE_THEME_MIN_COUNT:
                continue
            if self.decayed(stat, p, now) >= EXPLORE_THEME_MIN_AVG:
                out.append(name)
        return sorted(out)

    def _style_candidates(self, p: PrefParams, now: datetime) -> list[str]:
        """能当"你不喜欢的 / 还没试过的风格"用的词。

        **"没试过"和"评过低分"一样值得探索**：后者是"这个风格我试了不喜欢"，
        前者是"我压根没在带这个风格的图上打过有效分"。两种都算"未知领域"。
        """
        out: list[str] = []
        for name, stat in self.style_stats.items():
            if stat.count < EXPLORE_STYLE_MAX_COUNT:
                out.append(name)
                continue
            if self.decayed(stat, p, now) <= EXPLORE_STYLE_MAX_AVG:
                out.append(name)
        return sorted(out)

    def pick_explore_query(self, p: PrefParams,
                           now: datetime | None = None
                           ) -> tuple[str, tuple[str, str]] | None:
        """挑一组「你喜欢的主题 × 你评分低 / 没试过的风格」，拼成一条搜索词。

        返回 `(查询串, (主题, 风格))`；没有合适素材、或还在冷却里，返回 None。

        **为什么是查询串而不是打分公式**：wallhaven 的查询语法里空格 = AND
        （`nature ocean` = 同时含两者），所以"喜欢的主题 × 不常用的风格"可以
        用 `forest anime` 直接表达，**一次额外的请求都不用发**。而想在细层
        做同一件事是不可能的——搜索结果不带 tags（见 D4）。

        这是需求里"意外惊喜"的正主：`pref_floor` 那种均匀地板只是"随便碰运气"，
        这里是有方向的跨界。
        """
        if p.explore_p <= 0:
            return None
        now = now or datetime.now()
        with self._lock:
            # 冷却：两次探索之间至少隔 N 次普通换图。连着两张跨界图，
            # 用户的感受不是"惊喜"而是"这系统不懂我"。
            if self.effective_ratings() - self.explore_last_at < p.explore_cooldown:
                return None
            themes = self._theme_candidates(p, now)
            styles = self._style_candidates(p, now)
            if not themes or not styles:
                return None
            pairs = [(t, s) for t in themes for s in styles
                     if self.combo_neg.get(_combo_key(t, s), 0) < COMBO_NEG_LIMIT]
            if not pairs:
                return None
            theme, style = random.choice(pairs)
        return f"{theme} {style}", (theme, style)

    def mark_explored(self) -> None:
        """记下"刚走过一次探索"，用于冷却判断。"""
        with self._lock:
            self.explore_last_at = self.effective_ratings()
            self._dirty = True

    def penalize_combo(self, theme: str, style: str, weight: int = 2) -> None:
        """给一组「主题 × 风格」记一笔重罚。

        用在探索查询**搜不出结果**的时候：说明这个词组合根本不存在，再试一百次
        也一样。权重比"打低分"（1）重，正是因为这个区别。
        """
        if not theme or not style:
            return
        with self._lock:
            key = _combo_key(theme, style)
            self.combo_neg[key] = self.combo_neg.get(key, 0) + max(1, int(weight))
            self._dirty = True

    def explore_record(self, limit: int = 30) -> dict[str, tuple[float, int]]:
        """最近 `limit` 条评分里，探索组 / 利用组各自的 (总分和, 条数)。

        直接从 `ratings` 明细算，**不另存一份状态**——状态多了就会和明细对不上，
        而"对不上"是查不出来的。

        「换回上一张」（`rejected`）**要算进来**，按 `REJECT_SCORE` 计：它是对
        这张图最明确的否定，也正是探索通道最该听见的声音。把它排除在外的话，
        "探索推的图总被退回去"这个信号会被系统无视。
        """
        with self._lock:
            rows = list(self.ratings[-limit:])
        out: dict[str, tuple[float, int]] = {"explore": (0.0, 0), "exploit": (0.0, 0)}
        for r in rows:
            total = (REJECT_SCORE if r.get("rejected")
                     else _opt_float(r.get("total"), NEUTRAL))
            bucket = "explore" if r.get("explore") else "exploit"
            total_sum, count = out[bucket]
            out[bucket] = (total_sum + total, count + 1)
        return out

    def effective_explore_p(self, p: PrefParams) -> float:
        """实际要用的探索概率——按探索通道的历史战绩**自动降频**。

        护栏（见 docs/fixed-defects.md 的 N10）：探索组均分明显低于利用组时，
        概率减半。没有这一层的话，"惊喜"会退化成"定期给你推一张你不喜欢的图"，
        而系统自己完全察觉不到。
        """
        base = p.explore_p
        if base <= 0:
            return 0.0
        stats = self.explore_record()
        ex_sum, ex_n = stats["explore"]
        us_sum, us_n = stats["exploit"]
        if ex_n >= 5 and us_n >= 5 and (ex_sum / ex_n) < (us_sum / us_n) - 1.5:
            return base * 0.5
        return base

    @staticmethod
    def _stat(table: dict[str, Stat], key: str) -> Stat:
        stat = table.get(key)
        if stat is None:
            stat = Stat()
            table[key] = stat
        return stat

    # ---------------------------------------------------------- 有效评分数
    def effective_ratings(self) -> int:
        """非跳过的评分数。这是判断冷启动的唯一依据。

        用的是"累计评分数"而不是"当前有多少个有效偏好"——否则时间衰减把老
        偏好拉回中性之后，会被误判成又回到了冷启动。
        """
        with self._lock:
            return sum(1 for r in self.ratings if not r.get("skipped"))

    # ---------------------------------------------------------- Thompson Sampling
    def sample_keyword(self, pool: list[str], p: PrefParams,
                       now: datetime | None = None) -> str:
        """从候选关键词里抽一个（Thompson Sampling）。

        每个关键词是一个 Beta 臂：把 EWMA 均分映射成成功率 p，用样本量控制
        分布宽度。样本少的臂分布宽 → 有大几率胜出 → 自动探索；
        样本多且均分高的臂分布窄且靠右 → 自动利用。

        对比"按均分排序取最高"：那种做法一旦某个词偶然得高分就永远只搜它，
        其他词再无翻身机会。Thompson 天然带探索，不需要手调 epsilon。

        **额外的地板概率**（`pick_keyword_floor`）：纯 Thompson 有个实现上
        必须补的洞——一个词如果被评过很多次且都是低分，它的 Beta 分布会
        收得很窄并停在左侧，抽样几乎不可能赢过高分词。实测：20 次 9 分 vs
        20 次 1 分，低分词在 1000 次抽样里出现 **0 次**——等于被永久拉黑。
        这不是我们想要的：用户可能只是手滑打了一次低分，或者某次搜索恰好
        质量差。加一层地板概率给它留一条回来的路。
        """
        if not pool:
            return ""
        if len(pool) == 1:
            return pool[0]
        if self.effective_ratings() < p.warmup_count:
            return random.choice(pool)        # 冷启动：完全均匀

        best_kw = pool[0]
        best_draw = -1.0
        with self._lock:
            for kw in pool:
                stat = self.keyword_stats.get(kw)
                if stat is None or stat.count <= 0:
                    # 从未搜过 → 最大不确定性，给足探索空间
                    alpha, beta_param = 1.0, 1.0
                else:
                    avg = self.decayed(stat, p, now)
                    n = max(1.0, min(stat.count, 100.0))   # 封顶，避免老数据过度自信
                    # avg∈[0,10] → 成功率∈[0,1]
                    rate = clamp((avg - NEUTRAL) / 10.0 + 0.5, 0.01, 0.99)
                    alpha = 1.0 + rate * n
                    beta_param = 1.0 + (1.0 - rate) * n
                try:
                    draw = random.betavariate(alpha, beta_param)
                except (ValueError, OverflowError):
                    draw = 0.5
                if draw > best_draw:
                    best_draw, best_kw = draw, kw

        # 地板：以小概率把所有词等概率对待，绕开"抽样必输"的死局
        if p.keyword_floor > 0 and random.random() < p.keyword_floor:
            return random.choice(pool)
        return best_kw

    # ---------------------------------------------------------- 加权挑选
    def pick_weighted(self, items: list[dict[str, Any]], p: PrefParams,
                      *, fill_mode: str = "fill",
                      now: datetime | None = None) -> dict[str, Any] | None:
        """按内容分做 softmax 抽样。返回选中的 item（或 None）。"""
        if not items:
            return None
        if len(items) == 1:
            return items[0]

        count = self.effective_ratings()
        if count < p.warmup_count:
            return random.choice(items)       # 冷启动：完全均匀

        scores = []
        for it in items:
            items_themes, items_styles = _item_tags(it)
            # `fill_mode` 显式传进去，不再走模块级全局变量——那东西会让
            # "同样的输入得到同样的分数"依赖于调用顺序（见 docs/fixed-defects.md D19）。
            scores.append(content_score(it, items_themes, items_styles, self, p, now,
                                        fill_mode=fill_mode))

        probs = softmax_probs(scores, p.temp)
        probs = apply_floor(probs, p.floor)
        probs = apply_cap(probs, warmup_cap(count, p))
        try:
            return random.choices(items, weights=probs, k=1)[0]
        except (ValueError, IndexError):
            return random.choice(items)

    # ---------------------------------------------------------- 展示用
    def top_features(self, kind: str = "theme", limit: int = 10,
                     min_count: float = 0.5, cfg: Config | None = None
                     ) -> list[tuple[str, float, int]]:
        """返回 [(名字, 衰减后均分, 原始样本数)]，按均分降序。设置页展示用。

        `cfg` 只为拿衰减参数（N22 有"按时间 / 按次数"两种模式）——不传就用全局配置。
        """
        table = {"theme": self.theme_stats,
                 "style": self.style_stats,
                 "color": self.color_stats,
                 "category": self.category_stats,
                 "keyword": self.keyword_stats}.get(kind, {})
        p = PrefParams(cfg or get_config())
        now = datetime.now()
        rows = [
            (name, self.decayed(stat, p, now), stat.raw_count)
            for name, stat in table.items()
            if stat.count >= min_count
        ]
        rows.sort(key=lambda x: (-x[1], -x[2], x[0]))
        return rows[:limit]

    def reset(self) -> None:
        """清空全部学习结果（设置页的"重新开始学习"）。"""
        with self._lock:
            self.keyword_stats.clear()
            self.theme_stats.clear()
            self.style_stats.clear()
            self.color_stats.clear()
            self.category_stats.clear()
            self.tag_doc_freq.clear()
            self.total_images = 0
            self.corpus_ids.clear()
            self.ratings.clear()
            self.skip_count = 0
            # 探索通道的状态也要一起清：不清的话"刚探索过"的冷却会跨过一次
            # 「重新开始学习」，而那时统计已经空了、根本没素材可探索。
            self.combo_neg.clear()
            self.explore_last_at = 0
            self.rating_seq = 0
            self.keyword_auto = {}
            self._dirty = True
            # 「重新开始学习」是用户**明确**要求清空，这时候不该被 `_read_ok`
            # 拦着——和 `Config.reset()` 同一个道理。
            self._read_ok = True


def _item_tags(item: dict[str, Any]) -> tuple[list[str], list[str]]:
    """取出候选图已解析好的主题/风格标签。

    候选来自搜索结果，里面没有 tags（wallhaven 搜索接口不返回）——所以这里
    **通常拿不到东西**。给 24 张候选都发详情请求会直接打爆限流（45 次/分钟），
    所以主题 / 风格这两个维度在细层里常年缺席。

    ⚠️ 这曾经让整个细层退化成"只看分辨率"（`_weighted_mean` 会按实际存在的
    维度重新归一化，于是 `pref_w_theme` / `pref_w_style` 完全失效）。
    2026-09-24 起补上 `_item_colors` / `_item_category` 两个**免费**维度来兜底
    ——见 docs/fixed-defects.md D4。
    """
    themes = item.get("_themes")
    styles = item.get("_styles")
    return (list(themes) if isinstance(themes, list) else [],
            list(styles) if isinstance(styles, list) else [])


def _item_colors(item: dict[str, Any]) -> list[str]:
    """候选图的**配色桶名**（不是原始 hex）。

    搜索接口返回 `colors`（最多 5 个 hex）。这是免费的——不像 tags 要额外发一次
    请求——所以它**能**参与"这批里挑哪张"的细粒度打分，而 tags 不能。
    """
    raw = item.get("colors")
    return color_buckets(raw if isinstance(raw, list) else [])


def _item_category(item: dict[str, Any]) -> str:
    """候选图的分类统计键（`cat:anime`）。同样来自搜索结果，免费。"""
    return category_key(item.get("category"))


def _record_colors(record: dict[str, Any]) -> list[str]:
    """下载记录里的 `colors`（原始 hex 列表）→ 配色桶名。"""
    raw = record.get("colors")
    return color_buckets(raw if isinstance(raw, list) else [])


def _opt_float(value: Any, fallback: float) -> float:
    """能转成 0~10 的浮点就用它，否则用兜底值。给重放历史用。"""
    try:
        return clamp(float(value), 0.0, 10.0)
    except (TypeError, ValueError):
        return fallback


def _combo_key(theme: str, style: str) -> str:
    """「主题|风格」的组合键。

    用竖线分隔：wallhaven 的 tag 名里不会出现它（tag 是字母数字加空格/连字符），
    所以拼出来的键不会和别的键撞车。
    """
    return f"{theme}|{style}"


def _load_stats(raw: Any) -> dict[str, Stat]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Stat] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if name:
            out[name] = Stat.from_dict(value)
    return out


def apply_rating(record: dict[str, Any], result: dict[str, Any],
                 cfg: Config | None = None, *,
                 prefs: PreferenceStore | None = None) -> bool:
    """把一次打分结果落到统计里。成功返回 True。

    这是 UI 与偏好层之间唯一的写入口：弹窗只管产出 `result` 字典
    （`{total, style, theme, style_inherited, theme_inherited, skipped, rejected}`），
    翻译成统计更新全在这里做。

    `result` 里的 `rejected=True`（"换回上一张"）走的是一条**独立**的路：
    不是"跳过"，而是记一条弱负反馈（见 docs/fixed-defects.md D5）。

    **绝不抛异常**——调用点在"壁纸已经换好了"之后。
    """
    try:
        cfg = cfg or get_config()
        store = prefs if prefs is not None else get_prefs()
        if not cfg.get("pref_enabled", True):
            return False

        iid = str(record.get("id") or "")

        # tags 在 record 里是名字列表；分类信息没存，靠 force 名单 + 名字形态
        # 反推。所以这里用一个宽松的兜底 category，让 force 名单能命中，
        # 其余靠 tag_name_bucket 的形态判断。
        tags = [t for t in (record.get("tags") or []) if isinstance(t, str)]
        themes, styles = classify_names(tags)
        color_names = _record_colors(record)
        category = str(record.get("category") or "")
        # 探索通道那次的 `keyword` 是拼出来的查询串（`forest anime`），**不是**
        # 用户配置里的关键词之一。把它喂进关键词层会造出一个永远选不中的臂，
        # 还会污染面板上的关键词表——所以探索样本不参与关键词统计。
        is_explore = bool(record.get("_explore"))
        stat_keyword = "" if is_explore else str(record.get("keyword") or "")

        if result.get("rejected"):
            # 「换回上一张」：看了、明确不要。**不能**记成 NEUTRAL 的跳过
            # （那等于把信号扔掉），也不能记成 0 分（会连坐 `nature` 这类
            # 无辜标签）——折中成"偏低的分数 + 减半的 α"。
            store.record_rating(
                image_id=iid, total=REJECT_SCORE, rejected=True,
                keyword=stat_keyword,
                themes=themes, styles=styles, tags=tags,
                colors=color_names, category=category,
                # 探索推的图被退回来，是探索通道最该听见的反馈，必须标上
                explore=is_explore,
                explore_pair=record.get("_explore_pair") or (),
                cfg=cfg,
            )
            store.save()
            log.info("已记录「换回上一张」的弱负反馈：%s", iid)
            return True

        if result.get("skipped"):
            store.record_rating(image_id=iid, total=NEUTRAL, skipped=True, cfg=cfg)
            store.save()
            return True

        if result.get("reused"):
            # "从历史页翻出来重新用"（N23）：**不是一次评分**，是一个很弱的正信号。
            # 所以记一个固定的偏正分数 + 很小的 α（见 `REUSED_ALPHA_SCALE`），
            # 让它能慢慢影响统计、但压不过真正的评分。
            # 历史页不弹打分窗（理由成立：用户只是"再用一次"，不是在评价），
            # 但"主动复用它"本身是有信息量的——以前这条信号**整个丢掉了**。
            store.record_rating(
                image_id=iid, total=REUSED_SCORE, reused=True,
                keyword=str(record.get("keyword") or ""),
                themes=themes, styles=styles, tags=tags,
                colors=color_names, category=category, cfg=cfg,
            )
            store.save()
            log.info("已记录「复用」的弱正样本：%s", iid)
            return True

        fit = None
        try:
            fit = fit_score_cached(record.get("dimension_x"),
                                   record.get("dimension_y"),
                                   str(cfg.get("fill_mode") or "fill"))
        except Exception:      # noqa: BLE001
            fit = None

        # 同一张图再次打分 → **覆盖**旧明细（2026-12-14）。只在这一条"正常打分"
        # 分支做：`rejected` / `skipped` / `reused` 各自是另一种语义，不该把用户
        # 之前认真打的分抹掉。先删旧行再重放统计，最后把这一条记进去。
        drop = getattr(store, "drop_ratings_for", None)
        if callable(drop):
            try:
                removed = drop(iid)
                if removed:
                    store.rebuild_from_ratings(cfg)
                    log.info("同一张图再次打分，已覆盖 %d 条旧明细：%s", removed, iid)
            except Exception as exc:      # noqa: BLE001 - 覆盖失败就退回"追加"
                log.warning("覆盖旧评分失败（按新增处理）：%s", exc)

        store.record_rating(
            image_id=iid,
            total=_safe_score(result.get("total")),
            style=_safe_opt_score(result.get("style")),
            theme=_safe_opt_score(result.get("theme")),
            style_inherited=bool(result.get("style_inherited", True)),
            theme_inherited=bool(result.get("theme_inherited", True)),
            fit=fit,
            keyword=stat_keyword,
            themes=themes,
            styles=styles,
            tags=tags,
            colors=color_names,
            category=category,
            # 这两个键只在"这一次动作"的返回值里（`download_wallpaper` 已经 upsert
            # 完了，所以不会落进 downloaded.json）——和 `fresh_download` / `applied`
            # 是同一个套路。
            explore=is_explore,
            explore_pair=record.get("_explore_pair") or (),
            cfg=cfg,
        )
        store.save()
        # 顺手把维度信息回填进记录，下次重算/展示时不必再猜
        try:
            from .store import get_store
            get_store().update_fields(iid, {"_pref_themes": themes,
                                            "_pref_styles": styles}, save=False)
        except Exception:      # noqa: BLE001
            pass
        log.info("已记录评分：%s 总分=%s 主题=%s 风格=%s 配色=%s", iid,
                 result.get("total"), themes[:3], styles[:3], color_names[:3])
        return True
    except Exception as exc:      # noqa: BLE001
        log.error("记录评分失败（不影响壁纸）：%s", exc)
        return False


def _safe_score(value: Any) -> float:
    """把打分转成 0~10。转不了就用中性分——**不丢这次评分**。

    评分数据很贵（要用户手动拖滑块），一个脏值只该影响那个字段，
    不该让整条记录被丢掉。
    """
    try:
        return clamp(float(value), 0.0, 10.0)
    except (TypeError, ValueError):
        return NEUTRAL


def _safe_opt_score(value: Any) -> float | None:
    """可选打分。None / 空串 / 转不了 → None（表示"继承总分"）。"""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return clamp(float(value), 0.0, 10.0)
    except (TypeError, ValueError):
        return None


def classify_names(names: Iterable[str]) -> tuple[list[str], list[str]]:
    """只按名字判断 tag 属于主题还是风格。

    为什么需要这个（而不是直接用 tag_bucket）：存进 downloaded.json 的 tags
    只有名字、没有 category（搜索结果里就没有 category 信息）。等打分的时候
    再去请求一次详情只为拿 category 不值得，所以这里用一个**无 category 的
    归类**——force 名单 + 名字形态。

    判据：force 名单命中优先；否则按名字形态猜（小写的多词短语偏风格，
    单词偏主题）。猜错的代价只是某个词被归到另一维度，不影响该词本身
    被正确学习。
    """
    themes: list[str] = []
    styles: list[str] = []
    for raw in names or ():
        name = str(raw or "").strip()
        if not name:
            continue
        lowered = name.lower()
        if lowered in TAG_BLOCKLIST or len(name) > _TAG_NAME_MAX_LEN \
                or _looks_like_proper_noun(name):
            continue
        if lowered in _FORCE_STYLE:
            styles.append(name)
        elif lowered in _FORCE_THEME:
            themes.append(name)
        else:
            # 没命中名单：按形态猜。全小写的多词短语多半是风格描述
            # （`digital painting` / `flat design`），单词多半是题材（`forest`）。
            words = name.split()
            if len(words) >= 2 and name.islower():
                styles.append(name)
            else:
                themes.append(name)
    return themes, styles


def preview_top(cfg: Config, kind: str = "theme", limit: int = 8,
                prefs: PreferenceStore | None = None) -> list[tuple[str, float, int]]:
    """设置页展示用：把学到的偏好按均分排序。线程安全，失败回空列表。"""
    try:
        store = prefs if prefs is not None else get_prefs()
        return store.top_features(kind, limit=limit)
    except Exception as exc:      # noqa: BLE001
        log.warning("读取偏好统计失败：%s", exc)
        return []


def _norm_kw(word: Any) -> str:
    """关键词归一化：去首尾空白、连续空白压一个、转小写。"""
    return " ".join(str(word or "").split()).lower()


def mine_library_keywords(records: Iterable[dict[str, Any]],
                          pool: Iterable[str] = (), cfg: Config | None = None, *,
                          prefs: PreferenceStore | None = None,
                          min_score: float | None = None,
                          add_score: float = 5.8,
                          min_support: int = 2,
                          limit: int = 2) -> dict[str, Any]:
    """从已下载图库的 tags 里挖可当搜索关键词的词（2026-12-16）。

    只用**正向样本**（评分 ≥ `pref_mine_min_score`，默认 7）的图，且满足：

    * 候选词必须在人工维护的 `SEARCHABLE_TAGS` 白名单里——tags 里大量
      `smiling` / `centered` / `watermarked` 这类"好图上常见但不能拿去搜"的词，
      绝不能自动放行；
    * 排除**回声**：标签等于这张图的来源 `keyword` 时不算新方向；
    * 负面证据：评分 ≤ 3 / `rejected` 的图里出现次数 ≥ 正向次数的词不要；
    * 正向支持 ≥ `min_support`（默认 2 张图），标签层衰减均分 ≥ `add_score`；
    * 已在当前池里的词不重复。

    返回 `{"add": [...], "candidates": [(词, 均分, 正向支持数)], "positive": N}`。
    **纯计算、不写配置**；落不落盘由调用方决定。
    """
    out: dict[str, Any] = {"add": [], "candidates": [], "positive": 0}
    try:
        cfg = cfg or get_config()
        p = PrefParams(cfg)
        if not p.enabled:
            return out
        store = prefs if prefs is not None else get_prefs()
        if min_score is None:
            min_score = clamp(as_float(cfg.get("pref_mine_min_score"),
                                       _D["pref_mine_min_score"]), 0.0, 10.0)
        min_score = float(min_score)

        rec_by_id: dict[str, dict[str, Any]] = {}
        for rec in records or ():
            if isinstance(rec, dict) and str(rec.get("id") or "").strip():
                rec_by_id[str(rec["id"]).strip()] = rec

        # 每张图只看**最近一次**有效评分（复用了同一张图再打分时以最新为准）
        latest: dict[str, dict[str, Any]] = {}
        for row in getattr(store, "ratings", None) or ():
            if not isinstance(row, dict) or row.get("skipped"):
                continue
            iid = str(row.get("image_id") or "").strip()
            if iid:
                latest[iid] = row

        whitelist = {w.lower(): w for w in SEARCHABLE_TAGS}
        pool_keys = {_norm_kw(w) for w in pool or () if _norm_kw(w)}

        pos_cnt: dict[str, int] = {}
        neg_cnt: dict[str, int] = {}
        pos_scores: dict[str, list[float]] = {}
        n_pos = 0
        for iid, row in latest.items():
            total = (REJECT_SCORE if row.get("rejected")
                     else _opt_float(row.get("total"), NEUTRAL))
            if total >= min_score:
                n_pos += 1
            rec = rec_by_id.get(iid) or {}
            raw_tags = rec.get("tags")
            if not isinstance(raw_tags, list) or not raw_tags:
                raw_tags = list(row.get("themes") or []) + list(row.get("styles") or [])
            src_kw = _norm_kw(row.get("keyword") or rec.get("keyword") or "")
            seen: set[str] = set()
            for raw_tag in raw_tags:
                key = _norm_kw(raw_tag)
                if not key or key in seen or key not in whitelist:
                    continue
                seen.add(key)
                if total >= min_score:
                    if key == src_kw:
                        continue          # 回声：就是靠这个词搜出来的
                    pos_cnt[key] = pos_cnt.get(key, 0) + 1
                    pos_scores.setdefault(key, []).append(total)
                elif total <= 3.0:
                    neg_cnt[key] = neg_cnt.get(key, 0) + 1
        out["positive"] = n_pos

        # 标签层衰减均分（和 suggest_keywords 同一个索引）
        tag_index: dict[str, float] = {}
        for table in (store.theme_stats, store.style_stats):
            for name, stat in table.items():
                if stat.count <= 0:
                    continue
                key = _norm_kw(name)
                avg = store.decayed(stat, p)
                if key not in tag_index or avg > tag_index[key]:
                    tag_index[key] = avg

        candidates: list[tuple[float, int, str]] = []
        for key, cnt in pos_cnt.items():
            if key in pool_keys or cnt < min_support:
                continue
            if neg_cnt.get(key, 0) >= cnt:
                continue
            avg = tag_index.get(key)
            if avg is None:
                avg = sum(pos_scores.get(key) or [NEUTRAL]) / max(1, len(pos_scores.get(key) or []))
            if avg < add_score:
                continue
            candidates.append((avg, cnt, whitelist[key]))
        candidates.sort(key=lambda x: (-x[0], -x[1], x[2]))
        take = max(0, int(limit))
        out["candidates"] = [(w, round(a, 3), c) for a, c, w in candidates]
        out["add"] = [w for _a, _c, w in candidates[:take]]
        return out
    except Exception as exc:      # noqa: BLE001 - 建议失败不该影响任何事
        log.warning("从图库挖掘关键词失败：%s", exc)
        return out


def suggest_keywords(pool: Iterable[str], cfg: Config | None = None, *,
                     prefs: PreferenceStore | None = None,
                     keep_score: float = 5.5,
                     add_score: float = 5.8,
                     min_count: float = 2.0,
                     limit: int = 18,
                     records: Iterable[dict[str, Any]] | None = None,
                     max_add: int | None = None) -> dict[str, list[str]]:
    """按当前学到的偏好给「默认关键词」做一次体检（2026-12-10 加）。

    三件事，对应"扩充 / 去低分 / 按高分属性补词"：

    * **去低分**：现有的词如果学过、而且衰减后均分低于 `keep_score`，就淘汰。
      **没学过的词一律保留**——用户自己填的词不该被一个还没数据的系统删掉。
    * **补新词**：从 `SEARCHABLE_TAGS` 里挑"不在现有列表里、学过、均分 ≥ `add_score`、
      样本 ≥ `min_count`"的，按均分降序补进去，补到 `limit` 为止。
    * **兜底**：淘汰完一个不剩就按均分取前 3 个留着——关键词列表空掉会让
      「随机换一张」回落到内置分类，等于把用户的选择整个抹掉。

    返回 `{"keep": [...], "drop": [...], "add": [...], "keywords": [...]}`，
    前三个键是给界面说"我做了什么"用的，`keywords` 才是结果。

    **只算不写**：落不落盘由调用方决定（设置页是"填进输入框，等用户点保存"）。
    """
    try:
        cfg = cfg or get_config()
        store = prefs if prefs is not None else get_prefs()
        p = PrefParams(cfg)
        now = datetime.now()

        # 两张小写索引。为什么要分开：`keyword_stats` 说的是"用这个词搜出来的图
        # 你打了几分"，主题 / 风格层说的是"带这个标签的图你打了几分"——同一个词
        # 两边可能差很远（本机 `nature` 关键词 3.81、主题 6.14）。
        #
        #   · 判断**现有的词该不该留**：要的是关键词层的证据（它是"这个词产出的结果"）；
        #   · 判断**要不要补一个新词**：关键词层只有 1 个样本时太薄，退回标签统计
        #     （`cyberpunk` 搜过一次 5.9，但带这个标签的 13 张图均分 7.58——后者更可信）。
        #
        # 建索引而不是逐个 `table.get(lowered)`，是因为 `keyword_stats` 的键是
        # **原样大小写**（`Game of Thrones` / `one piece`），直接拿小写去查会漏。
        tag_index: dict[str, tuple[float, float]] = {}
        for table in (store.theme_stats, store.style_stats):
            for name, stat in table.items():
                if stat.count <= 0:
                    continue
                key = str(name).strip().lower()
                val = (store.decayed(stat, p, now), float(stat.raw_count))
                prev = tag_index.get(key)
                if prev is None or val[0] > prev[0]:
                    tag_index[key] = val
        kw_index = {
            str(name).strip().lower(): (store.decayed(stat, p, now),
                                        float(stat.raw_count))
            for name, stat in store.keyword_stats.items() if stat.count > 0
        }

        def kw_score_of(name: str) -> tuple[float, float] | None:
            """关键词层：(均分, 样本数)；没搜过返回 None。"""
            return kw_index.get(name.strip().lower())

        def tag_score_of(name: str) -> tuple[float, float] | None:
            """标签层（主题 / 风格）：(均分, 样本数)；没出现过返回 None。"""
            return tag_index.get(name.strip().lower())

        current: list[str] = []
        seen: set[str] = set()
        for raw in pool or ():
            word = str(raw or "").strip()
            key = word.lower()
            if not word or key in seen:
                continue
            seen.add(key)
            current.append(word)

        keep: list[str] = []
        drop: list[str] = []
        for word in current:
            got = kw_score_of(word) or tag_score_of(word)
            # 三种情况都留着：
            #   · 没数据 —— 判断不了，这是用户自己填的词，不该被无数据的系统删掉；
            #   · 均分够高 —— 它确实产出过好图；
            #   · 样本只有 1 个 —— 一次评分说明不了什么，删了可能误伤。
            if got is None or got[0] >= keep_score or got[1] < 2:
                keep.append(word)
            else:
                drop.append(word)

        if not keep:
            # 全被淘汰了：按均分留下最好的 3 个，别让列表变空
            ranked = sorted(((kw_score_of(w) or tag_score_of(w) or (0.0, 0.0))[0], w)
                            for w in current)
            keep = [w for _s, w in ranked[-3:]][::-1]

        # 候选**先全部收集、再按均分排序、最后截断**。不能边扫边截：
        # `SEARCHABLE_TAGS` 的顺序是"人工分类顺序"，按那个顺序截断会把
        # 均分更高的词挤掉（`cityscape` 6.05 就被排在前面的 `city` 5.98 顶掉了）。
        #
        # 传了 `records`（已下载图库）时，**标签层证据**还要再过一遍
        # `mine_library_keywords` 的筛子：正向支持 ≥2、非回声、净正面。
        # 关键词层证据（真正搜过这个词的评分）不受影响。
        mined_map: dict[str, float] = {}
        if records is not None:
            mined = mine_library_keywords(
                records, current, cfg, prefs=store,
                add_score=add_score, limit=1000)
            mined_map = {str(w).lower(): float(a)
                         for w, a, _c in mined.get("candidates") or ()}

        candidates: list[tuple[float, str]] = []
        for word in SEARCHABLE_TAGS:
            key = word.lower()
            if key in seen:
                continue
            kw = kw_score_of(word)
            got = kw if kw is not None and kw[1] >= min_count else tag_score_of(word)
            if got is None or got[1] < min_count or got[0] < add_score:
                continue
            if (records is not None
                    and not (kw is not None and kw[1] >= min_count)
                    and key not in mined_map):
                continue
            seen.add(key)
            candidates.append((got[0], word))
        candidates.sort(key=lambda x: (-x[0], x[1]))
        slots = max(0, max(1, limit) - len(keep))
        if max_add is not None:
            slots = min(slots, max(0, int(max_add)))
        add = [w for _s, w in candidates[:slots]]

        return {"keep": keep, "drop": drop, "add": add,
                "keywords": keep + add}
    except Exception as exc:      # noqa: BLE001 - 这是建议，失败不该影响任何事
        log.warning("生成关键词建议失败：%s", exc)
        return {"keep": list(pool or []), "drop": [], "add": [],
                "keywords": list(pool or [])}


def auto_update_keywords(cfg: Config | None = None,
                         records: Iterable[dict[str, Any]] | None = None, *,
                         prefs: PreferenceStore | None = None,
                         force: bool = False) -> dict[str, Any] | None:
    """按偏好自动维护 `learned_keywords`（2026-12-16）。

    与手填的 `default_keyword` **分区**：手动词永不被自动删除；自动区只放
    `mine_library_keywords` 挖出来的词，并按**关键词层**证据淘汰（均分 < 5.5
    且样本 ≥ 3 才删，没样本不删）。

    护栏：`pref_auto_keywords` 开关、冷启动（有效评分 < `pref_warmup_count` 不跑）、
    冷却（距上次至少 `pref_auto_keyword_cooldown` 条新评分）、自动词上限
    `pref_auto_keyword_max`、每轮新增上限 `pref_auto_keyword_add`、总池上限
    `pref_keyword_pool_max`（手动词已超上限时不再追加）。

    返回 `{"added": [...], "dropped": [...], "auto": [...], "manual": [...],
    "changed": bool}`；没到时机或失败返回 None。**绝不抛异常**。
    """
    try:
        cfg = cfg or get_config()
        if not bool(cfg.get("pref_auto_keywords", _D["pref_auto_keywords"])):
            return None
        store = prefs if prefs is not None else get_prefs()
        p = PrefParams(cfg)
        if not p.enabled:
            return None
        eff = store.effective_ratings()
        if eff < p.warmup_count:
            return None

        state = dict(getattr(store, "keyword_auto", None) or {})
        cooldown = clamp(as_int(cfg.get("pref_auto_keyword_cooldown"),
                                _D["pref_auto_keyword_cooldown"]), 0, 10000)
        if not force and state and eff - as_int(state.get("last_seq"), 0) < cooldown:
            return None

        from .service import split_keywords
        manual = split_keywords(cfg.get("default_keyword"))
        manual_keys = {_norm_kw(w) for w in manual if _norm_kw(w)}
        old_auto = split_keywords(cfg.get("learned_keywords"))

        # 关键词层：只有"用这个词搜出来的图打了几分"才算淘汰依据
        kw_index: dict[str, tuple[float, float]] = {}
        for name, stat in store.keyword_stats.items():
            if stat.count <= 0:
                continue
            kw_index[_norm_kw(name)] = (store.decayed(stat, p), float(stat.raw_count))

        kept: list[str] = []
        dropped: list[str] = []
        seen: set[str] = set()
        for word in old_auto:
            key = _norm_kw(word)
            if not key or key in seen or key in manual_keys:
                continue
            seen.add(key)
            got = kw_index.get(key)
            if got is not None and got[1] >= 3 and got[0] < 5.5:
                dropped.append(word)
                continue
            kept.append(word)

        auto_max = clamp(as_int(cfg.get("pref_auto_keyword_max"),
                                _D["pref_auto_keyword_max"]), 1, 100)
        add_cap = clamp(as_int(cfg.get("pref_auto_keyword_add"),
                               _D["pref_auto_keyword_add"]), 1, 50)
        pool_max = clamp(as_int(cfg.get("pref_keyword_pool_max"),
                                _D["pref_keyword_pool_max"]), 1, 500)
        slots = max(0, min(auto_max - len(kept), add_cap,
                           pool_max - len(manual) - len(kept)))
        added: list[str] = []
        if slots > 0:
            info = mine_library_keywords(
                records or (), manual + kept, cfg, prefs=store, limit=slots)
            kept_keys = {_norm_kw(w) for w in kept}
            added = [w for w in info.get("add") or () if _norm_kw(w) not in kept_keys]

        new_auto = kept + added
        changed = new_auto != old_auto
        if changed:
            cfg.set("learned_keywords", ", ".join(new_auto))
            cfg.save()
        store.keyword_auto = {
            "last_seq": eff,
            "auto_words": list(new_auto),
            "updated_at": _now(),
        }
        store.save()
        if added or dropped:
            log.info("自动维护关键词：新增 %s / 淘汰 %s / 当前自动词 %s",
                     added, dropped, new_auto)
        return {"added": added, "dropped": dropped, "auto": list(new_auto),
                "manual": list(manual), "changed": changed}
    except Exception as exc:      # noqa: BLE001 - 自动维护失败不能影响换壁纸
        log.warning("自动维护关键词失败：%s", exc)
        return None


# --------------------------------------------------------------------- 接口
class PrefsLike(Protocol):
    """`service` 层用到的偏好接口。

    `service` 与 `prefs` 之间一直是 `Any`（为了避开循环导入，而且 `prefs` 是在
    函数里延迟 import 的），代价是**类型信息全丢**——加个参数、改个签名，
    两边对不上时没有任何东西会提醒你（见 fixed-defects.md 的"已知设计债"）。

    这里把**实际被用到的那些方法**声明出来。`service` 用 `TYPE_CHECKING` 导入它
    做标注，运行时零开销；改了签名的话编辑器 / mypy 会当场报出来。

    只声明被用到的：`Protocol` 写全了等于把 `PreferenceStore` 抄一遍，
    那样改一处要动两处，反而更容易不一致。
    """

    def sample_keyword(self, pool: list[str], p: PrefParams,
                       now: datetime | None = None) -> str: ...

    def pick_weighted(self, items: list[dict[str, Any]], p: PrefParams, *,
                      fill_mode: str = "fill",
                      now: datetime | None = None) -> dict[str, Any] | None: ...

    def effective_explore_p(self, p: PrefParams) -> float: ...

    def pick_explore_query(self, p: PrefParams,
                           now: datetime | None = None
                           ) -> tuple[str, tuple[str, str]] | None: ...

    def mark_explored(self) -> None: ...

    def penalize_combo(self, theme: str, style: str, weight: int = 2) -> None: ...

    def note_tags(self, tags: Iterable[str], *, image_id: str = "") -> None: ...

    def save(self) -> None: ...


# --------------------------------------------------------------------- 单例
_prefs: PreferenceStore | None = None
_prefs_lock = threading.RLock()


def get_prefs() -> PreferenceStore:
    """全局单例。读文件失败时返回空统计，绝不让调用方拿到 None。

    兜底走 `PreferenceStore.empty()` 而不是 `__new__` + 手工填字段：
    以前那种写法漏了 `corpus_ids`，于是"初始化失败"会连带把整个学习链路
    弄成静默失效（见 docs/fixed-defects.md D3）。
    """
    global _prefs
    with _prefs_lock:
        if _prefs is None:
            try:
                _prefs = PreferenceStore()
            except Exception as exc:       # noqa: BLE001 - 兜底，宁可不学也不能崩
                log.error("偏好模块初始化失败，本次运行以空统计继续"
                          "（不写盘）：%s", exc)
                _prefs = PreferenceStore.empty()
        return _prefs


def reset_prefs_singleton() -> None:
    """测试用：丢掉单例，下次 get_prefs() 重新读盘。"""
    global _prefs
    with _prefs_lock:
        _prefs = None
