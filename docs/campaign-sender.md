# Campaign Sender v1

Prepare the Campaign and its media plan, select an active Account with an imported
DB token, then inspect `POST /api/v1/campaigns/{id}/preflight` and call `/start` with
`{"account_id":"UUID","max_submissions":1}` for a pilot. Omit `max_submissions`
(or use null) for the whole prepared Campaign. The first N eligible communities
are selected in domain/Submission UUID order; the rest become skipped with
`pilot_scope_excluded`. Unavailable communities and gender mismatches are skipped.
Accounts send strictly one at a time per Campaign: a later account's upload starts only
when no earlier account (by `send_order`) has queued/claimed/uploaded work left. Each account
sends its own gender's categories first, then unisex ones. Receipt read-back and unknown
outcomes never hold the next account back; failed rows count as finished.
Before each new suggestion the sender lists the account's own suggestions in that
community (`wall.get filter=suggests`) and deletes (`wall.delete`) old unpublished
suggestions from that account. The age threshold is `VK_STALE_SUGGESTION_DAYS`
(default 5). Suggestions tracked by running or monitoring campaigns are protected.
A tracked Submission for a deleted post becomes
`not_found` with `suggestion_withdrawn` and leaves publication monitoring. Cleanup is
best effort: lookup/delete failures are logged and never block the new suggestion.
Published posts are never touched: VK does not list them as suggestions.
The official schema documents `wall.delete` only generically (user token; errors
`wall_access_post`, `group_need_2fa`, `not_found`), so author deletion of an own pending
suggestion in a foreign community must be confirmed live. Check one community without
the sender: `diagnostics suggest-cleanup --account-id UUID --community-id ID --dry-run`
only lists stale own suggestions; without `--dry-run` it requires `VK_WRITE_ENABLED=true`
and the community in `VK_TEST_ALLOWED_COMMUNITY_IDS`, deletes the matching suggestions and
reports deleted IDs and per-post VK error codes. `--max-age-days` overrides the age.
Every intended row must have a valid, enabled local JPEG whose hash and dimensions
agree with MediaAsset; rows without an assigned photo are skipped (`media_missing`). Preflight never contacts VK. Start
only queues work; it does not enable writes or start a process.

## Upload retries

Upload-server HTTP/transport failures and replies with empty photos, invalid JSON
or invalid upload fields do not immediately discard a community. Before any
`wall.post` call, these failures remain pending with at most three total upload
attempts: retry after 15 minutes, then 30 minutes. Each attempt obtains a fresh
`photos.getWallUploadServer` URL. Other due communities can proceed during that
wait. Activity shows the next attempt time instead of a failed operation.
Explicit authorization, CAPTCHA and permission errors are not covered by this
upload-response retry rule. An untrusted upload URL is never retried as a
temporary server response. Once `wall.post` has started, existing receipt/unknown
outcome handling applies; an upload retry must never replay a wall post.

## Choosing at preparation: photos only or suggest posts

Preparation asks what to do: **Только подобрать фото** (`auto_send=false`, the
default; nothing is ever sent unless an operator starts the Campaign explicitly)
or **Подобрать фото и предложить посты** (`auto_send=true`). Suggesting posts
requires `ceil(grid communities / ACCOUNT_CAMPAIGN_SEND_QUOTA)` usable accounts in
the pool, e.g. 6 for 521 communities at 100 each; otherwise preparation is refused
with `accounts_needed`. Retries keep the choice; dry runs cannot suggest posts.

The sender process starts such a Campaign itself once it is `ready` with
`preparation_state=ready` (after preparation in AUTO photo mode, after every photo
is confirmed in review mode), using the same start path and preflight as the
button. A Campaign whose preflight is not ready yet (accounts, gender, categories,
girl photos) waits and is rechecked every ten minutes; the page shows what is
missing. A community without a photo is skipped with `media_missing` instead of
blocking the whole Campaign.

The dedicated process is `python -m dropgrid.worker.sender`. With Docker:

```bash
docker compose --profile sender up -d sender
```

It shares the API's media volume and encrypted DB credentials. It exclusively
uses DBTokenProvider; no fallback to a diagnostic/environment token. The usual
worker remains the independent Publication Monitor. Both workers refresh
Campaign lifecycle; sender upload latency does not block publication reads.
All writes require `VK_WRITE_ENABLED=true` (default false). A nonempty
`VK_TEST_ALLOWED_COMMUNITY_IDS` additionally restricts sender targets, allowing a
controlled test with exactly `242100737`. With an empty allowlist, explicitly
starting a Campaign and enabling writes permits its validated scope; the test
allowlist is not a production account rotation system.

A shared sender can serve several campaigns. Each campaign uses the rows queued
at its own start. Set `VK_SENDER_CONCURRENCY` to 2–4 to process multiple campaigns
at once when their next rows use different VK accounts. A sender launched for a
specific campaign can set `VK_SENDER_CAMPAIGN_ID` to that campaign's UUID. Its
autostart, sends and receipt processing stay in that campaign. This is the mode
to use for a one-campaign test allowlist. Rows outside a sender's test allowlist
stay queued and can be processed by a sender with the appropriate scope.

## Durable boundaries

`queued → claimed → photo_uploaded → wall_post_started → receipt_received →
verified`. `readback_pending` is a read-only recovery branch after receipt.
Stable `guid` is the Submission UUID, persisted at start and sent as a string per
[official wall.post schema](https://github.com/VKCOM/vk-api-schema/blob/master/wall/methods.json).
It is additional protection, not a guarantee of exactly-once remote delivery.

Each Submission uploads a fresh photo via WallPhotoUploader. VK can return a
user-owned upload and copy it to a different group-owned photo in the suggestion.
The exact receipt read-back supplies the canonical identity; uploaded identity
is retained separately and is not required to equal the canonical copy. Local
assets can be reused; remote photo attachments cannot. Caption is optional;
attachments are photo then the Campaign's already parsed audio.

PostgreSQL `FOR UPDATE SKIP LOCKED` claims have 15-minute fenced leases. A dedicated
AUTOCOMMIT connection holds session advisory locks for the campaign and VK account
for the entire attempt. Other campaigns with different accounts can make progress
at the same time. Stop old sender processes before deploying the new locking scheme.
No DB transaction remains open across HTTP. Persisted per-Account
`vk_next_send_at` adds conservative pacing (`VK_SEND_INTERVAL_SECONDS=60`).
Cancelled campaigns cannot cross a new wall-post boundary. A boundary already
committed before cancellation represents an in-flight operation and cannot be
undone; remote photos/posts are never deleted by cancellation.

Pre-wall transient transport/rate failures retry on later cycles at most three
upload attempts, each with a fresh photo; abandoned photos may remain. Invalid
media, authorization/permission failures and definite API rejections are terminal.
`wall.post` has exactly one application attempt, with the existing client's
single-attempt write semantics. Persist `wall_post_started` BEFORE HTTP. Transport,
protocol errors or a crash before receipt commit leave `wall_post_outcome_unknown`.
They remain unresolved/sending, keep the Campaign running and NEVER automatically
write again. Even a crash immediately before the HTTP call is conservatively
quarantined. Manual read-only investigation is required; no automatic reset or
retry-write endpoint is provided.

Receipt is committed BEFORE exact `wall.getById`. Recovery uses the receipt,
group/account, exactly one canonical group-owned photo and expected audio identity. Six bounded
read-back cycles use exponential backoff; existing VKClient may retry individual
reads. Exhaustion leaves `suggestion_readback_exhausted` for manual investigation;
it never marks the remote write absent or resends. Read-back works with writes
disabled and after Campaign cancellation. It calls the existing
`record_suggested_submission`, so asset/community usage is recorded once and the
existing Publication Monitor owns all subsequent publication detection.

`running`: any pending/sending row. `monitoring`: sends finished and suggestions
remain submitted. `completed`: no nonterminal rows and at least one
published/not_found result. An all-failed/skipped Campaign becomes `failed`.
`POST /campaigns/{id}/cancel` accepts ready/running/monitoring and preserves remote
writes and monitor recovery. The UI shows preflight, pilot scope, explicit
confirmation, safe error codes and status counts; running/monitoring refreshes
read-only every ten seconds.

A live smoke must use a separate one-community Campaign, exact test allowlist,
one invocation of this SAME sender and restore writes=false/allowlist empty. Never
start the 521-community grid as part of a test. Tokens, upstream payloads, upload
capability URLs and raw HTTP exceptions must not appear in logs or API output.

## Controlled local smoke, 2026-10-09

All 569 backend tests (including 46 sender tests), 53 frontend tests and quality
gates passed. DB-token read capabilities for Account VK user 615459987 and target
242100737 succeeded. Only a dedicated one-community Campaign was started:
`880e9cf2-1e91-4075-8158-954d513210b7`, Submission
`c766faf6-f854-4303-8919-ae0fe6ac3e7f`, prepared MediaAsset
`d5156b7e-ebac-4445-8eb7-900195049935`.

The live smoke remains **unverified**: three pre-wall upload attempts ended in
`send_preflight_failed`; the first was a transient multipart transport failure.
A local canonical-photo validation bug was corrected and regression-tested before
the final attempt: uploaded user-owned identity must not be equated to VK's
canonical group-owned copy. No wall-post boundary was crossed, no receipt exists,
and no usage was recorded. Final Submission/Campaign status is failed. Existing
Publication Monitor handoff could not be exercised without a suggestion.

Total attempted remote operations: `photos.getWallUploadServer` 3, multipart
upload 3, `photos.saveWallPhoto` 1, `wall.post` **0**. The same Submission/GUID was
used throughout; the proven pre-wall failure was explicitly repaired locally
through the normal start API after the code fix, without resetting its upload
attempt counter. No further live write was attempted after the three-attempt
limit. Writes=false and allowlist empty were restored after each isolated runtime
override; the API and environment stayed disabled throughout. The real
521-community/514-available grid was not started or sent. Investigate the live
pre-wall failure before enabling any production campaign.

## Subscribe when suggestion access requires membership

Before uploading a new Campaign suggestion, the sender reads `groups.getById`
with `can_suggest,is_member`. For an active public community only, when
`can_suggest=0` and `is_member=0`, it calls the official `groups.join` once using
that Submission's assigned DB-token account, then reads access again. Upload and
posting continue only when VK confirms membership and `can_suggest=1`.
Already accessible communities are not joined. Closed/inactive communities,
existing members without access, and unconfirmed access after joining stop before
upload. Missing permission fields never trigger a speculative subscription.
The subscription uses the sender's existing write switch, target allowlist and
account rate limiter. No login, account switching or scope changes are performed.
A join error or timeout is not retried automatically. Existing receipt recovery,
unknown wall-post outcomes and rejected historical submissions are untouched;
this is a pre-upload step, never a wall-post retry on error 214.

## Exhausted receipt verification in the UI

A receipt is not a verified suggestion: VK may return a different audio identity,
missing media or a deleted post. Strict author/media checks remain in force.
After six failed readbacks, `suggestion_readback_exhausted` retains the receipt
and durable sending phase for investigation; the sender never replays `wall.post`.
Activity and submission rows show a manual-review warning instead of an active
send spinner. Campaign stats expose `send_verification_required` separately from
active sending in the UI, while preserving the original status totals and DB rows.
If only manual-review sends remain, the campaign activity is a warning as well.
`wall_post_outcome_unknown` is similarly shown as manual review and must not resend.
Matching audio artist/title/duration alone does not establish interchangeable IDs.

## VK audio copies and receipt reconciliation

Live official wall responses can return a different audio `(owner_id, id)` while
`track_id`, `file_id` and `release_audio_id` remain identical. Exact owner/audio IDs
are accepted as before, but an audio copy now requires **all three** recording
identifiers to match a pinned Campaign fingerprint. The pin can only originate
from the exact requested audio ID in a fully verified suggestion receipt. It is
cleared on a draft track change and tied to the requested IDs. Missing recording
fields, absent audio, different recordings, deleted posts and wrong author/wall
remain unverified. Artist/title/duration and stream URLs are never match criteria.
Only fixed recording hashes and numeric identifiers are stored; URLs, access keys
and raw audio objects are excluded. Recording fields are response-observed and
optional: if VK omits them, changed IDs fail closed.

For old campaigns, `receipt_reconciliation.pin_audio_anchor` can pin from an
already verified exact-ID suggestion. `reconcile_receipt` reads an existing saved
receipt and uses the same content validation and normal receipt-recording service.
It never resets GUIDs, upload attempts or readback counters, never calls a VK write,
and does not touch unknown write outcomes without a receipt. A verified receipt
enters publication monitoring using VK's actual canonical photo/audio IDs. Deleted
or degraded receipts stay unresolved; they must not be blindly resent or classified
as published just because the old object disappeared. Recovery is idempotent and
skips active leases or concurrently changed receipts.

If VK returns a publication notification with the original suggestion ID embedded
in its photo, `reconcile_published_receipt` can recover the new published ID. It
requires that explicit mapping, a fresh `wall.getById` confirming wall/type/date/
photo and the pinned recording identity. Missing mappings or conflicting media
stay unresolved. It stores the real publication time without inventing a missing
historical submission time, records media usage once, and never sends another post.

Publication and recording fidelity are separate outcomes: the explicit old/new
receipt mapping plus confirmed photo/wall/date proves publication even if an
admin changed or removed its audio. As in the normal Publication Monitor, this
records `published`, but sets safe `published_audio_unverified`/`audio_match=false`
and shows a warning next to the real publication link. Pending suggestions still
require the full recording check; missing audio never confirms a pending receipt.
