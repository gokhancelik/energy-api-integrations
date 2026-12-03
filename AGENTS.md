# AGENTS.md — Dynamic Energy Prices

## Architecture

- Single HA custom integration at `custom_components/dynamic_energy_prices/`
- Provider-pluggable: `PriceProvider` ABC with `__init_subclass__` auto-registration into `PROVIDER_REGISTRY`
- Add a provider: 1 file in `providers/` + 1 import in `providers/__init__.py`, no other files touched
- Vendored API clients in-repo (no upstream PyPI dependency)
- Alias providers (e.g. Eneco → EnergyZero) subclass the parent provider, override only `provider_id` + `display_name`
- **Bundled chart card:** `frontend/dynamic-energy-prices-chart.js` is served and registered by `frontend_loader.py` (via `frontend.add_extra_js_url`). The optional dashboard price chart uses `custom:dynamic-energy-prices-chart`; `hourly_prices` includes `start_iso`/`end_iso` so past + future days are placed correctly.
- **Hourly sync timer:** coordinator fires `async_update_listeners()` at each local `:00` hour boundary, so sensor state changes (`last_changed`) align with actual price slot transitions, not with the randomized coordinator refresh offset. It also re-points `coordinator.data` at today's cached day, which is how sensors move to the new day at midnight during an outage.
- **Per-day price cache:** the coordinator caches `ProviderPrices` per market date (`market_date()`, Europe/Amsterdam) and persists it with `helpers.storage.Store` (key `dynamic_energy_prices.prices.<entry_id>`, removed in `async_remove_entry`). `data` = today's cached day; `tomorrow_data`/`yesterday_data`/`all_*_prices` read the cache by date. Days before yesterday are pruned.
- **Availability = data, not last fetch:** `DynamicPriceEntity.available` is `coordinator.data is not None` (not HA's `last_update_success`); sensors need their own day cached. A failed fetch only shows in `data_status` (`ok`/`stale`/`no_data`), the `data_stale` attribute and the repair issue. While failing, `update_interval` drops to `RETRY_INTERVAL_MINUTES` (10). Setup uses `async_refresh()` instead of `async_config_entry_first_refresh()` when a cache for today exists, so a restart during an outage doesn't fail setup.

## Providers

| Provider | API | Auth | Tomorrow data |
|---|---|---|---|
| Essent | REST GET `essent.nl/.../dynamic-prices/v1` | Header `x-request-origin: client` (401 without it) | Cached from multi-day response (yesterday + today + tomorrow) |
| EnergyZero | REST GET `api.energyzero.nl/v1/energyprices` | None | Separate API call per date |
| Eneco | REST (EnergyZero alias) | None | Same as EnergyZero |
| Frank Energie | GraphQL POST `graphql.frankenergie.nl/` | None | Separate API call per date |

## Tests

```bash
pytest --asyncio-mode=auto -v                          # all (182+ standalone tests)
pytest tests/test_<name>.py -v                         # single provider
pytest tests/ -k "not config_flow and not coordinator and not init"  # skip HA-fixture tests
```

### Test quirks

- `conftest.py` conditionally mocks `homeassistant` **only when** `pytest-homeassistant-custom-component` is absent. On CI (where it's installed), the real `hass` fixture is used instead.
- EnergyZero/Eneco providers make 2 sequential HTTP calls (electricity + gas). Mock pattern uses `side_effect: list[AsyncMock]` with `_make_mock_response` helper.
- `tzdata` required on Windows (`pip install tzdata`) for `ZoneInfo("Europe/Amsterdam")`.
- **Don't install `pytest-aiohttp`** — it causes thread-cleanup errors. Use `pytest-asyncio` with `pytest-homeassistant-custom-component`.
- 6 config_flow + 3 coordinator + 2 init tests need real `hass` fixture from `pytest-homeassistant-custom-component`; they fail if it's not installed.
- Essent `async_fetch_prices_for_date` is server from cache (no extra HTTP call). Call `async_fetch_prices()` first to populate the cache.
- Smoke scripts: only `scripts/smoke_test_essent.py` exists.
- **Run the HA-fixture tests locally via WSL** (Ubuntu): CI runs Python 3.12 (resolves HA 2025.1.x) and 3.13 (HA 2026.x), and they differ (e.g. only HA 2025.1 fails on lingering timers). Create both venvs with `uv venv -p 3.12|3.13 ~/.venvs/<name>` + `uv pip install aiohttp -r requirements_test.txt`, then run `pytest` from `/mnt/c/Projects/energy-api-integrations`. From Git Bash use `MSYS_NO_PATHCONV=1 wsl ...`.
- **Coordinator tests must `await coordinator.async_shutdown()`**, or HA's test harness fails on the lingering hourly-sync timer.
- In the mocked HA, `homeassistant.core.callback` is a pass-through (a `MagicMock` would silently replace every `@callback` method), `Store` is in-memory (`MEMORY_STORAGE`, cleared per test) and the coordinator stand-in implements `async_refresh` like HA (keeps `data` on failure).
- Use `datetime.now(timezone.utc)` for "now" in price lookups and tests. A naive `datetime.now().astimezone()` is skewed by freezegun on non-UTC hosts.

## CI / Validation

- `.github/workflows/test.yaml` — pytest on push/PR (Python 3.12, 3.13)
- `.github/workflows/validate.yaml` — hassfest + HACS validation
- **hassfest** requires `manifest.json` keys in order: `domain`, `name`, then alphabetically (a common fail).
- **HACS** requires:
  - `hacs.json` with `content_in_root: false`, no `filename` field
  - Brand icon at `custom_components/<domain>/brand/icon.png`
  - GitHub repo must have at least one HACS-relevant topic (`hacs`, `home-assistant`, etc.)
- No linter, formatter, pre-commit, or typechecker configured.
- **Translations:** HA reads custom-integration texts from `translations/en.json`, not `strings.json`. Keep both identical (`test_runtime_translations_match_strings` enforces it).

## Release

**Release automatically, but only when a change warrants a new version.** Not
every push gets a release — only changes that need one (a finished feature,
a bug fix, or a requested version bump). When such a commit lands, do the full
flow — bump version, commit, tag, push, and create the GitHub release —
without waiting to be asked. Steps:

```bash
# 1. Bump version in manifest.json, then:
git add custom_components/dynamic_energy_prices/manifest.json
git commit -m "Bump version to X.Y.Z"
git tag vX.Y.Z
git push && git push origin vX.Y.Z
```

**2. Release notes must contain ONLY the current version's changelog section**
from AGENTS.md — never paste the whole file. Extract the section between
`### vX.Y.Z` and the next `### v` into a temp notes file, then:

```powershell
$content = Get-Content -LiteralPath 'AGENTS.md' -Raw
$hdr = '### vX.Y.Z'
$start = $content.IndexOf($hdr)
$rest = $content.Substring($start + $hdr.Length)
$m = [regex]::Match($rest, '(?ms)^\s*### v\d')
$end = if ($m.Success) { $start + $hdr.Length + $m.Index } else { $content.Length }
$notes = $content.Substring($start, $end - $start).Trim()
Set-Content -LiteralPath "C:\Users\gokha\AppData\Local\Temp\opencode\notes_vX.Y.Z.md" -Value $notes
gh release create vX.Y.Z --title "vX.Y.Z" --notes-file "C:\Users\gokha\AppData\Local\Temp\opencode\notes_vX.Y.Z.md"
```

- To edit an existing release's notes: `gh release edit vX.Y.Z --notes-file <file>` (used in Aug 2026 to strip the AGENTS.md dump out of v0.18.0–v0.23.0).
- Token auth for HTTPS git: `git -c "http.extraheader=Authorization: basic $(..." push`
- GitHub PAT format for git: username = `x-oauth-basic`, password = PAT

## Changelog

### v0.28.0

- **Sensors stay available while the provider is unreachable:** a failed fetch no longer makes every sensor unavailable. Prices are cached per day (today, tomorrow and, for Essent, yesterday) and the sensors keep showing them for as long as the cache covers the day they need. At midnight they move on to the cached prices of the new day, so an outage of a few hours, even across midnight, goes unnoticed in automations. A sensor only becomes unavailable when its day isn't cached (e.g. tomorrow's prices were never fetched).
- **New `data_status` sensor** (enabled by default): `ok`, `stale` (cached prices shown) or `no_data`, with `last_successful_update`, `failing_since`, `consecutive_failures`, `last_error` and `next_attempt` attributes. Every price sensor (and the cheap-electricity binary sensor) also has a `data_stale` attribute, plus `last_successful_update` while stale. The auto-installed dashboard shows a warning card while the status isn't `ok`, e.g. "Couldn't reach Essent since 14:05. Showing the prices fetched at 03-12 13:00. Trying again at 14:25."
- **Faster retries:** while fetching fails, the integration retries every 10 minutes instead of every 60, and goes back to 60 after a success. The `next_update` sensor now shows the real next attempt (it used to show last success + 60 minutes, which was in the past during an outage). A fetch that timed out is now counted as a failure too.
- **Cache survives restarts:** prices are saved to Home Assistant's storage, so a restart during an outage sets up with the cached prices instead of failing. The cache is deleted when the integration entry is removed.
- **Robustness:** each fetched result is cached under the day its prices are actually for, and tomorrow/yesterday are requested relative to the day the provider returned, so a refresh that runs across midnight can't store prices under the wrong day. If the new day isn't cached at midnight (tomorrow's prices weren't fetched in time), the integration fetches right away instead of waiting for the next scheduled refresh. Unexpected provider errors count as failed fetches, and a broken tomorrow response no longer discards the freshly fetched today. Essent now reports a failed fetch when its response has no prices for today, instead of returning another day's prices as today's. The hourly sync follows UTC hour boundaries rather than the host's timezone.
- **Translations are now loaded:** added `translations/en.json` (Home Assistant only reads custom-integration translations from there, not from `strings.json`), so the Data status states, the repair issue and the config/options flow labels show their proper texts.
- Repair issue text now says the cached prices are shown and how often it retries. Sensors no longer log a warning on every availability check; Home Assistant logs the outage and the recovery once.
- Tests: CI's Python 3.12 job is green again (coordinator tests now stop their hourly timer), three tests no longer fail between 23:00 and midnight, and the truncated, unused `tests/fixtures/essent_live_response.json` is removed.

### v0.27.2

- **Fix gas sensors showing electricity prices:** the tomorrow gas sensors (`tomorrow_average/lowest/highest_gas_price`) computed their values from the electricity series, so they reported tomorrow's electricity prices with a EUR/m³ unit. The `hourly_prices` and `price_breakdown` attributes of `current_gas_price` were also built from today's electricity prices. Both now use gas prices only. The bug was in shared sensor code, so it affected every provider that returns gas (Essent, EnergyZero, Eneco, Frank Energie). The `current_gas_price` / `next_gas_price` states were not affected by this bug (see the 06:00 fix below).
- `current_gas_price.hourly_prices` now spans all available gas days, like the electricity curve: yesterday+today+tomorrow for Essent, today+tomorrow for the others (new `coordinator.all_gas_prices`). Essent gas days run 06:00 → 06:00, so before 06:00 the gas price in force belongs to yesterday's gas day; the attribute's breakdown uses that slot. Electricity sensors are unchanged, including the stable cheapest block (v0.20.0) and the multi-day electricity `hourly_prices` (v0.22.0).
- **Fix `current_gas_price` being unknown before 06:00 (Essent):** the current and next gas price states only looked at today's gas day, which starts at 06:00, so from midnight to 06:00 the current gas price was `unknown`. Both states now come from the merged gas curve, so they show the gas day in force (yesterday's until 06:00). The unit stays EUR/m³.
- **Fix tomorrow sensors showing today's prices just after midnight:** the coordinator picked "tomorrow" and "yesterday" by UTC date, so between 00:00 and 01:00 local time (02:00 in summer) "tomorrow" was really today. It now uses the Europe/Amsterdam calendar day (new `market_date()` helper in `providers/base.py`). Frank Energie's "today" fetch had the same UTC bug and now uses the local date too.

### v0.27.1

- **Fix "Unknown error" when setting up Frank Energie (fixes #3):** Frank's GraphQL API now returns `perUnit` as a unit label (`"KWH"`/`"M3"`) instead of a numeric total, so parsing crashed with `ValueError`. The total price is now the sum of `marketPrice`, `marketPriceTax`, `sourcingMarkupPrice` and `energyTaxPrice`. Malformed entries raise `ProviderResponseError` (shown as "invalid response") and the config flow has a message for the generic `unknown` error.

### v0.27.0

- **Future prices in the electricity price graph:** the optional dashboard chart now shows today's hours (past + upcoming) **and tomorrow's** prices as soon as the provider publishes them, instead of only recorded history. It is rendered by a small chart card bundled with the integration (`custom:dynamic-energy-prices-chart`), served and registered automatically at setup — no third-party frontend card to install. Past bars are muted, the current hour is highlighted, upcoming hours use the primary colour, and today's average is a dashed reference line. When the bundled card cannot be registered, the dashboard falls back to the built-in `history-graph` card.
- `hourly_prices` entries now also expose `start_iso` / `end_iso` (full date + timezone) alongside the existing `start` / `end` (`HH:MM`) and `price`, so multi-day prices are placed on the correct day. Existing templates using `start`/`end` are unaffected.

### v0.26.1

- **Restore the price-history chart with the built-in card:** the optional chart is back, now rendered with Home Assistant's built-in `history-graph` instead of `apexcharts-card` (no custom frontend resource needed). It shows the current price for the last 24 hours plus the day's average as a reference line. The `include_price_curve` option returns; existing entries that had it enabled get the chart on the next dashboard rebuild.

### v0.26.0

- **Remove the price-curve (apexcharts) card:** the optional "Today's electricity price" chart mixed the multi-day `hourly_prices` attribute onto a single day, so yesterday's and today's hours overlapped and showed misleading values. The card and its `include_price_curve` option are gone; the dashboard now contains only reliable built-in cards, and an existing installed dashboard drops the chart on the next start/rebuild.

### v0.25.0

- **Auto-rebuild installed dashboard on setup:** if the Energy Prices dashboard already exists, `async_setup_entry` now rebuilds it on every HA start/upgrade so new or changed cards (like the built-in price-curve fallback) are reflected without re-running the install. It never creates a dashboard for users who didn't opt in (`rebuild_installed_dashboard` only refreshes when `is_dashboard_installed`).

### v0.24.0

- **Uninstall dashboard option:** users can now remove the Energy Prices dashboard from the options flow (*Uninstall the Energy Prices dashboard*) or via the new `dynamic_energy_prices.uninstall_dashboard` service. It removes the dashboard entry, its sidebar panel, and its config.

### v0.23.0

- **Hide tabs for disabled providers:** `resolve_entities` now respects the entity registry `disabled_by` flag, so a provider whose sensors are all disabled produces no tab (existing tabs still render for enabled providers).
- **Built-in price-curve fallback:** the optional price curve used the third-party `apexcharts-card`. It now auto-detects (via the Lovelace resources list) whether apexcharts-card is installed and, when it isn't, renders a built-in `history-graph` card instead — so the curve never breaks if the custom card is absent.
- Tabs remain labelled with the provider display name.

### v0.22.1

- **Fix dashboard install crash (v0.21.0):** `save_dashboard` used `dashboards.async_get_dashboard(...)`, which doesn't exist — in Home Assistant `hass.data["lovelace"].dashboards` is a plain `dict` of `url_path → LovelaceConfig`. It now saves straight into the existing dashboard when present, and otherwise creates a storage-mode dashboard (registers the sidebar panel via `frontend`, persists the entry to the `lovelace_dashboards` store, and saves the config) mirroring how HA's own Lovelace component does it. Internal components are imported lazily with a graceful fallback to `examples/dashboard.yaml` guidance.

### v0.22.0

- **Restore full multi-day `hourly_prices` curve (fixes #2):** v0.17 split Essent's multi-day API response per-date, so `hourly_prices` on `current_electricity_price` shrank from 72 entries (yesterday+today+tomorrow, as in v0.16) to 24. It now spans all available days again for every provider: **yesterday+today+tomorrow** for Essent, **today+tomorrow** for EnergyZero/Eneco/Frank.
  - The value/computation sensors (`current`, `next`, `average`, cheapest block) intentionally stay **today-only** and stable (the v0.20.0 cheapest-block guarantee is preserved).
  - Implemented via a new `coordinator.all_electricity_prices` merged series + a `provides_yesterday_data` provider capability flag (True only on Essent, so other providers make no extra API calls).

### v0.21.0

- **Auto-installable, provider-aware dashboard:** The integration can now build and install a Lovelace dashboard at runtime (`dashboard.py`), resolving each configured entry's real entity IDs from the entity registry (so renames are respected) and emitting only the cards for the sensors a given provider/tariff actually creates.
  - Trigger it from the options flow (tick *Install or update the Energy Prices dashboard*) or via the new `dynamic_energy_prices.install_dashboard` service.
  - Multiple config entries are merged into one *Energy Prices* dashboard (`url_path: energy-prices`) with a tab per provider.
  - The `apexcharts-card` price-curve card is optional and off by default, controlled per entry by the `include_price_curve` option.
  - YAML-mode Lovelace is detected; `save_dashboard` returns False and the caller can fall back to `examples/dashboard.yaml` / `dashboard_to_yaml` (the service just logs a warning).
  - `examples/dashboard.yaml` remains as a static YAML-mode fallback reference.

### v0.20.0

- **Fix cheapest 3h block sensor shifting every hour:** The cheapest block was recomputed on the remaining future hours at every refresh, so the result crept forward hourly and went `unknown` late at night. It's now computed once from the full day's price data and stays stable until the next day's data arrives.

### v0.19.0

- **Restore long-term statistics for price sensors:** Dropped `device_class=MONETARY` from all price sensors and added `state_class=MEASUREMENT` instead. `MONETARY` only allows `state_class=TOTAL` in HA, but these are rates (prices per unit), not balances — so `MONETARY` was the wrong device class. Sensors now use the native unit from the provider (e.g. `EUR/kWh`) without monetary formatting.

### v0.18.0

- **Fix 500 error on options flow:** Removed `async` from `async_get_options_flow` — HA's flow manager doesn't `await` it, causing `AttributeError: 'coroutine' object has no attribute 'hass'`.
- **Fix state_class warnings:** Removed `state_class=MEASUREMENT` from all monetary sensors — HA 2026.6+ requires `device_class='monetary'` to have state_class `None` or `'total'`.

### v0.17.0 (broken — released and deleted)

- **Hourly sync timer:** Coordinator now fires sensor state updates at each local `:00` hour boundary. Sensor `last_changed` timestamps now align with actual price slot transitions instead of the randomized coordinator refresh offset.
- **Essent multi-day response:** Essent API returns yesterday + today + tomorrow prices in a single call. `async_fetch_prices_for_date` now serves tomorrow data from cache — no extra HTTP call.
- **Removed dead code:** Removed unused `randomized_minute` / `next_hour` randomization from coordinator init (was never applied).
