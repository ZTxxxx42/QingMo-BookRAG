"""生成最小测试 PDF（纯 Python，无第三方依赖）用于验证 Docling 智能解析路由。

产出一个含一段中文正文 + 一个两列表格的多页面 PDF，落在 data/books/_test_smoke.pdf。
中文用常被嵌入的 STSong-Light 或回退 latin；这里用基础 14 字体内的 Helvetica +
中文字符占位（PDF Latin 编码无法直接渲中文，故正文用英文+少量中文测试不全触发，
实跑质量验证以 Docling 输出结构为主，非文字渲染）。

用法：
    D:/miniforge/envs/my_env/python.exe scripts/make_test_pdf.py
"""
from __future__ import annotations

from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "data" / "books" / "_test_smoke.pdf"


def _pdf_bytes() -> bytes:
    # 两页：page1 一段英文正文；page2 一个两列表格（用 Text 位置摆放模拟表格）。
    # 用基础 14 字体 Helvetica（WinAnsiEncoding）。中文不可直接渲，故用英文测试文本。
    def page(content_ops: str) -> str:
        return (
            "<<\n/Type /Page\n/Parent 1 0 R\n"
            "/MediaBox [0 0 612 792]\n"
            f"/Resources << /Font << /F1 5 0 R >> >>\n"
            f"/Contents {content_ops}\n>>"
        )

    # 文本流对象：BT ... ET
    s1 = "BT /F1 14 Tf 72 720 Td (Book Knowledge Graph — smoke test) Tj ET\n" \
         "BT /F1 12 Tf 72 690 Td (Alice began to feel very tired of sitting by her sister) Tj ET\n" \
         "BT /F1 12 Tf 72 670 Td (on the bank, and of having nothing to do. When the Rabbit) Tj ET\n"
    # 第二页：模拟一个两列表格
    s2 = ("BT /F1 14 Tf 72 720 Td (Character Locations) Tj ET\n"
          "BT /F1 12 Tf 72 680 Td (Name) Tj 200 0 Td (Location) Tj ET\n"
          "BT /F1 12 Tf 72 660 Td (Alice) Tj 200 0 Td (Garden) Tj ET\n"
          "BT /F1 12 Tf 72 640 Td (Rabbit) Tj 200 0 Td (Hole) Tj ET\n"
          "BT /F1 12 Tf 72 620 Td (Caterpillar) Tj 200 0 Td (Mushroom) Tj ET\n")
    obj: list[str] = []
    obj.append("1 0 obj\n<< /Type /Pages /Kids [2 0 R 3 0 R] /Count 2 >>\nendobj\n")
    obj.append("2 0 obj\n" + page(content_ops="4 0 R") + "\nendobj\n")
    obj.append("3 0 obj\n" + page(content_ops="6 0 R") + "\nendobj\n")
    obj.append("4 0 obj\n<< /Length " + str(len(s1)) + " >>\nstream\n" + s1 + "endstream\nendobj\n")
    obj.append("5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    obj.append("6 0 obj\n<< /Length " + str(len(s2)) + " >>\nstream\n" + s2 + "endstream\nendobj\n")
    # 按出现顺序：1(Pages),2(page1),3(page2),4(stream1),5(font),6(stream2)
    body = "".join(obj)
    # 计算每个对象偏移
    header = b"%PDF-1.4\n"
    # 简单起见用文本拼接计算 xref
    parts = body.encode("latin-1", errors="replace")
    offsets: list[int] = []
    buf = bytearray(header)
    # find each "N 0 obj" start
    import re
    for m in re.finditer(rb"\b(\d+) 0 obj", parts):
        offsets.append((buf.__len__()))
        # we need to append the object; but parts already contains all objects contiguously after header
        # Simpler: rebuild fully
        pass
    # Rebuild deterministically:
    buf = bytearray(header)
    offsets = [0] * 7  # 1..6
    cursor = 0
    # objects in body are in obj[] order which is 1..6 already
    for i, o in enumerate(obj, start=1):
        offsets[i] = buf.__len__()
        buf += o.encode("latin-1", errors="replace")
    xref_pos = buf.__len__()
    n = len(obj) + 1
    xref = f"xref\n0 {n}\n0000000000 65535 f \n"
    for i in range(1, n):
        xref += f"{offsets[i]:010d} 00000 n \n"
    xref += f"trailer\n<< /Size {n} /Root 7 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    # root catalog（object 7）
    root = "7 0 obj\n<< /Type /Catalog /Pages 1 0 R >>\nendobj\n"
    # 需把 root 插到 xref 之前并补 offsets[7]
    # 重新计算：root 位于 obj 之后、xref 之前
    offsets_full = offsets + [0]
    buf2 = bytearray(header)
    off = [0] * 8
    for i, o in enumerate(obj, start=1):
        off[i] = buf2.__len__()
        buf2 += o.encode("latin-1", errors="replace")
    off[7] = buf2.__len__()
    buf2 += root.encode("latin-1", errors="replace")
    xref_pos = buf2.__len__()
    n = 8
    xref = f"xref\n0 {n}\n0000000000 65535 f \n"
    for i in range(1, n):
        xref += f"{off[i]:010d} 00000 n \n"
    xref += f"trailer\n<< /Size {n} /Root 7 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    return bytes(buf2) + xref.encode("latin-1")


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(_pdf_bytes())
    print(f"✅ 生成测试 PDF: {OUT}（{OUT.stat().st_size} bytes）")


if __name__ == "__main__":
    main()