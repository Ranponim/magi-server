#!/usr/bin/env python3
"""
apply_corrections.py — Pass 4: 교정 JSON → HWPX 재조립 + 결과물 생성
=====================================================================
결과물:
  - {stem}_교정완료.hwpx      (서식 보존 교정본)
  - {stem}_교정대조표.csv     (오탈자 교정 내역)
  - {stem}_일관성검증.csv     (불일치 항목 + 추정수정안, 사람이 최종 판단)
  - {stem}_팩트테이블.json    (Pass 1 추출 팩트 레지스트리)
"""

import csv
import json
import logging
import shutil
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from lxml import etree

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

# OWPML 네임스페이스 전체 버전
NS = {
    'hp':  'http://www.hancom.co.kr/hwpml/2011/paragraph',
    'hp10':'http://www.hancom.co.kr/hwpml/2016/paragraph',
    'hp12':'http://www.hancom.co.kr/hwpml/2012/paragraph',
}
ALL_NS_PREFIXES = ['hp', 'hp10', 'hp12']


class HWPXApplier:
    def __init__(self, work_dir: str | Path):
        self.work_dir = Path(work_dir)
        self.metadata = json.loads((self.work_dir / "metadata.json").read_text(encoding="utf-8"))
        self.source_hwpx = Path(self.metadata['source'])
        self.corrections = self._load_corrections()
        self.applied_count = 0

    # ──────────────────────────────────────────
    #  교정 JSON 로드
    # ──────────────────────────────────────────

    def _load_corrections(self) -> dict:
        """corrections/*.json → {paragraph_id: [correction_dict, ...]}"""
        corrs: dict[str, list[dict]] = {}
        corrections_dir = self.work_dir / "corrections"
        if not corrections_dir.exists():
            return corrs
        for f in corrections_dir.glob("*.json"):
            data = json.loads(f.read_text(encoding="utf-8"))
            for c in data.get('corrections', []):
                pid = c.get('paragraph_id', '')
                if pid:
                    corrs.setdefault(pid, []).append(c)
        return corrs

    # ──────────────────────────────────────────
    #  메인: apply()
    # ──────────────────────────────────────────

    def apply(self):
        logger.info(f"🔧 [4/4] 에바 재조립 — {self.source_hwpx.name}")
        output_dir = self.work_dir / "output"
        output_dir.mkdir(exist_ok=True)

        stem = self.source_hwpx.stem
        output_hwpx = output_dir / f"{stem}_교정완료.hwpx"
        report_csv  = output_dir / f"{stem}_교정대조표.csv"

        applied_list: list[list] = []

        with ZipFile(self.source_hwpx, 'r') as zin, \
             ZipFile(output_hwpx, 'w', compression=ZIP_DEFLATED) as zout:

            for item in zin.infolist():
                content = zin.read(item.filename)

                if item.filename.startswith('Contents/section') and item.filename.endswith('.xml'):
                    root = etree.fromstring(content)
                    modified = False

                    for ns_prefix in ALL_NS_PREFIXES:
                        for p in root.xpath(f'//{ns_prefix}:p', namespaces=NS):
                            pid = p.get('id')
                            if pid and pid in self.corrections:
                                for corr in self.corrections[pid]:
                                    original  = corr.get('original', '')
                                    corrected = corr.get('corrected', '')
                                    reason    = corr.get('reason', '')
                                    flag      = corr.get('inconsistency', False)

                                    if original and corrected and original != corrected:
                                        if self._update_paragraph(p, original, corrected):
                                            applied_list.append([
                                                pid, original, corrected, reason,
                                                '⚠️불일치' if flag else ''
                                            ])
                                            modified = True
                                            self.applied_count += 1

                    if modified:
                        content = etree.tostring(root, encoding='utf-8', xml_declaration=True)

                zout.writestr(item, content)

        self._write_correction_report(report_csv, applied_list)
        self._write_consistency_report(output_dir, stem)
        self._copy_fact_table(output_dir, stem)

        logger.info(f"完璧！天才だもの！ {self.applied_count}건 교정 적용 완료.")

    # ──────────────────────────────────────────
    #  서식 보존 교정 — 문자열 치환 방식
    # ──────────────────────────────────────────

    def _update_paragraph(self, p_elem, original: str, corrected: str) -> bool:
        """
        original → corrected 문자열 치환.
        각 <hp:t> 런을 순회하며 original이 포함된 런에서만 치환하므로
        다른 런의 볼드/색상 등 서식이 그대로 유지됩니다.
        """
        for ns_prefix in ALL_NS_PREFIXES:
            for t in p_elem.xpath(f'.//{ns_prefix}:t', namespaces=NS):
                if t.text and original in t.text:
                    t.text = t.text.replace(original, corrected, 1)
                    return True
        return False

    # ──────────────────────────────────────────
    #  결과물 생성
    # ──────────────────────────────────────────

    def _write_correction_report(self, path: Path, data: list[list]):
        """교정대조표.csv — 오탈자 교정 전체 목록"""
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['단락ID', '원본', '교정', '사유', '일관성경고'])
            writer.writerows(data)
        logger.info(f"  → 교정대조표.csv 생성 ({len(data)}건)")

    def _write_consistency_report(self, output_dir: Path, stem: str):
        """
        일관성검증.csv — 불일치 항목 + 추정수정안.
        ⚠️ 자동 교정하지 않음. 사람이 최종 판단.
        """
        alerts_path = self.work_dir / "alerts.json"
        if not alerts_path.exists():
            logger.info("  → alerts.json 없음, 일관성검증.csv 생략")
            return

        alerts: list[dict] = json.loads(alerts_path.read_text(encoding="utf-8"))
        if not alerts:
            logger.info("  → 일관성 경고 없음")
            return

        csv_path = output_dir / f"{stem}_일관성검증.csv"
        with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['심각도', '유형', '항목', '발견된 값들', '위치(단락ID)', '추정수정안', '비고'])

            for a in alerts:
                sev  = a.get('severity', '')
                atype = a.get('type', '')

                if atype == 'ARITHMETIC_MISMATCH':
                    writer.writerow([sev, '산술오류', a.get('key',''), a.get('desc',''),
                                     '', '합계 재검토 필요', '자동교정 불가 — 원본 확인 필수'])

                elif atype == 'NAME_INCONSISTENCY':
                    writer.writerow([sev, '명칭혼용', a.get('key',''), a.get('desc',''),
                                     '', '신규 명칭으로 통일 권장', ''])

                else:  # VALUE_INCONSISTENCY
                    vals    = ' vs '.join(a.get('values', []))
                    entries = a.get('entries', [])
                    locs    = '; '.join(e.get('para_id','') for e in entries)

                    # 추정 수정안: 가장 많이 등장한 값 (다수결)
                    from collections import Counter
                    val_counts = Counter(e['value'] for e in entries)
                    most_common_val, cnt = val_counts.most_common(1)[0]
                    suggestion = (
                        f"{most_common_val} (최다 {cnt}회)"
                        if len(val_counts) > 1
                        else "확인 필요"
                    )
                    writer.writerow([sev, '값불일치', a.get('key',''), vals,
                                     locs, suggestion, '⚠️ AI 추정 — 최종 판단은 사람이'])

        logger.info(f"  → 일관성검증.csv 생성 ({len(alerts)}건)")

    def _copy_fact_table(self, output_dir: Path, stem: str):
        """팩트테이블.json을 output으로 복사"""
        src = self.work_dir / "fact_table.json"
        if src.exists():
            shutil.copy2(src, output_dir / f"{stem}_팩트테이블.json")
            logger.info("  → 팩트테이블.json 복사 완료")


# ──────────────────────────────────────────────────
#  단독 실행
# ──────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True)
    args = parser.parse_args()
    HWPXApplier(args.work_dir).apply()
