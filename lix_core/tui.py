"""TUI 界面模块 - Textual TUI 实现（Tokyo Night 主题）

视图层结构（业务、命令、快捷键与数据逻辑不在此改动）：
  ┌──────────────────────────────────────────────────────┐
  │ Lix CLI v… <工作区>        <模型> <模式标签>           │ 顶部标题栏 + 状态标签
  ├──────────────────────────────────────────────────────┤
  │ 空状态：字标 / 信息卡（模型·目录·入口·提示）             │
  │ 会话态：用户左竖条块 / AI Markdown / 工具单行收据         │ 主体信息区
  ├──────────────────────────────────────────────────────┤
  │ > 输入消息或 @文件路径                        INSERT   │ 输入行（聚焦高亮）
  │ Enter 发送  Tab 补全  Ctrl+P 命令  Shift+Tab 模式 …      │ 快捷键栏（随上下文）
  │ <模型>  上下文剩余 100%                    <工作目录>     │ 状态行
  └──────────────────────────────────────────────────────┘

主题色全部集中在 `_Theme`（Tokyo Night），样式表与富文本只引用 token；
装饰只用 Unicode 单线制表符与基础符号，宽度对齐一律按 wcwidth 显示列计算。
Vim 模态编辑逻辑全部在 vim_keys.py（纯函数可单测），本文件只做按键映射。
"""

import os
import sys

from .constants import TEXTUAL_AVAILABLE, VERSION

# ── Win32 控制台模式位 ──
# ENABLE_WRAP_AT_EOL_OUTPUT：光标写到行尾后自动换行。底行写满时 conhost 会
# 硬件上滚整屏，表现为"底行内容一多就整屏跳一下 + 留重影"。
# 清掉这一位后，超出右边界的字符直接丢弃，不再触发上滚。
_WIN_ENABLE_WRAP_AT_EOL_OUTPUT = 0x0002
_WIN_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


def _compute_anti_wrap_console_mode(current_mode: int) -> int:
    """算出去掉行尾自动换行、但保留 VT 序列处理的控制台模式。"""
    return ((int(current_mode) | _WIN_ENABLE_VIRTUAL_TERMINAL_PROCESSING)
            & ~_WIN_ENABLE_WRAP_AT_EOL_OUTPUT)


if TEXTUAL_AVAILABLE:
    import re
    import time
    import asyncio
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical, VerticalScroll, Container
    from textual.widgets import Static, TextArea, Input, Rule
    from textual.widget import Widget
    from textual.screen import ModalScreen
    from textual.reactive import var
    from textual.binding import Binding
    from textual import on
    from .vim_keys import VimInputState
    from .model_registry import parse_context_k, format_context_k
    import os
    from rich.syntax import Syntax
    from rich.panel import Panel
    from rich.box import SQUARE
    from rich.text import Text
    from rich.cells import cell_len
    from rich.segment import Segment
    from rich.markdown import Markdown as _RichMarkdown, ListItem as _RichListItem
    from rich.markdown import BlockQuote as _RichBlockQuote
    from rich.theme import Theme as _RichTheme
    from rich.style import Style as _RichStyle
    from rich.color import Color as _RichColor
    from rich.syntax import PygmentsSyntaxTheme as _PygmentsSyntaxTheme
    from pygments.style import Style as _PygmentsStyle
    from pygments import token as _ptok
    from textual.scrollbar import ScrollBarRender

    # ── Tokyo Night 主题色板（本文件唯一颜色来源，禁止在样式或 widget 里散落 hex）──
    # 参考 diegomarino/tui-design 的 tokyonight-night 44-token 映射与 folke/tokyonight.nvim：
    # 指定的 muted 色在 Tokyo Night 中即 blue（主强调色），用于焦点边框、激活标签、
    # 键位提示与选中标记；正文次级文本用同族 fg_dark，弱化提示用 dark5，避免整屏泛蓝。
    class _Theme:
        # 指定基础十色（原值）
        BG = "#1a1b26"
        PANEL = "#24283b"
        BORDER = "#3b4261"
        TEXT = "#c0caf5"
        MUTED = "#7aa2f7"
        GREEN = "#9ece6a"
        YELLOW = "#e0af68"
        RED = "#f7768e"
        PURPLE = "#bb9af7"

        # 同源辅助色（Tokyo Night 官方 night 调色板成员，集中定义）
        BLUE = MUTED            # 主强调色（accent.primary）
        FG_DARK = "#a9b1d6"     # fg.muted：次级正文（对比度 > 7:1）
        FG_FAINT = "#737aa2"    # fg.faint（dark5）：时间戳、弱提示（对比度 > 4.5:1）
        SEL_BG = "#292e42"      # bg_highlight：选中行背景（CursorLine 色）
        REVERSE_FG = "#15161e"  # fg.on-accent：亮底反色标签上的深色字

        # ── 语义别名（只引用上面的 token，不再出现新的色值）──
        BG_LIGHT = PANEL
        BG_INPUT = BG
        BORDER_FOCUS = MUTED
        TEXT_DIM = FG_DARK
        TEXT_MUTED = FG_FAINT
        ACCENT = BLUE
        ACCENT2 = PURPLE
        SUCCESS = GREEN
        WARNING = YELLOW
        ERROR = RED
        USER = BLUE
        AI = TEXT
        TOOL = FG_DARK
        TOOL_ERR = RED
        CODE_BG = BG
        GLOW = BLUE
        THINKING = FG_FAINT
        WELCOME_ACCENT = TEXT
        BLACK = BG
        LOGO = BLUE             # 单色字标（无渐变）
        CMD = BLUE              # 命令 / 快捷键键名
        LINK = BLUE             # 链接 / 可交互提示
        STATUS = BLUE           # 状态标签
        LABEL = FG_DARK         # 信息卡字段标签
        ICON = FG_FAINT         # 次要符号锚点

    # 图标与装饰符号白名单：Unicode 单线制表符 + 基础块符号 + ASCII（禁 emoji / Nerd Font）
    _SPINNER_FRAMES = ("-", "\\", "|", "/")

    # Textual 默认滚动条端点用 1/8 块字符（▁▂▃▄▅▆▇▉▊▋▍▎▏），不在装饰白名单内；
    # 端点统一收敛为实心 █，轨道与滑块配色仍由各容器 scrollbar-* 主题 token 给出。
    ScrollBarRender.VERTICAL_BARS = ["█"] * 8
    ScrollBarRender.HORIZONTAL_BARS = ["█"] * 8

    class _TokyoNightPygments(_PygmentsStyle):
        """代码高亮样式：色值全部引用 _Theme token，背景与 CODE_BG 一致。"""
        background_color = _Theme.CODE_BG
        styles = {
            _ptok.Text: _Theme.TEXT,
            _ptok.Token: _Theme.TEXT,
            _ptok.Comment: _Theme.FG_FAINT,
            _ptok.Keyword: _Theme.PURPLE,
            _ptok.Keyword.Constant: _Theme.YELLOW,
            _ptok.Keyword.Type: _Theme.MUTED,
            _ptok.Operator: _Theme.FG_DARK,
            _ptok.Punctuation: _Theme.FG_DARK,
            _ptok.Name.Builtin: _Theme.MUTED,
            _ptok.Name.Function: _Theme.MUTED,
            _ptok.Name.Class: _Theme.YELLOW,
            _ptok.Name.Exception: _Theme.YELLOW,
            _ptok.Name.Decorator: _Theme.YELLOW,
            _ptok.Name.Tag: _Theme.PURPLE,
            _ptok.Name.Attribute: _Theme.MUTED,
            _ptok.Literal.String: _Theme.GREEN,
            _ptok.Literal.Number: _Theme.YELLOW,
            _ptok.Generic.Deleted: _Theme.RED,
            _ptok.Generic.Inserted: _Theme.GREEN,
            _ptok.Generic.Heading: f"bold {_Theme.MUTED}",
            _ptok.Error: _Theme.RED,
        }

    _SYN_THEME = _PygmentsSyntaxTheme(_TokyoNightPygments)

    class _CodeSyntax(Syntax):
        """代码块视图：固定行号颜色，避免 Rich 按比例混色产生色板外色值。"""

        def _get_line_numbers_color(self, blend: float = 0.3):
            return _RichColor.parse(_Theme.FG_FAINT)

    # Markdown 元素颜色（仅主题上下文内生效，颜色全部来自 _Theme）
    _MD_RICH_THEME = _RichTheme({
        "markdown.text": _RichStyle.parse(_Theme.TEXT),
        "markdown.paragraph": _RichStyle.parse(_Theme.TEXT),
        "markdown.strong": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.em": _RichStyle.parse(_Theme.FG_DARK),
        "markdown.emph": _RichStyle.parse(_Theme.FG_DARK),
        "markdown.s": _RichStyle.parse(_Theme.FG_FAINT),
        "markdown.code": _RichStyle.parse(f"{_Theme.TEXT} on {_Theme.PANEL}"),
        "markdown.code_block": _RichStyle.parse(f"{_Theme.TEXT} on {_Theme.CODE_BG}"),
        "markdown.block_quote": _RichStyle.parse(_Theme.FG_DARK),
        "markdown.list": _RichStyle.parse(_Theme.TEXT),
        "markdown.item": _RichStyle.parse(_Theme.TEXT),
        "markdown.item.bullet": _RichStyle.parse(_Theme.MUTED),
        "markdown.item.number": _RichStyle.parse(_Theme.MUTED),
        "markdown.hr": _RichStyle.parse(_Theme.BORDER),
        "markdown.h1": _RichStyle.parse(f"bold {_Theme.MUTED}"),
        "markdown.h1.border": _RichStyle.parse(_Theme.BORDER),
        "markdown.h2": _RichStyle.parse(f"bold {_Theme.MUTED}"),
        "markdown.h3": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.h4": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.h5": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.h6": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.h7": _RichStyle.parse(f"bold {_Theme.TEXT}"),
        "markdown.link": _RichStyle.parse(f"underline {_Theme.LINK}"),
        "markdown.link_url": _RichStyle.parse(_Theme.FG_FAINT),
        "markdown.table.border": _RichStyle.parse(_Theme.BORDER),
        "markdown.table.header": _RichStyle.parse(f"bold {_Theme.MUTED}"),
        "markdown.kbd": _RichStyle.parse(f"bold {_Theme.YELLOW}"),
    })

    class _WhitelistListItem(_RichListItem):
        """Markdown 列表项：圆点用白名单 ○ 替代默认 •（纯视图字符替换）。"""
        def render_bullet(self, console, options):
            render_options = options.update(width=options.max_width - 3)
            lines = console.render_lines(self.elements, render_options, style=self.style)
            bullet_style = console.get_style("markdown.item.bullet", default="none")
            for i, line in enumerate(lines):
                yield Segment(" ○ " if i == 0 else "   ", bullet_style)
                yield from line
                yield Segment("\n")

    class _ThemedBlockQuote(_RichBlockQuote):
        """引用块：左侧 ▌ 用主强调蓝，正文用次级前景色（颜色取自 _Theme）。"""
        def __rich_console__(self, console, options):
            render_options = options.update(width=options.max_width - 4)
            lines = console.render_lines(self.elements, render_options, style=self.style)
            bar_style = _RichStyle(color=_Theme.MUTED)
            new_line = Segment("\n")
            padding = Segment("▌ ", bar_style)
            for line in lines:
                yield padding
                yield from line
                yield new_line

    class _ThemeMarkdown(_RichMarkdown):
        """Tokyo Night Markdown：局部推入主题上下文渲染成已解析 Segment，出栈干净无副作用。"""
        elements = {
            **_RichMarkdown.elements,
            "list_item_open": _WhitelistListItem,
            "blockquote_open": _ThemedBlockQuote,
        }

        def __rich_console__(self, console, options):
            console.push_theme(_MD_RICH_THEME)
            try:
                yield from super().__rich_console__(console, options)
            finally:
                console.pop_theme()


    _TUI_CSS = f"""
    /* ── 全局基底（颜色只引用 _Theme，由 Textual 负责向 256 色/16 色降级）── */
    Screen {{
        background: {_Theme.BG};
        color: {_Theme.TEXT};
        overflow: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
    }}

    #app-container {{
        height: 1fr;
        width: 100%;
        background: {_Theme.BG};
    }}

    /* ── 顶部标题栏：承载品牌、工作区与状态标签（tag 反色样式由 Text 分段给出）── */
    #tui-header {{
        height: 1;
        width: 100%;
        display: block;
        background: {_Theme.PANEL};
        color: {_Theme.TEXT};
        padding: 0 1;
    }}

    /* ── 左侧栏（默认隐藏，F1 呼出；聚焦时右边框高亮、标题反色）── */
    #sidebar {{
        width: 28;
        min-width: 28;
        height: 1fr;
        background: {_Theme.PANEL};
        border-right: solid {_Theme.BORDER};
        display: none;
        overflow: hidden;
    }}
    #sidebar.visible {{
        display: block;
    }}
    #sidebar:focus-within {{
        border-right: solid {_Theme.BORDER_FOCUS};
    }}
    #sidebar-title {{
        height: 1;
        min-height: 1;
        width: 100%;
        padding: 0 1;
        background: {_Theme.PANEL};
        color: {_Theme.TEXT};
        text-style: bold;
    }}
    #sidebar:focus-within #sidebar-title {{
        background: {_Theme.ACCENT};
        color: {_Theme.BG};
    }}

    #sidebar-content {{
        height: 1fr;
        width: 100%;
        padding: 0 1;
        background: {_Theme.PANEL};
        overflow-x: hidden;
        scrollbar-color: {_Theme.BORDER};
        scrollbar-background: {_Theme.PANEL};
        scrollbar-color-hover: {_Theme.ACCENT};
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
        scrollbar-gutter: stable;
    }}
    #sidebar-content:focus {{
        background-tint: transparent;
    }}
    .panel-section {{
        height: auto;
        padding: 0 0 0 1;
        margin: 0 0 1 0;
        border: none;
        border-left: solid {_Theme.PANEL};
        background: {_Theme.PANEL};
    }}
    .panel-section:focus,
    .panel-section:focus-within {{
        border-left: solid {_Theme.BORDER_FOCUS};
    }}
    .panel-heading {{
        height: 1;
        width: 100%;
        padding: 0 1;
        color: {_Theme.LABEL};
        background: {_Theme.PANEL};
        text-style: bold;
    }}
    .panel-section:focus .panel-heading,
    .panel-section:focus-within .panel-heading {{
        background: {_Theme.ACCENT};
        color: {_Theme.BG};
    }}
    .panel-body {{
        height: auto;
        width: 100%;
        background: {_Theme.PANEL};
    }}
    .panel-body > Static {{
        width: 100%;
        height: auto;
        background: {_Theme.PANEL};
        color: {_Theme.TEXT};
    }}

    /* ── 命令面板（同屏覆盖层：不透明底色避免宽字符切割，聚焦时边框高亮 + 标题反色）── */
    #pal-overlay {{
        display: none;
        dock: top;
        layer: 1;
        width: 100%;
        height: 100%;
        align: center middle;
        background: {_Theme.BG};
    }}
    #pal-box {{
        width: 76;
        max-width: 94%;
        height: auto;
        max-height: 92%;
        background: {_Theme.PANEL};
        border: solid {_Theme.BORDER};
        padding: 0 1;
        overflow: hidden;
    }}
    #pal-box:focus-within {{
        border: solid {_Theme.BORDER_FOCUS};
    }}
    #pal-title {{
        height: 1;
        width: 100%;
        color: {_Theme.TEXT};
        background: {_Theme.PANEL};
        text-style: bold;
        padding: 0 1;
        margin: 0;
        overflow: hidden;
    }}
    #pal-box:focus-within #pal-title {{
        background: {_Theme.ACCENT};
        color: {_Theme.BG};
    }}
    #pal-hint {{
        color: {_Theme.TEXT_MUTED};
        background: {_Theme.PANEL};
        height: 1;
        width: 100%;
        padding: 0 1;
        margin: 0 0 1 0;
        overflow: hidden;
    }}
    #pal-input {{
        background: {_Theme.BG};
        border: none;
        height: 1;
        min-height: 1;
        width: 100%;
        color: {_Theme.TEXT};
        padding: 0 1;
        margin: 0 0 1 0;
        overflow: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
        background-tint: transparent;
    }}
    #pal-input:focus {{
        border: none;
        background: {_Theme.SEL_BG};
        background-tint: transparent;
    }}
    #pal-input .input--placeholder,
    #pal-input .input--suggestion {{
        color: {_Theme.FG_FAINT};
    }}
    #pal-input .input--cursor {{
        color: {_Theme.BG};
        background: {_Theme.MUTED};
    }}
    #pal-input .input--selection {{
        color: {_Theme.TEXT};
        background: {_Theme.SEL_BG};
    }}
    #pal-list {{
        height: auto;
        max-height: 12;
        background: {_Theme.PANEL};
        overflow: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
    }}
    #pal-detail {{
        height: 2;
        min-height: 2;
        max-height: 2;
        padding: 0 1;
        color: {_Theme.TEXT_MUTED};
        background: {_Theme.PANEL};
        border-top: solid {_Theme.BORDER};
        overflow: hidden;
    }}
    .pal-item {{
        height: 1;
        padding: 0 1;
        color: {_Theme.TEXT};
        background: {_Theme.PANEL};
    }}
    .pal-sel {{
        background: {_Theme.SEL_BG};
        color: {_Theme.TEXT};
        text-style: bold;
    }}
    .pal-dim {{
        color: {_Theme.TEXT_MUTED};
    }}
    .pal-group {{
        height: 1;
        color: {_Theme.TEXT_MUTED};
        text-style: bold;
        padding: 0 1;
        background: {_Theme.PANEL};
    }}

    /* ── 主体信息区（Home 空状态 / 会话消息流）── */
    #main {{
        width: 1fr;
        height: 1fr;
        background: {_Theme.BG};
    }}

    #chat-scroll {{
        display: none;
        height: 1fr;
        width: 100%;
        background: {_Theme.BG};
        overflow-x: hidden;
        scrollbar-color: {_Theme.BORDER};
        scrollbar-background: {_Theme.BG};
        scrollbar-color-hover: {_Theme.ACCENT};
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
        scrollbar-gutter: stable;
        padding: 0 1;
    }}
    #chat-scroll:focus {{
        background-tint: transparent;
    }}

    /* 加载态：只在这一行动画，顶栏不放 spinner，避免双重运动信号 */
    #stage-line {{
        height: 1;
        width: 100%;
        padding: 0 1;
        background: {_Theme.BG};
        color: {_Theme.ACCENT};
        display: none;
    }}
    #stage-line.active {{
        display: block;
    }}

    .msg-user-box {{
        color: {_Theme.TEXT};
        background: {_Theme.PANEL};
        border-left: solid {_Theme.USER};
        padding: 0 1;
        margin: 1 1 0 1;
    }}
    .msg-user-meta {{
        color: {_Theme.TEXT_MUTED};
        background: {_Theme.BG};
        padding: 0 1 0 2;
        margin: 0 1 0 1;
        height: 1;
    }}
    .md-body {{
        color: {_Theme.TEXT};
        background: {_Theme.BG};
        padding: 0 1 0 2;
        margin: 0;
    }}
    .msg-ai {{
        color: {_Theme.AI};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-system {{
        color: {_Theme.TEXT_DIM};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-system-line {{
        color: {_Theme.TEXT_DIM};
        background: {_Theme.BG};
        padding: 0 1 0 2;
        opacity: 0;
        transition: opacity 400ms in_out_cubic;
    }}
    .msg-system-line.visible {{
        opacity: 1;
    }}
    .msg-tool-ok {{
        color: {_Theme.TOOL};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-tool-err {{
        color: {_Theme.TOOL_ERR};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .tool-row {{
        color: {_Theme.TOOL};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .tool-detail {{
        color: {_Theme.TEXT_MUTED};
        background: {_Theme.BG};
        padding: 0 1 0 4;
    }}
    .msg-thinking {{
        color: {_Theme.THINKING};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .thinking-indicator {{
        color: {_Theme.THINKING};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-error {{
        color: {_Theme.ERROR};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-dim {{
        color: {_Theme.TEXT_MUTED};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-warn {{
        color: {_Theme.WARNING};
        background: {_Theme.BG};
        padding: 0 1 0 2;
    }}
    .msg-welcome {{
        color: {_Theme.WELCOME_ACCENT};
        background: {_Theme.BG};
        padding: 0 1 0 2;
        text-style: bold;
    }}
    .msg-welcome-line {{
        color: {_Theme.WELCOME_ACCENT};
        background: {_Theme.BG};
        padding: 0 1 0 2;
        text-style: bold;
        opacity: 0;
        transition: opacity 400ms in_out_cubic;
    }}
    .msg-welcome-line.visible {{
        opacity: 1;
    }}
    .code-block {{
        background: {_Theme.CODE_BG};
        border: none;
        padding: 0 1 0 2;
        margin: 0 1 0 1;
    }}

    /* ── 底部输入区：单线分隔线 + > 提示符 + 右侧 Vim 模式标签，聚焦时线/提示符高亮 ── */
    #input-area {{
        height: auto;
        min-height: 2;
        max-height: 22;
        padding: 0;
        background: {_Theme.BG};
    }}
    #input-rule-top {{
        height: 1;
        min-height: 1;
        width: 100%;
        margin: 0;
        color: {_Theme.BORDER};
        background: {_Theme.BG};
    }}
    #input-area:focus-within #input-rule-top,
    #input-area.focused #input-rule-top {{
        color: {_Theme.BORDER_FOCUS};
    }}
    #input-line {{
        height: auto;
        min-height: 1;
        max-height: 5;
        width: 100%;
        padding: 0 1;
        background: {_Theme.BG};
    }}
    #input-prompt {{
        color: {_Theme.ACCENT2};
        width: 2;
        height: 1;
        background: {_Theme.BG};
    }}
    #input-area:focus-within #input-prompt {{
        color: {_Theme.BORDER_FOCUS};
        text-style: bold;
    }}
    #user-input {{
        height: 1;
        min-height: 1;
        max-height: 5;
        background: {_Theme.BG};
        color: {_Theme.TEXT};
        padding: 0;
        border: none;
        width: 1fr;
        overflow-x: hidden;
        scrollbar-size-vertical: 0;
        scrollbar-size-horizontal: 0;
        background-tint: transparent;
    }}
    #user-input:focus {{
        background: {_Theme.BG};
        background-tint: transparent;
    }}
    #user-input .text-area--cursor {{
        color: {_Theme.BG};
        background: {_Theme.MUTED};
    }}
    #user-input .text-area--placeholder {{
        color: {_Theme.TEXT_MUTED};
        text-style: none;
    }}
    #user-input .text-area--cursor-line {{
        background: {_Theme.BG};
    }}
    #user-input .text-area--selection {{
        background: {_Theme.SEL_BG};
        color: {_Theme.TEXT};
    }}
    #input-hint {{
        width: auto;
        height: 1;
        padding: 0 0 0 1;
        background: {_Theme.BG};
        color: {_Theme.TEXT_MUTED};
        display: block;
    }}

    /* ── 斜杠命令 / @文件 内联菜单 ── */
    #slash-menu {{
        height: 0;
        width: 100%;
        padding: 0 1;
        display: none;
        dock: top;
        background: {_Theme.PANEL};
        border: none;
    }}
    #slash-menu.visible {{
        display: block;
    }}

    /* ── 底部快捷键栏 + 状态行（两行固定，不随历史伸缩）── */
    #status-bar {{
        height: 2;
        width: 100%;
        background: {_Theme.PANEL};
        padding: 0 1;
    }}
    #status-line-1 {{
        height: 1;
        width: 100%;
        padding: 0;
        background: {_Theme.PANEL};
        color: {_Theme.TEXT};
    }}
    #status-line-2 {{
        height: 1;
        width: 100%;
        padding: 0;
        background: {_Theme.PANEL};
        color: {_Theme.TEXT_DIM};
    }}

    /* Home 主体吸收全部弹性高度：输入区与底部两行状态栏始终沉底贴边 */
    #home-hero {{
        height: 1fr;
        width: 100%;
        padding: 0;
        background: {_Theme.BG};
        overflow: hidden;
    }}
    #main.chat-mode #home-hero {{
        display: none;
    }}
    #main.chat-mode #chat-scroll {{
        display: block;
    }}
    .logo-line {{
        color: {_Theme.LOGO};
        text-style: bold;
        text-align: center;
        padding: 0;
    }}
    .logo-line-b {{
        color: {_Theme.TEXT};
        text-style: bold;
        text-align: center;
        padding: 0;
    }}
    .home-tag {{
        color: {_Theme.TEXT_DIM};
        text-align: center;
        padding: 0 0 1 0;
    }}
    .welcome-compact {{
        color: {_Theme.WELCOME_ACCENT};
        background: {_Theme.BG};
        padding: 0 2;
        text-style: bold;
    }}
    """


    class _TUIBridge:
        """桥接 TUI ↔ AICLI"""
        def __init__(self, cli):
            self.cli = cli

        def engines(self) -> list:
            return list(self.cli.engines.keys())

        def current_engine(self) -> str:
            return self.cli.get_current_engine_name()

        def tools(self) -> list:
            return self.cli.liugin_manager.tools

        def history(self) -> list:
            return self.cli.shared_conversation_history

        def switch_engine(self, name: str) -> bool:
            if name in self.cli.engines:
                self.cli.switch_engine(name)
                return True
            return False

        def sessions(self) -> list:
            mgr = getattr(self.cli, 'session_manager', None)
            if mgr and hasattr(mgr, 'list_sessions'):
                try:
                    return mgr.list_sessions()
                except Exception:
                    return []
            return []

        def plan_mode(self) -> bool:
            return bool(getattr(self.cli, 'plan_mode', False))

        def current_plan(self) -> str:
            return getattr(self.cli, 'current_plan', '') or ""

        def cwd(self) -> str:
            return os.getcwd()


    # ──═
    #  动画辅助组件
    # ──═

    class ThinkingSpinner(Static):
        """加载态指示器：ASCII 四帧旋转（跨终端稳定，不用盲文/emoji）"""
        FRAMES = list(_SPINNER_FRAMES)
        DOTS_FRAMES = ["   ", ".  ", ".. ", "..."]

        def __init__(self, **kwargs):
            super().__init__("", markup=False, **kwargs)
            self._frame = 0
            self._dot_frame = 0
            self._running = False

        def on_mount(self):
            self._running = True
            # 注意：Widget 内部属性名 self._animate 会覆盖同名方法，故用 _spin_tick
            self._spin_tick()
            self.set_interval(0.1, self._spin_tick)

        def _spin_tick(self):
            if not self._running:
                return
            spinner = self.FRAMES[self._frame % len(self.FRAMES)]
            dots = self.DOTS_FRAMES[self._dot_frame % len(self.DOTS_FRAMES)]
            t = Text()
            t.append(f"  {spinner} ", style=f"bold {_Theme.ACCENT}")
            t.append(f"思考中{dots}", style=_Theme.THINKING)
            self.update(t)
            self._frame += 1
            if self._frame % 3 == 0:
                self._dot_frame += 1

        def stop(self):
            self._running = False


    class AnimatedWelcome(Static):
        """逐行动画显示的欢迎组件"""
        def __init__(self, lines, **kwargs):
            super().__init__("", **kwargs)
            self._lines = lines
            self._current = 0

        def on_mount(self):
            self.set_interval(0.12, self._show_next_line)

        def _show_next_line(self):
            if self._current < len(self._lines):
                current_text = self.renderable
                new_line = self._lines[self._current]
                if self._current == 0:
                    self.update(new_line)
                else:
                    self.update(str(current_text) + "\n" + new_line)
                self._current += 1


    class MessageBubble(Static):
        """带入场动画的消息行"""
        def __init__(self, text, **kwargs):
            super().__init__(text, **kwargs)
            self.styles.opacity = 0

        def on_mount(self):
            # textual >= 8: Widget.opacity 是只读属性，直接 animate 会抛。
            # 动画也不用（在途动画会让 _wait_for_screen 判定泵未就绪）——直接到位。
            self.styles.opacity = 1.0


    class TypewriterBubble(Static):
        """打字机气泡：收到多少就存多少，显示多快自己说了算。

        之前正文流式是 `w.update(整个缓冲区)`，每次重画全部已收内容。
        Textual 会把密集 update 合并成一帧渲染，于是视觉上是「整块突然出现」。

        这里维护两个游标：
            _recv  已从引擎收到的字符数
            _shown 已显示到屏幕的字符数
        定时器按速率推进 _shown，把 [_shown, _recv) 之间的字符显示出来。

        速率自适应有两条：
        1) 跟随模型流速：记录每次 feed 的到达间隔，估出模型吐字速率，
           显示速度贴着它走——模型快就显示快，模型慢就慢慢出，
           既有打字动画感，又不会「模型早已说完，屏幕还在补字」。
        2) 落后兜底：显示落后太多时提速，避免长回答永远追不上。
        """

        TICK = 0.045             # 每帧间隔（秒）
        MIN_CHARS_PER_TICK = 2   # 每帧最少显示字符数
        MAX_CHARS_PER_TICK = 80  # 每帧最多显示字符数
        DEFAULT_CPS = 120.0      # 估不出模型流速时的默认显示速度（字符/秒）
        FINISH_FRACTION = 0.15   # 收尾时每帧吃掉剩余量的比例（≈7 帧打完）
        CATCHUP_THRESHOLD = 300  # 落后超过这个字符数就开始提速
        RATE_WINDOW = 6          # 用最近 N 次 feed 间隔估算模型流速

        def __init__(self, **kwargs):
            super().__init__("", markup=False, **kwargs)
            self._recv = 0
            self._shown = 0
            self._text = ""
            self._timer = None
            self._done_cb = None
            self._feed_times = []   # 最近几次 feed 的到达时刻
            self._feed_chars = []   # 对应的增量字符数
            self._finished = False   # 流是否已结束（结束后才允许停表）

        # ── 对外接口 ──

        def feed(self, text: str, arrived_at: float = None):
            """喂入新到的文本。

            arrived_at: 该片在**引擎线程**里的到达时刻（time.monotonic）。
            必须从引擎线程取，不能在这里取——本方法在 UI 线程执行，
            同一轮里多片会被批处理成同一时刻，速率就估不出来了。
            """
            if not text:
                return
            # 防御：finish 之后若还有新内容（多轮共用气泡的情况），重新开表
            if self._finished:
                self._finished = False
            self._text += text
            self._recv = len(self._text)
            self._record_arrival(len(text), arrived_at)
            self._ensure_timer()

        def finish(self, callback=None):
            """流结束：进入快速收尾模式，把剩余内容打完。

            不是一次性全补（那样又变回「整块蹦出来」），
            而是每帧吃掉剩余量的一个比例——7 帧左右打完，约 0.3 秒，
            观感上像「写完了最后几个字」，而不是「啪一下全出来」。
            """
            self._finished = True
            self._done_cb = callback
            self._ensure_timer()

        def _finish_step(self) -> int:
            """收尾阶段这一帧显示多少字符：剩余量的固定比例。"""
            remaining = self._recv - self._shown
            if remaining <= 0:
                return 0
            # 至少 1 字；剩余越多每帧吃得越多（保证帧数恒定，约 7 帧收完）
            step = max(1, int(remaining * self.FINISH_FRACTION))
            return min(remaining, step)

        def stop(self):
            """停表（卸载前调用）"""
            if self._timer is not None:
                try:
                    self._timer.stop()
                except Exception:
                    pass
                self._timer = None

        # ── 内部 ──

        def _record_arrival(self, nchars: int, arrived_at=None):
            """记录一次到达，估算模型吐字速率（字符/秒）"""
            import time as _time
            now = arrived_at if arrived_at is not None else _time.monotonic()
            self._feed_times.append(now)
            self._feed_chars.append(nchars)
            if len(self._feed_times) > self.RATE_WINDOW:
                self._feed_times.pop(0)
                self._feed_chars.pop(0)

        def _model_cps(self) -> float:
            """估算模型流速（字符/秒）。样本不足时返回 0。

            关键：UI 线程忙的时候，引擎连发的几片会在同一瞬间批量到达
            （时间戳完全相同）。用「首尾 span」算总速率会被这种批量整片带偏，
            所以主用**有实际时间间隔的相邻对**：同一时刻到达的不计入。
            若所有样本都挤在同一刻（UI 线程长时间繁忙），退化为「首尾总速率」。
            """
            n = len(self._feed_times)
            if n < 2:
                return 0.0
            chars = 0
            span = 0.0
            for i in range(1, n):
                dt = self._feed_times[i] - self._feed_times[i - 1]
                if dt <= 0.001:
                    # 同一时刻批量到达：这段没有时间跨度，不参与速率计算
                    continue
                chars += self._feed_chars[i]
                span += dt
            if span > 0.001 and chars > 0:
                return chars / span
            # 全部同刻到达：退化为首尾总速率（至少有一个真实跨度）
            total_span = self._feed_times[-1] - self._feed_times[0]
            total_chars = sum(self._feed_chars)
            if total_span > 0.001 and total_chars > 0:
                return total_chars / total_span
            return 0.0

        def on_mount(self):
            self.styles.opacity = 1.0
            self._ensure_timer()

        def _ensure_timer(self):
            """确保定时器在跑。

            气泡是动态 mount 的：feed() 可能早于 on_mount 触发，
            此时 set_interval 会抛异常（widget 还没进消息泵）。
            所以失败时不能就此放弃——挂到 refresh 之后再试一次。
            """
            if self._timer is not None:
                return
            try:
                self._timer = self.set_interval(self.TICK, self._tick)
            except Exception:
                self._timer = None
                # widget 还没挂好：等下一轮 refresh 再试
                try:
                    self.call_after_refresh(self._ensure_timer)
                except Exception:
                    pass

        def _chars_per_tick(self) -> int:
            """算这一帧该显示多少字符。

            基准是模型自己的吐字速度（换算到每帧），
            再叠加「落后兜底」加速：落后越多越快，但有上限。

            模型流速估不出来时（UI 线程闲、几片一次性到达），
            用 DEFAULT_CPS 这个温和的默认值——
            不能瞬间全显示，那样就退回「整块蹦出来」的老观感了。
            """
            # ① 跟随模型流速：模型每帧吐多少就显示多少
            cps = self._model_cps()
            if cps <= 0:
                cps = self.DEFAULT_CPS
            per_tick = cps * self.TICK

            # ② 落后兜底：落后越多越快，避免长回答永远追不上
            lag = self._recv - self._shown
            if lag > self.CATCHUP_THRESHOLD:
                factor = lag / float(max(1, self.CATCHUP_THRESHOLD))
                per_tick *= max(1.0, factor)

            per_tick = max(self.MIN_CHARS_PER_TICK, per_tick)
            return int(min(self.MAX_CHARS_PER_TICK, per_tick))

        def _tick(self):
            if self._shown >= self._recv:
                # 显示已追平收到的内容。
                # 注意：这时不能停表——流还没结束，只是暂时没新内容，
                # 停表会让后续 feed 的文字永远显示不出来。
                # 只有显式 finish() 过才真正收工。
                if self._finished:
                    if self._done_cb is not None:
                        cb, self._done_cb = self._done_cb, None
                        try:
                            cb()
                        except Exception:
                            pass
                    self.stop()
                return
            if self._finished:
                # 收尾模式：按剩余量的比例吃，快速打完但不是瞬间全出
                n = self._finish_step()
            else:
                n = self._chars_per_tick()
            self._shown = min(self._recv, self._shown + n)
            self._render_shown()

        def _render_shown(self):
            try:
                self.update(self._text[:self._shown])
            except Exception:
                pass


    class TypingIndicator(Static):
        """打字指示器 - 模拟 AI 正在打字"""
        FRAMES = ["●○○", "○●○", "○○●", "○●○"]

        def __init__(self, **kwargs):
            super().__init__("", **kwargs)
            self._frame = 0
            self._running = False

        def on_mount(self):
            self._running = True
            self.set_interval(0.3, self._tick)

        def _tick(self):
            if not self._running:
                return
            dots = self.FRAMES[self._frame % len(self.FRAMES)]
            self.update(f"  {dots} AI 正在输入")
            self._frame += 1

        def stop(self):
            self._running = False


    class ThinkingBlock(Static):
        """思考块：流式追加 + 可折叠（默认收起，避免长思考刷屏）。

        收起态（默认）：单行 `│ + 思考 1.2k 字  最近一句...`。
            字数随分片实时增长，本身就是「它在流」的证据，同时只占一行。
        展开态：标题 + 全文，展开期间照常逐片追加。
        单击切换展开/收起。
        """

        TAIL_CHARS = 32      # 收起态保留的末尾字符数
        MAX_LINES = 300      # 展开态渲染上限，超出则首尾保留、中间省略

        def __init__(self, **kwargs):
            kwargs.setdefault("classes", "msg-thinking")
            kwargs.setdefault("markup", False)
            super().__init__("", **kwargs)
            self._buf = ""
            self._open = False

        # ── 流式追加 ──
        def append(self, chunk):
            self._buf += str(chunk)
            self._repaint()

        @property
        def char_count(self):
            return len(self._buf)

        @property
        def is_open(self):
            return self._open

        @staticmethod
        def _fmt_count(n):
            return ("%d 字" % n) if n < 1000 else ("%.1fk 字" % (n / 1000.0))

        def _repaint(self):
            body = self._buf
            sign = "-" if self._open else "+"
            if not self._open:
                # 只取末尾一小段：思考上万字时也不会退化成 O(n) 的整段处理
                tail = " ".join(body[-400:].split())[-self.TAIL_CHARS:]
                detail = ("  " + tail) if tail else "  ..."
                t = Text()
                t.append(f"  │ {sign} 思考 ", style=_Theme.LABEL)
                t.append(self._fmt_count(len(body)), style=f"bold {_Theme.LABEL}")
                t.append(detail, style=_Theme.THINKING)
                self.update(_fit_row(t, max(20, (self.size.width or 80) - 2)))
                return

            lines = body.splitlines() or [body]
            if len(lines) > self.MAX_LINES:
                dropped = len(lines) - self.MAX_LINES
                lines = (lines[:1]
                         + ["...（中间省略 %d 行）" % dropped]
                         + lines[-(self.MAX_LINES - 3):])
            t = Text()
            t.append(f"  │ - 思考 ", style=_Theme.LABEL)
            t.append(self._fmt_count(len(body)), style=f"bold {_Theme.LABEL}")
            for ln in lines:
                t.append("\n")
                if ln.strip():
                    t.append("  │ ", style=_Theme.BORDER)
                    t.append(_clean_display(ln), style=_Theme.THINKING)
            maxw = max(20, (self.size.width or 80) - 4)
            out = Text()
            for i, ln in enumerate(t.split("\n")):
                if i:
                    out.append("\n")
                out.append(_fit_row(ln, maxw))
            self.update(out)

        # ── 折叠/展开 ──
        def toggle(self):
            self._open = not self._open
            self._repaint()

        def on_click(self):
            self.toggle()


    # ──═
    #  命令面板（opencode command_list 式：ctrl+p 模糊搜命令/工具/引擎/会话）
    # ──═

    # 视图层显示净化：上游文本里的 emoji / 非白名单装饰符号只用于原判断，不上屏。
    _EMOJI_PATTERN = re.compile(
        "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]"
    )
    _GLYPH_MAP = {
        "❯": ">", "›": ">", "▸": "+", "▾": "-", "▴": "-",
        "┆": "│", "┊": "│", "⚙": "", "✓": "", "✗": "", "✕": "", "ℹ": "",
        "◆": "", "◈": "", "≡": "-", "…": "...", "•": "○",
        "▁": "█", "▂": "█", "▃": "█", "▄": "█", "▅": "█", "▆": "█", "▇": "█",
        "▉": "█", "▊": "█", "▋": "█", "▍": "█", "▎": "█", "▏": "█",
        "╭": "┌", "╮": "┐", "╰": "└", "╯": "┘",
        "╔": "┌", "╗": "┐", "╚": "└", "╝": "┘",
        "═": "─", "║": "│", "╟": "├", "╢": "┤",
    }

    def _clean_display(s) -> str:
        """清洗要显示到屏幕上的字符串：去 emoji、把异类框线/符号收敛到白名单。"""
        if s is None:
            return ""
        text = str(s)
        text = "".join(_GLYPH_MAP.get(ch, ch) for ch in text)
        return _EMOJI_PATTERN.sub("", text)

    def _is_wide(ch: str) -> bool:
        """东亚宽字符判定（按 wcwidth 显示宽度，与 Rich 排版保持一致）"""
        try:
            return cell_len(ch) == 2
        except Exception:
            return False

    def _w(s: str) -> int:
        """字符串显示宽度（wcwidth）"""
        return cell_len(str(s))

    def _clip_to_width(s: str, width: int) -> str:
        """按显示宽度截断字符串（wcwidth），不切半个宽字符。"""
        if width <= 0:
            return ""
        out, acc = "", 0
        for ch in str(s):
            cw = cell_len(ch)
            if cw == 0:
                continue
            if acc + cw > width:
                break
            out += ch
            acc += cw
        return out

    def _fit_row(t: Text, width: int) -> Text:
        """把 Rich Text 精确裁剪/补齐到 width 个显示列，保留分段颜色。"""
        t = t.copy()
        if width <= 0:
            return Text("")
        t.truncate(width, overflow="crop", pad=True)
        return t

    def _lr_row(left: Text, right: Text, width: int, min_gap: int = 1) -> Text:
        """左右两段对齐成一行：右段贴右缘，间距按显示宽度动态计算，绝不溢出。"""
        avail = max(0, width)
        lw, rw = left.cell_len, right.cell_len
        if lw + rw + min_gap > avail:
            # 先保左段：右段放进剩余宽度，仍不够再截左段
            right = right.copy()
            right.truncate(max(0, avail - lw - min_gap), overflow="crop")
            rw = right.cell_len
            if lw + rw + min_gap > avail:
                left = left.copy()
                left.truncate(max(0, avail - rw - min_gap), overflow="crop")
                lw = left.cell_len
        gap = max(0, avail - lw - rw)
        out = left.copy()
        out.append(" " * gap)
        out.append(right)
        return _fit_row(out, avail)

    class _StdoutBridge:
        """把 print() 出来的内容按行转进 TUI。

        CLI 侧的命令处理（/providers /chat /agent …）大量直接用 print，
        在 TUI 里 stdout 归 Textual 管，这些内容原本会被吞掉。
        """

        def __init__(self, sink):
            self._sink = sink
            self._buf = ""

        def write(self, s):
            try:
                self._buf += str(s)
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    if line.strip():
                        self._sink(line)
            except Exception:
                pass
            return len(s or "")

        def flush(self):
            try:
                if self._buf.strip():
                    self._sink(self._buf)
                self._buf = ""
            except Exception:
                pass

    def _clip(s: str, width: int) -> str:
        """按显示宽度截断（超长补 ASCII 省略号），宽度按 wcwidth 计算"""
        s = str(s)
        if width <= 0:
            return ""
        if _w(s) <= width:
            return s
        ell = "..." if width >= 4 else "." * width
        ew = _w(ell)
        out, acc = "", 0
        for ch in s:
            cw = cell_len(ch)
            if cw == 0:
                continue
            if acc + cw > width - ew:
                break
            out += ch
            acc += cw
        return out + ell

    def _pad_to(s: str, width: int) -> str:
        """按**显示宽度**右侧补空格（CJK 占 2 列）。

        str.format 的 :<18 按字符数补空格，对中文无效——
        一个中文就算 1 个字符，实际占 2 列，会把整行撑破。
        """
        s = _clip(s, width)
        return s + " " * max(0, width - _w(s))

    def _fuzzy_score(query: str, text: str) -> int:
        """子序列模糊匹配打分：>0 = 命中。前缀命中 > 包含 > 子序列。"""
        if not query:
            return 1
        q, t = query.lower(), text.lower()
        if t.startswith(q):
            return 1000 - len(t)
        idx = t.find(q)
        if idx >= 0:
            return 500 - idx - len(t) // 10
        ti = 0
        for ch in q:
            ti = t.find(ch, ti)
            if ti < 0:
                return 0
            ti += 1
        return 100 - len(t) // 10

    class CommandPalette(Vertical):
        """全功能模糊命令面板（opencode ctrl+p）——同屏覆盖层实现。

        不用 ModalScreen：screen dismiss 的 AwaitRemove 剪枝在本机会把消息泵永久堵死
        （实测 push→dismiss 后全 UI 假死）。改为常驻覆盖层 show/hide，零剪枝零竞态。
        行渲染用固定控件池 + update()。"""
        POOL_SIZE = 20

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._items = []
            self._filtered = []
            self._cursor = 0
            self._offset = 0          # 可视窗口起点（>20 条时跟随光标）
            self._open = False
            self._on_pick = None
            self._pool = []
            self._keys = {}

        def compose(self) -> ComposeResult:
            with Container(id="pal-box"):
                yield Static("命令面板", id="pal-title")
                yield Static("", id="pal-hint", markup=False)
                yield Input(placeholder="搜索命令 / 工具 / 引擎 / 会话...", id="pal-input")
                with VerticalScroll(id="pal-list"):
                    for i in range(self.POOL_SIZE):
                        yield Static("", classes="pal-item", markup=False, id=f"pal-row-{i}")
                yield Static("", id="pal-detail", markup=False)

        def on_mount(self):
            self._pool = [self.query_one(f"#pal-row-{i}") for i in range(self.POOL_SIZE)]
            self._render_list()

        def _detail_of(self, item):
            """条目第 5 位是可选的详情文本（模型面板用它显示高亮项的规格）"""
            return item[4] if len(item) > 4 else ""

        def _paint_detail(self):
            """底部详情行：左侧用法/说明，右侧位置计数（按可用宽度对齐，不换行）。"""
            text = ""
            if self._filtered and 0 <= self._cursor < len(self._filtered):
                item = self._filtered[self._cursor]
                text = self._detail_of(item) or ""
                if not text:
                    text = item[1] if len(item) > 1 else ""
            try:
                detail = self.query_one("#pal-detail", expect_type=Static)
                dw = max(12, detail.size.width or 60)
                total = len(self._filtered)
                pos = Text(f"{self._cursor + 1}/{total}" if total else "0/0",
                           style=_Theme.TEXT_MUTED)
                body = Text(_clip(_clean_display(text), max(4, dw - pos.cell_len - 2)),
                            style=_Theme.TEXT_MUTED)
                detail.update(_lr_row(body, pos, dw, min_gap=2))
            except Exception:
                pass

        # ── 开关 ──

        def _set_base_visible(self, visible: bool):
            """面板全遮时暂隐底层布局；关闭时精确还原各控件原先的显隐状态。

            保存原值而非硬编码 display=True，避免覆盖矮屏（<20 行）对顶栏的隐藏。
            """
            if visible:
                saved = getattr(self, "_saved_base_display", None)
                if saved is not None:
                    for wid, disp in saved.items():
                        try:
                            self.app.query_one(wid).display = disp
                        except Exception:
                            pass
                    self._saved_base_display = None
                return
            saved = {}
            for wid in ("#tui-header", "#app-container"):
                try:
                    w = self.app.query_one(wid)
                    saved[wid] = w.display
                    w.display = False
                except Exception:
                    pass
            self._saved_base_display = saved

        def open(self, items, on_pick, title=None, placeholder=None, select=None,
                 keys=None, hint=None):
            self._items = items
            self._filtered = list(items)
            self._cursor = 0
            self._offset = 0
            self._on_pick = on_pick
            self._keys = dict(keys or {})
            self._open = True
            self.display = True
            self._set_base_visible(False)
            # 打开时把光标预置到指定项（模型面板用它定位当前模型）
            if isinstance(select, int) and 0 <= select < len(self._filtered):
                self._cursor = select
                self._offset = 0
            self._paint_title(title, hint)
            self._render_list()
            try:
                inp = self.query_one("#pal-input")
                inp.value = ""
                inp.placeholder = placeholder or "搜索命令 / 工具 / 引擎 / 会话..."
                inp.focus()
            except Exception:
                pass
            # 首次 display=True 时布局尚未结算宽度，refresh 后按真实内容宽重绘一次
            self.call_after_refresh(self._render_list)
            self.call_after_refresh(self._repaint_header_rows)

        # 各面板的操作指引（统一格式，调用方只传标题，指引自动生成）
        _PAL_HINTS = {
            "palette": "↑↓ 选择  Enter 执行  Esc 关闭  输入关键字过滤",
        }

        def _paint_title(self, title=None, hint=None):
            """标题一行（聚焦反色条），操作指引一行，均按显示宽度裁剪防折行。"""
            self._pal_title_text = title or "命令面板"
            # 兼容旧调用方：标题里带 "│" 的，把后半段当操作指引拆出来
            if "│" in self._pal_title_text:
                head, _, tail = self._pal_title_text.partition("│")
                self._pal_title_text = head.strip()
                if hint is None and tail.strip():
                    hint = tail.strip()
            if hint is None:
                hint = self._PAL_HINTS.get("palette")
            self._pal_hint_text = hint or ""
            self._repaint_header_rows()

        def _repaint_header_rows(self):
            try:
                t = self.query_one("#pal-title", expect_type=Static)
                tw = max(8, t.size.width or 60)
                t.update(_clip(_clean_display(getattr(self, "_pal_title_text", "命令面板")), tw))
            except Exception:
                pass
            try:
                h = self.query_one("#pal-hint", expect_type=Static)
                hw = max(8, h.size.width or 60)
                h.update(_clip(_clean_display(getattr(self, "_pal_hint_text", "")), hw))
            except Exception:
                pass

        def _list_capacity(self) -> int:
            """当前屏幕高度下列表可容纳的最大行数（边框/标题/提示/输入/详情共占 9 行）。"""
            try:
                app_h = self.app.size.height or 24
            except Exception:
                app_h = 24
            return max(3, min(12, app_h - 12))

        def on_resize(self, event):
            if getattr(self, "_open", False):
                self.call_after_refresh(self._render_list)
                self.call_after_refresh(self._repaint_header_rows)


        def close(self, pick=None):
            if not self._open:
                return
            self._open = False
            self._keys = {}
            self.display = False
            self._set_base_visible(True)
            cb = self._on_pick
            self._on_pick = None
            try:
                self.app.query_one("#user-input").focus()
            except Exception:
                pass
            if cb is not None:
                try:
                    cb(pick)
                except Exception:
                    pass

        def is_open(self):
            return self._open

        # ── 按键（同屏层自己接：↑↓ 选择 / 回车执行 / Esc 关闭）──

        def on_key(self, event):
            if not self._open:
                return
            if event.key in self._keys:
                event.prevent_default(); event.stop()
                fn = self._keys[event.key]
                cur = self._filtered[self._cursor] if self._filtered else None
                self.close(None)
                try:
                    fn(cur)
                except Exception:
                    pass
                return
            if event.key == "up":
                event.prevent_default(); event.stop()
                self._move(-1)
            elif event.key == "down":
                event.prevent_default(); event.stop()
                self._move(1)
            elif event.key == "enter":
                event.prevent_default(); event.stop()
                self._select()
            elif event.key == "escape":
                event.prevent_default(); event.stop()
                self.close(None)

        def _move(self, delta):
            if self._filtered:
                self._cursor = (self._cursor + delta) % len(self._filtered)
                self._render_list()

        def _select(self):
            if not self._filtered:
                self.close(None)
                return
            self.close(self._filtered[min(self._cursor, len(self._filtered) - 1)])

        def _row_inner_width(self) -> int:
            """池行文本可用显示宽度：#pal-list 内容宽减去条目左右各 1 列内边距。"""
            try:
                lw = self.query_one("#pal-list").size.width
            except Exception:
                lw = 0
            return max(16, (lw or 66) - 2)

        def _render_list(self):
            """窗口化渲染：行槽位严格 1 行高、数量受屏幕预算约束，offset 跟随光标。

            行内容只做精确截断不做尾部补白，避免超出容器宽度折行；
            选中态背景由 .pal-sel 铺满整行，配左侧 ▌ 标记双编码。
            """
            inner_w = self._row_inner_width()
            cap = min(self.POOL_SIZE, self._list_capacity())
            items = self._filtered

            def _group_of(kind):
                table = {
                    "cmd": ("命令", "cmd"),
                    "tool": ("工具", "tool"),
                    "engine": ("引擎", "engine"),
                    "session": ("会话", "session"),
                    "model": ("模型", "model"),
                    "model_add": ("模型", "model"),
                    "rm": ("删除模型", "rm"),
                    "vim": ("Vim 键位", "vim"),
                    "sound": ("提示音", "sound"),
                    "mode": ("运行模式", "mode"),
                    "think": ("思考挡位", "think"),
                    "diff": ("Diff 显示", "diff"),
                }
                return table.get(kind, ("其它", kind))

            if not items:
                empty = Text("○ 无匹配项", style=_Theme.TEXT_MUTED)
                empty.truncate(inner_w, overflow="crop")
                self._pool[0].update(empty)
                self._pool[0].add_class("pal-dim")
                self._pool[0].remove_class("pal-sel", "pal-group")
                self._pool[0].display = True
                for w in self._pool[1:]:
                    w.display = False
                self._paint_detail()
                return

            # 全量摊平「分组行 + 条目行」，再按行容量开窗（分组标题不会挤丢条目）
            lines = []      # (类型, 负载, 原始条目索引或 None)
            prev_gid = None
            for idx, it in enumerate(items):
                gname, gid = _group_of(it[2])
                if gid != prev_gid:
                    lines.append(("group", gname, None))
                    prev_gid = gid
                lines.append(("item", it, idx))

            cursor_line = next((i for i, l in enumerate(lines) if l[2] == self._cursor), 0)
            lo = max(0, cursor_line - cap + 1)
            hi = min(cursor_line, max(0, len(lines) - cap))
            self._offset = max(lo, min(self._offset, hi))
            view = lines[self._offset:self._offset + cap]

            marks = {"cmd": ">", "tool": "●", "engine": "○", "session": "-"}
            for i, w in enumerate(self._pool):
                if i >= len(view):
                    w.display = False
                    continue
                ltype, payload, idx = view[i]
                if ltype == "group":
                    gt = Text(f"── {payload}", style=_Theme.TEXT_MUTED)
                    gt.truncate(inner_w, overflow="crop")
                    w.update(gt)
                    w.add_class("pal-group")
                    w.remove_class("pal-sel")
                    w.remove_class("pal-dim")
                    w.display = True
                    continue

                label, desc, kind = payload[:3]
                sel = (idx == self._cursor)
                label_w = min(22, max(10, inner_w // 3))
                desc_w = max(6, inner_w - label_w - 8)
                t = Text()
                t.append("▌ " if sel else "  ",
                         style=f"bold {_Theme.ACCENT}" if sel else _Theme.TEXT_MUTED)
                t.append(marks.get(kind, "-") + " ",
                         style=_Theme.ACCENT if sel else _Theme.TEXT_MUTED)
                t.append(_pad_to(_clean_display(label), label_w),
                         style=f"bold {_Theme.TEXT}" if sel else _Theme.TEXT)
                t.append("  ")
                t.append(_clip(_clean_display(desc), desc_w),
                         style=_Theme.FG_DARK if sel else _Theme.TEXT_MUTED)
                t.truncate(inner_w, overflow="crop")
                w.update(t)
                w.remove_class("pal-group")
                w.remove_class("pal-dim")
                if sel:
                    w.add_class("pal-sel")
                else:
                    w.remove_class("pal-sel")
                w.display = True

            self._paint_detail()

        @on(Input.Changed, "#pal-input")
        def _on_filter(self, event):
            if not self._open:
                return
            q = event.value.strip()
            scored = []
            for item in self._items:
                s = _fuzzy_score(q, item[0] + " " + item[1])
                if s > 0:
                    scored.append((s, item))
            scored.sort(key=lambda x: -x[0])
            self._filtered = [it for _, it in scored]
            self._cursor = 0
            self._offset = 0
            self._render_list()

        @on(Input.Submitted, "#pal-input")
        def _on_submit(self, event):
            if self._open:
                self._select()

    # ──═
    #  斜杠命令 / @文件 下拉菜单（iflow prompt 同款内联菜单）
    # ──═

    class SlashMenu(Widget):
        """输入框上方的候选菜单（自绘 render，避免 Static 内部 Content 转换）。

        布局：停靠在输入框上方（dock: top），单线直角边框 + 面板底色，
        自绘每行「名称 + 说明」，选中行整行背景高亮 + 左侧 ▌ 标记。
        底部一行操作提示（↑↓ 选择 / Tab 补全 / Enter 执行 / Esc 关闭）。
        """

        NAME_COL = 22          # 名称列宽（够放下最长的命令名 + 缩进）
        MAX_ROWS = 10          # 一次最多显示的条目数

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._items = []
            self._cursor = 0
            self._offset = 0
            self._open = False
            self._kind = "slash"
            self._query = ""

        def render(self):
            from rich.text import Text
            if not self._open or not self._items:
                return Text("")
            return self._build()

        # ── 开关 ──

        def is_open(self) -> bool:
            return self._open

        def kind(self) -> str:
            return self._kind

        def open(self, items, kind="slash", query=""):
            self._items = list(items)
            self._cursor = 0
            self._offset = 0
            self._open = True
            self._kind = kind
            self._query = query
            self._resize()
            self.add_class("visible")
            self.refresh(layout=True)
            self.call_after_refresh(self.refresh)
            self._notify_footer()

        def _notify_footer(self):
            fn = getattr(self.app, "_update_footer", None)
            if callable(fn):
                fn()

        def close(self):
            if not self._open:
                return
            self._open = False
            self._items = []
            self.styles.height = 0
            self.remove_class("visible")
            self.refresh(layout=True)
            self._notify_footer()

        # ── 选择 ──

        def move(self, delta: int):
            if not self._items:
                return
            self._cursor = (self._cursor + delta) % len(self._items)
            self.refresh()

        def current(self):
            if not self._items:
                return None
            return self._items[self._cursor]

        # ── 渲染 ──

        def _visible_rows(self) -> int:
            """可视条目数：按终端高度算，至少 3 条，最多 MAX_ROWS。"""
            try:
                h = self.app.size.height
            except Exception:
                h = 45
            # 菜单自身占：2（上下边框）+ 1（提示行），其余给条目
            return max(3, min(self.MAX_ROWS, h - 26))

        def _resize(self):
            rows = self._visible_rows()
            # 高度 = 实际条目行 + 上下边框 + 底部提示行
            self.styles.height = min(rows, len(self._items)) + 3

        def _menu_title(self) -> str:
            return "文件" if self._kind == "at" else "命令"

        def _build(self):
            rows = self._visible_rows()
            # 让光标始终留在可视窗口内
            if self._cursor < self._offset:
                self._offset = self._cursor
            elif self._cursor >= self._offset + rows:
                self._offset = self._cursor - rows + 1
            self._offset = max(0, min(self._offset, max(0, len(self._items) - 1)))

            try:
                total_w = max(20, self.size.width or self.app.size.width)
            except Exception:
                total_w = 78
            inner = max(16, total_w - 2)        # 减去左右 │ 边框
            actual = min(rows, len(self._items))
            name_col = min(18, max(10, inner // 3))
            desc_col = max(8, inner - name_col - 7)

            lines = []
            # ── 顶边框（单线直角；横线数精确计算，不留无样式补白）──
            label = f" {self._menu_title()} "
            dash_n = max(0, inner - 1 - _w(label))
            top = Text("┌─", style=_Theme.BORDER_FOCUS)
            top.append(label, style=f"bold {_Theme.ACCENT}")
            top.append("─" * dash_n, style=_Theme.BORDER_FOCUS)
            top.append("┐", style=_Theme.BORDER_FOCUS)
            lines.append(top)

            for i in range(actual):
                idx = self._offset + i
                name, desc = self._items[idx]
                sel = (idx == self._cursor)
                fill_bg = _Theme.SEL_BG if sel else _Theme.PANEL
                name_s = f"{_Theme.TEXT} on {fill_bg}" + (" bold" if sel else "")
                desc_s = f"{_Theme.FG_DARK if sel else _Theme.TEXT_MUTED} on {fill_bg}"
                edge_style = f"{_Theme.BORDER_FOCUS} on {fill_bg}"

                desc_txt = _clip(_clean_display(desc), desc_col)
                used = 2 + name_col + 2 + _w(desc_txt)
                pad = max(0, inner - used)
                row = Text("│", style=edge_style)
                row.append("▌ " if sel else "  ",
                           style=(f"bold {_Theme.ACCENT} on {fill_bg}" if sel else f"on {fill_bg}"))
                row.append(_pad_to(_clean_display(name), name_col), style=name_s)
                row.append("  ", style=f"on {fill_bg}")
                row.append(desc_txt, style=desc_s)
                row.append(" " * pad, style=f"on {fill_bg}")
                row.append("│", style=edge_style)
                lines.append(row)

            # ── 底边框（行数与 _resize 严格一致：actual + 2 边框 + 1 提示行）──
            bottom = Text("└" + "─" * inner + "┘", style=_Theme.BORDER_FOCUS)
            lines.append(_fit_row(bottom, total_w))

            # ── 底部操作提示 + 右侧位置计数（左右按显示宽度对齐）──
            total = len(self._items) or 1
            cur = min(self._cursor + 1, total)
            if self._kind == "at":
                hint = "↑↓ 选择  Tab/Enter 插入  Esc 关闭"
            else:
                hint = "↑↓ 选择  Tab 补全  Enter 执行  Esc 关闭"
            more = self._offset + actual < len(self._items)
            counter = f"{cur}/{total}"
            if more and inner > 46:
                counter = f"还有 {len(self._items) - self._offset - actual} 条  " + counter
            left = Text(" " + hint, style=_Theme.TEXT_MUTED)
            right = Text(counter + " ", style=_Theme.TEXT_MUTED)
            lines.append(_lr_row(left, right, total_w))
            return Text("\n").join(lines)


    # ──═
    #  自定义 TextArea：回车发送，Shift+回车换行
    # ──═

    class SendTextArea(TextArea):
        """回车发送消息，Shift+回车换行的输入框"""
        async def _on_key(self, event):
            # ── 内联菜单优先吃键（iflow：↑↓ 选择 / 回车确认 / Esc 关闭）──
            try:
                if self.app._slash_menu_handle_key(event):
                    return
            except Exception:
                pass

            # 模式环（iflow：shift+tab / alt+m）——TextArea 会吞 Tab，必须在这里拦
            if event.key in ("shift+tab", "backtab", "alt+m"):
                event.prevent_default()
                event.stop()
                try:
                    self.app.action_cycle_mode()
                except Exception:
                    pass
                return

            # Ctrl+T 切思考挡位
            if event.key == "ctrl+t":
                event.prevent_default()
                event.stop()
                try:
                    self.app.action_cycle_thinking()
                except Exception:
                    pass
                return

            if event.key in ("enter", "\r", "\n"):
                # prevent_default 阻止父类 TextArea._on_key 执行
                event.prevent_default()
                try:
                    self.app.action_send_message()
                except Exception:
                    pass
                return
            # 斜杠命令补全（opencode prompt.autocomplete.complete = tab）
            if event.key == "tab" and self.text.strip().startswith("/") and "\n" not in self.text:
                event.prevent_default()
                try:
                    self.app.action_complete_slash()
                except Exception:
                    pass
                return
            # 空输入上/下 = 历史翻找（opencode history_previous/next）
            if event.key in ("up", "down") and not self.text.strip():
                event.prevent_default()
                try:
                    self.app.action_history_step(event.key == "up")
                except Exception:
                    pass
                return
            # 其他键正常处理


    # ──═
    #  Vim 风格模态输入框（NORMAL / INSERT）
    # ──═

    class VimSendTextArea(SendTextArea):
        """
        带 Vim 模态编辑的输入框。

        模式：
          INSERT  —— 默认，正常打字；Esc 进入 NORMAL
          NORMAL  —— h/j/k/l 移动，i/a/o 进入插入，dd 删行，x 删字，
                    w/b 跳词，0/$ 行首行尾，gg/G 文首文尾，u 撤销 …

        坐标：VimInputState 用字符偏移 offset，这里负责与 TextArea 的
        (row, col) 光标互相转换。所有 vim 逻辑都在 vim_keys.py（纯函数，
        可单测）；本类只做「按键映射 + 把结果写回 TextArea」。
        """
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.vim_enabled = True
            self.vim = VimInputState(mode="INSERT")

        # ── offset <-> (row, col) ──
        def _cur_off(self) -> int:
            r, c = self.cursor_location
            text = self.text
            lines = text.split("\n")
            return sum(len(l) + 1 for l in lines[:r]) + c

        def _set_off(self, off: int):
            text = self.text
            off = max(0, min(off, len(text)))
            r = text.count("\n", 0, off)
            line_start = text.rfind("\n", 0, off)
            c = off - (line_start + 1)
            self.cursor_location = (r, c)

        # ── key 名字 -> vim token ──
        @staticmethod
        def _vim_token(key: str):
            m = {
                "escape": "escape", "h": "h", "l": "l", "j": "j", "k": "k",
                "w": "w", "b": "b", "e": "e", "0": "0", "$": "$", "^": "^",
                "g": "g", "G": "G", "d": "d", "x": "x", "u": "u",
                "i": "i", "a": "a", "o": "o", "O": "O", "I": "I", "A": "A",
                "left": "left", "right": "right", "up": "up", "down": "down",
                "shift+i": "I", "shift+a": "A", "shift+o": "O",
                "shift+g": "G", "shift+6": "^", "shift+4": "$",
            }
            return m.get(key)

        def _notify_mode(self):
            app = self.app
            if hasattr(app, "_update_vim_mode_display"):
                try:
                    app._update_vim_mode_display()
                except Exception:
                    pass

        def _apply(self, res):
            try:
                if res.text != self.text:
                    self.text = res.text
                self._set_off(res.offset)
                self.vim.mode = res.mode
                self.vim.pending = res.pending
                if res.action == "undo":
                    try:
                        self.undo()
                    except Exception:
                        pass
                self._notify_mode()
            except Exception:
                # 任何意外都不应让输入框崩；退回默认行为
                pass

        async def _on_key(self, event):
            # 斜杠/@ 菜单优先（必须在 vim 逻辑之前：Esc 会被 vim 模式先吃掉）
            try:
                if self.app._slash_menu_handle_key(event):
                    return
            except Exception:
                pass
            # ctrl+x chord 等待态：下一键直接执行 chord（输入框聚焦路径）
            if getattr(self.app, "_leader_pending", False):
                event.prevent_default()
                event.stop()
                try:
                    self.app._leader_execute(event.key)
                except Exception:
                    pass
                return
            # ctrl+x = leader 前缀（必须截获：TextArea 默认把 ctrl+x 当剪切吞掉）
            if event.key == "ctrl+x":
                event.prevent_default()
                event.stop()
                try:
                    self.app.action_leader()
                except Exception:
                    pass
                return
            # ctrl+d/u = 半页滚动（TextArea 同样会吞，强制截获；所有模式生效）
            if event.key in ("ctrl+d", "ctrl+u"):
                event.prevent_default()
                event.stop()
                try:
                    if event.key == "ctrl+d":
                        self.app.action_chat_half_down()
                    else:
                        self.app.action_chat_half_up()
                except Exception:
                    pass
                return
            # 回车：INSERT（或 vim 关闭）发送；NORMAL 下移一行
            if event.key in ("enter", "\r", "\n"):
                if self.vim_enabled and self.vim.mode == "NORMAL":
                    event.prevent_default()
                    res = self.vim.feed(self.text, self._cur_off(), "j")
                    self._apply(res)
                else:
                    event.prevent_default()
                    try:
                        self.app.action_send_message()
                    except Exception:
                        pass
                return

            # shift+enter：INSERT/非 vim 只插一个换行（吞掉 App 级 newline 绑定防双换行）；
            # vim NORMAL 模式继续往下当 'o'（下方换行开新行）
            if event.key == "shift+enter" and not (self.vim_enabled and self.vim.mode == "NORMAL"):
                event.prevent_default()
                event.stop()
                try:
                    self.insert("\n")
                except Exception:
                    pass
                return

            if not self.vim_enabled:
                return  # 退化为普通 TextArea

            if self.vim.mode == "INSERT":
                if event.key == "escape":
                    event.prevent_default()
                    res = self.vim.feed(self.text, self._cur_off(), "escape")
                    self._apply(res)
                # 其余键交给 TextArea 默认处理（打字）
                return

            # ── NORMAL 模式 ──
            if event.key == "shift+enter":
                token = "o"
            else:
                token = self._vim_token(event.key)
            if token is None:
                # ctrl+/shift+ 组合键放回去，让 App 级绑定处理（聚焦切换等）
                if event.key.startswith("ctrl+") or event.key.startswith("shift+"):
                    return
                # 普通单键未映射：吞掉，避免 TextArea 在 NORMAL 下误编辑
                event.prevent_default()
                return
            event.prevent_default()
            res = self.vim.feed(self.text, self._cur_off(), token)
            self._apply(res)

    # ──═
    #  TUI 主应用
    # ──═

    class LixTUI(App):
        """Lix TUI（opencode 高仿版）：左 session 侧栏 + role 标记消息流 + 底部 composer"""
        CSS = _TUI_CSS
        TITLE = " Lix CLI"
        SUB_TITLE = "智能编程助手"

        BINDINGS = [
            Binding("ctrl+c", "quit", "退出", show=True),
            Binding("ctrl+l", "clear", "清屏", show=True),
            Binding("ctrl+n", "new_chat", "新对话", show=True),
            Binding("ctrl+enter", "send_message", "发送", show=False),
            Binding("shift+enter", "newline", "换行", show=False),
            Binding("f1", "toggle_sidebar", "侧栏", show=True),
            Binding("ctrl+p", "command_palette", "面板", show=True),
            Binding("ctrl+o", "toggle_plan", "PLAN", show=True),
            # iflow 同款模式环：智能 → YOLO → 计划
            Binding("shift+tab", "cycle_mode", "模式", show=True),
            Binding("backtab", "cycle_mode", "模式", show=False),
            Binding("alt+m", "cycle_mode", "模式", show=True),
            # 思考：有挡位换挡，无挡位开关，未勾选则忽略
            Binding("ctrl+t", "cycle_thinking", "思考", show=False),
            Binding("f2", "cycle_model", "换模型", show=True),
            Binding("f3", "history_search", "历史", show=True),
            Binding("f4", "toggle_tool_fold", "折叠", show=True),
            Binding("1", "tab_engine", "引擎", show=False),
            Binding("2", "tab_files", "文件", show=False),
            Binding("3", "tab_sessions", "会话", show=False),
            Binding("4", "tab_status", "状态", show=False),
            Binding("escape", "cancel", "取消", show=False),
            # ── Vim 风格导航（输入框未聚焦时生效）──
            Binding("j", "chat_down", "↓聊天", show=False),
            Binding("k", "chat_up", "↑聊天", show=False),
            Binding("i", "focus_insert", "插入", show=False),
            Binding("ctrl+f", "chat_page_down", "翻页↓", show=True),
            Binding("ctrl+b", "chat_page_up", "翻页↑", show=True),
            Binding("ctrl+d", "chat_half_down", "半页↓", show=True),
            Binding("ctrl+u", "chat_half_up", "半页↑", show=True),
            Binding("ctrl+space", "toggle_focus", "聚焦切换", show=True),
            Binding("ctrl+x", "leader", "前缀", show=True),
        ]

        sidebar_visible = var(True)
        is_generating = var(False)
        plan_mode = var(False)

        def watch_is_generating(self):
            self._update_footer()

        def watch_plan_mode(self):
            self._update_header()
        _sidebar_tab: str = "sessions"  # opencode 默认显示会话列表

        def __init__(self, cli):
            super().__init__()
            self.cli = cli
            self.bridge = _TUIBridge(cli)
            self._thinking_widget = None
            self._typing_widget = None
            self._think_widget = None   # 可折叠思考块（流式追加，每轮重建）
            self._stream_widget = None  # 正文流式气泡
            self._stream_buf = ""
            # 等待指示条状态：引用计数必须留，FC 工具执行会再入下一轮请求
            self._stage_widget = None
            self._stage_depth = 0
            self._stage_text = "思考中"
            self._stage_t0 = 0.0
            self._stage_frame = 0
            self._input_history = []   # 历史输入（f3/上翻）
            self._hist_idx = None
            self._tool_folded = True   # 工具调用折叠开关（f4）
            self._cancel_event = None  # Esc 取消事件（轮间生效）
            self._leader_pending = False   # ctrl+x 前缀 chord 等待态
            self._footer_left = "就绪"
            self._home_active = True
            self._saved_win_console_mode = None   # 防卷屏改过的控制台模式，退出时要还原
            self._win_decawm_set = False          # 是否已下发 ?7l（与上面各自独立还原）

        def compose(self) -> ComposeResult:
            # ── 顶部标题栏（品牌 + 工作区 + 模型/模式状态标签）──
            yield Static("", id="tui-header", markup=False)
            with Horizontal(id="app-container"):
                # ── 左侧栏（默认隐藏，F1 呼出；固定标题件 + 正文容器，标题反色纯 CSS 驱动）──
                with Vertical(id="sidebar"):
                    yield Static("导航面板", id="sidebar-title", markup=False)
                    with VerticalScroll(id="sidebar-content"):
                        for sid, label in (
                            ("panel-sessions", "会话"),
                            ("panel-files", "文件"),
                            ("panel-engine", "引擎与工具"),
                            ("panel-status", "状态"),
                        ):
                            with Vertical(id=sid, classes="panel-section") as sec:
                                sec.can_focus = True
                                yield Static(label, classes="panel-heading", markup=False)
                                yield Vertical(classes="panel-body")
                # ── 主列：主体区 / 加载行 / 输入区 / 快捷键栏 + 状态行 ──
                with Vertical(id="main"):
                    yield Static("", id="home-hero", markup=False)
                    yield VerticalScroll(id="chat-scroll")
                    yield Static("", id="stage-line", markup=False)
                    with Vertical(id="input-area"):
                        yield Rule(id="input-rule-top")
                        with Horizontal(id="input-line"):
                            yield Static("> ", id="input-prompt", markup=False)
                            yield VimSendTextArea(
                                placeholder="输入消息，/ 命令，@ 引用文件",
                                id="user-input",
                                soft_wrap=True,
                                tab_behavior="indent",
                            )
                            yield Static("", id="input-hint", markup=False)
                        yield SlashMenu(id="slash-menu")
                    with Vertical(id="status-bar"):
                        yield Static("", id="status-line-1", markup=False)
                        yield Static("", id="status-line-2", markup=False)
            # 命令面板：同屏覆盖层（display=False 常驻，零剪枝开关）
            yield CommandPalette(id="pal-overlay")

        def _disable_win_eol_wrap(self):
            """关掉 Windows 控制台的行尾自动换行，根治底行溢出导致的整屏上滚。

            只在真实 Windows 控制台里动手：无 TTY、非 win32、Headless 驱动一律跳过。
            设置 LIX_NO_ANTI_WRAP=1 可整体禁用本机制（万一某终端上出现截断，用它自救）。
            """
            if sys.platform != "win32":
                return
            if (os.environ.get("LIX_NO_ANTI_WRAP") or "").strip() in ("1", "true", "yes"):
                return
            driver = getattr(self, "_driver", None)
            if driver is not None and "Headless" in type(driver).__name__:
                return
            out = getattr(sys, "__stdout__", None)
            try:
                if out is None or not out.isatty():
                    return
                import ctypes
                import msvcrt
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p,
                                                    ctypes.POINTER(ctypes.c_uint32)]
                kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                h_out = msvcrt.get_osfhandle(out.fileno())
                mode = ctypes.c_uint32(0)
                if kernel32.GetConsoleMode(ctypes.c_void_p(h_out), ctypes.byref(mode)):
                    self._saved_win_console_mode = int(mode.value)
                    kernel32.SetConsoleMode(ctypes.c_void_p(h_out),
                                            ctypes.c_uint32(
                                                _compute_anti_wrap_console_mode(mode.value)))
                # 再补一刀 DECAWM：现代终端认这个序列，关掉后连 VT 层也不自动换行
                if driver is not None and hasattr(driver, "write"):
                    driver.write("\x1b[?7l")
                    if hasattr(driver, "flush"):
                        driver.flush()
                    # 单独记一笔：GetConsoleMode 可能失败，但序列已经下发了，
                    # 退出时必须补一个 ?7h，否则终端留在不换行状态
                    self._win_decawm_set = True
            except Exception:
                pass

        def _restore_win_eol_wrap(self):
            """退出时把控制台模式与 DECAWM 还原，别把用户的终端搞成不换行。

            DECAWM 与 Win32 模式位是两条独立路径：前者只要下发过就必须收尾，
            不能因为 GetConsoleMode 失败就跳过。
            """
            saved = getattr(self, "_saved_win_console_mode", None)
            decawm = getattr(self, "_win_decawm_set", False)
            self._saved_win_console_mode = None
            self._win_decawm_set = False
            if sys.platform != "win32":
                return
            if saved is None and not decawm:
                return
            try:
                driver = getattr(self, "_driver", None)
                if (decawm and driver is not None
                        and "Headless" not in type(driver).__name__
                        and hasattr(driver, "write")):
                    try:
                        driver.write("\x1b[?7h")
                        if hasattr(driver, "flush"):
                            driver.flush()
                    except Exception:
                        pass
                if saved is not None:
                    out = getattr(sys, "__stdout__", None)
                    if out is not None and out.isatty():
                        import ctypes
                        import msvcrt
                        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                        h_out = msvcrt.get_osfhandle(out.fileno())
                        kernel32.SetConsoleMode(ctypes.c_void_p(h_out), ctypes.c_uint32(saved))
            except Exception:
                pass

        def on_unmount(self):
            self._restore_win_eol_wrap()

        def on_mount(self):
            self._disable_win_eol_wrap()
            # 持久输出桥：cli 任意线程的输出统一进 TUI（替代 stdout，防花屏）
            self.cli.tui_output_callback = self._tui_push
            # 等待阶段桥：cli 每轮请求、每次工具执行前后调它（见 _tui_stage）
            self.cli.tui_stage_callback = self._tui_stage
            self.set_interval(0.1, self._tick_stage)
            self._init_vim_mode()
            # 面板/Home 固定单件（此后只 update() 刷新，杜绝 remove_children/mount 竞态堵泵）
            for pid in ("panel-sessions", "panel-files", "panel-engine", "panel-status"):
                try:
                    self.query_one(f"#{pid}").mount(Static("", markup=False))
                except Exception:
                    pass
            self._auto_size_input()
            self._enter_home()
            self._update_header()
            self._update_footer()
            self.query_one("#user-input").focus()
            # 首次运行：让用户花 3 秒定下 Diff 显示方式
            self.call_after_refresh(self._maybe_diff_setup)
            self.call_after_refresh(self._refresh_chrome)

        def _init_vim_mode(self):
            try:
                ta = self.query_one("#user-input")
            except Exception:
                return
            cfg = getattr(self.cli, "config", None)
            enabled = True
            if isinstance(cfg, dict) and "vim_mode" in cfg:
                enabled = bool(cfg["vim_mode"])
            ta.vim_enabled = enabled
            self._update_vim_mode_display()

        # ── 欢迎界面 ──

        # ── Home 屏（opencode 式：黑底像素 logo + 键帽提示 + 橙 Tip）──

        # 自有字标：ANSI Shadow 体 LIX（6 行 × 21 列）。
        # 只借用 iflow 的"块状字标 + 单色"语言，字本身是本项目的名字。
        # LIX 字标：6 行 × 20 显示列，比原始 Unicode 方块堆更精细、间距更紧。
        # 笔画统一 2 列宽；X 用逐行平移的连通斜线（不是离散方块），
        # 保证交叉处不断裂；字母之间留 1 空列，避免 L/I 的横画连成一片。
        _LOGO_LINES = [
            "██     ██████ ██   █",
            "██       ██    ██  █",
            "██       ██     ████",
            "██       ██      ███",
            "██       ██    ██  █",
            "██████ ██████ ██   █",
        ]

        @classmethod
        def _logo_rows(cls):
            return list(cls._LOGO_LINES)

        @staticmethod
        def _logo_grad(index: int, total: int) -> str:
            """字标着色：统一 Tokyo Night 主色，不做花哨渐变（保留方法签名兼容调用）"""
            return _Theme.LOGO


        # iflow 第三个提示行是轮转的（实测到 3 种文案），保持同样机制
        _HOME_TIPS = [
            "使用 ! 直接执行 shell 命令",
            "使用 /tools 查看可用工具",
            "使用 @ 引用文件内容",
            "使用 /help 查看全部命令",
        ]

        @staticmethod
        def _fill(container, renderable):
            """把内容写进面板正文容器（.panel-body）的唯一 Static 子件：有则 update，无则 mount。
            永不 remove_children —— 未等待的移除会把消息泵堵死；也不触碰同级标题件。"""
            target = container
            try:
                for child in container.children:
                    if "panel-body" in child.classes:
                        target = child
                        break
            except Exception:
                pass
            try:
                kids = list(target.children)
            except Exception:
                kids = []
            if kids:
                try:
                    kids[0].update(renderable)
                    return
                except Exception:
                    pass
            try:
                target.mount(Static(renderable, markup=False))
            except Exception:
                pass

        def _enter_home(self):
            """进入 Home 空状态：移除 chat-mode 由 CSS 切换主体显隐，收起侧栏并刷新 chrome。"""
            self._home_active = True
            try:
                self.query_one("#main").remove_class("chat-mode")
            except Exception:
                pass
            try:
                sb = self.query_one("#sidebar")
                sb.remove_class("visible")
                self.sidebar_visible = False
            except Exception:
                pass
            self._render_home()
            self._update_footer()
            self.call_after_refresh(self._refresh_chrome)

        # ── Home hero 排版（单线直角信息卡 + 单色字标，按预算组装）──

        def _box_width(self, avail_w: int = 0) -> int:
            """信息卡外宽（含左右边框）：随主列宽度分档，两侧留出呼吸边距。"""
            w = avail_w or self.size.width or 80
            if w < 36:
                return max(20, w - 2)
            if w < 60:
                return w - 6
            if w < 100:
                return min(64, w - 8)
            return 72

        def _card_row(self, inner: int, segments, indent: int) -> Text:
            """构造一条 │ 内容 │：先按 inner-indent 截内容再补白，右边框严格闭合不折行。"""
            content = Text()
            for txt, st in segments:
                content.append(_clean_display(txt), style=st)
            limit = max(0, inner - indent)
            content.truncate(limit, overflow="crop")
            row = Text("│", style=_Theme.BORDER)
            row.append(" " * indent)
            row.append(content)
            row.append(" " * max(0, limit - content.cell_len))
            row.append("│", style=_Theme.BORDER)
            return row

        def _card_frame(self, inner: int, title: str = "") -> tuple[Text, Text]:
            """单线直角顶框（可嵌标题）与底框，总宽严格 inner + 2。"""
            if title:
                label = f" {title} "
                dashes = max(0, inner - 1 - _w(label))
                top = Text("┌─", style=_Theme.BORDER)
                top.append(label, style=f"bold {_Theme.ACCENT}")
                top.append("─" * dashes, style=_Theme.BORDER)
                top.append("┐", style=_Theme.BORDER)
            else:
                top = Text("┌" + "─" * inner + "┐", style=_Theme.BORDER)
            bottom = Text("└" + "─" * inner + "┘", style=_Theme.BORDER)
            return top, bottom

        def _model_display_name(self) -> str:
            engine = self.bridge.current_engine()
            eobj = getattr(self.cli, "current_engine", None)
            try:
                return str((eobj.current_model_name() if eobj else "") or engine)
            except Exception:
                return str(engine)

        def _short_cwd(self, limit: int = 56) -> str:
            """工作目录缩写：家目录折成 ~，超长保留尾部层级。"""
            try:
                cwd = str(self.bridge.cwd() or "~")
            except Exception:
                cwd = "~"
            try:
                home = os.path.expanduser("~")
                if home and home != "/" and cwd.startswith(home):
                    cwd = "~" + cwd[len(home):]
            except Exception:
                pass
            if _w(cwd) > limit and limit >= 12:
                tail = _clip_to_width(cwd[::-1], limit - 2)[::-1]
                idx = tail.find("/")
                if idx > 0:
                    tail = tail[idx + 1:]
                cwd = "..." + tail
            return _clip(cwd, limit)

        def _render_home(self):
            """Home 空状态：信息卡为视觉轴，按 hero 实测高度做预算并垂直居中。

            信息卡始终完整保留；高度富余追加单色字标、副标题、社区行与宽留白，
            高度不足依次降级为紧凑品牌行、隐藏装饰间距，绝不挤压输入区与底栏。
            """
            try:
                hero = self.query_one("#home-hero", expect_type=Static)
            except Exception:
                return
            hero_w = hero.size.width or self.size.width or 80
            hero_h = hero.size.height
            term_w = max(24, hero_w)
            avail = hero_h if hero_h and hero_h > 0 else max(6, (self.size.height or 24) - 7)

            W = self._box_width(term_w)
            inner = W - 2
            card_pad = max(0, (term_w - W) // 2)
            narrow = term_w < 60
            label_w = min(8, max(6, inner // 4))

            def kv(label, segs):
                return [(_pad_to(label, label_w), _Theme.LABEL), *segs]

            top_b, bot_b = self._card_frame(inner, "概览")
            card_core_rows = [
                self._card_row(inner, kv("模型", [
                    (self._model_display_name(), f"bold {_Theme.TEXT}"),
                ]), 2),
                self._card_row(inner, kv("目录", [
                    (self._short_cwd(max(12, inner - label_w - 6)), _Theme.FG_DARK),
                ]), 2),
                self._card_row(inner, kv("入口", [
                    ("/", f"bold {_Theme.CMD}"), (" 命令  ", _Theme.TEXT_DIM),
                    ("@", f"bold {_Theme.CMD}"), (" 文件  ", _Theme.TEXT_DIM),
                    ("!", f"bold {_Theme.CMD}"), (" Shell", _Theme.TEXT_DIM),
                ]), 2),
                self._card_row(inner, kv("提示", [
                    (self._home_tip(), _Theme.TEXT_DIM),
                ]), 2),
            ]
            card_extra_rows = [
                self._card_row(inner, kv("社区", [
                    ("gitee.com/shuiyu1123/lix-cli", _Theme.LINK),
                ]), 2),
            ]

            def axis_line(text_obj: Text, centered: bool = False) -> Text:
                pad = card_pad + (max(0, (W - text_obj.cell_len) // 2) if centered else 0)
                line = Text(" " * pad)
                line.append(text_obj)
                line.truncate(term_w, overflow="crop")
                return line

            logo_block = [
                axis_line(Text(r, style=f"bold {_Theme.LOGO}"), centered=True)
                for r in self._logo_rows()
            ] + [axis_line(Text.assemble(
                ("Lix CLI ", f"bold {_Theme.TEXT}"),
                (f"v{VERSION}", _Theme.STATUS),
                ("   智能编程助手", _Theme.TEXT_MUTED),
            ), centered=True)]
            compact_brand = [axis_line(Text.assemble(
                ("◉ ", f"bold {_Theme.ACCENT}"),
                ("Lix CLI", f"bold {_Theme.TEXT}"),
                (f" v{VERSION}", _Theme.TEXT_MUTED),
                *(([("   智能编程助手", _Theme.TEXT_MUTED)]) if not narrow else []),
            ))]

            card_core = [self._indent_line(l, card_pad) for l in ([top_b] + card_core_rows + [bot_b])]
            card_full = [self._indent_line(l, card_pad)
                         for l in ([top_b] + card_core_rows + card_extra_rows + [bot_b])]
            greet = axis_line(Text("Hi，今天想做点什么？", style=f"bold {_Theme.WELCOME_ACCENT}"))
            help_line = axis_line(Text("输入 /help 查看命令与快捷键", style=_Theme.TEXT_MUTED))

            gap = 2 if avail >= 30 else 1

            def join_blocks(*blocks):
                lines = []
                for b in blocks:
                    if not b:
                        continue
                    if lines:
                        lines.extend([Text("")] * gap)
                    lines.extend(b)
                return lines

            rich_card = card_full if (avail >= 26 and inner >= 42) else card_core
            candidates = [
                join_blocks(logo_block, rich_card, [greet, help_line]),
                join_blocks(logo_block, card_core, [greet, help_line]),
                join_blocks(compact_brand, card_full if avail >= 16 and inner >= 42 else card_core,
                            [greet, help_line]),
                join_blocks(compact_brand, card_core, [greet]),
                join_blocks(card_core, [greet]),
                card_core,
            ]
            lines = next((c for c in candidates if len(c) <= avail), card_core)
            top_pad = max(0, (avail - len(lines)) // 2)
            hero.update(Text("\n").join([Text("")] * top_pad + lines))

        @staticmethod
        def _indent_line(line: Text, pad: int) -> Text:
            out = Text(" " * pad)
            out.append(line)
            return out

        def _home_tip(self) -> str:
            """iflow 第三行提示会轮转（实测三种文案），这里同样轮转。

            刚改完配置时用一次性覆盖文案，保证首页立刻看到结果。"""
            override = getattr(self, "_home_tip_override", None)
            if override:
                self._home_tip_override = None
                return override
            tips = self._HOME_TIPS
            return tips[getattr(self, "_home_tip_idx", 0) % len(tips)]

        def _cycle_home_tip(self):
            if not getattr(self, "_home_active", False):
                return
            self._home_tip_idx = getattr(self, "_home_tip_idx", 0) + 1
            try:
                self._render_home()
            except Exception:
                pass

        def _refresh_home_box(self):
            self._render_home()

        def _center_composer(self):
            """iflow 布局下输入区不居中（左贴边、跟随内容顶对齐），保留空实现兼容调用点。"""
            try:
                self.query_one("#input-line").styles.margin = (0, 0, 0, 0)
            except Exception:
                pass

        def _refresh_chrome(self):
            """布局结算后按真实控件宽度刷新顶栏、底栏、Home 与已打开的面板。"""
            self._update_header()
            self._update_footer()
            if getattr(self, "_home_active", False):
                self._render_home()
            try:
                pal = self.query_one(CommandPalette)
                if pal.is_open():
                    pal._render_list()
                    pal._repaint_header_rows()
            except Exception:
                pass

        def on_resize(self, event):
            try:
                w = event.size.width
                h = event.size.height
            except Exception:
                try:
                    w, h = self.size.width, self.size.height
                except Exception:
                    return
            # 窄屏（<80 列）自动收起次要侧栏，保证单列主区不挤压错位
            try:
                if w and w < 80:
                    sb = self.query_one("#sidebar")
                    if sb.has_class("visible"):
                        sb.remove_class("visible")
                        self.sidebar_visible = False
                        try:
                            foc = self.focused
                            if foc is not None and (foc is sb or foc in sb.walk_children()):
                                self.query_one("#user-input").focus()
                        except Exception:
                            pass
            except Exception:
                pass
            # 高度不足（<20 行）隐藏顶部栏；命令面板打开时不改动它的显隐
            try:
                pal_open = self.query_one(CommandPalette).is_open()
                if not pal_open:
                    self.query_one("#tui-header").display = not (h and h < 20)
            except Exception:
                pass
            self.call_after_refresh(self._refresh_chrome)

        def _exit_home(self):
            """首条消息后切入会话屏：加 chat-mode 由 CSS 切换主体显隐，输入区沉底。"""
            if not getattr(self, "_home_active", False):
                return
            self._home_active = False
            try:
                self.query_one("#main").add_class("chat-mode")
            except Exception:
                pass
            self._update_sidebar()

        def _update_composer_status(self):
            """兼容旧调用：iflow 无盒内状态行，统一走底部状态栏"""
            self._update_footer()

        def _render_welcome_animated(self):
            """清屏后的欢迎信息：复用静态简洁欢迎（不做多余装饰动画）"""
            self._render_welcome()

        def _render_welcome(self):
            """静态欢迎信息：单线信息行 + 白名单符号，宽度按显示列计算"""
            scroll = self.query_one("#chat-scroll")
            w = max(24, min(68, (self.size.width or 80) - 4))
            top = Text("┌─ ", style=_Theme.BORDER)
            top.append("Lix CLI", style=f"bold {_Theme.ACCENT}")
            top.append(f" v{VERSION} ", style=_Theme.TEXT_MUTED)
            top.append("─" * max(0, w - top.cell_len - 1), style=_Theme.BORDER)
            top.append("┐", style=_Theme.BORDER)
            rows = [
                ("功能  ", "代码编辑  代码搜索  Git 集成  多引擎"),
                ("帮助  ", "/help 查看命令   /model 切换引擎"),
                ("状态  ", f"当前引擎: {self.bridge.current_engine()}   工具: {len(self.bridge.tools())} 个"),
                ("输入  ", "Enter 发送   Shift+Enter 换行"),
            ]
            scroll.mount(Static("", classes="msg-dim", markup=False))
            all_rows = [top] + [
                self._welcome_row(inner=w - 2, k=k, v=v) for k, v in rows
            ] + [Text("└" + "─" * (w - 2) + "┘", style=_Theme.BORDER)]
            for b in all_rows:
                out = Text("  ")
                out.append(b)
                out.truncate(max(20, (self.size.width or 80) - 2), overflow="crop")
                scroll.mount(Static(out, classes="msg-system", markup=False))

        @staticmethod
        def _welcome_row(inner: int, k: str, v: str) -> Text:
            body = Text(" ")
            body.append(_pad_to(k, 8), style=_Theme.LABEL)
            body.append(v, style=_Theme.TEXT_DIM)
            body.truncate(inner, overflow="crop")
            body.append(" " * max(0, inner - body.cell_len))
            row = Text("│", style=_Theme.BORDER)
            row.append(body)
            row.append("│", style=_Theme.BORDER)
            return row

        # ── 侧栏更新 ──

        def _panel_inner_width(self, panel_id: str) -> int:
            """侧栏分节正文可用显示宽度（扣除分节左边框与内边距）。"""
            try:
                w = self.query_one(f"#{panel_id}").size.width
            except Exception:
                w = 0
            return max(14, w or 24)

        def _update_sidebar(self):
            """按当前标签页更新侧栏内容（激活行背景高亮 + ▌ 标记）"""
            self._update_file_tree()
            self._update_session_list()

            ew = self._panel_inner_width("panel-engine")
            t = Text()
            current = self.bridge.current_engine()
            lines = []
            for name in self.bridge.engines():
                active = (name == current)
                line = Text()
                if active:
                    line.append("▌ ", style=f"bold {_Theme.ACCENT} on {_Theme.SEL_BG}")
                    line.append(_pad_to(_clean_display(name), max(4, ew - 2)),
                                style=f"bold {_Theme.TEXT} on {_Theme.SEL_BG}")
                    line = _fit_row(line, ew)
                    line.stylize(f"on {_Theme.SEL_BG}", 0, line.cell_len)
                else:
                    line.append("  - ", style=_Theme.TEXT_MUTED)
                    line.append(_clean_display(name), style=_Theme.FG_DARK)
                    line.truncate(ew, overflow="crop")
                lines.append(line)
            if not lines:
                lines.append(Text("  ○ 无可用引擎", style=_Theme.TEXT_MUTED))
            t = Text("\n").join(lines)
            t.append("\n\n工具\n", style=_Theme.LABEL)
            for tool in self.bridge.tools()[:10]:
                t.append("  - ", style=_Theme.TEXT_MUTED)
                t.append(f"{_clip(_clean_display(tool.get('name', '?')), ew - 5)}\n",
                         style=_Theme.FG_DARK)
            self._fill(self.query_one("#panel-engine"), t)

            # ── 状态面板 ──
            sw = self._panel_inner_width("panel-status")
            s = Text()
            rows = [
                ("对话", f"{len(self.bridge.history())} 条"),
                ("工具", f"{len(self.bridge.tools())} 个"),
                ("引擎", f"{len(self.bridge.engines())} 个"),
                ("模式", "PLAN" if self.bridge.plan_mode() else "普通"),
            ]
            for i, (k, v) in enumerate(rows):
                st = _Theme.PURPLE if (k == "模式" and v == "PLAN") else _Theme.TEXT
                row = _lr_row(Text(k, style=_Theme.TEXT_MUTED), Text(v, style=st), sw, min_gap=2)
                s.append(row)
                if i < len(rows) - 1:
                    s.append("\n")
            self._fill(self.query_one("#panel-status"), s)

            self._sync_tab_highlight()

        # ── 文件树 ──

        @staticmethod
        def _build_file_tree(root, max_depth=2, max_items=40):
            """生成 (name, is_dir) 列表，用于侧栏文件树展示。"""
            items = []
            try:
                entries = sorted(os.listdir(root))
            except OSError:
                return items
            dirs = [e for e in entries if os.path.isdir(os.path.join(root, e))]
            files = [e for e in entries if os.path.isfile(os.path.join(root, e))]
            skip = {'.git', '__pycache__', '.tui_snapshots', '.pytest_cache',
                    'node_modules', '.workbuddy', 'chat_history', 'memory',
                    '.idea', '.vscode', '.venv', 'venv'}
            shown = 0
            for name in dirs + files:
                if name in skip or name.startswith('.'):
                    continue
                if shown >= max_items:
                    items.append(("…", False))
                    break
                is_dir = os.path.isdir(os.path.join(root, name))
                items.append((name, is_dir))
                shown += 1
            return items

        def _update_file_tree(self):
            t = Text()
            fw = self._panel_inner_width("panel-files")
            root = self.bridge.cwd()
            t.append(_clip(_clean_display(os.path.basename(root) or root), fw) + "\n",
                     style=f"bold {_Theme.ACCENT}")
            for name, is_dir in self._build_file_tree(root, max_items=14):
                label = "..." if name == "…" else (f"{name}/" if is_dir else name)
                t.append(_clip(_clean_display(label), fw) + "\n",
                         style=_Theme.TEXT if is_dir else _Theme.FG_DARK)
            self._fill(self.query_one("#panel-files"), t)

        # ── 会话列表 ──

        @staticmethod
        def _format_rel_time(ts: str) -> str:
            if not ts:
                return ""
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                diff = (datetime.now() - dt).total_seconds()
                if diff < 60:
                    return "刚刚"
                if diff < 3600:
                    return f"{int(diff // 60)}分钟前"
                if diff < 86400:
                    return f"{int(diff // 3600)}小时前"
                return f"{int(diff // 86400)}天前"
            except Exception:
                return ""

        def _update_session_list(self):
            t = Text()
            sessions = self.bridge.sessions()[:8]
            sw = self._panel_inner_width("panel-sessions")
            if not sessions:
                t.append("○ 暂无历史会话", style=_Theme.TEXT_MUTED)
                self._fill(self.query_one("#panel-sessions"), t)
                return
            for i, s in enumerate(sessions, 1):
                title = _clean_display(s.title or s.id)
                rel = self._format_rel_time(s.updated_at)
                left = Text(f"{i}. {_clean_display(title)}", style=_Theme.FG_DARK)
                right = Text(rel, style=_Theme.TEXT_MUTED)
                row = _lr_row(left, right, sw, min_gap=1)
                t.append(row)
                if i < len(sessions):
                    t.append("\n")
            self._fill(self.query_one("#panel-sessions"), t)

        # ── 标签页切换 ──

        def _sync_tab_highlight(self):
            """同步标签高亮状态"""
            tab_map = {"sessions": "tab-sessions", "files": "tab-files",
                       "engine": "tab-engine", "status": "tab-status"}
            for tid in tab_map.values():
                try:
                    w = self.query_one(f"#{tid}")
                    if tid == tab_map.get(self._sidebar_tab, ""):
                        w.add_class("sidebar-tab-active")
                    else:
                        w.remove_class("sidebar-tab-active")
                except Exception:
                    pass

        def _switch_sidebar_tab(self, tab: str):
            """侧栏为分节盒常显（opencode 式），tab 记忆仅用于快捷键高亮"""
            self._sidebar_tab = tab
            self._update_sidebar()

        def action_tab_engine(self):
            if self._guard_chat():
                return
            self._switch_sidebar_tab("engine")

        def action_tab_files(self):
            if self._guard_chat():
                return
            self._switch_sidebar_tab("files")

        def action_tab_sessions(self):
            if self._guard_chat():
                return
            self._switch_sidebar_tab("sessions")

        def action_tab_status(self):
            if self._guard_chat():
                return
            self._switch_sidebar_tab("status")

        def _mode_badge(self) -> Text:
            """顶部模式状态标签：反色实心徽章（文字说明模式，不靠颜色单独表意）"""
            mode = self._mode_name()
            if mode == self.MODE_PLAN:
                return Text(" PLAN ", style=f"bold {_Theme.BG} on {_Theme.PURPLE}")
            if mode == self.MODE_YOLO:
                return Text(" YOLO ", style=f"bold {_Theme.BG} on {_Theme.YELLOW}")
            return Text(" 智能 ", style=f"bold {_Theme.BG} on {_Theme.BLUE}")

        def _update_header(self):
            """顶栏：左侧品牌 + 版本 + 工作区；右侧模型名 + 模式状态标签。窄屏依次省略次要项。"""
            try:
                hdr = self.query_one("#tui-header", expect_type=Static)
            except Exception:
                return
            w = max(12, (hdr.size.width or 0) or (self.size.width - 2) or 78)
            model = self._model_display_name()
            badge = self._mode_badge()

            left = Text.assemble(
                ("◉ ", f"bold {_Theme.ACCENT}"),
                ("Lix CLI", f"bold {_Theme.TEXT}"),
                (f" v{VERSION}", _Theme.TEXT_MUTED),
            )
            right_full = Text(_clip(model, 24), style=f"bold {_Theme.ACCENT}")
            right_full.append("   ")
            right_full.append_text(badge)
            right = right_full if left.cell_len + right_full.cell_len + 4 <= w else badge

            if w >= 56:
                try:
                    ws = os.path.basename(self.bridge.cwd()) or self.bridge.cwd()
                except Exception:
                    ws = ""
                if ws:
                    left.append("  " + _clip(_clean_display(ws), 20), style=_Theme.TEXT_MUTED)

            hdr.update(_lr_row(left, right, w, min_gap=2))

        def _update_status(self, text: str):
            self._footer_left = text
            self._update_footer()

        def _keybar_pairs(self) -> list:
            """当前上下文真正可用的快捷键（键名, 说明），按优先级排序。"""
            if self._leader_pending:
                return []
            try:
                if self.query_one("#slash-menu").is_open():
                    return [("↑↓", "选择"), ("Tab", "补全"), ("Enter", "执行"), ("Esc", "关闭")]
            except Exception:
                pass
            busy = bool(self.is_generating or self._stage_depth > 0)
            if busy:
                return [("Esc", "取消"), ("Ctrl+C", "退出")]
            return [
                ("Enter", "发送"), ("Tab", "补全"), ("Ctrl+P", "命令"),
                ("Shift+Tab", "模式"), ("F1", "侧栏"), ("Ctrl+C", "退出"),
                ("Ctrl+L", "清屏"),
            ]

        def _update_footer(self):
            """底部两行：L1 上下文快捷键栏（键名蓝、说明灰），L2 状态行（模型/上下文/思考/目录）。"""
            try:
                l1 = self.query_one("#status-line-1", expect_type=Static)
                l2 = self.query_one("#status-line-2", expect_type=Static)
            except Exception:
                return

            w1 = max(12, (l1.size.width or 0) or (self.size.width - 2) or 78)
            pairs = self._keybar_pairs()
            t1 = Text()
            for k, desc in pairs:
                sep_w = 2 if t1.cell_len > 0 else 0
                item_w = sep_w + _w(k) + 1 + _w(desc)
                if t1.cell_len + item_w > w1:
                    continue
                if sep_w:
                    t1.append(" " * sep_w)
                t1.append(k, style=f"bold {_Theme.CMD}")
                t1.append(" " + desc, style=_Theme.TEXT_DIM)

            # 右侧补充：leader 前缀提示 / 忙碌阶段文字（不显示过时的“就绪”残影）
            side_note = ""
            busy_now = bool(self.is_generating or self._stage_depth > 0)
            if self._leader_pending and self._footer_left:
                side_note = self._footer_left
            elif busy_now:
                if self._stage_depth > 0 and self._stage_text:
                    side_note = self._stage_text
                elif self._footer_left and self._footer_left.strip() not in ("", "就绪"):
                    side_note = self._footer_left.strip()
            if side_note:
                note_t = Text(_clip(_clean_display(side_note), max(0, w1 - t1.cell_len - 2)),
                              style=_Theme.TEXT_MUTED)
                l1.update(_lr_row(t1, note_t, w1, min_gap=2))
            else:
                l1.update(_fit_row(t1, w1))

            # ── L2 状态行 ──
            w2 = max(12, (l2.size.width or 0) or (self.size.width - 2) or 78)
            left = Text(self._model_display_name(), style=f"bold {_Theme.STATUS}")
            ctx = self._context_left_text()
            if ctx:
                left.append("   " + ctx.strip(), style=_Theme.TEXT_DIM)
            think = self._thinking_footer_text()
            if think and w2 >= 52:
                left.append("   " + think.strip(), style=_Theme.ACCENT2)
            right = Text(self._short_cwd(28), style=_Theme.TEXT_MUTED) if w2 >= 64 else Text("")
            l2.update(_lr_row(left, right, w2, min_gap=2))


        def _context_left_text(self):
            """iflow 实测文案：` 上下文剩余 N%`（N = 100 - 已用比例）"""
            e = getattr(self.cli, 'current_engine', None)
            if not e:
                return ""
            used = getattr(e, 'last_prompt_tokens', None)
            win = None
            if hasattr(e, 'context_window'):
                try:
                    win = e.context_window()
                except Exception:
                    win = None
            if used is None or not win:
                return " 上下文剩余 100%"
            ratio = min(1.0, max(0.0, used / win))
            left = int(round((1.0 - ratio) * 100))
            return f" 上下文剩余 {left}%"

        def _token_str(self):
            """token 用量进度（token 感知压缩联动，引擎支持时显示）"""
            e = getattr(self.cli, 'current_engine', None)
            if not e:
                return ""
            used = getattr(e, 'last_prompt_tokens', None)
            win = None
            if hasattr(e, 'context_window'):
                try:
                    win = e.context_window()
                except Exception:
                    win = None
            if used and win:
                ratio = min(1.0, used / win)
                filled = int(ratio * 10)
                bar_s = "▓" * filled + "░" * (10 - filled)
                return f" | {used}/{win} {bar_s}"
            if used:
                return f" | {used} tok"
            return ""

        # ── 消息追加（用户块 / AI Markdown / 工具收据行）──

        def _scroll_chat_end(self):
            """挂载/更新后立即滚底，并在布局测高完成后补滚一次，确保最新一行可见。"""
            try:
                scroll = self.query_one("#chat-scroll")
            except Exception:
                return

            def _to_end():
                try:
                    scroll.scroll_end(animate=False)
                except Exception:
                    pass

            _to_end()
            self.call_after_refresh(_to_end)

        def _append(self, widget):
            scroll = self.query_one("#chat-scroll")
            scroll.mount(widget)
            self._scroll_chat_end()

        def _add(self, text, cls="msg-dim"):
            widget = MessageBubble(text, classes=cls, markup=False)
            self._append(widget)

        def _add_markup(self, markup: str, cls="msg-ai") -> bool:
            """把 Rich 标记字符串渲染成带样式的行（先清理 emoji/装饰符号）；失败返回 False"""
            try:
                t = Text.from_markup(_clean_display(markup))
            except Exception:
                return False
            try:
                self._append(MessageBubble(t, classes=cls))
                return True
            except Exception:
                return False

        def _add_renderable(self, renderable, cls="msg-ai") -> bool:
            """直接塞一个 rich 可渲染对象（Panel / Table / Group）"""
            try:
                self._append(MessageBubble(renderable, classes=cls))
                return True
            except Exception:
                return False

        def _chat_text_width(self) -> int:
            """消息区一行可用显示宽度（扣除滚动区与消息自身的左右内边距）"""
            try:
                cw = self.query_one("#chat-scroll").size.width
            except Exception:
                cw = self.size.width
            return max(24, (cw or 80) - 8)

        def _user_msg(self, text):
            """用户消息块：左侧蓝竖条 + 底色块承载正文（角色信息同时由 meta 行给出）"""
            self._exit_home()
            clean = _clean_display(text)
            self._append(Static(Text(clean, style=_Theme.TEXT),
                               classes="msg-user-box", markup=False))
            try:
                from datetime import datetime
                stamp = f"You  {datetime.now():%H:%M}"
            except Exception:
                stamp = "You"
            self._append(Static(stamp, classes="msg-user-meta", markup=False))

        def _ai_msg(self, text):
            """AI 回复：markdown 正文 + 直角单线代码框（颜色统一引用 _Theme token）"""
            self._exit_home()
            try:
                parts = re.split(r'```(\w*)\n(.*?)```', str(text), flags=re.DOTALL)
                for i, part in enumerate(parts):
                    if not part.strip():
                        continue
                    if i % 3 == 0:
                        md = _ThemeMarkdown(part, code_theme=_SYN_THEME, hyperlinks=False)
                        self._append(MessageBubble(md, classes="md-body"))
                    elif i % 3 == 2:
                        lang = parts[i - 1] if i > 1 else ""
                        syntax = _CodeSyntax(part, lang or "text", theme=_SYN_THEME,
                                        background_color=_Theme.CODE_BG,
                                        line_numbers=True, word_wrap=True)
                        panel = Panel(syntax, title=Text(lang or "code", style=_Theme.ACCENT),
                                      title_align="left", border_style=_Theme.BORDER,
                                      box=SQUARE, padding=(0, 1))
                        self._append(MessageBubble(panel, classes="code-block", markup=False))
            except Exception:
                self._add(f"● {str(text)}", "msg-ai")

        def _render_with_code(self, text):
            parts = re.split(r'```(\w*)\n(.*?)```', text, flags=re.DOTALL)
            i = 0
            while i < len(parts):
                if i % 3 == 0:
                    if parts[i].strip():
                        for line in parts[i].strip().split('\n'):
                            if line.strip():
                                self._add(_clip(_clean_display(line), self._chat_text_width()),
                                          "msg-ai")
                elif i % 3 == 2:
                    code = parts[i]
                    lang = parts[i-1] if i > 1 else ""
                    try:
                        syntax = _CodeSyntax(code, lang or "python", theme=_SYN_THEME,
                                        background_color=_Theme.CODE_BG,
                                        line_numbers=True, word_wrap=True)
                        panel = Panel(syntax, title=Text(lang or "code", style=_Theme.ACCENT),
                                      title_align="left", border_style=_Theme.BORDER,
                                      box=SQUARE, padding=(0, 1))
                        widget = MessageBubble(panel, classes="code-block", markup=False)
                        self._append(widget)
                    except Exception:
                        for line in code.split('\n'):
                            self._add(f"  {line}", "msg-dim")
                i += 1

        def _tool_ok(self, name, args):
            self._tool_row(name, args, ok=True)

        def _tool_err(self, name, args):
            self._tool_row(name, args, ok=False)

        def _tool_row(self, name, args, ok):
            """工具单行收据：状态符号（● / x 双编码）+ 工具名 + 参数目标摘要，单行不折行。"""
            t = Text()
            if ok:
                t.append("● ", style=_Theme.SUCCESS)
            else:
                t.append("x ", style=f"bold {_Theme.ERROR}")
            t.append(_clean_display(name), style=f"bold {_Theme.TEXT}" if not ok else _Theme.TEXT)
            summary = " ".join(_clean_display(str(args or "")).split())
            maxw = self._chat_text_width()
            if summary:
                used = t.cell_len
                room = max(8, min(60, maxw - used - 4))
                t.append("  " + _clip(summary, room), style=_Theme.TEXT_MUTED)
            t.truncate(maxw, overflow="crop")
            cls = "tool-row" if ok else "msg-tool-err"
            self._add(t, cls)
            if not self._tool_folded:
                for ln in str(args or "").split('\n')[:6]:
                    if ln.strip():
                        self._add(_clip(_clean_display(ln.strip()), maxw - 4), "tool-detail")

        # ── 等待指示条（防「误判卡死」）──
        #
        # 为什么不复用消息流里的 ThinkingSpinner：那个挂在 #chat-scroll 内，
        # 新消息 _add 会追加到它后面把它顶上去，必须频繁摘挂重建（计时归零、
        # 且有 AwaitRemove 堵泵风险）。改成固定一行后，全程只 update 文本，
        # 不参与挂载生命周期，计时连续、零竞态。

        STAGE_FRAMES = tuple(_SPINNER_FRAMES)

        def _stage_speed_text(self):
            """正在流式接收时追加「≈128 tok/s」；拿不到速度就返回空串。

            数字带 ≈ 表示按字符估算（流式里拿不到真 token 数）；
            端点自己吐了 usage 才会显示真值（无 ≈）。
            """
            try:
                eng = getattr(self.cli, "current_engine", None)
                snap = eng.speed_snapshot() if eng is not None else None
            except Exception:
                return ""
            if not snap or not snap.get("generating"):
                return ""
            tps = snap.get("tps_now") or 0
            if tps < 1:
                return ""
            mark = "" if snap.get("exact") else "~"
            return f"   {mark}{tps:.0f} tok/s"

        def _stage_paint(self):
            """重绘加载指示行（唯一动画信号，带 spinner、阶段名与累计秒数）。"""
            if self._stage_depth <= 0:
                return
            w = self._stage_widget
            if w is None:
                try:
                    w = self._stage_widget = self.query_one("#stage-line", Static)
                except Exception:
                    return
            spin = self.STAGE_FRAMES[self._stage_frame % len(self.STAGE_FRAMES)]
            self._stage_frame += 1
            el = int(time.monotonic() - self._stage_t0)
            try:
                t = Text()
                t.append(f"{spin} ", style=f"bold {_Theme.ACCENT}")
                t.append(_clean_display(self._stage_text), style=_Theme.FG_DARK)
                t.append(f"  {el}s", style=_Theme.TEXT_MUTED)
                t.append(self._stage_speed_text(), style=_Theme.TEXT_MUTED)
                t.truncate(max(20, self.size.width - 4), overflow="crop")
                w.update(t)
            except Exception:
                pass

        def _tick_stage(self):
            """定时器（0.1s）：无活跃阶段时直接返回，空闲零开销。"""
            if self._stage_depth > 0:
                self._stage_paint()

        def _tui_stage(self, text):
            """cli 线程回调：设置等待阶段。

            text 非空 → 该层开始工作（计数 +1、切阶段文字、显示指示条）；
            text=None → 该层结束（计数 -1，归零才隐藏）。

            必须用引用计数：FC 工具执行会经 process_conversation 再入下一轮请求，
            嵌套时内层先退。用单个布尔量的话，内层先结束时会把外层的指示条
            提前关掉——正好又变成「干等、屏幕不动」。
            """
            def _apply():
                w = self._stage_widget
                if w is None:
                    try:
                        w = self._stage_widget = self.query_one("#stage-line", Static)
                    except Exception:
                        return
                if text is None:
                    self._stage_depth = max(0, self._stage_depth - 1)
                    if self._stage_depth == 0:
                        w.remove_class("active")
                        # 文本一并清空：只靠 CSS 隐藏的话，万一某个主题改了
                        # display 规则，旧速度数字会以残影留在底行
                        try:
                            w.update("")
                        except Exception:
                            pass
                    else:
                        self._stage_text = "思考中"
                        self._stage_paint()
                    self._update_footer()
                    return

                if text == "等待模型响应":
                    # 每轮请求的边界（FC 工具执行完会再来一轮）：
                    # 思考块与正文气泡各自另起，别把两轮内容糊进同一个块。
                    self._think_widget = None
                    self._stream_widget = None
                    self._stream_buf = ""

                if self._stage_depth == 0:
                    self._stage_t0 = time.monotonic()
                    self._stage_frame = 0
                self._stage_depth += 1
                self._stage_text = text
                w.add_class("active")
                self._stage_paint()
                self._update_footer()

            try:
                self.call_from_thread(_apply)
            except RuntimeError:
                # 已在 UI 线程
                try:
                    self.call_after_refresh(_apply)
                except Exception:
                    pass
            except Exception:
                pass

        def _show_thinking(self):
            """显示动画思考指示器"""
            self._remove_thinking()
            spinner = ThinkingSpinner(classes="thinking-indicator")
            scroll = self.query_one("#chat-scroll")
            scroll.mount(spinner)
            self._scroll_chat_end()
            self._thinking_widget = spinner

        def _remove_thinking(self):
            """移除思考指示器（等待式卸载，防 AwaitRemove 悬挂堵泵）"""
            w = self._thinking_widget
            self._thinking_widget = None
            if w is not None:
                self._safe_unmount(w, "rm-thinking")

        def _show_typing_indicator(self):
            """显示打字指示器"""
            self._remove_typing_indicator()
            indicator = TypingIndicator(classes="thinking-indicator")
            scroll = self.query_one("#chat-scroll")
            scroll.mount(indicator)
            self._scroll_chat_end()
            self._typing_widget = indicator

        def _remove_typing_indicator(self):
            """移除打字指示器（等待式卸载）"""
            w = self._typing_widget
            self._typing_widget = None
            if w is not None:
                self._safe_unmount(w, "rm-typing")

        def _safe_unmount(self, w, group):
            """等待式卸载：裸 remove() 返回未等待的 AwaitRemove 会堵死消息泵"""
            try:
                w.stop()
            except Exception:
                pass

            async def _job():
                try:
                    await w.remove()
                except Exception:
                    pass

            try:
                self.run_worker(_job(), group=group, exclusive=False)
            except Exception:
                pass

        def _thinking(self):
            """兼容旧接口"""
            self._show_thinking()

        def _system(self, text):
            t = Text("│ ", style=_Theme.BORDER)
            t.append(_clean_display(text), style=_Theme.TEXT_DIM)
            self._add(t, "msg-system")

        def _ok(self, text):
            t = Text("● ", style=_Theme.SUCCESS)
            t.append(_clean_display(text), style=_Theme.TEXT_DIM)
            self._add(t, "msg-system")

        def _error(self, text):
            # 错误态：x 符号 + 红色文字双信号，保留历史不刷屏
            t = Text("x ", style=f"bold {_Theme.ERROR}")
            t.append(_clean_display(text), style=_Theme.ERROR)
            self._add(t, "msg-error")

        # ── 多行输入处理 ──

        def action_newline(self):
            """Shift+Enter 在输入框插入换行"""
            text_area = self.query_one("#user-input")
            if text_area.has_focus:
                text_area.insert("\n")

        def action_send_message(self):
            """回车发送消息（菜单打开时 = 选中候选；添加模型向导中 = 提交当前项）"""
            # 添加模型向导优先：这一轮的输入是参数，不是对话
            if getattr(self, "_wiz", None):
                ta = self._user_input()
                text = ta.text
                ta.clear()
                try:
                    self._wiz_submit(text)
                except Exception as e:
                    self._error(f"向导异常: {e}")
                    self._wiz = None
                return

            menu = self._slash_menu()
            if menu is not None and menu.is_open():
                self.action_slash_accept()
                return
            if getattr(self, "_just_accepted", False):
                # 刚由菜单补全，这一次 Enter 不再当作发送
                return
            if self.is_generating:
                self._system("生成中…（Esc 取消当前任务后再发）")
                return
            text_area = self.query_one("#user-input")
            text = text_area.text.strip()
            if not text:
                return

            # 清空输入框 + 记录历史（f3 回溯 / 上下键翻找）
            text_area.clear()
            if not self._input_history or self._input_history[-1] != text:
                self._input_history.append(text)
                if len(self._input_history) > 200:
                    self._input_history = self._input_history[-200:]
            self._hist_idx = None

            if text.startswith('!'):
                # iflow 同款：!命令 直接跑 shell
                self._exit_home()
                self._run_shell(text[1:].strip())
                return

            if text.startswith('/'):
                # 命令输出都写在对话区：首页态下对话区是隐藏的，先切出去，
                # 否则用户敲完 /help、/model 之类看不到任何反馈。
                self._exit_home()
                self._handle_command(text)
                return

            self._user_msg(text)
            self._show_thinking()
            self.is_generating = True
            self._update_status(" 思考中...")
            self.run_worker(self._generate(text), exclusive=True)

        # ── 输入框高度自适应 ──

        def _auto_size_input(self):
            """输入框行高按内容 1..5 行自适应（上限与 CSS max-height 一致）。

            只改 #user-input 自身高度，不给 #input-area 设 overflow:hidden，
            因此输入框上方 dock 的斜杠候选菜单不会被裁切。
            """
            try:
                ta = self.query_one("#user-input")
            except Exception:
                return
            lines = max(1, min(5, ta.text.count("\n") + 1))
            ta.styles.height = lines
            self._update_footer()

        @on(TextArea.Changed, "#user-input")
        def on_textarea_changed(self, event):
            """输入框内容变化：调高度 + 斜杠命令补全提示"""
            self._auto_size_input()
            self._update_slash_suggest(event.text_area.text)

        # ── 斜杠命令补全（opencode prompt.autocomplete 式）──

        def _slash_matches(self, text: str):
            """输入以 / 开头时返回匹配命令名列表（模糊，最多 8 个）"""
            q = text.strip().lstrip('/')
            if not text.startswith('/') or ' ' in text.strip():
                return []
            out = []
            for name in self._command_table():
                s = _fuzzy_score(q, name)
                if s > 0:
                    out.append((s, name))
            out.sort(key=lambda x: -x[0])
            return [n for _, n in out[:8]]

        def _update_slash_suggest(self, text: str):
            """输入以 / 或 @ 开头时打开内联候选菜单（iflow 同款）"""
            # 添加模型向导期间不弹补全菜单（输入的是参数）
            if getattr(self, "_wiz", None):
                try:
                    self.query_one("#slash-menu", expect_type=SlashMenu).close()
                except Exception:
                    pass
                return
            try:
                menu = self.query_one("#slash-menu", expect_type=SlashMenu)
            except Exception:
                return

            # ── 斜杠命令：只在首行、且尚未输入参数时触发（打空格即关闭，同 iflow）──
            if text.startswith('/') and ' ' not in text and '\n' not in text:
                items = self._slash_items(text.lstrip('/'))
                if items:
                    menu.open(items, kind="slash", query=text.lstrip('/'))
                    return
                menu.close()
                return

            # ── @文件：取光标前最后一个 @ 开头的片段 ──
            frag = self._at_fragment(text)
            if frag is not None:
                items = self._file_items(frag)
                if items:
                    menu.open(items, kind="at", query=frag)
                    return
            menu.close()

        def _at_fragment(self, text: str):
            """返回正在补全的 @片段（不含 @）；不在补全状态返回 None"""
            if '@' not in text:
                return None
            head = text.rsplit('@', 1)[1]
            if ' ' in head or '\n' in head:
                return None
            return head

        def _slash_items(self, query: str):
            """斜杠命令候选：(名称, 说明)，按模糊分排序

            说明取「用途说明 + 用法」两段拼起来——
            只给用途的话用户不知道参数怎么写。
            """
            scored = []
            for name in self._command_table():
                doc = self._cmd_docs.get(name, "") or "命令"
                usage = self._cmd_usage.get(name, "")
                if usage:
                    doc = f"{doc}   {usage}"
                s = _fuzzy_score(query, name)
                if s > 0:
                    scored.append((s, (name, doc)))
            scored.sort(key=lambda x: -x[0])
            return [it for _, it in scored[:40]]

        def _file_items(self, frag: str):
            """@文件候选：(文件名, 相对路径)"""
            try:
                import os as _os
                root = self.bridge.cwd() or _os.getcwd()
            except Exception:
                return []
            skip = {'.git', 'node_modules', '__pycache__', '.venv', 'venv',
                    'dist', 'build', '.tui_snapshots'}
            out = []
            f = (frag or "").replace('\\', '/').lower()
            try:
                for dirpath, dirnames, filenames in _os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith('.')]
                    depth = dirpath[len(root):].count(_os.sep)
                    if depth >= 3:
                        dirnames[:] = []
                    for fn in filenames:
                        rel = _os.path.relpath(_os.path.join(dirpath, fn), root).replace('\\', '/')
                        if f and f not in rel.lower():
                            continue
                        out.append((fn, rel))
                        if len(out) >= 60:
                            break
                    if len(out) >= 60:
                        break
            except Exception:
                return []
            out.sort(key=lambda x: (len(x[1]), x[1]))
            return out[:40]

        def action_complete_slash(self):
            """Tab：接受菜单当前选中项（无菜单时退回旧的前缀补全）"""
            menu = self._slash_menu()
            if menu is not None and menu.is_open():
                self.action_slash_accept()
                return
            ta = self._user_input()
            text = ta.text
            matches = self._slash_matches(text)
            if not matches:
                return
            if len(matches) == 1:
                ta.text = f"/{matches[0]} "
            else:
                prefix = os.path.commonprefix(matches)
                if prefix and len(prefix) > len(text.strip().lstrip('/')):
                    ta.text = f"/{prefix}"

        # ── 内联菜单交互（iflow：↑↓ 选择，回车/Tab 确认，Esc 关闭）──

        def _slash_menu(self):
            try:
                return self.query_one("#slash-menu", expect_type=SlashMenu)
            except Exception:
                return None

        def _slash_menu_handle_key(self, event) -> bool:
            """菜单打开时优先吃键（↑↓ 选择 / 回车&Tab 确认 / Esc 关闭）。

            必须放在所有输入框按键逻辑最前面：VimSendTextArea 会整体覆盖
            SendTextArea 的按键处理，Esc 在那里会被 vim 模式先吃掉。
            """
            menu = self._slash_menu()
            if menu is None or not menu.is_open():
                return False
            key = event.key
            try:
                if key in ("up", "down"):
                    event.prevent_default()
                    event.stop()
                    self.action_slash_move(-1 if key == "up" else 1)
                    return True
                if key in ("enter", "\r", "\n"):
                    # 回车 = 选中并立刻执行（否则"敲完命令没反应"）
                    event.prevent_default()
                    event.stop()
                    self.action_slash_accept(execute=True)
                    return True
                if key == "tab":
                    # Tab = 只补全，不执行
                    event.prevent_default()
                    event.stop()
                    self.action_slash_accept(execute=False)
                    return True
                if key == "escape":
                    event.prevent_default()
                    event.stop()
                    self.action_slash_close()
                    return True
            except Exception:
                return False
            return False

        def action_slash_move(self, delta: int):
            menu = self._slash_menu()
            if menu is not None and menu.is_open():
                menu.move(delta)

        def action_slash_close(self):
            menu = self._slash_menu()
            if menu is not None and menu.is_open():
                menu.close()

        def action_slash_accept(self, execute=False):
            """接受当前候选。

            命令 → 覆写为 /name；execute=True（回车）时顺手执行，
            execute=False（Tab）只补全留给你继续填参数。
            文件 → 把 @片段替换为完整路径，永远不自动发送。
            """
            menu = self._slash_menu()
            if menu is None or not menu.is_open():
                return False
            item = menu.current()
            if item is None:
                menu.close()
                return False
            name, extra = item
            ta = self._user_input()
            # 同一次 Enter 可能还会触发一次发送：短暂上闸，避免刚补全就被发出去
            self._just_accepted = True
            try:
                self.set_timer(0.3, lambda: setattr(self, "_just_accepted", False))
            except Exception:
                self._just_accepted = False
            if menu.kind() == "slash":
                ta.text = f"/{name} "
                menu.close()
                if execute:
                    ta.clear()
                    self._run_slash_now(f"/{name}")
                else:
                    try:
                        ta.move_cursor(ta.document.end)
                    except Exception:
                        pass
                return True
            text = ta.text
            head, _, _ = text.rpartition('@')
            ta.text = f"{head}@{extra} "
            menu.close()
            try:
                ta.move_cursor(ta.document.end)
            except Exception:
                pass
            return True

        def _run_slash_now(self, cmd):
            """直接执行一条命令（菜单回车的执行路径，绕开再次进菜单）"""
            if getattr(self, "_wiz", None):
                return
            self._exit_home()
            try:
                self._handle_command(cmd)
            except Exception as e:
                self._error(f"命令执行失败: {e}")

        # ── 命令面板 / 模型切换 / 历史 / 工具折叠（opencode 体验三件套）──

        # 命令说明：斜杠菜单与命令面板共用。
        # 写法：「做什么」+「怎么用」，参数用法写全，别只写两个字。
        _cmd_docs = {
            # ── 常用 ──
            'help': '帮助：列出全部命令、快捷键、Vim 键位与斜杠用法',
            'clear': '清空当前对话区（保留会话记录，随时可恢复）',
            'cls': '清空当前对话区（同 /clear）',
            'model': '模型管理：无参选模型，add 新增，rm 删除，test 测速',
            'engine': '模型管理（同 /model）',
            'think': '思考挡位：查看当前，/think high 切挡位，自定义标签',
            'plan': '进入 PLAN 模式：只规划不执行，批准后用 /build 落地',
            'build': '批准 PLAN 并开始执行（需先有已批准的计划）',
            'chat': '工作区：列出 / 切换 / 新建（切换后文件树与会话跟随）',
            'sessions': '列出全部历史会话（可 /resume <ID> 恢复某一条）',
            'session': '会话操作：/session list 列出，/session rm <ID> 删除',
            'resume': '恢复指定会话：/resume <会话名或ID>',
            'diff': 'AI 改文件后的对比方式：popup 弹窗，inline 内联，off 关闭',
            'palette': '打开命令面板（等同 Ctrl+P，模糊搜索命令/工具/引擎/会话）',
            'gui': '桌面 computer use：status 状态，look 截图，click 点坐标',
            'vim': 'Vim 键位开关：无参选面板，/vim on，/vim off',
            'sound': '提示音开关：无参选面板，/sound on，/sound off',
            'copy': '把最近一条 AI 回复复制到剪贴板',
            'export': '导出对话：/export file 存文件，/export clipboard 复制',
            'init': '生成 LIX.md（项目说明，供后续会话快速了解项目）',
            'memory': '记忆：show 查看，add <文本> 新增，list 列出',
            'stats': '会话用量统计：/stats model 看模型，/stats tools 看工具',
            'mcp': '列出 MCP 服务器与桥接进来的工具',
            'skills': '列出已加载的技能（来自技能目录的产物）',
            'agents': '列出已加载的子代理',
            'tools': '列出当前可用的工具插件',
            'engines': '列出已配置的模型引擎',
            'status': '系统状态：版本、路径、配置、运行信息',
            'about': '关于：版本与能力一览',
            'log': '打印日志文件位置',
            'snapshot': '把当前 TUI 界面导出为 SVG 截图',
            'screenshot': '把当前 TUI 界面导出为 SVG 截图（同 /snapshot）',
            'cli': '切到命令行模式（退出 TUI，保留上下文）',
            'tui': '已在 TUI 模式中（此命令无实际动作）',
            'manual': '已随引擎架构移除，一切模型皆 OpenAI 兼容协议',
            # ── 退出 ──
            'quit': '退出 Lix（会话已自动保存，下次 /resume 可继续）',
            'q': '退出 Lix（会话已自动保存，下次 /resume 可继续）',
            'exit': '退出 Lix（会话已自动保存，下次 /resume 可继续）',
        }

        # 命令的补充用法（出现在面板详情行，说明「参数怎么写」）
        _cmd_usage = {
            'model': '用法：/model  |  /model add  |  /model rm  |  /model test',
            'think': '用法：/think  |  /think high  |  /think 死磕=max',
            'diff': '用法：/diff  |  /diff popup  |  /diff inline  |  /diff off',
            'resume': '用法：/resume <会话名或ID>',
            'export': '用法：/export file  |  /export clipboard',
            'memory': '用法：/memory  |  /memory add <文本>  |  /memory list',
            'stats': '用法：/stats  |  /stats model  |  /stats tools',
            'gui': '用法：/gui status  |  /gui look  |  /gui click <x> <y>',
            'vim': '用法：/vim  |  /vim on  |  /vim off',
            'sound': '用法：/sound  |  /sound on  |  /sound off',
            'session': '用法：/session list  |  /session rm <ID>',
            'chat': '用法：/chat  |  /chat list  |  /chat new <名称>',
        }

        def _palette_items(self):
            """汇总面板条目：命令 + 工具 + 引擎 + 会话

            条目结构：(标签, 说明, 类别, 载荷, 详情)
            第 5 位「详情」显示在面板底部——命令类放具体用法，模型类放规格。
            """
            items = []
            for name, fn in self._command_table().items():
                doc = self._cmd_docs.get(name, "")
                usage = self._cmd_usage.get(name, "")
                items.append((f"/{name}", doc or "命令", "cmd", name, usage))
            for t in self.bridge.tools():
                items.append((t.get('name', '?'), (t.get('description', '') or '')[:42],
                              "tool", t.get('name', ''), "在对话中直接说出需求，AI 会自动调用"))
            cur = self.bridge.current_engine()
            for name in self.bridge.engines():
                mark = "（当前）" if name == cur else ""
                items.append((name, f"切换引擎{mark}", "engine", name,
                              "当前模型" if name == cur else "回车切换到此引擎"))
            for s in self.bridge.sessions()[:10]:
                title = (s.title or s.id)[:36]
                items.append((title, f"恢复会话 {s.id}，{self._format_rel_time(s.updated_at)}",
                              "session", s.id, f"会话 ID：{s.id}"))
            return items

        def action_command_palette(self):
            """ctrl+p：模糊命令面板（命令/工具/引擎/会话）——同屏覆盖层"""
            pal = self.query_one(CommandPalette)
            if pal.is_open():
                pal.close(None)
                return

            def _on_pick(pick):
                if not pick:
                    return
                label, desc, kind, payload = pick
                try:
                    if kind == "cmd":
                        self._handle_command(f"/{payload}")
                    elif kind == "engine":
                        self._switch_model(payload)
                    elif kind == "session":
                        self._tui_resume(str(payload))
                    elif kind == "tool":
                        self._system(f"  工具 {payload}: 在对话中直接说出需求，AI 会自动调用")
                    elif kind == "diff":
                        self._apply_diff_mode(str(payload))
                except Exception as e:
                    # 面板回调绝不让异常破坏界面（否则整个 UI 卡死）
                    try:
                        self._error(f"执行失败: {e}")
                    except Exception:
                        pass

            pal.open(self._palette_items(), _on_pick)

        # ── Diff 显示方式（AI 改文件后的对比，与 CLI 共用同一份配置）──

        DIFF_CHOICES = (
            ("弹窗显示", "修改前后各开一个终端窗口并排看（需要可用的终端）"),
            ("主终端内显示", "直接把 +/− 差异画在对话区（SSH 也正常，推荐）"),
            ("关闭", "AI 改完文件不弹对比"),
        )

        def _diff_mode(self):
            """当前 diff 显示方式：popup / inline / off；未配置返回 None"""
            try:
                from .config import get_system_config
                v = get_system_config('diff_display', None)
                if v in ('popup', 'inline', 'off'):
                    return v
                b = get_system_config('diff_popup_mode', None)
                if b is None:
                    return None
                return 'popup' if b else 'inline'
            except Exception:
                return None

        def _diff_label(self, mode):
            return {'popup': '弹窗显示', 'inline': '主终端内显示', 'off': '关闭'}.get(mode, '未配置')

        def _apply_diff_mode(self, mode):
            """写入配置并同步到 code_editor 插件（CLI 与 TUI 共用）"""
            mode = (mode or '').lower()
            if mode not in ('popup', 'inline', 'off'):
                return
            plugin = None
            try:
                plugin = self.cli._get_code_editor_plugin()
            except Exception:
                plugin = None
            if plugin is not None:
                try:
                    plugin.diff_popup_mode = (mode == 'popup')
                    plugin.diff_popup_enabled = (mode != 'off')
                except Exception:
                    pass
            try:
                from .config import set_system_config
                set_system_config('diff_popup_mode', mode == 'popup')
                set_system_config('diff_display', mode)
            except Exception as e:
                self._error(f"保存配置失败: {e}")
            tip = "" if mode != 'popup' else "  （弹窗不可用时请改用「主终端内显示」）"
            self._system(f"Diff 显示方式: {self._diff_label(mode)}{tip}")
            # 首页态下对话区是隐藏的，把结果临时顶到提示行上，保证立即可见
            if getattr(self, "_home_active", False):
                self._home_tip_override = f"Diff 显示方式已设为：{self._diff_label(mode)}"
                try:
                    self._render_home()
                except Exception:
                    pass

        def _open_diff_picker(self, first_run=False):
            """用命令面板做选择器，避免 ModalScreen 的剪枝死锁"""
            pal = self.query_one(CommandPalette)
            cur = self._diff_mode()
            modes = ('popup', 'inline', 'off')
            items = []
            for (label, desc), mode in zip(self.DIFF_CHOICES, modes):
                mark = "（当前）" if mode == cur else ""
                items.append((label, desc + mark, "diff", mode))

            def _on_pick(pick):
                if not pick:
                    return
                try:
                    self._apply_diff_mode(str(pick[3]))
                except Exception as e:
                    self._error(f"设置失败: {e}")

            if first_run:
                title = "Diff 显示方式，首次配置"
                hint = "选择后按 Enter 保存，之后随时可用 /diff 修改"
            else:
                title = "Diff 显示方式"
                hint = "↑↓ 选择   Enter 保存   Esc 取消"
            pal.open(items, _on_pick, title=title, hint=hint,
                     placeholder="输入关键字过滤…")

        def _maybe_diff_setup(self):
            """首次运行：交互式完成 diff 显示方式的快捷配置"""
            if self._diff_mode() is not None:
                return
            if not self._code_editor_available():
                return
            self._open_diff_picker(first_run=True)

        def _code_editor_available(self):
            try:
                return self.cli._get_code_editor_plugin() is not None
            except Exception:
                return False

        def _tui_diff(self, args):
            """/diff [popup|inline|off]：查看或修改 diff 显示方式"""
            args = (args or "").strip().lower()
            if not self._code_editor_available():
                self._error("code_editor 插件未加载，无法设置 diff 显示方式")
                return
            if not args:
                cur = self._diff_mode()
                self._system(f"当前 Diff 显示: {self._diff_label(cur)}")
                self._open_diff_picker()
                return
            mapping = {
                'popup': 'popup', '1': 'popup', '弹窗': 'popup',
                'inline': 'inline', '2': 'inline', '内联': 'inline', '主终端': 'inline',
                'off': 'off', '0': 'off', '关': 'off', '关闭': 'off',
            }
            mode = mapping.get(args)
            if mode is None:
                self._error("用法: /diff [popup|inline|off]")
                return
            self._apply_diff_mode(mode)

        # ── 设置类命令：敲命令直接进 TUI 选择器（复用命令面板浮层）──

        def _open_picker(self, title, items, cb, select=None, keys=None, hint=None):
            """统一的选择器入口；Esc 取消 = cb(None)，不会误改任何设置

            title: 面板标题（纯标题，不再往里塞操作说明）
            hint:  操作指引（显示在标题下方独立一行）
            select: 打开时预选第几条；keys: 面板内专属按键 → 回调。
            """
            pal = self.query_one(CommandPalette)
            if pal.is_open():
                pal.close(None)
            pal.open(items, cb, title=title, placeholder="输入关键字过滤…",
                     select=select, keys=keys, hint=hint)

        def _model_detail(self, m):
            """高亮项的规格行：只写配置里真有的字段，没有价格就别编"""
            from .model_registry import format_context_k
            bits = []
            try:
                bits.append("上下文 " + format_context_k(int(m.get("max_input") or 0)))
            except Exception:
                pass
            bits.append(str(m.get("protocol") or "openai_chat"))
            caps = "".join(label for key, label in
                           (("image_input", "图"), ("video_input", "视"), ("audio_input", "音"))
                           if m.get(key))
            if caps:
                bits.append(caps)
            if m.get("thinking"):
                levels = [lv for lv in (m.get("thinking_levels") or []) if lv]
                bits.append("思考 " + ("/".join(levels) if levels else "开"))
            if not m.get("api_key"):
                bits.append("无密钥")
            return "  " + "，".join(bits)

        def _open_model_picker(self):
            from .model_registry import recent_order
            models, current = self._model_registry()
            models = recent_order(models)
            items = []
            current_index = 0
            for idx, m in enumerate(models):
                if m.get("name") == current:
                    current_index = idx
                mark = "● " if m.get("name") == current else "  "
                items.append((f"{mark}{m.get('name')}",
                              f"{m.get('model')} @ {m.get('base_url')}  {self._caps_text(m)}",
                              "model", m.get("name"), self._model_detail(m)))
            items.append(("＋ 添加模型…", "填写参数 → 测试连接 → 确认 → 保存", "model_add", ""))

            def _cb(pick):
                if not pick:
                    return
                kind, payload = pick[2], pick[3]
                if kind == "model":
                    self._switch_model(str(payload))
                elif kind == "model_add":
                    self.action_model_add()

            self._open_picker(
                "模型管理",
                items, _cb, select=current_index,
                hint="↑↓ 选择   Enter 切换   Ctrl+T 测试   Ctrl+X 删除   Esc 取消",
                keys={
                    "ctrl+t": lambda _cur: self._test_model(""),
                    "ctrl+x": lambda _cur: self._open_model_remove_picker(),
                })

        def _open_model_remove_picker(self):
            models, _ = self._model_registry()
            if not models:
                self._system("还没有配置模型")
                return
            items = [(m.get("name"), f"{m.get('model')} @ {m.get('base_url')}", "rm", m.get("name"))
                     for m in models]

            def _cb(pick):
                if pick:
                    self._remove_model(str(pick[3]))

            self._open_picker("删除模型", items, _cb,
                           hint="↑↓ 选择   Enter 删除   Esc 取消")

        def _open_vim_picker(self):
            on = bool(getattr(self._user_input(), "vim_enabled", True))
            items = [
                ("开", "Esc 在 NORMAL / INSERT 间切换" + ("（当前）" if on else ""), "vim", True),
                ("关", "普通输入框" + ("" if on else "（当前）"), "vim", False),
            ]

            def _cb(pick):
                if pick:
                    self._set_vim(bool(pick[3]))

            self._open_picker("Vim 键位", items, _cb,
                           hint="↑↓ 选择   Enter 保存   Esc 取消")

        def _set_vim(self, on):
            ta = self._user_input()
            ta.vim_enabled = bool(on)
            self._system("Vim 键位: 开（Esc 在 NORMAL/INSERT 间切换）" if on
                         else "Vim 键位: 关（普通输入）")
            self._update_vim_mode_display()

        def _open_sound_picker(self):
            try:
                from .notify_sound import is_enabled
                on = bool(is_enabled())
            except Exception:
                on = False
            items = [
                ("开", "完成 / 待确认 / 开工 三种提示音" + ("（当前）" if on else ""), "snd", True),
                ("关", "静音" + ("" if on else "（当前）"), "snd", False),
            ]

            def _cb(pick):
                if pick:
                    self._set_sound(bool(pick[3]))

            self._open_picker("提示音", items, _cb,
                           hint="↑↓ 选择   Enter 保存   Esc 取消")

        def _set_sound(self, on):
            try:
                from .notify_sound import set_enabled, play
                set_enabled(bool(on))
                self._system(f"提示音: {'开' if on else '关'}"
                             + ("（完成=成就音/待确认=气泡音/开工=发现音）" if on else ""))
                if on:
                    play("done")
            except Exception as e:
                self._error(f"提示音设置失败: {e}")

        def _open_mode_picker(self):
            cur = self._mode_name()
            labels = {"smart": self.MODE_SMART, "yolo": self.MODE_YOLO, "plan": self.MODE_PLAN}
            descs = {
                "smart": "按 AI 风险分析决定是否放行工具",
                "yolo": "所有工具直接执行，不再询问",
                "plan": "只读调研，写操作等 /build 批准",
            }
            items = []
            for key in ("smart", "yolo", "plan"):
                mark = "（当前）" if labels[key] == cur else ""
                items.append((labels[key], descs[key] + mark, "mode", key))

            def _cb(pick):
                if pick:
                    self._set_mode(labels[pick[3]])
                    self._system(f"模式: {self._mode_name()}")

            self._open_picker("运行模式", items, _cb,
                           hint="↑↓ 选择   Enter 切换   Esc 取消")

        # ── 思考挡位（运行时切换当前模型的 reasoning_effort）──

        def _think_cmd(self, args):
            """/think [挡位] —— 查看或切换当前模型的思考挡位"""
            models, current = self._model_registry()
            entry = next((m for m in models if m.get("name") == current), None)
            if entry is None:
                self._error("还没有当前模型，先 /model add 添加")
                return
            if not entry.get("thinking"):
                self._error(f"当前模型 {current} 未标记为支持思考；"
                            f"重新 /model add 或改 config.json 的 thinking 字段")
                return
            levels = entry.get("thinking_levels") or []
            cur = entry.get("thinking_default") or (levels[0] if levels else "")
            arg = (args or "").strip().lower()
            if arg:
                # 自定义标签直接生效：没登记过就按 effort:<arg> 落一条
                self._set_thinking_level(current, arg)
                return
            if not levels:
                self._system(f"{current} 支持思考，但没声明挡位；用 /think <挡位名> 直接指定")
                return
            items = [(lv, "（当前）" if lv == cur else "", "think", lv) for lv in levels]

            def _cb(pick):
                if pick:
                    self._set_thinking_level(current, str(pick[3]))

            self._open_picker(f"{current} 的思考挡位",
                              items, _cb,
                              hint="↑↓ 选择   Enter 保存   Esc 取消")

        def action_cycle_thinking(self):
            """Ctrl+T 切思考：
               ① 模型声明了挡位 → 循环切挡位（写盘）
               ② 只声明支持思考、没给挡位 → 开关思考
               ③ 没勾选思考 → 静默忽略（状态栏也不显示思考段）"""
            models, current = self._model_registry()
            entry = next((m for m in models if m.get("name") == current), None)
            if entry is None or not entry.get("thinking"):
                return
            levels = entry.get("thinking_levels") or []
            if levels:
                cur = entry.get("thinking_default") or levels[0]
                try:
                    nxt = levels[(levels.index(cur) + 1) % len(levels)]
                except ValueError:
                    nxt = levels[0]
                self._set_thinking_level(current, nxt)
                self._update_footer()
                return
            eng = getattr(self.cli, "current_engine", None)
            if eng is not None:
                eng.thinking_on = not bool(getattr(eng, "thinking_on", True))
                self._ok(f"思考：{'开' if eng.thinking_on else '关'}")
            self._update_footer()

        def _thinking_footer_text(self):
            """状态栏里的思考段：只有启用时才有值"""
            models, current = self._model_registry()
            entry = next((m for m in models if m.get("name") == current), None)
            if entry is None or not entry.get("thinking"):
                return ""
            levels = entry.get("thinking_levels") or []
            if levels:
                lv = entry.get("thinking_default") or levels[0]
                return f" 思考:{lv}"
            eng = getattr(self.cli, "current_engine", None)
            if eng is not None and not bool(getattr(eng, "thinking_on", True)):
                return " 思考:关"
            return " 思考:开"

        def _set_thinking_level(self, name, level):
            """写回注册表并把新挡位同步到当前连接。

            level 三种写法：
                ``high``      → 用已登记的映射
                ``死磕=max``   → 现场登记自定义标签（等号右边是要下发的档位名）
                ``死磕``       → 未登记，拒绝。不能瞎发 ``effort:死磕``，服务端必 400。
            """
            try:
                from .model_registry import add_model, derive_thinking_map
                label, _, raw = str(level or "").partition("=")
                label, raw = label.strip(), raw.strip().lower()
                if not label:
                    self._error("挡位不能为空")
                    return
                models, _ = self._model_registry()
                entry = next((m for m in models if m.get("name") == name), None)
                if entry is None:
                    self._error(f"未找到模型 {name}")
                    return
                entry = dict(entry)
                tmap = derive_thinking_map(entry.get("thinking_levels") or [],
                                           entry.get("thinking_map") or {})
                if raw:
                    tmap[label] = "off" if raw in ("off", "关") else f"effort:{raw}"
                elif label == "off":
                    tmap["off"] = "off"        # 保留字，不需要登记映射
                spec = tmap.get(label) or ""
                if not spec:
                    self._error(f"挡位 {label} 没登记下发档位；用 /think {label}=high 这样指定")
                    return
                entry["thinking_default"] = label
                # 自定义标签也要能切
                lv = list(dict.fromkeys(list(entry.get("thinking_levels") or []) + [label]))
                entry["thinking_levels"] = lv
                entry["thinking_map"] = {k: tmap.get(k, "") for k in lv}
                add_model(entry)
                eng = getattr(self.cli, "current_engine", None)
                if eng is not None and getattr(eng, "name", None) == name:
                    eng.thinking_level = label
                    eng.thinking_levels = lv
                    eng.thinking_map = entry["thinking_map"]
                if spec.startswith("effort:"):
                    tail = f"（下发 {spec.split(':', 1)[1]}）"
                elif spec == "off":
                    tail = "（不下发，用服务端默认）"
                else:
                    tail = ""
                self._ok(f"{name} 的思考挡位 → {label}{tail}")
            except Exception as e:
                self._error(f"设置失败: {e}")

        def action_cycle_model(self):
            """f2：循环切换引擎（opencode model_cycle_recent）"""
            engines = self.bridge.engines()
            if not engines:
                self._error("无可用引擎")
                return
            cur = self.bridge.current_engine()
            try:
                idx = engines.index(cur)
            except ValueError:
                idx = -1
            nxt = engines[(idx + 1) % len(engines)]
            self._switch_model(nxt)

        def action_history_search(self):
            """f3：翻出最近一条历史输入到输入框（连按回溯更早）"""
            self.action_history_step(previous=True)

        def action_history_step(self, previous=True):
            """历史翻找：previous=True 往更早翻，False 往回（opencode up/down）"""
            if not self._input_history:
                self._system("暂无输入历史")
                return
            if self._hist_idx is None:
                if previous:
                    self._hist_idx = len(self._input_history) - 1
                else:
                    return
            else:
                delta = -1 if previous else 1
                self._hist_idx += delta
                if self._hist_idx >= len(self._input_history):
                    self._hist_idx = None
                    self._user_input().text = ""
                    return
                self._hist_idx = max(0, self._hist_idx)
            ta = self._user_input()
            ta.text = self._input_history[self._hist_idx]
            ta.focus()
            self._update_vim_mode_display()

        def action_toggle_tool_fold(self):
            """f4：工具调用折叠/展开"""
            self._tool_folded = not self._tool_folded
            self._system("工具调用显示: " + ("折叠" if self._tool_folded else "展开"))
            self._update_sidebar()

        def _command_table(self):
            """命令名 -> handler(args)（供面板与 _handle_command 共用；统一收一个可选 args）"""
            return {
                'help': lambda a="": self._show_help(),
                'quit': lambda a="": self.exit(),
                'q': lambda a="": self.exit(),
                'exit': lambda a="": self.exit(),
                'cli': lambda a="": self._switch_cli(),
                'clear': lambda a="": self.action_clear(),
                'cls': lambda a="": self.action_clear(),
                'model': lambda a="": self._model_cmd(a),
                'engine': lambda a="": self._model_cmd(a),
                'about': lambda a="": self._about_cmd(),
                'stats': lambda a="": self._stats_cmd(a),
                'agents': lambda a="": self._agents_cmd(a),
                'mcp': lambda a="": self._mcp_cmd(a),
                'skills': lambda a="": self._skills_cmd(a),
                'memory': lambda a="": self._memory_cmd(a),
                'log': lambda a="": self._log_cmd(),
                'copy': lambda a="": self._copy_cmd(a),
                'export': lambda a="": self._export_cmd(a),
                'init': lambda a="": self._init_cmd(),
                'status': lambda a="": self._show_status(),
                'tools': lambda a="": self._show_tools(),
                'engines': lambda a="": self._show_engines(),
                'tui': lambda a="": self._system("已在 TUI 模式中"),
                'manual': lambda a="": self._handle_manual(a),
                'plan': lambda a="": self._tui_plan(a),
                'build': lambda a="": self._tui_build(),
                'chat': lambda a="": self._tui_chat(a),
                'sessions': lambda a="": self._tui_sessions(),
                'session': lambda a="": self._tui_session(a),
                'resume': lambda a="": self._tui_resume(a),
                'snapshot': lambda a="": self._save_screenshot(),
                'screenshot': lambda a="": self._save_screenshot(),
                'vim': lambda a="": self._toggle_vim(a),
                'diff': lambda a="": self._tui_diff(a),
                'think': lambda a="": self._think_cmd(a),
                'sound': lambda a="": self._toggle_sound(a),
                'palette': lambda a="": self.action_command_palette(),
                'gui': lambda a="": self._tui_gui(a),
                'remote': lambda a="": self._forward_to_cli(f"/remote {a}".rstrip()),
            }

        def _tui_gui(self, args: str):
            """/gui —— TUI 下的桌面 computer use（UIA/像素/系统级，仅 Windows）。"""
            try:
                from .gui_ctrl import desktop
            except Exception as e:
                self._error(f"桌面控制模块不可用: {e}")
                return

            args = (args or "").strip()
            if not args or args in ("help", "h", "?"):
                self._gui_tui_help()
                return

            sub = args.split()[0].lower()
            rest = args[len(sub):].strip()

            if sub == "status":
                st = desktop.gui_status()
                self._system(f"桌面控制: {st['screen'][0]}x{st['screen'][1]} | "
                             f"显示器 {st['monitors']} | "
                             f"{'UIA 可用' if st['uia_available'] else 'UIA 不可用，降级窗口树'}")

            elif sub == "windows":
                ws = desktop.windows_list()
                self._system(f"窗口列表（{len(ws)}）")
                for w in ws[:30]:
                    self._system(f"  [{w['hwnd']}] {w['title'][:36]} ({w['class']})")
                if len(ws) > 30:
                    self._system(f"  … 其余 {len(ws) - 30} 个已省略")

            elif sub == "look":
                import os, time
                img = desktop.look()
                d = os.path.join(os.path.expanduser("~"), ".lix", "gui-shots")
                os.makedirs(d, exist_ok=True)
                path = os.path.join(d, f"gui_look_{int(time.time())}.png")
                img.save(path)
                self._ok(f"截图已保存: {path}")

            elif sub == "click":
                parts = rest.split()
                if len(parts) < 2:
                    self._error("用法: /gui click <x> <y>")
                    return
                try:
                    x, y = int(parts[0]), int(parts[1])
                except ValueError:
                    self._error("坐标需为整数")
                    return
                pos = desktop.click_at(x, y)
                self._ok(f"点击完成，光标位置: {pos}")

            elif sub == "type":
                if not rest:
                    self._error("用法: /gui type <文本>")
                    return
                n = desktop.type_text(rest)
                self._ok(f"已输入 {n} 字")

            elif sub == "press":
                if not rest:
                    self._error("用法: /gui press <键>")
                    return
                desktop.press(rest)
                self._ok(f"已按下: {rest}")

            elif sub == "hotkey":
                if not rest:
                    self._error("用法: /gui hotkey <组合键>")
                    return
                desktop.hotkey(rest)
                self._ok(f"已发送组合键: {rest}")

            elif sub == "scroll":
                if not rest:
                    self._error("用法: /gui scroll <格数>")
                    return
                try:
                    desktop.scroll(int(rest))
                    self._ok(f"已滚动 {rest} 格")
                except ValueError:
                    self._error("格数需为整数")

            elif sub == "find":
                if not rest:
                    self._error("用法: /gui find <文本>")
                    return
                pt = desktop.click_text(rest)
                if pt:
                    self._ok(f"找到并点击: {pt}")
                else:
                    self._error(f"未找到: {rest}")

            elif sub == "findimg":
                if not rest:
                    self._error("用法: /gui findimg <模板路径>")
                    return
                pt = desktop.click_image(rest)
                if pt:
                    self._ok(f"找到并点击: {pt}")
                else:
                    self._error(f"未找到图片: {rest}")

            elif sub == "activate":
                if not rest:
                    self._error("用法: /gui activate <窗口标题>")
                    return
                r = desktop.activate(rest)
                if r:
                    self._ok(f"已激活窗口: {r['hwnd']}")
                else:
                    self._error(f"未找到窗口: {rest}")

            else:
                self._error(f"未知子命令: {sub}")
                self._gui_tui_help()

        def _gui_tui_help(self):
            self._system("/gui 桌面 computer use 命令")
            for line in (
                "  status            环境与能力状态",
                "  windows           列出可见窗口",
                "  look              截图并保存到 ~/.lix/gui-shots",
                "  click <x> <y>     点击坐标",
                "  type <文本>       输入文本",
                "  press <键>        按下一个键",
                "  hotkey <组合键>   组合键（如 ctrl+c）",
                "  scroll <格数>     滚动滚轮",
                "  find <文本>       找文本并点击",
                "  findimg <模板>   找图并点击",
                "  activate <标题>   激活窗口",
            ):
                self._system(line)

        # ── 命令处理 ──

        def _handle_command(self, cmd):
            parts = cmd[1:].split(maxsplit=1)
            name = parts[0].lower()
            args = parts[1] if len(parts) > 1 else ""

            handler = self._command_table().get(name)
            if handler:
                handler(args)
                return
            if name in self.cli.liugin_commands:
                try:
                    result = self.cli.liugin_commands[name](args)
                    if result:
                        self._system(result[:500])
                    else:
                        # 无返回值的插件命令也要给个回执，避免"敲完没反应"
                        self._system(f"已执行插件命令: /{name} {args}".rstrip())
                except Exception as e:
                    self._error(f"插件命令失败: {e}")
                return
            # 未知命令转发给 cli 完整路由（/agent /providers /chat 等）
            self._forward_to_cli(cmd)

        # ── 分节卡片：仿 iflow 的帮助版式（标题 + 圆角框 + 每行 `名称 - 说明`）──

        def _card(self, title, rows, key_style=None, sep=" - "):
            """信息卡片：直角单线 Panel + 键值网格（键名主色，说明正文色，宽度自适应终端）"""
            from rich.table import Table
            key_style = key_style or _Theme.ACCENT

            grid = Table.grid(padding=(0, 1))
            grid.add_column(style=key_style, no_wrap=True)
            grid.add_column(style=_Theme.BORDER, no_wrap=True)
            grid.add_column(style=_Theme.TEXT, no_wrap=False)
            for name, desc in rows:
                grid.add_row(_clean_display(name), (sep if desc else ""), _clean_display(desc))

            return Panel(
                grid,
                title=Text(f" {_clean_display(title)} ", style=f"bold {_Theme.ACCENT}"),
                title_align="left",
                border_style=_Theme.BORDER,
                box=SQUARE,
                padding=(0, 1),
                expand=True,
            )

        def _card_body(self, role, title, rows):
            """iflow 的写法：像聊天消息一样挂在对话区"""
            self._add_renderable(self._card(title, rows))

        def _show_help(self):
            """帮助：分节卡片（命令 / 快捷键 / Vim / 斜杠与 @），不再堆成一坨"""
            command_rows = [
                ("/help", "帮助（分节卡片）"),
                ("/model", "模型：切换 / 添加 / 测连 / 删除"),
                ("/think", "思考挡位：查看 / 切换 / 自定义标签"),
                ("/plan", "模式：智能 / YOLO / 计划"),
                ("/build", "批准 PLAN 并开始执行"),
                ("/diff", "Diff 显示方式"),
                ("/gui", "桌面 computer use：状态 / 截图 / 点击"),
                ("/remote", "手机端桥接：bridge <token> / start / status / stop"),
                ("/vim", "Vim 键位开关"),
                ("/sound", "提示音开关"),
                ("/palette", "命令面板（等同 Ctrl+P）"),
                ("/status", "系统状态"),
                ("/about", "关于：版本与能力一览"),
                ("/stats", "会话统计"),
                ("/tools", "可用工具"),
                ("/engines", "已配置的模型引擎"),
                ("/agents", "子代理"),
                ("/mcp", "MCP 服务器与工具"),
                ("/skills", "已加载技能"),
                ("/memory", "记忆：show / add / list"),
                ("/chat", "工作区：列出 / 切换 / 新建对话目录"),
                ("/sessions", "历史会话"),
                ("/session", "会话操作：列出 / 删除"),
                ("/resume", "恢复指定会话（/resume <ID>）"),
                ("/copy", "复制最近回复"),
                ("/export", "导出对话"),
                ("/init", "生成 LIX.md"),
                ("/log", "日志位置"),
                ("/snapshot", "导出当前界面"),
                ("/clear", "清屏"),
                ("/cli", "切到命令行模式"),
                ("/quit", "退出"),
            ]
            key_rows = [
                ("Ctrl+P", "命令面板"),
                ("F2", "换模型"),
                ("F3", "历史输入"),
                ("F4", "工具折叠"),
                ("Shift+Tab / Alt+M", "切换模式"),
                ("Ctrl+O", "计划模式"),
                ("Ctrl+T", "切思考挡位"),
                ("Ctrl+N", "新对话"),
                ("Ctrl+L", "清屏"),
                ("F1", "侧栏"),
                ("Esc", "取消 / 关闭"),
                ("Shift+Enter", "换行"),
                ("Enter", "发送"),
            ]
            input_rows = [
                ("/", "命令候选菜单"),
                ("@", "文件候选菜单"),
                ("↑ ↓", "菜单选择 / 空输入时翻历史"),
                ("Tab", "补全候选，不执行"),
            ]
            vim_rows = [
                ("hjkl", "移动"),
                ("w / b", "按词跳"),
                ("0 / $", "行首 / 行尾"),
                ("gg / G", "文首 / 文末"),
                ("i a o", "插入 / 追加 / 换行"),
                ("dd / x", "删行 / 删字"),
                ("u", "撤销"),
                ("Esc", "进入普通模式"),
            ]
            for title, rows, style in (
                ("命令", command_rows, _Theme.ACCENT),
                ("输入", input_rows, _Theme.ACCENT2),
                ("快捷键", key_rows, _Theme.ACCENT2),
                ("Vim 输入（默认开）", vim_rows, _Theme.SUCCESS),
            ):
                self._add_renderable(self._card(title, rows, style))
            self._system("提示：设置类命令（/model /plan /vim /sound /diff）敲下去会直接打开面板")

        def _handle_manual(self, args):
            """/manual 已随引擎架构删除（一切模型皆 OpenAI 格式）"""
            self._system("/manual 已移除：用 /model add 添加模型、/model 切换")

        def _switch_cli(self):
            self._system("切换到命令行模式...")
            self.cli.tui_output_callback = None
            self.cli._switch_to_cli = True
            self.exit()

        def _switch_model(self, name):
            name = name.strip()
            if not name:
                self._show_models()
                return
            eng = getattr(self.cli, "current_engine", None)
            ok = False
            try:
                ok = bool(eng is not None and eng.set_registry_model(name))
            except Exception:
                ok = False
            if not ok:
                ok = bool(self.bridge.switch_engine(name))
            if ok:
                self._system(f"已切换到: {name}")
                self._update_sidebar()
                self._update_footer()
            else:
                self._error(f"未找到模型: {name}（/model 查看列表）")

        # ── 模型管理（主流 harness 流程：添加 → 填参数 → 测连 → 确认）──

        # 三种线缆格式；OpenAI 格式的两种端点形态由 base_url 自动判定
        WIZ_PROTOCOLS = (
            ("openai", "OpenAI 格式", "chat/completions；地址以 /responses 结尾则走 responses"),
            ("anthropic", "Anthropic 格式", "/v1/messages，x-api-key 鉴权"),
            ("google", "Google 格式", "generateContent，key 走 query"),
        )

        # 向导步骤：协议 → 地址 → 密钥 → 模型名 → 显示名 → 高级项（[思考挡位] → 测连）
        WIZ_FIELDS = (
            ("base_url", "接口地址", None),
            ("api_key", "API 密钥", ""),
            ("model", "上游模型名", None),
            ("name", "本机显示名", None),
        )
        WIZ_TOTAL_STEPS = 6   # 协议 + 4 个字段 + 1 次高级项

        # 思考挡位候选：全集来自注册表，各模型只支持其中一部分，向导里会标注
        @property
        def THINKING_CANDIDATES(self):
            try:
                from .model_registry import THINKING_LEVEL_CANDIDATES
                return THINKING_LEVEL_CANDIDATES
            except Exception:
                return ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

        def _model_cmd(self, args):
            """/model —— 无参开选择器；add 走六步向导；rm/test 子命令；其余当切换"""
            a = (args or "").strip()
            if not a:
                # 敲 /model 直接进选择器；/model list 看纯文本清单
                self._open_model_picker()
                return
            if a in ("list", "ls"):
                self._show_models()
                return
            parts = a.split(maxsplit=1)
            cmd, rest = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
            if cmd in ("add", "new", "新增", "+"):
                self.action_model_add()
                return
            if cmd in ("rm", "remove", "del", "删除"):
                self._remove_model(rest)
                return
            if cmd in ("test", "check", "测"):
                self._test_model(rest)
                return
            self._switch_model(a)

        def _model_registry(self):
            eng = getattr(self.cli, "current_engine", None)
            if eng is None:
                return [], None
            try:
                models, current = eng.list_registry_models()
                return models, current
            except Exception:
                return [], None

        def _caps_text(self, m):
            """能力简写：图/视/音/思(挡位)"""
            caps = "".join(c for c, on in (("图", m.get("image_input")),
                                           ("视", m.get("video_input")),
                                           ("音", m.get("audio_input"))) if on)
            if m.get("thinking"):
                lv = m.get("thinking_default") or ""
                caps += "思" + (f"({lv})" if lv else "")
            return caps or "文本"

        def _show_models(self):
            models, current = self._model_registry()
            if not models:
                self._system("  还没有配置模型。用 /model add 添加（选格式 → 填地址与模型名 → 测连 → 确认）")
                return
            rows = []
            for m in models:
                mark = "● " if m.get("name") == current else "  "
                desc = (f"{m.get('model')} @ {m.get('base_url') or '无 base_url'}  "
                        f"上下文 {format_context_k(m.get('max_input'))}/出 {m.get('max_output')} "
                        f"{m.get('protocol') or 'openai_chat'}  {self._caps_text(m)}")
                rows.append((mark + str(m.get("name")), desc))
            self._add_renderable(self._card("已配置模型", rows))

        def _remove_model(self, name):
            if not name:
                self._error("用法: /model rm <名称>")
                return
            eng = getattr(self.cli, "current_engine", None)
            ok = False
            try:
                ok = bool(eng is not None and eng.remove_model(name))
            except Exception:
                ok = False
            if ok:
                self._system(f"已删除模型: {name}")
                self._update_footer()
            else:
                self._error(f"未找到模型: {name}")

        def _test_model(self, name):
            models, current = self._model_registry()
            target = name or current
            entry = next((m for m in models if m.get("name") == target), None)
            if entry is None:
                self._error(f"未找到模型: {target or '(空)'}")
                return
            self._system(f"测试 {entry.get('name')} …  {entry.get('base_url')} → {entry.get('model')}")
            self.run_worker(self._run_model_test(entry), exclusive=True)

        async def _run_model_test(self, entry):
            try:
                loop = asyncio.get_running_loop()
                from .model_registry import test_model_connection
                r = await loop.run_in_executor(None, lambda: test_model_connection(entry, timeout=12))
                for line in self._format_test_result(r):
                    self.call_after_refresh(self._system, line)
            except Exception as e:
                self.call_after_refresh(self._error, f"测试失败: {e}")

        # ── 添加向导：协议 → 地址 → 密钥 → 模型名 → 显示名 → 高级项（逐项提问，回车提交）──

        def action_model_add(self):
            if getattr(self, "_wiz", None):
                self._system("已在添加流程中：继续输入，或输入 cancel 取消")
                return
            self._wiz = {"i": "protocol", "data": {}}
            self._exit_home()
            self._wiz_card = None
            self._wiz_prompt()

        # 每一步的补充说明（卡片第二行）
        _WIZ_HINTS = {
            "base_url": "服务根地址，不带结尾斜杠；本地 Ollama 填 http://localhost:11434/v1",
            "api_key": "本地服务可留空，直接回车跳过",
            "model": "上游真实模型名，如 gpt-4o / claude-sonnet-4 / gemini-3",
            "name": "本机显示名，回车沿用模型名",
        }
        # 高级项全默认：一路回车不改变任何能力
        _WIZ_ADV_DEFAULT = {
            "max_input": 131072, "max_output": 4096,
            "image_input": False, "video_input": False, "audio_input": False,
            "thinking": False,
        }

        def _wiz_panel(self):
            """把向导渲染成一张卡片：步骤点 + 已填摘要 + 当前问题"""
            from rich.panel import Panel
            from rich.text import Text

            i = self._wiz.get("i", "protocol")
            total = self.WIZ_TOTAL_STEPS
            data = self._wiz.get("data", {})

            # 步骤序号：协议=1，四个字段=2..5，高级项/挡位/测连=6
            if i == "protocol":
                step = 1
            elif isinstance(i, int):
                step = 2 + i
            else:
                step = total

            body = Text()
            body.append(f" 第 {step} 步，共 {total} 步  ", style=_Theme.TEXT)
            body.append("●" * step + "○" * max(0, total - step) + "\n\n", style=_Theme.ACCENT)

            # 已填字段摘要（键对齐）
            labels = {"protocol": "协议", "base_url": "地址", "api_key": "密钥",
                      "model": "模型", "name": "名称"}
            filled = [(labels.get(k, k), v) for k, v in data.items()
                      if k in labels]
            if filled:
                width = max(len(k) for k, _ in filled)
                proto_names = {key: name for key, name, _ in self.WIZ_PROTOCOLS}
                for k, v in filled:
                    if k == "协议":
                        shown = proto_names.get(v, v)
                    elif k == "密钥" and v:
                        shown = "已填写"
                    else:
                        shown = v if v != "" else "（空）"
                    body.append(" " + k.ljust(width) + "  ", style=_Theme.BORDER)
                    body.append(str(shown) + "\n", style=_Theme.TEXT)
                body.append("\n")

            if i == "protocol":
                body.append(" 上游是哪种线缆格式？（输入编号，回车默认 1）\n\n",
                            style=f"bold {_Theme.ACCENT}")
                for n, (_key, name, desc) in enumerate(self.WIZ_PROTOCOLS, 1):
                    body.append(f"  {n}. {name}\n", style=_Theme.BORDER)
                    body.append(f"     {desc}\n", style=_Theme.TEXT_MUTED)
                body.append("\n 输入 cancel 取消", style=_Theme.BORDER)
            elif isinstance(i, int) and i < len(self.WIZ_FIELDS):
                key, label, _default = self.WIZ_FIELDS[i]
                body.append(" " + label + "\n", style=f"bold {_Theme.ACCENT}")
                body.append(" " + self._WIZ_HINTS.get(key, "") + "\n", style=_Theme.BORDER)
                body.append("\n 回车确认，输入 cancel 取消", style=_Theme.TEXT_MUTED)
            elif i == "advanced":
                d = self._WIZ_ADV_DEFAULT
                body.append(" 高级项（直接回车全部用默认值）\n\n", style=f"bold {_Theme.ACCENT}")
                body.append(f"  上下文      {format_context_k(d['max_input'])}\n", style=_Theme.TEXT)
                body.append(f"  最大输出    {d['max_output']} token\n", style=_Theme.TEXT)
                body.append("  多模态      关（图/视/音都不开）\n", style=_Theme.TEXT)
                body.append("  思考        关\n\n", style=_Theme.TEXT)
                body.append(" 要改就输入，空格分隔：上下文K  最大输出  能力\n", style=_Theme.BORDER)
                body.append(" 例：128 4096 图思\n", style=_Theme.TEXT_MUTED)
                body.append(" 例：256 8192 图视音", style=_Theme.TEXT_MUTED)
            elif i == "levels":
                body.append(" 思考挡位（第一个作为默认；回车用 low/medium/high）\n\n",
                            style=f"bold {_Theme.ACCENT}")
                chosen = set(data.get("thinking_levels") or [])
                try:
                    from .model_registry import THINKING_LEVEL_NOTES as _notes
                except Exception:
                    _notes = {}
                for n, lv in enumerate(self.THINKING_CANDIDATES, 1):
                    mark = "●" if lv in chosen else "○"
                    body.append(f"  {n}. {lv:<9}", style=_Theme.BORDER)
                    body.append(mark, style=_Theme.SUCCESS if lv in chosen else _Theme.TEXT_MUTED)
                    note = _notes.get(lv)
                    if note:
                        body.append(f"  {note}", style=_Theme.TEXT_MUTED)
                    body.append("\n")
                body.append("\n 输入编号（如 3,4,5）或挡位名（low,high）；回车用 low/medium/high\n",
                            style=_Theme.BORDER)
                body.append(" 自定义标签：省=low 死磕=max（等号右边是要下发的档位名）\n",
                            style=_Theme.TEXT_MUTED)
                body.append(" 不下发思考字段：off", style=_Theme.TEXT_MUTED)
            elif i == "testing":
                body.append(" 正在测试连接…\n", style=_Theme.ACCENT)
            elif i == "confirm":
                body.append(" 测连完成，见下方结果\n", style=_Theme.BORDER)

            return Panel(body, title=Text(" 添加模型 ", style=f"bold {_Theme.ACCENT}"),
                         title_align="left", border_style=_Theme.BORDER,
                         box=SQUARE, padding=(0, 1), expand=True)

        def _wiz_prompt(self):
            """刷新那张卡片（同一张卡原地更新，不堆消息）"""
            i = self._wiz.get("i", 0)
            panel = self._wiz_panel()
            card = getattr(self, "_wiz_card", None)
            if card is not None:
                try:
                    card.update(panel)
                    return
                except Exception:
                    self._wiz_card = None
            self._wiz_card = MessageBubble(panel, classes="msg-ai")
            self._append(self._wiz_card)

        def _wiz_submit(self, text):
            wiz = self._wiz
            val = (text or "").strip()
            if val.lower() in ("cancel", "esc", "取消", "q"):
                self._wiz = None
                self._wiz_card = None
                self._system("已取消添加模型")
                return

            i = wiz.get("i", 0)
            if i == "confirm":
                self._wiz_confirm(val)
                return
            if i == "protocol":
                self._wiz_protocol(val)
                return
            if i == "advanced":
                self._wiz_advanced(val)
                return
            if i == "levels":
                self._wiz_levels(val)
                return

            key, label, default = self.WIZ_FIELDS[i]
            if not val and key == "name":
                # 显示名默认沿用上游模型名，少打一次字
                val = str(wiz["data"].get("model") or "")
            if not val and default is not None:
                val = default
            if key == "base_url":
                if not val:
                    self._error("base_url 不能为空，请重新输入")
                    return
                if not val.startswith(("http://", "https://")):
                    self._error("base_url 需以 http:// 或 https:// 开头，请重新输入")
                    return
                val = val.rstrip("/")
            elif key in ("name", "model") and not val:
                self._error("该项不能为空，请重新输入")
                return

            wiz["data"][key] = val
            wiz["i"] = i + 1
            if wiz["i"] >= len(self.WIZ_FIELDS):
                wiz["i"] = "advanced"      # 字段填完 → 高级项 → [挡位] → 测连
            self._wiz_prompt()

        def _wiz_protocol(self, val):
            """第 1 步：上游线缆格式。1 OpenAI / 2 Anthropic / 3 Google，回车默认 1"""
            data = self._wiz["data"]
            t = (val or "").strip().lower()
            key = "openai"
            if t:
                by_num = {str(n): k for n, (k, _name, _d) in enumerate(self.WIZ_PROTOCOLS, 1)}
                if t in by_num:
                    key = by_num[t]
                else:
                    hit = next((k for k, name, _d in self.WIZ_PROTOCOLS
                                if t in (k, name.lower(), name.replace("格式", "").strip().lower())), None)
                    if hit is None:
                        self._error("输入 1 / 2 / 3 选择格式，或 cancel 取消")
                        return
                    key = hit
            data["protocol"] = key
            self._wiz["i"] = 0
            self._wiz_prompt()

        def _wiz_advanced(self, val):
            """第 6 步：高级项。回车全默认；否则按空格分隔覆盖（上下文K 最大输出 能力）"""
            data = self._wiz["data"]
            data.update(self._WIZ_ADV_DEFAULT)
            text = (val or "").strip().replace("，", ",")
            nums, caps, bad = [], [], ""
            for token in text.replace(",", " ").split():
                if token.isdigit():
                    nums.append(int(token))
                elif token in ("图", "图片", "视", "视频", "音", "音频", "思", "思考"):
                    caps.append(token)
                elif token and all(ch in "图视音思" for ch in token):
                    caps.extend(token)      # 连着写的「图思」按单字拆开
                else:
                    bad = token
            if bad:
                self._error(f"看不懂这一段: {bad}（只要数字或 图/视/音/思）")
                return
            if len(nums) > 2:
                self._error("最多两个数字：上下文K、最大输出")
                return
            if nums:
                tokens = parse_context_k(str(nums[0]))
                if tokens is None:
                    self._error("上下文需填数字，单位 K（如 128）")
                    return
                data["max_input"] = tokens
            if len(nums) > 1:
                data["max_output"] = nums[1]
            for c in caps:
                if c in ("图", "图片"):
                    data["image_input"] = True
                elif c in ("视", "视频"):
                    data["video_input"] = True
                elif c in ("音", "音频"):
                    data["audio_input"] = True
                elif c in ("思", "思考"):
                    data["thinking"] = True
            if data.get("thinking"):
                self._wiz["i"] = "levels"
                self._wiz_prompt()
                return
            data["thinking_levels"] = []
            data["thinking_default"] = ""
            data["thinking_map"] = {}
            self._wiz["i"] = "testing"
            self._wiz_prompt()
            self.run_worker(self._wiz_test(), exclusive=True)

        def _wiz_levels(self, val):
            """第 8 步：录思考挡位。

            回车           → 默认 low/medium/high（普遍被接受，不容易 400）
            数字           → 按候选表取（1 none / 2 minimal / 3 low / 4 medium
                             / 5 high / 6 xhigh / 7 max / 8 ultra）
            low high       → 档位名直接当标签
            省=low 死磕=max  → 自定义标签，等号右边是要下发的档位名
            off / 关       → 不下发思考字段，用服务端默认
            """
            data = self._wiz["data"]
            text = (val or "").strip().replace("，", ",")
            cands = list(self.THINKING_CANDIDATES)
            try:
                from .model_registry import _looks_like_level
            except Exception:
                def _looks_like_level(x):
                    return str(x).isascii() and str(x).isalpha()
            levels, tmap = [], {}
            if not text:
                try:
                    from .model_registry import DEFAULT_THINKING_LEVELS
                    levels = list(DEFAULT_THINKING_LEVELS)
                except Exception:
                    levels = ["low", "medium", "high"]
            else:
                for token in text.replace(" ", ",").split(","):
                    token = token.strip()
                    if not token:
                        continue
                    if token.isdigit():
                        idx = int(token) - 1
                        if not (0 <= idx < len(cands)):
                            self._error(f"挡位编号越界：{token}（可选 1-{len(cands)}）")
                            return
                        label = cands[idx]
                        levels.append(label)
                        tmap[label] = f"effort:{label}"
                        continue
                    if "=" in token:
                        label, _, spec = token.partition("=")
                        label, spec = label.strip(), spec.strip().lower()
                        if not label or not spec:
                            self._error(f"自定义挡位要写成 标签=档位：{token}")
                            return
                        levels.append(label)
                        tmap[label] = "off" if spec in ("off", "关") else f"effort:{spec}"
                        continue
                    low = token.lower()
                    if not _looks_like_level(low) and low not in ("off", "关"):
                        self._error(f"自定义标签要写成 标签=档位，比如 {token}=high")
                        return
                    levels.append(low)
                    tmap[low] = "off" if low in ("off", "关") else f"effort:{low}"
            seen, uniq = set(), []
            for lv in levels:
                if lv not in seen:
                    seen.add(lv)
                    uniq.append(lv)
            if not uniq:
                self._error("至少要给一个挡位")
                return
            data["thinking_levels"] = uniq
            data["thinking_map"] = {k: tmap.get(k, f"effort:{k}") for k in uniq}
            data["thinking_default"] = uniq[0]
            self._wiz["i"] = "testing"
            self._wiz_prompt()
            self.run_worker(self._wiz_test(), exclusive=True)

        def _wiz_resolved(self, data):
            """把向导里选的「OpenAI 格式」解析成真实协议键，测连与保存共用同一判定"""
            entry = dict(data)
            proto = entry.get("protocol") or "openai_chat"
            if proto == "openai":
                base = str(entry.get("base_url") or "").rstrip("/")
                proto = "openai_responses" if base.endswith("/responses") else "openai_chat"
            entry["protocol"] = proto
            return entry

        async def _wiz_test(self):
            data = self._wiz_resolved(self._wiz.get("data", {}))
            try:
                loop = asyncio.get_running_loop()
                from .model_registry import test_model_connection
                r = await loop.run_in_executor(
                    None, lambda: test_model_connection(data, timeout=12))
            except Exception as e:
                r = {"ok": False, "latency_ms": 0, "error": f"测试异常: {e}",
                     "models_ok": False, "hint": ""}
            if self._wiz is None:
                return
            self._wiz["result"] = r
            self._wiz["i"] = "confirm"
            # 卡片原地切到"已填完 + 结果"
            self.call_after_refresh(self._wiz_prompt)
            for line in self._format_test_result(r):
                self.call_after_refresh(self._system, line)
            if r.get("ok"):
                self.call_after_refresh(
                    self._system, "保存并切换到这个模型？ [Y/n]（y 保存 / n 放弃 / r 重填）")
            else:
                self.call_after_refresh(
                    self._system, "未连通：[r] 重填参数 / [e] 仍然保存 / [n] 放弃")

        def _wiz_confirm(self, val):
            wiz = self._wiz
            v = (val or "").strip().lower()
            if v in ("r", "retry", "重填"):
                self._wiz = {"i": "protocol", "data": {}}
                self._wiz_card = None
                self._system("重新填写参数")
                self._wiz_prompt()
                return
            result = wiz.get("result") or {}
            if v in ("e", "force", "强行", "仍然保存"):
                pass
            elif v in ("n", "no", "q", "放弃"):
                self._wiz = None
                self._wiz_card = None
                self._system("已放弃（未保存）")
                return
            elif v in ("", "y", "yes", "保存"):
                if not result.get("ok") and v == "":
                    # 未连通时回车不当作默认保存，避免误存
                    self._error("未连通：输入 e 仍然保存，或 r 重填，或 n 放弃")
                    return
            else:
                self._error("请输入 y（保存）/ n（放弃）/ r（重填）/ e（未连通也保存）")
                return

            data = self._wiz_resolved(wiz.get("data") or {})
            self._wiz = None
            self._wiz_card = None
            eng = getattr(self.cli, "current_engine", None)
            try:
                eng.add_model(data)
                eng.set_registry_model(data["name"])
                try:
                    self.cli.current_model = data["name"]
                except Exception:
                    pass
                self._ok(f"已保存并切换到: {data['name']}")
                self._update_footer()
                self._update_sidebar()
            except Exception as e:
                self._error(f"保存失败: {e}")

        def _format_test_result(self, r):
            """把测连结果排成给人看的几行（CLI 与 TUI 共用同一套字段）"""
            out = []
            if r.get("ok"):
                out.append(f"● 连通  {r.get('latency_ms', 0)} ms  |  chat/completions 200")
            else:
                out.append(f"x 未连通  {r.get('latency_ms', 0)} ms")
            if r.get("models_ok"):
                extra = ""
                if r.get("model_found") is True:
                    extra = "，包含该模型"
                elif r.get("model_found") is False:
                    extra = "，但列表里没有该 model"
                out.append(f"  /models 可用  共 {r.get('model_count', 0)} 个模型{extra}")
            elif r.get("hint"):
                out.append(f"  {r['hint']}")
            if r.get("error"):
                out.append(f"  {r['error']}")
            return out

        def _show_engines(self):
            current = self.bridge.current_engine()
            rows = [(("● " if name == current else "  ") + name, "当前" if name == current else "")
                    for name in self.bridge.engines()]
            if not rows:
                self._system("还没有可用模型，用 /model add 添加")
                return
            self._add_renderable(self._card("引擎", rows))

        def _show_tools(self):
            tools = self.bridge.tools()
            if not tools:
                self._system("没有已加载的工具")
                return
            rows = [(t.get('name', '?'), (t.get('description', '') or '')[:46]) for t in tools]
            self._add_renderable(self._card(f"工具（{len(tools)}）", rows, _Theme.ACCENT2))

        def _show_status(self):
            models, current = self._model_registry()
            rows = [
                ("当前模型", str(current or "未配置")),
                ("已配置模型", str(len(models))),
                ("工具", f"{len(self.bridge.tools())} 个"),
                ("会话消息", f"{len(self.bridge.history())} 条"),
                ("模式", self._mode_name()),
                ("工作目录", self.bridge.cwd()),
            ]
            self._add_renderable(self._card("系统状态", rows, _Theme.ACCENT, sep="  "))

        # ── iflow 同款信息类命令（带参数 → 卡片）──

        def _about_cmd(self):
            """对齐 iflow /about：两列 key-value 卡片"""
            import platform as _pf
            from .constants import VERSION
            models, current = self._model_registry()
            try:
                reasoner = type(getattr(self.cli, "current_engine", None)).__name__
            except Exception:
                reasoner = "-"
            rows = [
                ("CLI 版本", VERSION),
                ("模型", str(current or "未配置")),
                ("已配置模型", f"{len(models)} 个"),
                ("工具", f"{len(self.bridge.tools())} 个"),
                ("操作系统", f"{_pf.system()} {_pf.release()}"),
                ("Python", _pf.python_version()),
                ("TUI", "Textual"),
                ("工作目录", self.bridge.cwd()),
                ("模式", self._mode_name()),
            ]
            self._add_renderable(self._card("关于 Lix CLI", rows, _Theme.ACCENT, sep="  "))

        def _stats_cmd(self, args):
            """/stats [model|tools] —— 会话内用量统计"""
            which = (args or "").strip().lower()
            rows = []
            if which in ("", "model"):
                eng = getattr(self.cli, "current_engine", None)
                used = getattr(eng, "last_prompt_tokens", None)
                win = None
                try:
                    win = eng.context_window() if eng else None
                except Exception:
                    win = None
                rows.append(("本会话输入 token", str(used) if used else "尚未调用模型"))
                rows.append(("上下文窗口", str(win) if win else "-"))
                rows.append(("对话消息", f"{len(self.bridge.history())} 条"))
            if which in ("", "tools"):
                tools = self.bridge.tools()
                rows.append(("已加载工具", f"{len(tools)} 个"))
                rows.append(("工具调用", "见对话区的工具收据行"))
            if not rows:
                self._error("用法: /stats [model|tools]")
                return
            self._add_renderable(self._card("会话统计", rows, _Theme.ACCENT2, sep="  "))

        def _agents_cmd(self, args):
            """/agents —— 列出已加载的子代理"""
            mgr = getattr(self.cli, "agent_manager", None)
            defs = []
            try:
                defs = mgr.list() if mgr is not None else []
            except Exception:
                defs = []
            if not defs:
                self._system("没有已加载的子代理（在 agents/ 目录放 .md 定义即可）")
                return
            rows = [(getattr(d, "name", "?"), (getattr(d, "description", "") or "")[:50])
                    for d in defs]
            self._add_renderable(self._card(f"子代理（{len(rows)}）", rows, _Theme.SUCCESS))

        def _mcp_cmd(self, args):
            """/mcp —— 列出 MCP 服务器与桥接的工具"""
            mgr = getattr(self.cli, "liugin_manager", None)
            tools = []
            try:
                tools = mgr.get_mcp_tools() if hasattr(mgr, "get_mcp_tools") else []
            except Exception:
                tools = []
            if not tools:
                self._system("没有已连接的 MCP 服务器（在 config.json 的 mcpServers 段配置）")
                return
            rows = []
            for t in tools[:40]:
                name = t.get("name", "?") if isinstance(t, dict) else str(t)
                desc = (t.get("description", "") or "")[:46] if isinstance(t, dict) else ""
                rows.append((name, desc))
            self._add_renderable(self._card(f"MCP 工具（{len(rows)}）", rows, _Theme.ACCENT2))

        def _skills_cmd(self, args):
            """/skills —— 列出已加载的技能（来自技能目录的产物）"""
            mgr = getattr(self.cli, "liugin_manager", None)
            names = []
            for t in (getattr(mgr, "tools", None) or []):
                n = t.get("name", "") if isinstance(t, dict) else ""
                if n.startswith("skill_"):
                    names.append((n[len("skill_"):], (t.get("description", "") or "")[:46]))
            if not names:
                self._system("没有已加载的技能（把 SKILL.md 放进 skills/ 目录）")
                return
            self._add_renderable(self._card(f"技能（{len(names)}）", names, _Theme.SUCCESS))

        def _memory_cmd(self, args):
            """/memory [show|add <文本>|list]"""
            import os as _os
            parts = (args or "").strip().split(maxsplit=1)
            sub = parts[0].lower() if parts else "show"
            rest = parts[1].strip() if len(parts) > 1 else ""
            mem_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "memory")
            mem_file = _os.path.join(mem_dir, "MEMORY.md")
            if sub in ("show", ""):
                text = ""
                try:
                    if _os.path.exists(mem_file):
                        text = open(mem_file, encoding="utf-8").read()
                except Exception as e:
                    self._error(f"读取记忆失败: {e}")
                    return
                if not text.strip():
                    self._system("记忆为空。用 /memory add <文本> 写入")
                    return
                rows = [(ln.strip()[:60], "") for ln in text.splitlines() if ln.strip()][:20]
                self._add_renderable(self._card("记忆（MEMORY.md 前 20 行）", rows, _Theme.ACCENT))
                return
            if sub == "add":
                if not rest:
                    self._error("用法：/memory add <要记住的文本>")
                    return
                try:
                    _os.makedirs(mem_dir, exist_ok=True)
                    with open(mem_file, "a", encoding="utf-8") as f:
                        f.write(f"\n- {rest}\n")
                    self._ok(f"已写入记忆：{rest[:40]}")
                except Exception as e:
                    self._error(f"写入记忆失败: {e}")
                return
            if sub in ("list", "ls"):
                try:
                    files = _os.listdir(mem_dir) if _os.path.isdir(mem_dir) else []
                except Exception:
                    files = []
                if not files:
                    self._system("记忆目录为空")
                    return
                self._add_renderable(self._card("记忆文件", [(f, "") for f in files], _Theme.ACCENT2))
                return
            self._error("用法：/memory [show|add <文本>|list]")

        def _log_cmd(self):
            import os as _os
            try:
                from .config import log_file_path
                p = log_file_path()
            except Exception:
                p = _os.environ.get("LIX_LOG_FILE") or _os.path.join(
                    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                    "lix_cli.log")
            exists = _os.path.exists(p)
            size = f"{_os.path.getsize(p) / 1024:.0f} KB" if exists else "-"
            self._add_renderable(self._card("日志", [
                ("路径", p),
                ("状态", "存在" if exists else "尚未生成"),
                ("大小", size),
            ], _Theme.ACCENT2, sep="  "))

        def _copy_cmd(self, args):
            """/copy —— 复制最近一条 AI 回复到剪贴板"""
            text = ""
            try:
                for role, content in reversed(self.cli.shared_conversation_history):
                    if role == "assistant" and content:
                        text = content
                        break
            except Exception:
                text = ""
            if not text:
                self._error("没有可复制的回复")
                return
            try:
                import pyperclip
                pyperclip.copy(text)
                self._ok(f"已复制 {len(text)} 字符到剪贴板")
                return
            except Exception:
                pass
            try:
                self._add_renderable(self._card("最近一条回复（未装 pyperclip，手动复制）",
                                                [(ln.strip()[:60], "") for ln in text.splitlines()[:15]]))
            except Exception as e:
                self._error(f"复制失败: {e}")

        def _export_cmd(self, args):
            """/export [file|clipboard] —— 导出对话"""
            mode = (args or "file").strip().lower()
            history = []
            try:
                history = list(self.cli.shared_conversation_history)
            except Exception:
                history = []
            if not history:
                self._error("当前没有对话可导出")
                return
            lines = []
            for role, content in history:
                tag = "用户" if role == "user" else ("助手" if role == "assistant" else role)
                lines.append(f"## {tag}\n\n{content}\n")
            body = "\n".join(lines)
            if mode.startswith("clip"):
                try:
                    import pyperclip
                    pyperclip.copy(body)
                    self._ok(f"已复制对话（{len(history)} 条）到剪贴板")
                except Exception as e:
                    self._error(f"复制失败（需 pyperclip）: {e}")
                return
            import os as _os
            from datetime import datetime
            out = _os.path.join(self.bridge.cwd(), f"lix-chat-{datetime.now():%Y%m%d-%H%M%S}.md")
            try:
                with open(out, "w", encoding="utf-8") as f:
                    f.write(body)
                self._ok(f"已导出到 {out}")
            except Exception as e:
                self._error(f"导出失败: {e}")

        def _init_cmd(self):
            """/init —— 生成项目说明文件（对齐 iflow 的 IFLOW.md）"""
            import os as _os
            target = _os.path.join(self.bridge.cwd(), "LIX.md")
            if _os.path.exists(target):
                self._system(f"已存在 {target}，不覆盖")
                return
            content = (
                "# 项目约定（LIX.md）\n\n"
                "> 本文件由 `/init` 生成，Lix CLI 每次对话会读取它作为项目上下文。\n\n"
                "## 项目概览\n- 语言/框架：\n- 入口文件：\n- 运行方式：\n\n"
                "## 代码约定\n- 风格：\n- 测试：\n\n"
                "## 注意事项\n-\n"
            )
            try:
                with open(target, "w", encoding="utf-8") as f:
                    f.write(content)
                self._ok(f"已创建 {target}")
            except Exception as e:
                self._error(f"创建失败: {e}")

        def _run_shell(self, cmd):
            """`!命令` —— 跑 shell 并把输出贴回对话区"""
            import subprocess
            self._user_msg(f"!{cmd}")
            try:
                r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                   timeout=60, cwd=self.bridge.cwd())
                out = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
                out = out.rstrip()
                if out:
                    for line in out.splitlines()[:40]:
                        self._add(f"  {line}", "msg-dim")
                if r.returncode != 0:
                    self._error(f"退出码 {r.returncode}")
            except subprocess.TimeoutExpired:
                self._error("命令超时（60s）")
            except Exception as e:
                self._error(f"执行失败: {e}")

        # ── Plan 模式 / 会话 委派 ──

        def _tui_plan(self, args):
            args = (args or "").strip()
            if not args:
                # 无参 → 直接进模式选择器（设置类命令一律先给 TUI）
                self._open_mode_picker()
                return
            if args in ('off', 'exit', '退出', 'cancel'):
                self._set_plan_mode(False)
                self._system("已退出 PLAN 模式（计划未执行）")
                return
            self._set_plan_mode(True)
            try:
                from .notify_sound import play
                play("notify")   # 待你确认/批准 → 气泡音
            except Exception:
                pass
            if args:
                self._system(f"已进入 PLAN 模式，正在只读调研: {args}")
                self._user_msg(f"/plan {args}")
                self._show_thinking()
                self.is_generating = True
                self._update_status("思考中 (PLAN)...")
                self.run_worker(self._generate(args), exclusive=True)
            else:
                self._system("已进入 PLAN 模式。描述任务，AI 将只做只读调研并给出实施计划；/build 批准执行，/plan off 取消。")

        def _tui_build(self):
            if not self.bridge.plan_mode() and not self.bridge.current_plan().strip():
                self._system("当前不在 PLAN 模式，且无已生成的计划")
                return
            self._ok("已批准 PLAN，开始执行...")
            try:
                from .notify_sound import play
                play("special")   # 特殊节点：开工
            except Exception:
                pass
            self.is_generating = True
            self._show_thinking()
            self._update_status("执行 PLAN…")
            self.run_worker(self._run_build(), exclusive=True)

        async def _run_build(self):
            """真执行：委托 cli.handle_build_command（计划驱动 process_conversation 走工具链）"""
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.cli.handle_build_command)
            except Exception as e:
                self.call_after_refresh(self._error, str(e))
            finally:
                self.call_after_refresh(self._remove_thinking)
                self.is_generating = False
                self.call_after_refresh(self._sync_plan)
                self.call_after_refresh(self._update_sidebar)
                self.call_after_refresh(self._update_header)
                self.call_after_refresh(lambda: self._update_status("就绪"))

        def _tui_chat(self, args=""):
            """/chat 工作区选择器：列出 / 切换 / 新建（切换后文件树与会话列表跟随）。"""
            raw = (args or "").strip()
            if not raw:
                for line in self.cli.format_workspace_list():
                    self._system("  " + line)
                return
            path, err = self.cli.switch_workspace(raw)
            if err:
                self._error(err)
                return
            self._system(f"已切换工作区: {path}")
            self._system(f"会话库: {self.cli.chat_history_dir}")
            self.call_after_refresh(self._update_sidebar)
            self.call_after_refresh(self._update_header)
            try:
                self._tui_sessions()
            except Exception:
                pass

        def _tui_sessions(self):
            sessions = self.bridge.sessions()
            if not sessions:
                self._system("  无历史会话")
                return
            lines = ["  历史会话:"]
            for i, s in enumerate(sessions[:10], 1):
                title = (s.title or s.id)[:30]
                t = self._format_rel_time(s.updated_at)
                lines.append(f"  {i}. {title}  ({t})")
            self._system('\n'.join(lines))

        def _tui_session(self, args):
            args = (args or "").strip()
            if not args:
                self._tui_sessions()
                return
            if args == 'new':
                self.action_new_chat()
                return
            self._forward_to_cli(f"/resume {args}")

        def _tui_resume(self, args):
            self._forward_to_cli(f"/resume {args}")

        def _forward_to_cli(self, cmd: str):
            """把未知/委派命令交给 cli 完整路由（_handle_cli_command 真命令路由，
            不再走 process_conversation 把命令喂给 AI）；worker 线程执行，不阻塞 UI。"""
            self.is_generating = True
            self._update_status(f"执行 {cmd.split()[0]} …")
            self.run_worker(self._run_cli_command(cmd), exclusive=True)

        async def _run_cli_command(self, cmd: str):
            try:
                loop = asyncio.get_running_loop()
                import contextlib

                def _dispatch():
                    # CLI 侧处理器大量用 print()：在 TUI 里必须截流转到对话区
                    bridge = _StdoutBridge(self._tui_push)
                    try:
                        with contextlib.redirect_stdout(bridge):
                            fn = getattr(self.cli, '_handle_cli_command', None)
                            if fn is not None:
                                return bool(fn(cmd))
                            self.cli.process_conversation(cmd)
                            return True
                    finally:
                        bridge.flush()

                handled = await loop.run_in_executor(None, _dispatch)
                if not handled:
                    # cli 也没认出 → 与 CLI 行为一致，当作普通对话（同样截流）
                    def _fallback():
                        bridge = _StdoutBridge(self._tui_push)
                        try:
                            with contextlib.redirect_stdout(bridge):
                                self.cli.process_conversation(cmd)
                        finally:
                            bridge.flush()
                    await loop.run_in_executor(None, _fallback)
            except Exception as e:
                self.call_after_refresh(self._error, str(e))
            finally:
                self.is_generating = False
                self.call_after_refresh(self._sync_plan)
                self.call_after_refresh(self._update_sidebar)
                self.call_after_refresh(lambda: self._update_status("就绪"))

        def _set_plan_mode(self, on: bool):
            self.plan_mode = on
            try:
                self.cli.plan_mode = on
                if not on:
                    self.cli.current_plan = ""
            except Exception:
                pass
            self._update_sidebar()
            self._update_header()
            self._update_status("PLAN" if on else "就绪")

        def _sync_plan(self):
            """从 cli 同步 plan 状态到 TUI 反应变量。"""
            remote = self.bridge.plan_mode()
            if remote != self.plan_mode:
                self.plan_mode = remote
                self._update_sidebar()
                self._update_header()

        # ── AI 生成 ──

        async def _generate(self, user_input):
            import threading
            try:
                self.call_after_refresh(self._remove_thinking)
                self.call_after_refresh(self._show_typing_indicator)

                # 输出走持久桥 _tui_push；挂取消事件供 Esc 真取消（轮间生效）
                ev = threading.Event()
                self._cancel_event = ev
                self.cli._tui_cancel = ev

                # 引擎的思考内容接进对话区（浅色），否则会被 print 进黑洞
                try:
                    eng = getattr(self.cli, "current_engine", None)
                    if eng is not None:
                        eng.thinking_callback = self._tui_push_thinking
                        # 思考增量：流式模型边收边贴（走可折叠思考块）
                        eng.thinking_delta_callback = self._tui_thinking_delta
                        # 流式：引擎每收到一段增量就回调，这里贴成实时气泡
                        self._stream_widget = None
                        self._stream_buf = ""
                        self._think_widget = None
                        self._stream_discarded = False
                        eng.stream_callback = self._tui_stream_delta
                except Exception:
                    pass

                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(
                        None, self.cli.process_conversation, user_input
                    )
                finally:
                    # 流结束：让打字机气泡把剩余内容补完（不等它慢慢显示完，
                    # 直接一次补齐，避免用户看到半截正文停住）
                    try:
                        self.call_after_refresh(self._stream_finish)
                    except Exception:
                        pass
                    # PLAN 模式下把最后一条 assistant 回复同步为当前计划（否则 /build 无计划可执行）
                    try:
                        self.call_after_refresh(self._emit_speed_note)
                    except Exception:
                        pass
                    # 回答被 max_tokens 截断时给一行提示（独立于速度小结）
                    try:
                        self.call_after_refresh(self._emit_truncation_note)
                    except Exception:
                        pass
                    try:
                        self.cli._sync_current_plan()
                    except Exception:
                        pass
                    # 任务完成提示音（取消则不响）
                    try:
                        if not ev.is_set():
                            from .notify_sound import play
                            play("done")
                    except Exception:
                        pass
                    self.cli._tui_cancel = None
                    self._cancel_event = None

            except Exception as e:
                self.call_after_refresh(self._remove_typing_indicator)
                self.call_after_refresh(self._error, str(e))
            finally:
                self.call_after_refresh(self._remove_thinking)
                self.call_after_refresh(self._remove_typing_indicator)
                self.is_generating = False
                self.call_after_refresh(self._sync_plan)
                self.call_after_refresh(lambda: self._update_status("就绪"))
                self.call_after_refresh(self._update_sidebar)
                self.call_after_refresh(self._update_header)

        _ansi_pat = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

        def _tui_stream_delta(self, chunk):
            """引擎线程回调：把流式增量喂给打字机气泡（chunk=None 表示丢弃）"""
            # 到达时刻必须在引擎线程取：_apply 里是 UI 线程，
            # 同一轮多片会被批处理成同一时刻，速率就估不出来了。
            arrived_at = None
            if chunk is not None:
                import time as _time
                arrived_at = _time.monotonic()

            def _apply():
                if chunk is None:
                    self._stream_discard()
                    return
                # 标记：这一轮正文已经流式上屏了，收尾时不要再整段重发一遍
                self._stream_discarded = False
                try:
                    self.cli._stream_echoed = True
                except Exception:
                    pass
                self._stream_buf = getattr(self, "_stream_buf", "") + str(chunk)
                w = getattr(self, "_stream_widget", None)
                if w is None:
                    self._remove_typing_indicator()
                    self._remove_thinking()
                    w = TypewriterBubble(classes="msg-ai")
                    self._stream_widget = w
                    self._append(w)
                # 只喂增量，显示节奏交给气泡自己的定时器
                try:
                    w.feed(str(chunk), arrived_at)
                except Exception:
                    # 气泡不可用时退化为整段刷新（旧行为，至少不丢内容）
                    try:
                        w.update(self._stream_buf)
                    except Exception:
                        pass
                try:
                    self.query_one("#chat-scroll").scroll_end(animate=False)
                except Exception:
                    pass

            try:
                self.call_from_thread(_apply)
            except RuntimeError:
                try:
                    self.call_after_refresh(_apply)
                except Exception:
                    pass
            except Exception:
                pass

        def _stream_finish(self):
            """流结束：把打字机气泡里没显示完的内容一次补齐。

            本方法由 UI 线程的 call_after_refresh 调用（见 _generate 的 finally），
            而 feed 走的是 call_from_thread（引擎线程）——两者最终都排进同一个
            UI 消息队列，因此这里同步执行即可，不必再套一层调度：
            队列里排在前面的 feed 会先执行完，finish 再补齐，不会丢尾部文字。
            """
            w = getattr(self, "_stream_widget", None)
            if w is None:
                return
            try:
                w.finish()
            except Exception:
                pass

        def _stream_discard(self):
            """丢掉流式气泡（这一轮其实是工具调用，已流出的正文作废）"""
            w = getattr(self, "_stream_widget", None)
            self._stream_widget = None
            self._stream_buf = ""
            self._stream_discarded = True
            if w is not None:
                self._safe_unmount(w, "rm-stream")

        def _emit_speed_note(self):
            """一轮对话结束后留一行速度小结。

            只在真的流过正文时输出：最后一轮若是工具调用，正文已被作废，
            报这一轮的速度没有意义。token 数带 ≈ 表示按字符估算。
            """
            if getattr(self, "_stream_discarded", False):
                return
            try:
                eng = getattr(self.cli, "current_engine", None)
                snap = eng.speed_snapshot() if eng is not None else None
            except Exception:
                return
            if not snap or snap.get("tokens", 0) < 8:
                return
            mark = "" if snap.get("exact") else "~"
            parts = [f"用时 {snap['elapsed']:.1f}s"]
            if snap.get("ttft") is not None:
                parts.append(f"首字 {snap['ttft']:.2f}s")
            parts.append(f"输出 {mark}{snap['tokens']} tok")
            if snap.get("tps_avg"):
                parts.append(f"{mark}{snap['tps_avg']:.0f} tok/s")
            if snap.get("think_chars"):
                parts.append(f"含思考 {snap['think_chars']} 字")
            self._add("  ".join(parts), "msg-dim")

        def _emit_truncation_note(self):
            """回答被 max_tokens 截断时留一行提示。

            独立于速度小结：被截断的轮次常常正文极短（甚至为空），
            速度小结会因为 token 数不足而早退，提示必须能独立显示。
            """
            try:
                eng = getattr(self.cli, "current_engine", None)
                if eng is None:
                    return
                notice = eng.consume_truncation_notice()
            except Exception:
                return
            if notice:
                self._add("  ! " + notice, "msg-warn")

        def _tui_push_thinking(self, text):
            """整段思考（非流式模型 / 正文里剥出的  thinking…</think>）→ 灌进思考块"""
            if text:
                self._tui_thinking_delta(text)

        def _tui_thinking_delta(self, chunk):
            """引擎线程回调：思考增量（流式）→ 可折叠思考块实时追加。

            收起态下每片只改标题里的字数与末尾一句，所以「流」本身可见，
            又不会把整屏刷掉；用户点一下就地展开看全文。
            """
            def _apply():
                self._remove_typing_indicator()
                w = self._think_widget
                if w is None:
                    try:
                        w = ThinkingBlock()
                        self._think_widget = w
                        self._append(w)
                    except Exception:
                        return
                try:
                    w.append(chunk)
                except Exception:
                    pass
                try:
                    self.query_one("#chat-scroll").scroll_end(animate=False)
                except Exception:
                    pass
            try:
                self.call_from_thread(_apply)
            except RuntimeError:
                try:
                    self.call_after_refresh(_apply)
                except Exception:
                    pass
            except Exception:
                pass

        def _tui_push(self, msg):
            """线程安全输出桥：cli 任意线程（含孤儿生成线程）的输出 → TUI 渲染。
            持久挂载于 cli.tui_output_callback，任何 print/_output 都不会落到 stdout 花屏。"""
            text = self._ansi_pat.sub('', str(msg))

            def _apply():
                self._remove_typing_indicator()
                self._write_raw(text)

            try:
                self.call_from_thread(_apply)
            except RuntimeError:
                # 已在 UI 线程
                try:
                    self.call_after_refresh(_apply)
                except Exception:
                    pass

        def _write_raw(self, msg):
            # 判断仍看上游原始标记（emoji / 关键字），展示一律走净化后的文本，保证屏幕无 emoji。
            # 带 Rich 标记的行（code_editor 的 diff 输出等）先渲染标记，再兜底走净化。
            if "[/]" in msg or "[/ " in msg:
                if self._add_markup(msg):
                    return
            clean = _clean_display(msg).strip()
            if '✅' in msg or 'OK 工具' in msg:
                if self._tool_folded:
                    self._tool_row("工具", clean, ok=True)
                else:
                    t = Text("● ", style=_Theme.SUCCESS)
                    t.append(clean, style=_Theme.TOOL)
                    self._add(t, "msg-tool-ok")
            elif '❌' in msg or 'X 工具' in msg or '错误' in msg:
                if self._tool_folded:
                    self._tool_row("工具", clean, ok=False)
                else:
                    t = Text("x ", style=f"bold {_Theme.ERROR}")
                    t.append(clean, style=_Theme.ERROR)
                    self._add(t, "msg-tool-err")
            elif '🤖' in msg:
                # 流式已经把内容贴出来了：撤掉实时气泡，交给正式渲染（带 markdown/代码块）
                if getattr(self, "_stream_widget", None) is not None:
                    w = self._stream_widget
                    self._stream_widget = None
                    self._stream_buf = ""
                    self._safe_unmount(w, "rm-stream")
                self._ai_msg(msg.replace('🤖', '', 1).replace('(续)', '', 1).strip())
            elif '工具' in msg and ('调用' in msg or '执行' in msg):
                if self._tool_folded:
                    return  # 折叠模式下吞掉工具流水行，只留结果收据
                self._add(clean, "msg-tool-ok")
            else:
                self._add(clean, "msg-ai")

        # ── 动作 ──

        def action_clear(self):
            self.run_worker(self._clear_chat_area(), exclusive=True, group="clear-chat")

        async def _clear_chat_area(self):
            """安全清空消息区（await remove_children；未等待的移除会堵死消息泵）"""
            try:
                await self.query_one("#chat-scroll").remove_children()
            except Exception:
                pass
            self._enter_home()

        def action_new_chat(self):
            self.cli.shared_conversation_history.clear()
            self.action_clear()
            self._system("已开始新对话")

        def action_toggle_sidebar(self):
            """F1 呼出/收起侧栏：呼出时聚焦首个分节展示焦点态，收起后还原来源焦点。"""
            sidebar = self.query_one("#sidebar")
            if sidebar.has_class("visible"):
                sidebar.remove_class("visible")
                self.sidebar_visible = False
                restore = getattr(self, "_sidebar_return_focus", None)
                try:
                    if restore is not None and restore.is_mounted and restore.display:
                        restore.focus()
                    else:
                        self.query_one("#user-input").focus()
                except Exception:
                    pass
                self._sidebar_return_focus = None
                self.call_after_refresh(self._refresh_chrome)
            else:
                try:
                    self._sidebar_return_focus = self.focused
                except Exception:
                    self._sidebar_return_focus = None
                sidebar.add_class("visible")
                self.sidebar_visible = True
                self._update_sidebar()

                def _focus_first_section():
                    try:
                        self.query_one("#panel-sessions").focus()
                    except Exception:
                        pass
                    self._refresh_chrome()

                self.call_after_refresh(_focus_first_section)

        def action_toggle_plan(self):
            self._set_plan_mode(not self.plan_mode)
            self._system("PLAN 模式: " + ("开" if self.plan_mode else "关"))

        # ── 三模式环（iflow 同款：智能 → YOLO → 计划，shift+tab / alt+m）──

        MODE_SMART = "智能模式"
        MODE_YOLO = "YOLO模式"
        MODE_PLAN = "计划模式"

        def _mode_name(self) -> str:
            """当前生效模式名（计划 > YOLO > 智能）"""
            if self.bridge.plan_mode():
                return self.MODE_PLAN
            try:
                from .safety import get_safety, MODE_UNRESTRICTED
                if get_safety().mode == MODE_UNRESTRICTED:
                    return self.MODE_YOLO
            except Exception:
                pass
            return self.MODE_SMART

        def _set_mode(self, name: str):
            """切换到一个模式：计划模式复用 plan_mode；YOLO 用 safety 的无限制档"""
            try:
                from .safety import get_safety, MODE_UNRESTRICTED, MODE_NORMAL
                safety = get_safety()
            except Exception:
                safety = None
            if name == self.MODE_PLAN:
                if safety is not None:
                    safety.set_mode(MODE_NORMAL)
                self._set_plan_mode(True)
            elif name == self.MODE_YOLO:
                self._set_plan_mode(False)
                if safety is not None:
                    safety.set_mode(MODE_UNRESTRICTED)
            else:
                self._set_plan_mode(False)
                if safety is not None:
                    safety.set_mode(MODE_NORMAL)
            self._update_footer()

        def action_cycle_mode(self):
            """shift+tab / alt+m：在三个模式间循环（iflow 实测顺序）"""
            order = (self.MODE_SMART, self.MODE_YOLO, self.MODE_PLAN)
            cur = self._mode_name()
            try:
                nxt = order[(order.index(cur) + 1) % len(order)]
            except ValueError:
                nxt = order[0]
            self._set_mode(nxt)
            self._system(f"模式: {nxt}")

        def action_cancel(self):
            if self.is_generating:
                if self._cancel_event is not None:
                    self._cancel_event.set()
                self._remove_thinking()
                self._remove_typing_indicator()
                self._system("已取消（当前轮结束后停止，输出不入流）")
                self.is_generating = False

        # ── leader chord（opencode ctrl+x 前缀体系）──

        def action_leader(self):
            self._leader_pending = True
            self._update_status("ctrl+x: n新会话 c压缩 x导出 q退出 m模型 l会话 ?帮助 esc取消")

        def on_key(self, event):
            """chat 区聚焦时的 chord 键处理（输入框聚焦路径在 VimSendTextArea._on_key）"""
            if self._leader_pending:
                event.prevent_default()
                event.stop()
                self._leader_execute(event.key)

        def _leader_execute(self, key):
            self._leader_pending = False
            table = {
                'n': self.action_new_chat,
                'c': lambda: self._forward_to_cli('/compress'),
                'x': self._export_chat,
                'q': self.exit,
                'm': self.action_command_palette,
                'l': self._tui_sessions,
                '?': self._show_help,
            }
            fn = table.get(key)
            if fn is not None:
                fn()
            else:
                self._system(f"ctrl+x {key}: 未知 chord（n/c/x/q/m/l/?）")
            self._footer_left = "就绪"
            self._update_footer()

        def _export_chat(self):
            """ctrl+x x：导出当前对话为 Markdown"""
            try:
                os.makedirs("chat_history", exist_ok=True)
                from datetime import datetime
                path = os.path.join("chat_history", f"export_{datetime.now():%Y%m%d_%H%M%S}.md")
                lines = []
                for m in self.bridge.history():
                    if isinstance(m, dict):
                        lines.append(f"## {m.get('role', '?')}\n\n{m.get('content', '')}\n")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines))
                self._system(f"对话已导出: {os.path.abspath(path)}")
            except Exception as e:
                self._error(f"导出失败: {e}")

        # ── Vim 风格：聊天区滚动 / 聚焦切换 ──
        def _user_input(self):
            return self.query_one("#user-input")

        def _chat_scroll(self):
            return self.query_one("#chat-scroll")

        def action_toggle_focus(self):
            """Ctrl+Space：在输入框与聊天区之间切换焦点。"""
            ta = self._user_input()
            if ta.has_focus:
                self.screen.set_focus(None)
            else:
                ta.focus()
                if getattr(ta, "vim_enabled", False):
                    ta.vim.mode = "INSERT"
                self._update_vim_mode_display()

        def action_focus_insert(self):
            """i：输入框未聚焦时聚焦并进入 INSERT（模仿 vim 按 i 开始输入）。"""
            ta = self._user_input()
            if ta.has_focus:
                return
            ta.focus()
            if getattr(ta, "vim_enabled", False):
                ta.vim.mode = "INSERT"
            self._update_vim_mode_display()

        def _guard_chat(self):
            """聊天导航仅在输入框未聚焦时生效，避免与输入冲突。"""
            return self._user_input().has_focus

        def action_chat_down(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_relative(y=3)

        def action_chat_up(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_relative(y=-3)

        def action_chat_page_down(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_page_down()

        def action_chat_page_up(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_page_up()

        def action_chat_half_down(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_relative(y=20)

        def action_chat_half_up(self):
            if self._guard_chat():
                return
            self._chat_scroll().scroll_relative(y=-20)

        def _update_vim_mode_display(self):
            """输入行右侧显示当前 Vim 模式标签（紧凑反色徽章，不挤占输入宽度）。"""
            try:
                hint = self.query_one("#input-hint")
                ta = self._user_input()
            except Exception:
                return
            if not getattr(ta, "vim_enabled", False):
                hint.update(Text(" 输入 ", style=f"bold {_Theme.TEXT_DIM}"))
                return
            mode = getattr(getattr(ta, "vim", None), "mode", "INSERT")
            if mode == "INSERT":
                hint.update(Text(" INSERT ", style=f"bold {_Theme.BG} on {_Theme.BLUE}"))
            else:
                hint.update(Text(" NORMAL ", style=f"bold {_Theme.BG} on {_Theme.YELLOW}"))

        def _toggle_vim(self, args=""):
            """ /vim 无参 → 弹选择器；/vim on|off → 直接设定 """
            a = (args or "").strip().lower()
            if not a:
                self._open_vim_picker()
                return
            if a in ("on", "开", "1", "true", "yes"):
                self._set_vim(True)
                return
            if a in ("off", "关", "0", "false", "no"):
                self._set_vim(False)
                return
            ta = self._user_input()
            self._set_vim(not getattr(ta, "vim_enabled", True))

        def _toggle_sound(self, args=""):
            """ /sound 无参 → 弹选择器；/sound on|off → 直接设定 """
            a = (args or "").strip().lower()
            if not a:
                self._open_sound_picker()
                return
            if a in ("on", "开", "1", "true", "yes"):
                self._set_sound(True)
                return
            if a in ("off", "关", "0", "false", "no"):
                self._set_sound(False)
                return
            try:
                from .notify_sound import is_enabled
                self._set_sound(not is_enabled())
            except Exception as e:
                self._error(f"提示音设置失败: {e}")

        def _save_screenshot(self):
            """导出当前 TUI 屏幕截图（SVG）——AI 可据此自验实时渲染（/snapshot）"""
            import os
            out_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tui_snapshots"
            )
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, "live.svg")
            try:
                svg = self.export_screenshot()
                with open(path, "w", encoding="utf-8") as f:
                    f.write(svg)
                self._system(f"截图已保存: {path}")
            except Exception as e:
                self._error(f"截图失败: {e}")

else:
    # Textual 不可用时的占位类
    class LixTUI:
        """Textual 未安装时的占位类"""
        def __init__(self, *args, **kwargs):
            pass
        def run(self, *args, **kwargs):
            print("TUI 模式不可用：Textual 库未安装")
            print("请运行: pip install textual rich")
