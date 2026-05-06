"""
HWPX Cultural Document Proofreading MCP Server
===============================================
MCP 도구를 통해 HWPX 문서 교정 파이프라인을 백그라운드에서 실행합니다.

Transport: SSE (Server-Sent Events)
Port: 8001
"""

import asyncio
import os
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

load_dotenv()

if not logging.getLogger().hasHandlers():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
logger = logging.getLogger(__name__)

# 파이프라인 모듈 임포트 (proofread_server.py와 동일 PYTHONPATH)
from proofread_server import run_magi_pipeline, load_system_prompt
import proofread_server

# 시스템 프롬프트 사전 로드 (공유 상태)
proofread_server.SYSTEM_PROMPT = load_system_prompt()

transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[
        "127.0.0.1:*",
        "localhost:*",
        "[::1]:*",
        "magi-server:*",
        "magi-server",
        "0.0.0.0:*",
    ],
)

mcp = FastMCP(
    name="MAGI Proofreading Server",
    instructions=(
        "HWPX 한국어 정부보고서 자동 교정 MCP 서버입니다. "
        "analyze_hwpx_async 도구를 호출하면 백그라운드에서 교정이 시작되고 "
        "완료 결과는 지정된 Discord Webhook으로 자동 전송됩니다."
    ),
    transport_security=transport_security,
)

# 백그라운드 태스크 참조 보관 (GC 방지)
_background_tasks: set[asyncio.Task] = set()

# Discord Webhook URL 화이트리스트 패턴
_WEBHOOK_URL_PATTERN = re.compile(
    r'^https://(discord\.com|discordapp\.com)/api/webhooks/\d+/.+$'
)

def _is_valid_webhook_url(url: str) -> bool:
    """Discord Webhook URL 형식 검증 (SSRF 방어)"""
    return bool(_WEBHOOK_URL_PATTERN.match(url))


@mcp.tool()
async def analyze_hwpx_async(file_path: str, webhook_url: str) -> str:
    """
    HWPX 문서의 일관성 검사 및 오탈자 교정을 백그라운드에서 시작합니다.

    작업이 완료되면 결과 ZIP(교정본 + 대조표 + 일관성검증 CSV)이
    webhook_url로 지정한 Discord 채널에 자동으로 전송됩니다.

    Args:
        file_path: 컨테이너 내부 경로 (예: /app/docs/report.hwpx, /app/media/inbound/xxx.hwpx)
        webhook_url: 결과를 수신할 Discord Webhook URL
    """
    # 게이트웨이 컨테이너 경로 → MCP 컨테이너 경로로 변환
    gateway_prefix = "/home/node/.openclaw/media/inbound"
    if file_path.startswith(gateway_prefix):
        filename = file_path[len(gateway_prefix):].lstrip("/")
        file_path = f"/app/media/inbound/{filename}"
        path_obj = Path(file_path)
    else:
        path_obj = Path(file_path).resolve()

    if not path_obj.exists():
        return f"[오류] 파일을 찾을 수 없습니다: {file_path}"

    allowed_prefixes = [
        Path("/app/docs"),
        Path("/app/media/inbound"),
    ]
    if not any(str(path_obj).startswith(str(p)) for p in allowed_prefixes):
        return f"[오류] 접근이 허용되지 않은 경로입니다: {file_path}"

    if not path_obj.suffix.lower() == ".hwpx":
        return f"[오류] HWPX 파일만 지원합니다. 전달된 파일: {path_obj.name}"

    job_name = path_obj.stem
    job_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    effective_webhook_url = webhook_url or os.getenv("DISCORD_WEBHOOK_URL", "")
    if not _is_valid_webhook_url(effective_webhook_url):
        return f"[오류] 유효하지 않은 Webhook URL입니다. Discord Webhook URL만 지원합니다."

    logger.info(f"[MCP] 교정 작업 접수 — job_id={job_id}, file={path_obj.name}")

    task = asyncio.create_task(
        run_magi_pipeline(file_path, effective_webhook_url, job_name, job_id)
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return (
        f"[접수 완료] '{job_name}' 교정 작업이 시작되었습니다 (job_id={job_id}).\n"
        f"작업이 완료되면 결과 ZIP 파일이 Discord 채널로 직접 전송됩니다."
    )


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "stdio")
    if transport == "sse":
        import uvicorn
        logger.info("[MCP] SSE 모드로 시작 — http://0.0.0.0:8001/sse")
        uvicorn.run(mcp.sse_app(), host="0.0.0.0", port=8001)
    else:
        mcp.run(transport="stdio")
