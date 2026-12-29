# Working in this repository

Home Assistant custom integration for **Cainiao** parcel tracking. Distributed
via the Marketplace; not part of HA core. One carrier in the
[ha-parcel-integrations](https://github.com/ha-parcel-integrations) suite,
**generated from ha-carrier-template** — everything outside *Carrier-specific
notes* is suite-wide; when in doubt check the template or a sibling repo.
Account-less (`track_parcel` / `untrack_parcel` services). No DTO layer.

## Shared conventions — fetch when relevant

Suite-wide rules live in
[`.github/CONVENTIONS.md`](https://github.com/ha-parcel-integrations/.github/blob/main/CONVENTIONS.md)
and are **not** repeated here. Don't fetch it every session — fetch it **before**
you act in one of these areas:

| Before you … | Fetch `CONVENTIONS.md` § |
|---|---|
| touch entities, sensors, config/options flow, coordinator, diagnostics, translations | *Home Assistant developer docs* (its table points on to the canonical HA page — don't rely on memory) |
| add/rename a parcel field, a `ParcelStatus`, or a bus event; change the sort/first-refresh; touch unmapped-status logging | *Parcel contract* — key set, units, sort, events + suppression; `test_parcels.py::test_normalize_publishes_exactly_the_canonical_keys` guards the key set |
| ship anything that rests on unconfirmed data | *Unconfirmed data* — one-shot WARNINGs for every guessed shape/code |
| consider "fixing" a lint/pattern the skill flags (poll interval, inline client) | *Deliberate skill divergences* |
| commit, bump, tag, release, or write release notes; add a feature without a test | *Workflow / Commits / Versioning / Testing* |

**API mechanics live in `carrier-research/cainiao/api/` (private research repo)** — the keyless
`detail.json` endpoint, its batched `mailNos` query, the empty-response /
`success:false` signalling, the payload→canonical mapping and the action-code
vocabulary. Do not duplicate them here.

**Structure, options flow, dynamic polling and module layout are suite-wide**
and identical in every carrier — the authoritative spec is
[`ha-carrier-template/scaffold/AGENTS.md`](https://github.com/ha-parcel-integrations/ha-carrier-template/blob/main/scaffold/AGENTS.md).
Where this repo diverges from it, that is recorded below under
*Divergences from the scaffold*.

**Suite-wide tripwires, kept inline on purpose:**
- **First refresh in `__init__.py`, before `async_forward_entry_setups`** — from
  a forwarded platform HA can't catch `ConfigEntryNotReady` and half-sets-up the
  entry. Runtime-only; tests don't catch a regression.
- **Setup stale-entity sweep is scoped to `domain == "sensor"` and skips
  `non_parcel_unique_ids`** — else it deletes the refresh button / the
  summary+diagnostic sensors. Add a new non-parcel sensor's unique_id to the set.
- **Per-parcel sensors are removed by the summary sensor** via
  `entity_registry.async_remove` (self-removal races and leaves ghosts).

## Carrier-specific decisions (integration only)

Cainiao is Alibaba's cross-border **tracking layer** (AliExpress, Temu, Shein),
not a national carrier. It sees a parcel weeks before the local carrier, then
**hands off** the last leg to one — so the same box can appear twice in the
aggregator. Cainiao exposes nothing about the last leg (no sender/receiver/
pickup/weight); the `None`s in `normalize_parcel` are intentional and reflected
in `const.py`'s `CAPABILITIES` (feeds the docs site's comparison table) — keep
the two in agreement if that ever changes.

- **`planned_from` / `planned_to` come from `globalEtaInfo`** (confirmed live
  2026-08-24) — `deliveryMinTime`/`deliveryMaxTime`, epoch ms. Equal values are
  one moment and run to 23:59:59 the same day in Home Assistant's zone (Cainiao
  spans several countries and names no zone). The window is emptied at
  `at_pickup_point`, `returning` and `delivered`.
- **Event times come from `timeStr` in `timeZone`, not the `time` epoch**
  (issue #15). The epoch is `timeStr` read as GMT+8 whatever the zone, so it is
  hours off for every event stamped outside China. It is only the fallback;
  an unreadable `timeZone` logs a one-shot warning.
- **`pickup` is `True` once any timeline event mapped to `at_pickup_point`**, and
  stays `True` after collection; `pickup_point` is always `None` (Cainiao never
  names the point). `en_route_to_pickup_point` is exposed anyway (active, `pickup`
  true, not yet `at_pickup_point`/`returning`); because `pickup` is only known on
  arrival it reads 0 until a pickup-point arrival is seen. Pending: an in-transit
  pickup flag before arrival.

- **Rate limiting shapes the integration (non-negotiable without new evidence).**
  Alibaba soft-bans unusual traffic, and an IP ban costs the user every AliExpress
  service. So: **`REFRESH_INTERVAL_MINUTES = 360`, no options-flow field**
  (generated `--interval fixed`), and **one batched request per poll**, never a
  fan-out. The refresh button stays (a single manual poll doesn't flag an IP).
- **Handoff data stays under `raw` and is redacted.** The last-leg carrier name
  and its tracking number stay under `raw` (promoting would be a suite-wide
  contract change) and are in `TO_REDACT` (either looks the parcel up publicly).
  Matching a Cainiao parcel to its national-carrier twin belongs in the
  aggregator, not here.
- Unrecognised status → `unknown` + one-shot warning. **Do not add status
  mappings without evidence** — a wrong mapping fires events for a state the
  parcel isn't in.

## Divergences from the scaffold

Everything not listed here follows the scaffold exactly.

*Options and reloads* — Cainiao runs a fixed cadence, so there is no polling
option at all here.

*Module layout* — `parcels.py`'s status map is `_ACTION_MAP`, not the stock
`_STATUS_MAP`.

## Running tests

```
python -m pytest tests/ --cov=custom_components.cainiao
```

Coverage must stay **above 95%** (silver `test-coverage` rule). Run before
committing. A code change updates the README + this file in the same commit;
the API reference now lives in the private `carrier-research/cainiao/api/`,
not in this repo.
