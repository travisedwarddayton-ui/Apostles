# Module: frontend

## Purpose
React Native (Expo) mobile + web application. The student-facing UI for Dio.

## Key Screens (MVP)
1. **Login/Register** — email + password, or institutional SSO
2. **Dashboard** — today's schedule, upcoming assignments, active nudges
3. **Schedule View** — weekly calendar with classes, study blocks, events
4. **Assignments** — list view with due dates, grades, submission status
5. **Study Plan** — AI-generated study recommendations for the week
6. **Settings** — notification preferences, linked LMS accounts, profile

## Design Principles
- Mobile-first (most students use phones)
- Fast — data should feel instant (optimistic updates, local cache)
- Minimal — don't overwhelm with features. One clear action per screen.
- Accessible — WCAG 2.1 AA compliance

## Tech Stack
- React Native with Expo (managed workflow)
- TypeScript (strict mode)
- React Navigation for routing
- TanStack Query for data fetching + caching
- AsyncStorage for local persistence
- Expo Notifications for push

## API Integration
All data comes from `api-gateway`. See contracts for response shapes.
- Base URL configured via environment variable
- JWT token stored securely (Expo SecureStore)
- Offline support: cache last-fetched data, show stale indicator

## Testing
- Component tests with React Native Testing Library
- E2E tests with Detox (iOS + Android)
- Snapshot tests for screen layouts

## Current Status
Not started — scaffolding only.
