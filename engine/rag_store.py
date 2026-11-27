"""复盘向量库：把"现象 + 根因 + 措施"存进 ChromaDB，供追问时检索历史经验。

三条设计约束（都是踩过坑之后定的）：

1. **归档不能被向量化拖死**。归档是主业务，向量化是增强。Chroma 挂了、
   目录写不了、依赖没装，都只降级不抛错，业务侧照样完成。
2. **不依赖在线模型下载**。chromadb 默认会拉 all-MiniLM-L6-v2（约 80MB），
   公司网络/RAG 场景经常拉不下来，一失败整条归档链路就断。这里改成自己算
   向量（字符 n-gram 哈希），零下载、零额外依赖、离线可用。
   代价是语义弱于 MiniLM —— 但复盘文本里"投诉/排班/缺货/回访"这类词
   字面重合度高，检索效果够用。要升级只需替换 `_embed()` 并重建集合。
3. **幂等**。同一条异常重复归档只保留一份（按 anomaly_id upsert），
   否则向量库里同一件事有多个版本，检索时互相打架。

向量归一化后用 L2 距离排序，等价于余弦相似度 —— 这样不依赖 chroma 各版本
在 collection metadata 上的差异（1.x 改过 hnsw 配置的写法）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
_DIR = Path(os.getenv("SENTINEL_RAG_DIR") or (ROOT / "data" / "chroma"))
_DIM = 256
_COLLECTION = "post_mortem"

_client = None
_coll = None
_backend = "hash-ngram-256"


def _log(msg: str) -> None:
    print(f"[rag] {datetime.now():%H:%M:%S} {msg}", flush=True)


# ---------------------------------------------------------------- 向量
def _hash_vec(text: str, dim: int = _DIM) -> list[float]:
    """字符 2/3-gram 哈希（无符号计数）。中文没有空格，按字符切比按词切稳。

    这里刻意**不用带符号哈希**：短查询与长文档几乎不重叠时，带符号会让
    点积变成负数，余弦直接掉到 -0.5，界面上看着像"完全不相关"。
    全正计数 + L2 归一化后，余弦落在 [0,1]，排序不变但数值可读。
    """
    vec = [0.0] * dim
    t = (text or "").strip()
    if not t:
        return vec
    for n in (2, 3):
        for i in range(max(0, len(t) - n + 1)):
            gram = t[i:i + n]
            h = int(hashlib.md5(gram.encode("utf-8")).hexdigest()[:8], 16)
            vec[h % dim] += 1.0
    # 长文档普遍更长，做一次次线性压缩，避免"越长越像"
    vec = [1.0 + math.log(x) if x > 1.0 else x for x in vec]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _embed(texts: list[str]) -> list[list[float]]:
    """唯一需要替换的入口：换成模型向量只改这里。"""
    return [_hash_vec(t) for t in texts]


# ---------------------------------------------------------------- 连接
def _collection():
    """懒加载。第一次调用才建目录/连库，import 本模块没有副作用。"""
    global _client, _coll
    if _coll is not None:
        return _coll
    import chromadb

    _DIR.mkdir(parents=True, exist_ok=True)
    _client = chromadb.PersistentClient(path=str(_DIR))
    _coll = _client.get_or_create_collection(name=_COLLECTION)
    _log(f"向量库就绪：{_DIR}（已有 {_coll.count()} 条）")
    return _coll


def compose_text(data: dict) -> str:
    """拼检索文本。标题/指标也带进去：追问时用户常说"投诉那条"。"""
    parts = []
    title = str(data.get("title") or "").strip()
    metric = str(data.get("metric_key") or "").strip()
    if title or metric:
        parts.append(f"【{title or metric}】{data.get('store_id') or ''} {data.get('biz_date') or ''}".strip())
    parts.append(f"现象：{str(data.get('phenomenon') or '').strip()}")
    parts.append(f"根因：{str(data.get('root_cause') or '').strip()}")
    parts.append(f"措施：{str(data.get('fix_action') or '').strip()}")
    return "\n".join(p for p in parts if p and not p.endswith("："))


def _meta(data: dict) -> dict:
    """chroma 的 metadata 只接受 str/int/float/bool，None 必须剔掉。"""
    raw = {
        "anomaly_id": data.get("anomaly_id"),
        "store_id": data.get("store_id"),
        "biz_date": data.get("biz_date"),
        "metric_key": data.get("metric_key"),
        "severity": data.get("severity"),
        "rule_code": data.get("rule_code"),
        "title": data.get("title"),
        "indexed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return {k: v for k, v in raw.items() if v not in (None, "")}


def add_to_memory(text: str, metadata: dict | None = None,
                  doc_id: str | None = None) -> dict:
    """把一段文本写进向量库。失败只返回 ok=False，不抛异常。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "msg": "空文本，跳过"}
    try:
        coll = _collection()
        _id = str(doc_id or hashlib.md5(text.encode("utf-8")).hexdigest()[:16])
        coll.upsert(ids=[_id], documents=[text],
                    embeddings=_embed([text]),
                    metadatas=[metadata or {}])
        _log(f"已入库 id={_id}（当前 {coll.count()} 条）")
        return {"ok": True, "id": _id, "backend": _backend, "count": coll.count()}
    except Exception as exc:
        _log(f"写入失败（业务不受影响）：{type(exc).__name__}: {exc}")
        return {"ok": False, "msg": f"{type(exc).__name__}: {exc}"}


def add_to_vector_db(post_mortem_data: dict) -> dict:
    """兼容旧挂载点的名字：传结构化复盘，内部拼文本后入库。"""
    data = dict(post_mortem_data or {})
    return add_to_memory(compose_text(data), _meta(data),
                         doc_id=str(data.get("anomaly_id") or "") or None)


def _grams(text: str, ns: tuple[int, ...] = (2, 3)) -> set[str]:
    s: set[str] = set()
    t = text or ""
    for n in ns:
        for i in range(max(0, len(t) - n + 1)):
            s.add(t[i:i + n])
    return s


def search(query: str, k: int = 3, where: dict | None = None) -> list[dict]:
    """检索最相似的 k 条复盘。空库/异常都返回 []，调用方不用特判。

    纯哈希向量的排序在"短问句 vs 长文档"上不稳（维度别名 + 长度差异），
    所以取 3 倍候选后做一次**词面重合度重排**：0.5×余弦 + 0.5×查询 n-gram 命中率。
    这不是花活——对"投诉镜片坏了"这类短问句，重合率比余弦更贴合人的直觉。
    """
    q = (query or "").strip()
    if not q:
        return []
    try:
        coll = _collection()
        if coll.count() == 0:
            return []
        res = coll.query(query_embeddings=_embed([q]),
                         n_results=max(1, min(int(k) * 3, 20)),
                         where=where or None,
                         include=["documents", "metadatas", "distances"])
    except Exception as exc:
        _log(f"检索失败：{type(exc).__name__}: {exc}")
        return []

    qg = _grams(q)
    scored: list[dict] = []
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]
    ids = (res.get("ids") or [[]])[0]
    for i, doc in enumerate(docs):
        d = float(dists[i]) if i < len(dists) else 2.0
        # chroma 的 l2 距离是**平方** L2（hnswlib 口径）。
        # 归一化向量下 d = 2 - 2cos，所以 cos = 1 - d/2。
        cos = max(-1.0, min(1.0, 1.0 - d / 2.0))
        overlap = (len(qg & _grams(doc)) / len(qg)) if qg else 0.0
        scored.append({
            "id": ids[i] if i < len(ids) else "",
            "text": doc,
            "metadata": metas[i] if i < len(metas) else {},
            "similarity": round(0.5 * max(0.0, cos) + 0.5 * overlap, 4),
            "cosine": round(cos, 4),
            "overlap": round(overlap, 4),
        })
    scored.sort(key=lambda x: -x["similarity"])
    return scored[:max(1, int(k))]


def stats() -> dict:
    try:
        coll = _collection()
        return {"ok": True, "backend": _backend, "dir": str(_DIR),
                "collection": _COLLECTION, "count": coll.count(), "dim": _DIM}
    except Exception as exc:
        return {"ok": False, "backend": _backend, "dir": str(_DIR),
                "msg": f"{type(exc).__name__}: {exc}"}
