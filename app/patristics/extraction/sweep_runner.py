"""Full-corpus patristic concept-extraction sweep — background job.

Drains EVERY unprocessed :PatristicChunk through the extraction graph, building
the :Concept/:Locus/:REL taxonomy layer over the whole corpus.

Idempotent + resumable + bulk-tolerant: safe to re-run after any interruption
(content-hash / NULL-marker skips finished chunks); coverage flags are recorded
as :ReviewItems and do NOT halt the run.

    python -m app.patristics.extraction.sweep_runner
"""
from __future__ import annotations

import asyncio
import logging
import sys

from app.patristics.schema import graph
from . import sweep

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("patristic_sweep")


def _remaining() -> int:
    r = graph().query("MATCH (k:PatristicChunk) WHERE k.text IS NOT NULL AND k.text<>'' "
                      "AND k.concepts_extracted_at IS NULL RETURN count(k)")
    return r.result_set[0][0] if r.result_set else 0


async def _main() -> int:
    start_remaining = _remaining()
    log.info("=== PATRISTIC FULL-CORPUS SWEEP START — %d chunks remaining ===", start_remaining)
    res = await sweep(batch_size=25, continue_on_audit_fail=True)
    left = _remaining()
    log.info("=== SWEEP DONE — %s ===", res)
    log.info("=== remaining after run: %d (was %d) ===", left, start_remaining)
    # non-zero exit only on a hard failure (nothing drained despite work to do)
    return 0 if (left < start_remaining or start_remaining == 0) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
