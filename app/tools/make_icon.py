"""生成应用图标。

    python app/tools/make_icon.py --prepare <一张方形的图>   # 换图时用：生成 assets/icon-source.png
    python app/tools/make_icon.py                            # 日常用：生成 assets/icon.ico

图标是「两步走」的，别跳过第一步直接改 `icon.ico`：

* `assets/icon-source.png` —— **1024 见方、圆角之外全透明**的源图，进仓库。
* `assets/icon.ico` —— 由源图缩放出的 16/24/32/48/64/128/256 七种尺寸，给 exe 和窗口用。

`--prepare` 负责把一张"带留白的方形图"变成源图，做三件事：

1. 找出画面里那张卡片的外接矩形，裁掉四周留白；
2. 修成正方形（多出来的那几像素从两边均分切掉）；
3. **按卡片自身的圆角把四角抠成透明**。

第 3 步不能省：AI 生成图 / 设计稿给的通常是"圆角卡片 + 纯色背景"，
不抠角的话贴到深色任务栏上会露出一圈方形白边，比图标本身还显眼。
圆角半径是量出来的，不是猜的 —— 见 `CORNER_RATIO` 的注释。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SOURCE = ASSETS / "icon-source.png"
OUT = ASSETS / "icon.ico"
SIZES = [16, 24, 32, 48, 64, 128, 256]

# 卡片圆角半径 ÷ 卡片边长。对着这张图量出来的：以左上角为原点逐行扫
# "该行第一个非背景像素的横向偏移"，再用圆角矩形的 inset(dy) = r - √(r² - (r-dy)²)
# 去拟合，r ≈ 185、卡片宽 819，比值 0.2259。凑成 0.225 后七个尺寸肉眼无差。
CORNER_RATIO = 0.225
# 卡片边缘有一圈一两个像素的抗锯齿过渡（卡片色与背景色的混合），
# 往里收 1px 把它切掉，否则缩小后边缘会泛出一圈浅色描边。
TRIM = 1
# 源图边长。原图 1024，但 ICO 最大只要 256，留 2 倍余量够了；
# 而这张图的天空是平滑渐变，PNG 压不动，1024 的源图有 700 KB 左右，
# 降到 512 只剩四分之一，肉眼无差。
MASTER = 512


def _bg_color(img: Image.Image) -> tuple[int, int, int]:
    """取四角像素的平均值当背景色。四个角都取是防止某个角刚好压着图案。"""
    w, h = img.size
    pts = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    px = img.load()
    return tuple(sum(px[x, y][i] for x, y in pts) // len(pts) for i in range(3))  # type: ignore[return-value]


def _content_box(img: Image.Image, bg: tuple[int, int, int], tol: int = 12) -> tuple[int, int, int, int]:
    """扫出"和背景色明显不同"的像素的外接矩形（左, 上, 右, 下，闭区间）。"""
    w, h = img.size
    px = img.load()

    def far(p: tuple[int, int, int]) -> bool:
        return max(abs(p[i] - bg[i]) for i in range(3)) > tol

    left, top, right, bottom = w, h, -1, -1
    for y in range(h):
        row_has = False
        for x in range(w):
            if far(px[x, y]):
                row_has = True
                if x < left:
                    left = x
                if x > right:
                    right = x
        if row_has:
            if y < top:
                top = y
            bottom = y
    if right < 0:
        raise ValueError("整张图和背景色一样，找不到内容")
    return left, top, right, bottom


def _rounded_mask(side: int, radius: int) -> Image.Image:
    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, side - 1, side - 1], radius=radius, fill=255)
    return mask


def prepare(src_path: Path, out_path: Path = SOURCE) -> Image.Image:
    """把一张带留白的方形图加工成 `icon-source.png`。"""
    raw = Image.open(src_path).convert("RGB")
    bg = _bg_color(raw)
    left, top, right, bottom = _content_box(raw, bg)
    print(f"背景色 {bg}，内容外接矩形 ({left}, {top}, {right}, {bottom})"
          f"（{right - left + 1}×{bottom - top + 1}）")

    # 修成正方形：以卡片中心为准取短边，多出来的部分两边各切一半
    cw, ch = right - left + 1, bottom - top + 1
    side = min(cw, ch)
    cx, cy = (left + right) / 2, (top + bottom) / 2
    x0 = int(round(cx - side / 2))
    y0 = int(round(cy - side / 2))
    img = raw.crop((x0, y0, x0 + side, y0 + side))

    # 再往里收 TRIM 像素，切掉边缘那圈抗锯齿
    if TRIM:
        img = img.crop((TRIM, TRIM, side - TRIM, side - TRIM))
    side = img.size[0]

    radius = int(round(side * CORNER_RATIO))
    out = img.convert("RGBA")
    out.putalpha(_rounded_mask(side, radius))

    if MASTER and side > MASTER:
        out = out.resize((MASTER, MASTER), Image.LANCZOS)
        side = MASTER

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_path, format="PNG", optimize=True)
    print(f"已生成源图：{out_path}（{side}×{side}，圆角半径 {radius}）")
    return out


def build_ico(src_path: Path = SOURCE, out_path: Path = OUT) -> Path:
    """源图 → 多尺寸 ICO。"""
    if not src_path.is_file():
        raise FileNotFoundError(
            f"缺少图标源图：{src_path}\n"
            f"先用 `python app/tools/make_icon.py --prepare <一张方形的图>` 生成它。"
        )
    img = Image.open(src_path).convert("RGBA")
    if img.size[0] != img.size[1]:
        raise ValueError(f"源图必须是正方形，现在是 {img.size[0]}×{img.size[1]}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 注意：ICO 保存时不要传 append_images，否则 PIL 只会写出第一个尺寸
    img.save(out_path, format="ICO", sizes=[(n, n) for n in SIZES])
    print(f"已生成图标：{out_path}（{', '.join(str(n) for n in SIZES)}）")
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成应用图标")
    ap.add_argument("--prepare", metavar="图片", type=Path,
                    help="从这张图生成 assets/icon-source.png（裁留白、修方形、抠圆角）")
    ap.add_argument("--source", type=Path, default=SOURCE,
                    help=f"图标源图，默认 {SOURCE.name}")
    args = ap.parse_args(argv)

    if args.prepare:
        prepare(args.prepare)
    build_ico(args.source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
