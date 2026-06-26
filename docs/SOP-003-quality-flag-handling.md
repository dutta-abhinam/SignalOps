---
doc_id: SOP-003
title: Quality Inspection Flag Handling
category: quality_flag
---

# SOP-003 — Quality Inspection Flag Handling

## Scope
Applies to automated and manual quality inspection flags carrying a
`defect_rate` and `defect_type`.

## Prioritisation by defect rate
- **defect_rate ≥ 0.20** — critical. Quarantine the batch and halt the source
  machine pending investigation. SLA: act within **90 minutes**.
- **0.10 ≤ defect_rate < 0.20** — high. Investigate the tool/setup on the source
  machine.
- **0.05 ≤ defect_rate < 0.10** — medium. Monitor the next two batches.
- **defect_rate < 0.05** — low; routine variation, de-prioritise.

## Required action
1. A quality flag that shares an incident (`correlation_id`) with a machine
   temperature or vibration alert is a downstream symptom — fix the upstream
   machine fault first (see SOP-001 / SOP-002).
2. Record the `batch_id` and inspector for traceability.
3. For `weld_porosity`, route to a technician with the **welding** skill.
