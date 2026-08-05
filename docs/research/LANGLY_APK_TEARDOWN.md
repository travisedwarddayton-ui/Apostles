# Langly APK teardown: how students and teachers are actually connected

Static analysis of `com.langly.edmd` 2.0.2 (versionCode 32), pulled 2026-08-05.
SHA-256 `4461ec3d0e41fcfc75b0a3b07dc03f9974be7d08bb01398e8509fde965a82ae9`.
Everything below is read out of the shipped binary, not from marketing material.

---

## Headline answer

**Langly has no tutor marketplace and no live tutoring of any kind.** It has a
**teacher-to-class roster with invite codes**. The connection is one-directional
administrative provisioning: a teacher (or institution) creates a class, generates an
invitation code, and the student redeems it. The student never searches, chooses, books
or pays a human.

The word "tutor" appears exactly three times in the entire application source: twice inside
a GPT-4o system prompt, once in subscription marketing copy. **The tutor is the model.**

---

## How the binary was opened

The app is a **Capacitor WebView shell**. `assets/capacitor.config.json` declares
`appId com.langly.edmd`; `assets/capacitor.plugins.json` is `[]`, meaning **zero native
plugins**. There is no `lib/` directory and no ABI splits in the bundle manifest, meaning
**zero native code**. The Android app is the web app.

The web app ships a **production source map with `sourcesContent`**
(`assets/public/assets/index-B0Ox7JFX.js.map`, 11.2 MB), so the original React sources were
recovered verbatim: 1,255 entries, 331 of them first-party, comments intact.

Stack: React + Redux Toolkit / RTK Query, built with Vite.

---

## The mechanism, endpoint by endpoint

Roles come from Keycloak. `src/utils/variables/profile.js` defines exactly one elevated role:

```js
export const TEACHER_ROLE = "teacher";
```

`src/Routers/Routers.jsx` gates the whole teacher tree on it:

```jsx
<RequireAuth roles={[TEACHER_ROLE]}>
  <TeacherLayout />
</RequireAuth>
```

### 1. Teacher creates a class

`src/app/services/classesV2.js`

| Action | Call |
|---|---|
| List classes | `GET /teacher/classes` |
| Class detail | `GET /teacher/classes/{id}` |
| Create class | `POST /teacher/classes` |
| Rename | `PATCH /teacher/classes/{id}` `{class_name}` |
| Delete one / many | `DELETE /teacher/classes/{id}` / `POST /teacher/classes/delete` |
| Institutions | `GET /user/institutes` |

A class may hang off an institute or not. `ClassesSection.jsx` renders the difference
directly: `institutes={cls.institute?.name ? ` + "`🎓 ${cls.institute?.name}`" + ` : "📚 Personal"}`.
That single line is the B2C/B2B2G seam inside the product.

### 2. Teacher generates an invitation

`src/pages/TeacherPanel.jsx` (1,030 lines, the largest page in the app):

```js
const payload = {};
if (personalConfirm) payload.will_license_inherit = personalSlots ? true : false;
if (selectedInst?.id != null) payload.institute_id = selectedInst.id;
const resp = await studentInvitation(payload).unwrap();
url = `${CLIENT_URL}/sign-up/${resp?.code}`;
```

`POST /teacher/invitations` returns a `code`, which becomes a signup URL
`/{CLIENT_URL}/sign-up/{code}`. It is copied to the clipboard, or emailed with the code
bound to a single address:

```js
const payload = {
  limit_by_email: emailByLink,
  will_license_inherit: personalSlots ? true : false,
};
```

`will_license_inherit` is the seat mechanic: the invited student inherits a subscription
licence from the teacher's pool rather than paying. That is how a ministry deployment gives
5,000 pupils free access.

On success the response carries `data.attached`, and the student appears in the teacher's
roster.

### 3. Teacher populates and monitors the class

| Action | Call |
|---|---|
| Add students to class | `POST /teacher/classes/{classId}/students` `{students_id:[...]}` |
| List students | `GET /teacher/students` (params incl. `withoutClass`, `institute`, `withoutInstitute`) |
| Per-student progress | `GET /teacher/students/{studentId}/statistic` |
| Remove from class | `DELETE /teacher/classes/{classId}/students/{studentId}` |
| Bulk remove | `POST /teacher/classes/{classId}/students/delete`, `POST /teacher/students/delete` |

Supporting UI: `components/Administration/{ClassesSection,StudentsSection,StudentStatistics,
StatisticLine,ProfileAdmin,LineCardAdmin,ModalAdmin}.jsx`.

### 4. Legacy v1 path (still shipped)

`src/app/services/classes.jsx` retains a Django-style API in which the teacher creates the
student's credentials outright:

```js
registerStudent: builder.mutation({
  query: payload => ({
    url: "/api/accounts/teacher-management-of-students/",
    method: "POST",
    body: { ...payload.studentCred },
    headers: { authorization: `Bearer ${payload.teacherToken}` },
  }),
}),
```

Both API generations ship in the same binary.

---

## What is provably absent

| Capability | Evidence of absence |
|---|---|
| Tutor discovery / search | No such route. Full page set is Adventure, AlertPage, AuthCallback, ChatAi, CheckOPTCode, Dialogues, FinalTest, FinalTestCertificate, Forgot, GamePage, Login, NoMatchPath, Profile, QuizResults, RecoveryPassword, Registration, Review, RouterErrorFallback, Scene, SelectLanguage, SendToWebPlatform, SignUp, Subscriptions, TeacherPanel, Test, TestResults, VerifyEmail, WorkbookV2. |
| Matching algorithm | No code. Assignment is manual, by class id. |
| Booking / scheduling / availability | Zero hits for `booking`, `appointment`, `availability`, `calendar`, `timeSlot`. |
| Payment to a human | Card assets exist for **subscriptions only**; no payout or per-lesson billing path. |
| Live video | **No `CAMERA` permission in the manifest.** Manifest declares only `INTERNET`, `RECORD_AUDIO`, `MODIFY_AUDIO_SETTINGS`, `DUMP`, `AD_ID`. Video is structurally impossible. |
| Live audio call | No WebRTC/Agora/Twilio/Zoom/LiveKit/Daily/Vonage/OpenTok. `getUserMedia` hits belong to the Azure Speech SDK's mic capture; `react-player` adapter chunks (YouTube, Vimeo, Twitch, …) are lazy-loaded library code, not live sessions. |
| Student to teacher messaging | Socket.io exists (`src/app/reducers/socket/socket.js`, path `/{version}/ws`) but handles only `auth`, `auth_ok`, `auth_error` and re-auth events. It is a token-refresh channel, not a message bus. |

---

## The actual "tutor": GPT-4o

`src/app/services/chatAi.js`:

```js
url: "/proxy/chatai/completions",
body: {
  model: "gpt-4o",
  messages: [{ role: "system", content:
    `Your name is Langly. ... You are a personal English tutor. You are speaking to an
     A1 level student. Correct incoming messages and answer English grammar questions
     concisely and you answer always in English. Limit your responses to 100 tokens ...` }],
  temperature: 0.7,
}
```

Notes worth keeping:
- The system prompt **hardcodes "A1 level student"**. There is no level variable. Every learner
  is addressed as A1 regardless of actual progress, which contradicts the "adapts to your unique
  learning style" marketing claim.
- Responses are capped at **100 tokens**.
- The response is post-processed to strip emoji, `*`, and to replace `/` with `, `.
- Calls are proxied through their own backend, so the OpenAI key is not exposed. Good.

Pronunciation and fluency scoring is **Azure Cognitive Services Speech**, region `westeurope`,
driven from `src/utils/MicrophoneManager.jsx` and `MicrophoneLevelAnalyzer.js`.

---

## Infrastructure surface

From `assets/public/config.js` (the production runtime config, shipped in cleartext):

| Key | Value |
|---|---|
| Accounts API | `https://api-accounts.langly.ai/v2` |
| Content API | `https://api-content.langly.ai` |
| Auth | Keycloak `https://auth.langly.ai`, realm `langly-app`, client `mobile-android`, scope `openid email profile offline_access` |
| Error tracking | Sentry, self-hosted at `sentry.yucatech.software` (Yucatech appears to be the outsourced dev shop), traces sample rate **1.0** |
| Analytics | GA4 `G-JSVNK4VCWR`, plus Firebase |
| Speech | Azure Cognitive Services, region `westeurope` |
| Free content gate | `VITE_FREE_CHAPTER_IDS: "15,137"` (two free chapters) |
| Telco integration | `VITE_OQUZ_CLIENTPUBKEY` present in `config.sample.js` (the OQ / Beeline Uzbekistan tie-in) |

`VITE_URL_FRONTEND` is left as `http://localhost:5173` in the production Android build.

---

## Hygiene findings (do not act on these)

1. **A live Azure Speech subscription key ships in cleartext** in
   `assets/public/config.js` as `VITE_SPEECH_KEY` (32 hex chars, region `westeurope`).
   Anyone who unzips the APK can bill against it. Value deliberately not reproduced here;
   it is trivially re-derivable from the artifact if ever needed for a responsible-disclosure
   note.
2. **The full production source map ships to every user**, including `sourcesContent`. The
   entire first-party codebase, comments and commented-out code included, is public.
3. Sentry `tracesSampleRate: 1.0` in production means every transaction is traced.
4. Debug leftovers throughout: `console.log` of socket traffic, Russian-language debug strings
   (`"✅ Авторизация успешна"`), and a broken endpoint in `classesV2.js`
   (`registerStudentByInvitationV2` interpolates a bare `id` that is never defined in scope,
   so that mutation would throw a `ReferenceError` if called).

---

## Why this matters for Apostles

The teacher panel is not a side feature. It is the **institutional product**, and it is the
only part of Langly that matches the B2B2G positioning found in
[LANGLY_TEARDOWN.md](LANGLY_TEARDOWN.md). Institutes, classes, rosters, invite codes and
licence inheritance are precisely the machinery a ministry deployment needs, and it is already
built and shipping while the public website still sells a $5/mo consumer game.

Two direct reads for us:

- **Their institutional surface is thin.** A roster plus per-student progress statistics is the
  entire teacher offering. There is no assignment flow, no gradebook export, no LMS integration,
  no registrar-facing artifact. Apostles' LMS-native ingestion is a materially deeper
  institutional integration than the market leader in this comparison has bothered to build.
- **Licence inheritance is the mechanic worth copying.** `will_license_inherit` lets an
  institution seat students without any student-side payment. That is the shape a campus or
  denominational deployment needs, and it is a small, well-defined thing to build.
