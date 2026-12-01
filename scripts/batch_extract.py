"""批量抽取：按文献逐篇跑，中途断了能接着跑，不丢已抽结果。

为什么需要它
------------
Web 界面一次任务把本批所有块混在一起，跑到一半断线就只剩 last_extract.json
里那一批；文献一多这就不是能接受的工作方式。本脚本把粒度降到**单篇文献**：
每篇抽完立刻落一份 JSON，重跑时跳过已完成的 doc_id，最后汇总成一个数据集。

用法（项目根目录、my_venv 的 python）：
    python scripts/batch_extract.py --out D:/tmp/batch_out --limit 10
    python scripts/batch_extract.py --out D:/tmp/batch_out --limit 10 --resume
    python scripts/batch_extract.py --out D:/tmp/batch_out --summary-only

设计约束：
  * 输出目录由 --out 指定，不写 data/output（不污染生产结果）。
  * 不改 config.yaml；--local 只在内存里把 LLM 切到本机 LM Studio。
  * 每篇独立失败、独立记录，一篇失败不影响其余文献。
  * 只抽首轮 + 后处理，不自动写用户的 Excel（结果先落 JSON，由人确认再用）。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rag import config as cfg


def _conf(args) -> dict:
    conf = copy.deepcopy(cfg.load())
    if args.local:
        conf["llm"]["base_url"] = "http://127.0.0.1:1234/v1"
        conf["llm"]["model"] = "google/gemma-4-12b-qat"
        conf["llm"]["api_key"] = ""
        g = conf["llm"]["gen"]
        g["reasoning_effort"] = "none"
        g["disable_thinking"] = True
        g["stream"] = True
        g["retries"] = 1
    cfg._config = conf
    return conf


def _doc_ids(store, args) -> list[str]:
    if args.docs:
        return [d.strip() for d in args.docs.split(",") if d.strip()]
    ids = sorted({c.doc_id for c in store.chunks})
    return ids[:args.limit] if args.limit > 0 else ids


def _done_path(out: str) -> str:
    return os.path.join(out, "_done.json")


def _load_done(out: str) -> dict:
    p = _done_path(out)
    if not os.path.exists(p):
        return {}
    try:
        return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_done(out: str, done: dict) -> None:
    tmp = _done_path(out) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(done, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _done_path(out))


def _summary(out: str) -> dict:
    import glob
    files = sorted(glob.glob(os.path.join(out, "doc_*.json")))
    n_rec = n_field = 0
    for fp in files:
        try:
            d = json.load(open(fp, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        n_rec += int(d.get("records_count") or 0)
        n_field += int(d.get("fields") or 0)
    done = _load_done(out)
    failed = [k for k, v in done.items() if v.get("status") != "ok"]
    return {"docs_written": len(files), "records": n_rec, "fields": n_field,
            "failed_docs": failed, "failed_count": len(failed)}


def run(args) -> dict:
    from rag.extract.schema import build_schema_from_headers
    from rag.index.store import Store
    from rag.pipeline import RagPipeline

    os.makedirs(args.out, exist_ok=True)
    conf = _conf(args)
    store = Store(cfg.path("project.index_dir")).load()
    docs = _doc_ids(store, args)
    done = _load_done(args.out) if args.resume else {}
    pipe = RagPipeline(conf=conf, lazy=False)

    headers = None
    if args.headers:
        headers = [h.strip() for h in args.headers.split(",") if h.strip()]
    schema = None if headers else args.schema

    t0 = time.time()
    for i, doc in enumerate(docs, 1):
        if args.resume and done.get(doc, {}).get("status") == "ok":
            continue
        fp = os.path.join(args.out, f"doc_{i:04d}.json")
        started = time.time()
        try:
            res = pipe.extract(doc_ids=[doc], mode=args.mode,
                               max_chunks=args.max_chunks,
                               headers=headers, schema=schema,
                               workers=args.workers)
            recs = res.get("records") or []
            payload = {
                "doc_id": doc, "status": "ok",
                "picked_chunks": res.get("picked_chunks", 0),
                "records_count": len(recs),
                "fields": sum(len(r.all_fields()) for r in recs),
                "elapsed_s": round(time.time() - started, 1),
                "units": res.get("units"),
                "join": res.get("join"),
                "process_card": res.get("process_card"),
                "rounds": {k: v for k, v in (res.get("rounds") or {}).items()
                           if k not in ("log", "fill_before", "fill_after", "fill_delta")},
                "records": [r.to_dict() for r in recs],
            }
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            done[doc] = {"status": "ok", "records": len(recs), "file": os.path.basename(fp)}
            print(f"[{i}/{len(docs)}] {doc}: {len(recs)} 条 / "
                  f"{payload['elapsed_s']}s", flush=True)
        except Exception as e:                       # noqa: BLE001 单篇失败不拖垮整批
            done[doc] = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
            print(f"[{i}/{len(docs)}] {doc}: 失败 {type(e).__name__}: {e}", flush=True)
        _save_done(args.out, done)                   # 每篇都存，断电也只丢当前这一篇

    out = _summary(args.out)
    out["elapsed_s"] = round(time.time() - t0, 1)
    with open(os.path.join(args.out, "_summary.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="输出目录（不写 data/output）")
    ap.add_argument("--docs", default="", help="逗号分隔的 doc_id；留空=全部文献")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 篇（0=不限）")
    ap.add_argument("--resume", action="store_true", help="跳过已完成的 doc_id")
    ap.add_argument("--summary-only", action="store_true", help="只汇总已有结果")
    ap.add_argument("--local", action="store_true", help="内存切到本机 LM Studio")
    ap.add_argument("--mode", default="auto")
    ap.add_argument("--max-chunks", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--schema", default="")
    ap.add_argument("--headers", default="", help="逗号分隔的目标表列名（优先于 --schema）")
    args = ap.parse_args()

    if args.summary_only:
        print(json.dumps(_summary(args.out), ensure_ascii=False, indent=1))
        return 0
    out = run(args)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["failed_count"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
