# Development notes

Notes for anyone (including future me) who wants to continue working on
`pv_management_fix`. User documentation is in [README.md](README.md).

## Layout

| File | What lives there |
|------|------------------|
| `custom_components/pv_management_fix/__init__.py` | `PVManagementFixController`: reads the sensors, tracks savings, persists state, schedules jobs. Also `async_setup_entry` / options update listener. |
| `calc.py` | Pure math without Home Assistant imports (price units, offsets, battery losses, forecasts). Put new formulas here so they can be unit-tested. |
| `config_flow.py` | Setup flow and the options menu (one form per menu page). |
| `sensor.py`, `binary_sensor.py`, `button.py` | Entities. They only read controller properties; the main sensor also persists the controller state (`extra_restore_state_data` → `restore_state`). |
| `forecast.py` | 24×7 load forecast. |
| `const.py` | Option keys (`CONF_*`) and defaults. |
| `strings.json`, `translations/*.json` | UI texts. A new option needs an entry in **all** of them (de, en, pl). |
| `tests/` | `test_calc.py` (pure functions) and `test_controller.py` (controller with the HA stubs in `ha_stubs.py`). |

## How the amortisation is calculated

```
total_savings = savings_self_consumption + earnings_feed_in
              + effective_savings_offset - total_yearly_costs
```

* **Self-consumption** (`_process_energy_update`): absolute calculation from
  baselines (`baseline + (pv - pv_baseline) - (export - export_baseline)`),
  valued with the electricity price at that moment. With a consumption and a
  grid-import sensor the battery losses are not counted.
* **Feed-in** (`earnings_feed_in`): if *Feed-in revenue statistic* is set
  (e.g. `oemag:feed_in_revenue` from the OeMAG integration), its `sum` is used
  as is. That statistic values every month with its own tariff and is corrected
  retroactively. Otherwise the internal accumulator (tariff at the time of
  feed-in) plus the kWh correction is used.
  The statistic is read 30 s after start, hourly and after saving the options
  (`_async_update_feed_in_statistic`). The last value is persisted together with
  its statistic id, so a changed id never shows the old value.
* **Offsets**: kWh corrections are valued once and then frozen (Issue #19,
  `_fix_offset_valuation`). The € offset can come from an `input_number`
  helper (`_restore_from_helper`).
* **Reset → Amortisation** (`reset_amortisation_tracking` →
  `_initialize_from_sensors`): recalculates everything from the meter totals:
  `PV - export - (battery charge - battery discharge)`, all valued with the
  *current* gross price. Since v2.8 it refuses to run (abort
  `sensors_unavailable`) while a needed meter has no value, because it would
  otherwise wipe the stored state without recalculating it.

## Running the tests

No Home Assistant installation is needed; `tests/ha_stubs.py` provides the
small part of the HA API the controller uses.

```bash
python -m venv venv
venv/Scripts/pip install pytest==8.3.5     # Linux/macOS: venv/bin/pip
venv/Scripts/python -B -m pytest -q -p no:cacheprovider tests
```

Python 3.10+ is enough. If the real `homeassistant` package is installed in the
same environment, the controller tests are skipped on purpose.

## Releasing

1. Bump `version` in `manifest.json`, add a changelog entry to `README.md`.
2. Run the tests.
3. Commit, push to `master`, create a GitHub release with tag `vX.Y.Z`
   (HACS offers updates based on releases).

## Known history worth knowing

* Before v2.6 the kWh correction was revalued with the live price and the
  total jumped with the spot price (Issue #19).
* Installations initialised before v2.8 may contain battery losses in the
  self-consumption. One installation also showed almost the whole PV
  production counted as self-consumption from March to May 2026 (cause not
  found; correct again from June 2026). Fix: update to ≥ 2.8, then
  Options → Reset → Amortisation (check the electricity price first, it is
  applied to the whole history).
