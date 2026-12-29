"""搜索筛选控件：比例多选菜单 + 分辨率模式/预置选择器。

搜索页与设置页共用这两个控件，保证「选项清单、解析规则、显示文案」只有一份。
比例菜单沿用历史页「列 ▾」的做法：勾选状态写进菜单文字（`✓ 16:9`），不用
Tk 的 checkbutton 指示器——Windows 下中文菜单的指示器区宽度不够，会压住文字。
"""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import ttk
from typing import Any

from ..config import (
    RATIO_AUTO,
    RATIO_GROUPS,
    RATIO_LABELS,
    RATIO_LANDSCAPE,
    RATIO_LANDSCAPE_ASPECT,
    RATIO_PORTRAIT,
    RATIO_PORTRAIT_MEMBERS,
    RESOLUTION_LABEL_BY_VALUE,
    RESOLUTION_MODE_BY_LABEL,
    RESOLUTION_MODES,
    RESOLUTION_PRESET_VALUES,
    RESOLUTION_VALUE_BY_LABEL,
    ratio_orientation,
    ratio_tokens,
)
from ..winwall import auto_ratio_value, target_resolution_text

CHECK = "✓"
BLANK = "\u3000"
AUTO_LABEL = "自适应"
CUSTOM_LABEL = "自定义"


def _ordered(values: set[str]) -> list[str]:
    """按官网预置顺序排列一组比例值。"""
    out: list[str] = []
    for _group, items in RATIO_GROUPS:
        for value, _label in items:
            if value in values and value not in out:
                out.append(value)
    return out


def _order_tokens(tokens: set[str]) -> list[str]:
    """组 token（landscape/portrait）在前，具体比例按官网顺序排。"""
    out: list[str] = []
    for group_token in (RATIO_LANDSCAPE, RATIO_PORTRAIT):
        if group_token in tokens:
            out.append(group_token)
    for value in _ordered(tokens):
        if value not in out:
            out.append(value)
    return out


class RatioPicker(ttk.Menubutton):
    """比例多选下拉：自动 / 全部横屏 / 全部竖屏 / 不限 + 官网全部分组。"""

    def __init__(self, master: tk.Misc, *,
                 on_change: Callable[[], None] | None = None,
                 width: int = 18) -> None:
        super().__init__(master, text="比例", width=width, style="TButton")
        self._on_change = on_change
        self._tokens: list[str] = [RATIO_AUTO]
        self._menu = tk.Menu(self, tearoff=0)
        self.configure(menu=self._menu)
        self._menu.configure(postcommand=self._render_menu)
        self._sync_text()

    # ------------------------------------------------------------ 状态
    def get_ratio(self) -> str:
        if self._tokens == [RATIO_AUTO]:
            return RATIO_AUTO
        return ",".join(self._tokens)

    def set_ratio(self, raw: Any, *, notify: bool = False) -> None:
        text = "" if raw is None else str(raw).strip()
        tokens = [RATIO_AUTO] if text == RATIO_AUTO else ratio_tokens(text)
        self._set_tokens(tokens, notify=notify)

    def resolved_ratio(self) -> str:
        raw = self.get_ratio()
        return auto_ratio_value() if raw == RATIO_AUTO else raw

    def orientation(self) -> str:
        return ratio_orientation(self.resolved_ratio())

    def _set_tokens(self, tokens: list[str], *, notify: bool) -> None:
        clean: list[str] = []
        for token in tokens:
            if token and token not in clean:
                clean.append(token)
        self._tokens = clean
        self._sync_text()
        if notify and self._on_change is not None:
            self._on_change()

    def _summary(self) -> str:
        raw = self.get_ratio()
        if raw == RATIO_AUTO:
            value = auto_ratio_value()
            label = RATIO_LABELS.get(value, value.replace("x", ":"))
            return f"自动（{label}）"
        if not self._tokens:
            return "不限比例"
        if self._tokens == [RATIO_LANDSCAPE]:
            return "全部横屏"
        if self._tokens == [RATIO_PORTRAIT]:
            return "全部竖屏"
        labels = [RATIO_LABELS.get(t, t.replace("x", ":")) for t in self._tokens]
        if len(labels) > 2:
            return f"{len(labels)} 项比例"
        return "+".join(labels)

    def _sync_text(self) -> None:
        try:
            self.configure(text=f"比例：{self._summary()}")
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 菜单
    def _is_checked(self, value: str) -> bool:
        if RATIO_AUTO in self._tokens:
            return False
        if value in self._tokens:
            return True
        if RATIO_LANDSCAPE in self._tokens and value in RATIO_LANDSCAPE_ASPECT:
            return True
        if RATIO_PORTRAIT in self._tokens and value in RATIO_PORTRAIT_MEMBERS:
            return True
        return False

    def _render_menu(self) -> None:
        menu = self._menu
        menu.delete(0, "end")

        def add(label: str, checked: bool, command: Callable[[], None],
                state: str = "normal") -> None:
            prefix = CHECK if checked else BLANK
            menu.add_command(label=f"{prefix} {label}", command=command, state=state)

        add("自动（按最大显示器）", self._tokens == [RATIO_AUTO],
            lambda: self._set_tokens([RATIO_AUTO], notify=True))
        menu.add_separator()
        add("全部横屏", RATIO_LANDSCAPE in self._tokens,
            lambda: self._set_tokens([RATIO_LANDSCAPE], notify=True))
        add("全部竖屏", RATIO_PORTRAIT in self._tokens,
            lambda: self._set_tokens([RATIO_PORTRAIT], notify=True))
        add("不限比例", not self._tokens,
            lambda: self._set_tokens([], notify=True))
        menu.add_separator()
        for group, items in RATIO_GROUPS:
            menu.add_command(label=group, state="disabled")
            for value, label in items:
                add(label, self._is_checked(value),
                    lambda v=value: self._toggle(v))

    def _toggle(self, value: str) -> None:
        tokens = [t for t in self._tokens if t != RATIO_AUTO]
        if value in tokens:
            tokens = [t for t in tokens if t != value]
        elif RATIO_LANDSCAPE in tokens and value in RATIO_LANDSCAPE_ASPECT:
            # 从「全部横屏」组里去掉某一项：展开成具体比例再减掉它
            rest = RATIO_LANDSCAPE_ASPECT - {value}
            tokens = _order_tokens((set(tokens) - {RATIO_LANDSCAPE}) | rest)
        elif RATIO_PORTRAIT in tokens and value in RATIO_PORTRAIT_MEMBERS:
            rest = RATIO_PORTRAIT_MEMBERS - {value}
            tokens = _order_tokens((set(tokens) - {RATIO_PORTRAIT}) | rest)
        else:
            tokens.append(value)
            tokens = _order_tokens(set(tokens))
        self._set_tokens(tokens, notify=True)


class ResolutionPicker(ttk.Frame):
    """分辨率选择器：模式（至少/精确）+ 自适应 / 官网 23 档预置 / 自定义。"""

    def __init__(self, master: tk.Misc, *,
                 custom_resolver: Callable[[], str | None] | None = None,
                 on_change: Callable[[], None] | None = None,
                 style: str = "TFrame") -> None:
        super().__init__(master, style=style)
        self._custom_resolver = custom_resolver
        self._on_change = on_change
        self._orientation = "landscape"
        self._mode = "atleast"
        self._value = "auto"        # auto / custom / WxH
        self._custom = ""

        self.var_mode = tk.StringVar(value=RESOLUTION_MODES["atleast"])
        self.cmb_mode = ttk.Combobox(
            self, textvariable=self.var_mode, state="readonly", width=4,
            values=list(RESOLUTION_MODES.values()),
        )
        self.cmb_mode.pack(side="left")
        self.cmb_mode.bind("<<ComboboxSelected>>", self._on_mode_selected)

        self.var_value = tk.StringVar()
        self.cmb_value = ttk.Combobox(
            self, textvariable=self.var_value, state="readonly", width=22,
        )
        self.cmb_value.pack(side="left", padx=(4, 0))
        self.cmb_value.bind("<<ComboboxSelected>>", self._on_value_selected)
        self._refresh_values()
        self._sync_text()

    # ------------------------------------------------------------ 对外
    def set_orientation(self, orientation: str) -> None:
        """比例方向变了：更新「自适应」显示的目标分辨率。"""
        mode = str(orientation or "landscape").strip().lower()
        if mode not in ("landscape", "portrait", "any"):
            mode = "landscape"
        if mode == self._orientation:
            return
        self._orientation = mode
        self._refresh_values()
        if self._value == "auto":
            self._sync_text()

    def set_resolution(self, mode: str, value: Any, *,
                       notify: bool = False) -> None:
        mode_key = str(mode or "atleast").strip().lower()
        if mode_key not in RESOLUTION_MODES:
            mode_key = "atleast"
        text = str(value or "auto").strip()
        if text in ("", "auto"):
            self._value = "auto"
        elif text in RESOLUTION_VALUE_BY_LABEL:
            self._value = RESOLUTION_VALUE_BY_LABEL[text]
        elif text in RESOLUTION_LABEL_BY_VALUE:
            self._value = text
        else:
            self._value = "custom"
            self._custom = text
        self._mode = mode_key
        self.var_mode.set(RESOLUTION_MODES[mode_key])
        self._refresh_values()
        self._sync_text()
        if notify:
            self._notify()

    def get_mode(self) -> str:
        return self._mode

    def get_value(self) -> str:
        if self._value == "auto":
            return "auto"
        if self._value == "custom":
            return self._custom or "auto"
        return self._value

    # ------------------------------------------------------------ 内部
    def _auto_label(self) -> str:
        return f"{AUTO_LABEL}（{target_resolution_text(self._orientation)}）"

    def _refresh_values(self) -> None:
        values = [self._auto_label()]
        values += [RESOLUTION_LABEL_BY_VALUE[v] for v in RESOLUTION_PRESET_VALUES]
        values.append(CUSTOM_LABEL)
        try:
            self.cmb_value.configure(values=values)
        except tk.TclError:
            pass

    def _sync_text(self) -> None:
        if self._value == "auto":
            text = self._auto_label()
        elif self._value == "custom":
            text = f"{CUSTOM_LABEL}：{self._custom}"
        else:
            text = RESOLUTION_LABEL_BY_VALUE.get(self._value, self._value)
        try:
            self.var_value.set(text)
        except tk.TclError:
            pass

    def _on_mode_selected(self, _event: tk.Event | None = None) -> None:
        self._mode = RESOLUTION_MODE_BY_LABEL.get(self.var_mode.get(), "atleast")
        self._notify()

    def _on_value_selected(self, _event: tk.Event | None = None) -> None:
        text = self.var_value.get()
        if text == CUSTOM_LABEL:
            value = self._custom_resolver() if self._custom_resolver else None
            if value:
                self._value = "custom"
                self._custom = str(value)
            # 取消输入：保持旧值，下面 _sync_text 会还原显示
        elif text in RESOLUTION_VALUE_BY_LABEL:
            self._value = RESOLUTION_VALUE_BY_LABEL[text]
        elif text.startswith(AUTO_LABEL):
            self._value = "auto"
        self._sync_text()
        self._notify()

    def _notify(self) -> None:
        if self._on_change is not None:
            self._on_change()
