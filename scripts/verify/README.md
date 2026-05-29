# Chat persistence verification

Headless-Chromium round-trip test for the localStorage chat history
feature in `app/templates/dashboard.html`.  Uses puppeteer-core from
the agents container to drive the existing `pac-chromium` headless
shell.

To run from the host:

    docker cp scripts/verify/test_chat_harness.html  pac-student-platform-agents-1:/tmp/test.html
    docker cp scripts/verify/serve_harness.cjs       pac-student-platform-agents-1:/tmp/serve.cjs
    docker cp scripts/verify/test_chat_persistence.cjs pac-student-platform-agents-1:/app/test_chat_persistence.cjs
    docker exec -d pac-student-platform-agents-1 node /tmp/serve.cjs
    docker exec pac-student-platform-agents-1 node /app/test_chat_persistence.cjs
    docker exec pac-student-platform-agents-1 pkill -f serve.cjs

Asserts: round-trip · TTL eviction · 60-turn cap · rehydration ·
idempotency · scroll-bug closure · ID→threadKey mapping.

15/15 green confirms the persistence layer works as designed.
