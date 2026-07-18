"""Daily Apostles-channel post generator — public-domain sources ONLY.

Picks a passage from the western_data canon (Summa, English Dominican
translation — public domain), has Qwen distill key points + one reflective
question, and emits a ready-to-post Telegram message. Deterministic
day-indexed rotation; copy rules enforced (no em dashes). Run inside the
web/worker image:  docker exec -e PYTHONPATH=/app apostles-web-1 \
    python scripts/channel_daily_post.py [day_offset]

Prints JSON {title, ref, post}. Posts are STAGED for review — this script
never posts anywhere itself.
"""

import asyncio
import json
import re
import sys
from datetime import date


async def main(offset: int = 0) -> None:
    from app.patristics.schema import graph
    g = graph("western_data")
    total = g.query(
        "MATCH (:Work)-[:HAS_CHUNK]->(c:PatristicChunk) RETURN count(c)"
    ).result_set[0][0]
    if not total:
        print(json.dumps({"error": "no public-domain chunks available"}))
        return
    # deterministic daily rotation, striding so consecutive days land in
    # different parts of the corpus rather than adjacent chunks
    idx = ((date.today().toordinal() + offset) * 977) % total
    row = g.query(
        "MATCH (f:Father)-[:WROTE]->(w:Work)-[:HAS_CHUNK]->(c:PatristicChunk) "
        "RETURN f.name, w.title, coalesce(c.ref,''), c.text "
        "ORDER BY id(c) SKIP $i LIMIT 1", {"i": idx}).result_set
    if not row:
        print(json.dumps({"error": "chunk fetch failed"}))
        return
    father, work, ref, text = row[0]
    # heal PDF line-break hyphenation and reflow whitespace
    excerpt = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", (text or ""))
    excerpt = re.sub(r"\s+", " ", excerpt).strip()[:900]

    from app.qwen import chat_json
    out = await chat_json(
        [{"role": "system",
          "content": "You distill classic Christian texts for students. "
                     "JSON only. No em dashes anywhere."},
         {"role": "user",
          "content": f"PASSAGE from {father}, {work} {ref}:\n{excerpt}\n\n"
                     'Return {"hook": "one arresting sentence about what this '
                     'passage teaches (plain modern English, faithful to the '
                     'text, no invention)", "points": ["2 short key points, '
                     'each grounded in the passage"], "question": "one '
                     'reflective question a student could sit with today"}'}],
        schema={"type": "object",
                "properties": {"hook": {"type": "string"},
                               "points": {"type": "array",
                                          "items": {"type": "string"}},
                               "question": {"type": "string"}},
                "required": ["hook", "points", "question"]},
        max_tokens=400, temperature=0.4)

    quote = excerpt[:280].rsplit(" ", 1)[0] + ("..." if len(excerpt) > 280 else "")
    post = (f"📖 {father} · {work}" + (f" · {ref}" if ref else "") + "\n\n"
            f"“{quote}”\n\n"
            f"{out['hook']}\n\n"
            + "\n".join(f"• {p}" for p in out["points"][:2]) + "\n\n"
            f"🤔 {out['question']}\n\n"
            f"Study your own courses with Apostles: "
            f"https://apostles.realtimedata.ai/ or message "
            f"@ApostlesLearning_bot")
    post = re.sub(r"\s*—\s*", ", ", post)
    print(json.dumps({"title": f"{father}: {work} {ref}".strip(),
                      "post": post}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 0))
