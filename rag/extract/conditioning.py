"""记录级"转录后处理"：单位换算、at.% 隔离、硬度分流。

只做一件事：模型抄完原文之后，由确定性代码把"单位与量纲"这件事处理干净。
所有换算都**另产出、带 provenance**，不静默改写用户看到的原始转录；
唯一改 value 的是时间字段（min/s -> h），因为目标列的声明单位本来就是 h。

为什么不塞进 extractor._to_records：那里已经承担了证据回链、对齐、常识、
量纲四类校验，再往里加单位分支会变成一摞互不相关的补丁。这里独立成一层，
接口只有一个 ``condition_record``。
"""
from __future__ import annotations

import re

from .units import (ATOMIC_MASS, at_to_wt, detect_at_pct, is_time_field,
                    time_field_from_quote, to_hours)

_HB_PAT = re.compile(r"\b(?:HBW?|Brinell|布氏)\b", re.I)
_HV_PAT = re.compile(r"\b(?:HV|Vickers|维氏|显微硬度)\b", re.I)

_TIME_BUCKET_KEYS = {
    "homogenization_time", "solution_time", "aging_time", "aging_stage2_time",
}


def _hardness_move(rec) -> int:
    """硬度制式与列不符时搬到对应列（模型把 HB 值填进 HV 列的兜底）。"""
    n = 0
    props = getattr(rec, "properties", {}) or {}
    for src, dst, want_other, want_self in (
        ("hardness_HV", "hardness_HB", _HB_PAT, _HV_PAT),
        ("hardness_HB", "hardness_HV", _HV_PAT, _HB_PAT),
    ):
        fv = props.get(src)
        if fv is None:
            continue
        q = getattr(getattr(fv, "evidence", None), "quote", "") or ""
        if not want_other.search(q) or want_self.search(q):
            continue
        if props.get(dst) is not None and getattr(props[dst], "value", None) not in (None, ""):
            continue
        props[dst] = fv
        del props[src]
        fv.parsed = dict(fv.parsed or {}, provenance="hardness-split")
        rec.warnings.append(f"硬度分流：{src} 的引文显示为另一制式，已移至 {dst}")
        n += 1
    return n


def _convert_times(rec) -> int:
    """时间列里原文给 min / s / d 的，程序换算成 h，并注明来源。"""
    n = 0
    proc = getattr(rec, "process", {}) or {}
    for short, fv in proc.items():
        if short not in _TIME_BUCKET_KEYS:
            continue
        parsed = getattr(fv, "parsed", None) or {}
        if parsed.get("kind") != "single" or not isinstance(parsed.get("value"), (int, float)):
            continue
        q = getattr(getattr(fv, "evidence", None), "quote", "") or ""
        unit = time_field_from_quote(q, str(getattr(fv, "parsed", {}).get("raw", "")))
        if not unit or re.fullmatch(r"(?:h|hrs?|hours?|小时)", unit, re.I):
            continue
        hours, note = to_hours(float(parsed["value"]), unit)
        if hours is None:
            continue
        parsed["value"] = round(hours, 6)
        parsed["source_unit"] = unit
        parsed["provenance"] = "unit-converted"
        fv.value = round(hours, 6)
        fv.parsed = parsed
        rec.warnings.append(note)
        n += 1
    return n


def _isolate_at_pct(rec, mode: str) -> tuple[int, bool, str]:
    """at.% 成分：隔离出 wt.% 主表列，可选产出换算值（另存，不覆盖）。

    mode:
      blank         -> 只留空 + 标注（最保守，等同外部规范）
      convert       -> 留空 + 整行换算值存 parsed["wt_equiv"]（默认）
    """
    comp = getattr(rec, "composition", {}) or {}
    marked: list[tuple[str, object, float]] = []
    for short, fv in comp.items():
        sym = short.split(".", 1)[-1]
        if sym not in ATOMIC_MASS:
            continue
        q = getattr(getattr(fv, "evidence", None), "quote", "") or ""
        raw = str((getattr(fv, "parsed", {}) or {}).get("raw", "") or "")
        if not detect_at_pct(q, raw):
            continue
        v = getattr(fv, "value", None)
        if isinstance(v, (int, float)):
            marked.append((sym, fv, float(v)))

    if not marked:
        return 0, False, ""

    converted = False
    note = ""
    values = {sym: v for sym, _fv, v in marked}
    if mode == "convert":
        wt, why = at_to_wt(values)
        if wt:
            for sym, fv, _v in marked:
                fv.parsed = dict(fv.parsed or {}, wt_equiv=wt.get(sym),
                                 provenance="at-pct-converted")
            converted = True
            note = why
        else:
            note = why

    # 主表列绝不能混入 at.% 数值：清空 value，原值与证据仍留在 parsed/evidence 里
    for _sym, fv, v in marked:
        fv.parsed = dict(fv.parsed or {}, at_pct_original=v, source_unit="at.%")
        fv.unit = "at.%"
        fv.value = None
        if not converted:
            fv.parsed["provenance"] = "at-pct-blanked"

    rec.warnings.append(
        f"原文为 at.% 的成分 {len(marked)} 项已与 wt.% 主表隔离"
        + (f"；{note}" if note else "")
        + ("；换算值见 wt_equiv（未写入主列）" if converted else "；未换算"))
    return len(marked), converted, note


def condition_record(rec, conf: dict | None = None) -> dict:
    """对单条记录做完单位/量纲后处理，返回统计（供报告与自测）。"""
    uc = (((conf or {}).get("extract") or {}).get("unit_conversion") or {})
    enabled = bool(uc.get("enabled", True))
    if not enabled:
        return {"enabled": False}
    mode = "convert" if uc.get("at_pct", "convert") != "blank" else "blank"
    moved = _hardness_move(rec)
    times = _convert_times(rec)
    at_n, at_ok, at_note = _isolate_at_pct(rec, mode)
    return {"enabled": True, "hardness_moved": moved, "time_converted": times,
            "at_pct_fields": at_n, "at_pct_converted": at_ok,
            "at_pct_note": at_note}
