"""抽取基准测试：固定文献/固定块，对比改前改后的首轮抽取效果。

用途：验证提示词与规则改动是否真的提高抽取率（控制变量：同一批 chunk、
同一套 schema、同一模型、同一生成参数，只换 system prompt）。

用法（在项目根目录、用 my_venv 的 python）：
    python scripts/bench_extract.py --tag before --prompt-file /tmp/old_prompt.txt --local
    python scripts/bench_extract.py --tag after  --local
    python scripts/bench_extract.py --compare /tmp/bench_before.json /tmp/bench_after.json

设计约束：
  * 只跑首轮块级抽取（Extractor.extract），不跑 join / 工艺卡 / 多轮补全，
    因为这些后处理会额外调 LLM，无法把差异归因到提示词本身。
  * 结果写到 --out 指定路径（默认系统临时目录），不污染 data/output。
  * --local 只在本进程内把端点改到本机 LM Studio，不写 config.yaml。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rag import config as cfg
from rag.extract.schema import build_schema_from_headers
from rag.index.store import Store
from rag.models import Chunk

# 基准 schema：主表列名的代表子集，覆盖成分 + 工艺 + 性能，避免内置 94 字段
# 把本地小模型的输出预算撑爆（那会让"改前改后"都抽不出东西）。
BENCH_HEADERS = [
    "合金牌号", "Mg", "Si", "Cu", "Fe", "Mn", "Cr", "Zn", "Ti",
    "固溶温度(°C)", "固溶时间(h)", "时效温度(°C)", "时效时间(h)",
    "屈服强度(Mpa)", "抗拉强度(Mpa)", "延伸率(%)", "硬度(HV)",
]

# 固定基准文献：表格块多、成分/性能关键词密集，且跨表结构明显。
BENCH_DOCS = [
    "1-s2.0-S0010938X23007382-main",
    "1-s2.0-S0921509315306031-main",
    "materials-18-03663-v2",
]


def pick_chunks(store: Store, per_doc: int = 1) -> list[Chunk]:
    out: list[Chunk] = []
    for doc in BENCH_DOCS:
        tabs = [c for c in store.chunks if c.doc_id == doc and c.kind == "table"]
        tabs.sort(key=lambda c: c.page)
        out.extend(tabs[:per_doc])
    return out


def stats_of(records) -> dict:
    n = len(records)
    fields = verified = 0
    by_group: dict[str, int] = {}
    for r in records:
        for grp, name, fv in r.all_fields():
            if getattr(fv, "value", None) in (None, ""):
                continue
            fields += 1
            by_group[grp] = by_group.get(grp, 0) + 1
            ev = getattr(fv, "evidence", None)
            if ev is not None and getattr(ev, "verified", False):
                verified += 1
    return {"records": n, "fields": fields, "verified": verified,
            "verify_rate": round(verified / fields, 4) if fields else 0.0,
            "by_group": by_group,
            "warnings": sum(len(getattr(r, "warnings", [])) for r in records)}


def run(args) -> dict:
    conf = copy.deepcopy(cfg.load())
    if args.local:
        conf["llm"]["base_url"] = "http://127.0.0.1:1234/v1"
        conf["llm"]["model"] = "google/gemma-4-12b-qat"
        conf["llm"]["api_key"] = ""
        g = conf["llm"]["gen"]
        g["reasoning_effort"] = "none"
        g["disable_thinking"] = True
        g["max_tokens"] = 4096
        g["timeout_s"] = 300
        g["stream"] = True
        g["retries"] = 1
    conf["extract"]["batch_chunks"] = 1
    conf["extract"]["workers"] = 1
    conf["extract"]["json_object_mode"] = False   # 本地服务不支持 response_format
    conf["extract"]["table_context"] = {"enabled": True, "max_chars": 400}

    # 内存覆盖全局配置读值（cfg.get/load 走 _config），保证全链路用同一份 conf
    cfg._config = conf

    import rag.extract.extractor as ex_mod
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as f:
            ex_mod.SYSTEM_PROMPT = f.read()

    from rag.llm.client import LLMClient
    from rag.extract.extractor import Extractor

    store = Store(cfg.path("project.index_dir")).load()
    chunks = pick_chunks(store, per_doc=args.per_doc)
    specs = build_schema_from_headers(BENCH_HEADERS)["specs"]
    llm = LLMClient(conf)
    extractor = Extractor(llm, conf)

    t0 = time.time()
    recs = extractor.extract(chunks, specs, workers=1)
    elapsed = round(time.time() - t0, 1)

    out = {
        "tag": args.tag,
        "endpoint": conf["llm"]["base_url"],
        "model": conf["llm"]["model"],
        "prompt_sha1": __import__("hashlib").sha1(
            ex_mod.SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12],
        "chunks": [{"doc": c.doc_id, "page": c.page, "chars": len(c.text)}
                   for c in chunks],
        "elapsed_s": elapsed,
        **stats_of(recs),
        "dropped": len(extractor.dropped),
        "records_sample": [r.to_dict() for r in recs[:3]],
    }
    return out


def compare(a: dict, b: dict) -> None:
    print(f"{'指标':<18}{a['tag']:>12}{b['tag']:>12}{'变化':>12}")
    for k in ("records", "fields", "verified", "verify_rate", "warnings", "dropped", "elapsed_s"):
        x, y = a.get(k, 0), b.get(k, 0)
        print(f"{k:<18}{str(x):>12}{str(y):>12}{str(round(y - x, 4)) if isinstance(x, (int, float)) else '-':>12}")
    print("\n分组字段数：", a.get("by_group"), "->", b.get("by_group"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="run")
    ap.add_argument("--prompt-file", default="")
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--per-doc", type=int, default=1)
    ap.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "bench_extract.json"))
    ap.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = ap.parse_args()

    if args.compare:
        with open(args.compare[0], encoding="utf-8") as f:
            a = json.load(f)
        with open(args.compare[1], encoding="utf-8") as f:
            b = json.load(f)
        compare(a, b)
        return 0

    out = run(args)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in out.items() if k != "records_sample"},
                     ensure_ascii=False, indent=1))
    print(f"\n结果已写入 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
