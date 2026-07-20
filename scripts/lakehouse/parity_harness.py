"""G4 parity harness: FalkorDB read path vs lakehouse read path, same queries.

Compares top-k results by normalized-text identity (id spaces differ between the
stores). Runs lexical-vs-lexical by default (point POPULI_EMBED_URL at a dead
port) so the comparison isn't confounded by embedder availability; semantic
parity is gated separately after G2/G3 embeds land.

Usage: parity_harness.py [--k 8] [--student student_tdayton25_gme_populiweb_com]
Needs the socat proxy (127.0.0.1:6391 -> live falkordb).
"""
import argparse
import asyncio
import hashlib
import json
import sys
import types

sys.path.insert(0, "/home/deathstar/code/Apostles")

# Stub app.config: the harness venv's pydantic-settings is stricter about extra
# .env keys than the app's pinned version. The harness only needs the flag off
# (knn.retrieve must take its legacy FalkorDB path for the comparison).
_cfg = types.ModuleType("app.config")
_cfg.settings = types.SimpleNamespace(lakehouse_retrieval=False)
sys.modules["app.config"] = _cfg

from falkordb import FalkorDB  # noqa: E402


def norm_key(text: str) -> str:
    return hashlib.sha1(" ".join((text or "").lower().split())[:160].encode()).hexdigest()[:12]


def sample_queries(n: int = 12) -> list:
    from app.lakehouse.store import open_table
    rows = open_table("student_mentions").search().limit(2000).to_list()
    concepts = sorted({r["concept_name_key"].replace("-", " ").replace("_", " ")
                       for r in rows if r.get("concept_name_key")})
    generic = ["covenant with israel", "meaning of baptism", "role of the church",
               "grace and free will"]
    step = max(1, len(concepts) // max(1, n - len(generic)))
    return (concepts[::step][: n - len(generic)] + generic)[:n]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--student", default="student_tdayton25_gme_populiweb_com")
    args = ap.parse_args()

    from app.graph import knn
    from app.lakehouse.retrieval import student_retrieve
    graph = FalkorDB(host="127.0.0.1", port=6391).select_graph(args.student)
    key = args.student.removeprefix("student_")

    queries = sample_queries()
    report, overlaps = [], []
    for q in queries:
        falkor_rows, fmode = await knn.retrieve(graph, query_text=q, k=args.k)
        lake_rows, lmode = await student_retrieve(key, query_text=q, k=args.k)
        f_keys = {norm_key(r["text"]) for r in falkor_rows}
        l_keys = {norm_key(r["text"]) for r in lake_rows}
        denom = max(1, min(len(f_keys), len(l_keys)))
        ov = len(f_keys & l_keys) / denom if (f_keys or l_keys) else 1.0
        # Tie-aware equivalence: same scorer on same data ranks tied rows
        # arbitrarily; if the sorted score vectors match, the result sets are
        # substitutions within ties, not retrieval divergence.
        f_scores = sorted((round(r["score"], 4) for r in falkor_rows), reverse=True)
        l_scores = sorted((round(r["score"], 4) for r in lake_rows), reverse=True)
        equiv = f_scores == l_scores
        overlaps.append(1.0 if equiv else ov)
        report.append({"q": q, "falkor": f"{len(falkor_rows)}/{fmode}",
                       "lake": f"{len(lake_rows)}/{lmode}", "overlap": round(ov, 2),
                       "score_vec_equal": equiv})
    mean = sum(overlaps) / len(overlaps)
    print(json.dumps({"queries": report, "mean_overlap_tie_aware": round(mean, 3),
                      "gate_0.7": mean >= 0.7}, indent=2))
    return 0 if mean >= 0.7 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
