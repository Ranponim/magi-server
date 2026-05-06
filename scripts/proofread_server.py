#!/usr/bin/env python3
"""
HWPX Proofreading FastAPI Server (proofread_server.py)
=======================================================
Endpoints:
  POST /proofread   HWPX 파일 업로드 → 교정 완료본(hwpx) + 대조표(csv) ZIP 반환
  GET  /health      서버 상태 확인

Usage:
  uvicorn proofread_server:app --host 0.0.0.0 --port 8000
"""

import asyncio
import glob  # noqa: F401 (하위 스크립트 호환)
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
import zipfile
import concurrent.futures
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openai import AsyncOpenAI

# ─────────────────────────────────────────────
#  경로 설정
# ─────────────────────────────────────────────

APP_DIR = Path(__file__).resolve().parent.parent       # /app
SCRIPTS_DIR = Path(__file__).resolve().parent          # /app/scripts
SYSTEM_PROMPT_MD = APP_DIR / "prompts" / "system.md"  # LLM 교정 전용 프롬프트
GOTCHA_MD = APP_DIR / "references" / "GOTCHA.md"      # 안티패턴 사전

# ─────────────────────────────────────────────
#  환경 변수
# ─────────────────────────────────────────────

DASHSCOPE_API_KEY  = os.getenv("BAILIAN_CODING_PLAN_API_KEY", "")
DASHSCOPE_BASE_URL = "https://coding-intl.dashscope.aliyuncs.com/v1"
QWEN_MODEL         = "qwen3.5-plus"
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

WORK_BASE = Path(tempfile.gettempdir()) / "proofread_jobs"

# ─────────────────────────────────────────────
#  로거
# ─────────────────────────────────────────────

if not logging.getLogger().hasHandlers():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
#  시스템 프롬프트
# ─────────────────────────────────────────────

SYSTEM_PROMPT: str = ""


def load_system_prompt() -> str:
    """prompts/system.md + GOTCHA.md 를 읽어 LLM 시스템 프롬프트를 생성합니다."""
    base_prompt = SYSTEM_PROMPT_MD.read_text(encoding="utf-8") if SYSTEM_PROMPT_MD.exists() else ""
    gotcha_content = GOTCHA_MD.read_text(encoding="utf-8") if GOTCHA_MD.exists() else ""
    return f"""{base_prompt}

ANTI-PATTERNS (GOTCHA.md):
{gotcha_content}
"""


# ─────────────────────────────────────────────
#  Discord Webhook 헬퍼
# ─────────────────────────────────────────────

async def send_discord_result(webhook_url: str, message: str, zip_path: Path | None = None, username: str = "MAGI"):
    """Discord Webhook으로 메시지와 선택적 ZIP 파일을 전송합니다."""
    url = webhook_url or DISCORD_WEBHOOK_URL
    if not url:
        logger.warning("[Discord] Webhook URL 미설정 — 전송 생략")
        return
    try:
        async with httpx.AsyncClient() as client:
            if zip_path and zip_path.exists():
                with open(zip_path, "rb") as f:
                    files = {"file": (zip_path.name, f, "application/zip")}
                    data = {"payload_json": json.dumps({"content": message, "username": username})}
                    await client.post(url, data=data, files=files, timeout=30.0)
            else:
                await client.post(url, json={"content": message, "username": username}, timeout=5.0)
    except Exception as e:
        logger.warning(f"[Discord] 전송 실패: {e}")


async def send_discord(content: str, username: str = "MAGI"):
    """전역 Webhook URL을 사용하는 간편 전송 함수"""
    await send_discord_result(DISCORD_WEBHOOK_URL, content, username=username)


# ─────────────────────────────────────────────
#  FastAPI 앱
# ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """서버 시작/종료 시 실행되는 라이프사이클 핸들러"""
    global SYSTEM_PROMPT
    if not DASHSCOPE_API_KEY:
        logger.warning("⚠️ Mein Gott! API 키도 없이 출격하라고?! 바보 아니야?")
    SYSTEM_PROMPT = load_system_prompt()
    WORK_BASE.mkdir(parents=True, exist_ok=True)
    
    # 스레드 풀 크기 명시적 확대 (10~20) - 블로킹 I/O 작업용
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=20))
    
    logger.info(f"📂 APP_DIR: {APP_DIR}")
    logger.info(f"📂 SCRIPTS_DIR: {SCRIPTS_DIR}")
    logger.info("⚡ AT 필드 완전 전개! 이 에바-02만이 할 수 있어 — 교정 시스템 기동!")
    logger.info(f"🎌 파일럿: {QWEN_MODEL} | 작전기지: {DASHSCOPE_BASE_URL}")
    logger.info("💢 나는 아스카 랑그레이 소류. 천재 파일럿이 직접 교정한다 — 실수 따윈 없어!")
    if DISCORD_WEBHOOK_URL:
        logger.info("🔗 Discord 연동 완료. 결과는 내가 직접 채널에 쏴줄게. 감사히 받아!")
    else:
        logger.info("🔕 Webhook 없음. ...뭐, 필요하면 알아서 설정해. 내가 챙겨줄 것 같아?")
    yield
    # Shutdown: 필요 시 정리 작업 추가


app = FastAPI(
    title="HWPX Proofreading Server",
    description="HWPX 한국어 문서 자동 교정 서버. MCP 및 REST API를 통해 교정 파이프라인을 실행합니다.",
    version="3.0.0",
    lifespan=lifespan,
)


# ─────────────────────────────────────────────
#  파이프라인 단계별 함수
# ─────────────────────────────────────────────

def run_prepare(hwpx_path: Path, work_dir: Path) -> dict:
    """prepare.py 실행 → 청크 생성 및 state.json 반환"""
    prepare_script = SCRIPTS_DIR / "prepare.py"
    if not prepare_script.exists():
        raise RuntimeError(f"스크립트를 찾을 수 없습니다: {prepare_script}")

    result = subprocess.run(
        [sys.executable, str(prepare_script), str(hwpx_path), "--work-dir", str(work_dir)],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        logger.error(f"[prepare] stderr: {result.stderr}")
        raise RuntimeError(f"prepare.py 실패 (code {result.returncode}):\n{result.stderr}")

    state_file = work_dir / "state.json"
    return json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}


def parse_chunk_paragraphs(chunk_text: str) -> list[str]:
    """청크 텍스트에서 paragraph ID 목록 추출 ([ID] 형식)"""
    return re.findall(r'^\[([^\]]+)\]', chunk_text, re.MULTILINE)


def run_fact_extract(work_dir: Path, webhook_url: str = None) -> dict:
    """Pass 1: 소형 LLM 팩트 추출 + 산술 검증
    
    Args:
        work_dir: 작업 디렉토리
        webhook_url: 선택적 Discord Webhook URL (배치별 진행 상황 전송용)
    """
    try:
        from fact_extractor import FactExtractor
        return FactExtractor().extract(work_dir, webhook_url)
    except Exception as e:
        logger.error(f"[FactExtract] 실패 (파이프라인 계속): {e}")
        return {"total_facts": 0, "inconsistencies": 0, "arithmetic_alerts": 0}


async def run_llm_correction(work_dir: Path) -> dict:
    """Pass 2: Qwen(DashScope) API로 모든 청크 비동기 교정"""
    client = AsyncOpenAI(api_key=DASHSCOPE_API_KEY, base_url=DASHSCOPE_BASE_URL)
    chunks_dir = work_dir / "chunks"
    corrections_dir = work_dir / "corrections"
    corrections_dir.mkdir(exist_ok=True)

    chunk_files = sorted(chunks_dir.glob("chunk_*.txt"))
    stats = {"total": len(chunk_files), "corrected": 0, "errors": 0}

    # Task 4: fact_summary를 루프 외부에서 한 번만 로드
    try:
        from fact_extractor import format_fact_summary
        cached_fact_summary = format_fact_summary(work_dir)
    except Exception:
        cached_fact_summary = ""

    async def process_chunk(chunk_file: Path) -> int:
        chunk_id = chunk_file.stem.replace("chunk_", "")
        chunk_text = chunk_file.read_text(encoding="utf-8")
        para_ids = parse_chunk_paragraphs(chunk_text)

        fact_section = f"\n{cached_fact_summary}\n" if cached_fact_summary else ""
        prompt = (
            f"Proofread the following Korean document chunk.\n"
            f"{fact_section}\n"
            f"IMPORTANT: Each line starts with [paragraph_id]. "
            f"Use the EXACT paragraph_id in your response. "
            f"Do NOT use numeric indices.\n\n"
            f"{chunk_text}"
        )

        try:
            response = await client.chat.completions.create(
                model=QWEN_MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": prompt},
                ],
                response_format={"type": "json_object"},
            )
            parsed = json.loads(response.choices[0].message.content)

            # 리스트로 반환된 경우 감싸기
            if isinstance(parsed, list):
                parsed = {"corrections": parsed}

            # paragraph_id 필드 보정: id → paragraph_id 매핑
            for c in parsed.get("corrections", []):
                if "paragraph_id" not in c:
                    rid = c.get("id")
                    if isinstance(rid, int) and 0 <= rid - 1 < len(para_ids):
                        c["paragraph_id"] = para_ids[rid - 1]
                    elif isinstance(rid, str) and rid.startswith("hwp_"):
                        c["paragraph_id"] = rid
                    else:
                        c["paragraph_id"] = str(rid) if rid else ""

            out_file = corrections_dir / f"chunk_{chunk_id}.json"
            out_file.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
            return len(parsed.get("corrections", []))

        except Exception as e:
            logger.error(f"  💥 섹터_{chunk_id} — Scheißße! 이 멍청한 LLM이 또 실수했어! ({e})")
            fallback = {"chunk_id": int(chunk_id), "corrections": [], "protected_terms": []}
            (corrections_dir / f"chunk_{chunk_id}.json").write_text(
                json.dumps(fallback, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return -1

    # Task 6: max_workers=1 순차 실행, RPM 6 제한 준수 (10초 간격 비동기 대기)
    completed = 0
    for i, cf in enumerate(chunk_files):
        if i > 0:
            await asyncio.sleep(10)
        res = await process_chunk(cf)
        completed += 1
        chunk_id = cf.stem.replace("chunk_", "")
        if res >= 0:
            stats["corrected"] += res
            logger.info(f"  🗡️ 섹터_{chunk_id} — Jawohl! {res}건 베어냄. 당연하지, 나니까.")
            # 섹터마다 Discord 진행 상황 보고
            await send_discord(
                f"🗡️ `{completed}/{stats['total']}` 섹터 제압 완료! "
                f"베어낸 오류: {stats['corrected']}건 | 실패: {stats['errors']}건\n"
                f"*「이 정도는 식은 죽 먹기야. 나를 누구라고 생각해?」*"
            )
        else:
            stats["errors"] += 1


    return stats


def run_apply(work_dir: Path) -> list[Path]:
    """apply_corrections.py 실행 → 최종 결과물 생성"""
    apply_script = SCRIPTS_DIR / "apply_corrections.py"
    if not apply_script.exists():
        raise RuntimeError(f"스크립트를 찾을 수 없습니다: {apply_script}")

    result = subprocess.run(
        [sys.executable, str(apply_script), "--work-dir", str(work_dir)],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        logger.error(f"[apply] stderr: {result.stderr}")
        raise RuntimeError(f"apply_corrections.py 실패 (code {result.returncode}):\n{result.stderr}")

    return list((work_dir / "output").glob("*"))


def build_zip(output_files: list[Path], job_name: str) -> io.BytesIO:
    """결과 파일들을 ZIP으로 묶어 메모리 버퍼로 반환"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in output_files:
            zf.write(f, arcname=f"{job_name}/{f.name}")
    buf.seek(0)
    return buf


# ─────────────────────────────────────────────
#  백그라운드 파이프라인 (MCP 도구에서 호출)
# ─────────────────────────────────────────────

async def run_magi_pipeline(hwpx_path: str, webhook_url: str, job_name: str, job_id: str):
    """교정 파이프라인 전체를 백그라운드에서 실행하고 결과를 Discord로 전송합니다."""
    work_dir = WORK_BASE / f"{job_id}_{job_name}"
    work_dir.mkdir(parents=True, exist_ok=True)
    hwpx_file = Path(hwpx_path)

    try:
        logger.info(f"🚀 [{job_id}] '{job_name}' 작전 개시. Ich starte jetzt — 아스카가 직접 처리한다!")
        await send_discord_result(webhook_url,
            f"⚡ **{job_name}** 교정 시작!\n"
            f"*「뭘 망설여! 내가 하면 완벽하게 끝나거든? 기다려!」*"
        )

        # 1. 전처리 (Task 1: asyncio.to_thread로 blocking I/O 래핑)
        logger.info("⚡ [1/4] 문서 해체 — 이 정도 분해는 눈 감고도 해. 에바-02 출력 100%!")
        state = await asyncio.to_thread(run_prepare, hwpx_file, work_dir)
        total_chunks = state.get("total_chunks", "?")

        # 2. 팩트 추출
        logger.info(f"🔍 [2/4] 팩트 스캔 — {total_chunks}개 섹터를 들여다본다. 숫자 하나라도 틀리면 용납 못 해!")
        await send_discord_result(webhook_url,
            f"📊 {total_chunks}개 섹터 분할 완료!\n"
            f"*「수치 불일치? 내 눈을 피할 수 있을 것 같아?」* — 팩트 스캔 중..."
        )
        fact_stats = await asyncio.to_thread(run_fact_extract, work_dir, webhook_url)

        if fact_stats["inconsistencies"] > 0 or fact_stats["arithmetic_alerts"] > 0:
            logger.warning(f"💢 Verdammt! 불일치 {fact_stats['inconsistencies']}건, 산술오류 {fact_stats['arithmetic_alerts']}건 — 이런 문서를 제출한 거야?!")
            await send_discord_result(
                webhook_url,
                f"⚠️ **일관성 경고 탐지!**\n"
                f"불일치: {fact_stats['inconsistencies']}건 | 산술오류: {fact_stats['arithmetic_alerts']}건\n"
                f"*「이런 실수를 어떻게 못 봤어?! ...뭐, 내가 다 잡아줄게.」*"
            )

        # 3. LLM 교정 (이제 비동기 함수이므로 바로 await)
        logger.info("🗡️ [3/4] 프로그레시브 나이프 발동! 오류들아, 각오해. 한 놈도 살아남지 못해!")
        stats = await run_llm_correction(work_dir)

        # 4. 결과물 생성
        logger.info("🔧 [4/4] 에바-02 재조립! 완벽한 결과물을 만들어낼게. 당연히 흠 하나 없어야지!")
        output_files = await asyncio.to_thread(run_apply, work_dir)

        # ZIP 저장
        zip_buf = build_zip(output_files, job_name)
        # ZIP 파일명: YYYY-MM-DD_HH-MM-SS_원본파일명.zip
        timestamp_str = job_id[:15]  # "20260506_142157"
        formatted_ts = f"{timestamp_str[:4]}-{timestamp_str[4:6]}-{timestamp_str[6:8]}_{timestamp_str[9:11]}-{timestamp_str[11:13]}-{timestamp_str[13:15]}"
        zip_filename = f"{formatted_ts}_{job_name}.zip"
        zip_path = work_dir / zip_filename
        zip_path.write_bytes(zip_buf.getbuffer())

        final_message = (
            f"✅ **교정 완료!** `{job_name}`\n"
            f"📊 교정: {stats['corrected']}건 | 오류: {stats['errors']}건\n"
            f"🔍 일관성: 불일치 {fact_stats['inconsistencies']}건 | 산술오류 {fact_stats['arithmetic_alerts']}건\n"
            f"📦 결과 ZIP (교정본 + 대조표 + 일관성검증.csv)"
        )
        await send_discord_result(webhook_url, final_message, zip_path)
        logger.info(f"完璧！天才だもの！ '{job_name}' 작전 성공. 처음부터 결과는 정해져 있었어.")

    except Exception as e:
        logger.error(f"🚨 Nein, NEIN!! 에바-02 격추! ...이건 내 탓이 아니야! 시스템 문제야! — {e}")
        await send_discord_result(webhook_url, f"🚨 교정 중 오류 발생: {e}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ─────────────────────────────────────────────
#  REST 엔드포인트
# ─────────────────────────────────────────────

@app.get("/health")
async def health():
    """서버 상태 및 설정 확인"""
    return {
        "status": "ok",
        "model": QWEN_MODEL,
        "endpoint": DASHSCOPE_BASE_URL,
        "api_key_set": bool(DASHSCOPE_API_KEY),
        "prompt_loaded": bool(SYSTEM_PROMPT),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/proofread")
async def proofread(file: UploadFile = File(...)):
    """
    HWPX 파일을 받아 전체 교정 파이프라인을 실행하고
    결과 파일들(교정완료.hwpx, 대조표.csv 등)을 ZIP으로 반환합니다.
    """
    if not file.filename.lower().endswith(".hwpx"):
        raise HTTPException(status_code=400, detail="HWPX(.hwpx) 파일만 지원합니다.")

    job_name = Path(file.filename).stem
    job_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    work_dir = WORK_BASE / f"{job_id}_{job_name}"
    work_dir.mkdir(parents=True, exist_ok=True)
    hwpx_path = work_dir / file.filename

    try:
        content = await file.read()
        hwpx_path.write_bytes(content)
        logger.info(f"🔴 출격 명령 수신: {file.filename} ({len(content):,} bytes) — 흥, 뭐든 던져봐. 다 처리해줄게.")

        # 1. 전처리
        logger.info("⚡ [1/4] AT 필드 전개! 문서를 해체한다 — 에바-02의 힘을 보여줄게!")
        state = await asyncio.to_thread(run_prepare, hwpx_path, work_dir)
        total_chunks = state.get("total_chunks", "?")
        logger.info(f"   → 총 {total_chunks}개 섹터 확보. Perfekt!")

        # 2. 팩트 추출
        logger.info("🔍 [2/4] 팩트 스캔 — 수치 하나, 날짜 하나, 기관명 하나. 전부 내 눈 앞에서 도망칠 수 없어!")
        await send_discord(
            f"⚡ **{file.filename}** 교정 시작!\n"
            f"📊 {total_chunks}개 섹터 확보 — 팩트 스캔 개시!\n"
            f"*「내가 찾아낼 거야. 반드시.」*"
        )
        fact_stats = await asyncio.to_thread(run_fact_extract, work_dir, webhook_url)
        logger.info(
            f"   → 팩트 {fact_stats['total_facts']}건 추출 | "
            f"불일치 {fact_stats['inconsistencies']}건 | "
            f"산술오류 {fact_stats['arithmetic_alerts']}건"
        )
        if fact_stats["inconsistencies"] > 0 or fact_stats["arithmetic_alerts"] > 0:
            await send_discord(
                f"⚠️ 일관성 경고 탐지!\n"
                f"  불일치: {fact_stats['inconsistencies']}건 | "
                f"산술오류: {fact_stats['arithmetic_alerts']}건\n"
                f"교정 시 자동으로 플래깅됩니다."
            )

        # 3. LLM 교정
        logger.info(f"🗡️ [3/4] 프로그레시브 나이프 발동!! 오류들아 각오해 — {QWEN_MODEL} 출력 최대!!")
        await send_discord(
            f"🗡️ LLM 교정 돌입! ({QWEN_MODEL}) — {total_chunks}개 섹터 전부 베어낼게!\n"
            f"*「나한테 어설픈 오탈자 따위가 통할 것 같아?」*"
        )
        stats = await run_llm_correction(work_dir)
        logger.info(f"   → {stats['total']}섹터 처리, {stats['corrected']}건 베어냄, {stats['errors']}건 오류")

        # 4. 결과물 생성
        logger.info("🔧 [4/4] 에바-02 재조립 — 완벽한 결과물이 아니면 내놓지도 않아!")
        await send_discord("🔧 최종 조립 중! *「이게 진짜 완성본이야. 감사히 받아.」*")
        output_files = await asyncio.to_thread(run_apply, work_dir)
        logger.info(f"   → {len(output_files)}개 결과물 생성. 당연히 흠 없이.")

        # ZIP 패키징
        zip_buf = build_zip(output_files, job_name)
        # ZIP 파일명: YYYY-MM-DD_HH-MM-SS_원본파일명.zip
        timestamp_str = job_id[:15]  # "20260506_142157"
        formatted_ts = f"{timestamp_str[:4]}-{timestamp_str[4:6]}-{timestamp_str[6:8]}_{timestamp_str[9:11]}-{timestamp_str[11:13]}-{timestamp_str[13:15]}"
        zip_filename = f"{formatted_ts}_{job_name}.zip"

        logger.info(f"完璧！天才だもの！ 작전 완료: {zip_filename} — 내가 하면 이렇게 돼.")
        await send_discord(
            f"✅ **교정 완료!** `{file.filename}`\n"
            f"📊 교정: {stats['corrected']}건 | 오류: {stats['errors']}건\n"
            f"🔍 일관성: 불일치 {fact_stats['inconsistencies']}건 | 산술오류 {fact_stats['arithmetic_alerts']}건"
        )

        encoded_filename = urllib.parse.quote(zip_filename)
        summary_text = (
            f"교정 완료: {job_name} | "
            f"교정: {stats['corrected']}건 | "
            f"일관성 경고: {fact_stats['inconsistencies'] + fact_stats['arithmetic_alerts']}건"
        )

        return StreamingResponse(
            zip_buf,
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename=\"{encoded_filename}\"; filename*=UTF-8''{encoded_filename}",
                "X-Proofread-Summary": urllib.parse.quote(summary_text),
            },
        )

    except RuntimeError as e:
        logger.error(f"🚨 Nein!! 에바-02 격추!! ...분해. 절대 용납 못 해. — {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ─────────────────────────────────────────────
#  직접 실행
# ─────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("proofread_server:app", host="0.0.0.0", port=8000, reload=False)
