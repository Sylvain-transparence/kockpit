# Cluster notes for the opensearch-health agent

Copy this file to the `notes_file` path of your environments file (for example
`~/.config/kockpit-ops/notes.md`) and describe what is normal on YOUR clusters. The
opensearch-health agent reads it before writing its report, and applies these rules on top of
its generic checks. Keep it short and factual: one section per rule.

## Disk watermarks

Our watermarks are absolute free space: 25 GB low, 22 GB high, 10 GB flood.

## Streams paused on weekends (not an alert)

The `batch-import` streams only run on weekdays, 08:00–20:00 Europe/Paris. On Saturday, Sunday
and outside those hours, these write aliases get no writes. Report them as "idle by schedule",
don't raise an alert and don't lower the verdict:

- `batch-import-auditdata-<env>-ttl7d-write`
- `batch-import-diff-<env>-ttl7d-write`

Flag them only when they are still silent after 10:00 Paris time on a weekday.

## Streams moved elsewhere (not an alert)

`legacy-app-auditdata-prod-ttl1d` has been empty on prod since 2026-01-15 by design: its data
goes to another domain now.
