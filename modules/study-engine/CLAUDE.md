# Module: study-engine

## Purpose
The AI brain of Dio. Analyzes a student's academic workload and generates personalized study recommendations and nudges. This is the core differentiator — "You have a math exam Friday, here are resources, study 1.5 hours/day."

## Responsibilities
- Workload scoring: calculate daily/weekly study load from assignments + exams
- Study plan generation: distribute study time across subjects based on difficulty, deadlines, grade trends
- Nudge generation: time-sensitive reminders with actionable recommendations
- Grade trend analysis: detect declining performance early
- Difficulty estimation: infer course difficulty from grade distributions and assignment frequency

## Algorithm (Rule-Based + ML Hybrid)
```
1. COLLECT: Pull upcoming assignments, exams, current grades from DB
2. SCORE: Weight each item by urgency (days until due), grade impact (% of final), current grade trend
3. PLAN: Distribute recommended study hours across available time blocks
4. NUDGE: Generate notifications at optimal times (not during class, not at 3am)
5. LEARN: Track which nudges led to on-time submissions → refine timing and content
```

### Workload Score Formula (v1 — rule-based)
```
item_score = (grade_weight * 0.4) + (urgency_factor * 0.4) + (difficulty_factor * 0.2)
urgency_factor = 1 / max(days_until_due, 1)
difficulty_factor = derived from historical grade distribution
daily_study_hours = sum(item_scores) * calibration_constant
```

### ML Enhancement (v2 — after beta data)
- Train on: student study patterns → assignment outcomes
- Model: gradient boosted trees (XGBoost/LightGBM) or simple neural net
- Features: time_to_deadline, course_difficulty, current_grade, past_study_hours, submission_history
- Target: optimal_study_hours_per_day

## Contract
See `contracts/study-engine.yaml` for the API.

### Endpoints
- `GET /students/{id}/study-plan` — current week's recommended study plan
- `GET /students/{id}/workload` — workload score and breakdown
- `GET /students/{id}/nudges` — pending nudges to deliver
- `POST /students/{id}/nudges/{id}/dismiss` — student dismissed a nudge

## Dependencies
- PostgreSQL (reads `assignments`, `exams`, `grades` from canvas-sync)
- `student-profile` (reads student info)
- `notifications` (sends nudges via push/email)

## Testing
- Unit test workload scoring with known inputs
- Test study plan generation for edge cases (exam tomorrow, 5 exams same week, no assignments)
- Test nudge timing logic (don't nudge during class hours)
- Regression tests: ensure score changes are intentional

## Current Status
Not started — scaffolding only.
