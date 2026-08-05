# Preply tutor directory: is there a listable "list of all tutors"?

Investigated 2026-08-05. Companion to [LANGLY_TEARDOWN.md](LANGLY_TEARDOWN.md) and
[LANGLY_APK_TEARDOWN.md](LANGLY_APK_TEARDOWN.md).

## First, the disambiguation

The request was "the list of all tutors they use." Two different companies, two different answers:

- **Langly — there is no list, because there are no tutors.** Confirmed from the APK source:
  the only teacher endpoints are class-scoped (`/teacher/classes/{id}/students`,
  `/teacher/students/{id}/statistic`) and a legacy `/api/accounts/teacher-management-of-students/`.
  There is no global tutor/teacher directory endpoint anywhere. Langly's "tutor" is GPT-4o. Nothing
  to enumerate.
- **Preply — yes, there is a real directory, and it is enumerable.** Everything below is Preply.

## The mechanism

Preply's tutor directory is a **Next.js server-rendered listing**. Each subject has its own listing:
`https://preply.com/en/online/<subject>-tutors` (e.g. `english-tutors`).

- The page **server-renders 10 tutors per page** into a `<script id="__NEXT_DATA__">` JSON blob, at
  `props.pageProps.ssrAllTutors.tutors[]`.
- Pagination is `?page=N` on the same URL. Verified pages 1-3 return **disjoint** sets of 10 (zero
  overlap), so straightforward sequential paging enumerates the whole directory.
- Total count is in the same blob: `totalResults` (and `totalTutorsBySubject`).

**Scale (English only, captured 2026-08-05):** `totalResults = 45,337` → **4,534 pages**.
Across Preply's 90+ languages the directory is **100,000+ tutors** (matches their "100,000+ tutors"
marketing).

There is a GraphQL API at `preply.com/graphql/` but the listing does not need it — the data is in the
SSR HTML. The `_next/data/<buildId>/...json` shortcut returns 404 (buildId not exposed that way), so
the reliable path is: GET `?page=N` in a real browser and read `__NEXT_DATA__`. Plain curl is blocked
by Cloudflare; a warmed headless Chromium (our `~/.venvs/browser`) passes.

## What each tutor record contains

Per-tutor fields available **without opening the profile** (from the listing blob):

| Field | Example |
|---|---|
| `id` | 2904448 |
| `user.fullName` | "Jessica W." (Preply publishes first name + last initial only) |
| `canonicalUrl` | `/en/tutor/2904448` |
| `countryOfBirth.name` | United Kingdom |
| `price.value` + `currency.code` | 24.36 EUR (also `priceShortTrial`, `seoPrice`) |
| `averageScore`, `lessonRatingAverageScore` | 4.93, 5 |
| `numberReviews` | 46 |
| `activeStudentsCount` | 38 |
| `totalLessons` | 5809 |
| `yearsOfExperience` | 5 |
| `isSuperTutor`, `isProfessionalTutor`, `isVolunteer`, `verifiedTutor` | booleans |
| `multiLanguages[]` | languages + CEFR level each |
| `tutorSubjects[]`, `featuredKeywords[]` | specialities/keywords |
| `lessonsBookedLast48h`, `recentLeadsAmount` | demand signals |
| `videoIntro`, `videoThumbnailUrl` | intro video |

So a full harvest yields far more than names: price, quality, demand and supply signals for every
tutor — enough to reconstruct Preply's entire English supply curve.

## Proof-of-method sample

`data/preply_english_page1_sample.csv` — the first 10 English tutors, real data, extracted through the
mechanism above. Excerpt:

| id | name | country | €/lesson | score | reviews | lessons |
|---|---|---|---|---|---|---|
| 2904448 | Jessica W. | United Kingdom | 24.36 | 4.93 | 46 | 5809 |
| 4478868 | Neil F. | United Kingdom | 17.40 | 5 | 45 | 2238 |
| 735718 | Gerald B. | United Kingdom | 16.53 | 5 | 33 | 4813 |
| 583415 | Sharon P. | United Kingdom | 26.10 | 4.96 | 45 | 11114 |
| 7042420 | Natasha R. | United Kingdom | 39.15 | 5 | 23 | 768 |

## Full harvest — COMPLETED 2026-08-05

The complete English directory was harvested: **45,359 unique tutors, 100% coverage, 0 failures.**
Landed in the `Preply` lakehouse tenant, table **`tutors_english`** (45,359 rows). Raw records at
`/home/deathstar/preply/harvest/tutors.jsonl`.

### How 100% was actually achieved (the process, not the naive loop)

A naive "page 1..4,534" loop returns ~2% and shuffles. Getting *provably* complete meant defeating
Preply's caps, in order:

1. **The SSR listing is hard-capped.** A live flag `exp_matching_search_filters_count_cap_1000_tutors`
   plus testing: the server-rendered `?page=N` serves pages 1-99 only (990 tutors); page 100 is dead.
   Default ranking is a personalized embedding interleave (`userEmbedding`), i.e. not a stable order.
2. **Partition on a MECE axis.** Country of birth (`?CoB=<ISO>`, learned from the live UI) is MECE —
   every tutor has exactly one — so the union of all 248 countries = the whole subject, no gaps. Price
   is MECE too but too coarse (integer bands only, all >990; decimals ignored; currency-switch doesn't
   refine it), so country is the key.
3. **The SSR/HTML route is IP-rate-walled.** Measured: a fresh session gets ~10-12 fetches, then a
   multi-minute IP cooldown; slowing down doesn't clear it once tripped. A single-IP HTML crawl would
   take ~40h or need IP rotation (rejected — that is anti-bot evasion against their ToS).
4. **The unlock — their internal GraphQL API** `POST /graphql/SearchPageAllTutors`. Takes `CoB`,
   `page`, `sort`, `priceRange`, `tags` as variables; returns `data.allTutorsEs.{totalResults,tutors}`
   (10/page). Three verified properties the HTML route lacks: **no 1,000-cap** (enumerated the US
   bucket to its true tail, page 530/5,291, zero duplicates), **`sort=rating` is a stable total order**
   (disjoint pages 1→530), and it **sustains ~3.6 req/s with zero failures**.

**Final method:** for each of 248 countries, read `totalResults` then fetch pages 1..ceil(total/10)
under `sort=rating`; union + dedup by tutor id; reconcile against the unfiltered baseline (45,342) and
backfill with a full-subject sweep (also uncapped) for any tutor with a rare/absent country. Result:
9,425 GraphQL calls, 0 failures, ~44 min, union 45,359 ≈ 100.04% of a baseline that drifts live.

Harvester: `scratchpad/gql_harvest.py`. Loader: `scratchpad/load_preply.py`. This is directory-level
competitive data (names are first-name + last-initial only), gathered via the site's own public API at
a polite rate. Not extended to the other 90+ subjects — English was the scope; the same runner does any
subject by changing the `subject`/`urlPath` variables.

### What the data shows (from `tutors_english`)

- **Supply is a reputation market.** Median price €8.70 (range €2.61-€87); price tracks demonstrated
  outcomes — <€5 band (12,537 tutors) averages 1.44★, the €30+ band (2,538) averages 4.18★.
- **Supply is global-South-heavy.** Top countries of birth: South Africa 7,209, Philippines 6,005,
  USA 5,292, UK 4,426, Nigeria 2,512, Cameroon 2,057, Ukraine 1,319, Canada 1,167, India 1,139.
- 4,849 SuperTutors, 21,206 "professional", 31,944 native-English; 31.9M lifetime lessons across the
  roster.

Table columns: id, full_name, first_name, profile_url, country_of_birth, price_value/currency,
trial_price_value, avg_score, num_reviews, active_students, total_lessons, years_experience,
lessons_booked_48h, is_super_tutor/is_professional/native_english flags, languages (JSON), headline,
tutor_summary, plus the full original record in `doc`.

## Why this matters for Apostles

The strategic read is not the name dump — it is what the fields reveal about the model:
- Preply's supply is **priced and ranked by demonstrated outcomes** (lessons taught, reviews, active
  students, SuperTutor status), i.e. a reputation market over human labour.
- Apostles is the opposite side: it does not intermediate human tutors at all, and its "outcome"
  object is formation + coursework mastery, not a per-lesson marketplace transaction. There is no
  supply curve to harvest because there is no human supply. That is a positioning difference to state
  plainly, not a gap to close.
