"""界面配色：跟随系统浅色/深色，统一配置 ttk 样式。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

LIGHT: dict[str, str] = {
    "bg": "#f4f5f7",
    "panel": "#ffffff",
    "panel_alt": "#eceef1",
    "fg": "#1f2328",
    "muted": "#6b7280",
    "border": "#d5d9e0",
    "accent": "#2563eb",
    "accent_fg": "#ffffff",
    "accent_soft": "#dbeafe",
    "entry_bg": "#ffffff",
    "entry_fg": "#1f2328",
    "select_bg": "#dbeafe",
    "select_fg": "#1f2328",
    "ok": "#15803d",
    "warn": "#b45309",
    "error": "#b91c1c",
    "thumb_bg": "#e3e6ea",
    "status_bg": "#e9ebef",
}

DARK: dict[str, str] = {
    "bg": "#1b1d21",
    "panel": "#24272b",
    "panel_alt": "#2b2f34",
    "fg": "#e7e9ec",
    "muted": "#9aa2ad",
    "border": "#3a3f45",
    "accent": "#3b82f6",
    "accent_fg": "#ffffff",
    "accent_soft": "#2f4463",
    "entry_bg": "#2c3035",
    "entry_fg": "#e7e9ec",
    "select_bg": "#334155",
    "select_fg": "#ffffff",
    "ok": "#4ade80",
    "warn": "#fbbf24",
    "error": "#f87171",
    "thumb_bg": "#33373c",
    "status_bg": "#202327",
}


def detect_system_theme() -> str:
    """读注册表判断系统是浅色还是深色（AppsUseLightTheme: 0=深色, 1=浅色）。"""
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) else "dark"
    except (OSError, ImportError, FileNotFoundError, ValueError, TypeError):
        return "light"


def palette(mode: str | None = None) -> dict[str, str]:
    """mode 是 "light" / "dark" 就强制用；其余（None、"auto"、写错的值）一律跟随系统。

    注意别写成 `DARK if mode == "dark" else LIGHT`——那样 "auto" 会掉进 else
    分支被当成浅色，等于把"跟随系统"变成了"强制浅色"。
    """
    if mode not in ("light", "dark"):
        mode = detect_system_theme()
    return DARK if mode == "dark" else LIGHT


def _check_indicator_images(root: tk.Misc, pal: dict[str, str],
                            scale: float = 1.0) -> dict[str, object]:
    """画四张复选框指示器图片：未选/已选 × 正常/禁用。

    Tk 的 clam 主题自带的已选指示器是一个小叉叉（✗），在配置页里看起来像
    "没勾上"。这里改用 Pillow 画方框 + 对勾（✓），再交给 ttk 的 image element。
    4 倍超采样后缩小，避免锯齿。`scale` 用于高 DPI 弹窗按目标屏等比放大，
    默认 1.0 时与主窗口完全一致。
    """
    from PIL import Image, ImageDraw, ImageTk

    factor = max(1.0, float(scale))
    width_px, height_px = int(round(20 * factor)), int(round(16 * factor))
    scale = int(round(4 * factor))

    def make(checked: bool, disabled: bool):
        img = Image.new("RGBA", (width_px * scale, height_px * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        border = pal["muted"] if disabled else pal["border"]
        fill = pal["panel_alt"] if disabled else pal["entry_bg"]
        # 方框占左侧 16x16，右边留 4px 透明空隙当指示器与文字的间距
        box = [1 * scale, 1 * scale, 15 * scale, 15 * scale]
        draw.rounded_rectangle(box, radius=3 * scale, fill=fill, outline=border,
                               width=int(1.5 * scale))
        if checked:
            mark = pal["muted"] if disabled else pal["accent"]
            pts = [(4.2 * scale, 8.4 * scale),
                   (7.0 * scale, 11.2 * scale),
                   (11.8 * scale, 4.8 * scale)]
            width = int(2.2 * scale)
            draw.line(pts, fill=mark, width=width, joint="curve")
            r = width / 2
            for x, y in (pts[0], pts[-1]):
                draw.ellipse([x - r, y - r, x + r, y + r], fill=mark)
        small = img.resize((width_px, height_px), Image.LANCZOS)
        return ImageTk.PhotoImage(small, master=root)

    return {
        "off": make(False, False),
        "on": make(True, False),
        "off_dis": make(False, True),
        "on_dis": make(True, True),
    }


def _install_check_indicator(style: ttk.Style, root: tk.Misc,
                             pal: dict[str, str]) -> None:
    """把 TCheckbutton 的指示器换成自定义对勾图片（按浅/深色各建一次）。"""
    name = "AppDark.Checkbutton.indicator" if pal is DARK else "AppLight.Checkbutton.indicator"
    if name not in style.element_names():
        imgs = _check_indicator_images(root, pal)
        # 更具体的状态（禁用+选中）放前面，避免先匹配到普通的"选中"
        style.element_create(
            name, "image",
            imgs["off"],
            ("disabled", "selected", imgs["on_dis"]),
            ("selected", imgs["on"]),
            ("disabled", imgs["off_dis"]),
        )
        # PhotoImage 必须留引用，否则被 GC 后图片消失
        _INDICATOR_IMAGES[name] = tuple(imgs.values())
    style.layout("TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            (name, {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])


_INDICATOR_IMAGES: dict[str, tuple] = {}


def apply_theme(root: tk.Misc, mode: str | None = None) -> dict[str, str]:
    """给整个应用套上配色，返回所用色板。"""
    pal = palette(mode)
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    root.configure(background=pal["bg"])

    style.configure(".", background=pal["bg"], foreground=pal["fg"],
                    fieldbackground=pal["entry_bg"], bordercolor=pal["border"],
                    lightcolor=pal["panel"], darkcolor=pal["panel"])
    style.configure("TFrame", background=pal["bg"])
    style.configure("Panel.TFrame", background=pal["panel"])
    style.configure("TLabel", background=pal["bg"], foreground=pal["fg"])
    style.configure("Panel.TLabel", background=pal["panel"], foreground=pal["fg"])
    style.configure("Muted.TLabel", background=pal["bg"], foreground=pal["muted"])
    style.configure("PanelMuted.TLabel", background=pal["panel"], foreground=pal["muted"])
    style.configure("Title.TLabel", background=pal["bg"], foreground=pal["fg"],
                    font=("Microsoft YaHei UI", 14, "bold"))
    style.configure("Hint.TLabel", background=pal["bg"], foreground=pal["muted"],
                    font=("Microsoft YaHei UI", 9))
    style.configure("Error.TLabel", background=pal["status_bg"], foreground=pal["error"])
    style.configure("Ok.TLabel", background=pal["status_bg"], foreground=pal["ok"])
    style.configure("Status.TLabel", background=pal["status_bg"], foreground=pal["fg"])

    style.configure("TLabelframe", background=pal["bg"], bordercolor=pal["border"],
                    relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=pal["bg"], foreground=pal["muted"],
                    font=("Microsoft YaHei UI", 9))

    style.configure("TButton", background=pal["panel_alt"], foreground=pal["fg"],
                    bordercolor=pal["border"], focuscolor=pal["accent"],
                    padding=(10, 5), relief="flat")
    style.map("TButton",
              background=[("active", pal["accent_soft"]), ("disabled", pal["panel_alt"])],
              foreground=[("disabled", pal["muted"])])
    style.configure("Accent.TButton", background=pal["accent"], foreground=pal["accent_fg"],
                    padding=(12, 6), relief="flat")
    style.map("Accent.TButton",
              background=[("active", pal["accent"]), ("disabled", pal["border"])],
              foreground=[("disabled", pal["muted"])])

    style.configure("TEntry", fieldbackground=pal["entry_bg"], foreground=pal["entry_fg"],
                    bordercolor=pal["border"], insertcolor=pal["fg"], padding=4)
    style.map("TEntry", bordercolor=[("focus", pal["accent"])])

    style.configure("TCombobox", fieldbackground=pal["entry_bg"], background=pal["panel_alt"],
                    foreground=pal["entry_fg"], arrowcolor=pal["fg"],
                    bordercolor=pal["border"], padding=4)
    style.map("TCombobox",
              fieldbackground=[("readonly", pal["entry_bg"])],
              foreground=[("readonly", pal["entry_fg"])],
              bordercolor=[("focus", pal["accent"])])

    style.configure("TSpinbox", fieldbackground=pal["entry_bg"], foreground=pal["entry_fg"],
                    background=pal["panel_alt"], arrowcolor=pal["fg"],
                    bordercolor=pal["border"], padding=4)

    style.configure("TCheckbutton", background=pal["bg"], foreground=pal["fg"],
                    focuscolor=pal["accent"])
    style.map("TCheckbutton", background=[("active", pal["bg"])])
    _install_check_indicator(style, root, pal)

    style.configure("TNotebook", background=pal["bg"], bordercolor=pal["border"],
                    tabmargins=(6, 6, 6, 0))
    style.configure("TNotebook.Tab", background=pal["panel_alt"], foreground=pal["muted"],
                    padding=(18, 8), bordercolor=pal["border"])
    style.map("TNotebook.Tab",
              background=[("selected", pal["panel"])],
              foreground=[("selected", pal["fg"])])

    style.configure("Treeview", background=pal["panel"], fieldbackground=pal["panel"],
                    foreground=pal["fg"], bordercolor=pal["border"], rowheight=46)
    style.map("Treeview",
              background=[("selected", pal["accent_soft"])],
              foreground=[("selected", pal["select_fg"])])
    style.configure("Treeview.Heading", background=pal["panel_alt"], foreground=pal["muted"],
                    relief="flat", padding=(6, 6))
    style.map("Treeview.Heading", background=[("active", pal["accent_soft"])])

    style.configure("TScrollbar", background=pal["panel_alt"], troughcolor=pal["bg"],
                    bordercolor=pal["bg"], arrowcolor=pal["muted"], relief="flat")
    style.map("TScrollbar", background=[("active", pal["accent_soft"])])

    style.configure("TProgressbar", background=pal["accent"], troughcolor=pal["panel_alt"],
                    bordercolor=pal["border"], lightcolor=pal["accent"],
                    darkcolor=pal["accent"])

    style.configure("TSeparator", background=pal["border"])

    # Combobox 下拉列表是 tk 控件，得单独设置
    root.option_add("*TCombobox*Listbox.background", pal["entry_bg"])
    root.option_add("*TCombobox*Listbox.foreground", pal["entry_fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", pal["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", pal["accent_fg"])
    root.option_add("*TCombobox*Listbox.font", "{Microsoft YaHei UI} 9")

    return pal


def font(size: int = 9, bold: bool = False) -> tuple:
    return ("Microsoft YaHei UI", size, "bold") if bold else ("Microsoft YaHei UI", size)


# 等宽字体。**只在需要列对齐的地方用**（偏好面板的统计表这种）。
# 中文界面不要拿它排正文——「微软雅黑」和它混排会显得很乱。
#
# 为什么必须换成等宽（实测数据，不是猜测）：在「微软雅黑 UI」9 号下量字符宽度，
# `█` 是 9px、`░` 是 12px —— **同一个字体里两个方块字符不等宽**。
# 用它们画进度条会得到一坨锯齿状的灰块，根本看不出"填了多少"。
# 换成 Consolas：`█` `░` 空格 `M` 全是 7px，条子才齐。
MONO_CANDIDATES = ("Consolas", "Cascadia Mono", "Lucida Console",
                   "DejaVu Sans Mono", "Courier New")


def mono_font(size: int = 9, bold: bool = False) -> tuple:
    """等宽字体。用于画 `█░` 这类要靠字宽对齐的图。

    候选里第一个必定存在（Consolas 是 Windows 自带的），所以不做存在性探测——
    探测要建 root 窗口，在模块导入期做会踩到"多个 Tk 实例"的问题。
    Tk 对不存在的字体家族会静默退回默认字体，不会抛异常。
    """
    base = MONO_CANDIDATES[0]
    return (base, size, "bold") if bold else (base, size)
