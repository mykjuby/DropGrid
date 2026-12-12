# Discovery suggestion access and delegated inspection

Discovery uses read-only `groups.getById` with `can_suggest` and `is_member` for
its selected DB-backed account. Only explicit `can_suggest=1` passes the suggestion
access filter. A missing flag is unknown, not permission; `can_post` is not used as
a substitute. Permission is account-specific and can change. No join or probe post
is performed. This does not guarantee moderator acceptance or future API success.

Strong business names (official dealers, service centers and dismantlers) are
filtered before consuming the candidate budget. Remaining budget is divided among
remaining topic/region clusters so the first query cannot consume every slot.
Ranking weights and campaign sender behavior are unchanged.

`Candidate.reason.suggestion_access` stores only the state, flags, account UUID
and timestamp. Candidate cards show the access result. Legacy candidates without
a check cannot be added to the grid until access is verified.

An operator may delegate inspection to Codex. The local `record_inspection`
service records `reason.inspection` with source `codex`, decision, note and time.
It preserves human decisions, immutable originating-run snapshots and all grid
memberships. It neither creates human training labels nor inserts communities
into grids. Rejected assistant inspections remain suppressed on rediscovery.
The inbox has separate approved/rejected/uncertain inspection filters.

Inspect description, recent public posts, available preview photos, activity,
query/category/region fit and the selected account's access. A shop with an open
suggestion button is still a poor fit for a photo-and-track campaign. Record
uncertainty when suitability cannot be established; do not convert it to approval.
