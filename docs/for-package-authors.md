# pi-claude-sub for package authors

How another package works with pi-claude-sub, called the bridge here: the usage event it publishes on Pi's event bus, the requests it answers there, and the shared usage files it writes. Every one is optional: the bridge works the same when no package listens, and a package that reads these needs nothing else from the bridge. [The usage record](reference.md#the-usage-record) describes the figures they carry.

## The subscription-usage event

The bridge emits a `subscription-usage.v1` snapshot on Pi's `subscription-usage` event for the model in use. Which model that is depends on the model selected in Pi:

| Selected in Pi | The bridge publishes for |
|---|---|
| One of the bridge's models | That model |
| A router's virtual model | The model that wrote the latest answer, when it is one of the bridge's. See below |
| Any other model | Nothing |

For a virtual model, the bridge reads each answer's `provider` and `model`, which name the model the router chose. It publishes nothing until the first answer. A resumed session starts from the model that wrote the latest answer since the last model change. An answer from a failed routing names no chosen model and changes nothing.

The bridge publishes at session start, at each model change, when the model in use changes, after each turn, every 4 minutes, and when a package sends `subscription-usage-request`. Every snapshot has `schema`, `conversation`, `provider`, `model`, `generation` and `status`. `conversation` is the Pi session id, and `provider` and `model` name the model in use. The other fields depend on the status:

| `status` | Other fields |
|---|---|
| `loading` | None. The bridge has no reading yet |
| `available` | `observedAt`, `account` when the reading and every covering pool agree on one opaque account hash, `plan` when there is one, `signInExpiresAt` when the bridge can read it, `extraUsage` when the bridge knows it, and the `rows` that apply to the model, without their `models` field |
| `stale` | The same as `available`, for a reading more than 6 hours old |
| `unavailable` | `observedAt` and `reason` |

Until a package sends `subscription-usage-request`, the bridge shows its own line in Pi's status line instead. It names each window by its length, or a model's own limit by its scope, and gives the share left, rounded, as in `Anthropic: 5 Hour 88% · Week 53%`. With no figures the line reads `Anthropic: subscription`. After a failed reading, it keeps the last good figures, however old. Without a good cached reading, an unavailable reading shows `Anthropic: subscription, usage unavailable`.

## Model lists for delegated runs

A launcher without access to the state folder can call `GET /v1/models` on the endpoint's loopback port. No authentication or model request is needed. The endpoint serves the saved list, even while draining. With no saved list it returns HTTP 404 with `{"type":"error","error":{"type":"not_found_error","message":"No saved model list."}}`.

To check the current subscription, send `X-Pi-Subscription-Proof: 1` with the same request. The endpoint uses Claude Code's usage probe without sending a model message. If the account identifiers match before and after the probe, the endpoint returns `X-Pi-Subscription-Account` with the same opaque tag used in usage files. The body stays unchanged. If the check fails or the endpoint is draining, the response has no proof header. A missing header is not evidence of a signed-in account.

A proof response also carries two headers about billable overage, the usage credits a request draws once the plan's allowance runs out. `X-Pi-Subscription-No-Overage-Enforced: true` says the endpoint applies the checks in the next section to every request with `X-Pi-Subscription-No-Overage`.

`X-Pi-Subscription-Extra-Usage` is `false` when the latest reading shows that usage credits cannot cover a request, and `true` when they could or a request ran on them. The reading comes from the usage probe's `extra_usage.is_enabled` and from each turn's rate-limit report, and it holds only for the account it was read for. The header is left out when the bridge has no reading from the last 6 hours.

The response is `{"schema":"pi-claude-sub.catalog.v1","provider":"claude-sub","models":[...],"observedAt":...}`. Write it unchanged to `<folder>/<provider>.json`. Set `PI_CLAUDE_SUB_CATALOG_DIR=<folder>` and `PI_DELEGATED_RUN=1` for the delegated Pi. Pi then offers the saved list without refreshing it.

Delegated Pi matches the status response's package, protocol, and instance. It does not compare state folders, checkouts, or code digests. So a delegated run uses any pi-claude-sub endpoint with a matching protocol on the loopback port, including one started by another user account on this computer. A run in a second account can therefore use the endpoint of the account that is signed in. A delegated Pi never starts, drains, or holds the endpoint and never writes usage files. It waits for a draining endpoint's replacement unless the endpoint still holds its live conversation.

Any local program can read an endpoint's `/status` without authentication. It names the endpoint's package, version, process ids, state folder, package folder and holders, and each open session's model, conversation and process id.

## Requests that forbid billable overage

A request to `/v1/messages` with `X-Pi-Subscription-No-Overage` (any value) asks the bridge not to let it draw billable overage. The endpoint serves it only while a reading from the last 6 hours shows that usage credits cannot cover it. Otherwise the endpoint refuses it before Claude Code sees it, so no model request is made. A request without the header follows the person's `allowPaidCredits` setting, described at the end of this section.

During a turn, the bridge ends any turn that forbids overage when a rate-limit report shows that usage credits may now cover a request, or that one ran on them. The CLI stops before the bridge releases any tool call it holds. Later requests that forbid overage are refused until a usage probe shows that credits cannot cover them.

These checks make overage unlikely, not impossible. Claude Code reports that a request ran on usage credits only after that request, so the report arrives too late to prevent that charge. When the report arrives, the bridge stops the turn before its next request.

The refusal is HTTP 429 with `X-Pi-Subscription-Refusal: no-overage` and `x-should-retry: false`, and without `retry-after`, so Pi does not retry it. Its body is `{"type":"error","error":{"type":"subscription_exhausted","code":"insufficient_quota","message":"Request refused: ..."}}`. The message gives the reason: no reading from the last 6 hours, a reading that credits could cover the request, a serving endpoint whose status did not confirm enforcement, or no usable status reply from that endpoint. A turn the bridge ends this way ends with an `error` event with the same `type`, `code` and `message`.

During an update, a request for a conversation that a draining endpoint still holds goes to that endpoint only when its `/status` has `no_overage_enforced: true`. Otherwise the new endpoint refuses the request, whether the draining endpoint gave no usable status reply or answered without confirming enforcement.

Without the header, the endpoint refuses a request only when a plan limit is used up, the request would run on usage credits, and `allowPaidCredits` is not `true` in the [settings file](settings.md#the-settings-file). That refusal has the same status, `type`, `code` and `x-should-retry` as above, with `X-Pi-Subscription-Refusal: paid-credits`. The setting does not loosen the header: a request with the header is refused as described above whatever the setting says.

## Shared usage files

A program that launches subagents may need to know how much of the plan is left without starting Pi. For that, the bridge writes usage files into the launcher's state folder when that folder already exists, and never creates the parent folder. The folder is `$XDG_STATE_HOME/pi-subagent-sandbox` when `XDG_STATE_HOME` is an absolute path, else `~/.local/state/pi-subagent-sandbox`. The bridge keeps its files in that folder's `usage.d` subfolder, one per pool. A pool's file is named by its pool id and `.json`. The table is checked against the code by `tests/unit/test_reference_tables.py`:

| File | Pool | Models |
|---|---|---|
| `claude-sub.json` | The plan's overall allowance | Every model |
| `claude-sub-opus.json` | The weekly Opus limit, when the plan reports it with a figure | The Opus models |
| `claude-sub-sonnet.json` | The weekly Sonnet limit, when the plan reports it with a figure | The Sonnet models |
| `claude-sub-` and the bucket's name in lower case, with hyphens for spaces, then `.json` | A model's own weekly bucket | That bucket's models |

Each pool in the usage record's `pools` has these fields:

| Field | Value |
|---|---|
| `pool` | The pool id |
| `label` | `Claude`, or `Claude` and the scope |
| `models` | The model ids that draw on the pool, or `null` on the overall pool |
| `within` | `claude-sub`, on every pool but the overall one |
| `weekly` | An object with `usedPercent` and `resetAt`, or `null` when the plan reports no weekly figure. See below |
| `windows` | Every window the pool reports with a figure, shortest first. Each object has `minutes`, `usedPercent` and `resetAt`: the 5-hour window when present, then the weekly one, which equals `weekly` |
| `extraUsage` | `true` when a request ran on usage credits, `false` when Claude Code refused them, until that limit resets. Absent when the bridge does not know |
| `modelSpecs` | The specs of the pool's models as the bridge registered them with Pi. Each entry has `id`, `efforts` (the thinking levels Pi accepts), `contextWindow` and `maxTokens`. The overall pool lists every model that no other pool lists. Absent before the bridge has registered its models |
| `account` | A namespaced account hash. Omitted when the bridge cannot identify the account |
| `scope` | The pool id for a pool with `within`. Omitted on other pools |
| `plan` | The plan name reported by the vendor, when known |
| `computer` | The hostname reported by the operating system |
| `reserve` | The reserve table from `usageReserve`, when set and valid |
| `signInExpiresAt` | When the sign-in expires, as an ISO 8601 time in UTC. Omitted when the bridge cannot read the date |

The last six fields, all optional, pass through unchanged to `pi-subagent-sandbox.usage.v1`, and the [reference page](reference.md#account-and-reserve-fields) defines their formats. `modelSpecs` passes through unchanged too, as the table above defines it. A file holds its pool's fields with these differences:

| Field | In the file |
|---|---|
| `schema` | Added: `pi-subagent-sandbox.usage.v1` |
| `providers` | Added: `["claude-sub"]` |
| `observedAt` | Added: when the reading was taken, as an ISO 8601 time |
| `models` | Left out on the overall pool |
| `weekly` | Left out when it is `null` |

`extraUsage` says what the last report showed of the pool's usage credits. It is `true` when a request ran on them, `false` when Claude Code refused them, and absent when the bridge does not know. Refused does not mean turned off: Claude Code also refuses credits that are on, such as at a spend limit. A router can leave a used-up pool whose `extraUsage` is `false` out of its choices until the pool resets.

The overall pool's `weekly` is the plan's weekly figure. A model's own pool shows that same overall figure while its own limit has room. Once its own limit is used up, it shows `usedPercent` 100 with that limit's reset time. So a model's limit at 90% used does not show as 90% in its pool's file. The usage record's `rows` and the `subscription-usage` event give each limit's own figure.

When the plan reports both a family's weekly limit and a model's own bucket of the same name, they share one file. It shows 100% used when either is used up. Its reset time is then the used-up limit's own, or, when both are used up, the later of the two, compared as times. When a used-up limit's reset time is missing or cannot be read, the file gives none.

Before the first reading, the bridge writes one file for the whole provider with no figure, which says only that the models are on a subscription. A reading without a finite weekly percentage never replaces existing provider files, even when it has another window's figure. `script/setup --uninstall` deletes the bridge's files there.
