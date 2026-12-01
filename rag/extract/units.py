"""单位换算与量纲识别（纯函数，模型只负责转录，换算一律由确定性代码完成）。

背景
----
三份外部抽取规范里有两条与本项目"转录而非生成"的铁律冲突：

* 规范要求"原文为分钟的除以 60 写成小时"——让模型做算术既不可核验、
  又容易算错，本项目改由代码换算，并把来源写进 provenance。
* 规范要求"at.% 成分留空不填"——但当前 ``_to_records`` 在模型给出的单位
  与字段声明单位不一致时，只记一条 warning、仍然**按声明单位（wt.%）记录数值**。
  实测这会把 "0.85 at.%" 静默写进 wt.% 列，属于数据污染。本模块提供识别与
  换算，让调用方决定"留空 + 标注"还是"换算 + 标注"，绝不静默混用。

所有函数都不改原值；换算结果另外产出，带 ``provenance`` 供导出层筛。
"""
from __future__ import annotations

import re

# 原子量（IUPAC 常规值），at.% -> wt.% 换算用。RE 是混合稀土，原子量不唯一，
# 不参与换算；Others / 余量同样不参与。
ATOMIC_MASS = {
    "Al": 26.982, "Mg": 24.305, "Si": 28.085, "Cu": 63.546, "Fe": 55.845,
    "Mn": 54.938, "Cr": 51.996, "Zn": 65.380, "Ti": 47.867, "Zr": 91.224,
    "Ni": 58.693, "Sn": 118.710, "Sc": 44.956, "Li": 6.940, "Ag": 107.868,
    "V": 50.942, "Sr": 87.620, "B": 10.810, "Na": 22.990, "Ca": 40.078,
    "Pb": 207.200, "Er": 167.259, "Ce": 140.116, "Y": 88.906,
}

_AT_PAT = re.compile(r"(?:\bat\.?\s*%|原子分数|atomic\s*(?:percent|fraction))", re.I)
_WT_PAT = re.compile(r"(?:\bwt\.?\s*%|质量分数|mass\s*(?:percent|fraction))", re.I)
_TIME_PAT = re.compile(r"^\s*(h|hr|hrs|hour|hours|min|mins|minute|minutes|"
                       r"s|sec|secs|second|seconds|d|day|days|小时|分钟|秒|天)\s*$", re.I)

# 时间字段：这些字段声明单位是 h，原文若给 min/s/day 就换算
_TIME_KEYS = {
    "homogenization_time", "solution_time", "aging_time",
    "aging_stage2_time", "hot_deform_temp",  # 温度不换算，仅占位避免误配
}
_TIME_FIELDS = {"process.homogenization_time", "process.solution_time",
                "process.aging_time", "process.aging_stage2_time"}


def detect_at_pct(*texts: str) -> bool:
    """引文/原值里是否明确写了 at.%（且没有同时声明 wt.%）。"""
    joined = " ".join(str(t or "") for t in texts)
    return bool(_AT_PAT.search(joined)) and not bool(_WT_PAT.search(joined))


def to_hours(value: float, unit: str) -> tuple[float | None, str]:
    """把带单位的时间换成小时。已是 h / 认不出则原样返回，note 说明。

    返回 (hours_or_None, note)。认不出单位不猜测，返回 None。
    """
    u = (unit or "").strip()
    m = _TIME_PAT.match(u)
    if not m:
        return None, f"未识别的时间单位 {unit!r}，未换算"
    t = m.group(1).lower()
    if t in ("h", "hr", "hrs", "hour", "hours", "小时"):
        return float(value), "原文单位 h，无需换算"
    if t in ("min", "mins", "minute", "minutes", "分钟"):
        return float(value) / 60.0, f"程序换算：{value} min -> {value / 60.0:g} h"
    if t in ("s", "sec", "secs", "second", "seconds", "秒"):
        return float(value) / 3600.0, f"程序换算：{value} s -> {value / 3600.0:g} h"
    if t in ("d", "day", "days", "天"):
        return float(value) * 24.0, f"程序换算：{value} d -> {value * 24.0:g} h"
    return None, f"未处理的时间单位 {unit!r}，未换算"


def at_to_wt(values: dict[str, float]) -> tuple[dict[str, float], str]:
    """at.% 全成分 -> wt.%；Al 以余量给出时用 100-其它 反推。

    只在**能自洽**时换算：原子分数合计需接近 100（或能用余量 Al 补齐），
    且所有元素都有原子量。否则返回空字典并说明原因——宁可不换算，也不编数。
    """
    clean = {}
    for k, v in (values or {}).items():
        sym = str(k).split(".", 1)[-1]
        if sym not in ATOMIC_MASS or not isinstance(v, (int, float)):
            continue
        clean[sym] = float(v)
    if not clean:
        return {}, "没有可换算的元素（缺少原子量或数值）"

    total = sum(clean.values())
    if total > 100.5:
        return {}, f"原子分数合计 {total:.1f}% 超过 100%，数据不自洽，未换算"
    # Al 常以"余量"给出而不列数值：用 100 - 其它 补齐，但只在差值合理时接受。
    # 单给一个合金元素时不反推：文献可能只报道了某一个溶质（如 "0.85 at.% Si"），
    # 其余元素并非不存在，此时凭一个数字造出 99% 的 Al 属于臆造。
    if "Al" not in clean:
        if len(clean) < 2:
            return {}, ("只给出 1 个合金元素且未给 Al，无法确认成分表完整，"
                        "不反推余量，未换算")
        bal = 100.0 - total
        if bal <= 0:
            return {}, "未给 Al 且其它元素已占满 100%，无法反推余量，未换算"
        if bal < 50:
            return {}, (f"反推 Al 余量仅 {bal:.1f} at.%，铝合金基体不合理，"
                        "疑为不完整成分表，未换算")
        clean["Al"] = bal
    elif abs(total - 100.0) > 2.0:
        return {}, f"原子分数合计 {total:.1f}% 偏离 100%，疑为不完整成分表，未换算"

    denom = sum(v * ATOMIC_MASS[k] for k, v in clean.items())
    if denom <= 0:
        return {}, "换算分母为 0，未换算"
    out = {k: round(v * ATOMIC_MASS[k] / denom * 100.0, 4)
           for k, v in clean.items()}
    note = f"程序换算：at.% -> wt.%（{len(out)} 个元素，按原子量归一）"
    return out, note


def time_field_from_quote(quote: str, raw: str = "") -> str:
    """从引文里找出时间单位原文（min / s / h / d）。

    只认"数字紧跟单位"的写法，避免把 "30 min" 之外的词误判成单位。
    """
    m = re.search(r"\d+(?:\.\d+)?\s*(min|mins|minutes?|s|secs?|seconds?|"
                  r"h|hrs?|hours?|d|days?|分钟|秒|小时|天)\b", quote or raw or "", re.I)
    return m.group(1) if m else ""


def is_time_field(key: str) -> bool:
    return key in _TIME_FIELDS
