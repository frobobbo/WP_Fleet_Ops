# WP FleetOps

WP FleetOps is a combined WordPress client-care and fleet-operations dashboard. It merges the previous WP CarePulse client reporting workflow with WP FleetOps operational health snapshots into one FastAPI application.

## Features

- Site/client registry with SQLite persistence; Unicode path/query text is converted to UTF-8 percent escapes, equivalent escape hex casing is canonicalized, safely encoded hostname/query dots and other unreserved characters normalize to their literal form to prevent duplicate site identities, percent-encoded Unicode hostnames deduplicate with their IDNA/punycode form, Unicode and ASCII fully qualified hostname separators deduplicate after IDNA conversion, and encoded path dots remain escaped to preserve path-segment semantics while keeping request URIs fetchable. Percent-encoded UTF-8 is held to the same non-printing-character safety rules as raw Unicode, and invalid encoded UTF-8 is rejected rather than persisted as an ambiguous request target. Sites can be removed with a `DELETE /sites?url=<url>` call that cascades to all care checks and fleet snapshots.
- Bounded site identifiers (200-character site/client labels and 2,048-character URLs) plus normalized 100-character WordPress version values reject accidental oversized submissions before they can inflate persistent dashboard and report data; account-filtered coverage and history APIs enforce the same client-label boundary. Version labels are trimmed, blank values use the `unknown` sentinel, and non-printing site/client/version labels and URL characters are rejected. Malformed DNS hosts, malformed or unbalanced bracketed IPv6 authorities, malformed percent escapes, percent-encoded controls, empty ports, ambiguous raw-backslash URLs, and legacy numeric IPv4 URLs are also rejected through one stable validation response; semicolon path parameters and explicitly empty query delimiters are preserved; and equivalent expanded and compressed IPv6 host spellings are canonicalized to one tracked endpoint.
- Client care health checks for HTTP status, latency, SSL days remaining, WordPress updates, backup age, and security headers, with domain-level telemetry validation for both HTTP forms and direct integrations. Live-check requests validate client labels before HTTP/TLS probes, so invalid account metadata returns a validation error without contacting the monitored site. Manual checks accept `0` as the explicit unreachable/no-response sentinel while rejecting non-HTTP values from `1` through `99`. Live checks preserve the operator-entered WordPress version, update backlog, and backup age while refreshing network-derived HTTP, TLS, latency, and security-header evidence. Live and count-only checks retain only effective HSTS and clickjacking controls used for security scoring, reject HSTS evidence received over plain HTTP while preserving it after an HTTPS redirect, honor only the first duplicate HSTS field and first duplicate CSP directive as browsers do, reject ambiguous duplicate X-Frame-Options fields and wildcard `frame-ancestors` policies that allow arbitrary framing, accept RFC 6797 quoted HSTS `max-age` values (including escaped ASCII digits) without rewriting captured evidence, reject blank, disabled, or invalid header values, avoid unnecessary cookie and origin-metadata storage, and preserve identity-aware security scores and action alerts so redundant clickjacking headers cannot conceal missing HSTS.
- Fleet operations snapshots for uptime, SSL, pending updates, backup freshness, response time, security headers, and alerts; impossible negative metrics and out-of-range header counts are rejected before scoring or persistence. HTTP forms and direct Python integrations share the signed 64-bit SQLite telemetry limit, rejecting oversized values before persistence; fetched checks reject oversized update/backup metadata before network requests. Direct care integrations also reject `None` for required numeric observations with a field-specific validation error instead of crashing during scoring; the optional header count may remain `None` to use named header evidence.
- Live checks explicitly close both successful and HTTP error responses before the separate certificate probe, including rejected redirect targets and header-processing failures, so failed origins do not retain response connections until garbage collection.
- Atomic combined evidence capture: manual, fetched, and snapshot submissions commit the site, fleet snapshot, and paired care check together, preventing partial observations when persistence fails.
- Fail-closed dashboard and client account rollups at `/api/summary` and `/api/clients`, excluding stale fleet snapshots and care checks from current scores, risk counts, health counts, and critical-alert totals while retaining monitoring-gap visibility. The summary supports account scoping through `?client=<name>` (including `Unassigned`) and returns `404` for unknown accounts instead of silently presenting empty fleet health. It reports paired current-evidence count and coverage alongside independent source freshness, reports stale, invalid-timestamp, and clock-skew evidence separately for both observation types, and returns a null current average when no paired current evidence exists while retaining a labeled observed average. The summary counts sites with current paired evidence as `healthy_sites` (green), `maintenance_sites` (yellow), or `needs_attention` (red); incomplete evidence belongs only in the monitoring-gap count. A red care check counts toward sites needing attention even when the snapshot score is green. Account status, site counts, and priority ordering at `/api/clients` also reconcile each current care check's recorded label and score: scores below 85 warn and below 65 are critical, while existing warning/critical labels are never downgraded by a higher score. This does not rewrite recorded evidence or fleet-score averages, and incomplete paired evidence remains a monitoring gap rather than a current care escalation. Both rollups expose separate latest fleet-snapshot and care-check markers and exclude invalid or future-dated timestamps from aggregate recency markers so clock skew cannot imply a newer trusted observation.
- Fail-closed site inventories at `/api/sites` and `/api/site-directory`, requiring current paired fleet-snapshot and care-check evidence before publishing scores or status, reporting both sources' freshness, and retaining explicitly labeled observations for investigation. Current status reconciles the care check's recorded status and score, so an old green label cannot conceal a corrected score below 85 (warning) or below 65 (critical); existing warning/critical labels are never downgraded by a higher score. Recorded fleet scores and observed status remain unchanged, and incomplete paired evidence stays unknown. Both inventories support account scoping through `?client=<name>` (including `Unassigned`) with unknown accounts returning `404`; `/api/site-directory` additionally includes sites missing their first snapshot and summarizes paired coverage gaps.
- Paired monitoring coverage at `/api/monitoring-coverage`, reporting per-site fleet snapshot and care-check freshness plus the minimum evidence capture needed to restore coverage, so integrations can close gaps without rerunning evidence that is already current; dispatch, daily brief, client update, service review, follow-up, and account agenda APIs route either evidence gap to operators. An empty fleet warns rather than claiming green coverage. Use `?client=<name>` (or `Unassigned`) for an account-scoped audit, with unknown accounts returning `404` instead of an empty healthy result.
- Direct stale-evidence queues at `/api/stale-snapshots` and `/api/stale-care-checks`, distinguishing missing, stale, invalid-timestamp, and clock-skewed observations with operator repair actions, configurable freshness thresholds, and optional account filtering via `?client=<name>` (including `Unassigned`).
- Fail-closed site scorecards at `/api/site-scorecards`, including tracked sites missing their first observation and replacing scores, status, badges, and alert counts with unknown values whenever either the fleet snapshot or paired care check is missing or stale, while retaining labeled observations for investigation. Current availability badges, card status, and next actions reconcile both sources: a successful fleet snapshot cannot conceal a failed, empty, partial, or unresolved-redirect paired homepage response, and either source showing an availability incident makes the card critical. TLS badges, card status, and next actions likewise use the shorter current paired certificate lifetime: seven days or fewer is critical, eight through thirty days warns, and more than thirty days is healthy. Backup badges, card status, and next actions use the older current paired backup age: up to thirty-six hours is fresh, over thirty-six through seventy-two hours warns, and over seventy-two hours is critical, so a fresh fleet backup cannot conceal an overdue care-check backup. Update badges, card status, and next actions use the larger current paired backlog: zero updates is current, one through four warns, and five or more is critical, so a zero fleet backlog cannot conceal pending care-check updates. Performance badges, card status, and next actions use the slower current paired homepage response: up to 750 ms is fast, over 750 through 1,500 ms warns, and over 1,500 ms is slow; performance-only findings keep the card at warning rather than creating a critical incident. Certificate, backup, update, and performance remediation are ranked alongside fleet alerts by severity, with availability incidents taking precedence; incomplete evidence stays unknown rather than creating a current remediation claim. Recorded scores, alert counts, and separately labeled observed badges/status remain unchanged. Use `?client=<name>` (including `Unassigned`) for an account-scoped scorecard set; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed operator watchlist at `/api/site-watchlist`, publishing alerts only from current paired fleet-snapshot and care-check evidence while reporting independent source gaps so incomplete monitoring cannot create a false escalation or a false healthy queue. Current care findings reconcile the recorded status and score: scores below 85 warn and below 65 are critical, while existing warning/critical labels are never downgraded by a higher score. Reconciled care severity drives watchlist inclusion, priority, and next actions without rewriting saved evidence or fleet scores. An empty inventory reports unverified (yellow, 0% coverage), not green. Use `?client=<name>` (including `Unassigned`) for an account-scoped watchlist and coverage summary; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed prioritized action queue at `/api/actions`, publishing alerts only from current paired fleet-snapshot and care-check evidence while reporting independent care-check and snapshot coverage so a suppressed queue cannot be mistaken for fleet health. Use `?client=<name>` (including `Unassigned`) for an account-scoped queue and coverage summary; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed critical incident feed at `/api/incidents`, keeping stale alerts out of current escalations while surfacing missing or stale paired fleet-snapshot and care-check evidence. Use `?client=<name>` (including `Unassigned`) for an account-scoped incident and coverage view; unknown accounts return `404` instead of an empty healthy result.
- Coverage-aware client escalation feed at `/api/client-escalations`, grouping only critical incidents backed by current paired evidence while returning snapshot and care-check gaps separately so an empty escalation list cannot imply complete monitoring. Affected-site counts use distinct registered URLs, not display names: same-name endpoints count separately, while several critical incidents on one endpoint still count as one affected site. Account recency markers compare actual UTC instants across SQLite and offset-bearing ISO timestamps while preserving the original recorded timestamp text. Use `?client=<name>` (including `Unassigned`) to scope incidents, affected-site counts, and monitoring gaps to one registered account; unknown accounts return `404`, invalid filters return `422`, and omitting the filter retains the full-fleet view. The response includes the normalized `client` filter (`null` for the full fleet). Filtering shares the existing single evidence snapshot and evaluation clock; this is account scoping, not an authentication or tenant-authorization boundary. Account grouping, incident details, and saved evidence are unchanged.
- Fail-closed client workload at `/api/client-workload`, keeping current fleet actions separate from account-grouped paired snapshot and care-check evidence gaps. Use `?client=<name>` (including `Unassigned`) to scope actions, monitoring gaps, counts, status, and coverage to one registered account; unknown accounts return `404`, invalid filters return `422`, and omitting the filter retains the full-fleet view. The response includes the normalized `client` filter (`null` for the full fleet). Filtering shares the existing single evidence snapshot and evaluation clock; this is account scoping, not an authentication or tenant-authorization boundary.
- Fail-closed action matrix at `/api/action-matrix`, grouping current dispatch work by client and registered site URL while listing paired monitoring gaps separately. Same-name endpoints retain separate rows, scores, severity counts, and remediation guidance; multiple actions on one endpoint remain grouped, and affected-site totals count distinct URLs rather than display names. Account recency markers compare actual UTC instants across SQLite and offset-bearing ISO timestamps while preserving the original recorded timestamp text.
- Paired-evidence management KPIs at `/api/operations-kpis`, warning when either fleet snapshots or care checks are incomplete or when no sites are registered, returning a null current average instead of a false perfect score when no paired evidence is current, retaining a labeled observed average for investigation, and recommending the next evidence-restoration or first-site onboarding step. Current status and green/yellow/red site counts reuse the paired summary decisions, so corrected care scores, retained warning/critical labels, fleet alerts, or one low-scoring fleet site cannot be concealed by a healthy average or an empty fleet-action queue. Recommended focus uses the current watchlist when paired risk has no fleet action, with critical findings taking precedence over scheduled work; saved evidence, fleet-score averages, and action counts remain unchanged.
- Fail-closed remediation plan at `/api/remediation-plan`, routing missing, stale, invalid, and future-dated snapshot or care-check evidence into a dedicated monitoring bucket instead of returning an empty operator plan.
- Coverage-aware site and client priorities at `/api/site-priorities` and `/api/client-priorities`, publishing risk only when both the fleet snapshot and paired care check are current while reporting independent snapshot/care-check gaps so an empty dispatch queue cannot be mistaken for complete evidence. Account recency markers compare actual UTC instants across SQLite and offset-bearing ISO timestamps while preserving the original recorded timestamp text.
- Fail-closed site trends at `/api/site-trends`, including tracked sites missing their first observation and suppressing score deltas and trend labels whenever either the fleet snapshot or paired care check is missing or stale, while retaining labeled observations for investigation. An empty fleet reports unverified (yellow, 0% evidence), not healthy. Use `?client=<name>` (including `Unassigned`) for an account-scoped trend set; unknown accounts return `404`, and the history limit is applied after account scoping so another client's activity cannot hide the requested comparison.
- Fail-closed client digests at `/api/client-digest`, suppressing nested site health claims when either the fleet snapshot or paired care check is stale or missing, while retaining labeled observations and surfacing account-level evidence-restoration steps. Current site statuses reconcile fleet alerts and scores with each care check's recorded label and score, and digest account statuses cannot downgrade the paired risk reported by `/api/clients`; corrected care scores below 85 warn and below 65 are critical without rewriting saved scores, labels, or history. Incomplete paired evidence remains unknown rather than a current care escalation.
- Client-facing updates at `/api/client-update-briefs` reuse paired client-digest status and count only green paired sites as healthy, so a healthy fleet average or an empty fleet-action queue cannot conceal current care risk. When no immediate fleet action exists, critical watchlist findings take precedence over scheduled work; warnings also receive a watchlist next step instead of a normal-monitoring message. Incomplete evidence remains a monitoring gap, and saved evidence, fleet-score averages, and action counts are unchanged.
- Client check-ins at `/api/client-service-reviews`, `/api/client-follow-ups`, and `/api/account-agenda` preserve paired account risk when routing reviews: red accounts require urgent, same-day phone follow-up and an incident-response agenda; yellow accounts require scheduled ticket follow-up rather than routine email, even with a healthy fleet average and no fleet actions. Incomplete paired evidence remains scheduled monitoring restoration, not a current incident. Escalating a check-in does not invent maintenance actions or create approval packets when no open work exists.
- Operator dispatch at `/api/dispatch-summary` and `/api/daily-ops-brief` preserves paired site risk even when the fleet-action queue is empty: current critical care findings require immediate follow-up and outrank scheduled fleet work, while current warnings receive a scheduled watchlist next step instead of normal monitoring. Real immediate fleet actions retain precedence. Daily headlines retain the highest current severity even alongside scheduled work or another site's monitoring gap; stale or incomplete paired findings remain monitoring restoration. Saved evidence and actual action counts are unchanged.
- Fail-closed availability inventory at `/api/availability`, publishing reachability and `current_http_status` only when both the fleet snapshot and paired care check are current; `last_observed_http_status` remains labeled as historical evidence for investigating unknown sites (`0` means no HTTP response). Use `?client=<name>` (including `Unassigned`) for an account-scoped availability and evidence view; unknown accounts return `404` instead of an empty available result.
- Fail-closed SLA breach queue at `/api/sla-breaches`, publishing target misses only when both the fleet snapshot and paired care check are current while retaining labeled observations for investigation. Availability breaches reconcile both sources: a failed, empty, partial, or unresolved-redirect homepage response cannot be concealed by a successful fleet snapshot. TLS breaches likewise use the shorter observed certificate lifetime for both severity and reported days remaining, so a longer fleet expiry cannot conceal a near-expiry or expired paired care certificate. Backup breaches use the older observed backup age, so a fresh fleet value cannot conceal an overdue paired care backup; the 72-hour boundary remains compliant. Response-time breaches use the slower observed homepage latency, so a fast fleet value cannot conceal a slow paired care check; the 1,500 ms boundary remains compliant. Stale paired failures remain historical observations, not current escalations. Use `?client=<name>` (including `Unassigned`) for an account-scoped breach queue and evidence summary; unknown accounts return `404` instead of an empty compliant result.
- Fail-closed backup inventory at `/api/backups`, publishing backup age only when both the fleet snapshot and paired care check are current while retaining labeled observations for investigation. Status, ordering, and oldest-backup totals use the older current observation, so a fresh fleet snapshot cannot conceal an overdue paired care backup. The 36-hour fresh and 72-hour warning boundaries remain inclusive. `last_observed_backup_age_hours` retains the fleet value and `last_observed_care_backup_age_hours` exposes the separate care value, including when incomplete evidence suppresses current backup claims. An empty fleet reports unverified (yellow, 0% evidence), not fresh. Use `?client=<name>` (including `Unassigned`) for an account-scoped backup and evidence view; unknown accounts return `404` instead of an empty fresh result.
- Fail-closed client backup remediation at `/api/backup-remediation`, keeping current backup risk separate from incomplete paired fleet-snapshot and care-check evidence. Status, urgency ordering, and account oldest-backup totals use the older current observation, so a fresh fleet snapshot cannot conceal an overdue paired care backup. The 36-hour fresh and 72-hour warning boundaries remain inclusive, and separate `last_observed_backup_age_hours` and `last_observed_care_backup_age_hours` fields retain each source in remediation rows even when incomplete monitoring suppresses current backup claims. Use `?client=<name>` (including `Unassigned`) for an account-scoped remediation queue and coverage summary; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed restore-drill queue at `/api/restore-drill-queue`, publishing backup recovery priorities only when both the fleet snapshot and paired care check are current while retaining labeled observations for investigation. Priorities, urgency ordering, and queue totals use the older current backup observation, so a fresh fleet value cannot conceal an overdue paired care backup. Backups up to 24 hours old remain routine, over 24 through 72 hours enter watch, over 72 through 168 hours are high priority, and over 168 hours are urgent. Separate `last_observed_backup_age_hours` and `last_observed_care_backup_age_hours` fields retain the underlying evidence even when incomplete monitoring suppresses current recovery claims. An empty inventory reports unverified (yellow, 0% evidence), not recovery-ready. Use `?client=<name>` (including `Unassigned`) for an account-scoped queue and evidence summary; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed certificate inventory at `/api/certificates`, publishing expiry only from current paired fleet-snapshot and care-check evidence, retaining labeled observations for investigation, and reporting independent evidence gaps. Status, ordering, and minimum lifetime use the shorter current observation, so a long fleet expiry cannot conceal a near-expiry or expired paired care certificate. The 7-day critical and 30-day warning boundaries remain inclusive. `last_observed_ssl_days_remaining` retains the fleet value and `last_observed_care_ssl_days_remaining` exposes the separate care value, including when incomplete evidence suppresses current expiry claims. An empty inventory reports unverified (yellow, 0% evidence), not healthy. Use `?client=<name>` (including `Unassigned`) for an account-scoped certificate and evidence view; unknown accounts return `404` instead of an empty healthy result.
- Fail-closed certificate renewal calendar at `/api/certificate-renewal-calendar`, scheduling only current expiry evidence while surfacing monitoring gaps as unknown. Renewal windows, urgency ordering, and queue totals use the shorter current paired fleet-snapshot/care-check lifetime, so a long fleet expiry cannot hide an expired or near-expiry care certificate. Zero days is overdue, one through seven days requires immediate renewal, and eight through thirty days is scheduled; certificates above thirty days stay out of the renewal queue. Separate `last_observed_ssl_days_remaining` and `last_observed_care_ssl_days_remaining` fields retain the underlying evidence even when incomplete monitoring suppresses current expiry. An empty inventory reports unverified (yellow, 0% evidence), not healthy.
- Fail-closed update inventory at `/api/updates`, publishing WordPress backlogs only from current paired fleet-snapshot and care-check evidence, retaining labeled observations for investigation, and reporting independent evidence gaps. Status, ordering, and backlog totals use the larger current observation, so a zero fleet backlog cannot conceal pending updates in the paired care check. Zero updates remains current, one through four warns, and five or more is critical. `last_observed_pending_updates` retains the fleet value and `last_observed_care_pending_updates` exposes the separate care value, including when incomplete evidence suppresses current backlog claims. An empty inventory reports unverified (yellow, 0% evidence), not current. Use `?client=<name>` (including `Unassigned`) for an account-scoped update and evidence view; unknown accounts return `404` instead of an empty current result.
- Fail-closed security inventory at `/api/security`, publishing header coverage only from current paired fleet-snapshot and care-check evidence, retaining labeled observations for investigation, and reporting independent evidence gaps. An empty inventory reports unverified (yellow, 0% evidence), not covered. Use `?client=<name>` (including `Unassigned`) for an account-scoped security and evidence view; unknown accounts return `404` instead of an empty covered result. Plain-HTTP count-only snapshots cannot be labeled covered because browsers ignore HSTS received over HTTP; the inventory and scorecards instead direct operators to restore HTTPS first.
- Fail-closed performance inventory at `/api/performance`, publishing response times only from current paired fleet-snapshot and care-check evidence, retaining labeled observations for investigation, and reporting independent evidence gaps. Status, ordering, and aggregate latency use the slower current observation, so a fast fleet snapshot cannot conceal a slow paired care check. The 750 ms fast and 1,500 ms warning boundaries remain inclusive. `last_observed_response_ms` retains the fleet value and `last_observed_care_latency_ms` exposes the separate care value, including when incomplete evidence suppresses current performance claims. An empty inventory reports unverified (yellow, 0% evidence), not fast. Use `?client=<name>` (including `Unassigned`) for an account-scoped performance and evidence view; unknown accounts return `404` instead of an empty fast result.
- Fail-closed risk register at `/api/risk-register`, publishing risks only from current paired fleet-snapshot and care-check evidence while exposing independent source gaps. Availability risks reconcile both sources: a successful fleet snapshot cannot conceal a failed, empty, partial, or unresolved-redirect paired homepage response. Either source showing an availability incident raises a critical availability risk without rewriting recorded evidence or scores. TLS risks likewise use the shorter current paired certificate lifetime, so a longer fleet expiry cannot conceal a near-expiry or expired care certificate: seven days or fewer is critical, eight through thirty days warns, and more than thirty days stays out of the renewal risk category. Backup risks use the older current paired backup age, so a fresh fleet value cannot conceal an overdue care backup: up to thirty-six hours stays out of the backup risk category, over thirty-six through seventy-two hours warns, and over seventy-two hours is critical. Update risks use the larger current paired backlog, so a zero or smaller fleet value cannot conceal care-check updates: zero stays out of the update risk category, one through four warns, and five or more is critical. Performance risks use the slower current paired homepage response, so a fast fleet value cannot conceal a slow care check: up to 750 ms stays out of the performance risk category, over 750 through 2,500 ms warns, and over 2,500 ms is critical. Security risks use the same transport-aware classifier as `/api/security`: plain-HTTP sites cannot be risk-free even when all three monitored headers are counted, and remediation directs operators to enable HTTPS before relying on HSTS; zero or one header remains critical and two or three over HTTP warns. Reconciliation preserves recorded evidence and scores. Incomplete paired evidence remains a monitoring gap rather than a current risk. An empty inventory reports unverified (yellow, 0% evidence), not risk-free.
- Fail-closed executive account risk rollups at `/api/executive-risks`, `/api/fleet-brief`, and `/api/operator-handoff`, excluding stale critical scores and incidents while escalating incomplete paired fleet-snapshot and care-check evidence. Account risk levels and critical-site counts reuse the paired-evidence decisions at `/api/clients`, so corrected care scores, retained warning/critical labels, or one low-scoring fleet site cannot be concealed by a healthy account average or an empty fleet-alert queue. Fleet briefs and handoffs retain elevated account warnings even when no fleet action exists; saved evidence, fleet-score averages, and action counts are unchanged.
- Fail-closed maintenance views at `/api/maintenance-windows` and `/api/maintenance-calendar`, scheduling only work backed by current paired fleet-snapshot and care-check evidence while reporting independent source gaps. Availability planning requires both fleet uptime and a usable paired homepage response, so a successful snapshot cannot conceal a failed, empty, partial, or unresolved-redirect care response; either source showing an availability incident requires immediate supervised maintenance. Update planning uses the larger current paired backlog, so a zero or smaller fleet value cannot conceal care-check updates: one through four updates requires a scheduled window, while five or more requires immediate supervised maintenance. TLS planning likewise uses the shorter current paired certificate lifetime, so a long fleet expiry cannot conceal an expired or near-expiry care certificate: eight through thirty days requires scheduled renewal, while seven days or fewer requires immediate supervised maintenance. Backup planning uses the older current paired backup age, so a fresh fleet value cannot conceal an overdue care-check backup: over thirty-six through seventy-two hours requires scheduled verification, while over seventy-two hours requires immediate supervised maintenance. Performance planning uses the slower current paired homepage response, so a fast fleet value cannot conceal a slow care check: over 750 ms requires scheduled tuning, while exactly 750 ms remains clear; latency alone does not trigger immediate maintenance. Security planning uses the same transport-aware classifier as `/api/security`, so a plain-HTTP site still requires a scheduled HTTPS-enablement window even when all three monitored headers are counted; HTTPS sites with all three headers remain clear. Security-only work does not trigger immediate maintenance. Reconciliation does not rewrite the recorded fleet evidence or its score. An empty inventory reports unverified (yellow, 0% evidence), not maintenance-clear.
- Fail-closed fleet objectives at `/api/slo`, counting only current paired fleet-snapshot and care-check evidence while treating either missing or stale source as an objective miss and reporting independent source gaps. Availability requires both fleet uptime and a usable paired homepage response, so failed, empty, partial, or unresolved-redirect responses cannot be concealed by a successful snapshot. TLS compliance likewise requires both current observations to show at least 14 days remaining, so a longer fleet expiry cannot conceal an expired or near-expiry paired care certificate. Backup compliance requires both current observations to show a backup no older than 72 hours, so a fresh fleet value cannot conceal an overdue paired care backup. Performance compliance requires both current observations to show a homepage response no slower than 1,500 ms, so a fast fleet value cannot conceal a slow paired care check. Use `?client=<name>` (including `Unassigned`) to scope both the denominator and evidence to one account; unknown accounts return `404`.
- Fail-closed combined reports at `/report` and `/api/report`, publishing health claims only for sites with current paired care-check and fleet-snapshot evidence, listing monitoring gaps separately, and exposing the highest current risk in the structured report status. Use `?client=<name>` (including `Unassigned`) to scope both report sections, evidence gaps, counts, and status to one account; unknown accounts return `404`, invalid filters return `422`, and omitting the filter preserves the full-fleet export. The structured response includes the normalized `client` filter (`null` for the full fleet). Client-scoped Markdown exports begin with an escaped `Client:` label so copied reports retain their account identity even when no current observations exist; unfiltered report text keeps its existing format. This is export scoping, not an authentication or tenant-authorization boundary. Overall status and both report sections reconcile each current care check's recorded label and score: scores below 85 warn and below 65 are critical, while existing warning/critical labels are never downgraded by a higher score. This preserves recorded scores and history, and incomplete paired evidence remains a monitoring gap rather than a current care escalation.
- Fail-closed combined dashboard at `/`, excluding stale fleet and care observations from headline and table-row health claims while retaining clearly labeled observed values for investigation, surfacing the exact missing or stale side of incomplete paired evidence, exposing the deployed revision for release correlation, plus Markdown reports at `/report`. The navigation badge uses the same paired summary: current critical findings outrank monitoring gaps, current warnings prevent a green badge, and an empty inventory displays `No sites tracked` rather than `Monitoring current`. Current care status and score colors reconcile the recorded label and score without downgrading existing warnings or critical findings; fleet score colors honor the worst current paired care finding, fleet alert, or fleet score. Saved scores, labels, and history remain unchanged, and incomplete paired evidence keeps its historical presentation.
- Self-contained dashboard assets, a restrictive Content Security Policy, same-origin opener/resource isolation, disabled legacy cross-domain policies, and suppressed application-server banners avoid third-party font/CDN requests, cross-origin embedding, and unnecessary runtime fingerprinting of the internal operations UI.
- Conditional gzip compression reduces transfer size for growing fleet inventories and reports while leaving small health probes uncompressed.
- Header-only dashboard monitoring at `HEAD /` runs the same template rendering and site-preparation validation as `GET /`, returning matching status and headers without a response body. Empty and populated dashboards remain read-only, invalid or unknown site selections retain their `422`/`404` responses, and write methods remain unsupported.
- Readiness checks at `/ready` verify both SQLite reads and a rolled-back no-op write transaction, preventing read-only or mis-mounted data volumes from receiving traffic; all three counters are read inside that same write transaction so a concurrent observation cannot produce mixed site/check/snapshot totals. Database-lock waits are bounded below the Kubernetes probe timeout so abandoned checks cannot accumulate blocked worker threads. Both `/health` and `/ready` also accept HEAD requests for header-only monitors, using the same handlers, status codes, and response headers as GET, including readiness `503` responses when SQLite is unavailable. HEAD does not bypass readiness checks or add persistent observations; liveness remains independent of database readiness.
- SQLite connections close explicitly after initialization and every store operation, including connection-setup, read, write, and commit failures, rather than waiting for garbage collection; successful writes still commit and failed writes roll back before cleanup. Requests that exhaust SQLite lock waits return `503` with `Retry-After: 1` and a generic retry message instead of a generic server failure; classification uses SQLite result codes (including extended busy/locked codes), not error text. Other database faults retain their server-error behavior, and `/ready` keeps its structured unavailable response.
- Latest dashboard and care-check inventories seek one observation per registered site through the existing history indexes rather than scanning all retained observations. Trend history likewise seeks only the two newest snapshots per matching site before applying its global limit, preserving account scoping even when another account has newer activity. Selection still uses insertion order, preserves independent evidence gaps and existing row ordering, and does not modify saved data or freshness decisions.
- Container image and Helm chart for Kubernetes deployment.

## Local development

```bash
uv sync --dev
uv run pytest -q
uv run uvicorn wp_fleet_ops.main:app --host 127.0.0.1 --port 8000
```

Environment variables:

- `WP_FLEET_OPS_DATA_DIR`: directory for SQLite data, defaults to `./data` locally and `/data` in the container.
- `WP_FLEET_OPS_DB`: explicit SQLite database path.
- `WP_FLEET_OPS_REVISION`: deployed Git revision reported by `/health` and `/ready`; defaults to `unknown`.
- `PORT`: used by the console script runner.

Readiness failures at `GET /ready` and `HEAD /ready` include `Retry-After: 1`
when SQLite identifies transient busy or locked contention, including extended
result codes. Other database failures still return the generic `503` unavailable
response without implying a short retry will fix corruption or a read-only volume.
Successful readiness and liveness responses do not include retry guidance, and
the probes do not expose database error details or save observations.

The backup-remediation feed at `/api/backup-remediation` reports an empty fleet
as unverified (`yellow`, 0% backup evidence), not healthy. This also applies after
the last site is removed. Counts and the client list remain empty rather than
inventing backup failures or monitoring gaps; unknown account filters still
return `404`. Populated-fleet priorities and evidence rules are unchanged.

### Dashboard observation forms

Every care-check and fleet-snapshot field has a unique ID and a matching visible
label, including the uptime checkbox. Care and snapshot IDs are separate so shared
field names do not produce ambiguous targets. Field names, validation limits,
and the manual/live submission actions are unchanged. The WordPress
version defaults to `unknown`, matching the server, rather than recording a
sample version as observed metadata. Manual and live checks retain an explicitly
entered version; a live HTTP/TLS check does not automatically detect it.

The care-check, fleet-snapshot, and client-report forms also use their visible
headings as accessible names, so screen-reader form navigation can distinguish
data entry from report export. Each name resolves to one unique heading; the
report form is still omitted for an empty registry. This does not add keyboard
stops or change controls, validation, submission actions, or saved evidence.

Both client fields suggest existing accounts through a shared, sorted, deduplicated
list from the site registry, including accounts without observations and
**Unassigned**. Suggestions are optional: operators can still type a new account
or leave the client blank. Labels are HTML-escaped, no third-party requests or
scripts are needed, and browsers without suggestions retain ordinary text fields.
The list is omitted for an empty registry; it does not change saved client names,
form actions, validation, or health decisions.

Both URL fields also suggest registered site URLs through one shared list,
including sites without observations. Suggestions carry the site's name and
client (or **Unassigned**) to help distinguish endpoints; URLs and labels are
HTML-escaped. Operators can still enter a new URL, and browsers without datalist
support retain ordinary inputs. The list is omitted for an empty registry and
does not autofill or change site names, clients, validation, or saved evidence.

Both URL fields let the shared server normalizer handle scheme-less addresses
(defaulting to HTTPS), uppercase schemes, and internationalized addresses. They
use text inputs with a URL keyboard hint instead of browser-only absolute-URL
and case-sensitive pattern constraints that could reject valid server input.
Visible, screen-reader-associated help explains the HTTPS default. Required
fields, length limits, registry suggestions, and server-side URL safety checks
are unchanged; unsupported schemes and malformed addresses remain rejected.

Each monitoring gap offers **Prepare observation**, opening the relevant form
with that registered site's name, URL, and client already filled in. A snapshot-only
gap opens the snapshot form; a care or combined gap opens the care form. Both
forms retain editable identity fields, unchanged measurement defaults, and explicit
submission buttons: preparation does not copy historical telemetry, run probes,
or save evidence. **Clear selection** restores blank identity fields. Integrations
can use `/?site=<registered URL>`; the URL is normalized, unknown sites return
`404`, and invalid URLs return `422`. This is form preparation, not dashboard
filtering or an authentication/tenant-authorization boundary.

Monitoring-gap preparation links include the site URL in their accessible names,
so same-name sites remain distinguishable in screen-reader link navigation.
The preparation confirmation also displays the exact registered URL as escaped,
wrapping text, not an external link. This distinguishes endpoints even when both
site name and account match, without running probes or changing saved evidence.

The **Prepare observation** selector also lists every registered site, including
sites with current evidence, so routine refreshes do not require retyping names,
URLs, or accounts. Each option includes the site name, account (or **Unassigned**),
and URL to distinguish same-name sites. The labeled GET form requires an explicit
choice, preserves the selected site after preparation, and is omitted for an
empty registry. Like the gap shortcuts, it only prepares editable identity fields;
it does not copy measurements, run checks, or save evidence.

The picker offers **Prepare care check** and **Prepare fleet snapshot** so
operators can jump straight to the form they need without scrolling past the
other one. Both use the same read-only GET preparation and fill identity in both
forms; the default destination remains the care-check form. The selected site is
still required, and measurements must be verified and explicitly submitted.

Each fleet-table row offers **Prepare snapshot**, and each care-table row offers
**Prepare care check**, opening the matching form with that site's registered
identity. These underlined, same-origin links remain available for historical
observations. Accessible names include the site name and URL to distinguish
same-name sites. Like the picker, they do not copy old measurements, contact the
monitored site, or save evidence; operators must verify measurements and submit
explicitly. Empty tables do not show preparation shortcuts.

Each observed row also offers **Snapshot history (JSON)** or **Care history
(JSON)**, opening the matching site's saved evidence through the existing
paginated history API. These underlined, same-origin links include the exact
site URL as one encoded query parameter, and their accessible names distinguish
same-name sites. They remain available for historical observations without
claiming current health, running probes, or changing saved evidence. Empty
tables and registry-only sites do not show observation-history shortcuts.

Preparing a registered site also selects its account in the client-report form,
including **Unassigned**, so the report export starts on the same account as the
observation forms. Operators can still choose another account before opening or
downloading a report. The unprepared dashboard keeps its existing first-account
default; preparing a site neither opens a report nor changes saved evidence.

The same selector offers **Open client JSON report**, opening `/api/report` for
the chosen account with structured counts, paired-evidence status, monitoring
gaps, and report text. It preserves special characters and **Unassigned**, uses
an explicit same-origin GET without scripts, and does not run checks or save
observations. Markdown opening and downloading remain available. Incomplete
monitoring remains a gap, not current health; account scoping is not an
authentication or tenant-authorization boundary.

Use **Download client JSON report** to save the selected account's structured
report as `wp-fleetops-client-report.json`, or **Download combined JSON report**
to save the full fleet as `wp-fleetops-report.json`. Integrations can use
`/api/report?download=true` with an optional `client` filter. The JSON payload,
account validation, and paired-evidence gates are the same as the inline API;
downloads do not run site checks or change saved evidence. Fixed filenames keep
account labels out of response headers. Errors are not attachments, and omitting
`download` or setting it to `false` retains the existing inline response.

Structured reports also include `revision`, matching the deployed source label
reported by `/health` and `/ready`. This stays in both inline and downloaded JSON
for full-fleet and client-scoped exports, so saved reports can be correlated with
a release. It uses `WP_FLEET_OPS_REVISION` (or `unknown` when unset or blank), not
a new database observation or an independently verified source attestation.
Markdown report text, account validation, and evidence-freshness decisions are
unchanged.

Structured reports include a `monitoring_gaps` array so integrations do not have
to parse Markdown to identify excluded sites. Each row includes `name`, `url`,
`client` (including **Unassigned**), independent `snapshot_freshness` and
`care_check_freshness` labels, and `latest_snapshot_at` / `latest_care_check_at`.
These are recorded diagnostic timestamps, not trusted current observations:
missing sources use `null`, while stale, invalid, or future-dated values remain
visible alongside their freshness labels. Imported non-text timestamp values
are represented as diagnostic text, not decoded or accepted as valid times.
Rows use the same account scope,
evaluation time, and deterministic account/name/URL order as the Markdown gaps;
`monitoring_gap_count` equals the array length. Empty fleets and fully current
inventories return `[]` without changing their existing health decisions.
Inline and downloaded JSON include the same details; exports remain read-only.

Markdown and structured reports read the registry, latest fleet snapshots, and
latest care checks in one short SQLite read transaction. The dashboard (GET and
HEAD `/`) uses the same reader for its headline, observation tables, monitoring
gaps, account choices, and prepared site identity. `/api/summary` also uses this
reader for both full-fleet and client-scoped rollups, keeping its site counts,
paired coverage, and health decisions on the same database state.
`/api/monitoring-coverage` uses that reader too, keeping its source ages, paired
coverage counts, and minimum capture guidance on the same registry and evidence.
The `/api/sites` and `/api/site-directory` inventories also share that reader,
keeping site identity, account scope, paired health, and directory gap counts
consistent when observations or registrations change during a request.
`/api/clients` reads its account registry and paired observations from the same
snapshot too, keeping account membership, health counts, priority ordering, and
coverage totals consistent during concurrent captures, reassignments, or removals.
`/api/actions` uses that same snapshot for account scope, paired coverage, and
prioritized alerts, so a concurrent capture cannot mix new care evidence with
an older fleet read, and account changes cannot mislabel queued work.
`/api/site-watchlist` also shares that reader for account scope, coverage counts,
paired severity, and next actions, preventing a concurrent capture, reassignment,
or removal from inventing attention sites or mixing account identities.
`/api/availability` uses it for the registered site set, paired reachability, and
coverage counts too, so a concurrent observation or account change cannot split
availability decisions across different database states.
`/api/backups` also shares that snapshot for account membership, paired backup
ages, status, next actions, and coverage totals, preventing concurrent captures,
reassignments, or removals from mixing different inventory states.
`/api/certificates` uses the same reader for account membership, paired certificate
lifetimes, status, renewal guidance, and coverage totals, so concurrent captures,
reassignments, or removals cannot mix certificate inventory states.
`/api/updates` also shares that snapshot for account membership, paired update
backlogs, remediation guidance, and coverage totals, preventing concurrent
captures, reassignments, or removals from mixing update inventory states.
`/api/performance` uses the same reader for account membership, paired response
times, status, tuning guidance, and coverage totals, so concurrent captures,
reassignments, or removals cannot mix performance inventory states.
`/api/security` also shares that snapshot for account membership, header evidence,
remediation guidance, and paired coverage totals, preventing concurrent captures,
reassignments, or removals from mixing security inventory states.
`/api/sla-breaches` uses the same reader for account membership, paired target
observations, breach severity, and coverage totals, so concurrent captures,
reassignments, or removals cannot mix SLA inventory states.
`/api/slo` also shares that snapshot for account membership, objective evidence,
compliance denominators, and paired coverage, preventing concurrent captures,
reassignments, or removals from mixing objective states.
`/api/risk-register` uses the same reader for account membership, paired risk
categories, affected-site identities, and coverage totals, so concurrent captures,
reassignments, or removals cannot mix risk-register states.
`/api/maintenance-windows` and `/api/maintenance-calendar` also share that snapshot
for account scope, paired maintenance reasons, urgency, and coverage totals,
preventing concurrent captures or registry changes from inventing or hiding work.
`/api/backup-remediation` also shares that snapshot for account grouping, paired
backup ages, remediation priorities, and coverage totals, so concurrent captures,
reassignments, or removals cannot mix different backup-remediation states.
`/api/restore-drill-queue` uses the same reader for account membership, paired
backup ages, restore priorities, and coverage totals, preventing concurrent
captures or registry changes from inventing or hiding restore-drill work.
`/api/certificate-renewal-calendar` also shares that snapshot for account scope,
paired certificate lifetimes, renewal windows, and coverage totals, so concurrent
captures, reassignments, or removals cannot invent renewals or hide expiry work.
The `/api/stale-snapshots` and `/api/stale-care-checks` queues also use this reader
for registry scope, latest observations, and freshness totals, so concurrent
captures, account changes, or removals cannot invent or hide evidence gaps.
`/api/site-scorecards` also uses this reader for account scope, paired badges,
current and observed scores, next actions, and coverage totals, so concurrent
captures or registry changes cannot invent or hide scorecard risks or gaps.
`/api/site-priorities` and `/api/client-priorities` also share that snapshot for
account membership, paired dispatch evidence, priority rankings, and coverage
totals, preventing concurrent captures or registry changes from mixing queues.
`/api/incidents` also shares that snapshot for critical incidents, account scope,
monitoring-gap details, and coverage totals. Incident filtering and coverage use
one evaluation time, so evidence crossing the freshness boundary cannot be both
current and stale within the same response. Concurrent captures, reassignments,
or removals cannot contradict the returned incident and monitoring inventories.
A concurrent capture, account change, or site removal cannot split those reads
across different database states. `/api/action-matrix` also reads its registry,
paired dispatch actions, and monitoring-gap groups from this same snapshot, using
one evaluation time for action eligibility, coverage, and `generated_at`. This
prevents concurrent observations or account changes from contradicting dispatch
counts and coverage, and keeps freshness-boundary evidence from being both current
and stale in one response. `/api/client-escalations` likewise shares this reader
and one evaluation time for critical incident grouping, account identity,
monitoring gaps, and `generated_at`, so concurrent captures, reassignments, or
removals cannot mix escalation and coverage states or classify freshness-boundary
evidence as both current and stale. `/api/client-workload` likewise uses the same
snapshot and evaluation time for grouped actions, account identities, monitoring
gaps, coverage totals, and `generated_at`, so concurrent captures or registry
changes cannot contradict workload and coverage or split freshness decisions.
The WAL reader does not reserve the writer
lock and closes before calculating results, generating reports, or rendering
templates; the next request sees newly committed evidence.
Account scoping, freshness rules, export formats, and saved observations are
unchanged.

History pagination at `/api/snapshot-history`, `/api/care-check-history`, and
`/api/site-snapshot-history` reads its count, clamped offset, and rows in one short
SQLite read transaction. A concurrent capture, account reassignment, or site
removal cannot make result ranges, totals, navigation, and returned evidence
disagree within a response. The next request sees the committed change; account
filters, newest-first ordering, response formats, and saved evidence are unchanged.

Site trends at `/api/site-trends` also read the registry, latest fleet snapshots,
latest care checks, and bounded comparison history in one short SQLite read
transaction. Concurrent captures, account changes, or removals cannot mix site
membership, paired freshness, score comparisons, or coverage totals within a
response. Latest-only backfill for sites omitted by the history limit uses that
same state. The reader closes before trend calculation, permits concurrent WAL
writers, and the next request sees committed changes. Account scoping, history
limits, freshness rules, response formats, and saved observations are unchanged.

Structured gaps also include `snapshot_age_hours` and `care_check_age_hours`,
using the same UTC evaluation time and one-decimal-hour rounding as
`/api/monitoring-coverage`. Missing or invalid source times use `null`;
future-dated sources retain negative diagnostic ages and the `clock_skew` label.
Ages describe both sources, including a current source whose partner is
incomplete. Rounded ages do not determine freshness: a source just beyond the
168-hour boundary remains stale even if its displayed age rounds to `168.0`.
These fields do not change Markdown text, run checks, or save observations.

Each structured gap also includes `recommended_action`, using the same minimal
capture guidance as `/api/monitoring-coverage`. Markdown gaps include that action
too: if one source is still current, only the missing or noncurrent source needs
recapturing; if both need evidence, the guidance requests both and distinguishes
initial captures from refreshes. Both sources must still be current before site
health is published. Report generation does not run checks or save observations.

Numeric observation controls advertise the same nonnegative ranges as server
validation. Latency, certificate lifetime, update counts, and backup age use the
shared signed 64-bit SQLite maximum; HTTP status keeps its 0–599 bounds and
security-header counts keep their 0–3 bounds. Defaults and submission actions
are unchanged. Browser constraints are an input aid, not a replacement for exact
server-side integer and domain validation (including rejecting HTTP values 1–99).

The fleet snapshot's five numeric controls also require a value in the browser.
Clearing a measurement therefore prompts the operator to enter it instead of
silently submitting a blank that the server replaces with a default. Explicit
zero values remain valid, including zero updates and zero recorded headers.
Pre-filled defaults, range limits, the uptime checkbox, and server/API defaults
are unchanged. This is a form-entry safeguard, not a new server-side
evidence-validation boundary.

The care form likewise requires explicit update-count and backup-age values for
both manual and live submissions. A live HTTP/TLS probe does not discover these
two measurements; clearing one must not silently record a default. Explicit
zero values remain valid. Manual-only HTTP status, latency, and SSL controls
remain optional so clearing them does not block a live check. Pre-filled values,
server/API defaults, and network-probe behavior are unchanged.

Visible help beside the care form explains which measurements a live probe
refreshes and which metadata comes from the operator. The WP version, update
count, and backup-age controls each reference that help for screen readers;
operators are reminded to verify these values before either manual or live
submission. This guidance does not detect WordPress metadata, run extra probes,
or change saved values, defaults, validation, or either submission action.

The fleet snapshot form also explains that saving does not run site checks:
all measurements and the uptime setting come from the operator. Its five
numeric controls and uptime checkbox reference this guidance for screen readers,
and operators are reminded to replace pre-filled values with verified
observations. Guidance is read-only; defaults, accepted zero values, unchecked
uptime behavior, saved evidence, and the submission action are unchanged.

### Dashboard monitoring evidence

The first keyboard focus stop is **Skip to fleet observations**. The link becomes
visible when focused and jumps past navigation and entry forms to the fleet table
heading, which receives a visible focus outline without adding another Tab stop.
This works with empty and populated inventories and does not start checks or
change saved observations.

Populated observation tables are named, keyboard-focusable scroll regions: use
Tab to focus either table and the left/right arrow keys to review columns on
narrow screens. An inset focus outline stays visible inside the table card,
and column headers explicitly identify their scope for assistive technology.
Empty placeholders do not add tab stops. Each populated table also identifies
its site-name-and-URL cell as a row header, retaining the site context while
assistive technology moves across measurements. Site labels remain escaped,
same-name sites keep their distinguishing URLs, and row headers retain normal
body-cell styling rather than the uppercase column-heading treatment. These
presentation changes do not change saved observations or current-health decisions.

The average-score indicator follows the same paired-evidence status as the fleet
summary: green **Healthy**, amber **Review needed**, or red **Needs attention**.
The visible status text avoids relying on color alone. A high average cannot hide
current critical findings. Empty inventories and monitoring gaps prevent a false
green status, while current critical findings still take precedence over gaps.
This presentation does not change saved scores, observations, or freshness decisions.
The care-check table uses the same plain-language status labels for current
care findings, including corrected low scores and retained warning/critical
labels, rather than showing raw color names. Historical rows keep their neutral
`observed` status labels and are not presented as current health. The fleet
snapshot table likewise pairs each current score with **Healthy**, **Review
needed**, or **Needs attention**, using the worst paired care finding, fleet
alert, or fleet score. A high score with a critical finding is therefore readable
without interpreting color. Historical fleet rows retain their neutral observed
scores instead of acquiring a current status label.

Headline metric descriptions also follow the paired findings rather than just
numeric score thresholds: a high-scoring site with a warning is not counted as
healthy, and critical alerts or care findings can count as risks even when the
fleet score is high. **Current care risks** counts affected sites, not distinct
client accounts, including corrected care scores and retained critical labels.
Incomplete or historical paired evidence stays out of these current-health counts.

Both observation tables show each site's URL beneath its name, so identically
named sites can be distinguished without leaving the dashboard. URLs are escaped,
read-only text (not external links), wrap within the site cell, and remain visible
for historical evidence without changing stored observations or health decisions.

Each observation row's client label is an underlined link to that account's
Markdown report. Sites without a client show **Unassigned** and open the matching
account report. Account names are escaped for display and URL-encoded as one
query parameter, including Unicode and punctuation. These same-origin shortcuts
also remain available for historical observations; reports still enforce paired
evidence freshness and account scoping. Opening a report does not run checks or
change saved data, and the full-fleet export and account selector remain available.
Report scoping is not an authentication or tenant-authorization boundary.

The **Monitoring evidence** gap list also links each site's client label to the
same scoped report, including registry-only sites awaiting their first observation.
These escaped, same-origin shortcuts preserve account names and **Unassigned**;
reports retain their monitoring gaps rather than treating missing or stale evidence
as current health. Opening a shortcut does not run checks or change saved data.

The fleet snapshot table includes **Recorded headers**, showing the saved
security-header count as `0 of 3` through `3 of 3`. This neutral observation is
not a security-coverage assessment: a count alone does not establish effective
header protection, especially over plain HTTP. Historical counts remain visible
with their evidence labels; scores, alerts, and freshness decisions are unchanged.

The care-check table's **HTTP** column displays the recorded `0` sentinel as
**No response (0)** rather than implying that zero is an HTTP response code.
Actual HTTP codes remain numeric, including redirects and error responses. The
label also applies to historical observations without changing their evidence
status, saved values, or current-health decisions.

The care-check table includes a **Response** column showing its own recorded
latency in milliseconds, separate from the fleet snapshot's response time.
Zero and large accepted measurements display without rounding. Historical care
measurements remain visible alongside their existing evidence labels; displaying
them does not change stored observations, scores, or freshness decisions.

The care-check table also shows the **WP version** saved with that observation,
including the `unknown` sentinel when no version was supplied. Version labels
are HTML-escaped and remain visible for historical evidence; this is recorded
operator metadata, not automatic version detection or a new health claim.

The care-check table's **Recorded summary** column identifies the narrative as
saved evidence. When either paired source is missing, stale, invalid, or
future-dated, an **observed summary** label keeps an old healthy narrative from
looking like a current assessment. The escaped text remains available for
investigation; stored summaries, scores, and freshness decisions are unchanged.

The care-check table's **Named headers** column lists the sorted, HTML-escaped
security-header names saved with that observation, without exposing header values.
Count-only snapshots and manual care checks show **No named header evidence**
rather than inventing named controls or claiming that no protection exists.
When either paired source is incomplete, **observed headers** labels the list as
historical evidence. The display uses neutral styling, not a security-coverage
badge, and does not change saved data, scores, alerts, or freshness decisions.

The care-check table's **Recorded actions** column shows each observation's saved
recommendations as an escaped list, so operators can review the next steps without
exporting a report. Incomplete paired evidence labels these as **observed actions**
rather than current work. Empty lists say **No recorded actions**, not a healthy
all-clear. This read-only display preserves saved actions, scores, and freshness
decisions; it does not start checks or perform maintenance.

Both observation tables include a **Recorded** column showing that row's exact
stored timestamp, including timezone offsets and invalid values for investigation.
Empty timestamps display **Unavailable**. These HTML-escaped values are visible for
both current and historical evidence; they do not change scores or freshness.

The **Monitoring evidence** summary shows the dashboard's UTC evaluation time,
using the same clock as its freshness and status decisions. The page is not
live-updating: refresh it to reevaluate freshness; refreshing does not run site
checks or change saved observations. This evaluation time is separate from each
observation's recorded timestamp and appears even when no sites are registered.

The **Monitoring evidence** summary shows how many registered sites have both a
current fleet snapshot and a current care check, plus independent source counts.
It includes sites with no observations yet; missing, stale, invalid-timestamp,
and future-dated sources remain gaps. Empty inventories show 0% coverage and an
onboarding step, not complete monitoring. Coverage measures evidence completeness,
not site health: even 100% coverage can accompany critical findings. Gap states
link to the existing observation forms without starting network checks or writes.
Expand **Review sites with evidence gaps** to identify each affected site and
client, including registry-only sites, see both sources' freshness, and follow
the minimum recommended evidence-restoration step. The read-only list reuses
the dashboard's existing inventory reads and clock, omits fully current sites,
and escapes site/client labels and URLs.
Each gap also shows both recorded source timestamps as stored, including timezone
offsets and invalid values for investigation. Missing or blank timestamps display
**Unavailable**. These escaped historical values do not change freshness decisions
or turn invalid or future-dated observations into current evidence.
The observation tables list both source gaps in each row's **Evidence** cell
when neither source is current, including missing, stale, invalid, and future-dated
sources. Fixing one gap does not conceal the other. Single-gap and fully current
labels are unchanged; this display does not modify saved data or health decisions.

The fleet table also labels alerts from incomplete paired evidence as **observed**
and uses neutral badges, including **observed clear** when no alerts were recorded.
Their messages and recorded severity remain available for investigation, but do
not look like current escalations or a green all-clear. Current paired evidence
retains normal severity colors; capturing fresh combined evidence restores them.

### Client report exports

Each report uses one UTC evaluation time for paired-evidence freshness, its
Markdown `Generated:` timestamp, and `/api/report`'s `generated_at` metadata.
Slow inventory reads or rendering cannot label the same evidence with a later,
inconsistent report time. This applies to full-fleet, client-scoped, inline, and
downloaded reports, including empty inventories and monitoring gaps. Observation
timestamps and the inclusive freshness boundary are unchanged.

Each exported monitoring gap also lists its **Recorded fleet snapshot** and
**Recorded care check** times, including the current source when only its partner
is incomplete. Stored timezone offsets and malformed timestamp text remain
visible for investigation; whitespace is collapsed to one line and Markdown is
escaped. Missing or blank times display **Unavailable**. These diagnostic labels
appear in Markdown exports and the structured report's text, stay account-scoped,
and do not make incomplete evidence current, run checks, or change saved data.

Use the dashboard's **Client report** selector to open an account-scoped Markdown
report without editing a URL. The list is sorted and deduplicated from the site
registry, includes **Unassigned**, and includes accounts with no observations yet
so their monitoring gaps can be reported. Labels are HTML-escaped and submitted
through a normal GET form, preserving Unicode and query-special characters.
The existing **Open combined Markdown report** link still exports the full fleet.
The selector is hidden until at least one site is registered. Account scoping is
an export convenience, not an authentication or tenant-authorization boundary.

Use **Download client Markdown report** to save the selected account's report as
`wp-fleetops-client-report.md`, or **Download combined Markdown report** to save
the full fleet as `wp-fleetops-report.md`. Integrations can request the same
downloads with `/report?download=true` and an optional `client` filter. Downloads
use UTF-8 Markdown and fixed filenames; account labels remain in the escaped
report body, never in response headers. They preserve the inline report's account
validation, paired-evidence freshness checks, and monitoring gaps. Omitting
`download` (or setting it to `false`) keeps the existing inline plain-text view.

Header-only monitors can use `HEAD /report`, including the same `client` and
`download` parameters. HEAD still renders and validates the scoped report and
returns GET's status and response headers (including download metadata), but no
response body. Invalid or unknown accounts keep their `422` or `404` response;
HEAD neither saves observations nor bypasses report evidence checks.

Structured reports likewise support `HEAD /api/report`, including `client` and
`download` parameters, for header-only integration monitoring. The same renderer,
account validation, paired-evidence checks, and JSON download headers run as for
GET, without returning a body or changing saved observations. Invalid filters
and download values retain their `422` responses, unknown accounts retain `404`,
and errors are never attachments. This does not enable write methods or add a
separate operation to the OpenAPI schema.

### History API pagination

`/api/snapshot-history`, `/api/care-check-history`, and `/api/site-snapshot-history`
return offset navigation plus `page_number` and `page_count`. Pages are one-based when
results exist; both page fields are `0` for an empty result set. Requested offsets beyond
the result set are clamped to the final page.

Both snapshot-history endpoints classify each recorded snapshot using its saved
score and alerts: critical alerts make it red, warnings make it at least yellow,
and a warning cannot downgrade a red score. Informational alerts retain the
score-based status. This describes the historical observation, not current paired
site health; timestamps, scores, alerts, pagination, and saved data are unchanged.

Care-check history likewise reconciles each saved label and score: scores below
85 warn and below 65 are critical, while an existing warning or critical label
is never downgraded by a higher score. The original label remains available as
`recorded_status`; scores, timestamps, summaries, actions, account filters,
pagination, and saved evidence are unchanged. This classification applies to
recent and stale history alike, not to current paired site health.

## Container

```bash
docker build -t wp-fleet-ops:local .
docker run --rm -p 8000:8000 -v wp-fleet-ops-data:/data wp-fleet-ops:local
```

The image health check uses `/ready`, so container runtimes mark the service
unhealthy when its SQLite data volume cannot be read and written.

## Helm

```bash
helm upgrade --install wp-fleet-ops ./charts/wp-fleet-ops \
  --namespace wp-fleet-ops --create-namespace \
  --set image.repository=ghcr.io/frobobbo/wp_fleet_ops \
  --set image.tag=latest \
  --set-string config.revision="$(git rev-parse HEAD)"
kubectl -n wp-fleet-ops port-forward svc/wp-fleet-ops 8080:80
```

The chart defaults to `imagePullPolicy: Always` because `latest` is mutable;
this prevents a rollout from silently reusing an older node-cached image. For
immutable digest or `sha-*` tags, operators may override the policy to
`IfNotPresent`. The Deployment retains three ReplicaSet revisions by default,
providing short rollback history without accumulating the Kubernetes default
of ten revisions during frequent maintenance rollouts. Set
`revisionHistoryLimit` to tune that retention. A bounded startup probe allows
up to three minutes for image initialization or source-bundle dependency
installation and requires SQLite readiness before liveness checks begin.
The normal readiness probe allows two seconds for FleetOps' one-second bounded
SQLite lock wait to return a controlled response during brief contention.
The Deployment also requires five seconds of sustained readiness before a new
Pod is counted as available, so a single transient probe cannot prematurely
complete a Helm rollout. Set `minReadySeconds` to tune that stabilization
window. A five-minute `progressDeadlineSeconds` limit marks a stalled rollout
with `ProgressDeadlineExceeded`, giving operators and automation an explicit
failure signal; tune the value when startup requirements materially change.
The default Pod security context uses `fsGroupChangePolicy: OnRootMismatch`, so
the retained SQLite volume is recursively relabeled only when its root ownership
does not match the configured group instead of on every maintenance rollout.
Service-link environment injection is disabled by default because FleetOps uses
DNS-based Service discovery and does not need ambient cluster Service metadata.
The container security context also pins non-root UID `100` and primary GID
`1000` for both the application image and stock-Python source fallback, avoiding
an image-dependent root primary group while retaining PVC access through the
matching filesystem group.

Then open http://127.0.0.1:8080/health or http://127.0.0.1:8080/.

The chart retains its SQLite PVC on `helm uninstall` by default, preventing
release removal from silently deleting FleetOps history. To opt into destructive
PVC cleanup for an intentionally disposable installation, set
`persistence.keep=false` before uninstalling the release.

The chart enforces exactly one application replica. FleetOps uses a single
SQLite database on an RWO volume, so multiple replicas would either fail volume
attachment or create unsupported competing database writers. Scale the host
resources rather than the replica count until the application supports an
external multi-writer database. The chart also enforces the `Recreate`
deployment strategy so a values override cannot briefly overlap old and new
Pods against the same SQLite database during an upgrade.

### Source-bundle fallback

When the application image is unavailable, build the fallback archive with the
allowlisted helper rather than archiving the repository root:

```bash
python scripts/build_source_bundle.py
kubectl -n wp-fleet-ops create configmap wp-fleet-ops-source \
  --from-file=app.tar.gz=source-bundle.tar.gz \
  --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install wp-fleet-ops ./charts/wp-fleet-ops \
  --namespace wp-fleet-ops \
  --set sourceBundle.enabled=true \
  --set sourceBundle.configMapName=wp-fleet-ops-source
```

The builder includes only `pyproject.toml`, `requirements.lock`, `uv.lock`,
Python modules under `wp_fleet_ops/`, and `templates/index.html`; rejects
symlinks (including an existing archive destination), destinations that would
overwrite runtime inputs or Git metadata, hidden runtime paths, and unexpected package/template
files (to avoid archiving misplaced private files); omits caches; and writes
the archive atomically with mode `0600`. Both the fallback and container image
install the exact hash-verified runtime dependency set exported from `uv.lock`. After an
intentional lock update, regenerate that export with:

```bash
uv export --frozen --no-dev --no-emit-project --format requirements.txt \
  --no-header --no-annotate --output-file requirements.lock
```

The builder fails before deployment if the compressed archive exceeds the
conservative ConfigMap size limit. If the ConfigMap uses a different archive key,
set `sourceBundle.fileName` to that key; the chart projects it to the stable
`/bundle/app.tar.gz` runtime path expected by the init container. The unpacked
source and installed dependencies use an ephemeral volume capped at 512 MiB by
default; tune `sourceBundle.workSizeLimit` if a future dependency set needs more
space rather than leaving node-local storage unbounded.
