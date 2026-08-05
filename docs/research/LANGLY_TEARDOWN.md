# Langly (langly.ai) teardown and what it means for Apostles

Researched 2026-08-05. Every claim below is sourced; unverified marketing claims are labelled as
such. Nothing here is inferred from a prior deliverable.

---

## 1. What Langly actually is

An AI-assisted, gamified English-learning app built on licensed Oxford University Press ELT
curriculum, sold as a $5-7/mo consumer subscription, but whose real distribution has come from
government ministries and a telco bundle rather than from consumers.

### Corporate

| Fact | Value | Source |
|---|---|---|
| Legal entity (US) | Langly Inc., 16192 Coastal Hwy, Lewes, DE 19958, reg. 6769874 | langly.ai/en/about |
| Legal entity (EU) | Langly OÜ (Estonia) — Apple App Store seller of record is "Langly OU" | App Store id6444303992 |
| Real engineering base | Chișinău, Moldova | LinkedIn, StartupMoldova |
| Founded | 2021 | Tracxn |
| Headcount | 13-14 (11-50 band) | Tracxn (Jun 2026), LinkedIn |
| Founder / CEO | Vitalii Petrosyan (Orlando FL + Chișinău) | LinkedIn |
| CFO / CPO-CMO / CTO | Anton Shvets / Natalia Sleptov / Evghenii Rogovets | langly.ai/en/about |

The Lewes DE address is a registered-agent mailbox, not an office. The company is Moldovan with a
Delaware wrapper and an Estonian app-store entity.

**Origin story.** Petrosyan ran a translation app and observed that ~30% of its users were trying
to learn English. He then spent a year surveying 12,000+ users across the US, LatAm and Europe
before building Langly. Thesis: ~60M non-English speakers in the US alone.

**Team continuity.** Most of the team has worked together ~8 years.

### Capital

| Item | Amount | Nature | Date |
|---|---|---|---|
| Seed round | $200K | Real equity. Soft Investments Group + BAJ Accelerator | 8 Apr 2024 |
| Microsoft for Startups | $150K-$175K | **Cloud credits, not cash** (their own posts say both numbers) | 2023 |
| EBRD Star Venture | n/a | Mentoring/support programme, **not equity** | - |
| "Backed by Google" | n/a | Selection for the Google **#WeArePlay** marketing campaign | - |

Total genuine outside cash raised: **~$200K**. Every other "backer" in their marketing is a
credits programme, an accelerator, or a promotional feature.

### Awards

- EdTech Breakthrough Awards 2024, Language Learning Software / Best Language Learning Solution
- EdTech Cool Tool Awards 2024 (EdTech Digest) finalist
- EdTechX (IBIS Capital) Language Learning Award shortlist
- MITP (Moldova IT Park) Awards, Best Startup nomination

---

## 2. The product

**Apps.** `com.langly.edmd` on Google Play and `id6444303992` on iOS, both titled *Langly - learn
Oxford English*.

**Learning model.**
- Narrative gamification: the learner follows a character (Julia Summers) through a story arc,
  with levels, points, challenges, streaks and friend leaderboards.
- Curriculum is licensed Oxford University Press ELT material, marketed as an "official Oxford
  University Press partnership."
- **AI Speaking Coach**: real-time pronunciation and fluency feedback, 24/7, adapting to the
  learner's style.
- Coverage across reading, listening, writing, speaking; vocabulary and grammar laddered by CEFR.
- **Social Emotional Learning** woven into the gamification. This is their genuine pedagogical
  differentiator against Duolingo, and it is what the Moldovan ministry cited.
- Certification path: "internationally recognized certificates starting at A2," anchored on the
  **Oxford Test of English** (OUP's A2-B2 CEFR exam).
- Exam-prep framing for IELTS, TOEFL, Cambridge, OTE.

**Content maturity.** As of the 2024 award interview the ladder was incomplete: A2 due "by year
end," C1 "next year." A product selling B2/C1 exam prep while its own content stopped at A2.

**Pricing.** Annual $5/mo ($60/yr, "$0.16/day", shown as 50% off $10); monthly $7/mo (30% off);
7-day free trial. Note the drift: the 2023-2024 positioning was "free and easily accessible to
everyone," with revenue coming "from partnerships and strategic collaborations rather than direct
user fees." They have since bolted a consumer subscription on top.

**Tech.** No public engineering detail. Microsoft for Startups credits imply Azure. CTO profile
cites Agile, CI/CD and machine learning. There is no published model, no open source, no API.

---

## 3. Traction: the number that matters

| Metric | Value | Source |
|---|---|---|
| Google Play lifetime downloads | **~4,400** (listed install band 1,000+) | AppBrain, Jul 2026 |
| Play listing age | live since Jan 2025; last update 24 Dec 2025 | AppBrain |
| iOS ratings (GB) | **1 rating, 1.0 star** | App Store |
| Only visible iOS review | "Hello I can't register for the game, why" (Feb 2025) | App Store |
| Website claim | "Thousands of Learners. Proven Results." | langly.ai |
| Website claim | "55% of students showing significant proficiency gains in our nationwide pilot" | langly.ai |

Several other headline percentages on the homepage render as **0%** in the delivered HTML. The
social-proof block is broken in production.

Four years in, with an Oxford licence, four awards, EBRD, Google and a national ministry
deployment, the consumer product has roughly **4,400 Android downloads**.

### Name collisions to avoid

- *Langly: Learn English*, iOS `id6746950993`, seller **JOONGYU HAN**, $6.99/wk or $39.99/yr,
  v1.0.2 Jul 2025 — a **different, unrelated** app.
- `langly.co` — camera bags. `langly.net` — comprehensible-input videos. Neither is this company.

---

## 4. Where their users actually came from

They have three distribution channels and none of them is consumer marketing.

**1. Moldova, Ministry of Education and Research national pilot.**
Second semester of AY 2024-2025, 5th and 6th grade. Ministry and RadioMoldova state **200 teachers
and ~5,000 pupils**; Langly's own post says **40 teachers** were selected. Four weeks of teacher
training, then student rollout. Funded by **USAID's Future Technologies Activity**, the **Embassy
of Sweden in Chișinău** and the **British Embassy in Chișinău**, delivered with the National Center
for Digital Innovations in Education (Clasa Viitorului). Teachers and students got **free**
accounts, training and implementation support.

**2. Telco bundling in Uzbekistan.** Langly is embedded inside **OQ Mobile**, the digital-first
sub-brand of Beeline Uzbekistan (VEON). Claimed reach "8M+ users via Beeline." Zero marketing spend
distribution.

**3. The credential move (their single most valuable asset).** Moldova's Ministry expanded
recognition of the **Oxford Test of English** for the National Baccalaureate, granting **automatic
exemption from the English exam**. Langly is the delivery vehicle for a credential that now removes
a mandatory state exam.

Also claimed: a deployment at the **University of São Paulo** (unverified independently).

---

## 5. The pivot Langly is currently executing

Their LinkedIn company description no longer describes a game. Verbatim:

> "Oxford-grade AI & Blockchain certification: The institutional standard for global English and
> high-stakes verification."

Listed specialties: digital English education and certification; AI-powered learning platforms;
**B2B2G educational solutions for ministries and universities**; large-scale institutional
deployment and dashboard analytics. Plus "Pending UNICEF Certified Digital Public Good status."

**But the public website has not moved.** The full sitemap is six locales of home / about /
news (~76 EN blog posts) / Lingo Corner / legal / contact. There is **no institutions page, no
schools page, no business page, no certification page, and no seat pricing**. The only institutional
surface anywhere on the site is one card in a "Langly Is Perfect For…" grid that mentions a teacher
dashboard and blended learning. Blog cadence thins sharply after Jan 2025.

So: **sales has moved to ministries and universities while the product's public face is still a
$5/mo consumer app with a broken stats block.**

### Claims to treat as marketing until proven

| Claim | Status |
|---|---|
| "Blockchain certification" | No product evidence anywhere. Appears only in the LinkedIn blurb. |
| "Pending UNICEF Certified Digital Public Good" | Self-asserted, "pending"; no DPG Alliance registry entry found. |
| "Backed by Google" | Google #WeArePlay campaign feature, not investment. |
| "Backed by EBRD" | Star Venture mentoring programme, not investment. |
| "55% proficiency gains" | No n, no baseline, no control, no methodology. Their own pilot writeup contains zero evaluation framework, and their teacher count contradicts the Ministry's. |

---

## 6. Langly vs Apostles

| Dimension | Langly | Apostles |
|---|---|---|
| Subject | English. One skill, universal, CEFR-laddered | The student's own coursework plus Christian formation |
| Content origin | **Rented** (OUP licence) | Institution's own LMS material plus per-confession canon |
| Learner | K-12 and adult ESL, Eastern Europe / LatAm / Central Asia | Christian higher-ed students (CCCU, ATS, ABHE, TRACS) |
| Buyer | Ministries, telcos, universities, consumers | Colleges and seminaries on Populi; direct student subs |
| Unit economics | Consumer $60/yr; ministry deals donor-funded, effectively free | $500-1,500/mo per campus; target 10-15 campuses |
| Outcome sold | A CEFR certificate that **exempts you from a state exam** | Formation plus academic performance. **No external credential today** |
| AI posture | AI teaches and grades speech; content is fixed | AI **never writes**; Socratic only; grounded in the student's material behind an HHEM faithfulness gate |
| Architecture | Mobile app plus cloud backend, teacher dashboards | 9-service compose stack, ~24 LangGraphs, per-student isolated FalkorDB graph, per-confession canon, LanceDB lakehouse |
| Inference | Cloud (Azure credits) | Local-first: Qwen, Voyage 2048d, HHEM, all on-prem |
| Traction | ~4.4k Android downloads; 5,000-pupil state pilot; telco bundle | Pilot at GM Euphemia; 55 verified Populi prospects |
| Capital | $200K seed plus credits plus awards | Bootstrapped, 40 h/wk founder time |
| Moat | The OUP licence plus ministry relationships | Confessional isolation, Socratic guarantee, Populi-shaped ingestion |

**Are they competitors?** No. Zero overlap in subject, buyer, geography or theology. Langly is the
closest available **proof-of-shape**: a ~14-person team selling AI-mediated learning into
institutions by borrowing an established academic brand's authority. That is precisely the Apostles
motion, run three years ahead of us, with the receipts visible.

---

## 7. What to copy

**7.1 The credential is the product; the app is the delivery vehicle.**
Their single most valuable asset is not the AI and not the Oxford licence. It is the Moldovan
Ministry granting OTE an automatic Baccalaureate exemption. That converts "we have an app" into
"our certificate removes a mandatory exam." Every other asset they hold is noise beside it.

Apostles has **no credential today**. The Mastery Map answers "how am I doing?" but nothing external
ever certifies the answer. That is the gap.

**7.2 Borrowed institutional trust beats built brand.**
Oxford University Press is what gave a 14-person Moldovan startup permission to be taken seriously by
a Ministry. This is the same "trust anchor inside the repeated game" rule already written into the
Apostles game plan for the Africa track. It applies to the US college track too.

**7.3 Donor money is a legitimate edtech GTM channel.**
USAID plus the Swedish and British embassies paid for a national deployment. The schools did not buy;
a donor did. This is the exact shape the Africa ministry-formation track already assumes.

**7.4 Distribution can be rented.**
The OQ/Beeline bundle put Langly in front of millions with no marketing budget.

**7.5 Awards are cheap and they work on institutional buyers.**
Four submission-driven award entries produced most of their credibility surface, and Ministries cite
them.

---

## 8. What to refuse to copy

**8.1 Awards and logos are not traction.** Four years, an Oxford partnership, four awards, EBRD,
Google, a $200K raise and a national ministry pilot produced ~4,400 Android downloads and one 1-star
iOS review. The consumer funnel never happened.

**8.2 A free donor-funded pilot is not revenue.** 5,000 pupils on free accounts. When the donor cycle
ends the deployment ends, and USAID as a funder in 2025-2026 is a structurally dead channel.

**8.3 Renting the curriculum caps you.** OUP is both their moat and their ceiling. They can never own
the outcome, never price above the licence, and can be replaced by the next licensee. The Apostles
equivalent trap is depending on any single content vendor. (Cf. Logos Library, already rejected on
DRM.)

**8.4 Incoherent positioning kills institutional deals.** LinkedIn says "the institutional standard
for high-stakes verification"; the homepage says $5/mo and renders 0% in its own stats block. A
procurement officer who spends ten minutes on diligence sees a consumer app with 4k downloads.
Positioning has to hold on **every** surface a buyer touches.

**8.5 Their numbers do not survive audit.** "55% of students showing significant proficiency gains"
with no n, no baseline, no control and no methodology, plus a teacher count that contradicts the
Ministry's own figure. Under the CFO-defensible standard none of it survives.

---

## 9. Recommended pivot for Apostles

**Thesis: move Apostles from a study platform to a formation-credential platform.**

Ranked by leverage.

**P1. Find the Apostles equivalent of the OTE Baccalaureate exemption.**
The strongest candidate is already in the portfolio, currently mis-ranked. **Ordination exams
(BCE/GOE)** sit at 15% of time as a "wedge, not P&L." Langly's evidence inverts that judgement: a
credential a judicatory recognises is the single highest-authority, lowest-substitutability object
available to us. Concrete target: get **one** diocese or denominational board of examining chaplains
to state that an Apostles readiness report is accepted as evidence toward ordination readiness. That
is the Moldova move, in our market.

Secondary candidates: CEU / continuing-ed credit for lay ministry formation on the Africa track; a
registrar-attachable "concept mastery transcript" for a Populi campus.

**P2. Borrow an academic brand instead of building one.**
In feasibility order:
1. **Populi.** Populi is the Oxford of this market: ~360 Christian colleges already trust it. A
   Populi partner listing is worth more than twenty cold registrar calls, and it also replaces HAR
   scraping with sanctioned API access.
2. **An accreditor.** ABHE and TRACS are small and reachable; ATS is the prize.
3. **A press.** The patristic/Orthodox analogue of OUP: SVS Press, Ancient Faith, IVP Academic.
   (Logos/Lexham is closed on DRM; do not re-attempt.)

**P3. Copy the donor-funded deployment, change the wallet.**
Take the mechanic (learner never pays, an institution's funder pays), reject the funder. Not USAID.
Denominational mission boards, Lilly Endowment, Templeton, In Trust Center, diocesan foundations.

**P4. Rent distribution.**
Populi marketplace; ATS/ABHE/TRACS member communications; seminary library LibGuides (already in the
plan); the existing Telegram channel layer.

**P5. Enter the awards.**
EdTech Breakthrough, EdTech Digest Cool Tool, EdTechX, plus faith-sector equivalents. Cheap,
submission-driven, disproportionately effective on institutional buyers. Apostles has a **stronger**
technical story than Langly for exactly these juries: confessional isolation, the HHEM faithfulness
gate, and no-ghostwriting-by-construction.

**P6. Do not chase B2C.**
Langly's consumer funnel is the disproven half of their model. The Apostles game plan already frames
B2C as the fast evidence loop feeding the slow B2B money loop; Langly is direct evidence that the
fast loop must stay a measurement instrument and never become the revenue plan.

**P7. Instrument the GM Euphemia pilot for an auditable outcome number.**
n, baseline, pre/post or control, and a written evaluation framework, from day one. The single thing
that beats every Langly-style claim in a registrar's office is a real number that survives scrutiny.
This is a differentiator, not overhead.

### The asset Langly cannot claim

Every college in this market is afraid of AI cheating. Apostles' Socratic guarantee is not a feature
description, it is an architectural property with an enforced choke point in `doc_chat` that strips
prose blocks from any staged commit. "Our AI is structurally incapable of writing the student's
paper, and here is the code path that enforces it" is a procurement-winning claim.

Langly's AI teaches. Apostles' AI refuses. **The refusal is the sellable thing.**

---

## Sources

- https://langly.ai/ , /en/about/ , /en/our-news/ , sitemap.xml
- https://langly.ai/en/our-news/transforming-english-language-education-in-the-republic-of-moldova/
- https://langly.ai/en/our-news/langly-inc-march-update-pitching-partnerships-and-microsoft-funding/
- https://www.linkedin.com/company/langly , https://www.linkedin.com/in/vitalii-petrosyan/
- https://tracxn.com/d/companies/langly/
- https://play.google.com/store/apps/details?id=com.langly.edmd
- https://www.appbrain.com/app/langly-learn-oxford-english/com.langly.edmd
- https://apps.apple.com/gb/app/langly-learn-oxford-english/id6444303992
- https://apps.apple.com/us/app/langly-learn-english/id6746950993 (different company: JOONGYU HAN)
- https://radiomoldova.md/p/43878/langly-platform-enhances-english-lessons-in-moldova-schools
- https://www.startupmoldova.digital/langly-startup-revolutionizing-english-language-learning-method
- https://www.startupmoldova.digital/langly-wins-the-edtech-breakthrough-award-an-interview-with-the-founder-vitalii-petrosyan
- https://developingtelecoms.com/telecom-business/operator-news/15727-beeline-uzbekistan-targets-digital-natives-with-oq-mobile-service.html
- https://elt.oup.com/feature/global/oxford-test-of-english/
