"""安全防线模块：管理员令牌鉴权、出站 URL SSRF 校验、只读 Cypher 护栏。"""
from __future__ import annotations

import hmac
import ipaddress
import re
import socket
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from config import settings

# 云元数据网段/地址（无论 allow_private_test_urls 是否开启，始终强制阻断）
_ALWAYS_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),   # AWS/GCP/Azure/阿里云 IMDS 与链路本地
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.ip_network("fe80::/10"),        # IPv6 link-local
)

_ALWAYS_BLOCKED_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})

# Cypher 仅允许以下只读起始子句（显式禁止 CALL 过程调用）
_CYPHER_ALLOWED_START_RE = re.compile(
    r"^(?:OPTIONAL\s+MATCH|MATCH|WITH|UNWIND|RETURN)\b",
    re.IGNORECASE,
)

# 禁止任何写操作、过程调用与数据库管理关键字（涵盖 Neo4j & Memgraph）
_CYPHER_FORBIDDEN_RE = re.compile(
    r"\b(?:DELETE|DETACH|CREATE|MERGE|SET|REMOVE|DROP|LOAD\s+CSV|FOREACH|CALL|"
    r"ALTER|GRANT|REVOKE|FREE|DUMP|REPLICATION|STORAGE)\b",
    re.IGNORECASE,
)


async def require_admin(request: Request) -> None:
    """管理员令牌鉴权依赖：

    - ``settings.admin_api_token`` 为空时放行（本地个人开发模式）；
    - 非空时强制要求 ``X-Admin-Token`` 或 ``Authorization: Bearer <token>``
      使用常量时间比对（``hmac.compare_digest``）匹配，否则返回 HTTP 401。
    """
    expected = (settings.admin_api_token or "").strip()
    if not expected:
        return

    provided = (request.headers.get("X-Admin-Token") or "").strip()
    if not provided:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()

    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(
            status_code=401,
            detail="需要有效的管理员令牌（X-Admin-Token 或 Authorization: Bearer）",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _check_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    """校验单个解析出的 IP 是否满足出站安全策略。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    for net in _ALWAYS_BLOCKED_NETS:
        if ip in net:
            raise ValueError(f"禁止访问云元数据或链路本地地址：{ip}")

    if ip.is_link_local or ip.is_multicast:
        raise ValueError(f"禁止访问链路本地或组播地址：{ip}")

    if not settings.allow_private_test_urls:
        if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_unspecified:
            raise ValueError(f"当前策略禁止访问内网或环回地址：{ip}")


def _try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """尝试将主机名解析为标准 IP 或整数/十六进制 IPv4，失败返回 None。"""
    clean = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        pass
    if clean.isdigit():
        try:
            return ipaddress.IPv4Address(int(clean))
        except ValueError:
            return None
    if clean.startswith("0x"):
        try:
            return ipaddress.IPv4Address(int(clean, 16))
        except ValueError:
            return None
    return None


def validate_outbound_url(
    url: str,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> str:
    """校验出站连接 URL/URI，防范 SSRF 与协议滥用。

    - 校验协议白名单与主机名合法性；
    - 始终阻断云元数据（169.254.0.0/16、fd00:ec2::254、metadata.google.internal）、
      链路本地及组播地址；
    - 当 ``settings.allow_private_test_urls`` 为 False 时，同时阻断内网/环回/localhost。
    - 违规时抛出 ``ValueError``。
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("目标地址不能为空")

    raw = url.strip()
    if any(ch in raw for ch in ("\r", "\n", "\t", "\x00")):
        raise ValueError("目标地址包含非法控制字符")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    allowed_lower = {s.lower() for s in allowed_schemes}
    if not scheme or scheme not in allowed_lower:
        raise ValueError(
            f"不支持的协议 {scheme or '(空)'}，仅允许：{', '.join(allowed_schemes)}"
        )

    # 访问 parsed.port 顺带校验端口范围（非法端口将抛 ValueError）
    try:
        _ = parsed.port
    except ValueError as e:
        raise ValueError("目标地址端口无效") from e

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("目标地址缺少主机名")

    if host in _ALWAYS_BLOCKED_HOSTS or host.endswith(".metadata.google.internal"):
        raise ValueError(f"禁止访问云元数据主机：{host}")

    ip_literal = _try_parse_ip(host)
    if ip_literal is not None:
        _check_ip_allowed(ip_literal)
        return raw

    if not settings.allow_private_test_urls:
        if (
            host == "localhost"
            or host.endswith(".localhost")
            or host.endswith(".local")
            or host.endswith(".internal")
        ):
            raise ValueError(f"当前策略禁止访问本机或内网主机：{host}")

    # 若 DNS 可解析，进一步核验解析出的 IP，防止域名指向元数据或内网地址
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        infos = []

    for info in infos:
        addr_str = info[4][0]
        resolved_ip = _try_parse_ip(addr_str)
        if resolved_ip is not None:
            _check_ip_allowed(resolved_ip)

    return raw


def assert_read_only_cypher(cypher: str) -> None:
    """严格只读 Cypher 护栏（与数据库 READ 事务构成纵深防御）。"""
    stripped = (cypher or "").strip()
    if not stripped:
        raise HTTPException(status_code=400, detail="Cypher 语句不能为空")
    if ";" in stripped:
        raise HTTPException(status_code=400, detail="禁止包含分号或多语句 Cypher")
    if not _CYPHER_ALLOWED_START_RE.match(stripped):
        raise HTTPException(
            status_code=400,
            detail="仅允许只读查询起始子句（MATCH / OPTIONAL MATCH / WITH / UNWIND / RETURN）",
        )
    if _CYPHER_FORBIDDEN_RE.search(stripped):
        raise HTTPException(
            status_code=400,
            detail="禁止包含写操作、过程调用或管理关键字（DELETE/CREATE/MERGE/SET/CALL/DROP 等）",
        )
