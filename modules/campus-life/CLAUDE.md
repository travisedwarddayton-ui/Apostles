# Module: campus-life

## Purpose
Aggregates non-academic campus data — dining menus, campus events, building hours, and facility information. Phase 2 module (not in MVP).

## Responsibilities
- Dining hall menus and hours (scraping or API, varies by institution)
- Campus event calendar aggregation
- Building/facility operating hours (library, gym, labs)
- Campus map data for routing (Phase 3)

## Data Sources
These vary wildly by institution. Design for pluggable adapters:
- Dining: Sodexo API, Aramark API, or web scraping
- Events: institutional calendar feeds (iCal/RSS), custom APIs
- Building hours: facilities management systems, or manual entry
- Maps: GIS/facilities data, Google Maps API

## Contract
See `contracts/campus-life.yaml` for the API.

### Endpoints
- `GET /institutions/{id}/dining` — today's dining options
- `GET /institutions/{id}/events` — upcoming campus events
- `GET /institutions/{id}/buildings` — building hours and status

## Dependencies
- PostgreSQL
- `student-profile` (reads institution info)

## Priority
**Phase 2** — do not build until MVP (student-profile + canvas-sync + study-engine) is validated.

## Current Status
Not started — Phase 2 module. Scaffolding only.
