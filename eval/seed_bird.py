"""BIRD 公开 SQLite 基准拉取与格式转换脚本（对齐 NVIDIA/auto-ontology-eval）。

支持从阿里云北京 OSS 下载官方 Dev (1,534 题 / 11 库) 或 Mini-Dev (500 题)，
解压到 `.gitignore` 隔离的 `eval/datasets/bird/`，提取每题真实涉及的物理表，
可选在原生 SQLite 库上验证 `gold_sql` 可执行性，并把 `evidence` 映射为 OPT-04 词典。

示例：
    python -m eval.seed_bird --split dev --scope full --out eval/datasets/bird/bench.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import sys
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from src.data_loader import DataLoader

try:
    import certifi
except ImportError:
    certifi = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEV_URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip"
MINI_DEV_URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/minidev.zip"
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class _SplitSpec:
    url: str
    archive_name: str
    json_names: tuple[str, ...]


_SPLITS: dict[str, _SplitSpec] = {
    "dev": _SplitSpec(
        url=DEV_URL,
        archive_name="dev.zip",
        json_names=("dev.json",),
    ),
    "mini-dev": _SplitSpec(
        url=MINI_DEV_URL,
        archive_name="minidev.zip",
        json_names=("mini_dev_sqlite.json", "minidev_sqlite.json", "mini_dev.json"),
    ),
}


def _ssl_context() -> ssl.SSLContext:
    if os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE"):
        ca_bundle = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
        return ssl.create_default_context(cafile=ca_bundle)
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _is_macos_junk(path: Path) -> bool:
    return "__MACOSX" in path.parts or path.name.startswith("._")


def _extract_nested_zips(root: Path) -> None:
    """递归解压压缩包内嵌的子 zip（如 dev.zip 内的 dev_databases.zip），跳过 macOS 垃圾文件。"""
    seen: set[Path] = set()
    while True:
        nested = [
            p for p in root.rglob("*.zip") if p not in seen and not _is_macos_junk(p)
        ]
        if not nested:
            return
        for zip_path in nested:
            seen.add(zip_path)
            logger.info("解压嵌套压缩包 %s ...", zip_path.name)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(zip_path.parent)


def download_and_extract(
    url: str,
    archive_path: Path,
    extract_dir: Path,
    force: bool = False,
) -> Path:
    """流式下载 BIRD 官方压缩包并解压（支持断点复跑跳过已下载文件）。"""
    extract_dir.mkdir(parents=True, exist_ok=True)
    if force or not archive_path.is_file() or archive_path.stat().st_size == 0:
        logger.info("正在下载 BIRD 数据集: %s -> %s", url, archive_path)
        req = urllib.request.Request(url, headers={"User-Agent": "DataQuery-Copilot/1.0"})
        tmp_path = archive_path.with_suffix(archive_path.suffix + ".part")
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=120) as resp:
            total_hdr = resp.headers.get("Content-Length")
            total_bytes = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
            downloaded = 0
            with tmp_path.open("wb") as fout:
                while True:
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    fout.write(chunk)
                    downloaded += len(chunk)
                    if total_bytes > 0 and downloaded % (16 * CHUNK_SIZE) == 0:
                        pct = downloaded * 100.0 / total_bytes
                        logger.info("下载进度: %.1f%% (%d MiB)", pct, downloaded // CHUNK_SIZE)
        tmp_path.replace(archive_path)
        logger.info("下载完成: %s (%.1f MiB)", archive_path.name, archive_path.stat().st_size / CHUNK_SIZE)

    marker = extract_dir / ".extracted_ok"
    if force or not marker.is_file():
        logger.info("正在解压 %s -> %s ...", archive_path.name, extract_dir)
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(extract_dir)
        _extract_nested_zips(extract_dir)
        marker.write_text("ok\n", encoding="utf-8")
    return extract_dir


def extract_gold_tables(sql: str) -> list[str]:
    """用 sqlglot 解析 SQLite SQL 真实引用的物理表清单（排除 CTE / 子查询别名）。"""
    raw = (sql or "").strip()
    if not raw:
        return []
    try:
        stmt = sqlglot.parse_one(raw, read="sqlite")
    except (sqlglot_errors.ParseError, ValueError):
        return []

    derived = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE) if cte.alias_or_name}
    derived |= {sq.alias.lower() for sq in stmt.find_all(exp.Subquery) if sq.alias}

    tables: list[str] = []
    seen: set[str] = set()
    for tbl in stmt.find_all(exp.Table):
        name = (tbl.name or "").strip()
        if not name:
            continue
        key = name.lower()
        if key in derived or key in seen:
            continue
        seen.add(key)
        tables.append(name)
    return tables


def _find_question_json(root: Path, candidate_names: tuple[str, ...]) -> Path:
    for name in candidate_names:
        matches = [p for p in root.rglob(name) if not _is_macos_junk(p)]
        if matches:
            matches.sort(key=lambda p: len(p.parts))
            return matches[0]
    raise FileNotFoundError(f"未在 {root} 下找到题目文件（期望: {candidate_names}）")


def _discover_sqlite_dbs(root: Path) -> dict[str, Path]:
    dbs: dict[str, Path] = {}
    for p in root.rglob("*.sqlite"):
        if _is_macos_junk(p):
            continue
        dbs.setdefault(p.stem.lower(), p)
    return dbs


def _interleave_by_db(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """在同一难度桶内按 db_id 轮询交错排列，保证抽样覆盖多个不同 SQLite 数据库。"""
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        buckets[str(item.get("db_id") or "")].append(item)
    ordered_dbs = sorted(buckets.keys())
    out: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = False
        for db_id in ordered_dbs:
            lst = buckets[db_id]
            if idx < len(lst):
                out.append(lst[idx])
                added = True
        if not added:
            break
        idx += 1
    return out


def build_bird_benchmark(
    extract_dir: Path,
    json_names: tuple[str, ...] = ("dev.json", "mini_dev_sqlite.json"),
    scope: str = "full",
    db_ids: Sequence[str] | None = None,
    per_difficulty: int | None = None,
    limit: int | None = None,
    validate_sql: bool = True,
) -> list[dict[str, Any]]:
    """将解压后的 BIRD 题目与 SQLite 库转换为统一评测题库格式。"""
    if scope not in {"single_table", "full"}:
        raise ValueError(f"不支持的 scope: {scope}")

    q_path = _find_question_json(extract_dir, json_names)
    raw_rows = json.loads(q_path.read_text(encoding="utf-8"))
    if not isinstance(raw_rows, list):
        raise TypeError(f"BIRD JSON 格式异常: {q_path}")

    db_map = _discover_sqlite_dbs(extract_dir)
    if not db_map:
        raise FileNotFoundError(f"未在 {extract_dir} 下找到任何 .sqlite 数据库文件")

    allowed_dbs = {d.lower() for d in db_ids} if db_ids else None
    loaders: dict[str, DataLoader] = {}
    valid_tables_cache: dict[str, list[str]] = {}
    cases: list[dict[str, Any]] = []
    skipped = 0

    try:
        for row_idx, row in enumerate(raw_rows):
            db_id = str(row.get("db_id") or "").strip()
            if not db_id:
                skipped += 1
                continue
            if allowed_dbs and db_id.lower() not in allowed_dbs:
                continue
            db_file = db_map.get(db_id.lower())
            if db_file is None:
                skipped += 1
                continue

            db_key = db_id.lower()
            if db_key not in loaders:
                dl = DataLoader(str(db_file), max_rows=5000, query_timeout=10.0)
                loaders[db_key] = dl
                safe_tbls: list[str] = []
                for tbl in dl.list_user_tables():
                    try:
                        dl.validate_table_name(tbl)
                        safe_tbls.append(tbl)
                    except ValueError:
                        logger.debug("跳过非常规标识符表名: %s.%s", db_id, tbl)
                valid_tables_cache[db_key] = safe_tbls

            all_db_tables = valid_tables_cache[db_key]
            canonical_map = {t.lower(): t for t in all_db_tables}
            gold_sql = str(row.get("SQL") or "").strip()
            gold_tables_raw = extract_gold_tables(gold_sql)
            if not gold_tables_raw or any(t.lower() not in canonical_map for t in gold_tables_raw):
                skipped += 1
                continue
            gold_tables = [canonical_map[t.lower()] for t in gold_tables_raw]

            if scope == "single_table":
                if len(gold_tables) != 1:
                    continue
                target_tables = [gold_tables[0]]
            else:
                target_tables = list(all_db_tables)

            if validate_sql:
                try:
                    gold_df = loaders[db_key].execute_query(
                        gold_sql, max_rows=5000, allowed_tables=tuple(target_tables)
                    )
                    if gold_df is None:
                        skipped += 1
                        continue
                except Exception:
                    logger.debug("跳过不可执行或超时 gold_sql (qid=%s): %s", row.get("question_id"), gold_sql)
                    skipped += 1
                    continue

            qid = row.get("question_id")
            if qid is None:
                qid = row_idx
            difficulty = str(row.get("difficulty") or "unknown").strip().lower()
            evidence = str(row.get("evidence") or "").strip()
            glossary = (
                [{"term": "业务口径说明 (BIRD evidence)", "definition": evidence, "sql_expr": ""}]
                if evidence
                else []
            )
            rel_db = db_file.as_posix()
            cases.append({
                "id": f"bird_{qid}",
                "category": f"bird_{difficulty}",
                "difficulty": difficulty,
                "db_id": db_id,
                "db_path": rel_db,
                "table_name": target_tables[0],
                "table_names": target_tables,
                "gold_table_count": len(gold_tables),
                "question": str(row.get("question") or "").strip(),
                "gold_sql": gold_sql,
                "order_sensitive": False,
                "unanswerable": False,
                "expected_chart_hint": None,
                "glossary": glossary,
            })
    finally:
        for dl in loaders.values():
            dl.close()

    if skipped:
        logger.info("转换完成，已过滤 %d 条不兼容/无法执行的题目。", skipped)

    if per_difficulty is not None and per_difficulty > 0:
        by_diff: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in cases:
            by_diff[c["difficulty"]].append(c)
        sampled: list[dict[str, Any]] = []
        for diff in ("simple", "moderate", "challenging", "unknown"):
            if diff in by_diff:
                sampled.extend(_interleave_by_db(by_diff[diff])[:per_difficulty])
        cases = sampled
    elif any(c.get("db_id") for c in cases):
        # 即使未设 per_difficulty，也按 difficulty 分块内跨库交错，便于 --limit / run_eval 抽样多样化
        by_diff = defaultdict(list)
        for c in cases:
            by_diff[c["difficulty"]].append(c)
        interleaved: list[dict[str, Any]] = []
        for diff in sorted(by_diff.keys()):
            interleaved.extend(_interleave_by_db(by_diff[diff]))
        cases = interleaved

    if limit is not None and limit > 0:
        cases = cases[:limit]

    return cases


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed official BIRD SQLite benchmark dataset")
    parser.add_argument("--split", choices=["dev", "mini-dev"], default="dev", help="BIRD 数据集分支（默认 dev）")
    parser.add_argument(
        "--scope",
        choices=["single_table", "full"],
        default="full",
        help="筛选范围：single_table（仅单表）或 full（单表 + 多表 JOIN，默认 full）",
    )
    parser.add_argument("--dest-dir", default="eval/datasets/bird", help="下载与解压目录（已 gitignore）")
    parser.add_argument("--out", default="eval/datasets/bird/bench.json", help="输出标准化题库路径")
    parser.add_argument("--url", default=None, help="自定义压缩包下载 URL")
    parser.add_argument("--local-dir", default=None, help="已解压的本地 BIRD 目录（跳过下载）")
    parser.add_argument("--db-id", action="append", default=None, help="仅转换指定数据库名（可多次传入）")
    parser.add_argument("--per-difficulty", type=int, default=None, help="每个难度最多输出 N 题")
    parser.add_argument("--limit", type=int, default=None, help="总题数上限")
    parser.add_argument("--no-validate-sql", action="store_true", help="跳过对每条 gold_sql 的执行校验")
    parser.add_argument("--force", action="store_true", help="强制重新下载压缩包")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = _parse_args(argv)
    spec = _SPLITS[args.split]

    if args.local_dir:
        extract_dir = Path(args.local_dir)
        if not extract_dir.exists():
            raise FileNotFoundError(f"指定的本地目录不存在: {extract_dir}")
    else:
        dest_root = Path(args.dest_dir)
        archive_path = dest_root / spec.archive_name
        extract_dir = dest_root / f"extracted_{args.split}"
        download_and_extract(
            args.url or spec.url,
            archive_path,
            extract_dir,
            force=args.force,
        )

    cases = build_bird_benchmark(
        extract_dir=extract_dir,
        json_names=spec.json_names,
        scope=args.scope,
        db_ids=args.db_id,
        per_difficulty=args.per_difficulty,
        limit=args.limit,
        validate_sql=not args.no_validate_sql,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")

    single_n = sum(1 for c in cases if c.get("gold_table_count", 1) == 1)
    multi_n = len(cases) - single_n
    print(
        f"BIRD 题库已生成: {out_path} | 总计 {len(cases)} 题 "
        f"(单表 {single_n} / 多表 JOIN {multi_n}, scope={args.scope})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
