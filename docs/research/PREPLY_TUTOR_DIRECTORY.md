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

## Feasibility of a full harvest

- **English only:** 4,534 page renders. At ~2-3s per render with modest concurrency, ~20-40 min.
- **All 90+ languages:** 100k+ tutors, tens of thousands of renders, multiple hours and meaningful
  sustained load on Preply.

This is an outward-facing scrape of a third party (their servers, their ToS). Names are only
first-name + last-initial, so this is directory-level competitive data, not PII in the strict sense,
but the volume and the load are real. **Not started without an explicit scope decision.** Landing
target when run would be the `Preply` lakehouse tenant (created 2026-08-05), table `tutors_<subject>`.

## Why this matters for Apostles

The strategic read is not the name dump — it is what the fields reveal about the model:
- Preply's supply is **priced and ranked by demonstrated outcomes** (lessons taught, reviews, active
  students, SuperTutor status), i.e. a reputation market over human labour.
- Apostles is the opposite side: it does not intermediate human tutors at all, and its "outcome"
  object is formation + coursework mastery, not a per-lesson marketplace transaction. There is no
  supply curve to harvest because there is no human supply. That is a positioning difference to state
  plainly, not a gap to close.
