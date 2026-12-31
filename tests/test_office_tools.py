"""office_tools 通用办公/数据插件单元测试（纯 stdlib，无外部网络、无第三方依赖）。"""
import os
import zipfile
import zlib
from xml.etree import ElementTree as ET

import pytest

from plugins.office_tools import Liugin
from lix_core.safety import plan_is_write_operation


@pytest.fixture()
def plugin():
    return Liugin()


def test_docx_text_roundtrip(tmp_path, plugin):
    out = str(tmp_path / "报告.docx")
    content = "# 季度总结\n## 一、进展\n完成 A & B 模块（含 <标签> \"引号\"）\n- 上线新功能\n- 修复问题\n\n结束语"
    r = plugin.execute(operation="write", output=out, content=content)
    assert r.success is True, r.error
    # 校验 zip 与内部 XML 全部合法
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "_rels/.rels", "word/document.xml", "word/styles.xml"} <= names
        for n in names:
            if n.endswith(".xml") or n.endswith(".rels"):
                ET.fromstring(zf.read(n))
    rr = plugin.execute(operation="read", input=out)
    assert rr.success is True
    for needle in ("季度总结", "一、进展", "完成 A & B 模块（含 <标签> \"引号\"）", "• 上线新功能", "结束语"):
        assert needle in rr.message, needle


def test_docx_table_from_dicts(tmp_path, plugin):
    out = str(tmp_path / "table.docx")
    rows = [{"姓名": "张三", "分数": 95}, {"姓名": "李四", "分数": 88}]
    assert plugin.execute(operation="write", output=out, rows=rows).success is True
    rr = plugin.execute(operation="read", input=out)
    assert rr.success is True
    assert "姓名" in rr.message and "张三" in rr.message and "88" in rr.message and "|" in rr.message


def test_xlsx_multi_sheet_and_types_roundtrip(tmp_path, plugin):
    out = str(tmp_path / "数据.xlsx")
    sheets = {
        "汇总": [
            {"名称": "苹果|香蕉", "数量": 10, "单价": 3.5, "现货": True, "备注": None},
            {"名称": "中文测试", "数量": 0, "单价": -1.25, "现货": False, "备注": "长\n文本"},
        ],
        "明细": [["id", "值"], [1, "a"], [2, "b"], [3, "c"]],
    }
    r = plugin.execute(operation="write", output=out, sheets=sheets)
    assert r.success is True, r.error

    headers, data_rows, names = plugin._load_grid(out, "明细")
    assert names == ["汇总", "明细"]
    assert headers == ["id", "值"] and data_rows == [[1, "a"], [2, "b"], [3, "c"]]

    # 按序号选第二个 sheet
    headers2, rows2, _ = plugin._load_grid(out, "2")
    assert headers2 == ["id", "值"] and len(rows2) == 3

    # 默认第一个 sheet + 读回含竖线与换行的字符串
    rr = plugin.execute(operation="read", input=out, limit=10)
    assert rr.success is True
    assert "苹果\\|香蕉" in rr.message or "苹果" in rr.message
    assert "3.5" in rr.message or "3.5" in str(rows2)

    # 工作表不存在时返回清晰失败而不是崩溃
    bad = plugin.execute(operation="read", input=out, sheet="不存在表")
    assert bad.success is False and "可用工作表" in bad.error


def test_xlsx_sparse_and_shared_strings_reader(tmp_path):
    """模拟 Excel 真实产物：sharedStrings 表 + 稀疏单元格引用（缺 B 列、直接跳到 C 列）。"""
    p = str(tmp_path / "excel_like.xlsx")
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    wb = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    sst = (
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="3" uniqueCount="3">'
        "<si><t>列甲</t></si><si><t>列乙</t></si><si><r><t>富</t></r><r><t>文本</t></r></si></sst>"
    )
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row>'
        '<row r="2"><c r="A2" t="n"><v>42</v></c><c r="C2" t="str"><v>直接字符串</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(p, "w") as zf:
        for name, data in (("[Content_Types].xml", content_types), ("_rels/.rels", rels),
                           ("xl/workbook.xml", wb), ("xl/_rels/workbook.xml.rels", wb_rels),
                           ("xl/sharedStrings.xml", sst), ("xl/worksheets/sheet1.xml", sheet)):
            zf.writestr(name, data)

    headers, rows, _ = Liugin()._load_grid(p)
    assert headers == ["列甲", "列乙", "富文本"]
    assert rows == [[42, "", "直接字符串"]]


def test_csv_utf8_bom_and_gbk_compat(tmp_path, plugin):
    out = str(tmp_path / "中文表.csv")
    rows = [{"城市": "北京", "气温": 5}, {"城市": "上海", "气温": 12}]
    assert plugin.execute(operation="write", output=out, rows=rows).success is True
    raw = open(out, "rb").read()
    assert raw.startswith(b"\xef\xbb\xbf"), "CSV 应写 UTF-8 BOM 方便 Excel 双击打开不乱码"
    headers, data_rows, _ = plugin._load_grid(out)
    assert headers == ["城市", "气温"]
    assert data_rows == [["北京", "5"], ["上海", "12"]]

    # 模拟国内旧系统 GBK CSV（无 BOM）
    gbk_path = tmp_path / "旧表.csv"
    gbk_path.write_bytes("姓名,成绩\r\n王五,77\r\n".encode("gb18030"))
    h2, r2, _ = plugin._load_grid(str(gbk_path))
    assert h2 == ["姓名", "成绩"] and r2 == [["王五", "77"]]


def test_stats_and_query_no_eval(tmp_path, plugin):
    out = str(tmp_path / "scores.csv")
    rows = [{"name": "a", "score": 50}, {"name": "b", "score": 80}, {"name": "c", "score": 95}]
    plugin.execute(operation="write", output=out, rows=rows)

    st = plugin.execute(operation="stats", input=out)
    assert st.success is True
    assert "sum=225" in st.message and "mean=75" in st.message

    q = plugin.execute(operation="query", input=out, columns=["name", "score"],
                       where={"column": "score", "op": ">=", "value": 80})
    assert q.success is True and "筛选命中 2 行" in q.message and "95" in q.message and "50" not in q.message.split("显示前")[1]

    q2 = plugin.execute(operation="query", input=out, where={"column": "name", "op": "contains", "value": "b"})
    assert q2.success is True and "筛选命中 1 行" in q2.message

    # 注入式 value 只当普通字符串比较，绝不执行
    q3 = plugin.execute(operation="query", input=out, where={"column": "name", "op": "__import__('os')", "value": "x"})
    assert q3.success is False  # 未知比较符被拒绝

    q4 = plugin.execute(operation="query", input=out, where={"column": "不存在列", "op": "==", "value": 1})
    assert q4.success is False and "列名不存在" in q4.error or "不存在" in q4.error


def test_pdf_stdlib_stream_and_honest_failure(tmp_path, plugin):
    # 构造带 FlateDecode 文本流的最小 PDF 数据（含 (Hello PDF) Tj）
    stream = zlib.compress(b"BT /F1 12 Tf (Hello PDF) Tj ET")
    pdf = b"%PDF-1.4\n1 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream\nendobj\ntrailer\n<<>>\n%%EOF"
    p = tmp_path / "sample.pdf"
    p.write_bytes(pdf)
    r = plugin.execute(operation="read", input=str(p))
    assert r.success is True and "Hello PDF" in r.message, r.error or r.message

    # 无文字流 PDF：明确失败提示安装 pypdf，绝不返回编造内容
    p2 = tmp_path / "blank.pdf"
    p2.write_bytes(b"%PDF-1.4\n%%EOF")
    r2 = plugin.execute(operation="read", input=str(p2))
    assert r2.success is False and "pypdf" in r2.error

    # 旧二进制格式明确提示另存
    bad = tmp_path / "old.xlsx"
    bad.write_bytes(b"not a zip")
    rb = plugin.execute(operation="read", input=str(bad))
    # .xlsx 非 zip 会走 BadZipFile 分支
    assert rb.success is False


def test_office_tools_safety_plan_mode_and_registration():
    assert plan_is_write_operation("office_tools", {"operation": "read"}) is False
    assert plan_is_write_operation("office_tools", {"operation": "stats"}) is False
    assert plan_is_write_operation("office_tools", {"operation": "query"}) is False
    assert plan_is_write_operation("office_tools", {"operation": "write"}) is True

    # 插件能被 UnifiedToolManager 正常扫描加载
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    from unified_tool_manager import UnifiedToolManager
    utm = UnifiedToolManager()
    utm._load_plugins(os.path.join(root, "plugins"))
    names = [t.get("name") for t in utm.tools]
    assert "office_tools" in names
