---
doc_id: SOP-006
title: Correlated Incident Prioritisation
category: general
---

# SOP-006 — Correlated Incident Prioritisation

## Scope
How to prioritise when several events share a `correlation_id` (a single root
incident producing a chain of signals).

## Principle
A correlated chain has higher downstream impact than isolated events. The
canonical chain is:
1. A **critical machine alert** (e.g. OVERTEMP) — the root cause.
2. A **quality flag** on the same machine — a downstream symptom.
3. An **urgent maintenance request** — the corrective action.
4. A **spare-part consumption** — the resource the fix needs.

## Required action
1. Treat the chain as one incident. Fix the upstream machine fault (step 1)
   first; the quality flag (step 2) usually clears once the machine is repaired.
2. Prioritise the urgent maintenance request above standalone requests of equal
   urgency because of the larger blast radius.
3. Ensure the consumed spare part is replenished so the fix is not blocked.

## De-prioritisation (noise)
Info-level alerts and routine restocks that are **not** part of an active
incident chain should rank below any open critical or high-urgency item.
