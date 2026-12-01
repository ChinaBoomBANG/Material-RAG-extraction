"""建模导出层：把"抽取结果"变成"pandas 能直接读的数据集"。

问题（宽表直接喂给建模管线时的典型症状）
--------------------------------
数值列里混着区间 `0.6–1.2`、上限 `≤0.02`、比值 `117:1`、
多级 `495/510/540（三级）`、文字 `室温`：pandas 读进来整列变 object，
建模管线第一步就崩。另有微量元素列大面积是 0（"未报"与"实测为 0"混写）。

本模块只做**无损的显式化**：
  * 区间拆 low/high 双列，绝不取中值（中值不是原文数据）；
  * 上/下界保留数值，另出 `<col>_bound` 标记列；
  * 比值、多级、文字原样进 `<col>_note`，数值列留空；
  * 疑似补 0 的列写进报告 `high_zero_columns`，由使用者决定是否排除，
    **不擅自改值、不擅自删列**；
  * 每行产出 `_row_key`（DOI + 合金牌号 + 状态），重复键写进报告。

所有函数都是纯函数，输入 list[dict]，不碰文件、不碰网络。
"""
from __future__ import annotations

import re
from collections import Counter

_RANGE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(?:~|–|—|-|至|to)\s*(-?\d+(?:\.\d+)?)\s*$", re.I)
_BOUND = re.compile(r"^\s*(≤|>=|≥|<=|<|>|不超过|至少)\s*(-?\d+(?:\.\d+)?)\s*$")
_RATIO = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*:\s*(-?\d+(?:\.\d+)?)\s*$")
_MULTI = re.compile(r"\d+(?:\.\d+)?\s*/\s*\d")          # 495/510/540（三级）
_NUM = re.compile(r"^\s*-?\d+(?:\.\d+)?\s*$")

_UPPER = {"≤", "<=", "<", "不超过"}
_LOWER = {">=", "≥", ">", "至少"}

# 这些列本来就是文本（其余列若出现文本才视为"混入"）
_TEXT_HINT = re.compile(r"(方式|织构|组织|描述|状态|牌号|标题|备注|来源|DOI|doi|各向异性|单/双级)")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _looks_numeric(v) -> bool:
    """数字，或能被显式化的区间/界限/比值/多级值。

    不能只数"纯数字"：一列里区间和上限写得多时（例如整列都是 `0.6-1.2` /
    `<=0.02`），纯数字占比会掉到 60% 以下，于是这一列被误判成文本列、
    规范化整列跳过 —— 而它恰恰是最需要拆 low/high 的那种列。
    """
    if _is_number(v):
        return True
    if not isinstance(v, str) or not v.strip():
        return False
    val, tags = normalize_cell(v, "")
    return val is not None or tags.get("_kind") in ("range", "ratio", "multi_stage")


def _numeric_columns(rows: list[dict], headers: list[str]) -> set[str]:
    """判断哪些列是数值列：非空值里"数值或可显式化的数值文本"占多数（>=60%）。"""
    out = set()
    for h in headers:
        if _TEXT_HINT.search(h):
            continue
        vals = [r.get(h) for r in rows if r.get(h) not in (None, "")]
        if not vals:
            continue
        n_num = sum(1 for v in vals if _looks_numeric(v))
        if n_num / len(vals) >= 0.6:
            out.add(h)
    return out


def normalize_cell(v, col: str):
    """返回 (数值或 None, {标记后缀: 值})。数值原样、区间/界限/文本全部显式化。"""
    if v is None or v == "":
        return None, {}
    if _is_number(v):
        return v, {}
    s = str(v).strip()
    m = _RANGE.match(s)
    if m:
        return None, {"_low": float(m.group(1)), "_high": float(m.group(2)),
                      "_kind": "range"}
    m = _BOUND.match(s)
    if m:
        token = m.group(1)
        return float(m.group(2)), {"_bound": "upper" if token in _UPPER else "lower"}
    m = _RATIO.match(s)
    if m:
        return float(m.group(1)), {"_ratio": s, "_kind": "ratio"}
    if _MULTI.search(s):
        return None, {"_note": s, "_kind": "multi_stage"}
    if _NUM.match(s):
        return float(s), {}
    # 其它文本（"室温"、"La 0.092"、区间带单位等）：不猜测，原样留痕
    return None, {"_note": s, "_kind": "text"}


def to_modeling_rows(rows: list[dict], headers: list[str] | None = None,
                     key_hint: tuple[str, ...] = ("DOI", "doi", "标题", "合金牌号", "状态")
                     ) -> tuple[list[dict], dict]:
    """把抽取行转成建模可用行，返回 (新行, 报告)。

    报告含：数值列、每列被规范化的单元格数、新增标记列、疑似补 0 列、
    重复键数量。原行不被修改。
    """
    if not rows:
        return [], {"rows": 0, "numeric_columns": [], "converted": {},
                    "marker_columns": [], "high_zero_columns": [],
                    "duplicate_keys": 0}
    headers = headers or list(rows[0].keys())
    num_cols = _numeric_columns(rows, headers)
    converted: Counter = Counter()
    markers: dict[str, set] = {}

    out: list[dict] = []
    for r in rows:
        nr = dict(r)
        for h in num_cols:
            v = r.get(h)
            if v is None or v == "" or _is_number(v):
                continue
            val, tags = normalize_cell(v, h)
            nr[h] = val
            for suf, tv in tags.items():
                nr[h + suf] = tv
                markers.setdefault(h + suf, set()).add(h)
                converted[h] += 1
        out.append(nr)

    marker_columns = sorted(markers)
    all_headers = list(headers) + marker_columns

    # 疑似补 0：数值列里 0 占比 >=80% 且至少有 20 个非空值
    high_zero = []
    for h in num_cols:
        vals = [r.get(h) for r in out if _is_number(r.get(h))]
        if len(vals) >= 20 and sum(1 for v in vals if v == 0) / len(vals) >= 0.8:
            high_zero.append(h)

    # 唯一键：优先 DOI + 合金牌号 + 状态，缺哪列用哪列，全缺则不给键
    key_cols = [h for h in key_hint if h in headers]
    seen: Counter = Counter()
    for r in out:
        if key_cols:
            parts = [str(r.get(h) or "").strip() for h in key_cols]
            key = "|".join(parts)
            r["_row_key"] = key
            seen[key] += 1
    dup = sum(n - 1 for n in seen.values() if n > 1)

    report = {
        "rows": len(out),
        "numeric_columns": sorted(num_cols),
        "converted": dict(converted),
        "converted_cells": sum(converted.values()),
        "marker_columns": marker_columns,
        "high_zero_columns": sorted(high_zero),
        "key_columns": key_cols,
        "duplicate_keys": dup,
    }
    return out, report


# ---------------------------------------------------------------- 空值归因审计

_REASON_PATTERNS = [
    ("对齐未确认", re.compile(r"未识别|对齐")),
    ("量纲拦截", re.compile(r"量纲校验")),
    ("常识拦截", re.compile(r"常识校验|异常：")),
    ("引文未核验", re.compile(r"引文未能在原文|未核验|unverified")),
    ("at.% 隔离", re.compile(r"原文为 at\.%|at\.%")),
    ("单位换算", re.compile(r"程序换算")),
    ("工艺卡未匹配", re.compile(r"工艺补全|工艺卡片")),
]


def audit_missing(records: list, specs: dict) -> dict:
    """逐字段空值归因：区分"原文没测"与"测了但没进表"。

    records 是 MaterialRecord 列表（有 warnings 才能归因）；specs 是字段字典。
    返回 {字段: {总数, 有值, 空值, 空值原因}} 与整体汇总。
    """
    per: dict = {}
    keys = [getattr(sp, "column", None) or sp.label for sp in specs.values()]
    for col in keys:
        per[col] = {"total": 0, "filled": 0, "missing": 0, "reasons": Counter()}
    reasons_total: Counter = Counter()
    for rec in records:
        warns = " ".join(getattr(rec, "warnings", []) or [])
        present = set()
        for _grp, name, fv in rec.all_fields():
            if getattr(fv, "value", None) not in (None, ""):
                present.add(name)
        for col in keys:
            short = col
            for sp in specs.values():
                if (getattr(sp, "column", None) or sp.label) == col:
                    short = sp.key.split(".", 1)[-1]
                    break
            d = per[col]
            d["total"] += 1
            if short in present:
                d["filled"] += 1
            else:
                d["missing"] += 1
                why = "原文未报道/未召回"
                for label, pat in _REASON_PATTERNS:
                    if pat.search(warns):
                        why = label
                        break
                d["reasons"][why] += 1
                reasons_total[why] += 1
    for d in per.values():
        d["reasons"] = dict(d["reasons"])
    return {"per_field": per, "reasons_total": dict(reasons_total)}
