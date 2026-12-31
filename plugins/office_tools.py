"""
通用办公与数据文件工具 - Word(.docx) / Excel(.xlsx) / CSV / JSON / JSONL / PDF 文本提取。

设计目标（通用 Agent 能力）：
1. 核心格式零第三方依赖：docx / xlsx / csv / json / jsonl 全部用标准库读写，
   在极简容器与未安装 Office/Python Office 库的用户机器上开箱即用。
2. 中文友好：CSV 写 UTF-8 BOM（Excel 双击不乱码），读自动兼容 UTF-8 BOM 与 GB18030。
3. 诚实不编造：PDF 优先用 pypdf（如已安装），stdlib 兜底只提简单文本流；
   提取不到真实文字时明确报错并给出安装命令，绝不返回虚构内容。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile
import zlib
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from skills.base import LiuginSkill, SkillResult

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

_BAD_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_xml(text) -> str:
    return _BAD_XML_CHARS.sub("", str(text if text is not None else ""))


def _col_letter(idx: int) -> str:
    s = ""
    idx += 1
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        s = chr(65 + rem) + s
    return s


def _col_index(cell_ref: str) -> int | None:
    m = re.match(r"([A-Za-z]+)", cell_ref or "")
    if not m:
        return None
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _read_text_with_fallback(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _normalize_table_rows(data):
    """把 list[list] 或 list[dict] 规整成二维表（list of rows）。dict 列表自动补表头。"""
    if not isinstance(data, list) or not data:
        return []
    if isinstance(data[0], dict):
        headers: list[str] = []
        for item in data:
            for k in item.keys():
                if str(k) not in headers:
                    headers.append(str(k))
        out = [headers]
        for item in data:
            out.append([item.get(h, "") for h in headers])
        return out
    out = []
    for row in data:
        if isinstance(row, (list, tuple)):
            out.append(list(row))
        else:
            out.append([row])
    return out


def _to_markdown_table(rows, max_rows=50) -> str:
    if not rows:
        return "（空表，0 行）"
    preview = rows[:max_rows]
    width = max((len(r) for r in preview), default=1)

    def fmt_row(r):
        cells = []
        for i in range(width):
            v = r[i] if i < len(r) else ""
            cells.append(str("" if v is None else v).replace("|", "\\|").replace("\n", " "))
        return "| " + " | ".join(cells) + " |"

    lines = [fmt_row(preview[0])]
    if len(preview) > 1:
        lines.append("| " + " | ".join(["---"] * width) + " |")
        for r in preview[1:]:
            lines.append(fmt_row(r))
    elif len(rows) == 1:
        lines.append("| " + " | ".join(["---"] * width) + " |")
    return "\n".join(lines)


class Liugin(LiuginSkill):
    """通用办公与数据文件工具（Word/Excel/CSV/JSON/PDF 文本）"""

    def __init__(self):
        super().__init__()
        self.name = "office_tools"
        self.description = (
            "通用办公与数据文件工具 - 读写 Word(.docx)/Excel(.xlsx)/CSV/JSON/JSONL，"
            "表格统计(stats)与条件筛选(query)，PDF 文本提取；核心格式纯本地零依赖读写"
        )
        self.tags = ["office", "docx", "word", "xlsx", "excel", "csv", "pdf", "表格", "文档", "数据", "统计", "报表"]
        self.usage = """office_tools 用法（operation 参数）：
- read: {"operation":"read","input":"报表.xlsx","sheet":"Sheet1","start_row":1,"limit":50}
- read docx/pdf: {"operation":"read","input":"说明.docx"}
- write csv/xlsx: {"operation":"write","output":"结果.xlsx","rows":[{"姓名":"张三","分数":90},{"姓名":"李四","分数":85}]}
- write docx: {"operation":"write","output":"报告.docx","content":"# 周报\\n本周完成事项：..."}
- stats: {"operation":"stats","input":"数据.csv"}
- query: {"operation":"query","input":"数据.xlsx","columns":["姓名","分数"],"where":{"column":"分数","op":">=","value":80},"limit":20}"""

    @property
    def input_schema(self):
        return {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["read", "write", "stats", "query"],
                    "description": "read=读取文档/表格内容 / write=生成或写出文件 / stats=数值列汇总统计 / query=筛选并投影列",
                },
                "input": {"type": "string", "description": "源文件路径（read/stats/query 必填；别名 path）"},
                "output": {"type": "string", "description": "目标输出文件路径（write 必填，支持 .docx/.xlsx/.csv/.json/.md/.txt）"},
                "rows": {
                    "type": "array",
                    "description": "表格行数据：二维数组 [[...],...] 或对象数组 [{\"列名\":值},...]（write 表格时与 content 二选一）",
                },
                "sheets": {
                    "type": "object",
                    "description": "多工作表数据 {表名: rows}（write .xlsx 可选，优先于 rows）",
                },
                "sheet": {"type": "string", "description": "工作表名称或序号（1 起），read/stats/query 读 xlsx 时用，默认第一个"},
                "content": {"type": "string", "description": "文本内容（write docx/md/txt/json 用；docx 支持 # 标题与 - 列表）"},
                "start_row": {"type": "integer", "description": "起始数据行（从 1 起，read 分页用，默认 1）"},
                "limit": {"type": "integer", "description": "最多返回行数（read/query 默认 50）"},
                "columns": {"type": "array", "description": "只返回指定列名列表（query 用）"},
                "where": {
                    "type": "object",
                    "description": "筛选条件对象：{\"column\":\"分数\",\"op\":\">=\",\"value\":80}；op 支持 == != > >= < <= contains",
                },
            },
            "required": ["operation"],
        }

    # ── 入口与参数兼容 ──

    def execute(self, **kwargs) -> SkillResult:
        op = str(kwargs.get("operation", "") or "").strip().lower()
        if not op:
            return SkillResult(success=False, error="缺少参数: operation", error_code=101)
        handlers = {
            "read": self._op_read,
            "write": self._op_write,
            "stats": self._op_stats,
            "query": self._op_query,
        }
        if op not in handlers:
            return SkillResult(success=False, error=f"不支持的操作 '{op}'。支持: read, write, stats, query", error_code=101)
        try:
            return handlers[op](kwargs)
        except FileNotFoundError as e:
            return SkillResult(success=False, error=f"文件不存在: {e.filename or e}", error_code=201)
        except zipfile.BadZipFile:
            return SkillResult(success=False, error="文件不是有效的 Office OOXML 压缩包（若后缀是 .doc/.xls 旧格式，请先另存为 .docx/.xlsx）", error_code=202)
        except ET.ParseError as e:
            return SkillResult(success=False, error=f"XML 解析失败（文件可能损坏）: {e}", error_code=202)
        except Exception as e:
            return SkillResult(success=False, error=f"office_tools 处理失败: {type(e).__name__}: {e}", error_code=301)

    @staticmethod
    def _src_path(kwargs) -> str:
        return str(kwargs.get("input") or kwargs.get("path") or kwargs.get("file_path") or "").strip()

    def _load_grid(self, path: str, sheet=None):
        """按扩展名返回 (headers, data_rows, sheet_names)。headers 取首行字符串。"""
        ext = os.path.splitext(path)[1].lower()
        if ext == ".csv" or ext == ".tsv":
            delim = "\t" if ext == ".tsv" else ","
            text = _read_text_with_fallback(path)
            rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(str(c).strip() for c in r)]
            names = [os.path.basename(path)]
        elif ext == ".xlsx":
            all_sheets = self._read_xlsx(path)
            names = [n for n, _ in all_sheets]
            rows = self._pick_sheet(all_sheets, sheet)
        else:
            raise ValueError(f"表格统计/筛选仅支持 .csv/.tsv/.xlsx，收到 {ext}")
        if not rows:
            return [], [], names
        headers = [str(h).strip() if str(h).strip() else f"col{i + 1}" for i, h in enumerate(rows[0])]
        return headers, rows[1:], names

    @staticmethod
    def _pick_sheet(all_sheets, sheet):
        if not all_sheets:
            return []
        if sheet is None or str(sheet).strip() == "":
            return all_sheets[0][1]
        s = str(sheet).strip()
        for name, rows in all_sheets:
            if name == s:
                return rows
        if s.isdigit():
            idx = int(s) - 1
            if 0 <= idx < len(all_sheets):
                return all_sheets[idx][1]
        raise ValueError(f"找不到工作表 '{s}'，可用工作表: {[n for n, _ in all_sheets]}")

    # ── read / stats / query ──

    def _op_read(self, kwargs) -> SkillResult:
        path = self._src_path(kwargs)
        if not path:
            return SkillResult(success=False, error="read 需要 input（文件路径）", error_code=101)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        ext = os.path.splitext(path)[1].lower()
        limit = int(kwargs.get("limit") or 50)
        start = max(1, int(kwargs.get("start_row") or 1))

        if ext == ".docx":
            text = self._read_docx(path)
            return SkillResult(success=True, message=f"已读取 Word 文档 {path}（约 {len(text)} 字符）：\n\n{text}")
        if ext == ".pdf":
            text, note = self._read_pdf(path)
            if not text.strip():
                return SkillResult(
                    success=False,
                    error="未能从该 PDF 提取到可读文本（可能是扫描件或 CID 字体编码）。"
                          "可在 cmd_executor 中执行 `pip install pypdf` 后重试，或先做 OCR。",
                    error_code=202,
                )
            return SkillResult(success=True, message=f"已读取 PDF {path}{note}：\n\n{text}")
        if ext in (".csv", ".tsv", ".xlsx"):
            headers, data_rows, names = self._load_grid(path, kwargs.get("sheet"))
            total = len(data_rows)
            chunk = data_rows[start - 1: start - 1 + limit]
            table_md = _to_markdown_table([headers] + chunk, max_rows=limit + 1)
            extra = ""
            if ext == ".xlsx":
                extra = f"，工作表 {names}（当前 '{kwargs.get('sheet') or names[0]}'）"
            msg = (f"文件 {path}{extra}：数据共 {total} 行 × {len(headers)} 列，"
                   f"显示第 {start}~{min(start - 1 + len(chunk), total)} 行：\n\n{table_md}")
            return SkillResult(success=True, message=msg)
        if ext in (".json", ".jsonl", ".txt", ".md"):
            text = _read_text_with_fallback(path)
            lines = text.splitlines()
            if ext == ".jsonl":
                chunk = lines[start - 1: start - 1 + limit]
                msg = (f"JSONL 文件 {path}：共 {len(lines)} 行，显示第 {start}~{min(start - 1 + len(chunk), len(lines))} 行：\n\n"
                       + "\n".join(chunk))
            else:
                msg = f"文件 {path}（{len(text)} 字符）：\n\n{text[:60000]}"
            return SkillResult(success=True, message=msg)
        return SkillResult(
            success=False,
            error=f"暂不支持扩展名 {ext}（支持 .docx/.xlsx/.csv/.tsv/.json/.jsonl/.txt/.md/.pdf）。可用 file_manager 读文本或用 cmd_executor 写脚本处理。",
            error_code=101,
        )

    def _op_stats(self, kwargs) -> SkillResult:
        path = self._src_path(kwargs)
        if not path:
            return SkillResult(success=False, error="stats 需要 input", error_code=101)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        headers, rows, names = self._load_grid(path, kwargs.get("sheet"))
        if not headers:
            return SkillResult(success=True, message=f"文件 {path} 为空表。")
        cols = list(zip(*rows)) if rows else [()] * len(headers)
        out = [f"统计摘要 {path}（工作表 {names}）：共 {len(rows)} 条数据，{len(headers)} 列。", ""]
        for idx, h in enumerate(headers):
            vals = list(cols[idx]) if idx < len(cols) else []
            nums = []
            for v in vals:
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    nums.append(float(v))
                elif isinstance(v, str) and v.strip():
                    try:
                        nums.append(float(v.replace(",", "")))
                    except ValueError:
                        pass
            non_empty = sum(1 for v in vals if v not in (None, ""))
            if nums and len(nums) >= max(1, non_empty // 2):
                out.append(f"- {h}: 数值有效 {len(nums)}/{len(rows)}，sum={sum(nums):.4g}，mean={sum(nums)/len(nums):.4g}，"
                           f"min={min(nums):.4g}，max={max(nums):.4g}")
            else:
                distinct = len({str(v) for v in vals if v not in (None, "")})
                out.append(f"- {h}: 非空 {non_empty}/{len(rows)}，去重后 {distinct} 种取值")
        return SkillResult(success=True, message="\n".join(out))

    def _op_query(self, kwargs) -> SkillResult:
        path = self._src_path(kwargs)
        if not path:
            return SkillResult(success=False, error="query 需要 input", error_code=101)
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        headers, rows, _ = self._load_grid(path, kwargs.get("sheet"))
        where = kwargs.get("where")
        limit = min(200, int(kwargs.get("limit") or 50))
        col_sel = kwargs.get("columns")

        out_headers = headers
        keep_idx = list(range(len(headers)))
        if col_sel:
            if not isinstance(col_sel, list):
                return SkillResult(success=False, error="columns 必须是列名数组", error_code=101)
            missing = [c for c in col_sel if str(c) not in headers]
            if missing:
                return SkillResult(success=False, error=f"列名不存在: {missing}（实际列: {headers}）", error_code=101)
            keep_idx = [headers.index(str(c)) for c in col_sel]
            out_headers = [headers[i] for i in keep_idx]

        def match(row) -> bool:
            if not where:
                return True
            col = str(where.get("column") or where.get("col") or "")
            op_name = str(where.get("op") or "==")
            target = where.get("value")
            if col not in headers:
                raise ValueError(f"where.column 不存在: {col}（实际列: {headers}）")
            v = row[headers.index(col)] if headers.index(col) < len(row) else None
            if op_name == "contains":
                return str(target) in str(v or "")
            try:
                fv, ft = float(v), float(target)
            except (TypeError, ValueError):
                fv, ft = None, None
            a, b = (fv, ft) if (fv is not None and ft is not None and op_name not in ("==", "!=")) else (v, target)
            try:
                if op_name in ("==", "="):
                    return a == b or str(v) == str(target)
                if op_name in ("!=", "<>"):
                    return a != b
                if op_name == ">":
                    return a is not None and a > b
                if op_name == ">=":
                    return a is not None and a >= b
                if op_name == "<":
                    return a is not None and a < b
                if op_name == "<=":
                    return a is not None and a <= b
            except TypeError:
                return False
            raise ValueError(f"不支持的比较符: {op_name}")

        matched_rows = [[r[i] if i < len(r) else "" for i in keep_idx] for r in rows if match(r)]
        md = _to_markdown_table([out_headers] + matched_rows[:limit], max_rows=limit + 1)
        return SkillResult(
            success=True,
            message=f"筛选命中 {len(matched_rows)} 行（共 {len(rows)} 行），显示前 {min(limit, len(matched_rows))} 行：\n\n{md}",
        )

    # ── write ──

    def _op_write(self, kwargs) -> SkillResult:
        out = str(kwargs.get("output") or kwargs.get("output_path") or "").strip()
        if not out:
            # 允许只传 input 当目标路径（未显式给 output 时）
            src = self._src_path(kwargs)
            if src and (kwargs.get("rows") is not None or kwargs.get("content") is not None):
                out = src
        if not out:
            return SkillResult(success=False, error="write 需要 output（目标文件路径，如 结果.xlsx）", error_code=101)
        ext = os.path.splitext(out)[1].lower()
        parent = os.path.dirname(os.path.abspath(out))
        os.makedirs(parent, exist_ok=True)

        if ext == ".xlsx":
            sheets = kwargs.get("sheets")
            if isinstance(sheets, dict) and sheets:
                norm = {str(k): _normalize_table_rows(v) for k, v in sheets.items()}
            else:
                rows = _normalize_table_rows(kwargs.get("rows"))
                if not rows:
                    return SkillResult(success=False, error="write .xlsx 需要 rows（二维数组或对象数组）或 sheets", error_code=101)
                norm = {str(kwargs.get("sheet") or "Sheet1"): rows}
            self._write_xlsx(out, norm)
            return SkillResult(success=True, message=f"已生成 Excel 文件 {out}（工作表: {list(norm.keys())}）")

        if ext == ".csv":
            rows = _normalize_table_rows(kwargs.get("rows"))
            if not rows:
                return SkillResult(success=False, error="write .csv 需要 rows（二维数组或对象数组）", error_code=101)
            with open(out, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                for r in rows:
                    w.writerow(["" if c is None else c for c in r])
            return SkillResult(success=True, message=f"已生成 CSV 文件 {out}（共 {len(rows)} 行，UTF-8 BOM 编码）")

        if ext == ".docx":
            rows = _normalize_table_rows(kwargs.get("rows")) if kwargs.get("rows") is not None else None
            content = kwargs.get("content")
            if not rows and not content:
                return SkillResult(success=False, error="write .docx 需要 content（文本）或 rows（表格）", error_code=101)
            self._write_docx(out, content or "", rows)
            return SkillResult(success=True, message=f"已生成 Word 文档 {out}")

        if ext in (".json", ".jsonl", ".txt", ".md"):
            content = kwargs.get("content")
            if content is None and kwargs.get("rows") is not None:
                content = json.dumps(kwargs["rows"], ensure_ascii=False, indent=2)
            if content is None:
                return SkillResult(success=False, error=f"write {ext} 需要 content（或 rows）", error_code=101)
            if ext == ".json" and not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False, indent=2)
            with open(out, "w", encoding="utf-8") as f:
                f.write(str(content))
            return SkillResult(success=True, message=f"已写入文件 {out}（{len(str(content))} 字符）")

        return SkillResult(success=False, error=f"write 不支持扩展名 {ext}（支持 .docx/.xlsx/.csv/.json/.jsonl/.txt/.md）", error_code=101)

    # ── docx 读写（纯 stdlib OOXML）──

    @staticmethod
    def _run_xml(text: str) -> str:
        return f'<w:r><w:t xml:space="preserve">{escape(_clean_xml(text))}</w:t></w:r>'

    def _write_docx(self, path: str, content: str, rows) -> None:
        body_parts = []
        for line in (content or "").splitlines():
            stripped = line.rstrip()
            m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if m:
                level = min(3, len(m.group(1)))
                body_parts.append(
                    f'<w:p><w:pPr><w:pStyle w:val="Heading{level}"/></w:pPr>{self._run_xml(m.group(2))}</w:p>'
                )
            elif stripped.startswith("- "):
                body_parts.append(f"<w:p>{self._run_xml('• ' + stripped[2:])}</w:p>")
            elif stripped == "":
                body_parts.append("<w:p/>")
            else:
                body_parts.append(f"<w:p>{self._run_xml(stripped)}</w:p>")

        if rows:
            tbl_rows = []
            for ri, r in enumerate(rows):
                cells = []
                for c in r:
                    txt = escape(_clean_xml(c))
                    rpr = "<w:rPr><w:b/></w:rPr>" if ri == 0 else ""
                    cell_inner = f'<w:r>{rpr}<w:t xml:space="preserve">{txt}</w:t></w:r>'
                    cells.append(f"<w:tc><w:p>{cell_inner}</w:p></w:tc>")
                tbl_rows.append("<w:tr>" + "".join(cells) + "</w:tr>")
            borders = (
                '<w:tblPr><w:tblBorders>'
                '<w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                '<w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                '<w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
                "</w:tblBorders></w:tblPr>"
            )
            body_parts.append("<w:tbl>" + borders + "".join(tbl_rows) + "</w:tbl>")

        document = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{"".join(body_parts)}'
            '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr></w:body></w:document>'
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            "</Types>"
        )
        rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        )
        doc_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        )
        styles = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
            + "".join(
                f'<w:style w:type="paragraph" w:styleId="Heading{i}"><w:name w:val="heading {i}"/><w:basedOn w:val="Normal"/>'
                f'<w:pPr><w:outlineLvl w:val="{i - 1}"/></w:pPr><w:rPr><w:b/><w:sz w:val="{32 - (i - 1) * 4}"/></w:rPr></w:style>'
                for i in (1, 2, 3)
            )
            + "</w:styles>"
        )
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", rels)
            zf.writestr("word/document.xml", document)
            zf.writestr("word/_rels/document.xml.rels", doc_rels)
            zf.writestr("word/styles.xml", styles)

    @staticmethod
    def _para_text(p_el) -> str:
        parts = []
        for el in p_el.iter():
            tag = el.tag
            if tag == W_NS + "t" and el.text:
                parts.append(el.text)
            elif tag == W_NS + "tab":
                parts.append("\t")
            elif tag in (W_NS + "br", W_NS + "cr"):
                parts.append("\n")
        return "".join(parts).strip()

    def _read_docx(self, path: str) -> str:
        with zipfile.ZipFile(path) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        body = root.find(W_NS + "body")
        out = []
        container = body if body is not None else root
        for child in list(container):
            if child.tag == W_NS + "p":
                t = self._para_text(child)
                if t:
                    out.append(t)
            elif child.tag == W_NS + "tbl":
                rows = []
                for tr in child.findall(W_NS + "tr"):
                    row = []
                    for tc in tr.findall(W_NS + "tc"):
                        ps = [self._para_text(p) for p in tc.findall(W_NS + "p")]
                        row.append(" ".join(x for x in ps if x))
                    rows.append(row)
                if rows:
                    out.append(_to_markdown_table(rows, max_rows=max(len(rows), 1)))
        return "\n\n".join(out)

    # ── xlsx 读写（纯 stdlib OOXML，inlineStr 免 sharedStrings）──

    @staticmethod
    def _cell_xml(ref: str, val) -> str:
        if val is None or val == "":
            return ""
        if isinstance(val, bool):
            return f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>'
        if isinstance(val, (int, float)):
            return f'<c r="{ref}" t="n"><v>{val}</v></c>'
        txt = escape(_clean_xml(val))
        return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{txt}</t></is></c>'

    def _write_xlsx(self, path: str, sheets: dict) -> None:
        names = list(sheets.keys())
        sheet_overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(names) + 1)
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{sheet_overrides}"
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>"
        )
        rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        wb_sheets = "".join(
            f'<sheet name="{escape(_clean_xml(n))}" sheetId="{i}" r:id="rId{i}"/>'
            for i, n in enumerate(names, 1)
        )
        workbook = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{wb_sheets}</sheets></workbook>"
        )
        wb_rels_items = "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(names) + 1)
        )
        wb_rels_items += (
            f'<Relationship Id="rId{len(names) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{wb_rels_items}</Relationships>'
        )
        styles = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
            "</styleSheet>"
        )

        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", rels)
            zf.writestr("xl/workbook.xml", workbook)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            zf.writestr("xl/styles.xml", styles)
            for idx, (name, rows) in enumerate(sheets.items(), 1):
                row_xml = []
                for r_idx, row in enumerate(rows, 1):
                    cells = []
                    for c_idx, val in enumerate(row):
                        ref = f"{_col_letter(c_idx)}{r_idx}"
                        x = self._cell_xml(ref, val)
                        if x:
                            cells.append(x)
                    row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
                sheet_xml = (
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                    f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
                )
                zf.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml)

    def _read_xlsx(self, path: str):
        with zipfile.ZipFile(path) as zf:
            shared = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.findall(S_NS + "si"):
                    shared.append("".join(t.text or "" for t in si.iter(S_NS + "t")))

            rels_map = {}
            if "xl/_rels/workbook.xml.rels" in zf.namelist():
                rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rels_root:
                    target = rel.attrib.get("Target", "")
                    if target.startswith("/"):
                        norm = target.lstrip("/")
                    else:
                        norm = "xl/" + target.lstrip("./")
                    rels_map[rel.attrib.get("Id")] = norm.replace("xl/xl/", "xl/")

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            result = []
            for idx, sh in enumerate(wb_root.iter(S_NS + "sheet"), 1):
                name = sh.attrib.get("name", f"Sheet{idx}")
                rid = sh.attrib.get(R_NS + "id")
                target = rels_map.get(rid) or f"xl/worksheets/sheet{idx}.xml"
                if target not in zf.namelist():
                    continue
                s_root = ET.fromstring(zf.read(target))
                rows = []
                for row_el in s_root.iter(S_NS + "row"):
                    row_vals = []
                    next_col = 0
                    for c in row_el.findall(S_NS + "c"):
                        ci = _col_index(c.attrib.get("r", ""))
                        if ci is None:
                            ci = next_col
                        while len(row_vals) < ci:
                            row_vals.append("")
                        ctype = c.attrib.get("t", "n")
                        val = None
                        if ctype == "inlineStr":
                            is_el = c.find(S_NS + "is")
                            val = "".join(t.text or "" for t in is_el.iter(S_NS + "t")) if is_el is not None else ""
                        else:
                            v_el = c.find(S_NS + "v")
                            raw = v_el.text if (v_el is not None and v_el.text is not None) else ""
                            if ctype == "s":
                                try:
                                    val = shared[int(raw)]
                                except (ValueError, IndexError):
                                    val = raw
                            elif ctype == "b":
                                val = True if raw == "1" else False
                            elif ctype in ("str", "e"):
                                val = raw
                            else:
                                if raw == "":
                                    val = ""
                                else:
                                    try:
                                        fnum = float(raw)
                                        val = int(fnum) if fnum.is_integer() and "." not in raw and "e" not in raw.lower() else fnum
                                    except ValueError:
                                        val = raw
                        row_vals.append(val)
                        next_col = ci + 1
                    rows.append(row_vals)
                result.append((name, rows))
            return result

    # ── pdf 文本提取（pypdf 优先，stdlib 简单流兜底）──

    def _read_pdf(self, path: str):
        try:
            import pypdf  # type: ignore
            reader = pypdf.PdfReader(path)
            parts = []
            for i, page in enumerate(reader.pages):
                parts.append(page.extract_text() or "")
            return "\n\n".join(parts), f"（pypdf 共 {len(reader.pages)} 页）"
        except ImportError:
            pass
        except Exception:
            # pypdf 解析失败时继续尝试 stdlib 简单流
            pass

        raw = open(path, "rb").read()
        texts = []
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.S):
            data = m.group(1)
            try:
                data = zlib.decompress(data)
            except Exception:
                pass
            if b"BT" not in data:
                continue
            texts.extend(self._extract_pdf_literal_strings(data))
        joined = "\n".join(t for t in texts if t.strip())
        note = "（stdlib 基础文本流提取；复杂排版 PDF 建议安装 pypdf）" if joined else ""
        return joined, note

    @staticmethod
    def _extract_pdf_literal_strings(data: bytes):
        out = []
        # 提取 ( ... ) 字面字符串（处理转义括号）
        for m in re.finditer(rb"\((?:\\.|[^\\()])*\)\s*(?:Tj|')", data):
            s = m.group(0).split(b")")[0] + b")"
            s = s[1:-1]
            s = s.replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
            try:
                out.append(s.decode("utf-8"))
            except UnicodeDecodeError:
                out.append(s.decode("latin-1", errors="ignore"))
        for arr in re.finditer(rb"\[(.*?)\]\s*TJ", data, re.S):
            segs = re.findall(rb"\((?:\\.|[^\\()])*\)", arr.group(1))
            line = "".join(x[1:-1].decode("latin-1", errors="ignore") for x in segs)
            if line.strip():
                out.append(line)
        return out
