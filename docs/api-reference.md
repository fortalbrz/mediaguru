# Verified API endpoint sheet

Verified against the official docs on 2026-12-09 by an independent research + skeptical re-check pass. Anything marked UNVERIFIED was **not** found in the official documentation: treat it as unknown and confirm with a live test. Re-verify before relying on it after a few months (APIs and LinkedIn version monikers change).

---

# X API v2 endpoint sheet (verified 2026-12-09 against docs.x.com)

Base: API `https://api.x.com`; authorize page `https://x.com`. Anything marked UNVERIFIED was not found in the official docs. Do not treat it as contract.

## 1. OAuth 2.0 Authorization Code with PKCE
Sources: https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/authorization-code and https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/user-access-token.md

**Authorize:** `GET https://x.com/i/oauth2/authorize`
- Query params: `response_type=code`, `client_id`, `redirect_uri`, `scope` (space-separated, URL-encoded), `state`, `code_challenge`, `code_challenge_method` (`S256` or `plain`; use S256).
- `state`: "up to 500 characters". The client must verify it on redirect.
- The auth code has "a time limit of 30 seconds once the App owner receives an approved auth_code". Exchange it immediately.

**Token exchange:** `POST https://api.x.com/2/oauth2/token`
- Headers: `Content-Type: application/x-www-form-urlencoded`. A confidential client adds `Authorization: Basic base64(client_id:client_secret)`.
- Form body: `code`, `grant_type=authorization_code`, `redirect_uri`, `code_verifier`.
- Public clients also send `client_id` in the body. The confidential-client example omits it.
- Response JSON field names are NOT documented. UNVERIFIED: `access_token`, `token_type`, `expires_in`, `scope`, `refresh_token`. Parse defensively.
- Lifetime: "By default ... the access token ... will only stay valid for two hours unless you've used the `offline.access` scope." The docs wording here is odd. Treat the access token as 2 h and rely on `expires_in` if present (UNVERIFIED).
- A refresh token is issued only if `offline.access` was requested.

**Refresh:** `POST https://api.x.com/2/oauth2/token`
- Same headers as the exchange. Form body: `grant_type=refresh_token`, `refresh_token`. Public clients also send `client_id`.
- Rotation and refresh-token expiry are UNVERIFIED (not documented). Always persist the refresh token returned in each response.

**Revoke:** `POST https://api.x.com/2/oauth2/revoke`
- Same headers. Form body: `token`. Public clients also send `client_id`.
- The `x.com/settings/connected_apps` revoke path was not on the fetched pages (UNVERIFIED).

**Scopes**
- Posting and deleting: `tweet.read tweet.write users.read`.
- Media upload: `media`. UNVERIFIED on the fetched pages: the claim that `media.write` is deprecated and still works.
- Refresh token: `offline.access`.
- Recommended set: `tweet.read tweet.write users.read media offline.access`.
- Full documented list: tweet.read, tweet.write, tweet.moderate.write, users.email, users.read, follows.read/write, offline.access, space.read, mute.read/write, like.read/write, list.read/write, block.read/write, bookmark.read/write, dm.read/write, media, broadcast.read/write.

**Redirect URI rules** (https://docs.x.com/fundamentals/developer-apps.md)
- Callbacks must be allowlisted in the Developer Console and match exactly, including protocol and trailing slash.
- Max 10 per app. Use `https://` in production.
- For local dev, register `http://127.0.0.1`, not `localhost`.
- Blocked schemes: javascript, data, file, ftp, mailto, telnet, vbscript, ldap, shell, sip and others.
- Port handling is NOT addressed. UNVERIFIED whether `http://127.0.0.1:8083/x/callback` is accepted, so test it live.
- Mismatch error: "Callback URL not approved for this client application" (code 415). HTTP-encode the URL when passing it as a query param.

## 2. GET /2/users/me
Source: https://docs.x.com/x-api/users/get-my-user.md
- Header: `Authorization: Bearer <user access token>`.
- Optional query params, comma-separated: `user.fields`, `expansions` (affiliation, most_recent_post_id, pinned_post_id), `post.fields`.
  - Useful `user.fields`: `username,name,profile_image_url,verified,protected,created_at,public_metrics`.
- Response 200: `{"data": {User}, "errors": [], "includes": {}}`. No field is required in the schema. `id`, `name` and `username` are returned by default in practice (UNVERIFIED in the spec).
- Scopes: `tweet.read` and `users.read`.
- Rate limit: 75 per 15 min per user (https://docs.x.com/x-api/fundamentals/rate-limits).

## 3. POST /2/tweets
Source: https://docs.x.com/x-api/posts/creation-of-a-post
- Headers: `Authorization: Bearer <token>`, `Content-Type: application/json`.
- Unknown body fields are rejected.
- Body fields:
  - `text`: required unless `media` is provided. Up to 280 characters unless the account has X Premium.
  - `reply`: `{in_reply_to_tweet_id` (required), `exclude_reply_user_ids?`, `auto_populate_reply_metadata?}`.
    - CORRECTION: the "accepted but dropped" note in the docs applies to `poll.reply_settings`, not `auto_populate_reply_metadata`.
  - `media`: `{media_ids` (required, 1 to 20, attached in order), `tagged_user_ids` (max 10), `preview_media_id`, `title`, `description`, `embeddable`, `call_to_actions}`.
  - `quote_tweet_id`: 1 to 19 digits. Docs: requires an Enterprise plan, not available on self-serve or pay-per-use.
  - `poll`: `{options` (2 to 4, 1 to 25 characters each), `duration_minutes` (5 to 10080)`}`. Do not send `poll.reply_settings`; it is dropped.
  - `reply_settings`: one of `following`, `mentionedUsers`, `subscribers`, `verified`.
  - `clip`: `{post_id, start_seconds, end_seconds}`. It cannot be combined with media, a poll, a card, a quote, or a DM deep link.
  - `edit_options`: `{previous_post_id}`.
  - `geo`: `{place_id}`.
  - Others: `card_uri`, `community_id`, `direct_message_deep_link`, `for_super_followers_only`, `made_with_ai`, `nullcast`, `paid_partnership`, `share_with_followers`.
- Media limits:
  - Up to 20 photos, or 1 GIF, or 1 video per post.
  - Video caps depend on the posting account, not the developer plan. Default: 20 minutes and 512 MB. Premium or verified: 6 hours and 16 GB.
  - A video over the limit returns 403.
  - A successful upload does not guarantee the media can be attached.
  - Get media IDs from Upload Media (images) or Initialize Media Upload (video).
- Response 201: `{"data": {"id", "text", "edit_history_post_ids?"}}`. `id` and `text` are required in the schema. `edit_history_post_ids` is optional.
- Scopes: `tweet.read tweet.write users.read`.
- Threads: post the first tweet, then post each next one with `reply.in_reply_to_tweet_id` set to the previous `data.id`. This is derived, with no dedicated thread doc.
- Poll plus media is UNVERIFIED. The doc states the exclusion only for `clip`.

## 4. DELETE /2/tweets/{id}
Source: https://docs.x.com/x-api/posts/delete-post.md
- Path `id` must match `^[0-9]{1,19}$`.
- Response 200: `{"data": {"deleted": true}}`. An optional `errors` array may be present.
- Scopes: `tweet.read tweet.write users.read`.
- Rate limit: 50 per 15 min per user.

## 5. Character counting
Source: https://docs.x.com/fundamentals/counting-characters.md
- Limit: 280 weighted units.
- Latin letters, punctuation and common symbols weigh 1. Emoji weigh 2 regardless of complexity, and a ZWJ adds nothing. CJK and other Unicode default to 2. Hashtags count normally.
- Any valid URL counts as 23.
- Manually typed @mentions count. Auto-populated leading reply mentions do not.
- Text is counted after NFC normalization, and the API requires UTF-8.
- Library: twitter-text (`parse_tweet` in Python). Docs example: `'Hello, world! 👋'` gives weighted length 16.
- Premium or subscription limits are not covered on this page. Sefault to 280. `x_tier = "pro"` uses 4000 and `"premium"` uses 25000. The creation-of-a-post page says only "up to 280 unless X Pro or Premium".
- The full weight range table is UNVERIFIED. It lives in the twitter-text config.

## 6. Errors and limits
Sources: https://docs.x.com/x-api/fundamentals/response-codes-and-errors.md and https://docs.x.com/x-api/fundamentals/rate-limits

| Code | Meaning |
|---|---|
| 200, 201, 204 | Success |
| 400 | Bad request |
| 401 | Unauthorized. Refresh the token once, then retry. |
| 402 | `credits-depleted`. The body includes `billing_url`. Do not retry. This appears only in the troubleshooting section. |
| 403 | `client-forbidden` (app not enrolled or lacks access), `missing-scopes` (the `missing_scopes` array lists them), or an over-limit video |
| 404, 409 | Documented in the main table |
| 429 | Rate limit, or `usage-capped` (the body includes `used` and `cap`) |
| 500, 502, 503, 504 | Retry with backoff |

- `rate-limit-exceeded` as a type name was not on the fetched errors page (UNVERIFIED). Use `limit_scope` and the 429 status instead.
- Duplicate posts:
  - The official docs have no duplicate-post error. `duplicate-rules` is for filtered-stream rules only.
  - Third-party sources (https://www.ayrshare.com/solutions/x-twitter-api-error-403-duplicate-post-how-to-fix-it/) say 403 with a "duplicate" detail. This is UNVERIFIED.
  - Detect a 403 whose detail text contains "duplicate" and map it to `DuplicateError`. Do not depend on code 187.
  - The dedup window is UNVERIFIED.
- Rate limits:
  - `POST /2/tweets`: 100 per 15 min per user, and 10,000 per 24 h per app.
  - `DELETE /2/tweets/:id`: 50 per 15 min per user.
  - `GET /2/users/me`: 75 per 15 min per user.
  - `POST /2/media/upload`: 500 per 15 min per user, and 50,000 per 24 h per app.
  - `oauth2/token`: not listed.
- Headers: `x-rate-limit-limit`, `x-rate-limit-remaining`, `x-rate-limit-reset`, `x-app-limit-24hour-limit|remaining|reset`, `x-user-limit-24hour-limit|remaining|reset`, `retry-after`.
  - The sheet said `x-rate-limit-reset` is epoch seconds. The docs show this only for the body `reset` field (UNVERIFIED for the header, but it is standard).
- The 429 body (RFC 7807) has `type`, `title`, `detail`, `status`, plus `limit_scope` (`app` or `user`), `limit_window` (`1s`, `15m`, `24h`), `limit`, `remaining`, `reset` (epoch seconds), `retry_after` (seconds, matches the header).
- Recovery order: `retry-after`, then `reset`, then exponential backoff.

## 7. Pricing (pay-per-use)
Source: https://docs.x.com/x-api/getting-started/pricing.md
- Post: Create is $0.015 per request.
- Post: Create with a URL is $0.200 per request. What counts as a URL is not stated. This is a cost gotcha for link posts.
- Post: Create (summoned) is $0.010. I did not re-fetch this line (carried over from the original sheet).
- User: Read is $0.010 per resource. `/users/me` has no explicit line, so its price is UNVERIFIED.
- Owned Reads are $0.001 per resource. They apply only when the `{id}` is the authenticated user and that user owns the app. `/users/me` is not explicitly listed.
- DELETE post has no explicit price. The closest line is Interaction: Delete at $0.010, so it is UNVERIFIED.
- Media upload has no price listed. The closest line is Media Metadata at $0.005, so it is UNVERIFIED. Confirm in the Developer Console.
- The 3M or 2M monthly post-read cap is not re-verified and is irrelevant to posting.

## 8. Gotchas
- Use `127.0.0.1`, not `localhost`. Register the callback verbatim.
- Confidential-client auth is a Basic header. Sending the secret in the body is undocumented and UNVERIFIED.
- Exchange the auth code within 30 seconds.
- Persist the refresh token from every refresh response.
- Count characters locally with weighted rules. Warn about URL cost ($0.200) in dry-run output.
- Gate `quote_tweet_id` with a clear error (Enterprise only per the docs).
- Do not send unknown fields to POST /2/tweets (rejected).
- The media upload endpoints (`/2/media/upload` and the init/append/finalize flow) are NOT covered here. Verify them in the separate media sheet.

## 9. X read endpoints (`mediaguru auto_response`; checked against the docs 2026-12-17: the prices and the reply rule below come from the sources named here, facts marked "inferred" or "carried over" are not quotes)
Sources: https://docs.x.com/x-api/getting-started/pricing.md, https://docs.x.com/x-api/fundamentals/rate-limits and the X changelog entry "Addressing LLM-generated spam" (2026-02-23). Code: `platforms/x_read.py` (parsers, field and parameter constants) and the read methods of `platforms/x.py`.
- Endpoints used (all `GET`, `Authorization: Bearer <user access token>`):
  - `/2/users/:id/mentions` (`since_id`, `pagination_token`, `max_results`): the posts that mention the account, newest first.
  - `/2/users/:id/tweets` with `exclude=retweets,replies`: the account's latest original posts.
  - `/2/tweets/search/recent` with `query=conversation_id:<id>`: one conversation, **last 7 days only**.
  - `/2/tweets?ids=a,b,...`: posts by id, at most 100 ids per request.
  - `/2/users/:id` with `user.fields=public_metrics`: a profile (followers).
- Scopes: the ones already requested (`tweet.read tweet.write users.read`) cover all of the above and the reply. No new scope.
- `max_results`: mentions and timeline 5-100; search recent 10-100. The code clamps into these ranges.
- Rate limits: mentions 300 per 15 min per user; timeline 900 per 15 min per user; search recent 300 per 15 min.
- Prices (pay-per-use, https://docs.x.com/x-api/getting-started/pricing.md):
  - Owned reads (mentions, timeline: the `{id}` is the authenticated user who owns the app): $0.001 per resource returned.
  - Any other post read (`/2/tweets?ids=`, search recent): $0.005 per resource.
  - User read: $0.010 per resource. Hence `expansions=author_id` is **never** sent (it bills each author object); the code asks for `tweet.fields=author_id` only and reads a profile only when `[auto_response] min_followers > 0`, then caches it 30 days.
  - Reads are deduplicated only inside one UTC day (24 h window, a "soft guarantee"), so a repeated read on another day is billed again.
  - An empty poll returns no resource and costs $0.000 (inferred from "per resource returned", not stated on the pricing page; this is the mentions source only: the timeline source reads `posts` posts every poll): that is why the mentions `since_id` cursor is persisted after every successful round.
  - Reply: a "summoned" reply (see below) costs $0.010 (carried over from the original pricing sheet, not re-fetched); any other post create is $0.015; a post that contains a URL is $0.200. The auto-response pipeline therefore never sends a link (it checks every draft with `x_links`, one rewrite, then skips the comment).
- Reply rule since 2026-02-23 (changelog "Addressing LLM-generated spam"): on self-serve tiers a programmatic reply is allowed only when the post being answered **summoned** the account, i.e. it @mentions the account or quotes one of its posts. A comment replying to our post carries our @mention, so it qualifies; a reply nested under someone else's comment may not. The candidate filter therefore keeps only posts whose `entities.mentions` contain our username, and a 403 on the reply is recorded for that comment, never fatal.
- Fields: requests send `tweet.fields=author_id,conversation_id,created_at,entities,lang,public_metrics,referenced_tweets` (never `expansions`). The parent of a reply is the `referenced_tweets` entry of type `replied_to`.
- UNVERIFIED (isolated behind `FIELDS_PARAM`, `_post` and `parse_page` in `platforms/x_read.py`; `tests/live/test_x_read_live.py` prints what the real API returns, run it on purpose and record the answer here):
  - Whether the query parameter is `tweet.fields` (used, the v2 name) or `post.fields` (the name some docs pages use).
  - Whether `public_metrics.reply_count` is the field name. The parser reads it defensively (`None` when absent); the timeline source treats `None` as 0.
  - Whether the `text` of a mention keeps the leading `@username`. The code does not depend on it: it removes `@handles` before judging a comment empty and strips them from the start of the model's reply.
  - The exact shape of an empty result. The code accepts a body without `data` and without `meta.newest_id` (an empty page), and the first poll of an account with no mention seeds the cursor with a synthetic snowflake id for one hour before now (`(unix_ms - 3600000 - 1288834974657) << 22`; the margin covers a local clock ahead of X's), because `since_id=1` is probably rejected (inferred: the docs describe `since_id` as a post id; confirm with the live test). `--since-id` therefore accepts only ids of at least 4194304 (`1 << 22`).

---

**X API v2 media upload: endpoint sheet (re-verified 2026-12-09)**

Base URL: `https://api.x.com`. Docs base: https://docs.x.com/x-api/ (each page below is the `.md` form).

**Auth and scope**
- Header `Authorization: Bearer <OAuth2 user access token>` (chunked guide: https://docs.x.com/x-api/media/quickstart/media-upload-chunked.md). Every media endpoint also accepts the `UserToken` scheme (OAuth 1.0a user context), and the specs list no scopes for it.
- OAuth2 scope for all media endpoints (upload, initialize, append, finalize, status, metadata) is `media` ("Upload and access media"). It replaces the deprecated alias `media.write`. Existing `media.write` tokens still work, and no sunset date is stated. Source: https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/authorization-code.md and each endpoint page.
- `POST /2/tweets` needs `tweet.read tweet.write users.read`. Source: https://docs.x.com/x-api/posts/create-post.md
- Scope string to request: `tweet.read tweet.write users.read media offline.access`.
  - `offline.access` gives a refresh token. Without it no refresh token is issued and the access token lasts 2 hours.
  - Tokens without `media` should be expected to fail on upload. The docs do not show the exact error, so that error is UNVERIFIED.
- The chunked guide page itself does not state scopes. Scopes come from the endpoint specs.
- OAuth2 URLs from the upload spec: authorize `https://api.x.com/2/oauth2/authorize`, token `https://api.x.com/2/oauth2/token`.

**v1.1 status**
- The v2 docs only use `api.x.com/2/media/*`. The introduction names no v1.1 endpoint (https://docs.x.com/x-api/media/introduction.md).
- The chunked guide says not to send `command=INIT`, `command=APPEND` or `command=FINALIZE` to `POST /2/media/upload`. It calls these "the previous protocol". `command=STATUS` is still used, only on the GET.
- The retirement date of the v1.1 `upload.twitter.com` endpoints is UNVERIFIED. No official page was found, and the third-party claims were not rechecked here.
- Build on v2 only.

**1. Simple upload (images, small GIF)**
- `POST https://api.x.com/2/media/upload`. Source: https://docs.x.com/x-api/media/upload-media.md
- Content-Type is `multipart/form-data` (raw bytes) or `application/json` (base64). `additionalProperties: false`.
- Fields:
  - `media`: required, raw bytes in multipart, base64 string in JSON.
  - `media_category`: required. Enum is `tweet_image`, `tweet_video`, `tweet_gif`, `dm_image`, `dm_video`, `dm_gif`, `subtitles`.
  - `additional_owners`: optional, a comma-separated string of user IDs.
  - There is no `media_type` field.
- The spec says to use `tweet_image` (JPG, PNG, GIF or WEBP, up to 5 MB) or `tweet_gif` for Posts. For video it directs you to the chunked flow. The introduction says simple upload is for images and small files only, and video must use chunked.
- 200 response, `data`:
  - `id` (string, required)
  - `media_key`
  - `expires_after_secs`
  - `size`
  - `image{w,h,image_type}`
  - `video{video_type}`
  - `processing_info{state,progress_percent,check_after_secs}`
- The response can also carry `errors[]`.
- Gotcha: `id` is a string. Never cast it to an int.

**2. Chunked upload**
- **INIT:** `POST /2/media/upload/initialize` with a JSON body. Source: https://docs.x.com/x-api/media/initialize-media-upload.md
  - `media_type` enum: `video/mp4`, `video/webm`, `video/mp2t`, `video/quicktime`, `text/srt`, `text/vtt`, `image/jpeg`, `image/gif`, `image/bmp`, `image/png`, `image/webp`, `image/pjpeg`, `image/tiff`, `model/gltf-binary`, `model/vnd.usdz+zip`.
  - `total_bytes`: integer, 0 to 17179869184 (16 GiB).
  - `media_category` enum: `amplify_video`, `tweet_gif`, `tweet_image`, `tweet_video`, `dm_gif`, `dm_image`, `dm_video`, `subtitles`.
  - `additional_owners`: array of strings, each matching `^[0-9]{1,19}$`.
  - `shared`: boolean.
  - `additionalProperties: false`. No field is marked required, but the documented flow sends `media_type`, `total_bytes` and `media_category`.
  - Response `data`: `id` (required), `media_key`, `expires_after_secs`. The guide's example shows 86400.
- **APPEND:** `POST /2/media/upload/{id}/append`. Source: https://docs.x.com/x-api/media/append-media-upload.md
  - `id` must match `^[0-9]{1,19}$`.
  - Content-Type is `multipart/form-data` or `application/json`.
  - Both fields are required and nothing else is allowed:
    - `media`: the segment, raw bytes in multipart, base64 in JSON.
    - `segment_index`: integer 0 to 9999, so at most 10,000 segments.
  - Max segment is 8 MB, or 1 MB for `subtitles`. With a JSON body keep segments at 4 MB or less (base64 adds about a third).
  - The guide's examples use 4 MB chunks.
  - Response: `data.expires_at` (epoch seconds).
  - The docs do not say whether segments may be sent in parallel. Send them sequentially (that is advice, not a documented rule).
- **FINALIZE:** `POST /2/media/upload/{id}/finalize` with no body and no query. Source: https://docs.x.com/x-api/media/finalize-media-upload.md
  - Response `data`: `id` (required), `media_key`, `size`, `expires_after_secs`, `image{}` (images only), `video{video_type}` (video only), `processing_info` (present for video).
  - `processing_info` has `state` (`pending`, `in_progress`, `failed` or `succeeded`), `progress_percent` and `check_after_secs`.
  - Video can be attached to a Post only once `state` is `succeeded`. A response without `processing_info` is ready to use.
- **STATUS:** `GET /2/media/upload?command=STATUS&media_id={id}`. Source: https://docs.x.com/x-api/media/get-media-upload-status.md
  - `media_id` is required and must match `^[0-9]{1,19}$`. `command` is optional (only `STATUS`).
  - The response has the same `data` shape as finalize.
  - Poll after `check_after_secs` until `succeeded`. `failed` means the media is unusable.
  - `processing_info` has no `error` field. Failure detail would be in top-level `errors[]`, but whether it is populated is UNVERIFIED.
  - Gotcha: the spec's own example `3_1895000000000000000` has an underscore and does not match the pattern. Pass the id exactly as returned.
  - No maximum polling time is documented. Add your own timeout.

**3. Alt text and metadata**
- `POST https://api.x.com/2/media/metadata` with a JSON body. Source: https://docs.x.com/x-api/media/create-media-metadata.md
- Body: `{"id":"<media_id>","metadata":{"alt_text":{"text":"..."}}}`.
  - `id` is a 1 to 19 digit string.
  - `alt_text.text` is required inside `alt_text`, max 1000 characters.
- Other `metadata` keys:
  - `allow_download_status{allow_download:bool}`
  - `audience_policy` (shape not given)
  - `content_expiration{timestamp_sec}`
  - `domain_restrictions{whitelist[]}`
  - `found_media_origin{provider,id}`
  - `geo_restrictions` (shape not given)
  - `management_info{managed}`
  - `preview_image{media_key}`
  - `sensitive_media_warning` (shape not given)
  - `shared_info{shared}`
  - `sticker_info{stickers[]}`
  - `upload_source{upload_source}`
- Response: `data.id` and `data.associated_metadata`.
- Call it after the upload and before posting.
- UNVERIFIED: whether it works on a video that is still processing. Also UNVERIFIED: the inner shape of `sensitive_media_warning`, `audience_policy` and `geo_restrictions`.

**4. Attach media to a Post**
- `POST https://api.x.com/2/tweets` with a JSON body, returning 201. Source: https://docs.x.com/x-api/posts/create-post.md
- Body: `{"text":"...","media":{"media_ids":["id1","id2"]}}`.
  - `media_ids` is required inside `media`: 1 to 20 numeric strings, in order.
  - Optional `media` fields: `tagged_user_ids` (up to 10), `preview_media_id`, `title`, `description`, `embeddable`, `call_to_actions`.
  - `text` is required unless media is provided. The limit is 280 characters unless the account has Premium.
- A Post can hold up to 20 photos, or 1 GIF, or 1 video. The docs list these as alternatives, so do not mix them.
- Response: `data.id` and `data.text` (both required), plus `data.edit_history_post_ids`.
- Post URL `https://x.com/i/status/{id}` is derived and not stated in the docs.
- 403 is returned when a video exceeds the posting user's allowed length, even after a successful upload. Duration and size are rechecked at Post creation.

**5. Limits** (sources: https://docs.x.com/x-api/media/introduction.md and https://docs.x.com/x-api/media/quickstart/best-practices.md)

| Type | Category | Limit |
|---|---|---|
| Image (JPG, PNG, GIF, WEBP) | `tweet_image` | 5 MB |
| GIF | `tweet_gif` | 15 MB chunked, 5 MB simple. MP4-as-GIF is limited to 15 s |
| Subtitles | `subtitles` | 1 MB, SRT only |
| Video, default account | `tweet_video` | 0.5 s to 20 min, 512 MB |
| Video, Premium or verified | `tweet_video` | 6 h, 16 GB |
| DM video (for reference) | `dm_video` | 140 s and 512 MB default, 10 min and 1 GB Premium |

- `amplify_video` is for Ads. The guide says to use `tweet_video` for regular Posts.
- Video requirements:
  - Dimensions 32x32 to 1280x1024.
  - At most 60 FPS.
  - Aspect ratio 1:3 to 3:1.
  - Pixel aspect ratio 1:1.
  - YUV 4:2:0 only.
  - AAC-LC audio, mono or stereo (HE-AAC is not supported).
  - No open GOP, progressive scan.
- Recommended video: H.264 High Profile, 30 or 60 FPS, 1280x720 / 720x1280 / 720x720, at least 5000 kbps video and 128 kbps audio.
- Recommended GIF: 1280x1080 or smaller, 350 frames or fewer, 300 million pixels (width x height x frames) or fewer, 15 MB or less.
- Limits depend on the posting user's account type, not the developer API plan.

**6. Rate limits** (source: https://docs.x.com/x-api/fundamentals/rate-limits.md)

| Endpoint | Per user, 15 min | Per app, 24 h |
|---|---|---|
| `POST /2/media/upload` | 500 | 50,000 |
| `GET /2/media/upload` | 1,000 | 100,000 |
| `POST /2/media/upload/initialize` | 1,875 | 180,000 |
| `POST /2/media/upload/:id/append` | 1,875 | 180,000 |
| `POST /2/media/upload/:id/finalize` | 1,875 | 180,000 |
| `POST /2/media/metadata` | 500 | 50,000 |
| `POST` and `DELETE /2/media/subtitles` | 100 | 10,000 |
| `POST /2/tweets` | 100 | 10,000 |

- Headers: `x-rate-limit-limit`, `x-rate-limit-remaining`, `x-rate-limit-reset` (epoch seconds), `x-app-limit-24hour-{limit,remaining,reset}`, `x-user-limit-24hour-{limit,remaining,reset}` and `retry-after` (sent on 429).

**7. Errors**
- Errors arrive in one of two forms:
  - `application/json` `Error` with `code` (int32) and `message`.
  - `application/problem+json` `Problem` with `type`, `title`, `detail` and `status`.
- Problem types seen in the specs: `invalid-request`, `not-authorized-for-resource`, `too-many-requests` and others.
- 403 on `POST /2/tweets` for video length (documented). A `dm_*` category used for a Post is not documented as failing, so that claim is UNVERIFIED. Always use the `tweet_*` categories.
- A per-status error mapping is not documented. Treat 401 and 403 as auth, 429 as rate limit and 5xx as retryable. This is inference.

---

# LinkedIn endpoint sheet: li-auth-post (re-verified 2026-12-09)

Sources, all under https://learn.microsoft.com/en-us/linkedin/ :
- [AUTH] shared/authentication/authorization-code-flow (updated 2026-05-15)
- [REFRESH] shared/authentication/programmatic-refresh-tokens
- [OIDC] consumer/integrations/self-serve/sign-in-with-linkedin-v2
- [POSTS] marketing/community-management/shares/posts-api (monikers 2026-01 to 2026-11)
- [SCHEMA] marketing/community-management/shares/post-api-schema
- [LITTLE] marketing/community-management/shares/little-text-format
- [VER] marketing/versioning
- [ERR] marketing/error-responses
- [RATE] shared/api-guide/concepts/rate-limits
- [SHARE] consumer/integrations/self-serve/share-on-linkedin (legacy `/v2/ugcPosts`, page dated 2023-12)

## 1. Authorize (browser redirect) [AUTH]
`GET https://www.linkedin.com/oauth/v2/authorization`

| Param | Required (docs) | Notes |
|---|---|---|
| `response_type` | yes | Always `code`. |
| `client_id` | yes | |
| `redirect_uri` | yes | Must match a registered Redirect URL. |
| `state` | NO in docs | The docs say to verify it and return 401 on mismatch. Send it anyway for CSRF protection. |
| `scope` | yes | URL-encoded, space-delimited. |

- Scopes for this SDK are `openid profile w_member_social`. `email` is optional.
  - The [AUTH] example uses legacy `liteprofile emailaddress w_member_social`.
  - [OIDC] defines `openid` (indicates OIDC use), `profile` (id, name, picture) and `email`.
  - [SHARE] defines `w_member_social` ("create a post on behalf of the member").
- Scopes depend on the app's Products.
  - `w_member_social` needs the "Share on LinkedIn" product [SHARE].
  - `openid`, `profile` and `email` need "Sign in with LinkedIn using OpenID Connect" [OIDC].
- Redirect URL rules [AUTH]:
  - The portal step says "Add the redirect URL via `HTTPS`". Docs examples are all https.
  - The URL must be absolute.
  - Query parameters are ignored.
  - `#` is not allowed.
  - Postman's `https://oauth.pstmn.io/v1/callback` is mentioned for testing.
  - Whether `http://127.0.0.1` is accepted is UNVERIFIED. Test it live. A fallback is an https tunnel.
- The code lifetime is 30 minutes [AUTH].
- Callback success is `?code=...&state=...`.
- Callback failure is `?error=user_cancelled_login|user_cancelled_authorize&error_description=<url-encoded>&state=...`.
- Authorize-step errors are HTTP 401 shown on LinkedIn's page: "Redirect_uri doesn't match", "Client_id doesn't match", "Invalid scope".
- If the scopes in the app change, users must re-authenticate [AUTH].
- Requesting a different scope than previously granted invalidates all previous access tokens [AUTH]. Multiple tokens may coexist if the same scope is requested.
- Existing consent skips the consent screen.
- `enable_extended_login=true` is for native or non-desktop social/passkey login. It is not needed here.

## 2. Token exchange [AUTH]
`POST https://www.linkedin.com/oauth/v2/accessToken`
- Header: `Content-Type: application/x-www-form-urlencoded`.
- Body fields, all required:
  - `grant_type=authorization_code`
  - `code`
  - `client_id`
  - `client_secret`
  - `redirect_uri`, which must be the same as in step 1.
- The secret goes in the body, never in a URL. Header-based client auth is not documented, so it is UNVERIFIED.
- Response JSON fields [AUTH]:
  - `access_token`: about 500 chars. Plan for at least 1000.
  - `expires_in`: seconds. "Currently all access tokens are issued with a 60-day lifespan". The sample shows 5184000.
  - `refresh_token` and `refresh_token_expires_in`: present only if the app has programmatic refresh.
  - `scope`.
- `id_token` (a JWT) is also returned when `openid` is requested [OIDC]: "you will receive the member's access token and ID token". [AUTH] does not list it. Handle it as optional. Its exact field name `id_token` is standard OIDC but not shown literally in the docs, so it is UNVERIFIED.
- Errors [AUTH]:

| HTTP | Error | Meaning |
|---|---|---|
| 401 | `invalid_request` "Unable to retrieve access token: authorization code not found" | Code invalid or not found. |
| 400 | `invalid_request` "A required parameter "X" is missing" | X is one of `redirect_uri`, `code`, `grant_type`, `client_id`, `client_secret`. |
| 400 | `invalid_redirect_uri` "appid/redirect uri/code verifier does not match authorization code. Or authorization code expired. Or external member binding exists" | Re-authenticate the member. |

## 3. Refresh [AUTH][REFRESH]
- Programmatic refresh is not generally available.
  - [AUTH] says "available for a limited set of partners".
  - [REFRESH] says "all approved Marketing Developer Platform (MDP) partners".
  - A self-serve app should assume there is no `refresh_token`. Tolerate its absence.
- Without it, users re-run the authorize flow.
  - It skips consent only if the member is logged in to linkedin.com and the current token is not expired.
  - Otherwise the normal flow runs.
  - Re-authorize before the 60-day expiry.
- If enabled:
  - `POST https://www.linkedin.com/oauth/v2/accessToken` with a form body of `grant_type=refresh_token`, `refresh_token`, `client_id`, `client_secret` (all required).
  - The response has a new `access_token`, `expires_in`, `refresh_token`, `refresh_token_expires_in` and `scope`.
  - The refresh TTL is 365 days from the original grant and does not extend on use. The new access token gets a fresh 60 days. If less than 60 days of refresh TTL remain, the access token is capped (day-360 example).
  - Error: 400 `invalid_request` "The provided authorization grant or refresh token is invalid, expired or revoked". On this error, fall back to the full flow.
  - LinkedIn may revoke tokens at any time.
- The sample JSONs in [REFRESH] show `expires_in` 86400 and `refresh_token_expires_in` 525600 and 439200. These contradict the stated 60 and 365 days. Trust the returned values.

## 4. Who am I: OIDC userinfo [OIDC]
`GET https://api.linkedin.com/v2/userinfo`
- Header: `Authorization: Bearer <access token>`. It needs the `openid` and `profile` scopes. [OIDC] defines `email` as required only for the email field.
- No `Linkedin-Version` or `X-Restli-Protocol-Version` is documented for this endpoint.
- Response fields:
  - `sub`
  - `name`
  - `given_name`
  - `family_name`
  - `picture`
  - `locale`
  - `email` (optional)
  - `email_verified` (optional)
  - `email` and `email_verified` may be absent.
- UNVERIFIED: that `urn:li:person:{sub}` is a valid author URN.
  - [SCHEMA] says to build `urn:li:person:{id}` from the id returned by the Retrieve Current Member's Profile API.
  - [SHARE] says to get the Person URN from the OIDC page.
  - No sentence says `sub` equals that id.
  - The discovery doc lists `subject_types_supported: ["pairwise"]`, which is a caution.
  - The sample `sub` is "782bbtaQ", which looks like a member-id format.
  - Verify live. The fallback is `GET /v2/me` (`id`), which needs a profile scope. The doc [AUTH] shows `/v2/me` only as a sample call.
- Discovery: `https://www.linkedin.com/oauth/.well-known/openid-configuration`.
  - Issuer is `https://www.linkedin.com`.
  - ID tokens are signed RS256.
  - JWKS is at `https://www.linkedin.com/oauth/openid/jwks`.
  - Token and authorization endpoints are as above.

## 5. Create post [POSTS][SCHEMA]
`POST https://api.linkedin.com/rest/posts`

Headers:
- `Authorization: Bearer {token}`
- `X-Restli-Protocol-Version: 2.0.0`
- `Linkedin-Version: YYYYMM`
- `Content-Type: application/json`

The [POSTS] text sample uses `"author": "urn:li:organization:5515715"`. Member authors use `urn:li:person:{id}` per [SCHEMA]. The sample body shape is:
```json
{"author":"urn:li:person:{id}","commentary":"Sample text Post","visibility":"PUBLIC",
 "distribution":{"feedDistribution":"MAIN_FEED","targetEntities":[],"thirdPartyDistributionChannels":[]},
 "lifecycleState":"PUBLISHED","isReshareDisabledByAuthor":false}
```
Schema [SCHEMA]:
- Required: `commentary`, `visibility`, `lifecycleState`, and create-only required `author` and `distribution`.
- Optional: `content`, `isReshareDisabledByAuthor` (default false), `container`, `reshareContext`.
- `visibility` enum: `CONNECTIONS`, `PUBLIC`, `LOGGED_IN`, `CONTAINER`.
- `feedDistribution` enum: `NONE`, `MAIN_FEED`.
- `lifecycleState`: only `PUBLISHED` is accepted at creation. Responses may show `DRAFT`, `PUBLISH_REQUESTED`, `PUBLISH_FAILED`.
- `targetEntities` and `thirdPartyDistributionChannels` are optional. [LITTLE]'s curl sample sends only `{"feedDistribution":"MAIN_FEED"}`.
- A reshare uses `reshareContext.parent`.

Response:
- 201. The Post ID is in the `x-restli-id` response header, for example `urn:li:share:6844...` or `urn:li:ugcPost:6844...`. [POSTS] writes it lowercase and [SHARE] writes `X-RestLi-Id`. Read it case-insensitively. The body is not documented, so assume it is empty.
- The view URL is `https://www.linkedin.com/feed/update/urn:li:ugcPost:<id>/`. [POSTS] gives it for ugcPost. For a share URN it is UNVERIFIED.

Scope:
- `w_member_social` for member authors [POSTS][SHARE].
- `w_organization_social` for organization authors (out of scope here).

Commentary length limit:
- UNVERIFIED. [POSTS] and [SCHEMA] state no maximum.
- `FIELD_LENGTH_TOO_LONG` (400) exists. [ERR] message: "{field} length {length} can't exceeded maximum {max} length".
- 3000 characters (the legacy UGC figure) is unconfirmed. Treat it as a soft client-side limit and surface the server error.

Errors [POSTS]:

| Status | Code | Meaning |
|---|---|---|
| 400 | `INVALID_URN_TYPE` | Wrong URN type in a field such as `author` or `content.media.id`. |
| 400 | `INVALID_URN_ID` | Malformed URN. |
| 400 | `MISSING_FIELD` | Required field missing. |
| 400 | `INVALID_VALUE_FOR_FIELD` | Bad enum value. |
| 400 | `FIELD_LENGTH_TOO_LONG` | Field over the limit. |
| 400 | `INVALID_VALUE_BLANK_FIELD` | Blank required string. |
| 401 | `EMPTY_ACCESS_TOKEN` | Missing or empty token. |
| 403 | `ACCESS_DENIED` | Missing scope or role. |
| 404 | `NOT_FOUND` | URN not found. |
| 409 | `CONFLICT` | Write conflict; retry. |
| 422 | `UNPROCESSABLE_ENTITY` | Semantic error. |
| 429 | `TOO_MANY_REQUESTS` | Reduce frequency, retry after a delay. |
| 500 | `INTERNAL_SERVER_ERROR` | Retry. |
| 503 | `SERVICE_UNAVAILABLE` | Retry after a brief delay. |

- [ERR] lists different code strings for some statuses:
  - 408 `TIMEOUT`
  - 412 `PRECONDITION_FAILED`
  - 500 `INTERNAL_ERROR`
  - 501 `NOT_IMPLEMENTED`
  - 503 `UNDER_MAINTENANCE`
  - [ERR] says its new-format error schema is rolled out for adAccounts, adCampaigns and adCampaignGroups only.
  - Branch on HTTP status, not on the code string.
- Error body is at least `{"status","message","serviceErrorCode"}`. `code` is present only in the new format. For version errors the body is `{status, code, message}` only.

## 6. Versioning [VER][ERR]
- `Linkedin-Version: YYYYMM` is required on every `/rest/` call. "The latest version is not applied by default."
- [VER] (updated 2026-11-16) lists the latest as November 2026 = `202611`. [POSTS] lists monikers through 2026-11. Whether `202612` exists today is UNVERIFIED.
- Support policy: versions are supported for a minimum of one year. `202601` sunsets on 2027-01-15 [VER][POSTS]. Other sunset dates are UNVERIFIED (see the migrations page, which was not fetched).
- Make the version configurable, with a default of `202611`.
- Missing header: HTTP 400 `{"status":400,"code":"VERSION_MISSING","message":"A version must be present. Please specify a version by adding the Linkedin-Version header."}`.
- Deprecated or inactive version: HTTP 426 `{"status":426,"code":"NONEXISTENT_VERSION","message":"Requested version yyyymmdd is not active"}`.
- Handle 426 as "bump the version config".

## 7. Get and list posts [POSTS]
- Get one: `GET https://api.linkedin.com/rest/posts/{url-encoded urn}[?viewContext=AUTHOR]`.
  - Headers: `Linkedin-Version`, `X-Restli-Protocol-Version: 2.0.0`, `Authorization`. `X-RestLi-Method` is not shown for GET.
  - The URN may be `urn:li:ugcPost:{id}` or `urn:li:share:{id}`. Encode the colons: `urn%3Ali%3AugcPost%3A12345`.
  - `viewContext` is optional: `READER` (default) or `AUTHOR`. `AUTHOR` can return unpublished states (`PUBLISHED`, `DRAFT`, `PROCESSING`).
  - Query tunneling via POST with `viewContext=AUTHOR` is possible if the URL is too long.
- Batch get: `GET /rest/posts?ids=List({enc urn},{enc urn})` with `X-RestLi-Method: BATCH_GET`. The response is `{results,statuses,errors}`.
- Find by author: `GET https://api.linkedin.com/rest/posts?author={enc urn}&q=author&count=10&sortBy=LAST_MODIFIED`.
  - Extra header: `X-RestLi-Method: FINDER`. The `q=author` parameter appears in the sample but not in the parameter table.
  - `start` defaults to 0. `count` defaults to 10 with a maximum of 100. `sortBy` is `LAST_MODIFIED` (default) or `CREATED`. `viewContext` is also available.
  - Pages can hold fewer items than `count`. Follow `paging.links` for the next page.
  - Listing a person's posts requires `r_member_social`, which is "restricted… approved users only". Expect 403 with only `w_member_social`.
  - Response: `{"paging":{"start","count","links"},"elements":[...]}`.
- Element fields seen in samples:
  - `id`
  - `author`
  - `commentary`
  - `visibility`
  - `lifecycleState`
  - `createdAt`
  - `publishedAt`
  - `lastModifiedAt` (epoch ms)
  - `distribution`
  - `content` (may be absent or `{}`)
  - `lifecycleStateInfo.isEditedByAuthor`
  - `isReshareDisabledByAuthor`

## 8. Update and delete [POSTS]
- Update: `POST https://api.linkedin.com/rest/posts/{enc urn}`.
  - Extra header: `X-RestLi-Method: PARTIAL_UPDATE`. Content-Type is JSON.
  - Body: `{"patch":{"$set":{"commentary":"..."}}}`.
  - Updatable fields: `commentary`, `contentCallToActionLabel`, `contentLandingPage`, `lifecycleState`, `adContext`.
  - Success is 204.
- Delete: `DELETE https://api.linkedin.com/rest/posts/{enc urn}`.
  - Headers: `X-Restli-Protocol-Version: 2.0.0`, `Linkedin-Version`, `X-RestLi-Method: DELETE`, `Authorization`.
  - Success is 204. Delete is idempotent: a repeat also returns 204. Batch delete is not supported.
  - The delete scope is not stated, so it is UNVERIFIED. Presumably it is `w_member_social` and the post must be the author's own.

## 9. Article / link post [POSTS][SCHEMA]
Same endpoint as section 5. Add:
```json
"content":{"article":{"source":"https://...","thumbnail":"urn:li:image:C49klciosC89","title":"...","description":"..."}}
```
- "The Posts API does not support URL scraping." Partners must set thumbnail, title and description.
- The thumbnail needs an Images API URN.
- Whether the article fields may be omitted is UNVERIFIED for `/rest/posts`.
  - The legacy [SHARE] ugcPosts page says title and description are optional there.
  - That is a different API. Test live.
- A plain URL in the commentary: link-preview behaviour is not documented, so it is UNVERIFIED.

## 10. Image and video posts [POSTS][SCHEMA]
- Body uses `"content":{"media":{"id":"urn:li:image:{id}" or "urn:li:video:{id}","title":"...","altText":"..."}}`.
  - `title` is required only for documents.
  - `altText` is optional.
- The asset must first be uploaded via the Images API or Videos API [POSTS]. Those pages were not fetched, so their endpoints, upload headers and sizes are UNVERIFIED here.
- The legacy `/v2/assets?action=registerUpload` flow in [SHARE] is the old API. Do not mix it with `/rest/posts`.
- Posts with a video or document may be created while still processing. Poll with `viewContext=AUTHOR` (`lifecycleStateInfo.contentStatus`).

## 11. little text format (commentary) [LITTLE]
- Reserved characters: `| { } @ [ ] ( ) < > # \ * _ ~` (15 characters, from the `Text` grammar).
  - Each is escaped with a backslash.
  - The page says escape all of them "even if those characters are not used in one of the supported elements or templates".
  - The sample `\\* Point 1` is JSON-escaped. Decoded, it is `\* Point 1`.
  - Escape on the raw text before JSON serialisation. Do not double-escape.
  - Newlines are `\n` and are not reserved.
- Mention: `@[Display Name](urn:li:person:ID)` or `@[Org](urn:li:organization:ID)`.
  - Grammar: `'@' FallbackText? '(' Urn ')'`. `[ ]( )` here are syntax and are not escaped.
  - [POSTS]: the text must match the entity name, case-sensitively, or it renders as plain text. A too-short or too-long match also fails.
  - Members need to match only one name part (first, last or full). Organizations must match the full name.
  - The [LITTLE] table sample shows `@[Devtestco] (urn:...)` with a space. This is likely a typo. Do not copy it.
- Hashtags:
  - Template grammar `{hashtag|#|Text}` or `{hashtag|＃|Text}` (U+FF03 fullwidth).
  - The [LITTLE] table shows `{hashtag|#|mytag}`, with `#` not backslash-escaped in the table. This corrects an earlier claim.
  - The working samples are `{hashtag|\\#|MyTestTag}` in JSON, which decodes to `{hashtag|\#|MyTestTag}`. [POSTS]'s GET response returns `{hashtag|\\#|coding}` in JSON.
  - Plain `#coding` in the POST becomes the template form in the GET [POSTS]. Normalise round-trips.
  - `HashtagElement ::= '#' SINGLE_WORD`. The definition of a word is UNVERIFIED.
  - A literal `#` that should not link must be escaped as `\#`. This is inferred from the escaping rule.
  - Whether the unescaped-`#` template form is accepted on write is UNVERIFIED. The docs' working example uses `\#`.
- Consequences for code:
  - A `markup=False` mode must escape all 15 characters.
  - A markup mode should escape only the non-markup segments, or escape everything and then re-insert the markup.
  - The claim that an unescaped `(` truncates a post comes from a vendor blog. It is UNVERIFIED, though consistent with the grammar.
  - Microsoft Q&A thread "Issues when mentioning URNs with special characters" (https://learn.microsoft.com/en-us/answers/questions/5741122/...) was not opened.

## 12. Rate limits [RATE][SHARE]
- Limits are per 24 hours and reset at midnight UTC. They apply per Application and per Member (a member's token within one app) [RATE].
- 429 is returned when exceeded.
- LinkedIn may also return 429 for infrastructure protection. That clears automatically [RATE].
- Per-endpoint limits are not published. Look them up in the developer portal's Analytics tab after making at least one call that day [RATE].
- [SHARE] gives, for legacy `/v2/ugcPosts`: Member 150 per day, Application 100,000 per day.
  - Whether `/rest/posts` shares these numbers is UNVERIFIED.
  - Plan around 150 posts per day per member as a conservative cap.
- `Retry-After` is not mentioned on [RATE]. It is UNVERIFIED. Use exponential backoff, or stop until 00:00 UTC.

## UNVERIFIED summary
1. `urn:li:person:{sub}` equals the real person URN (the discovery doc says pairwise).
2. Plain-HTTP loopback redirect URIs (docs say HTTPS).
3. The commentary maximum length (not stated in the current Posts docs).
4. Which article fields are optional on `/rest/posts`.
5. The scope required for delete or update.
6. Whether `/rest/posts` shares the 150 per member per day limit.
7. The `Retry-After` header.
8. Header-based client auth on the token endpoint.
9. `Linkedin-Version` on `/v2/userinfo` (none documented).
10. Hashtag word boundaries, and whether the unescaped `#` template is accepted on write.
11. The literal `id_token` field name in the token response.
12. Whether version `202612` exists, and the sunset dates of versions other than `202601`.
13. Images and Videos upload API details (pages not fetched).
14. The feed URL form for a `urn:li:share` URN.
15. The Microsoft Q&amp;A thread on mention edge cases (not opened).

---

# LinkedIn media endpoint sheet (re-verified 2026-12-09)

Doc pages (all fetched with `?view=li-lms-2026-10`; canonical is `li-lms-2026-11`; the monikers listed are 2026-01 to 2026-11, so 202611 is the newest documented version; 202612 is not documented):
- Images: https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api
- Videos: .../shares/videos-api
- Documents: .../shares/documents-api
- MultiImage: .../shares/multiimage-post-api
- Posts: .../shares/posts-api
- Assets (the Images API "Upload the Image" step links here): .../shares/vector-asset-api
- little text: .../shares/little-text-format
- Rate limits: https://learn.microsoft.com/en-us/linkedin/shared/api-guide/concepts/rate-limits

## Common rules
- Base URL: `https://api.linkedin.com`.
- Headers on `/rest/*` calls. Every page says all APIs require `Linkedin-Version: YYYYMM` and `X-Restli-Protocol-Version: 2.0.0`.
  - Some doc curl examples omit one of them, for example the image GET and the Posts curls on the Images and Documents pages. Send both always.
  - `Authorization: Bearer {token}`.
  - `Content-Type: application/json` on JSON POSTs. Several doc examples omit it for initializeUpload (Images and Documents). The Videos page says "Make sure you set the Content-Type header to application/json" for the thumbnail-init example. Always send it.
- Version sunset: 202601 is sunset on 2027-01-15 (all five pages). Use a current version.
- Scopes:
  - Posting needs `w_member_social` (member) or `w_organization_social` (org). The org role must be ADMINISTRATOR, DIRECT_SPONSORED_CONTENT_POSTER or CONTENT_ADMIN (Posts page).
  - Images page: `rest/images` permissions are `rw_ads`, `w_member_social`, `w_organization_social`, `w_power_creators`. `w_member_social` is write-only, so a token with only that scope cannot `GET /rest/images`. This applies to versioned gateway calls only.
  - Videos page permissions table: `w_organization_social`, `w_member_social`, `rw_ads`, `r_ads`. Whether `GET /rest/videos/{urn}` works with only `w_member_social` is UNVERIFIED. The Documents page is the same, so GET on documents is also UNVERIFIED. Handle a 403 on polling.
  - Reading posts: `r_member_social` (restricted, approved users only) or `r_organization_social`.
- Owner and author rules:
  - Allowed owner URNs are `urn:li:person:{id}` and `urn:li:organization:{id}`. `urn:li:sponsoredAccount` is allowed in the response schema, but `initializeUploadRequest.owner` lists only person and organization.
  - Organization owner: the caller needs ADMIN or DSC rights. Member owner: the caller must match the owner.
- Permission error body: 403 `{"message":"Accessing this image resource is forbidden. Please check your permissions for this resource","status":403}`. The video and document pages have the same text with "video" or "document". The Documents error table calls it `DOCUMENT_FORBIDDEN`.
- Post creation: `POST /rest/posts` returns 201 and the ID is in the `x-restli-id` response header (a `urn:li:share:` or `urn:li:ugcPost:` URN). The docs do not state the body is empty. Read the header and ignore the body.
- Rate limits (rate-limits page):
  - Limits are per 24 hours and reset at midnight UTC. There is an application limit and a per-member limit.
  - A limited call gets 429. LinkedIn may also return 429 for infrastructure protection, and it recovers automatically.
  - Numeric limits are not published. They are visible per endpoint in the Developer Portal app, Analytics tab, after at least one call.
  - `Retry-After` is not documented, so it is UNVERIFIED. Honor it if it is present.

## 1. Image upload
**Step 1: initialize**
```
POST https://api.linkedin.com/rest/images?action=initializeUpload
{"initializeUploadRequest":{"owner":"urn:li:organization:5583111"}}
```
- Response 200:
```
{"value":{"uploadUrlExpiresAt":1650567510704,"uploadUrl":"https://www.linkedin.com/dms-uploads/.../uploaded-image/0?ca=vector_ads&cn=uploads&sync=0&v=beta&ut=...","image":"urn:li:image:C4E10AQFoyyAjHPMQuQ"}}
```
- Fields we need: `value.uploadUrl` and `value.image`.
- Optional request field `initializeUploadRequest.mediaLibraryMetadata` is for the ads media library only. Skip it.
- `SYNCHRONOUS_UPLOAD` is not supported in the Images API.

**Step 2: upload bytes (VERIFIED on the Assets page, which the Images page links to)**
- `PUT {uploadUrl}` with the raw file bytes. Sample: `curl -i --upload-file Myimage.jpg -H 'Authorization: Bearer ...' "<uploadUrl>"`.
- The Assets page says: "Use a PUT method" and "The upload call requires a valid OAuth token in the 'Authorization' header. This is different than the upload video call which doesn't accept an OAuth token."
- Success is HTTP 201 with an empty body.
- No `Content-Type` is shown for images. The old Assets register response showed a `media-type-family: STILLIMAGE` header for images, but the `/rest/images` response has no `headers` field. Do not send it.

**Step 3: check status (before posting)**
- `GET https://api.linkedin.com/rest/images/{urn}`. The docs show the raw URN in the path, `urn:li:image:C4E10AQFn10iWtKexVA`. A URL-encoded URN is also used elsewhere (video GET, partial update).
- Batch: `GET /rest/images?ids=List(urn%3Ali%3Aimage%3A...,...)`.
- Response fields: `status`, `owner`, `id`, `downloadUrl`, `downloadUrlExpiresAt`.
- `status` is one of `WAITING_UPLOAD`, `PROCESSING`, `PROCESSING_FAILED`, `AVAILABLE`.
- The Assets page warns to confirm the upload succeeded before using the asset. Otherwise the post is not visible to members if processing fails. That text is about the Assets API, but apply it here.

**Limits**
- Fewer than 36,152,320 pixels. GIF supports up to 250 frames.
- Formats: the Images, MultiImage and Assets pages say JPG, GIF and PNG. The Assets page elsewhere says "currently, only jpeg and png formats are supported". This is a doc conflict. Treat JPG and PNG as safe and GIF as allowed per the Images page.
- `altText` is at most 4,086 characters. The docs recommend under 120.
- No image file-size limit is documented, so it is UNVERIFIED. The Assets error table lists 413 `REQUEST_ENTITY_TOO_LARGE`.

**Single-image post**
```
POST https://api.linkedin.com/rest/posts
{"author":"urn:li:organization:5515715","commentary":"text","visibility":"PUBLIC",
 "distribution":{"feedDistribution":"MAIN_FEED","targetEntities":[],"thirdPartyDistributionChannels":[]},
 "content":{"media":{"altText":"alt","id":"urn:li:image:C5610AQFj6TdYowm17w"}},
 "lifecycleState":"PUBLISHED","isReshareDisabledByAuthor":false}
```
- The text-only post example has the same body without `content`.
- `lifecycleState`: PUBLISHED is the only value accepted on creation (Posts page update table).

## 2. Multi-image post
- Uses the same `POST /rest/posts` with the content below. Send `Content-Type: application/json`.
```
"content":{"multiImage":{"images":[{"id":"urn:li:image:A","altText":"alt1"},{"id":"urn:li:image:B","altText":"alt2"}]}}
```
- Schema: `images` is required (array of Media). It takes `urn:li:image` only, with a minimum of 2 and a maximum of 20. `altText` is an optional string on `multiImage`, with the same limit as above. The example puts `altText` on each image.
- Organic only. The Posts page matrix says MultiImage is not allowed for sponsored posts, and the MultiImage page says partners can only create non-sponsored posts.
- All images must be owned by the author or organization. The same pixel and format limits as images apply.
- Reading a multiImage post shows `content.multiImage.images[].id`.

## 3. Video upload
**Step 1: initialize**
```
POST https://api.linkedin.com/rest/videos?action=initializeUpload
{"initializeUploadRequest":{"owner":"urn:li:organization:2414183","fileSizeBytes":1055736,"uploadCaptions":false,"uploadThumbnail":false}}
```
- `owner` and `fileSizeBytes` are required. `uploadCaptions` and `uploadThumbnail` default to false.
- `templateName` and `linkbackContext` are optional strings, supported from version 202602.
- Response 200:
```
{"value":{"uploadUrlsExpireAt":1633234498985,"video":"urn:li:video:C5505AQH-oV1qvnFtKA","uploadInstructions":[{"uploadUrl":"https://www.linkedin.com/dms-uploads/.../uploadedVideo?sau=...","firstByte":0,"lastByte":4194303}],"uploadToken":""}}
```
- `captionsUploadUrl` is present only if `uploadCaptions` was true. `thumbnailUploadUrl` is present only if `uploadThumbnail` was true.
- `uploadToken` is `""` in the examples. Pass back whatever is returned and do not interpret it.
- Parts are sorted and non-overlapping: 0-4194303, 4194304-8388607, and so on. `firstByte` and `lastByte` are inclusive.
- All URLs expire at `uploadUrlsExpireAt`, typically 30 days out. Using an expired URL gives a 401.
- The error table also lists 400 `EXPIRED_UPLOAD_URL`.

**Step 2: PUT each part**
- `PUT {uploadInstructions[i].uploadUrl}` with the bytes `[firstByte, lastByte]` inclusive.
- Doc example: `curl -v -H "Content-Type:application/octet-stream" --upload-file part "<uploadUrl>"`.
- Do NOT send `Authorization`. This is VERIFIED. The Assets page says the video upload "shouldn't include an OAuth token in the 'Authorization' header".
- Success is 200 with an `etag` response header.
  - Doc example: `etag: /ambry-videoei/signedId/....bin`.
  - The Videos schema also shows a plain quoted ETag: `ETag: "e4383924..."` maps to `uploadedPartIds: ["e4383924..."]`. This is VERIFIED, so strip the surrounding quotes if present and otherwise pass the value as-is.
- The doc's `split -b 4194303` conflicts with the 4,194,304-byte ranges. Slice by the returned ranges, not by a hardcoded size.
- The docs describe "split into 4 MB" parts.

**Step 3: finalize**
```
POST https://api.linkedin.com/rest/videos?action=finalizeUpload
{"finalizeUploadRequest":{"video":"urn:li:video:...","uploadToken":"","uploadedPartIds":["etag1","etag2"]}}
```
- `uploadedPartIds` must be in the same order as `uploadInstructions`. Success is 200 with no body shown.

**Step 4: poll**
- `GET https://api.linkedin.com/rest/videos/urn%3Ali%3Avideo%3A{id}` with `Linkedin-Version` and `X-Restli-Protocol-Version`.
- Response fields: `status`, `processingFailureReason` (only when `PROCESSING_FAILED`), `duration` (ms), `thumbnail`, `downloadUrl`, `downloadUrlExpiresAt`, `captions`, `aspectRatioWidth`, `aspectRatioHeight`, `owner`, `id`.
- `status` is one of `WAITING_UPLOAD`, `PROCESSING`, `PROCESSING_FAILED`, `AVAILABLE`.
- Batch: `GET /rest/videos?ids=List(urn%3Ali%3Avideo%3A...,...)`.
- No poll interval or timeout is documented, so it is UNVERIFIED. The Posts page does not say whether posting before `AVAILABLE` works, so poll to `AVAILABLE` first (conservative).

**Captions and thumbnail (optional, lightly verified; the doc examples are malformed)**
- Captions:
  - `POST {captionsUploadUrl}` with `Content-Type: multipart/form-data`, a form field `metadata` (JSON) and a form field `file=@sample.srt;type=text/plain`. Success is 201.
  - Example metadata: `{"format":"SRT","formattedForEasyReader":true,"largeText":true,"source":"USER_PROVIDED","locale":{"variant":"AMERICAN","country":"US","language":"EN"},"transcriptType":"CLOSED_CAPTION"}`.
  - One caption file per video, English only.
  - Whether `Authorization` is needed is UNVERIFIED. None is shown.
- Thumbnail:
  - `PUT {thumbnailUploadUrl}` with headers `media-type-family: STILLIMAGE` and `Content-Type: application/octet-stream`, and the image bytes. Success is 201.
  - The `Authorization` header is not shown, so it is UNVERIFIED.

**Limits**
- Length: 3 seconds to 30 minutes. File size: 75 KB to 500 MB. Format: MP4 (the "Video File Size Specifications" section).
- The schema says `fileSizeBytes` is allowed up to 5 GB. This conflicts with the 500 MB spec, and the 500 MB spec links to the ad-spec help pages. Which limit applies to organic posts is UNVERIFIED. Enforce 500 MB as the conservative choice.

**Attach to a post**
```
"content":{"media":{"title":"title of the video","id":"urn:li:video:C5F10AQGKQg_6y2a4sQ"}}
```
- The rest of the body is the same as the image post.

## 4. Documents (optional)
- `POST /rest/documents?action=initializeUpload` with `{"initializeUploadRequest":{"owner":"urn:li:organization:1234567"}}`.
- Response: `value.uploadUrl`, `value.uploadUrlExpiresAt`, `value.document` (`urn:li:document:...`).
- Upload: `PUT {uploadUrl}` with `Authorization: Bearer` and the raw bytes. Success is 201.
- Limits: 100 MB, 300 pages, and PPT, PPTX, DOC, DOCX or PDF. `SYNCHRONOUS_UPLOAD` is not supported.
- Poll: `GET /rest/documents/{urn}` returns `status` (same four values).
- Attach: `"content":{"media":{"title":"Example.pdf","id":"urn:li:document:..."}}`.
- Errors: `INVALID_DOCUMENT_ID` (400), `INVALID_URN_ID` (400), `INVALID_URN_TYPE` (400), `DOCUMENT_FORBIDDEN` (403), `NOT_FOUND` (404).

## 5. Errors worth handling
Posts API error table (this is the table, not a verified server contract):

| HTTP | Code | Note |
|---|---|---|
| 400 | `INVALID_URN_TYPE`, `INVALID_URN_ID`, `MISSING_FIELD`, `INVALID_VALUE_FOR_FIELD`, `FIELD_LENGTH_TOO_LONG`, `INVALID_VALUE_BLANK_FIELD` | Bad body |
| 401 | `EMPTY_ACCESS_TOKEN` | Missing or empty token. Expired-token 401 is not documented on this page. |
| 403 | `ACCESS_DENIED` | Missing scope or role |
| 404 | `NOT_FOUND` | |
| 409 | `CONFLICT` | Retry |
| 422 | `UNPROCESSABLE_ENTITY` | |
| 429 | `TOO_MANY_REQUESTS` | Back off |
| 500, 503 | `INTERNAL_SERVER_ERROR`, `SERVICE_UNAVAILABLE` | Retry |

Media-specific errors:
- Images: `INVALID_IMAGE_ID`, `INVALID_URN_ID`, `INVALID_URN_TYPE`, and 400 `NOT_FOUND` (as listed on the Images page).
- Videos: `INVALID_VIDEO_ID`, `EXPIRED_UPLOAD_URL`, `MEDIA_ASSET_PROCESSING_FAILED`, `MEDIA_ASSET_WAITING_UPLOAD`, `UPDATING_ASSET_FAILED`, `INVALID_URN_ID`, `INVALID_URN_TYPE`.

## 6. Commentary (little text format)
- Mention: `@[Name](urn:li:organization:id)` or `@[Name](urn:li:person:id)`. The name text is case-sensitive and must match the entity name, otherwise it renders as plain text.
- Hashtag: a plain `#tag` is a HashtagElement. The template form is `{hashtag|\\#|tag}` in JSON. GET returns the template form.
- Reserved characters need a backslash escape, even outside elements: `| { } @ [ ] ( ) < > # \ * _ ~`. In JSON that is `"\\*"`, `"\\#"` and so on. The doc sample is `"\\* Point 1"`. The doc grammar lists these, and the earlier sheet missed the backslash itself.
- A maximum commentary length is not stated, so it is UNVERIFIED. `FIELD_LENGTH_TOO_LONG` exists.

## 7. Other post operations (for reference)
- Get: `GET /rest/posts/{encoded urn}` (optional `viewContext=AUTHOR`).
- Delete: `DELETE /rest/posts/{encoded urn}` returns 204, idempotent.
- Update: `POST /rest/posts/{urn}` with `X-RestLi-Method: PARTIAL_UPDATE` and `{"patch":{"$set":{"commentary":"..."}}}` returns 204.
- Batch get: `GET /rest/posts?ids=List(...)` with `X-RestLi-Method: BATCH_GET`.

## Gotchas
1. Image PUT sends `Authorization: Bearer`. Video part PUTs must NOT send it. Document PUT sends it. Thumbnail and caption uploads show no auth (UNVERIFIED).
2. For video part PUTs, the docs show only `Content-Type: application/octet-stream`. `Linkedin-Version` and `X-Restli-Protocol-Version` are not shown there. This is inferred, not stated.
3. Post creation returns the ID only in the `x-restli-id` header.
4. URL-encode URNs in the `GET /rest/videos/{urn}` path. The doc shows raw colons for images and documents.
5. Images and videos uploaded this way can be reused across posts and ads.
6. `GET /rest/images` with a `w_member_social`-only token is forbidden. Make the image status check optional, and tolerate 403.
7. Image GIF and JPG support is a doc conflict (see Limits).
8. `x-restli-id` can be `urn:li:share:` or `urn:li:ugcPost:`.
