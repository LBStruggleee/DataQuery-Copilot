"""表间关联关系自动发现（OPT-08）。

借鉴 NVIDIA/auto-ontology 的 semantic_fk.py / fk_suggester.py 设计：
1. 显式外键优先（PRAGMA foreign_key_list，confidence=1.0）；
2. 隐式键推断（针对 CSV / 多 Sheet Excel 等无外键数据源）：
   - 列名语义匹配（同名列如 user_id==user_id，或 <entity>_id -> id，屏蔽泛用名）；
   - SQLite 类型大类兼容（整数配整数、文本配文本）；
   - 采样值集合交集校验（overlap >= 0.3），并拦截 1..16 密集小整数巧合重叠。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, Optional

from .data_loader import DataLoader

logger = logging.getLogger(__name__)

_Cardinality = Literal["1:1", "N:1", "1:N", "M:N"]
_RelationSource = Literal["fk", "inferred", "manual"]

_NON_KEY_COL_NAMES = frozenset({
    "name",
    "title",
    "status",
    "state",
    "type",
    "kind",
    "category",
    "region",
    "city",
    "country",
    "description",
    "remark",
    "note",
    "notes",
    "comment",
    "created_at",
    "updated_at",
    "deleted_at",
    "timestamp",
    "date",
    "time",
    "amount",
    "price",
    "quantity",
    "count",
    "total",
    "value",
    "flag",
    "is_active",
    "enabled",
})

_UPLOADED_TABLE_RE = re.compile(r"^ds_(.+)_[0-9a-f]{6}$", re.IGNORECASE)
_SAMPLE_LIMIT = 200
_MIN_OVERLAP_RATIO = 0.3
_DENSE_SMALL_INT_MAX = 16


@dataclass(frozen=True)
class TableRelation:
    """两张物理表之间的一条 JOIN 关联边。"""

    left_table: str
    left_col: str
    right_table: str
    right_col: str
    cardinality: _Cardinality
    source: _RelationSource
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sqlite_type_family(col_type: str) -> str:
    upper = (col_type or "").strip().upper()
    if any(tok in upper for tok in ("INT", "BOOL")):
        return "int"
    if any(tok in upper for tok in ("CHAR", "TEXT", "CLOB", "STR", "VARCHAR")):
        return "text"
    if any(tok in upper for tok in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "real"
    if any(tok in upper for tok in ("DATE", "TIME")):
        return "temporal"
    return "other"


def _singularize(word: str) -> str:
    w = word.lower().strip("_")
    if len(w) <= 2:
        return w
    if w.endswith("ies") and len(w) > 3:
        return w[:-3] + "y"
    if w.endswith(("ses", "xes", "ches", "shes")) and len(w) > 4:
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def _logical_entity_name(table_name: str) -> str:
    raw = table_name.strip()
    m = _UPLOADED_TABLE_RE.match(raw)
    if m:
        raw = m.group(1)
    return _singularize(raw)


def _table_pk_columns(loader: DataLoader, table_name: str) -> set[str]:
    validated = loader.validate_table_name(table_name)
    cols = loader.conn.execute(f'PRAGMA table_info("{validated}")').fetchall()
    pks = {str(c[1]).lower() for c in cols if int(c[5] or 0) > 0}
    return pks if len(pks) == 1 else set()


def _is_col_unique(
    col_prof: Mapping[str, Any],
    pk_cols: set[str],
    col_name: str,
) -> bool:
    if col_name.lower() in pk_cols:
        return True
    if col_prof.get("is_unique"):
        return True
    distinct_ratio = float(col_prof.get("distinct_ratio") or 0.0)
    distinct_count = int(col_prof.get("distinct_count") or 0)
    raw_null_ratio = col_prof.get("null_ratio")
    null_ratio = float(raw_null_ratio) if raw_null_ratio is not None else 1.0
    return distinct_ratio >= 0.999 and distinct_count >= 2 and null_ratio == 0.0


def _cardinality_from_uniqueness(left_unique: bool, right_unique: bool) -> _Cardinality:
    if left_unique and right_unique:
        return "1:1"
    if left_unique and not right_unique:
        return "1:N"
    if not left_unique and right_unique:
        return "N:1"
    return "M:N"


def _match_column_pair(
    left_table: str,
    left_col: str,
    right_table: str,
    right_col: str,
) -> tuple[bool, bool]:
    """判断一对列名是否具备关联候选语义。返回 (matched, is_explicit_id_style)。"""
    lc = left_col.lower()
    rc = right_col.lower()
    if lc in _NON_KEY_COL_NAMES or rc in _NON_KEY_COL_NAMES:
        return False, False

    if lc == rc:
        if lc == "id":
            return False, False
        return True, lc.endswith("_id") or lc.endswith("id")

    left_ent = _logical_entity_name(left_table)
    right_ent = _logical_entity_name(right_table)
    if lc in (f"{right_ent}_id", f"{right_table.lower()}_id") and rc == "id":
        return True, True
    if rc in (f"{left_ent}_id", f"{left_table.lower()}_id") and lc == "id":
        return True, True
    return False, False


def _sample_distinct_values(
    loader: DataLoader,
    table_name: str,
    col_name: str,
    allowed_tables: tuple[str, ...],
) -> list[Any]:
    col_esc = col_name.replace('"', '""')
    df = loader.execute_query(
        f'SELECT DISTINCT "{col_esc}" AS v FROM "{table_name}" '
        f'WHERE "{col_esc}" IS NOT NULL LIMIT {_SAMPLE_LIMIT}',
        max_rows=_SAMPLE_LIMIT,
        allowed_tables=allowed_tables,
    )
    if len(df) == 0:
        return []
    return df["v"].dropna().tolist()


def _is_coincidental_small_int(
    vals_a: list[Any], vals_b: list[Any], family: str, is_id_style: bool
) -> bool:
    """拦截 1..16 密集小整数列之间的巧合值重叠。"""
    if family != "int" or is_id_style:
        return False
    try:
        nums_a = [int(v) for v in vals_a]
        nums_b = [int(v) for v in vals_b]
    except (TypeError, ValueError):
        return False
    if not nums_a or not nums_b:
        return False
    all_nums = nums_a + nums_b
    return min(all_nums) >= 0 and max(all_nums) <= _DENSE_SMALL_INT_MAX


def _pair_key(t1: str, c1: str, t2: str, c2: str) -> frozenset[tuple[str, str]]:
    return frozenset({(t1.lower(), c1.lower()), (t2.lower(), c2.lower())})


def infer_table_relations(
    loader: DataLoader,
    table_names: Sequence[str],
    profiles: Optional[Mapping[str, dict[str, Any]]] = None,
) -> list[TableRelation]:
    """发现多张物理表之间的显式外键与隐式关联关系。"""
    deduped: list[str] = []
    seen_tbl: set[str] = set()
    for raw_t in table_names:
        tbl = loader.validate_table_name(raw_t)
        if tbl.lower() not in seen_tbl:
            seen_tbl.add(tbl.lower())
            deduped.append(tbl)

    if len(deduped) < 2:
        return []

    allowed_tuple = tuple(deduped)
    canonical_map = {t.lower(): t for t in deduped}

    pk_map: dict[str, set[str]] = {}
    prof_map: dict[str, dict[str, dict[str, Any]]] = {}
    info_map: dict[str, list[dict[str, str]]] = {}

    for tbl in deduped:
        pk_map[tbl] = _table_pk_columns(loader, tbl)
        tbl_prof = (profiles or {}).get(tbl)
        if tbl_prof is None:
            try:
                tbl_prof = loader.profile_table(tbl)
            except Exception:
                tbl_prof = {"columns": []}
        cols_prof = {
            str(c.get("name") or "").lower(): c
            for c in (tbl_prof.get("columns") or [])
            if c.get("name")
        }
        prof_map[tbl] = cols_prof
        info_map[tbl] = loader.get_table_info(tbl).get("columns", [])

    relations: list[TableRelation] = []
    seen_pairs: set[frozenset[tuple[str, str]]] = set()

    # Pass 1: 显式外键 (confidence=1.0)
    for tbl in deduped:
        for fk in loader.get_foreign_keys(tbl):
            target = canonical_map.get(fk["to_table"].lower())
            if not target or target.lower() == tbl.lower():
                continue
            from_col = fk["from_col"]
            to_col = fk["to_col"]
            pkey = _pair_key(tbl, from_col, target, to_col)
            if pkey in seen_pairs:
                continue
            seen_pairs.add(pkey)
            left_unique = _is_col_unique(
                prof_map[tbl].get(from_col.lower(), {}), pk_map[tbl], from_col
            )
            card: _Cardinality = "1:1" if left_unique else "N:1"
            relations.append(
                TableRelation(
                    left_table=tbl,
                    left_col=from_col,
                    right_table=target,
                    right_col=to_col,
                    cardinality=card,
                    source="fk",
                    confidence=1.0,
                )
            )

    # Pass 2: 隐式同义键/外键命名推断
    sample_cache: dict[tuple[str, str], list[Any]] = {}
    for idx_a in range(len(deduped)):
        tbl_a = deduped[idx_a]
        for idx_b in range(idx_a + 1, len(deduped)):
            tbl_b = deduped[idx_b]
            for col_a_meta in info_map[tbl_a]:
                col_a = col_a_meta["name"]
                fam_a = _sqlite_type_family(col_a_meta.get("type", ""))
                if fam_a not in ("int", "text", "other"):
                    continue
                for col_b_meta in info_map[tbl_b]:
                    col_b = col_b_meta["name"]
                    pkey = _pair_key(tbl_a, col_a, tbl_b, col_b)
                    if pkey in seen_pairs:
                        continue
                    fam_b = _sqlite_type_family(col_b_meta.get("type", ""))
                    if fam_a != fam_b or fam_a not in ("int", "text"):
                        continue

                    matched, is_id_style = _match_column_pair(tbl_a, col_a, tbl_b, col_b)
                    if not matched:
                        continue

                    prof_a = prof_map[tbl_a].get(col_a.lower(), {})
                    prof_b = prof_map[tbl_b].get(col_b.lower(), {})
                    if prof_a.get("is_all_null") or prof_b.get("is_all_null"):
                        continue

                    key_a = (tbl_a, col_a)
                    key_b = (tbl_b, col_b)
                    if key_a not in sample_cache:
                        try:
                            sample_cache[key_a] = _sample_distinct_values(
                                loader, tbl_a, col_a, allowed_tuple
                            )
                        except Exception:
                            sample_cache[key_a] = []
                    if key_b not in sample_cache:
                        try:
                            sample_cache[key_b] = _sample_distinct_values(
                                loader, tbl_b, col_b, allowed_tuple
                            )
                        except Exception:
                            sample_cache[key_b] = []

                    vals_a = sample_cache[key_a]
                    vals_b = sample_cache[key_b]
                    if not vals_a or not vals_b:
                        continue

                    if _is_coincidental_small_int(vals_a, vals_b, fam_a, is_id_style):
                        continue

                    set_a = {str(v).strip() for v in vals_a}
                    set_b = {str(v).strip() for v in vals_b}
                    overlap = len(set_a & set_b) / min(len(set_a), len(set_b))
                    if overlap < _MIN_OVERLAP_RATIO:
                        continue

                    unique_a = _is_col_unique(prof_a, pk_map[tbl_a], col_a)
                    unique_b = _is_col_unique(prof_b, pk_map[tbl_b], col_b)
                    card = _cardinality_from_uniqueness(unique_a, unique_b)

                    # 让外键多侧尽量位于 left_table (N:1 语义更直观)
                    lt, lc, rt, rc = tbl_a, col_a, tbl_b, col_b
                    if card == "1:N":
                        lt, lc, rt, rc = tbl_b, col_b, tbl_a, col_a
                        card = "N:1"

                    if overlap >= 0.8 and (unique_a or unique_b):
                        conf = 0.95
                    elif overlap >= 0.5:
                        conf = 0.85
                    else:
                        conf = 0.70

                    seen_pairs.add(pkey)
                    relations.append(
                        TableRelation(
                            left_table=lt,
                            left_col=lc,
                            right_table=rt,
                            right_col=rc,
                            cardinality=card,
                            source="inferred",
                            confidence=conf,
                        )
                    )

    relations.sort(
        key=lambda r: (
            0 if r.source == "fk" else (1 if r.source == "manual" else 2),
            -r.confidence,
            r.left_table.lower(),
            r.left_col.lower(),
            r.right_table.lower(),
            r.right_col.lower(),
        )
    )
    return relations
