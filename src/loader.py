"""书籍加载与分块。

支持 PDF / TXT / Markdown / EPUB / DOCX。提供纯文本加载（``load_book``）与结构化
章节/页码加载（``load_book_sections``），并支持边界感知分块（优先段落/换行/句末）。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from config import DATA_DIR, settings

_MD_HEADING_RE = re.compile(r"^#{1,4}\s+(.+?)\s*#*$")
_ZH_CHAPTER_RE = re.compile(
    r"^(第[零一二三四五六七八九十百千万两0-9]+[章节回卷篇部](?:[\s:：.\-—·]+[^\n]{0,40})?)$"
)
_EN_CHAPTER_RE = re.compile(
    r"^((?:CHAPTER|Chapter|PART|Part)\s+[0-9IVXLCDM]+(?:[\s:.\-–—]+[^\n]{0,60})?)$"
)
_SENTENCE_END_CHARS = frozenset("。！？!?；;")


def _detect_heading(line: str) -> str | None:
    """识别常见章节标题（Markdown 标题、中文第X章、英文 Chapter N）。"""
    s = line.strip()
    if not s or len(s) > 80:
        return None
    m = _MD_HEADING_RE.match(s)
    if m:
        title = m.group(1).strip()
        return title or None
    m = _ZH_CHAPTER_RE.match(s)
    if m:
        return m.group(1).strip()
    m = _EN_CHAPTER_RE.match(s)
    if m:
        return m.group(1).strip()
    return None


def _normalize(text: str) -> str:
    """去除多余空白行，保留段落结构。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_plain_into_sections(text: str) -> list[dict[str, Any]]:
    """按标题行将纯文本/Markdown 切分为带 ``chapter`` 元数据的结构化段落。"""
    normalized = _normalize(text)
    if not normalized:
        return []

    sections: list[dict[str, Any]] = []
    current_chapter: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        body = _normalize("\n".join(buf))
        if body:
            sections.append({"text": body, "chapter": current_chapter, "page": None})

    for line in normalized.split("\n"):
        heading = _detect_heading(line)
        if heading is not None:
            if buf:
                _flush()
                buf = []
            current_chapter = heading
        buf.append(line)

    if buf:
        _flush()
    return sections


def _read_pdf_sections(path: Path) -> list[dict[str, Any]]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    sections: list[dict[str, Any]] = []
    current_chapter: str | None = None
    for idx, page in enumerate(reader.pages):
        raw = page.extract_text() or ""
        text = _normalize(raw)
        if not text:
            continue
        for line in text.split("\n")[:12]:
            heading = _detect_heading(line)
            if heading is not None:
                current_chapter = heading
                break
        sections.append({"text": text, "chapter": current_chapter, "page": idx + 1})
    return sections


def _read_epub_sections(path: Path) -> list[dict[str, Any]]:
    import ebooklib
    from bs4 import BeautifulSoup
    from ebooklib import epub

    book = epub.read_epub(str(path), options={"ignore_ncx": True})
    sections: list[dict[str, Any]] = []
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        soup = BeautifulSoup(item.get_content(), "html.parser")
        chapter: str | None = None
        for tag_name in ("h1", "h2", "h3", "title"):
            tag = soup.find(tag_name)
            if tag is not None:
                cand = re.sub(r"\s+", " ", tag.get_text(strip=True))
                if cand:
                    chapter = cand[:80]
                    break
        text = _normalize(soup.get_text(separator="\n"))
        if not text:
            continue
        if chapter is None:
            for line in text.split("\n")[:6]:
                heading = _detect_heading(line)
                if heading is not None:
                    chapter = heading
                    break
        sections.append({"text": text, "chapter": chapter, "page": None})
    return sections


def _read_docx_sections(path: Path) -> list[dict[str, Any]]:
    # python-docx 抽段落文本。表格按行序列化为制表符分隔句行，保留结构信息。
    import docx

    doc = docx.Document(str(path))
    sections: list[dict[str, Any]] = []
    current_chapter: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        body = _normalize("\n\n".join(buf))
        if body:
            sections.append({"text": body, "chapter": current_chapter, "page": None})

    for p in doc.paragraphs:
        txt = (p.text or "").strip()
        if not txt:
            continue
        style_name = getattr(getattr(p, "style", None), "name", "") or ""
        heading = txt[:80] if style_name.lower().startswith("heading") else _detect_heading(txt)
        if heading is not None:
            if buf:
                _flush()
                buf = []
            current_chapter = heading
        buf.append(txt)

    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                buf.append("\t".join(cells))

    if buf:
        _flush()
    return sections


def _read_plain(path: Path) -> str:
    # 自动尝试常见编码
    for enc in ("utf-8", "gbk", "gb18030", "utf-16"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise RuntimeError(f"无法解码文件：{path}")


def _read_plain_sections(path: Path) -> list[dict[str, Any]]:
    return _split_plain_into_sections(_read_plain(path))


def _read_pdf(path: Path) -> str:
    return "\n\n".join(sec["text"] for sec in _read_pdf_sections(path))


def _read_epub(path: Path) -> str:
    return "\n\n".join(sec["text"] for sec in _read_epub_sections(path))


def _read_docx(path: Path) -> str:
    return "\n\n".join(sec["text"] for sec in _read_docx_sections(path))


_READERS = {
    ".pdf": _read_pdf,
    ".epub": _read_epub,
    ".docx": _read_docx,
    ".txt": _read_plain,
    ".md": _read_plain,
    ".markdown": _read_plain,
}

_SECTION_READERS = {
    ".pdf": _read_pdf_sections,
    ".epub": _read_epub_sections,
    ".docx": _read_docx_sections,
    ".txt": _read_plain_sections,
    ".md": _read_plain_sections,
    ".markdown": _read_plain_sections,
}


def load_book_sections(path: str | Path) -> list[dict[str, Any]]:
    """加载一本书，返回带章节与页码元数据的结构化段落列表。

    每项形如 ``{"text": str, "chapter": str | None, "page": int | None}``。
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"书籍不存在：{path}")

    reader = _SECTION_READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"不支持的格式：{path.suffix}（支持 pdf/txt/md/epub/docx）")

    sections = reader(path)
    if not sections:
        raise RuntimeError(f"书籍内容为空：{path}")
    return sections


def load_book(path: str | Path) -> str:
    """加载一本书，返回纯文本。"""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"书籍不存在：{path}")

    reader = _READERS.get(path.suffix.lower())
    if reader is None:
        raise ValueError(f"不支持的格式：{path.suffix}（支持 pdf/txt/md/epub/docx）")

    text = reader(path)
    text = _normalize(text)
    if not text.strip():
        raise RuntimeError(f"书籍内容为空：{path}")
    return text


def _find_split_point(text: str, start: int, end: int) -> int:
    """在 ``[min_cut, end]`` 内优先选择段落、换行或句末标点边界。"""
    window_len = end - start
    min_cut = start + max(1, int(window_len * 0.5))

    # 1. 段落边界（\n\n）
    para = text.rfind("\n\n", min_cut, end)
    if para != -1:
        return para + 2

    # 2. 行边界（\n）
    nl = text.rfind("\n", min_cut, end)
    if nl != -1:
        return nl + 1

    # 3. 句末标点边界（中文标点与英文句末标点）
    for idx in range(end - 1, min_cut - 1, -1):
        ch = text[idx]
        if ch in _SENTENCE_END_CHARS:
            return idx + 1
        if ch == ".":
            # 避免把小数（如 3.14）截断
            next_ch = text[idx + 1] if idx + 1 < len(text) else " "
            if next_ch.isspace() or next_ch in "\"'”’)]}）":
                return idx + 1

    return end


def split_into_chunks(
    text: str,
    chunk_size: int | None = None,
    overlap: int | None = None,
) -> list[str]:
    """按字符长度切块，优先在段落 / 换行 / 句末标点边界切分（中英文友好）。"""
    if not text or not text.strip():
        return []
    chunk_size = settings.chunk_size if chunk_size is None else chunk_size
    overlap = settings.chunk_overlap if overlap is None else overlap
    if chunk_size <= 0:
        return [text.strip()]

    overlap = max(0, min(overlap, chunk_size - 1)) if chunk_size > 1 else 0
    chunks: list[str] = []
    n = len(text)
    start = 0

    while start < n:
        # 跳过开头空白，保证窗口有效利用
        while start < n and text[start].isspace():
            start += 1
        if start >= n:
            break

        end = min(n, start + chunk_size)
        cut = n if end >= n else _find_split_point(text, start, end)
        chunk = text[start:cut].strip()
        if chunk:
            chunks.append(chunk)
        if cut >= n:
            break
        start = max(start + 1, cut - overlap)

    return chunks


def split_sections_into_chunks(
    sections: list[dict[str, Any]],
    chunk_size: int | None = None,
    overlap: int | None = None,
) -> list[dict[str, Any]]:
    """将结构化段落列表切分为带 ``chunk_id`` / ``chapter`` / ``page`` / ``order`` 的分块列表。"""
    out: list[dict[str, Any]] = []
    order = 0
    for sec in sections:
        sec_text = str(sec.get("text") or "").strip()
        if not sec_text:
            continue
        pieces = split_into_chunks(sec_text, chunk_size=chunk_size, overlap=overlap)
        chapter = sec.get("chapter")
        page = sec.get("page")
        for piece in pieces:
            out.append({
                "chunk_id": f"bm25-{order}",
                "content": piece,
                "chapter": chapter,
                "page": page,
                "order": order,
            })
            order += 1
    return out


def resolve_book_path(name: str, strict_dir: bool = False) -> Path:
    """data/books 下的文件名 → 完整路径。

    当 ``strict_dir=True`` 时强制校验路径位于 ``DATA_DIR`` 目录内，防止目录穿越。
    """
    p = Path(name)
    if not p.is_absolute():
        p = DATA_DIR / name
    if strict_dir:
        base = DATA_DIR.resolve()
        resolved = p.resolve()
        if not resolved.is_relative_to(base):
            raise ValueError("文件路径越界，仅允许访问 data/books 目录内文件")
        return resolved
    return p
