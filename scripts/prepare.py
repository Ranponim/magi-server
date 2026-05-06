#!/usr/bin/env python3
import os
import sys
import json
import argparse
import shutil
import logging
from pathlib import Path
from zipfile import ZipFile
from lxml import etree

# Logging setup
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

# Namespaces (OWPML / KS X 6101)
NS = {
    'hp':  'http://www.hancom.co.kr/hwpml/2011/paragraph',
    'hc':  'http://www.hancom.co.kr/hwpml/2011/core',
    'hh':  'http://www.hancom.co.kr/hwpml/2011/history',
    'hm':  'http://www.hancom.co.kr/hwpml/2011/metadata',
    'hp10':'http://www.hancom.co.kr/hwpml/2016/paragraph',
    'hp12':'http://www.hancom.co.kr/hwpml/2012/paragraph',
}

# namespace prefix → uri mapping (역방향, xpath 사용 시)
NS_URIS = {v: k for k, v in NS.items()}


class HWPXPreparer:
    def __init__(self, hwpx_path, work_dir):
        self.hwpx_path = Path(hwpx_path)
        self.work_dir = Path(work_dir)
        self.chunks_dir = self.work_dir / "chunks"
        self.images_dir = self.work_dir / "images"
        self.paragraphs = []  # {"id", "section", "text", "type"}
        self._tbl_counter = 0

    def prepare(self):
        logger.info(f"⚡ [1/4] AT 필드 전개 — {self.hwpx_path.name}")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.chunks_dir.mkdir(exist_ok=True)
        self.images_dir.mkdir(exist_ok=True)

        with ZipFile(self.hwpx_path, 'r') as z:
            # 이미지 추출
            for name in z.namelist():
                if name.startswith('BinData/'):
                    z.extract(name, self.work_dir)
                    src = self.work_dir / name
                    if src.exists():
                        shutil.move(str(src), str(self.images_dir / Path(name).name))

            # 섹션 파일 파싱
            sections = sorted([
                f for f in z.namelist()
                if f.startswith('Contents/section') and f.endswith('.xml')
            ])
            for section_path in sections:
                xml_content = z.read(section_path)
                self._parse_section(xml_content, section_path)

        self._save_chunks()
        self._save_metadata()
        logger.info(
            f"完璧！ {len(self.paragraphs)}개 단락·표, "
            f"{len(list(self.chunks_dir.glob('*.txt')))}개 섹터 생성 완료."
        )

    # ──────────────────────────────────────────
    #  섹션 파싱 (단락 + 테이블)
    # ──────────────────────────────────────────

    def _parse_section(self, xml_content: bytes, section_path: str):
        root = etree.fromstring(xml_content)

        # 실제 문서에서 사용된 네임스페이스 prefix를 동적으로 탐지
        active_prefixes = self._detect_ns_prefixes(root)

        for ns_prefix in active_prefixes:
            # ── 테이블 먼저 처리 (단락 처리 전에 tbl ID를 기록해 중복 방지) ──
            tbl_para_ids = set()
            for tbl in root.xpath(f'//{ns_prefix}:tbl', namespaces=NS):
                entry = self._build_table_entry(tbl, ns_prefix, section_path)
                if entry:
                    self.paragraphs.append(entry)
                    # tbl 내부 <p> id 목록 기록 (단락 처리 시 제외)
                    for p in tbl.xpath(f'.//{ns_prefix}:p', namespaces=NS):
                        pid = p.get('id')
                        if pid:
                            tbl_para_ids.add(pid)

            # ── 일반 단락 처리 ──
            for p in root.xpath(f'//{ns_prefix}:p', namespaces=NS):
                para_id = p.get('id')
                if para_id in tbl_para_ids:
                    continue  # 테이블 내부 단락은 이미 처리됨

                texts = []
                for t in p.xpath(f'.//{ns_prefix}:t', namespaces=NS):
                    if t.text:
                        texts.append(t.text)
                content = "".join(texts).strip()
                if content:
                    self.paragraphs.append({
                        "id": para_id or f"p_{len(self.paragraphs)}",
                        "section": section_path,
                        "text": content,
                        "type": "paragraph",
                    })

    def _detect_ns_prefixes(self, root) -> list[str]:
        """XML에서 실제 사용 중인 hp/hp10/hp12 prefix 반환"""
        used = []
        for prefix in ['hp', 'hp10', 'hp12']:
            uri = NS.get(prefix, '')
            # root 하위에 해당 ns의 요소가 있는지 빠르게 확인
            if root.xpath(f'//{prefix}:p', namespaces=NS):
                used.append(prefix)
        return used or ['hp']  # fallback

    # ──────────────────────────────────────────
    #  테이블 → 마크다운 표 변환
    # ──────────────────────────────────────────

    def _build_table_entry(self, tbl_elem, ns_prefix: str, section_path: str) -> dict | None:
        """<hp:tbl> 요소를 마크다운 표로 변환하여 단락 항목으로 반환"""
        self._tbl_counter += 1
        tbl_id = tbl_elem.get('id') or f"tbl_{self._tbl_counter}"

        rows = []
        for tr in tbl_elem.findall(f'{{{NS[ns_prefix]}}}tr'):
            cells = []
            for tc in tr.findall(f'{{{NS[ns_prefix]}}}tc'):
                cell_texts = []
                for t in tc.iter(f'{{{NS[ns_prefix]}}}t'):
                    if t.text:
                        cell_texts.append(t.text)
                cells.append(" ".join(cell_texts).strip())
            if cells:
                rows.append(cells)

        if not rows:
            return None

        # 열 수를 최대값으로 통일
        max_cols = max(len(r) for r in rows)
        for r in rows:
            while len(r) < max_cols:
                r.append("")

        # 마크다운 표 생성
        md_lines = []
        md_lines.append("| " + " | ".join(rows[0]) + " |")
        md_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
        for row in rows[1:]:
            md_lines.append("| " + " | ".join(row) + " |")

        return {
            "id": tbl_id,
            "section": section_path,
            "text": "\n".join(md_lines),
            "type": "table",
        }

    # ──────────────────────────────────────────
    #  청크 분할 및 저장
    # ──────────────────────────────────────────

    def _save_chunks(self, size: int = 15):
        """
        15단락씩 분할. 단, 테이블(type=="table")은 분리하지 않고
        이전 청크에 합친다 (최대 크기 20까지 허용).
        """
        chunks: list[list[dict]] = []
        current: list[dict] = []

        for p in self.paragraphs:
            if p["type"] == "table" and current and len(current) < 20:
                # 테이블은 이전 청크에 붙임
                current.append(p)
            else:
                if len(current) >= size:
                    chunks.append(current)
                    current = []
                current.append(p)

        if current:
            chunks.append(current)

        for chunk_idx, chunk in enumerate(chunks, start=1):
            chunk_file = self.chunks_dir / f"chunk_{chunk_idx:03d}.txt"
            with open(chunk_file, 'w', encoding='utf-8') as f:
                for p in chunk:
                    if p["type"] == "table":
                        f.write(f"[{p['id']}] [TABLE]\n{p['text']}\n[/TABLE]\n")
                    else:
                        f.write(f"[{p['id']}] {p['text']}\n")

    # ──────────────────────────────────────────
    #  메타데이터 저장
    # ──────────────────────────────────────────

    def _save_metadata(self):
        chunk_count = len(list(self.chunks_dir.glob('chunk_*.txt')))
        with open(self.work_dir / "metadata.json", 'w', encoding='utf-8') as f:
            json.dump({
                "source": str(self.hwpx_path),
                "paragraphs": self.paragraphs,
            }, f, ensure_ascii=False, indent=2)
        with open(self.work_dir / "state.json", 'w', encoding='utf-8') as f:
            json.dump({"total_chunks": chunk_count}, f)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("hwpx")
    parser.add_argument("--work-dir", default=".proofread")
    args = parser.parse_args()
    HWPXPreparer(args.hwpx, args.work_dir).prepare()
