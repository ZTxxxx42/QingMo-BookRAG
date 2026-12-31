"""文档、上传、导入任务、实体与关系维护路由。"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from config import DATA_DIR, settings
from src import task_store
from src.graph_builder import ingest_book
from src.loader import resolve_book_path
from src.maintenance import (
    delete_document,
    delete_entity,
    delete_relation,
    edit_entity,
    edit_relation,
    get_document,
    list_documents,
)
from src.runtime import get_ingest_gate, safe_detail, submit_ingest_task
from src.schemas import (
    EditEntityRequest,
    EditRelationRequest,
    IngestRequest,
    IngestResponse,
    RefreshRequest,
    UpsertRequest,
    validate_book,
)
from src.security import require_admin

router = APIRouter()

ALLOWED_UPLOAD_EXTENSIONS = {".pdf", ".epub", ".docx", ".txt", ".md"}
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_\-\.一-龥]+")


def _sanitize_upload_filename(raw_name: str) -> str:
    """清洗上传文件名：去除路径、非法字符并校验扩展名白名单与 book 规则。"""
    base = Path(raw_name or "").name.strip()
    if not base:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    suffix = Path(base).suffix.lower()
    if suffix not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件格式 {suffix or '(无)'}，仅支持：{', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}",
        )
    stem = Path(base).stem
    clean_stem = _UNSAFE_FILENAME_RE.sub("_", stem).strip("._") or "book"
    clean_name = f"{clean_stem}{suffix}"
    if len(clean_name) > settings.max_book_name_length:
        max_stem = settings.max_book_name_length - len(suffix)
        clean_name = f"{clean_stem[:max_stem]}{suffix}"
    try:
        return validate_book(clean_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _resolve_web_book_path(raw: str) -> Path:
    """Web 路由专用书籍路径解析：严格限制在 data/books 内且必须为文件，绝不对外泄露宿主机绝对路径。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="非法书籍路径：文件名不能为空")
    try:
        path = resolve_book_path(cleaned, strict_dir=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法书籍路径：仅允许访问 data/books 目录内的文件")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="书籍不存在")
    if path.is_dir():
        raise HTTPException(status_code=400, detail="非法书籍路径：目标不能为目录")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"书籍不存在：{path.name}")
    return path


@router.post("/documents/upload", dependencies=[Depends(require_admin)])
async def upload_document_endpoint(
    file: UploadFile = File(...),
    auto_ingest: bool = Form(True),
    max_chunks: int | None = Form(None),
) -> dict:
    """上传书籍文件到 data/books/，可选立即触发异步 upsert 导入。"""
    filename = _sanitize_upload_filename(file.filename or "")
    max_bytes = settings.max_upload_size_mb * 1024 * 1024

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dest = DATA_DIR / filename

    total = 0
    tmp = dest.with_suffix(dest.suffix + ".uploading")
    try:
        with tmp.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件体积超过上限（{settings.max_upload_size_mb} MB）",
                    )
                out.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="上传文件为空")
        tmp.replace(dest)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=safe_detail("文件保存失败", e))
    finally:
        await file.close()

    resp: dict = {
        "filename": filename,
        "size_bytes": total,
        "saved_path": f"data/books/{filename}",
        "task_id": None,
        "status": "uploaded",
    }
    if auto_ingest:
        task_info = await submit_ingest_task(str(dest), max_chunks=max_chunks, kind="upsert")
        resp["task_id"] = task_info["task_id"]
        resp["status"] = task_info["status"]
    return resp


@router.post("/ingest", response_model=IngestResponse, dependencies=[Depends(require_admin)])
async def ingest_endpoint(req: IngestRequest) -> IngestResponse:
    """同步导入一本书（小书/测试用）。大书建议用 /ingest/async。"""
    path = _resolve_web_book_path(req.file)
    gate = get_ingest_gate()
    if await gate.try_acquire() is None:
        raise HTTPException(
            status_code=503, detail="ingest 服务繁忙，请稍后重试", headers={"Retry-After": "10"}
        )
    try:
        info = await ingest_book(str(path), max_chunks=req.max_chunks)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("导入失败", e))
    finally:
        await gate.release()
    return IngestResponse(**info)


@router.post("/ingest/async", dependencies=[Depends(require_admin)])
async def ingest_async_endpoint(req: IngestRequest) -> dict:
    """异步导入：立即返回 task_id，后台执行，用 /tasks/{id} 查进度。"""
    path = _resolve_web_book_path(req.file)
    return await submit_ingest_task(str(path), req.max_chunks, kind="ingest")


@router.post("/documents/upsert", dependencies=[Depends(require_admin)])
async def upsert_document_endpoint(req: UpsertRequest) -> dict:
    """按文件名 upsert（异步）：同 basename 已存在则先删后导。立即返回 task_id。"""
    path = _resolve_web_book_path(req.file)
    return await submit_ingest_task(str(path), req.max_chunks, kind="upsert")


@router.get("/tasks/{task_id}")
async def get_task_endpoint(task_id: str) -> dict:
    """查询持久化在 SQLite 中的异步导入任务状态。"""
    t = await task_store.get_task(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return t


@router.get("/tasks")
async def list_tasks_endpoint(limit: int = 20) -> list[dict]:
    """列出最近的异步导入任务。"""
    return await task_store.list_tasks(limit=max(1, min(limit, 100)))


@router.get("/documents")
async def documents_endpoint() -> list[dict]:
    """列出所有已导入的文档（各 workspace）。"""
    try:
        return list_documents()
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("读取文档列表失败", e))


@router.get("/documents/{book}")
async def document_detail_endpoint(book: str) -> dict:
    """取单本书文档详情（按 workspace）。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        d = await get_document(book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("读取文档失败", e))
    if not d:
        raise HTTPException(status_code=404, detail="文档不存在")
    return d


@router.delete("/documents/{book}", dependencies=[Depends(require_admin)])
async def delete_document_endpoint(book: str) -> dict:
    """删除一整本书（其 workspace：Neo4j label 节点 + Qdrant 向量 + KV 子目录）。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        return await delete_document(book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("删除失败", e))


@router.post("/documents/{book}/refresh", dependencies=[Depends(require_admin)])
async def refresh_document_endpoint(book: str, req: RefreshRequest) -> dict:
    """刷新一本书（异步）：删旧 workspace 后重新导入指定文件。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    target = req.file or book
    path = _resolve_web_book_path(target)
    return await submit_ingest_task(str(path), req.max_chunks, kind="refresh")


@router.post("/entities/{entity_id}/edit", dependencies=[Depends(require_admin)])
async def edit_entity_endpoint(entity_id: str, req: EditEntityRequest, book: str) -> dict:
    """编辑实体（属性 / 重命名），自动重算 embedding 并同步向量库。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    updated = {k: v for k, v in req.model_dump().items() if v is not None}
    updated.pop("allow_rename", None)
    updated.pop("allow_merge", None)
    if not updated:
        raise HTTPException(status_code=400, detail="未提供任何修改字段")
    try:
        return await edit_entity(
            entity_id,
            updated,
            allow_rename=req.allow_rename,
            allow_merge=req.allow_merge,
            book=book,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("编辑失败", e))


@router.delete("/entities/{entity_id}", dependencies=[Depends(require_admin)])
async def delete_entity_endpoint(entity_id: str, book: str) -> dict:
    """删除单个实体（含其关系），同步清理向量库。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        return await delete_entity(entity_id, book=book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("删除失败", e))


@router.post("/relations/edit", dependencies=[Depends(require_admin)])
async def edit_relation_endpoint(
    source: str, target: str, req: EditRelationRequest, book: str
) -> dict:
    """编辑一条关系。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    updated = {k: v for k, v in req.model_dump().items() if v is not None}
    if not updated:
        raise HTTPException(status_code=400, detail="未提供任何修改字段")
    try:
        return await edit_relation(source, target, updated, book=book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("编辑失败", e))


@router.delete("/relations", dependencies=[Depends(require_admin)])
async def delete_relation_endpoint(source: str, target: str, book: str) -> dict:
    """删除一条关系（保留两端实体）。"""
    try:
        validate_book(book)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        return await delete_relation(source, target, book=book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("删除失败", e))
