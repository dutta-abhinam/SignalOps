---
doc_id: SOP-001
title: Machine Temperature Alert Escalation
category: machine_alert
---

# SOP-001 — Machine Temperature Alert Escalation

## Scope
Applies to all CNC, press, and welding machines reporting `temperature_c` above
threshold.

## Severity & SLA
- **Critical** (reading > 1.25× threshold, or any overtemp on a press line):
  dispatch within **30 minutes**. This is an SLA breach if unresolved past 30m.
- **Warning** (reading above threshold but < 1.25×): respond within **120 minutes**.
- **Info**: log only; do not dispatch a technician (noise — de-prioritise).

## Required action
1. A critical `OVERTEMP` alert on a machine requires a technician with the
   **mechanical** or **hydraulic** skill (coolant/seal failures are the usual
   root cause).
2. If a temperature alert is followed by a quality flag on the same machine
   within the same incident, treat as a correlated incident and prioritise the
   maintenance request above standalone alerts.
3. Verify coolant flow and hydraulic seal integrity before restarting.

## Escalation
If no skilled technician is available within the SLA window, escalate to the
shift supervisor and consider halting the line.
