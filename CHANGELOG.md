# Changelog

All notable changes to the `agy-pool` project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.4.1] - 2026-12-23

### Fixed
- **Slow Startup of Every Command**:
  - Every `agy-pool` command, including launching `agy` through the pool, ran `agy --version` while loading, only to prepare the fallback User-Agent. That process took most of the startup time even though few commands use the result.
  - The version is now looked up on first use (new `default_user_agent`) and once per process, also when several accounts refresh their quota at the same time. The User-Agent itself is unchanged.
  - Added a unit test for the lazy, single lookup (177/177 passing).

## [1.4.0] - 2026-12-19

### Changed
- **Fallback Model Follows Each Account's Model List**:
  - `fallback_model` `auto` (the default) no longer hardcodes `gemini-4-hydrogen`. When a rotated account cannot use the requested model, the request falls back to the first usable model in that account's recommended model list (`agentModelSorts` from `fetchAvailableModels`, the order of Antigravity's model picker), skipping disabled models and the requested model's family. Today that is Gemini Helium on every non-main account, and it follows Google's list as models change.
  - The requested thinking tier is kept; if the fallback model lacks it, the nearest lower tier is used (`xhigh` → `high` → `medium` → `low`), then the nearest higher one. This also applies to a configured model family.
  - Before an account's own list is known, the models every known account can use are taken in recommended order; with no list at all the 404 passes through. Free accounts' quota checks now refresh the cached list.
  - Added unit tests for ranking-based selection, tier step-down, the shared ranking, and a 404 with no model list (176/176 passing).

## [1.3.3] - 2026-12-19

### Fixed
- **`agy-pool verify` Crashing After Verification**:
  - A network error while `verify` refreshed the account (e.g. a dropped TLS connection on the `fetchAvailableModels` fallback) ended the command with a Python traceback, and the account's restriction was never re-checked.
  - Both refreshes are now guarded. After `[Enter]`, the account is re-checked up to 4 times, 5 seconds apart (`VERIFY_RECHECK_ATTEMPTS`, `VERIFY_RECHECK_DELAY`), until Google confirms the verification, since it can take a few seconds to take effect and the network may drop a request. Failures end with a one-line message instead of a traceback; if the first refresh fails, the last known verification URL is still shown.
  - Added unit tests for re-checking through network errors until Google accepts the account, for an unreachable Google after `[Enter]`, and for a failed first refresh (174/174 passing).

## [1.3.2] - 2026-12-19

### Fixed
- **Verification-Required Free Accounts Shown as Ready**:
  - Free-tier accounts that Google holds back for account verification were shown as `Ready` and stayed in rotation: their quota summary always fails with "no valid license" and the model list used instead stays readable while generation is refused, so a refresh could not tell them apart. Only a refused generation request marked them, and `agy-pool verify` reported them as fine.
  - Every successful quota refresh now also asks `loadCodeAssist` (new `fetch_validation_state`). When the account has no usable Code Assist project and a tier is held back with `VALIDATION_REQUIRED`, it is marked `validation_required` with the verification URL Google returns, so `status`, rotation and `agy-pool verify` (URL and QR code) see it at once. When Google reports a usable project again, the restriction is lifted on that refresh instead of waiting out the 24-hour cooldown. If the check fails or is inconclusive, the previous behavior applies.
  - Added unit tests for parsing the eligibility answer, marking a held-back free account and lifting the restriction once Google accepts the account (171/171 passing).

## [1.3.1] - 2026-12-19

### Fixed
- **Unscannable QR Code in `agy-pool verify`**:
  - The encoder placed both copies of the 15-bit format information (error correction level and mask) transposed, swapping rows and columns around the finder patterns, and the second copy overwrote the fixed dark module. Scanners read the format information first, so no code from v1.3.0 could be decoded. Both copies now follow ISO/IEC 18004, and the mask is chosen with the correct format bits in place.
  - Encoder output was checked module-for-module against a reference encoder for 119 payloads (versions 1–25) with no differences. The format-info test now reads the standard positions, and a new test pins the full matrix for a fixed payload to the reference encoder's output.

## [1.3.0] - 2026-12-19

### Added
- **Terminal QR Code for `agy-pool verify`**:
  - Added a zero-dependency pure-Python QR Code Model 2 encoder (Byte mode, Error Correction Level L, Versions 1–40, ISO penalty mask selection).
  - `agy-pool verify` now prints a scannable half-block QR code right below the verification URL so you can easily complete verification on another device.

## [1.2.0] - 2026-12-16

### Added
- **Subscription-Only Rotation**:
  - Use `agy-pool config strategy sub_only` to apply `max_quota` ordering while skipping known free-tier accounts for generation, failover and runway estimates. Both `status` and `top` mark skipped accounts.

## [1.1.1] - 2026-12-14

### Fixed
- **Verification-Required Account Kept Receiving Requests**:
  - An account awaiting Google verification still answers metadata calls such as `fetchUserInfo` with HTTP 200. Every such success cleared its `validation_required` / `auth_error` status, so the account returned to the front of the rotation and, as the active account, kept receiving requests that failed again. Only a successful generation now lifts the restriction.
  - When the active account is restricted (verification or auth error) rather than only rate limited, the next account that serves a request successfully is promoted to active.
  - Added a unit test for a restriction surviving a metadata success while generations stay on the healthy account (160/160 passing).

## [1.1.0] - 2026-12-09

### Added
- **Single-Account Strategy (`single`)**:
  - `agy-pool config strategy single` (also in the `top` dashboard's `s` cycle) routes every generation request to the active account only, whatever its quota or cooldown state. There is no rotation and no failover: the account's own upstream error (e.g. HTTP 429 or 503) is returned to the client unchanged instead of the generic pool-exhausted 503.
  - Provably uncommitted transport errors are retried on the same account up to 2 times (`SINGLE_TRANSPORT_RETRIES`).
  - The active account is never switched automatically in this mode; it changes only through `agy-pool switch`. If the active account no longer exists, the first account is used.
  - Added unit tests for candidate ordering, error pass-through, same-account transport retries, keeping the active account, and the config value (159/159 passing).

## [1.0.3] - 2026-12-08

### Fixed
- **Generation Stuck on Free-Tier Accounts**:
  - An upstream HTTP 503 now fails over to the next account instead of being returned to the client. A 503 carrying `MODEL_CAPACITY_EXHAUSTED` / "No capacity available" (free-tier requests hit it first) also puts the account in a 60-second cooldown (`CAPACITY_COOLDOWN`). Before, one free account out of capacity ended every request, so rotation never reached accounts that could serve it.
  - A quota refresh of a free-tier account no longer lifts a `validation_required` / `auth_error` restriction before its cooldown ends. The free-tier quota comes from `fetchAvailableModels`, which stays readable while generation is refused (e.g. the free tier awaiting Google account verification), so every refresh used to clear the restriction and the account went back to the front of rotation. A successful generation still clears it at once.
  - Added unit tests for 503 failover with and without the capacity cooldown, and for the free-tier restriction surviving a quota refresh until its cooldown ends (154/154 passing).

## [1.0.2] - 2026-12-02

### Fixed
- **Exhausted Free-Tier Accounts Shown as Full**:
  - For free-tier accounts the backend's quota data (`fetchAvailableModels` `quotaInfo`) keeps reporting `remainingFraction: 1` with a reset 7 days out even after the quota is used up, while generation requests fail with HTTP 429 `QUOTA_EXHAUSTED`. The dashboard showed these accounts as `Cooldown` with a 100% bar, and rotation retried them every 5 minutes.
  - A 429 whose body carries `QUOTA_EXHAUSTED` now records the real reset time from `quotaResetTimeStamp` (or `RetryInfo.retryDelay`) as `quota_exhausted_until`. Until then the account's quota is held at 0% with that reset time, also across quota refreshes, so the dashboard shows `Exhausted` with the actual recovery time and rotation keeps the account in the depleted tier instead of cycling it through 5-minute cooldowns.
  - Other 429s (plain rate limits) keep the 5-minute cooldown.

## [1.0.1] - 2026-11-29

### Fixed
- **Duplicate Accounts from `import-current`**:
  - `import-current` now matches existing accounts by refresh token first and email second. When agy's token file carried no `id_token`, the email fell back to the placeholder `primary_user@gmail.com`, so re-importing an account already in the pool added it a second time and double-counted its quota in rotation and forecasts.
  - A missing email is now looked up through Google UserInfo (new `fetch_google_userinfo`, shared with `fetch_google_profile_name`); if it still cannot be determined and the account is not already in the pool, the import is refused instead of storing a placeholder.
  - Re-importing no longer clears a stored `id_token` or overwrites a custom account name.
  - Added a unit test for refresh-token dedup, refusal without an email and UserInfo email lookup (152/152 passing).

## [1.0.0] - 2026-11-28

First stable release, ending the 0.1.0 beta series. From here on agy-pool follows Semantic Versioning: bug fixes bump the patch version, backward-compatible features bump the minor version, and incompatible changes to commands, configuration or storage format bump the major version.

### Fixed
- **Free-Tier Rotation Pace & Runway Forecast**:
  - `compute_capacity_state` now evaluates free-tier accounts (`"plan": "free"`) against the 7-day window (`WINDOW_7D_SECS`) instead of the 5-hour window and assigns `known_window_count = 2` when the free quota fraction is known, preventing `max_quota` and `least_used` from forcing free accounts behind every paid account regardless of pace.
  - `simulate_quota_runway` now models a free account's window as its weekly budget (`qw` and weekly `reset_time`) while leaving the 5-hour slot unconstrained (`q5 = 1.0`), instead of modeling it as a 5-hour window refilling every 5 hours alongside a phantom 100% weekly budget.
  - Added unit tests for free-tier capacity state, `max_quota` and `least_used` candidate ordering against paid accounts, and weekly-bottlenecked runway simulation (151/151 passing).

## [0.1.0-beta.15] - 2026-11-26

### Changed
- **Free-Tier Quota Display**:
  - `agy-pool status` / `list` displays `Gemini Free` and `Gemini Weekly: N/A (free tier)` instead of the 5-Hour / Weekly rows for accounts marked with `"plan": "free"`.

### Fixed
- **Free-Tier Accounts & Expired Cached Quota Windows**:
  - Accounts without a paid license receive HTTP 403 `"valid license"` from `retrieveUserQuotaSummary`. `agy-pool` now discards cached subscription-era weekly and third-party windows and falls back to `fetchAvailableModels` (`"plan": "free"`), preventing stale subscription windows from remaining cached forever (which showed `"Resets Ready"`, marked the account stale, and lowered its rotation priority).
  - `_cached_quota_state` now discards cached quota windows whose `reset_time` is already in the past on refresh, while preserving `"plan": "free"` across refreshes and restricting legacy `remaining_fraction` fallback to pools without explicit window keys.
  - Added unit tests covering license 403 handling, future/expired window eviction, free-to-paid plan clearing, `_cached_quota_state`, `_is_license_error`, and status rendering (147/147 passing).

## [0.1.0-beta.14] - 2026-11-25

### Changed
- **Default Fallback Model (`gemini-4-hydrogen`)**:
  - Updated default fallback model from `gemini-3.8-flash` (which is being retired) to `gemini-4-hydrogen`.
  - Added `xhigh` tier support (`XHIGH` / `MAX`), automatically dropping to `high` when an account's model list lacks `xhigh` but includes `high`.
  - Replaced the fixed 65536 `maxOutputTokens` cap with the fallback model's advertised limit from `fetchAvailableModels` when known.

### Fixed
- **Transient HTTP 404 Handling & Diagnostics**:
  - A 404 for a model listed in an account's `fetchAvailableModels` response (cached for 30 minutes) is no longer treated as missing entitlement: it is not cached for 60 minutes and instead retries on up to 2 other accounts before passing through.
  - Proxy error logs now include a snippet of the 404 response body.
  - Updated and expanded unit tests for hydrogen fallback, model list caching, and transient 404 retries (141/141 passing).

## [0.1.0-beta.13] - 2026-11-20

### Added
- **Per-Account Model Fallback on HTTP 404 (`fallback_model`)**:
  - When a rotated account answers a generation request with HTTP 404 (`NOT_FOUND`, model not enabled for that account), the gateway now retries the same account with a fallback model instead of failing the agy session. Accounts that can use the requested model are never rewritten.
  - Default fallback is `gemini-3.8-flash` with the tier matched to the requested thinking level (`LOW` / `MEDIUM` / `HIGH`, `XHIGH` maps to `high`); `thinkingLevel` is rewritten to match and `maxOutputTokens` is capped at 65536.
  - The 404 is cached per account and model for 60 minutes, so later requests on that account skip the failing round trip.
  - Added `agy-pool config fallback_model <auto|off|model-id>` (alias `fallback`) and the `AGY_FALLBACK_MODEL` environment override; proxy log lines mark rewritten requests with `[model fallback A -> B]`.
  - Added unit tests for payload rewriting, configuration, same-account retry with caching, capable accounts, and `off` pass-through (136/136 passing).

## [0.1.0-beta.12] - 2026-10-23

### Added
- **Configurable Custom User-Agent Feature (`auto` / `desktop` / custom)**:
  - Added support for configuring a custom User-Agent via `agy-pool config user_agent <auto|desktop|"custom UA string">` (aliases `ua`, `useragent`).
  - Added `desktop` spoofing mode mirroring the official Antigravity desktop app (`antigravity/hub/2.26.0 (aidev_client; os_type=...; arch=...; cl=1005016104)`, with the build changelist taken from the 2.26.0 `language_server` binary).
  - Added environment variable override `AGY_USER_AGENT` taking precedence over pool configuration without daemon restart.
  - Applies to both proxy forwarding and background quota probes (`query_quota`) dynamically without requiring gateway restarts.
  - Added comprehensive automated unit test coverage across normalization, resolution, persistence, proxy forwarding, and quota probes, bringing total test suite coverage to 132/132 (100% pass rate).

### Fixed
- **CLI Fallback User-Agent Compliance & Architecture Alignment**:
  - Fallback CLI UA now includes the `cl=1005129088` build changelist, aligning synthesized fallback headers with native `antigravity/cli` 1.4.6.
  - Standardized architecture mapping to Go-style names (`amd64` for x86_64/AMD64, `arm64` for aarch64/arm64).
  - Synthesized UAs now report `os_type=linux` on Termux (newer Python returns `Android` from `platform.system()`), matching the native agy binary.

## [0.1.0-beta.11] - 2026-10-02

### Changed
- **Unified Status Marker Architecture: In-Flight State Replaces Ready (`[⚡ Running (N)]` / `[* ⚡ Running (N)]`)**:
  - Replaced the redundant dual-badge layout (`[Ready] [⚡ Running (N)]`) in `status` / `quota` / `list` with a unified, mutually exclusive state marker.
  - Candidate rotation pool accounts processing active requests now cleanly transition from `[Ready]` to `[⚡ Running (N)]`.
  - The active base account (CLI Base Token) executing requests now dynamically renders as `[* ⚡ Running (N)]` (preserving green asterisk identity with cyan running badge).
  - Aligned interactive `top` dashboard (`render_top_frame`): active accounts running requests now display as `[* ⚡ Running]` without losing base token identity, keeping status badge styles 100% unified across static and live monitoring modes.
  - Adjusted dynamic layout engine `status_w` to 14 columns across widths >= 60, ensuring zero column truncation or overflow across all supported terminal sizes.
  - Added unit test `test_list_accounts_in_flight_replaces_ready_and_active`, bringing test suite coverage to 126/126 (100% pass rate).

## [0.1.0-beta.10] - 2026-10-02

### Changed
- **Relocate Quota Freshness Badge to Account Header (`Hits: <N>  •  Age: <age>`)**:
  - Relocated the quota age metadata from an isolated sub-item bullet to an inline badge directly following `Hits: <N>` in the account header row (`•  Age: <age>`).
  - Completely restored visual consistency across account quota cards: sub-bullets now exclusively render pure quota capacity progress bars with reset countdowns without being broken up by non-progress metadata.
  - Substantially improved vertical terminal density (saving 1 vertical line per account, reclaiming 14 screen lines on standard pools), noticeably reducing scroll fatigue in mobile Termux sessions.
  - Implemented dynamic ANSI color hierarchy for freshness metadata: dim muted gray (`CLR_DIM`) for fresh and normal intervals to keep emphasis on account status, and warning amber (`CLR_YELLOW`) for stale data snapshots.
  - Added unit test coverage (`test_format_quota_age_and_badge` and header assertions in `test_list_accounts_exhausted_and_hits`), bringing test suite coverage to 125/125 (100% pass rate).

## [0.1.0-beta.9] - 2026-10-01

### Fixed
- **Account Security Restriction Self-Healing & Quota Recovery Pipeline**:
  - Fixed an issue where accounts unlocked from Google security verification (`validation_required`) remained stuck in restricted status because the status-clearing logic was previously limited to `retrieveUserQuotaSummary` and bypassed when falling back to `fetchAvailableModels` on consumer accounts.
  - Implemented automatic clearing and atomic persistence of `status`, `validation_url`, and penalty `rate_limited_until` upon successful quota retrieval across both primary and fallback endpoints.
  - Added detection and sanitization of fabricated `gemini_weekly` restriction markers (`0.0%` with null `resetTime`) upon account recovery, restoring true capacity state and preventing accounts from becoming falsely marked as `[Exhausted]`.
  - Added support for `force=True` in `refresh_token` to bypass local token expiration caches when probing restricted accounts or executing `do_verify`.
  - Added HTTP error classification for the fallback `fetchAvailableModels` endpoint, correctly recording `validation_url` and `validation_required` if verification is still required.
  - Added 2 automated regression unit tests (`test_query_quota_fallback_clears_validation_and_auth_restrictions` and `test_query_quota_fallback_validation_error_classified`), bringing total test suite coverage to 124/124 (100% pass rate).

## [0.1.0-beta.8] - 2026-09-30

### Added
- **Automatic Failover & Self-Healing for HTTP 400 Location Restrictions**:
  - Implemented `_is_location_error(status, body)` predicate recognizing Google Cloud Code / Gemini API temporary location restrictions (`User location is not supported for the API use`, `FAILED_PRECONDITION`, `location_not_supported`, etc.).
  - Added in-flight request failover: when a Datacenter / Cloud VPS IP (e.g. Oracle Cloud AS31898) encounters intermittent Google Anycast backend cluster geo-fencing, the gateway proxy automatically failovers to the next eligible account in candidate list within milliseconds instead of terminating the user conversation.
  - Implemented soft 30-second self-healing cooldown (`_record_location_error`): avoided immediate repeat hits on the same flapping edge node while preventing accounts from being falsely marked as permanently disabled or requiring manual verification.
  - Enhanced `_record_success` to clear any residual `rate_limited_until` soft cooldowns upon successful generation, restoring accounts to active status instantly.
  - Added 3 comprehensive automated unit tests (`test_location_error_predicates`, `test_location_400_fails_over_and_auto_recovers`, `test_generic_400_does_not_failover`) bringing total test coverage to 122/122 (100% pass rate).

## [0.1.0-beta.7] - 2026-09-26

### Added
- **Account Reordering, Moving & Multi-Criteria Sorting (`move`, `swap`, `sort`, `reorder`)**:
  - Implemented `move` (alias `mv`): Move a single account to any absolute position (1-based index `1..N`), relative target (`top`, `bottom`, `up`, `down`, `+N`, `-N`), or another account's position.
  - Implemented `swap`: Atomically swap positions between any two accounts in the pool.
  - Implemented `sort`: Multi-criteria pool sorting with optional `-r`/`--reverse` and `--refresh`:
    - `quota` (default): Remaining Gemini quota fraction (highest quota first).
    - `hits` / `usage`: Generation / request count (highest usage first).
    - `name` / `email`: Case-insensitive alphabetical dictionary sorting.
    - `status`: Health state tiering (Ready/Active -> Cooldown -> Exhausted -> Blocked).
    - `id`: Natural numerical sorting (`acc_1`, `acc_2`, ..., `acc_10`).
    - `created` / `time`: Addition order and timestamp.
  - Implemented `reorder` (alias `order`): Custom sequence batch reordering with interactive ordering guide and two-argument move fallback.
  - Added clean visual preview (`print_account_order_preview`) rendering `➜` and cyan ANSI highlights on moved/swapped rows, active account markers (`[* Active]`), compact progress bars, and hits.
  - Added `_resolve_account_index` unifying target resolution across `move`, `swap`, `sort`, `reorder`, `remove`, `rename`, `switch`, `do_verify`, and `list_accounts` (supporting 1-based index, ID, exact email/name, case-insensitive match, and unique substring).
  - Preserved concurrency invariants: all mutations protected under `pool_transaction` with file locks; active account pointer and round-robin cursor remain stable and undisturbed.
  - Added 6 comprehensive automated test suites bringing total unit tests to 119/119 (100% pass rate on both Termux and macOS).

## [0.1.0-beta.6] - 2026-09-26

### Fixed
- **macOS & BSD Cross-Platform Compatibility**:
  - Restored standard POSIX shebangs (`#!/usr/bin/env python3` and `#!/usr/bin/env bash`) across `agy-pool` and `agy-raw`.
  - Implemented loopback-aware proxy bypass ensuring internal health endpoints (`/_agy_pool/stats`) and local test upstream handlers never route through system HTTP/HTTPS proxies (such as Clash/Surge on macOS).
  - Added case-insensitive process commandline inspection via `ps` on macOS when `/proc` is absent.
  - Fixed BSD `sed -i` syntax errors in `install.sh` and `uninstall.sh` using a portable backup-and-remove pattern.
  - Added shell profile configuration support for `~/.zprofile` and `~/.bash_profile` for macOS login shells.
  - Isolated installer lifecycle unit tests to temporary fixtures to eliminate accidental git repository working tree modifications.
  - Resolved macOS `/home` firmlink symlink resolution discrepancy in production directory detection tests.
  - 100% test pass rate (113/113 tests) verified on both Android Termux and macOS Darwin.

## [0.1.0-beta.5] - 2026-09-19

### Added
- **Interactive Real-Time TUI Dashboard (`agy-pool top`)**:
  - Implemented a zero-dependency, live-updating terminal dashboard monitor (aliases: `watch`, `monitor`).
  - Flicker-free ANSI frame rendering with cursor management, clean screen updates, and POSIX terminal state restoration.
  - **True Dynamic Responsive Layout Engine (50 ~ 120 Columns)**:
    - Continuously scales column widths to terminal width (`target = width - 1`) leaving exactly 1 character safe margin, eliminating right-side empty space while ensuring the Weekly Quota percentage (`%`) is never cut off or wrapped.
    - Upgraded `STATUS` column to width 13 for widths $\ge 60$, fully accommodating wide emoji `[⚡ Running]` (12 visible chars) without truncation.
    - Expanded `ACCOUNT` and `STATUS` separation to 2 spaces (`  `) for clean breathing room.
    - Dynamic quota progress bar tiers (8 blocks $\ge 90$ cols, 6 blocks $\ge 78$ cols, 4 blocks $\ge 60$ cols) with integer/float percentage precision and account name absorption.
  - Accurate CJK / East Asian character display width calculation (`unicodedata.east_asian_width`) ensuring flawless vertical alignment for Chinese, Japanese, and Korean account names.
  - Real-time in-flight request tracking and active running concurrency indicators per account.
  - Interactive hotkey controls: `q`/`Esc` to quit cleanly, `r` to trigger background quota refresh, `s` to live-cycle load balancing strategy (`max_quota` -> `least_used` -> `round_robin`), `+`/`-` to adjust refresh intervals, and `Space` to pause/resume.
  - Added lightweight internal gateway metrics & health endpoint (`/_agy_pool/stats`) for microsecond-latency in-memory telemetry inspection.
- **Refresh Interval Preference Persistence & Tactical Feedback**:
  - Automatically remembers and persists user-adjusted refresh intervals (`top_interval`) across sessions upon pressing `+` / `-`.
  - Added CLI configuration support via `agy-pool config top_interval <sec>`.
  - Added non-intrusive, timed visual feedback alerts in the dashboard header for interactive hotkeys (`Interval saved`, `Strategy switched`, `Syncing quotas`).
  - Added `SIGWINCH` signal handling for instantaneous zero-lag re-rendering upon terminal or phone orientation resizing.
- **Unified Command Experience (`agy-pool status -w` & In-Flight Awareness)**:
  - Integrated the live watch dashboard directly into `status` and `quota` via `-w` / `--watch` flags (e.g. `agy-pool status -w`).
  - Added live `[⚡ Running (N)]` in-flight concurrency tags to static `list` / `status` / `quota` output.
  - Added subtle CLI navigation tip on static dashboards linking to the live dashboard.

### Fixed
- **Strategy Hotkey Button Formatting**:
  - Padded column width outside parentheses (`Strategy (max_quota)  `), eliminating awkward trailing spaces inside parentheses.
- **Missing Background Quota Trigger on Manual Refresh**:
  - Implemented `trigger_background_quota_refresh()` daemon thread helper, fixing a `NameError` crash when pressing `r` in interactive dashboard mode.
- **ANSI Truncation & Color Leak Elimination**:
  - Rewrote `_fit_term_string()` to tokenize ANSI escape sequences vs printable characters, preventing color code truncation, premature clipping, and trailing color leaks.
- **Progress Bar N/A Alignment Calibration**:
  - Aligned `render_progress_bar()` `None` fraction width with valid percentage bars to eliminate table header drift.

## [0.1.0-beta.4] - 2026-09-19

### Fixed
- **Token Refresh False-Positive `auth_error` Elimination**:
  - Replaced overly aggressive uncommitted transport error classification during token refresh with dedicated `_is_token_auth_error()`.
  - Transient network timeouts (`socket.timeout`, `TimeoutError`), remote disconnects (`http.client.RemoteDisconnected`), and cellular network switches during OAuth token refresh are now properly recorded as transport errors instead of falsely flagging valid credentials as `auth_error` with a 1-hour ban.
- **Uncommitted Transport Error Matching on Exception Objects**:
  - Fixed `_is_uncommitted_transport_error()` evaluating `isinstance(target, str)` against `URLError.reason` exception objects (such as `socket.gaierror` or `OSError`), which caused string pattern matching for network failures ("name or service not known", "nodename nor servname provided") to fail silently.
- **In-Flight Concurrency Awareness & Burst Desynchronization**:
  - Implemented thread-safe in-flight request tracking (`track_in_flight_generation()`) in the proxy daemon.
  - Enhanced `max_quota` and `least_used` candidate selection strategies with active in-flight request bias, eliminating thundering herd stampedes where concurrent parallel agent calls all routed to the identical single highest account and triggered 429 rate limits.
- **Simulated Quota Runway Stale Reset Normalization**:
  - Corrected `simulate_quota_runway()` handling for accounts whose reset timestamp had elapsed prior to the current time, automatically recognizing that Google has already replenished the bucket to 100% and rolling the next reset timestamp forward into the future.
- **Resource Hygiene & Descriptor Leak Prevention**:
  - Added explicit `finally: e.close()` cleanup to `HTTPError` handlers in `query_quota()` and `do_login()`, eliminating Python 3.14 `ResourceWarning` on unclosed response buffers.
- **Automated Test Coverage Expansion**:
  - Added 5 new comprehensive test cases covering in-flight concurrency bias, token refresh error classification, past reset advancement, and exception string matching, bringing the test suite to 104 tests with 100% pass rate.

## [0.1.0-beta.3] - 2026-09-19

### Fixed
- **Telemetry Micro-Burst Damping & Multi-Window Rate Smoothing**:
  - Resolved runaway forecast collapse where temporary 15-minute coding bursts (e.g. 92 calls in 15m) were linearly extrapolated across 168 hours of continuous 24/7 non-stop usage.
  - Implemented multi-window blended moving average with micro-burst damping ($n_{60} \ge 10$ blends 50% 1h rate, 30% clamped burst rate, and 20% 4h rate) to prevent wild oscillation.
  - Expanded rolling generation telemetry ring buffer from 100 to 1000 events (`TELEMETRY_CAP = 1000`), eliminating historical truncation under intensive tool bursts.
- **Empirically Calibrated Per-Hit Quota Consumption Constants**:
  - Calibrated `DEFAULT_FRACTION_PER_HIT_WEEKLY` from 0.0015 (0.15%) to 0.00035 (~0.035% per call), matching actual Google Cloud Code weekly account limits (~2,850 calls/week) and eliminating 4.3x pessimistic distortion.
  - Calibrated `DEFAULT_FRACTION_PER_HIT_5H` from 0.0075 to 0.0050 (~0.50% per call, ~200 calls/5h window).
- **Realistic Active Coding Duty-Cycle Simulation**:
  - Differentiated burst endurance (testing whether the pool can sustain the active sprint) from multi-day weekly stamina.
  - Modeled natural human/agent coding workflows (8 hours active work/day duty cycle) for 7-day weekly projections, preventing unrealistic 24/7 continuous burn panic while retaining full continuous simulation for explicit `--pace` benchmarks.
- **Universal Multi-Environment Installer Hardening (`install.sh`)**:
  - Eliminated script aborts caused by `set -e` on transient Termux mirror warnings or interactive dpkg prompts.
  - Added autonomous non-interactive dependency resolution across Termux (`pkg` / `apt-get`), Debian/Ubuntu (`apt-get`), Arch (`pacman`), Fedora (`dnf`), Alpine (`apk`), openSUSE (`zypper`), and macOS (`brew`).
  - Added verification for `ca-certificates` and Python SSL certificate verification to prevent Google OAuth HTTPS validation failures on fresh installations.
  - Added PATH environment detection and auto-configuration across both `~/.bashrc` and `~/.zshrc`.
  - Added end-to-end post-install binary execution verification.
- **Automated Test Coverage**:
  - Expanded test suite to 99 automated tests with 100% pass rate.

## [0.1.0-beta.2] - 2026-09-19

### Added
- **Quota Runway & Endurance Forecasting Engine**:
  - Implemented event-driven chronological simulation modeling rolling consumption against staggered account reset times.
  - Telemetry tracking capturing recent inference frequency across 15m, 1h, and 4h rolling windows to compute real-time burn rates.
  - Multi-window bottleneck detection differentiating between 5-hour rolling burst limits and 7-day total weekly capacity constraints.
  - Natural capacity replenishment modeling identifying infinite sustainable endurance when aggregate staggered reset inflow exceeds demand.
  - Added `agy-pool forecast` CLI command (aliases: `runway`, `predict`) supporting custom workload simulation (`--pace <N>`) and structured output (`--json`).
  - Integrated compact runway summary block directly into `agy-pool quota`, `status`, and `list` dashboards.
  - Expanded automated test coverage from 86 to 95 tests covering all forecasting scenarios and edge cases.

## [0.1.0-beta] - 2026-09-19

### Added
- **Official Promotion to Beta Release Stage**:
  - Successfully graduated `agy-pool` from experimental alpha iterations into official beta status with hardened scheduling, failover correctness, and test sandboxing.
- **Atomic Concurrency & Round-Robin Scheduling**:
  - Atomically reserves candidate accounts and advances the round-robin cursor prior to network I/O, preventing completion-order races under concurrent CLI sessions.
  - Multi-window capacity scheduling balancing both 5-hour and weekly quotas relative to time remaining before reset.
  - Quota snapshot freshness classification (fresh, aging, stale, unknown) with asynchronous single-flight refresh and bounded exponential backoff.
- **Provably Uncommitted Transport Failover & Anti-Replay Protection**:
  - Transparently fails over for provably uncommitted network errors (DNS resolution failure, connection refusal `ECONNREFUSED`, network unreachable, and early TLS setup failures).
  - Enforces strict no-replay semantics on ambiguous transport timeouts and mid-stream disconnects, returning 504/502 to eliminate duplicate token generation and accidental double quota consumption.
- **Account Privacy Masking & Configurable Visibility**:
  - Automatically masks raw Google account email addresses in terminal status dashboards and proxy logs behind user-configured friendly names or anonymous fallback aliases (`Account 1`, `Account 2`).
  - Added multi-tier privacy visibility controls: `agy-pool config show_email <true|false>`, `AGY_SHOW_EMAIL` environment variable, and `--show-email` / `--hide-email` CLI arguments on `status` and `quota`.
- **Persistent State Isolation & Test Sandbox Safety**:
  - Added fail-closed runtime protection (`_assert_safe_write_path`) ensuring unit tests never accidentally write to or delete production `~/.gemini` or host installation paths.
  - Decoupled hardcoded paths with configurable runtime state roots via `configure_paths()` and `AGY_GEMINI_DIR`.
  - Expanded automated test coverage to 84 tests covering installer lifecycle, upgrade idempotency, and state preservation.

### Changed
- **Documentation Streamlining**:
  - Polished and streamlined `README.md` into a concise, high-signal overview highlighting essential workflows and commands.

## [0.1.0-alpha9] - 2026-09-16

### Fixed
- **Upstream Failover Resilience for SSL/Network Interruptions**:
  - Fixed a critical bug in the proxy daemon where generic unhandled network exceptions (e.g., `urllib.error.URLError`, `[SSL: UNEXPECTED_EOF_WHILE_READING]`) from Google's backend would prematurely abort the request and return an unrecoverable `502 Bad Gateway` error to the client.
  - The proxy now correctly intercepts generic socket and protocol violations, gracefully triggering an instant `continue` to seamlessly failover to the next healthy account in the pool, shielding the client from upstream HTTP/1.1 load-balancer connection drops.

## [0.1.0-alpha8] - 2026-09-15

### Added
- **Automated Gateway Daemon Hot-Reload Guard (`ensure_daemon_running`)**:
  - Automatically verifies in-memory daemon bytecode version and script file modification timestamp (`script_mtime`) stored in `PID_FILE` against active CLI code on disk.
  - Transparently and gracefully hot-restarts the gateway proxy daemon (~0.5s) upon running `agy` or `agy-pool start` whenever code updates occur, permanently preventing stale in-memory execution or frozen metrics across upgrades.
- **Daemon Metadata & Health Observability**:
  - `PID_FILE` structured JSON serialization storing PID, loaded code version, and launch timestamp with full backward-compatibility for legacy integer PID files.
  - Enhanced `agy-pool status` to display running daemon version (e.g., `PID: 5263 [v0.1.0-alpha8]`) and explicitly warn when the running process is executing outdated disk code (`⚠ Outdated Code`).
  - Added native `agy-pool version` CLI subcommand and fast dispatch.
- **Robust Daemon Cleanup on Exit**:
  - Hardened daemon process exit handlers to directly inspect PID file ownership on shutdown, ensuring reliable PID file cleanup across environments and test runners.

### Fixed
- **Pure AI Generation Metric Tracking (`Hits`)**:
  - Fixed an issue where a long-running proxy daemon instance in memory could retain pre-alpha6 bytecode, causing `gen_count` to stay frozen while quota decreased during user requests.

## [0.1.0-alpha7] - 2026-09-15

### Added
- **Cross-Device Account Pool Backup & Migration (`export` / `import`)**:
  - `agy-pool export`: Dumps all accounts, OAuth refresh tokens, active credential designation, and scheduler configurations to an atomic JSON backup file (strictly enforcing `0600` permissions).
  - `agy-pool import`: Ingests backup files into local pool storage with automatic account deduplication and non-destructive merging (updates existing tokens and appends new accounts).
  - Supports `--replace` to overwrite local pool entirely, and `--skip-existing` to protect existing local tokens.
  - Supports standard input/output streaming (`-`) allowing direct pipeline migration over SSH (`ssh remote agy-pool export - | agy-pool import -`).
- **Zero-Dependency Authenticated Passphrase Encryption**:
  - Implemented standard-library-only authenticated encryption for backup bundles via PBKDF2-HMAC-SHA256 (100,000 rounds) key derivation, HMAC-SHA256 CTR stream cipher, and Encrypt-then-MAC authentication tag verification.
  - Securely encrypts sensitive OAuth tokens with `agy-pool export -e` (or `-p / --password`), preventing plaintext credential leakage when backups are transferred across unsecure media.
  - Automatically identifies encrypted backups on `agy-pool import` and securely prompts for passphrase.
- **Comprehensive Unit Testing**:
  - Added 4 test suites in `tests/test_agy_pool.py` covering cryptographic round-trips, tampering detection, merge/replace conflict handling, and Unix permissions (35 tests total).

## [0.1.0-alpha6] - 2026-09-15

### Added
- **Pure AI Generation Metric Tracking (`Hits`)**:
  - Differentiates between actual model reasoning/generation requests (`streamGenerateContent`, `generateContent`) and lightweight control-plane metadata calls (`listExperiments`, `loadCodeAssist`, `fetchUserInfo`, etc.).
  - Tracks `gen_count` separately from overall `request_count`, displaying pure inference calls under `Hits: <N>` in the dashboard to eliminate confusion and quota ambiguity.
- **Generation-Aware Dynamic Load Balancing**:
  - Generation request scheduler now breaks quota ties using actual AI generation count (`gen_count`) rather than raw request count, ensuring fairer compute balancing.
- **Accurate Status Indicators & Quota Exhaustion Detection**:
  - Automatically identifies depleted quota (`g5_frac <= 0.005` or `gw_frac <= 0.005`) and marks accounts as `[Exhausted]` (or `* Active (Exhausted)` for active compatibility base) instead of misleading `[Ready]`.
  - Accurately reflects temporary rate limits with `[Cooldown]`.
  - Added mobile-optimized 2x2 badge legend: `[* Active] CLI Base Token`, `[Ready] In Rotation Pool`, `[Cooldown] Rate Limited`, `[Exhausted] Quota Depleted`.

## [0.1.0-alpha5] - 2026-09-14

### Added
- **Automatic In-Place Log Rotation (`copytruncate`)**:
  - Implemented zero-dependency automated log rotation preserving open file descriptors across background daemons and child processes.
  - Automatically triggers when active log reaches 5 MB (configurable via `AGY_LOG_MAX_BYTES`), rotating to `agy-pool.log.1` and truncating the active log to cap total disk usage strictly under 10 MB.
  - Added periodic rate-limited size monitoring during proxy requests and at daemon startup.
- **New `log` / `logs` Management CLI Subcommand**:
  - `agy-pool log`: Displays current log path, file size, line count, backup status, and recent log entries.
  - Supports `-n / --lines <N>` to customize output lines.
  - Supports `-f / --follow` for live streaming log output (`tail -f` behavior).
  - Supports `--rotate` to force immediate rotation.
  - Supports `--clear / --clean` to safely truncate the active log and remove backups.

## [0.1.0-alpha4] - 2026-09-14

### Added
- **Security Validation Detection & Automatic Failover**:
  - Automatically identifies Google Cloud Code security challenges (`VALIDATION_REQUIRED` / 403 `Verify your account to continue`) and auth token revocations across both quota probes and active generation requests.
  - Instantly isolates restricted accounts and fails over in-flight requests (<100ms) to other healthy pool accounts before response commitment, preventing client deadlocks.
- **Dedicated `verify` CLI Subcommand**:
  - Added `agy-pool verify [target]` to query the latest Cloud Code security verification URL and launch it directly in the system browser (`termux-open-url`, `xdg-open`, etc.).
- **Visual Restriction & Actionable Diagnostics**:
  - Renders explicit `[⚠ Verify Required]` and `[✖ Auth Error]` status markers in `agy-pool quota` / `agy-pool list`, preventing deceptive 100% quota readings and instructing users on exact recovery commands.

### Fixed & Hardened
- **Quota Probe Error Isolation**: Prevents invalid fallback to `fetchAvailableModels` when accounts are blocked with 403 `VALIDATION_REQUIRED`, eliminating misleading `(Resets N/A)` progress bars.
- **Auto-Selection Isolation**: `switch auto` and generation request selection strictly filter out and deprioritize restricted accounts.
- **Quota Refresh Transaction Isolation**: Separated `REFRESH_PERSIST_FIELDS` from `request_count` and `error_count` to eliminate race conditions between background quota refreshers and concurrent request handlers.

## [0.1.0-alpha3] - 2026-09-14

### Added
- **Comprehensive Automated Test Suite**: Integrated 23 rigorous unit tests in `tests/test_agy_pool.py` covering multi-process file locking, single-flight token refresh, pre-stream failover, and request body framing.
- **Automated CI Workflow**: GitHub Actions workflow running tests across commits and pull requests.

### Fixed & Hardened
- **Process State Concurrency & Atomic Transactions**: Introduced `pool_transaction` with transactional read-modify-write semantics and sidecar file locks, preventing lost updates and data corruption under high concurrent load.
- **Single-Flight Per-Account Token Refresh**: Added fine-grained per-account locks during token refresh to eliminate thundering herd requests to Google OAuth.
- **HTTP/1.1 RFC 7230 Compliant Proxying**: Hardened chunked request body parsing with size and trailer validation; dynamic hop-by-hop header removal derived from `Connection`.
- **Committed Stream Truncation Protection**: Prevents replaying requests to subsequent accounts if a generation stream fails after response headers have already been committed to the client.
- **SQLite Read-Only Session Continuity**: Querying conversation summaries uses strictly read-only connections (`?mode=ro`, `PRAGMA query_only=ON`) with busy timeout to avoid write lock contention with native `agy`.

## [0.1.0-alpha2] - 2026-09-14

### Added
- **Account-Agnostic Workspace Session Continuity (`agy -c`)**:
  - Automatically queries `~/.gemini/antigravity-cli/conversation_summaries.db` to locate the true latest conversation for the current workspace directory (with hierarchical parent-directory walk-up support).
  - Resolves `-c` / `--continue` directly into `--conversation <cid>` when a matching record is available.
  - Detects active process presence locks and warns about parallel use.

## [0.1.0-alpha] - 2026-09-14

### Added
- **Intelligent Quota Load Balancer Gateway**: Zero-dependency reverse proxy daemon (`http://127.0.0.1:8899`) distributing CLI requests across multiple Google accounts.
- **Pre-Stream 429 Failover**: Intercepts HTTP 429 (ResourceExhausted) or recognized quota errors before response commit and retries with a healthy account.
- **Active Account Auto-Promotion**: Promotes succeeding failover accounts as the primary active account to avoid redundant failover overhead on future turns.
- **Token Streaming**: Pass-through of Server-Sent Events (`/v1internal:streamGenerateContent?alt=sse`) using HTTP/1.1 chunked transfer encoding and uncompressed upstream requests.
- **Native User-Agent Preservation**: Preserves an official `antigravity/cli/...` User-Agent while leaving model availability to the native client and upstream service.
- **Process-Level Concurrency Protection**: Uses `fcntl.flock` around pool-state access.
- **Multi-Account OAuth Management**: One-click system browser authentication (`termux-open-url`, `termux-open`, `xdg-open`, `open`) with headless fallback for manual code pasting in SSH/remote environments.
- **Visual Terminal Dashboard**: Cached quota progress bars for Gemini 5-hour, weekly, and third-party models with reset countdown timers (`agy-pool quota` / `agy-pool list`).
- **Direct Native Fallback Mode**: `agy-raw` / `agy-orig` scripts to bypass the gateway proxy whenever direct connection to Google is required.
- **CLI Commands Suite**: Complete control commands for `login`, `import-current`, `list`/`quota`, `switch`, `remove`, `start`, `stop`, `restart`, `status`, and `-v`/`--version`.
- **Packaging & Portability**: Automated Termux/Linux installer (`install.sh`), uninstaller (`uninstall.sh`), and standalone distribution archive.
