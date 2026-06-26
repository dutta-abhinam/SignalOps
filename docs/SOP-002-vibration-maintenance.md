---
doc_id: SOP-002
title: Vibration Anomaly & Bearing Maintenance
category: machine_alert
---

# SOP-002 — Vibration Anomaly & Bearing Maintenance

## Scope
Applies to machines reporting `vibration_mm_s` above the 7.0 mm/s threshold.

## Diagnosis
Elevated vibration most commonly indicates worn bearings, shaft misalignment, or
a failing drive belt. Recurring vibration spikes correlated with high-speed
passes point to bearing wear.

## Required action
1. Raise a maintenance request with the **mechanical** skill.
2. Check spare-part stock for the relevant bearing (part family P-100) before
   dispatch; if `quantity_on_hand` is at or below the reorder threshold, reorder
   in parallel — lead time is typically 3–7 days.
3. Re-align the shaft and replace the bearing; log the batch and machine.

## History note
If a vibration alert of the same `alert_code` has occurred before on a similar
machine, reuse the prior corrective action and confirm the bearing was the root
cause.
