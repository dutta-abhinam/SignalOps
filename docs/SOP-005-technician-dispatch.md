---
doc_id: SOP-005
title: Technician Dispatch & Skill Matching
category: maintenance_request
---

# SOP-005 — Technician Dispatch & Skill Matching

## Scope
Governs how maintenance requests are matched to available technicians.

## Skill matching
Each maintenance request carries a `required_skill`. Dispatch a technician who
(a) is **clocked in** (available) and (b) holds the matching skill:
- `mechanical` — bearings, alignment, general mechanical faults
- `electrical` — motor faults, wiring, overcurrent
- `hydraulic` — seals, pressure circuits, coolant systems
- `calibration` — dimensional drift, press recalibration
- `welding` — weld defects, seam repairs

## Conflicting priorities
When two **urgent** requests need the same scarce skill and only one matching
technician is available, dispatch to the higher-impact job first (critical
machine alert or higher defect rate / downstream impact), and **escalate** the
second to bring in additional staff. Do not leave the second request unassigned
silently.

## Availability
A technician on `break` or `clock_out` is not dispatchable. If no matching
skilled technician is available, escalate to the shift supervisor (see SOP-001).
