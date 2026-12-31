"""API 请求/响应模型与统一输入校验。"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from config import settings

QueryMode = Literal["local", "global", "hybrid", "mix", "naive"]

# book 文件名白名单：防路径穿越 / Cypher 注入（允许字母数字 _ - . 及中文）
_BOOK_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\.一-龥]+$")


def validate_book(v: str) -> str:
    if not v or len(v) > settings.max_book_name_length:
        raise ValueError(f"book 长度需在 1..{settings.max_book_name_length} 之间")
    if not _BOOK_NAME_RE.match(v):
        raise ValueError("book 含非法字符")
    if "/" in v or "\\" in v or ".." in v:
        raise ValueError("book 含路径分隔符")
    return v


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=settings.max_question_length, description="问题")
    mode: QueryMode = Field("hybrid", description="检索模式")
    stream: bool = Field(False, description="流式返回（暂不支持，预留）")
    book: str = Field(..., description="书籍文件名（= workspace，仅检索该书图谱）")
    decompose: bool = Field(False, description="A3：用 GLM 拆子问题扩展查询（默认关）")
    deep_search: bool = Field(False, description="SAG 启发：启用本地 BM25 多轮证据补强")

    @field_validator("book")
    @classmethod
    def _check_book(cls, v: str) -> str:
        return validate_book(v)


class QueryResponse(BaseModel):
    answer: str
    mode: QueryMode
    references: list = Field(default_factory=list, description="引用出处 [{reference_id, file_path}]")
    meta: dict | None = Field(default=None, description="查询可观测性元数据（耗时、召回与重排统计等）")


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=settings.max_question_length)


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=settings.max_question_length)
    mode: QueryMode = Field("hybrid")
    history: list[ChatMessage] = Field(
        default_factory=list, max_length=settings.max_history_turns, description="多轮对话历史"
    )
    book: str = Field(..., description="书籍文件名（= workspace，仅检索该书图谱）")
    decompose: bool = Field(False, description="A3：用 GLM 拆子问题扩展查询（默认关）")
    deep_search: bool = Field(False, description="SAG 启发：启用本地 BM25 多轮证据补强")
    session_id: str | None = Field(None, description="归属会话 ID；提供则持久化本次问答")
    user_id: str | None = Field(None, description="用户标识（session_id 非空时必填）")

    @field_validator("book")
    @classmethod
    def _check_book(cls, v: str) -> str:
        return validate_book(v)


class SessionCreateRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64, description="用户标识")
    book: str = Field(..., description="书籍文件名（= workspace）")
    mode: QueryMode = Field("hybrid")
    title: str | None = Field(None, max_length=200, description="会话标题；省略则取首条问题前缀")

    @field_validator("book")
    @classmethod
    def _check_book(cls, v: str) -> str:
        return validate_book(v)


class IngestRequest(BaseModel):
    file: str = Field(..., description="书籍路径（data/books 下文件名或绝对路径）")
    max_chunks: int | None = Field(None, description="最多导入块数（测试用）")


class IngestResponse(BaseModel):
    file: str
    total_chars: int
    chunks: int
    working_dir: str


class UpsertRequest(BaseModel):
    file: str = Field(..., description="书籍路径（data/books 下文件名或绝对路径）")
    max_chunks: int | None = Field(None, description="最多导入块数（测试用）")


class RefreshRequest(BaseModel):
    file: str | None = Field(None, description="重新导入的书籍路径；省略则用 book 名")
    max_chunks: int | None = Field(None)


class CypherRequest(BaseModel):
    cypher: str = Field(..., min_length=1, description="Cypher 语句（只读查询）")
    limit: int = Field(100, ge=1, le=1000, description="返回行数上限")


class StatsResponse(BaseModel):
    total_nodes: int
    total_relationships: int
    node_counts_by_label: dict[str, int]


class GraphRequest(BaseModel):
    entity: str = Field(..., min_length=1, description="中心实体名称（模糊匹配）")
    book: str = Field(..., description="书籍文件名（= workspace）")
    depth: int = Field(2, ge=1, le=3, description="跳数：1=直接邻居，2=邻居的邻居")
    limit: int = Field(50, ge=1, le=500, description="返回子图规模上限")

    @field_validator("book")
    @classmethod
    def _check_book(cls, v: str) -> str:
        return validate_book(v)


class TopEntitiesRequest(BaseModel):
    book: str = Field(..., description="书籍文件名（= workspace）")
    limit: int = Field(40, ge=1, le=200, description="返回的热门实体数量")

    @field_validator("book")
    @classmethod
    def _check_book(cls, v: str) -> str:
        return validate_book(v)


class EditEntityRequest(BaseModel):
    description: str | None = None
    entity_type: str | None = None
    entity_name: str | None = Field(None, description="新实体名（重命名）")
    allow_rename: bool = True
    allow_merge: bool = False


class EditRelationRequest(BaseModel):
    description: str | None = None
    weight: float | None = None
    keywords: str | None = None
