#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Filter and collapse redundant PlantPAN motif hits by promoter and TF family.

Supports:
  1) Native tab-delimited PlantPAN result tables.
  2) A plain-text copy of a terminal `less -S` table (for example, the sample
     shared in this conversation). For reliable parsing, prefer the original TSV.

Coordinates are treated as 1-based inclusive. End = Position + len(Hit sequence) - 1.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


HEADER_ALIASES = {
    "sequence id": "sequence_id",
    "sequence_id": "sequence_id",
    "motif id": "motif_id",
    "motif_id": "motif_id",
    "source": "source",
    "place name": "place_name",
    "place_name": "place_name",
    "family": "family",
    "position": "position",
    "strand": "strand",
    "score": "score",
    "hit sequence": "hit_sequence",
    "hit_sequence": "hit_sequence",
    "species": "species",
}

FLOAT_RE = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


@dataclass
class Hit:
    promoter_id: str
    motif_id: str
    source: str
    family: str
    start: int
    end: int
    strand: str
    score: float
    hit_sequence: str
    species: str

    @property
    def length(self) -> int:
        return self.end - self.start + 1


@dataclass
class Cluster:
    anchor: Hit
    hits: List[Hit] = field(default_factory=list)
    start: int = 0
    end: int = 0

    def __post_init__(self) -> None:
        if not self.hits:
            self.hits = [self.anchor]
        if self.start == 0 and self.end == 0:
            self.start = self.anchor.start
            self.end = self.anchor.end

    def add(self, hit: Hit) -> None:
        self.hits.append(hit)
        self.start = min(self.start, hit.start)
        self.end = max(self.end, hit.end)


def norm_header(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def find_header(lines: List[str]) -> Tuple[int, List[str], bool]:
    """Return header line index, canonical column names, and whether TSV."""
    for i, raw in enumerate(lines):
        line = raw.rstrip("\r\n\ufeff")
        if "Sequence ID" not in line or "Motif ID" not in line or "Hit sequence" not in line:
            continue
        is_tsv = "\t" in line
        parts = [x.strip() for x in line.split("\t")] if is_tsv else re.split(r"\s{2,}", line.strip())
        canonical = [HEADER_ALIASES.get(norm_header(x), norm_header(x)) for x in parts]
        if "sequence_id" in canonical and "motif_id" in canonical and "hit_sequence" in canonical:
            return i, canonical, is_tsv
    raise ValueError("未找到 PlantPAN 表头（至少需要 Sequence ID、Motif ID、Hit sequence）。")


def parse_tab_row(line: str, columns: List[str]) -> Dict[str, str]:
    values = next(csv.reader([line.rstrip("\r\n")], delimiter="\t"))
    if len(values) < len(columns):
        values += [""] * (len(columns) - len(values))
    # Some exports may contain an extra trailing empty column; ignore extras.
    return {col: values[i].strip() if i < len(values) else "" for i, col in enumerate(columns)}


def parse_console_row(line: str) -> Optional[Dict[str, str]]:
    """Parse the fixed-width-ish whitespace rendering produced by `less -S`.

    In the shared example the PLACE Name field is empty, so Source and Motif ID
    appear together and the Family/Position columns are separated by spaces.
    """
    s = line.rstrip("\r\n")
    prefix = re.match(
        r"^(?P<sequence>\S+)\s{2,}(?P<motif>\S+)\s+(?P<source>PWM|PLACE)\s+(?P<rest>.*)$",
        s,
        flags=re.IGNORECASE,
    )
    if not prefix:
        return None

    tail = re.match(
        rf"^(?P<family>.*?)\s+(?P<position>\d+)\s+(?P<strand>[+-])\s+"
        rf"(?P<score>{FLOAT_RE})\s+(?P<hit>\S+)\s+(?P<species>.+?)\s*$",
        prefix.group("rest"),
    )
    if not tail:
        return None

    return {
        "sequence_id": prefix.group("sequence"),
        "motif_id": prefix.group("motif"),
        "source": prefix.group("source").upper(),
        "place_name": "",
        "family": tail.group("family").strip(),
        "position": tail.group("position"),
        "strand": tail.group("strand"),
        "score": tail.group("score"),
        "hit_sequence": tail.group("hit"),
        "species": tail.group("species").strip(),
    }


def parse_record(record: Dict[str, str], line_number: int) -> Hit:
    required = ["sequence_id", "motif_id", "source", "family", "position", "strand", "score", "hit_sequence"]
    missing = [k for k in required if not record.get(k, "").strip()]
    if missing:
        raise ValueError(f"缺少字段: {', '.join(missing)}")

    promoter_id = record["sequence_id"].strip()
    motif_id = record["motif_id"].strip()
    source = record["source"].strip().upper()
    family = record["family"].strip()
    strand = record["strand"].strip()
    hit_sequence = record["hit_sequence"].strip()

    try:
        start = int(record["position"].strip())
        score = float(record["score"].strip())
    except ValueError as exc:
        raise ValueError(f"Position/Score 无法解析: {exc}") from exc

    if start < 1:
        raise ValueError(f"Position={start}，但脚本按 1-based 坐标处理，起点必须 >= 1")
    if not re.fullmatch(r"[+-]", strand):
        raise ValueError(f"无法识别 Strand: {strand!r}")
    if not hit_sequence or hit_sequence in {"-", "."}:
        raise ValueError("Hit sequence 为空，无法计算区间终点")

    end = start + len(hit_sequence) - 1
    return Hit(
        promoter_id=promoter_id,
        motif_id=motif_id,
        source=source,
        family=family,
        start=start,
        end=end,
        strand=strand,
        score=score,
        hit_sequence=hit_sequence,
        species=record.get("species", "").strip(),
    )


def overlap_ratio(a_start: int, a_end: int, b_start: int, b_end: int) -> float:
    """Intersection length divided by the shorter interval length."""
    overlap = max(0, min(a_end, b_end) - max(a_start, b_start) + 1)
    shorter = min(a_end - a_start + 1, b_end - b_start + 1)
    return overlap / shorter if shorter > 0 else 0.0


def cluster_hits(hits: List[Hit], threshold: float) -> List[Cluster]:
    """Greedy non-chaining clustering using the strongest hit as each anchor.

    Hits are processed by descending Score. A hit joins a cluster only when it
    overlaps that cluster's highest-score anchor by >= threshold. This avoids
    A-B and B-C overlaps transitively merging A and C when A-C do not qualify.
    """
    ordered = sorted(
        hits,
        key=lambda h: (-h.score, h.start, h.end, h.motif_id, h.strand),
    )
    clusters: List[Cluster] = []

    for hit in ordered:
        candidates: List[Tuple[float, float, int, Cluster]] = []
        for idx, cluster in enumerate(clusters):
            ratio = overlap_ratio(hit.start, hit.end, cluster.anchor.start, cluster.anchor.end)
            if ratio >= threshold:
                # Prefer the greatest overlap; then the stronger anchor; then
                # the earlier-created cluster for deterministic tie-breaking.
                candidates.append((ratio, cluster.anchor.score, -idx, cluster))
        if candidates:
            best = max(candidates, key=lambda x: (x[0], x[1], x[2]))[3]
            best.add(hit)
        else:
            clusters.append(Cluster(anchor=hit))

    return sorted(clusters, key=lambda c: (c.start, c.end, c.anchor.motif_id))


def write_tsv(path: Path, header: List[str], rows: Iterable[Iterable[object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按启动子和 TF Family 对 PlantPAN motif hits 过滤并进行非冗余区间合并。"
    )
    parser.add_argument("input", help="PlantPAN 原始 TSV 文件")
    parser.add_argument(
        "-o", "--output-prefix", default=None,
        help="输出文件前缀；默认使用输入文件名（去掉扩展名）",
    )
    parser.add_argument(
        "--min-score", type=float, default=0.85,
        help="最低 Matrix Score，默认 0.85；设为 0 可基本关闭 Score 过滤",
    )
    parser.add_argument(
        "--overlap", type=float, default=0.50,
        help="合并阈值：交集长度 / 较短区间长度，默认 0.50",
    )
    parser.add_argument(
        "--source", choices=["PWM", "PLACE", "all"], default="PWM",
        help="处理哪类结果，默认只处理 PWM；all 表示两者都处理",
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.is_file():
        parser.error(f"输入文件不存在: {input_path}")
    if not (0.0 <= args.overlap <= 1.0):
        parser.error("--overlap 必须在 0 到 1 之间")
    if args.min_score < 0:
        parser.error("--min-score 不能小于 0")

    prefix = Path(args.output_prefix) if args.output_prefix else input_path.with_suffix("")
    main_out = Path(str(prefix) + ".nonredundant.tsv")
    audit_out = Path(str(prefix) + ".audit.tsv")
    error_out = Path(str(prefix) + ".parse_errors.tsv")

    try:
        lines = input_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        header_idx, columns, is_tsv = find_header(lines)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    parsed_hits: List[Hit] = []
    parse_errors: List[Tuple[int, str, str]] = []
    total_data_lines = 0

    for line_no, line in enumerate(lines[header_idx + 1 :], start=header_idx + 2):
        if not line.strip():
            continue
        # Ignore common log/prompt lines that may surround a pasted terminal table.
        if line.lstrip().startswith(("[plantpan", "(", "$", "#")):
            continue
        total_data_lines += 1
        try:
            if is_tsv:
                record = parse_tab_row(line, columns)
            else:
                record = parse_console_row(line)
                if record is None:
                    raise ValueError("无法按终端表格格式解析此行；建议使用原始 TSV 文件")
            parsed_hits.append(parse_record(record, line_no))
        except Exception as exc:  # retain bad rows for inspection instead of silently dropping
            parse_errors.append((line_no, str(exc), line))

    if not parsed_hits:
        print("ERROR: 没有成功解析任何 motif hit。请检查输入是否为完整 PlantPAN 表格。", file=sys.stderr)
        if parse_errors:
            write_tsv(error_out, ["Line", "Error", "Original_line"], parse_errors)
            print(f"解析错误已写入: {error_out}", file=sys.stderr)
        return 1

    source_hits = [h for h in parsed_hits if args.source == "all" or h.source == args.source]
    score_hits = [h for h in source_hits if h.score >= args.min_score]

    # Expand a multi-family annotation into one family-specific hit per label.
    expanded: Dict[Tuple[str, str], List[Hit]] = defaultdict(list)
    no_family = 0
    for hit in score_hits:
        families = [x.strip() for x in hit.family.split(";") if x.strip()]
        # Exact duplicate labels in one annotation should not duplicate a hit.
        families = list(dict.fromkeys(families))
        if not families:
            no_family += 1
            continue
        for family_name in families:
            expanded[(hit.promoter_id, family_name)].append(hit)

    main_rows: List[Tuple[str, int, int, str]] = []
    audit_rows: List[Tuple[object, ...]] = []
    for (promoter_id, family_name), family_hits in expanded.items():
        for cluster in cluster_hits(family_hits, args.overlap):
            member_hits = cluster.hits
            motif_ids = sorted({h.motif_id for h in member_hits})
            strands = sorted({h.strand for h in member_hits})
            sources = sorted({h.source for h in member_hits})
            max_score = max(h.score for h in member_hits)
            main_rows.append((promoter_id, cluster.start, cluster.end, family_name))
            audit_rows.append((
                promoter_id,
                cluster.start,
                cluster.end,
                family_name,
                len(member_hits),
                f"{max_score:.6g}",
                cluster.anchor.motif_id,
                ",".join(motif_ids),
                ",".join(strands),
                ",".join(sources),
            ))

    main_rows.sort(key=lambda x: (x[0], x[3].casefold(), x[1], x[2]))
    audit_rows.sort(key=lambda x: (str(x[0]), str(x[3]).casefold(), int(x[1]), int(x[2])))

    write_tsv(main_out, ["Promoter_ID", "Start", "End", "Family"], main_rows)
    write_tsv(
        audit_out,
        [
            "Promoter_ID", "Start", "End", "Family", "N_hits", "Max_score",
            "Representative_Motif_ID", "All_Motif_IDs", "Strands", "Sources",
        ],
        audit_rows,
    )
    if parse_errors:
        write_tsv(error_out, ["Line", "Error", "Original_line"], parse_errors)

    print("Finished.")
    print(f"Input rows considered       : {total_data_lines}")
    print(f"Successfully parsed hits    : {len(parsed_hits)}")
    print(f"Parse errors                : {len(parse_errors)}")
    print(f"Hits after Source filter    : {len(source_hits)} (Source={args.source})")
    print(f"Hits after Score filter     : {len(score_hits)} (Score >= {args.min_score})")
    print(f"Promoter-family groups      : {len(expanded)}")
    print(f"Nonredundant regions        : {len(main_rows)}")
    print(f"Hits without Family         : {no_family}")
    print(f"Overlap rule                : intersection / shorter interval >= {args.overlap}")
    print(f"Output (4 columns)          : {main_out}")
    print(f"Audit output                : {audit_out}")
    if parse_errors:
        print(f"Parse errors output         : {error_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
