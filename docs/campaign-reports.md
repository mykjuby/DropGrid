# Campaign reports

Open a campaign and use **Отчёт по кампании → Создать отчёт**. Reports are available
to both authenticated operators. Creation is explicit; opening the page does not
contact VK or create a report.

Each saved report freezes the campaign name and its confirmed published posts.
Only the real published wall IDs are queried; suggestion receipts, pending,
failed and skipped targets are not treated as published posts. Duplicate wall/ID
pairs count once. Posts published after creation appear in a new report, not an
existing snapshot.

Before creating a report, set **Учитывать от** (minimum, inclusive) and
**Верхняя группа от** (split, inclusive). The split must exceed the minimum.
Defaults remain 0 and 300; bounds are saved with each report.

For minimum 60 and split 250, the lists are:

- **250 просмотров и больше**: `views.count >= 250`;
- **От 60 до 249 просмотров**: `60 <= views.count < 250`;
- **Нет данных о просмотрах**: deleted/unavailable posts, missing counters or IDs,
  unavailable credentials, VK errors and collection timeout. Missing data is never zero.

Known counts below the minimum are excluded from both lists, the included-post
count, the view total and every CSV export. Their number is shown separately.
Unknown counters remain in the unavailable list; they are never excluded as zero.

Download either list or the whole report as UTF-8 BOM, semicolon-separated CSV
suitable for Excel. Columns include campaign, bucket, community, canonical post
link, publication time, views, measurement time and known audio warnings. Dates
are ISO 8601 UTC in the export and browser-local in the UI. CSV text cells are
protected against formula interpretation. Publication audio warnings are retained;
a report does not independently re-verify the track.

View totals are the sum of available per-post counters, **not unique reach**.
Measurement timestamps matter: the counters can grow after report creation.
Previously saved reports remain unchanged. The history shows the latest 20 reports.

## Collection and failure behavior

The API persists a collecting report before starting bounded background work.
Read-only `wall.getById` requests are grouped by the original account in batches
of at most 100. Only `DBTokenProvider` is used. No new scopes, account switching,
VK writes, sender activity, raw responses, access keys or cookies are involved.
The report exports no account IDs or credentials.

Collection is bounded to 60 seconds. A timeout preserves successfully measured
rows and marks unmeasured rows unavailable. If an API restart interrupts collection,
reads mark the collecting report failed after two minutes, allowing a new report.
Concurrent create requests with the same bounds join the active report rather
than spawning duplicates. Different bounds during collection return a conflict.
There is no automatic new report or periodic refresh of a completed snapshot.

Endpoints:

- `POST /api/v1/campaigns/{id}/reports` with optional JSON
  `{ "min_views": 60, "threshold": 250 }` → 202 with saved report; collection runs in background;
- `GET /api/v1/campaigns/{id}/reports` → latest 20 report summaries;
- `GET /api/v1/campaigns/{id}/reports/{report_id}` → saved entries and counts;
- `GET /api/v1/campaigns/{id}/reports/{report_id}/export.csv?bucket=gte300|lt300|unavailable|all`.

Report creation/export does not change submissions, publication decisions,
photo choices, ranking, sender state or write allowlists.

The legacy API bucket identifiers `gte300` and `lt300` remain for compatibility;
they refer to the saved upper and middle ranges, respectively, even with custom
thresholds. Public `excluded` entries retain measured data for audit, but are never
exported. `published_count` is the snapshot size; subtract `excluded_count` for the
included-post count. Old snapshots retain bounds 0/300.
