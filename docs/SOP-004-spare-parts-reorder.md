---
doc_id: SOP-004
title: Spare Part Stock & Reorder Policy
category: spare_part_update
---

# SOP-004 — Spare Part Stock & Reorder Policy

## Scope
Applies to spare-part stock changes (`spare_part_update`) across warehouses
WH-A, WH-B, WH-C.

## Reorder triggers
- **quantity_on_hand == 0** — critical stockout. Any machine needing this part is
  blocked; expedite an emergency order and flag affected maintenance requests.
- **quantity_on_hand ≤ reorder_threshold** (default 5) — high. Reorder now;
  account for the part's `lead_time_days` (3–14 days).
- Above threshold — routine restock/consumption; de-prioritise.

## Required action
1. When a spare part crosses the reorder threshold, raise a reorder and note the
   `part_id`, `warehouse`, and current `quantity_on_hand`.
2. If the part is consumed as part of an active incident (`correlation_id`),
   prioritise replenishment so the linked maintenance request isn't blocked.
3. Bearings (P-100) and hydraulic seals (P-102) are critical-path parts — keep at
   least 2× the reorder threshold on hand for press lines.
