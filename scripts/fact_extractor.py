#!/usr/bin/env python3
"""
fact_extractor.py — Pass 1: 소형 LLM 팩트 추출 + 산술 검증
=============================================================
입력: work_dir/metadata.json
출력: work_dir/fact_table.json, work_dir/alerts.json
"""

import json
import logging
import os
import re
import time
from pathlib import Path

import httpx
from openai import OpenAI

logger = logging.getLogger(__name__)

DASHSCOPE_API_KEY  = os.getenv("BAILIAN_CODING_PLAN_API_KEY", "")
DASHSCOPE_BASE_URL = "https://coding-intl.dashscope.aliyuncs.com/v1"
FACT_MODEL         = "qwen3.5-plus"

# ──────────────────────────────────────────────────
#  소형 LLM 팩트 추출 프롬프트
# ──────────────────────────────────────────────────

FACT_EXTRACT_SYSTEM = """당신은 한국 정부 제출용 학술 보고서 (고고학 발굴조사 보고서 등) 에서
수치·행정·일정 정보를 JSON 으로 추출하는 전문가입니다.

다음 6 가지 카테고리의 팩트를 **빠짐없이** 추출하세요:
1. admin   - 허가번호 (발굴허가, 문화재청 허가번호 등), 사업명, 조사기관명
2. area    - 면적 수치 (총 조사면적, 지점별 면적, 단위 포함)
3. date    - 날짜, 기간, 실조사일수, 착수일/완료일
4. quantity- 유구 수, 유물 수, 출토 수량 등 통계
5. science - 방사성탄소연대 (AD/BP), 자연과학 측정치, ±오차 포함
6. names   - 유적명, 기관명 (변경 전후 모두), 조사단원·자문위원 인명

반환 형식 (JSON only, no markdown fences):
{
  "facts": [
    {
      "category": "area",
      "key": "총 조사면적",
      "value": "1,520㎡",
      "para_id": "hwp_p_0012",
      "context": "앞뒤 문맥 20 자"
    }
  ]
}

규칙:
- 같은 팩트가 여러 곳에 나오면 각각 별도 항목으로 추출 (para_id 다름)
- para_id 는 각 줄 맨 앞의 [ID] 에서 가져올 것
- 숫자·단위·날짜는 원문 그대로 유지 (변환 금지)
- 테이블 ([TABLE]...[/TABLE]) 안의 수치도 반드시 추출
- 없는 카테고리는 해당 facts 항목 생략 (빈 배열 금지)"""


# ──────────────────────────────────────────────────
#  FactExtractor
# ──────────────────────────────────────────────────

class FactExtractor:
    def __init__(self):
        self.client = OpenAI(
            api_key=DASHSCOPE_API_KEY,
            base_url=DASHSCOPE_BASE_URL,
        )

    def extract(self, work_dir: Path, webhook_url: str = None) -> dict:
        """전체 파이프라인 실행 → fact_table.json + alerts.json 저장
        
        Args:
            work_dir: 작업 디렉토리
            webhook_url: 선택적 Discord Webhook URL (배치별 진행 상황 전송용)
        """
        metadata = json.loads((work_dir / "metadata.json").read_text(encoding="utf-8"))
        paragraphs = metadata["paragraphs"]

        logger.info(f"🔍 총 {len(paragraphs)}개 단락·표에서 팩트 추출 시작")
        
        # 배치 시작 Discord 보고
        if webhook_url:
            try:
                httpx.post(webhook_url, json={
                    "content": f"🔍 총 {len(paragraphs)}개 단락에서 팩트 추출 시작!\n*「수치 불일치? 내 눈을 피할 수 있을 것 같아?」*",
                    "username": "MAGI"
                }, timeout=5.0)
            except:
                pass  # Discord 실패는 계속 진행

        # 50 단락씩 배치로 소형 LLM 호출
        all_facts: list[dict] = []
        batch_size = 50
        batches = [paragraphs[i:i+batch_size] for i in range(0, len(paragraphs), batch_size)]

        for idx, batch in enumerate(batches, start=1):
            logger.info(f"  배치 {idx}/{len(batches)} 처리 중...")
            text_block = self._build_text_block(batch)
            facts = self._call_llm(text_block)
            all_facts.extend(facts)
            
            # 배치 완료 시 Discord 보고
            if webhook_url:
                try:
                    batch_facts = len(facts)
                    httpx.post(webhook_url, json={
                        "content": f"📊 `배치 {idx}/{len(batches)}` 완료! 이번 배치에서 {batch_facts}개 팩트 추출\n*「내 눈을 피할 수 있을 것 같아?」*",
                        "username": "MAGI"
                    }, timeout=5.0)
                except:
                    pass  # Discord 실패는 계속 진행
            
            if idx < len(batches):
                time.sleep(2)  # 소형 LLM rate limit 여유

        logger.info(f"  → 총 {len(all_facts)}개 팩트 추출")

        # 레지스트리 구축: key → [entries]
        registry: dict[str, list[dict]] = {}
        for f in all_facts:
            key = f.get("key", "")
            if not key:
                continue
            registry.setdefault(key, []).append(f)

        # 불일치 탐지
        inconsistencies = self._detect_inconsistencies(registry)

        # 산술 검증 (코드 기반, LLM 없음)
        arithmetic_alerts = self._verify_arithmetic(registry)

        # 저장
        fact_table = {"registry": registry, "total_facts": len(all_facts)}
        alerts = inconsistencies + arithmetic_alerts

        (work_dir / "fact_table.json").write_text(
            json.dumps(fact_table, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (work_dir / "alerts.json").write_text(
            json.dumps(alerts, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        logger.info(f"  → 불일치 {len(inconsistencies)}건, 산술 오류 {len(arithmetic_alerts)}건")

        return {
            "total_facts": len(all_facts),
            "inconsistencies": len(inconsistencies),
            "arithmetic_alerts": len(arithmetic_alerts),
        }

    # ──────────────────────────────────────────
    #  내부 메서드
    # ──────────────────────────────────────────

    def _build_text_block(self, paragraphs: list[dict]) -> str:
        lines = []
        for p in paragraphs:
            if p.get("type") == "table":
                lines.append(f"[{p['id']}] [TABLE]\n{p['text']}\n[/TABLE]")
            else:
                lines.append(f"[{p['id']}] {p['text']}")
        return "\n".join(lines)

    def _call_llm(self, text_block: str) -> list[dict]:
        try:
            resp = self.client.chat.completions.create(
                model=FACT_MODEL,
                messages=[
                    {"role": "system", "content": FACT_EXTRACT_SYSTEM},
                    {"role": "user",   "content": text_block},
                ],
                response_format={"type": "json_object"},
            )
            raw = resp.choices[0].message.content
            parsed = json.loads(raw)
            return parsed.get("facts", [])
        except Exception as e:
            logger.error(f"  ⚠️ 팩트 추출 LLM 오류: {e}")
            return []

    def _detect_inconsistencies(self, registry: dict) -> list[dict]:
        """같은 key 에 다른 value 가 있으면 불일치 항목으로 반환"""
        results = []
        for key, entries in registry.items():
            values = list({e["value"] for e in entries})
            if len(values) > 1:
                category = entries[0].get("category", "unknown")
                results.append({
                    "type": "VALUE_INCONSISTENCY",
                    "severity": self._severity(category),
                    "key": key,
                    "values": values,
                    "entries": entries,
                })
        # 심각도 순 정렬
        sev_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
        results.sort(key=lambda x: sev_order.get(x["severity"], 9))
        return results

    def _verify_arithmetic(self, registry: dict) -> list[dict]:
        """산술 일관성 검증 (LLM 없이 코드로)"""
        alerts = []

        # ── 면적 합계 검증: Σ(지점별 면적) == 총 조사면적 ──
        total_key  = next((k for k in registry if "총" in k and "면적" in k), None)
        detail_keys = [k for k in registry if re.search(r'\d 지점', k) and "면적" in k]

        if total_key and detail_keys:
            total_val  = self._parse_number(registry[total_key][0]["value"])
            detail_sum = sum(
                self._parse_number(registry[k][0]["value"]) or 0
                for k in detail_keys
            )
            if total_val and detail_sum and abs(total_val - detail_sum) > 0.5:
                alerts.append({
                    "type": "ARITHMETIC_MISMATCH",
                    "severity": "CRITICAL",
                    "key": "면적 합계",
                    "desc": (
                        f"총 조사면적 {total_val}㎡ ≠ "
                        f"지점별 합계 {detail_sum}㎡ "
                        f"(차이: {abs(total_val - detail_sum):.1f}㎡)"
                    ),
                    "entries": [registry[total_key][0]] + [registry[k][0] for k in detail_keys],
                })

        # ── 기관명 혼용 검증 ──
        inst_keys = [k for k in registry if "기관" in k or "연구원" in k]
        all_inst_vals = set()
        for k in inst_keys:
            for e in registry[k]:
                all_inst_vals.add(e["value"])
        if len(all_inst_vals) > 1:
            alerts.append({
                "type": "NAME_INCONSISTENCY",
                "severity": "HIGH",
                "key": "조사기관명",
                "desc": f"기관명 혼용 탐지: {all_inst_vals}",
                "entries": [],
            })

        return alerts

    @staticmethod
    def _severity(category: str) -> str:
        return {
            "admin":    "CRITICAL",
            "area":     "CRITICAL",
            "date":     "HIGH",
            "quantity": "HIGH",
            "science":  "MEDIUM",
            "names":    "MEDIUM",
        }.get(category, "LOW")

    @staticmethod
    def _parse_number(s: str) -> float | None:
        try:
            cleaned = re.sub(r'[^\d.]', '', s.replace(',', ''))
            return float(cleaned) if cleaned else None
        except Exception:
            return None


# ──────────────────────────────────────────────────
#  Pass 2 프롬프트 동봉용 팩트 요약 포맷터
# ──────────────────────────────────────────────────

def format_fact_summary(work_dir: Path, max_items: int = 20) -> str:
    """alerts.json 을 읽어 LLM 프롬프트에 삽입할 경고 문자열 반환"""
    alerts_path = work_dir / "alerts.json"
    if not alerts_path.exists():
        return ""

    alerts: list[dict] = json.loads(alerts_path.read_text(encoding="utf-8"))
    if not alerts:
        return ""

    lines = ["⚠️ DOCUMENT-WIDE CONSISTENCY ALERTS (detected before proofreading):"]
    for a in alerts[:max_items]:
        sev = a.get("severity", "")
        if a.get("type") == "ARITHMETIC_MISMATCH":
            lines.append(f"  [{sev}][산술오류] {a['desc']}")
        elif a.get("type") == "NAME_INCONSISTENCY":
            lines.append(f"  [{sev}][명칭혼용] {a['desc']}")
        else:
            vals = " vs ".join(a.get("values", []))
            lines.append(f"  [{sev}] '{a['key']}' 값 불일치: {vals}")

    lines.append(
        "\n위 항목 중 이 청크에 해당하는 내용이 있으면, "
        "교정 JSON 의 해당 항목에 \"inconsistency\": true 필드를 추가하세요."
    )
    return "\n".join(lines)


# ──────────────────────────────────────────────────
#  단독 실행 (테스트용)
# ──────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')

    parser = argparse.ArgumentParser(description="Pass 1: 팩트 추출 + 산술 검증")
    parser.add_argument("--work-dir", required=True, help="prepare.py 가 생성한 work_dir 경로")
    args = parser.parse_args()

    extractor = FactExtractor()
    result = extractor.extract(Path(args.work_dir))
    print(f"\n📊 결과: 팩트 {result['total_facts']}건 | "
          f"불일치 {result['inconsistencies']}건 | "
          f"산술오류 {result['arithmetic_alerts']}건")
