"""PV Energy Management+ (Fixpreis-Variante).

Der Controller PVManagementFixController liest die Zähler, rechnet Ersparnis
und Amortisation und speichert seinen Stand über den Hauptsensor. Reine
Rechenfunktionen liegen in calc.py. Überblick und Testanleitung: DEVELOPMENT.md.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, date, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback, Event
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN, DATA_CTRL, PLATFORMS,
    CONF_PV_PRODUCTION_ENTITY, CONF_GRID_EXPORT_ENTITY,
    CONF_GRID_IMPORT_ENTITY, CONF_CONSUMPTION_ENTITY,
    CONF_ELECTRICITY_PRICE, CONF_ELECTRICITY_PRICE_ENTITY, CONF_ELECTRICITY_PRICE_UNIT,
    CONF_FEED_IN_TARIFF, CONF_FEED_IN_TARIFF_ENTITY, CONF_FEED_IN_TARIFF_UNIT,
    CONF_FEED_IN_STATISTIC,
    CONF_INSTALLATION_COST, CONF_INSTALLATION_DATE, CONF_SAVINGS_OFFSET,
    CONF_ENERGY_OFFSET_SELF, CONF_ENERGY_OFFSET_EXPORT, CONF_EXPORT_METER_AT_START,
    CONF_FIXED_PRICE, CONF_MARKUP_FACTOR, CONF_GRID_FEE, CONF_TAXES_LEVIES, CONF_VAT_PERCENT,
    CONF_AMORTISATION_HELPER, CONF_RESTORE_FROM_HELPER,
    CONF_YEARLY_COST, DEFAULT_YEARLY_COST,
    CONF_QUOTA_ENABLED, CONF_QUOTA_YEARLY_KWH, CONF_QUOTA_START_DATE,
    CONF_QUOTA_START_METER, CONF_QUOTA_MONTHLY_RATE,
    CONF_BATTERY_SOC_ENTITY, CONF_BATTERY_CHARGE_ENTITY,
    CONF_BATTERY_DISCHARGE_ENTITY, CONF_BATTERY_CAPACITY, DEFAULT_BATTERY_CAPACITY,
    CONF_BATTERY_POWER_ENTITY, CONF_BATTERY_POWER_INVERT, DEFAULT_BATTERY_POWER_INVERT,
    CONF_GRID_POWER_ENTITY, CONF_BATTERY_USABLE_PCT, DEFAULT_BATTERY_USABLE_PCT,
    CONF_BENCHMARK_ENABLED, CONF_BENCHMARK_HOUSEHOLD_SIZE, CONF_BENCHMARK_COUNTRY,
    CONF_BENCHMARK_HEATPUMP, CONF_BENCHMARK_HEATPUMP_ENTITY, CONF_BENCHMARK_HEATPUMP_DATE,
    DEFAULT_BENCHMARK_ENABLED, DEFAULT_BENCHMARK_HOUSEHOLD_SIZE, DEFAULT_BENCHMARK_COUNTRY,
    DEFAULT_BENCHMARK_HEATPUMP,
    CONF_FORECAST_ENABLED, CONF_FORECAST_WEEKS, CONF_FORECAST_MODAL_DROP,
    CONF_FORECAST_HP_ENTITY, CONF_FORECAST_EV_ENTITY,
    DEFAULT_FORECAST_ENABLED, DEFAULT_FORECAST_WEEKS, DEFAULT_FORECAST_MODAL_DROP,
    BENCHMARK_CONSUMPTION, BENCHMARK_HEATPUMP_CONSUMPTION, BENCHMARK_CO2_FACTORS,
    DEFAULT_ELECTRICITY_PRICE, DEFAULT_FEED_IN_TARIFF,
    DEFAULT_INSTALLATION_COST, DEFAULT_SAVINGS_OFFSET,
    DEFAULT_ELECTRICITY_PRICE_UNIT, DEFAULT_FEED_IN_TARIFF_UNIT,
    DEFAULT_FIXED_PRICE, DEFAULT_MARKUP_FACTOR, DEFAULT_GRID_FEE, DEFAULT_TAXES_LEVIES, DEFAULT_VAT_PERCENT,
    DEFAULT_ENERGY_OFFSET_SELF, DEFAULT_ENERGY_OFFSET_EXPORT, DEFAULT_EXPORT_METER_AT_START,
    DEFAULT_QUOTA_ENABLED, DEFAULT_QUOTA_YEARLY_KWH,
    DEFAULT_QUOTA_START_METER, DEFAULT_QUOTA_MONTHLY_RATE,
    PRICE_UNIT_CENT,
    PV_STRING_CONFIGS,
    CONF_PV_POWER_ENTITY, CONF_HOUSE_POWER_ENTITY, CONF_PV_PEAK_POWER,
    DEFAULT_PV_PEAK_POWER, SURPLUS_RATIOS,
    CONF_SHIFTABLE_LOAD_ENTITY,
)
from .calc import (
    clamp, convert_price_to_eur,
    helper_savings_offset, start_of_day,
    offset_value_eur, revalue_energy_offset,
    max_delta_kwh, previous_month,
    seasonal_quota_forecast, annual_yield_percent,
    battery_losses_kwh, initial_self_consumption_kwh,
)

# Seasonal quota forecast: compare the last N days with the same window
# one year earlier (364 days = 52 weeks, keeps weekdays aligned).
QUOTA_SEASONAL_RECENT_DAYS = 30
QUOTA_SEASONAL_SHIFT_DAYS = 364

_LOGGER = logging.getLogger(__name__)

# CO2 Faktor für deutschen Strommix (kg CO2 pro kWh)
CO2_FACTOR_GRID = 0.4

# Reine Leistungs-Updates (W) lösen höchstens alle N Sekunden ein Update ALLER
# Entities aus. Schnelle Listener (Überschuss-Sensoren) bekommen jedes Update.
NOTIFY_THROTTLE_S = 30.0


class PVManagementFixController:
    """
    Controller für PV-Management Fixpreis.

    Vereinfachte Version für Fixpreis-Tarife ohne Batterie-Management.

    Features:
    - Amortisationsberechnung (inkrementell)
    - Spot vs. Fixpreis Vergleich
    - Energie-Tracking
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass = hass
        self.entry = entry

        # Vom Helper abgeleiteter Ersparnis-Offset (None = kein Helper-Restore).
        # Getrennt vom Options-Offset, damit _load_options() ihn nicht
        # überschreibt (Befund #1). Muss vor _load_options() existieren.
        self._helper_offset: float | None = None

        # Einspeiseerlös aus einer Statistik: (statistic_id, €). Die ID gehört
        # dazu, damit nach einem Wechsel nie der Wert der alten Statistik gilt.
        self._feed_in_statistic_value: tuple[str, float] | None = None
        self._feed_in_statistic_warned = False

        # Konfigurierbare Werte (aus Options, fallback zu data)
        self._load_options()

        # Aktuelle Sensor-Werte (für Delta-Berechnung)
        self._last_pv_production_kwh: float | None = None
        self._last_grid_export_kwh: float | None = None
        self._last_grid_import_kwh: float | None = None

        # Aktuelle Totals (werden live aktualisiert)
        self._pv_production_kwh = 0.0
        self._grid_export_kwh = 0.0
        self._grid_import_kwh = 0.0
        self._consumption_kwh = 0.0

        # Aktuelle Leistungs-Werte (W) fuer PV-Ueberschuss-Berechnung
        self._pv_power = 0.0     # W
        self._house_power = 0.0  # W
        self._shiftable_load_power = 0.0  # W (z.B. WP-Last) — wird beim Surplus ausgeklammert

        # Letzte bekannte Preise (für Fallback wenn Sensor temporär nicht verfügbar)
        self._last_known_electricity_price: float | None = None
        self._last_known_feed_in_tariff: float | None = None
        self._price_sensor_available = True
        self._tariff_sensor_available = True

        # INKREMENTELL berechnete Werte (werden persistent gespeichert)
        self._total_self_consumption_kwh = 0.0
        self._total_feed_in_kwh = 0.0
        self._accumulated_savings_self = 0.0
        self._accumulated_earnings_feed = 0.0

        # Festgeschriebener €-Wert der Energie-Korrekturen (Befund #6 / Issue #19).
        # applied_kwh = kWh-Offset, für den eur zuletzt festgeschrieben wurde.
        # None = noch nicht bewertet (Neuinstallation / Update von < 2.6.0).
        self._offset_self_applied_kwh: float | None = None
        self._offset_self_eur: float | None = None
        self._offset_export_applied_kwh: float | None = None
        self._offset_export_eur: float | None = None

        # Baselines für absolute Berechnung von Self-Consumption und Feed-In.
        # Vermeidet Drift-Bug bei asynchronen PV/Export-Sensor-Updates: statt
        # delta-basiert (delta_pv - delta_export, was bei separaten Events drift)
        # wird total = baseline + (current_pv - baseline_pv) - (current_export - baseline_export)
        # neu berechnet. Selbstkorrigierend, robust gegen Sensor-Race-Conditions.
        self._baseline_pv_production_kwh: float | None = None
        self._baseline_grid_export_kwh: float | None = None
        self._baseline_self_consumption_kwh: float | None = None
        self._baseline_feed_in_kwh: float | None = None
        # Option B (Issue #14 Folgefix): Eigenverbrauch = Hausverbrauch - Netzbezug
        self._baseline_consumption_kwh: float | None = None
        self._baseline_grid_import_kwh: float | None = None

        # Strompreis-Tracking für Durchschnittsberechnung (gewichtet nach Verbrauch)
        self._total_grid_import_cost = 0.0  # Gesamtkosten Netzbezug in €
        self._tracked_grid_import_kwh = 0.0  # Netzbezug für Durchschnittsberechnung

        # Tägliches Strompreis-Tracking
        self._daily_grid_import_cost = 0.0
        self._daily_grid_import_kwh = 0.0
        self._daily_feed_in_earnings = 0.0
        self._daily_feed_in_kwh = 0.0
        self._daily_tracking_date: date | None = None

        # Monatliches Strompreis-Tracking
        self._monthly_grid_import_cost = 0.0
        self._monthly_grid_import_kwh = 0.0
        self._monthly_tracking_month: int | None = None
        self._monthly_tracking_year: int | None = None
        # Abgeschlossener Vormonat (für den Monatsbericht am 1., Befund #8)
        self._last_month_summary: dict[str, Any] | None = None

        # Flag ob Werte aus Restore geladen wurden
        self._restored = False
        # Ausfallzeit (s) seit dem letzten Speichern — lockert die Sprung-Grenze
        # für das ERSTE Energie-Update nach einem Restore (Befund #7)
        self._pending_downtime_s: float | None = None
        # Energie-Sensoren, die seit dem Start einen echten Wert geliefert haben.
        # Solange ein konfigurierter Sensor fehlt, wird nicht gerechnet — sonst
        # würde ein 0-Wert gegen die persistierten Baselines verrechnet.
        self._energy_seen: set[str] = set()
        self._first_seen_date: date | None = None

        # Notification Tracking (verhindert Spam)
        self._milestones_fired: set[int] = set()
        self._quota_warning_80_sent = False
        self._quota_warning_100_sent = False
        self._quota_over_budget_sent = False
        self._monthly_summary_month: int | None = None
        self._monthly_summary_year: int | None = None

        # Benchmark-Startpunkte (Snapshot bei Reset/Erststart)
        self._benchmark_start_date: date | None = None
        self._benchmark_start_self_consumption: float = 0.0
        self._benchmark_start_grid_import: float = 0.0
        self._benchmark_start_feed_in: float = 0.0

        # Wärmepumpe Delta-Tracking (persistent über Neustarts)
        self._last_wp_kwh: float | None = None
        self._tracked_wp_kwh = 0.0
        self._wp_first_seen_date: date | None = None

        # Batterie-Restlaufzeit: Leistungs-Samples für 10-Min-Mittel (stabile Anzeige)
        self._battery_power_samples: list = []

        # Quota: Zählerstand bei Tagesbeginn (für robustes "Heute Verbleibend")
        self._quota_day_start_meter: float = 0.0
        # Seasonal quota forecast from recorder statistics (None = not available,
        # falls back to the linear projection)
        self._quota_seasonal: dict[str, Any] | None = None
        self._quota_day_start_date: date | None = None

        # Load Forecast (optional, 24x7 Profile)
        self.forecaster = None  # LoadForecaster | None

        # PV-String Delta-Tracking
        self._string_last_kwh: dict[str, float | None] = {}
        self._string_tracked_kwh: dict[str, float] = {}
        self._string_first_seen_date: date | None = None
        self._string_peak_w: dict[str, float] = {}
        self._string_daily_peak_w: dict[str, float] = {}
        self._string_daily_peak_date: date | None = None

        # Monatliche Buckets für Rolling-12-Month (Ring-Buffer)
        # Key: Monat (1-12), Value: dict mit Energiewerten
        self._monthly_buckets: dict[int, dict[str, float]] = {}
        self._monthly_bucket_month: int | None = None

        # Listener
        self._remove_listeners = []
        self._entity_listeners = []
        # Teilmenge von _entity_listeners, die auch bei gedrosselten
        # Leistungs-Updates sofort informiert wird (PV-Überschuss)
        self._fast_listeners = []
        self._last_full_notify = 0.0  # time.monotonic()
        self._notify_pending_unsub = None
        # State-Listener nur für die konfigurierten Entities (Befund #9)
        self._state_unsub = None
        # Gesetzt in async_stop(): verhindert, dass ein entladener Controller
        # (Reload/Unload) noch Entities anstößt oder in den Helper schreibt.
        self._stopping = False

    def _load_options(self):
        """Lädt Optionen aus Entry (Options überschreiben Data)."""
        opts = {**self.entry.data, **self.entry.options}

        # Sensor-Entities (können nachträglich geändert werden)
        self.pv_production_entity = opts.get(CONF_PV_PRODUCTION_ENTITY)
        self.grid_export_entity = opts.get(CONF_GRID_EXPORT_ENTITY)
        self.grid_import_entity = opts.get(CONF_GRID_IMPORT_ENTITY)
        self.consumption_entity = opts.get(CONF_CONSUMPTION_ENTITY)

        # PV-Ueberschuss: Live-Leistungssensoren (W) + optionaler Peak-Override
        self.pv_power_entity = opts.get(CONF_PV_POWER_ENTITY)
        self.house_power_entity = opts.get(CONF_HOUSE_POWER_ENTITY)
        # User-Override; None = auto-derive aus PV-Strings (kWp oder gemessener Peak)
        self._configured_pv_peak_power = opts.get(CONF_PV_PEAK_POWER)
        # Optionaler "PV-gesteuerter Verbraucher" (W) — Last wird vom Hausverbrauch
        # abgezogen, damit der Verbraucher sich nicht durch eigene Last selbst
        # unter die Schwelle treibt (Anti-Selbstaufzehrung).
        self.shiftable_load_entity = opts.get(CONF_SHIFTABLE_LOAD_ENTITY)

        # Preis-Konfiguration
        self.electricity_price = opts.get(CONF_ELECTRICITY_PRICE, DEFAULT_ELECTRICITY_PRICE)
        self.electricity_price_entity = opts.get(CONF_ELECTRICITY_PRICE_ENTITY)
        self.electricity_price_unit = opts.get(CONF_ELECTRICITY_PRICE_UNIT, DEFAULT_ELECTRICITY_PRICE_UNIT)
        # Ob die Einheit explizit gespeichert ist (ältere Versionen hatten das Feld)
        self._electricity_price_unit_configured = CONF_ELECTRICITY_PRICE_UNIT in opts
        self.feed_in_tariff = opts.get(CONF_FEED_IN_TARIFF, DEFAULT_FEED_IN_TARIFF)
        self.feed_in_tariff_entity = opts.get(CONF_FEED_IN_TARIFF_ENTITY)
        self.feed_in_tariff_unit = opts.get(CONF_FEED_IN_TARIFF_UNIT, DEFAULT_FEED_IN_TARIFF_UNIT)
        self.feed_in_statistic = (opts.get(CONF_FEED_IN_STATISTIC) or "").strip() or None

        # Kosten und Datum
        raw_cost = opts.get(CONF_INSTALLATION_COST, DEFAULT_INSTALLATION_COST)
        try:
            self.installation_cost = float(raw_cost)
        except (TypeError, ValueError):
            self.installation_cost = 0.0
        self.installation_date = opts.get(CONF_INSTALLATION_DATE)
        # Ersparnis-Offset aus den Optionen (Grundwert).
        # Regel bei aktivem Helper-Restore: Der Helper ist die Wahrheit, der
        # daraus abgeleitete Offset liegt in self._helper_offset. Ändert der
        # Nutzer danach den Options-Offset, wird nur die DIFFERENZ zum bisherigen
        # Options-Wert auf den Helper-Offset aufgeschlagen — die Korrektur wirkt
        # also, ohne den wiederhergestellten Stand zu verwerfen. Reines Speichern
        # einer anderen Menüseite (gleicher Wert) ändert nichts.
        old_offset = getattr(self, "savings_offset", None)
        try:
            new_offset = float(opts.get(CONF_SAVINGS_OFFSET, DEFAULT_SAVINGS_OFFSET) or 0.0)
        except (TypeError, ValueError):
            new_offset = 0.0
        if (old_offset is not None and self._helper_offset is not None
                and new_offset != old_offset):
            self._helper_offset += new_offset - old_offset
            _LOGGER.info(
                "Ersparnis-Offset geändert (%.2f → %.2f €) — auf Helper-Offset angewendet",
                old_offset, new_offset,
            )
        self.savings_offset = new_offset

        # Energie-Korrekturen: werden auf die gezählten Summen aufgeschlagen,
        # negativ erlaubt (z. B. Einspeisezähler stand bei Inbetriebnahme nicht auf 0).
        self.energy_offset_self = float(opts.get(CONF_ENERGY_OFFSET_SELF, DEFAULT_ENERGY_OFFSET_SELF) or 0.0)
        self.energy_offset_export = float(opts.get(CONF_ENERGY_OFFSET_EXPORT, DEFAULT_ENERGY_OFFSET_EXPORT) or 0.0)
        # Einspeisezähler bei Inbetriebnahme: nur für den allerersten Start.
        self.export_meter_at_start = float(opts.get(CONF_EXPORT_METER_AT_START, DEFAULT_EXPORT_METER_AT_START) or 0.0)

        # Fixed price (ct/kWh → €/kWh) and cost breakdown
        self.fixed_price = opts.get(CONF_FIXED_PRICE, DEFAULT_FIXED_PRICE) / 100.0
        self.markup_factor = opts.get(CONF_MARKUP_FACTOR, DEFAULT_MARKUP_FACTOR)
        self.grid_fee = opts.get(CONF_GRID_FEE, DEFAULT_GRID_FEE) / 100.0  # ct → €
        self.taxes_levies = opts.get(CONF_TAXES_LEVIES, DEFAULT_TAXES_LEVIES) / 100.0  # ct → €
        self.vat_percent = opts.get(CONF_VAT_PERCENT, DEFAULT_VAT_PERCENT)

        # Stromkontingent
        self.quota_enabled = opts.get(CONF_QUOTA_ENABLED, DEFAULT_QUOTA_ENABLED)
        self.quota_yearly_kwh = opts.get(CONF_QUOTA_YEARLY_KWH, DEFAULT_QUOTA_YEARLY_KWH)
        self.quota_start_date_str = opts.get(CONF_QUOTA_START_DATE)
        self.quota_start_meter = opts.get(CONF_QUOTA_START_METER, DEFAULT_QUOTA_START_METER)
        self.quota_monthly_rate = opts.get(CONF_QUOTA_MONTHLY_RATE, DEFAULT_QUOTA_MONTHLY_RATE)
        # quota_seasonal entfernt — linearer Ansatz ist transparenter

        # Batterie
        self.battery_soc_entity = opts.get(CONF_BATTERY_SOC_ENTITY)
        self.battery_charge_entity = opts.get(CONF_BATTERY_CHARGE_ENTITY)
        self.battery_discharge_entity = opts.get(CONF_BATTERY_DISCHARGE_ENTITY)
        self.battery_capacity = opts.get(CONF_BATTERY_CAPACITY, DEFAULT_BATTERY_CAPACITY)
        self.battery_power_entity = opts.get(CONF_BATTERY_POWER_ENTITY)
        self.battery_power_invert = opts.get(CONF_BATTERY_POWER_INVERT, DEFAULT_BATTERY_POWER_INVERT)
        self.grid_power_entity = opts.get(CONF_GRID_POWER_ENTITY)
        self.battery_usable_pct = opts.get(CONF_BATTERY_USABLE_PCT, DEFAULT_BATTERY_USABLE_PCT)

        # Amortisation Helper (Pflicht für Persistenz)
        self.amortisation_helper = opts.get(CONF_AMORTISATION_HELPER)
        self.restore_from_helper = opts.get(CONF_RESTORE_FROM_HELPER, False)
        # Helper ist nur die Wahrheit, solange restore_from_helper aktiv ist
        if not self.restore_from_helper:
            self._helper_offset = None

        # Jährliche Kosten (Versicherung, Wartung etc.)
        self.yearly_cost = opts.get(CONF_YEARLY_COST, DEFAULT_YEARLY_COST)

        # Benchmark
        self.benchmark_enabled = opts.get(CONF_BENCHMARK_ENABLED, DEFAULT_BENCHMARK_ENABLED)
        self.benchmark_household_size = opts.get(CONF_BENCHMARK_HOUSEHOLD_SIZE, DEFAULT_BENCHMARK_HOUSEHOLD_SIZE)
        self.benchmark_country = opts.get(CONF_BENCHMARK_COUNTRY, DEFAULT_BENCHMARK_COUNTRY)
        self.benchmark_heatpump = opts.get(CONF_BENCHMARK_HEATPUMP, DEFAULT_BENCHMARK_HEATPUMP)
        self.benchmark_heatpump_entity = opts.get(CONF_BENCHMARK_HEATPUMP_ENTITY)
        self.benchmark_heatpump_date = opts.get(CONF_BENCHMARK_HEATPUMP_DATE)

        # Load Forecast
        self.forecast_enabled = opts.get(CONF_FORECAST_ENABLED, DEFAULT_FORECAST_ENABLED)
        self.forecast_weeks = opts.get(CONF_FORECAST_WEEKS, DEFAULT_FORECAST_WEEKS)
        self.forecast_modal_drop = opts.get(CONF_FORECAST_MODAL_DROP, DEFAULT_FORECAST_MODAL_DROP)
        self.forecast_hp_entity = opts.get(CONF_FORECAST_HP_ENTITY)
        self.forecast_ev_entity = opts.get(CONF_FORECAST_EV_ENTITY)

        # PV-Strings
        self.pv_strings = []  # list of (name, energy_entity_id, power_entity_id_or_None)
        for name_key, entity_key, power_key, kwp_key in PV_STRING_CONFIGS:
            s_name = (opts.get(name_key) or "").strip()
            s_entity = opts.get(entity_key)
            s_power = opts.get(power_key)
            s_kwp = opts.get(kwp_key, 0.0)
            try:
                s_kwp = float(s_kwp) if s_kwp else 0.0
            except (ValueError, TypeError):
                s_kwp = 0.0
            if s_name and s_entity:
                self.pv_strings.append((s_name, s_entity, s_power, s_kwp))
        self._string_entity_ids = {e for _, e, _, _ in self.pv_strings}
        self._string_power_entity_ids = {p for _, _, p, _ in self.pv_strings if p}

        # Signatur der Optionen, die bestimmen, WELCHE Entities angelegt werden
        # bzw. was nur beim Start aufgebaut wird → Änderung erfordert Reload
        self._structure_sig = _structure_signature(opts)

    @property
    def fixed_price_ct(self) -> float:
        """Fixpreis netto in ct/kWh."""
        return self.fixed_price * 100

    @property
    def has_itemized_costs(self) -> bool:
        """True if grid fee or taxes are configured (new system)."""
        return self.grid_fee > 0 or self.taxes_levies > 0

    @property
    def gross_price(self) -> float:
        """Gross electricity price in €/kWh."""
        if self.has_itemized_costs:
            net_total = self.current_electricity_price + self.grid_fee + self.taxes_levies
            return net_total * (1 + self.vat_percent / 100)
        return self.current_electricity_price * self.markup_factor

    @property
    def gross_price_ct(self) -> float:
        """Gross electricity price in ct/kWh."""
        return self.gross_price * 100

    def _convert_energy_to_kwh(self, entity_id: str, value: float) -> float:
        """Convert the entity's native energy value to kWh (Wh and MWh supported)."""
        state_obj = self.hass.states.get(entity_id)
        if state_obj:
            uom = (state_obj.attributes.get("unit_of_measurement") or "").strip()
            if uom in ("Wh", "wh"):
                return value / 1000
            # Case-sensitive on purpose: "mWh" (milli) must not match
            if uom == "MWh":
                return value * 1000
        return value

    def _convert_power_to_w(self, entity_id: str, value: float) -> float:
        """Convert the entity's native power value to W (kW and MW supported)."""
        state_obj = self.hass.states.get(entity_id)
        if state_obj:
            uom = (state_obj.attributes.get("unit_of_measurement") or "").strip()
            if uom in ("kW", "kw", "KW"):
                return value * 1000
            # Case-sensitive on purpose: "mW" (milli) must not match
            if uom == "MW":
                return value * 1_000_000
        return value

    def _convert_price_to_eur(self, price: float, unit: str, auto_detect: bool = False) -> float:
        """Konvertiert einen statischen Preis zu Euro/kWh (von Cent falls nötig)."""
        if auto_detect:
            return convert_price_to_eur(price)
        if unit == PRICE_UNIT_CENT:
            return price / 100.0
        return price

    def _convert_sensor_price_to_eur(self, entity_id: str, price: float, configured_unit: str | None) -> float:
        """Konvertiert einen Preis-SENSORWERT zu Euro/kWh (Befund #10).

        Bevorzugt die unit_of_measurement des Sensors (ct/kWh, €/kWh …), dann
        die konfigurierte Einheit, Auto-Detect nur ohne jede Einheit. Die
        konfigurierte Einheit "eur" ist Default aus älteren Versionen und daher
        nicht aussagekräftig — nur ein explizites "cent" wird übernommen.
        """
        uom = None
        state_obj = self.hass.states.get(entity_id)
        if state_obj:
            uom = state_obj.attributes.get("unit_of_measurement")
        unit = configured_unit if configured_unit == PRICE_UNIT_CENT else None
        return convert_price_to_eur(price, configured_unit=unit, sensor_uom=uom)

    def _get_entity_value(self, entity_id: str | None, fallback: float = 0.0) -> tuple[float, bool]:
        """Holt Wert von Entity oder verwendet Fallback."""
        if not entity_id:
            return fallback, True
        state = self.hass.states.get(entity_id)
        if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            try:
                return float(state.state), True
            except (ValueError, TypeError):
                pass
        return fallback, False

    @property
    def current_electricity_price(self) -> float:
        """Aktueller Netto-Strompreis in €/kWh (aus Sensor oder statischem Fixpreis)."""
        if self.electricity_price_entity:
            raw_price, is_available = self._get_entity_value(
                self.electricity_price_entity, self.fixed_price
            )
            self._price_sensor_available = is_available
            if is_available:
                # Einheit aus dem Sensor bzw. der Konfiguration; Auto-Detect nur ohne Einheit
                price_eur = self._convert_sensor_price_to_eur(
                    self.electricity_price_entity, raw_price,
                    self.electricity_price_unit if self._electricity_price_unit_configured else None,
                )
                self._last_known_electricity_price = price_eur
                return price_eur
            elif self._last_known_electricity_price is not None:
                return self._last_known_electricity_price
        self._price_sensor_available = True
        return self.fixed_price

    @property
    def current_feed_in_tariff(self) -> float:
        """Aktuelle Einspeisevergütung in €/kWh."""
        if self.feed_in_tariff_entity:
            raw_tariff, is_available = self._get_entity_value(
                self.feed_in_tariff_entity, self.feed_in_tariff
            )
            self._tariff_sensor_available = is_available
            if is_available:
                # Einheit aus dem Sensor bzw. der Konfiguration; Auto-Detect nur ohne Einheit
                tariff_eur = self._convert_sensor_price_to_eur(
                    self.feed_in_tariff_entity, raw_tariff, self.feed_in_tariff_unit,
                )
                self._last_known_feed_in_tariff = tariff_eur
                return tariff_eur
            elif self._last_known_feed_in_tariff is not None:
                return self._last_known_feed_in_tariff
        self._tariff_sensor_available = True
        return self._convert_price_to_eur(self.feed_in_tariff, self.feed_in_tariff_unit, auto_detect=False)

    # =========================================================================
    # ENERGIE PROPERTIES
    # =========================================================================

    @property
    def pv_production_kwh(self) -> float:
        """Aktuelle PV-Produktion vom Sensor."""
        return self._pv_production_kwh

    @property
    def grid_export_kwh(self) -> float:
        """Aktuelle Netzeinspeisung vom Sensor."""
        return self._grid_export_kwh

    @property
    def grid_import_kwh(self) -> float:
        """Aktueller Netzbezug vom Sensor."""
        return self._grid_import_kwh

    @property
    def consumption_kwh(self) -> float:
        """Aktueller Verbrauch vom Sensor."""
        return self._consumption_kwh

    # --- PV-Leistung (W) + Ueberschuss --------------------------------------
    @property
    def pv_power(self) -> float:
        """Aktuelle PV-Leistung in W (falls pv_power_entity konfiguriert)."""
        return self._pv_power

    @property
    def house_power(self) -> float:
        """Aktueller Hausverbrauch in W (falls house_power_entity konfiguriert)."""
        return self._house_power

    @property
    def shiftable_load_power(self) -> float:
        """Aktuelle Last des PV-gesteuerten Verbrauchers (W) — 0 wenn nicht konfiguriert."""
        if not self.shiftable_load_entity:
            return 0.0
        return self._shiftable_load_power

    @property
    def effective_house_power(self) -> float:
        """Hausverbrauch OHNE die shiftable_load (W) — Anti-Selbstaufzehrung.

        Wenn ein PV-gesteuerter Verbraucher laeuft, wuerde seine eigene Last die
        Surplus-Rechnung verfaelschen — er wuerde sich selbst durch die eigene Last
        unter die Schwelle treiben und pendeln. Daher wird seine Last hier
        abgezogen: 'was der Rest des Hauses verbraucht'.
        """
        return max(0.0, self._house_power - self.shiftable_load_power)

    @property
    def current_pv_surplus_w(self) -> float:
        """Aktueller PV-Ueberschuss (W) = pv_power - effective_house_power, clamp >= 0.

        PV-Leistung und Hausverbrauch-Sensor muessen konfiguriert sein, sonst 0.
        Wenn shiftable_load_entity konfiguriert ist, wird seine Last vom
        Hausverbrauch ausgeklammert (Anti-Selbstaufzehrung).
        """
        if not (self.pv_power_entity and self.house_power_entity):
            return 0.0
        return max(0.0, self._pv_power - self.effective_house_power)

    @property
    def pv_peak_power(self) -> float:
        """PV-Anlagen-Peakleistung in W (Fallback-Kette).

        Reihenfolge:
        1. User-Override (Config-Feld pv_peak_power, falls explizit gesetzt)
        2. Summe konfigurierte kWp aus PV-Strings × 1000
        3. Gemessener Gesamt-Peak (get_total_peak_kw) × 1000
        4. Default 10000 W (10 kWp Faustwert)
        """
        if self._configured_pv_peak_power:
            try:
                return float(self._configured_pv_peak_power)
            except (ValueError, TypeError):
                pass
        # PV-Strings konfigurierte kWp
        kwp = self.total_installed_kwp
        if kwp > 0:
            return kwp * 1000.0
        # Gemessener Peak
        peak_kw = self.get_total_peak_kw()
        if peak_kw and peak_kw > 0:
            return peak_kw * 1000.0
        return DEFAULT_PV_PEAK_POWER

    @property
    def pv_peak_power_source(self) -> str:
        """Quelle der Peak-Leistung (fuer Diagnose)."""
        if self._configured_pv_peak_power:
            return "user_override"
        if self.total_installed_kwp > 0:
            return "pv_strings_kwp"
        peak_kw = self.get_total_peak_kw()
        if peak_kw and peak_kw > 0:
            return "measured_peak"
        return "default"

    @property
    def surplus_thresholds_w(self) -> dict[str, float]:
        """Auto-derived ON-Schwellen pro Stufe (ratio * pv_peak_power)."""
        return {key: self.pv_peak_power * ratio for key, ratio in SURPLUS_RATIOS.items()}

    @property
    def self_consumption_kwh(self) -> float:
        """Gesamter Eigenverbrauch: gezählt plus Korrektur aus den Optionen."""
        return max(0.0, self._total_self_consumption_kwh + self.energy_offset_self)

    @property
    def feed_in_kwh(self) -> float:
        """Gesamte Einspeisung: gezählt plus Korrektur aus den Optionen."""
        return max(0.0, self._total_feed_in_kwh + self.energy_offset_export)

    @property
    def tracked_grid_import_kwh(self) -> float:
        """Getrackte Netzbezug-kWh für Durchschnittsberechnung."""
        return self._tracked_grid_import_kwh

    @property
    def total_grid_import_cost(self) -> float:
        """Gesamtkosten Netzbezug in €."""
        return self._total_grid_import_cost

    # =========================================================================
    # STROMPREIS-DURCHSCHNITT
    # =========================================================================

    @property
    def average_electricity_price(self) -> float | None:
        """Gewichteter durchschnittlicher Strompreis in €/kWh."""
        if self._tracked_grid_import_kwh <= 0:
            return None
        return self._total_grid_import_cost / self._tracked_grid_import_kwh

    @property
    def average_electricity_price_ct(self) -> float | None:
        """Gewichteter durchschnittlicher Strompreis in ct/kWh."""
        avg = self.average_electricity_price
        if avg is None:
            return None
        return avg * 100

    @property
    def daily_average_price_ct(self) -> float | None:
        """Täglicher gewichteter Durchschnittspreis in ct/kWh."""
        if self._daily_grid_import_kwh <= 0:
            return None
        return (self._daily_grid_import_cost / self._daily_grid_import_kwh) * 100

    @property
    def monthly_average_price_ct(self) -> float | None:
        """Monatlicher gewichteter Durchschnittspreis in ct/kWh."""
        if self._monthly_grid_import_kwh <= 0:
            return None
        return (self._monthly_grid_import_cost / self._monthly_grid_import_kwh) * 100

    @property
    def daily_grid_import_kwh(self) -> float:
        """Täglicher Netzbezug in kWh."""
        return self._daily_grid_import_kwh

    @property
    def daily_grid_import_cost(self) -> float:
        """Tägliche Netzbezugskosten in €."""
        return self._daily_grid_import_cost

    @property
    def daily_feed_in_earnings(self) -> float:
        """Tägliche Einspeisevergütung in €."""
        return self._daily_feed_in_earnings

    @property
    def daily_feed_in_kwh(self) -> float:
        """Tägliche Einspeisung in kWh."""
        return self._daily_feed_in_kwh

    @property
    def daily_net_electricity_cost(self) -> float:
        """Tägliche Netto-Stromkosten (Einkauf minus Verkauf) in €."""
        return self._daily_grid_import_cost - self._daily_feed_in_earnings

    @property
    def daily_last_reset(self) -> datetime:
        """last_reset der Tagessensoren: lokale Mitternacht des Tracking-Tages.

        state_class TOTAL ohne last_reset würde den Mitternachts-Reset als
        negatives Delta in die Langzeitstatistik buchen (Befund #5).
        """
        now = dt_util.now()
        return start_of_day(self._daily_tracking_date or now.date(), now.tzinfo)

    @property
    def monthly_grid_import_kwh(self) -> float:
        """Monatlicher Netzbezug in kWh."""
        return self._monthly_grid_import_kwh

    @property
    def monthly_grid_import_cost(self) -> float:
        """Monatliche Netzbezugskosten in €."""
        return self._monthly_grid_import_cost

    # =========================================================================
    # STROMKONTINGENT
    # =========================================================================

    @property
    def quota_start_date(self) -> date | None:
        """Startdatum der Kontingent-Periode."""
        if not self.quota_start_date_str:
            return None
        try:
            if isinstance(self.quota_start_date_str, str):
                return datetime.fromisoformat(self.quota_start_date_str).date()
            return self.quota_start_date_str
        except (ValueError, TypeError):
            return None

    @property
    def quota_end_date(self) -> date | None:
        """Enddatum der Kontingent-Periode (Start + 1 Jahr)."""
        start = self.quota_start_date
        if start is None:
            return None
        from datetime import timedelta
        return start + timedelta(days=365)

    @property
    def quota_days_total(self) -> int:
        """Gesamttage der Periode (365)."""
        return 365

    @property
    def quota_days_elapsed(self) -> int:
        """Vergangene Tage seit Periodenbeginn (Starttag = Tag 1)."""
        start = self.quota_start_date
        if start is None:
            return 0
        elapsed = (dt_util.now().date() - start).days
        if elapsed < 0:
            return 0
        return min(elapsed + 1, self.quota_days_total)

    @property
    def quota_days_remaining(self) -> int:
        """Verbleibende Tage in der Periode."""
        return max(0, self.quota_days_total - self.quota_days_elapsed)

    @property
    def quota_consumed_kwh(self) -> float:
        """Verbrauchte kWh seit Periodenbeginn (Zählerstand - Startwert)."""
        if not self.quota_enabled or self.quota_start_date is None:
            return 0.0
        current_meter = self._grid_import_kwh
        consumed = current_meter - self.quota_start_meter
        return max(0.0, consumed)

    @property
    def quota_remaining_kwh(self) -> float:
        """Verbleibendes Kontingent in kWh."""
        return self.quota_yearly_kwh - self.quota_consumed_kwh

    @property
    def quota_consumed_percent(self) -> float:
        """Verbrauchter Anteil des Kontingents in Prozent."""
        if self.quota_yearly_kwh <= 0:
            return 0.0
        return min(100.0, (self.quota_consumed_kwh / self.quota_yearly_kwh) * 100)

    @property
    def quota_expected_kwh(self) -> float:
        """Soll-Verbrauch (linear, Starttag = Tag 1)."""
        if self.quota_days_total <= 0:
            return 0.0
        start = self.quota_start_date
        if start is None or dt_util.now().date() < start:
            return 0.0
        return (self.quota_days_elapsed / self.quota_days_total) * self.quota_yearly_kwh

    @property
    def quota_reserve_kwh(self) -> float:
        """Reserve: Soll minus Ist. Positiv = unter Budget, negativ = drüber."""
        return self.quota_expected_kwh - self.quota_consumed_kwh

    @property
    def quota_daily_budget_kwh(self) -> float | None:
        """Tagesbudget: Restmenge / Resttage (steigt wenn du sparst, sinkt wenn du mehr verbrauchst)."""
        remaining_days = self.quota_days_remaining
        if remaining_days <= 0:
            return None
        return self.quota_remaining_kwh / remaining_days

    @property
    def quota_today_consumed_kwh(self) -> float:
        """Heutiger Verbrauch aus Zählerstand (robust gegen Restarts)."""
        if self._grid_import_kwh <= 0:
            return 0.0
        # Am Starttag: Start-Meter verwenden (unabhängig von Persistierung)
        day_start = self._quota_day_start_meter
        qs = self.quota_start_date
        if (self.quota_enabled and qs is not None
                and dt_util.now().date() == qs and self.quota_start_meter > 0):
            day_start = self.quota_start_meter
        if day_start <= 0:
            return 0.0
        return max(0.0, self._grid_import_kwh - day_start)

    @property
    def quota_today_remaining_kwh(self) -> float | None:
        """Verbleibendes Tagesbudget: Budget minus heutiger Verbrauch (zählerstandbasiert)."""
        budget = self.quota_daily_budget_kwh
        if budget is None:
            return None
        return budget - self.quota_today_consumed_kwh

    @property
    def quota_forecast_kwh(self) -> float | None:
        """Hochrechnung: Verbrauch am Periodenende.

        Saisonal (Vorjahresverlauf der Restperiode, skaliert), sobald genug
        Recorder-Statistik da ist, sonst linear nach aktuellem Tempo.
        """
        seasonal = self._quota_seasonal
        if seasonal is not None:
            forecast, _factor = seasonal_quota_forecast(
                self.quota_consumed_kwh,
                seasonal["last_year_rest_kwh"],
                seasonal["recent_kwh"],
                seasonal["recent_last_year_kwh"],
            )
            return forecast
        return self.quota_forecast_linear_kwh

    @property
    def quota_forecast_linear_kwh(self) -> float | None:
        """Lineare Hochrechnung (aktuelles Durchschnittstempo × 365)."""
        days_elapsed = self.quota_days_elapsed
        if days_elapsed <= 0:
            return None
        return (self.quota_consumed_kwh / days_elapsed) * self.quota_days_total

    @property
    def quota_forecast_method(self) -> str:
        """'seasonal' oder 'linear'."""
        return "seasonal" if self._quota_seasonal is not None else "linear"

    @property
    def quota_seasonal_info(self) -> dict[str, Any] | None:
        """Kennzahlen der saisonalen Prognose (für Attribute)."""
        seasonal = self._quota_seasonal
        if seasonal is None:
            return None
        _forecast, factor = seasonal_quota_forecast(
            self.quota_consumed_kwh,
            seasonal["last_year_rest_kwh"],
            seasonal["recent_kwh"],
            seasonal["recent_last_year_kwh"],
        )
        return {
            "last_year_rest_kwh": round(seasonal["last_year_rest_kwh"], 0),
            "recent_kwh": round(seasonal["recent_kwh"], 0),
            "recent_last_year_kwh": round(seasonal["recent_last_year_kwh"], 0),
            "recent_days": QUOTA_SEASONAL_RECENT_DAYS,
            "seasonal_factor": round(factor, 2),
            "updated": seasonal["updated"],
        }

    @property
    def quota_on_track(self) -> bool:
        """True, wenn das Kontingent voraussichtlich reicht.

        Mit saisonaler Prognose zählt die Prognose, sonst die lineare Reserve.
        """
        if self._quota_seasonal is not None:
            forecast = self.quota_forecast_kwh
            return forecast is None or forecast <= self.quota_yearly_kwh
        return self.quota_reserve_kwh >= 0

    @property
    def quota_status_text(self) -> str:
        """Status-Text für Kontingent."""
        if not self.quota_enabled or self.quota_start_date is None:
            return "Nicht konfiguriert"
        if self._quota_seasonal is not None:
            forecast = self.quota_forecast_kwh
            if forecast is not None:
                diff = forecast - self.quota_yearly_kwh
                if diff > 0:
                    return f"Prognose über Kontingent (+{diff:.0f} kWh)"
                return f"Im Budget (Prognose {abs(diff):.0f} kWh darunter)"
        reserve = self.quota_reserve_kwh
        if reserve >= 0:
            return f"Im Budget (+{reserve:.0f} kWh Reserve)"
        else:
            return f"Über Budget ({reserve:.0f} kWh)"

    # =========================================================================
    # AMORTISATION
    # =========================================================================

    @property
    def savings_self_consumption(self) -> float:
        """Ersparnis durch Eigenverbrauch inkl. Korrektur.

        Die Korrektur (kWh) wird NICHT mehr laufend mit dem aktuellen Preis
        multipliziert — bei dynamischem Preis (EPEX) schwankte die Gesamtersparnis
        sonst mit dem Börsenpreis um Tausende Euro (Issue #19). Ihr €-Wert wird
        beim Setzen/Ändern festgeschrieben, siehe _fix_offset_valuation().
        """
        if self.energy_offset_self == 0 and not self._offset_self_applied_kwh:
            return self._accumulated_savings_self
        return self._accumulated_savings_self + offset_value_eur(
            self.energy_offset_self,
            self._offset_self_applied_kwh,
            self._offset_self_eur,
            self.gross_price,
        )

    @property
    def feed_in_statistic_eur(self) -> float | None:
        """Erlös aus der konfigurierten Statistik, None wenn (noch) nicht gelesen."""
        value = self._feed_in_statistic_value
        if value is None or value[0] != self.feed_in_statistic:
            return None
        return value[1]

    @property
    def earnings_feed_in(self) -> float:
        """Einnahmen durch Einspeisung inkl. Korrektur (€-Wert festgeschrieben, Issue #19).

        Mit Erlös-Statistik gilt deren Summe: Sie rechnet jeden Monat mit seinem
        eigenen Tarif und korrigiert auch rückwirkend, der Akkumulator kennt nur
        den Tarif zum Zeitpunkt der Einspeisung. Die kWh-Korrektur entfällt dann.
        """
        if (from_statistic := self.feed_in_statistic_eur) is not None:
            return from_statistic
        if self.energy_offset_export == 0 and not self._offset_export_applied_kwh:
            return self._accumulated_earnings_feed
        return self._accumulated_earnings_feed + offset_value_eur(
            self.energy_offset_export,
            self._offset_export_applied_kwh,
            self._offset_export_eur,
            self.current_feed_in_tariff,
        )

    def _price_source_ready(self, entity_id: str | None, last_known: float | None) -> bool:
        """True, wenn der Preis NICHT nur der statische Fallback wäre.

        Ohne Preissensor gilt der statische Preis. Mit Preissensor muss er
        verfügbar sein oder ein zuletzt bekannter Wert vorliegen.
        """
        if not entity_id:
            return True
        _, available = self._get_entity_value(entity_id)
        return available or last_known is not None

    def _fix_offset_valuation(self) -> None:
        """Schreibt den €-Wert der Energie-Korrekturen fest (Issue #19).

        - Erstbewertung (Neuinstallation / Update von < 2.6.0): einmalig mit dem
          jetzt gültigen Preis, danach fix.
        - kWh-Offset in den Optionen geändert: nur das Delta wird mit dem jetzt
          gültigen Preis bewertet, der bisherige Betrag bleibt.
        Ist ein Preissensor konfiguriert, aber (noch) nicht verfügbar und kein
        letzter Preis bekannt, wird die Bewertung verschoben — sonst würde mit
        dem statischen Fallback-Preis festgeschrieben.
        """
        if (self._offset_self_applied_kwh != self.energy_offset_self
                or self._offset_self_eur is None):
            price = self.gross_price
            if self._price_source_ready(self.electricity_price_entity,
                                        self._last_known_electricity_price):
                self._offset_self_applied_kwh, self._offset_self_eur = revalue_energy_offset(
                    self.energy_offset_self,
                    self._offset_self_applied_kwh,
                    self._offset_self_eur,
                    price,
                )
                _LOGGER.info(
                    "Korrektur Eigenverbrauch festgeschrieben: %.2f kWh = %.2f € (Preis %.4f €/kWh)",
                    self._offset_self_applied_kwh, self._offset_self_eur, price,
                )
        if (self._offset_export_applied_kwh != self.energy_offset_export
                or self._offset_export_eur is None):
            tariff = self.current_feed_in_tariff
            if self._price_source_ready(self.feed_in_tariff_entity,
                                        self._last_known_feed_in_tariff):
                self._offset_export_applied_kwh, self._offset_export_eur = revalue_energy_offset(
                    self.energy_offset_export,
                    self._offset_export_applied_kwh,
                    self._offset_export_eur,
                    tariff,
                )
                _LOGGER.info(
                    "Korrektur Einspeisung festgeschrieben: %.2f kWh = %.2f € (Tarif %.4f €/kWh)",
                    self._offset_export_applied_kwh, self._offset_export_eur, tariff,
                )

    @property
    def total_yearly_costs(self) -> float:
        """Kumulative jährliche Kosten seit Installation (Versicherung, Wartung etc.)."""
        if self.yearly_cost <= 0:
            return 0.0
        days = self.days_since_installation
        if days <= 0:
            return 0.0
        return self.yearly_cost * days / 365.0

    @property
    def effective_savings_offset(self) -> float:
        """Wirksamer Ersparnis-Offset: Helper-Offset (falls restored), sonst Options-Offset."""
        if self._helper_offset is not None:
            return self._helper_offset
        return self.savings_offset

    @property
    def total_savings(self) -> float:
        """Gesamtersparnis inkl. manuellem Offset, abzüglich jährlicher Kosten."""
        base = self.savings_self_consumption + self.earnings_feed_in
        return base + self.effective_savings_offset - self.total_yearly_costs

    @property
    def has_installation_cost(self) -> bool:
        """True wenn Anschaffungskosten hinterlegt sind."""
        return self.installation_cost > 0

    @property
    def amortisation_percent(self) -> float | None:
        """Amortisation in Prozent, None ohne hinterlegte Anschaffungskosten."""
        if not self.has_installation_cost:
            return None
        return min(100.0, (self.total_savings / self.installation_cost) * 100)

    @property
    def remaining_cost(self) -> float | None:
        """Restbetrag bis zur Amortisation, None ohne Anschaffungskosten."""
        if not self.has_installation_cost:
            return None
        return max(0.0, self.installation_cost - self.total_savings)

    @property
    def is_amortised(self) -> bool:
        """True wenn vollständig amortisiert. Ohne Kosten ist nichts amortisiert."""
        return self.has_installation_cost and self.total_savings >= self.installation_cost

    @property
    def _current_self_consumption_kwh(self) -> float:
        """Aktueller Eigenverbrauch in kWh (Batterie-kompatibel).

        Bevorzugt: Verbrauch - Netzbezug (korrekt bei Batterie-Systemen).
        Fallback: PV - Export (nur korrekt ohne Batterie).
        """
        if self.consumption_entity and self._consumption_kwh > 0 and self.grid_import_entity:
            return max(0.0, self._consumption_kwh - self._grid_import_kwh)
        return max(0.0, self._pv_production_kwh - self._grid_export_kwh)

    @property
    def self_consumption_ratio(self) -> float:
        """Eigenverbrauchsquote (%) - Anteil der PV-Produktion der selbst verbraucht wird."""
        total_pv = self.self_consumption_kwh + self.feed_in_kwh
        if total_pv <= 0:
            return 0.0
        return min(100.0, (self.self_consumption_kwh / total_pv) * 100)

    @property
    def autarky_rate(self) -> float | None:
        """Autarkiegrad (%) - Anteil des Verbrauchs der durch PV gedeckt wird."""
        if self.self_consumption_kwh <= 0:
            return None
        total_consumption = self.self_consumption_kwh + self._tracked_grid_import_kwh
        if total_consumption <= 0:
            return None
        return min(100.0, (self.self_consumption_kwh / total_consumption) * 100)

    @property
    def co2_saved_kg(self) -> float:
        """Eingesparte CO2-Emissionen in kg."""
        return self.self_consumption_kwh * CO2_FACTOR_GRID

    # =========================================================================
    # BATTERIE
    # =========================================================================

    @property
    def battery_soc(self) -> float | None:
        """Batterie-Ladestand in %."""
        if not self.battery_soc_entity:
            return None
        val, ok = self._get_entity_value(self.battery_soc_entity)
        return val if ok else None

    @property
    def battery_charge_total(self) -> float | None:
        """Gesamt-Ladung in kWh."""
        if not self.battery_charge_entity:
            return None
        val, ok = self._get_entity_value(self.battery_charge_entity)
        if not ok:
            return None
        return self._convert_energy_to_kwh(self.battery_charge_entity, val)

    @property
    def battery_discharge_total(self) -> float | None:
        """Gesamt-Entladung in kWh."""
        if not self.battery_discharge_entity:
            return None
        val, ok = self._get_entity_value(self.battery_discharge_entity)
        if not ok:
            return None
        return self._convert_energy_to_kwh(self.battery_discharge_entity, val)

    @property
    def battery_efficiency(self) -> float | None:
        """Batterie-Effizienz in % (Entladung / Ladung × 100)."""
        charge = self.battery_charge_total
        discharge = self.battery_discharge_total
        if charge is None or discharge is None or charge <= 0:
            return None
        return (discharge / charge) * 100

    @property
    def battery_cycles_estimate(self) -> float | None:
        """Geschätzte Zyklen (Gesamt-Ladung / Kapazität)."""
        charge = self.battery_charge_total
        if charge is None or self.battery_capacity <= 0:
            return None
        return charge / self.battery_capacity

    @property
    def battery_power_w(self) -> float | None:
        """Instantaneous battery power in W. Positive = charging, negative = discharging.
        Primary source: a dedicated power entity. Fallback: derive from the energy
        balance PV - house - grid (needs a grid power entity)."""
        if self.battery_power_entity:
            val, ok = self._get_entity_value(self.battery_power_entity)
            if not ok:
                return None
            val = self._convert_power_to_w(self.battery_power_entity, val)
            return -val if self.battery_power_invert else val
        # Fallback derivation (grid convention: positive = feed-in/export)
        if self.grid_power_entity:
            grid, ok = self._get_entity_value(self.grid_power_entity)
            if not ok:
                return None
            grid = self._convert_power_to_w(self.grid_power_entity, grid)
            derived = self.pv_power - self.effective_house_power - grid
            return -derived if self.battery_power_invert else derived
        return None

    @property
    def battery_usable_capacity_kwh(self) -> float:
        """Usable capacity (kWh), accounting for depth of discharge."""
        return self.battery_capacity * (self.battery_usable_pct / 100.0)

    def battery_runtime(self) -> dict | None:
        """Combined battery runtime estimate.
        Returns {mode, hours, power_w, quelle, ready_at} or None.
        Charging -> time to full, discharging -> time to empty, idle -> hours None.
        Averages the power over a 10-minute window so the displayed time is stable
        and reflects the recent average draw, not the instantaneous flicker."""
        soc = self.battery_soc
        raw = self.battery_power_w
        if soc is None or raw is None:
            return None
        now = datetime.now()
        self._battery_power_samples.append((now, raw))
        self._battery_power_samples = [
            (t, v) for (t, v) in self._battery_power_samples
            if (now - t).total_seconds() <= 600.0
        ]
        p = sum(v for _, v in self._battery_power_samples) / len(self._battery_power_samples)
        quelle = "direkt" if self.battery_power_entity else "berechnet"
        if abs(p) < 50.0:  # idle -> avoid division by ~0
            return {"mode": "idle", "hours": None, "power_w": round(p), "quelle": quelle, "ready_at": None}
        usable = self.battery_usable_capacity_kwh
        if usable <= 0:
            return None
        if p > 0:  # charging -> time to full
            remaining_kwh = usable * max(0.0, 100.0 - soc) / 100.0
            hours = remaining_kwh / (p / 1000.0)
            mode = "laden"
        else:      # discharging -> time to empty
            remaining_kwh = usable * max(0.0, soc) / 100.0
            hours = remaining_kwh / (abs(p) / 1000.0)
            mode = "entladen"
        hours = max(0.0, hours)
        ready_at = (dt_util.now() + timedelta(hours=hours)).strftime("%H:%M")
        return {"mode": mode, "hours": hours, "power_w": round(p), "quelle": quelle, "ready_at": ready_at}

    # =========================================================================
    # ROI
    # =========================================================================

    @property
    def roi_percent(self) -> float | None:
        """Return on Investment in % (negativ vor, positiv nach Amortisation)."""
        if self.installation_cost <= 0:
            return None
        return ((self.total_savings - self.installation_cost) / self.installation_cost) * 100

    @property
    def annual_roi_percent(self) -> float | None:
        """Jährliche Rendite in %: Ersparnis pro Jahr / Investition."""
        return annual_yield_percent(
            self.total_savings, self.installation_cost, self.days_since_installation
        )

    @property
    def days_since_installation(self) -> int:
        """Tage seit Installation (oder erstem Tracking)."""
        if self.installation_date:
            try:
                if isinstance(self.installation_date, str):
                    install_date = datetime.fromisoformat(self.installation_date).date()
                else:
                    install_date = self.installation_date
                return (dt_util.now().date() - install_date).days
            except (ValueError, TypeError):
                pass
        return self.days_tracking

    @property
    def days_tracking(self) -> int:
        """Tage seit erstem Tracking (unabhängig von Installationsdatum)."""
        if self._first_seen_date:
            return (dt_util.now().date() - self._first_seen_date).days
        return 0

    @property
    def average_daily_savings(self) -> float:
        """Durchschnittliche tägliche Ersparnis."""
        days = self.days_since_installation
        if days <= 0:
            return 0.0
        return self.total_savings / days

    @property
    def average_monthly_savings(self) -> float:
        """Durchschnittliche monatliche Ersparnis."""
        return self.average_daily_savings * 30.44

    @property
    def average_yearly_savings(self) -> float:
        """Durchschnittliche jährliche Ersparnis."""
        return self.average_daily_savings * 365

    @property
    def estimated_remaining_days(self) -> int | None:
        """Geschätzte verbleibende Tage bis Amortisation."""
        if not self.has_installation_cost:
            return None
        if self.is_amortised:
            return 0
        daily_avg = self.average_daily_savings
        if daily_avg <= 0:
            return None
        return int(self.remaining_cost / daily_avg)

    @property
    def estimated_payback_date(self) -> date | None:
        """Geschätztes Amortisationsdatum."""
        remaining = self.estimated_remaining_days
        if remaining is None:
            return None
        if remaining == 0:
            return dt_util.now().date()
        from datetime import timedelta
        return dt_util.now().date() + timedelta(days=remaining)

    @property
    def status_text(self) -> str:
        """Status-Text für Anzeige."""
        if not self.has_installation_cost:
            return "Anschaffungskosten nicht hinterlegt"
        if self.is_amortised:
            profit = self.total_savings - self.installation_cost
            return f"Amortisiert! +{profit:.2f}€ Gewinn"
        else:
            return f"{self.amortisation_percent:.1f}% amortisiert"

    # =========================================================================
    # BENCHMARK
    # =========================================================================

    @property
    def benchmark_avg_consumption_kwh(self) -> int:
        """Referenz-Haushaltsstrom (OHNE WP) aus Benchmark-Tabelle."""
        country_data = BENCHMARK_CONSUMPTION.get(self.benchmark_country, BENCHMARK_CONSUMPTION["AT"])
        size = max(1, min(6, self.benchmark_household_size))
        return country_data.get(size, country_data[3])

    @property
    def benchmark_avg_heatpump_kwh(self) -> int | None:
        """WP-Referenzverbrauch (nur wenn WP aktiv)."""
        if not self.benchmark_heatpump:
            return None
        return BENCHMARK_HEATPUMP_CONSUMPTION.get(self.benchmark_country, BENCHMARK_HEATPUMP_CONSUMPTION["AT"])

    @property
    def benchmark_own_annual_consumption_kwh(self) -> float | None:
        """Gesamtverbrauch hochgerechnet auf 1 Jahr (inkl. WP).

        Verwendet Rolling-12-Month Buckets wenn 12 Monate vorhanden,
        sonst Extrapolation seit Benchmark-Start.
        """
        # Bucket-basiert (12 Monate vorhanden)
        if len(self._monthly_buckets) >= 12:
            total = sum(
                b.get("self_consumption", 0.0) + b.get("grid_import", 0.0)
                for b in self._monthly_buckets.values()
            )
            if 0 < total < 100_000:
                return total
        # Fallback: Extrapolation
        if self._benchmark_start_date is None:
            return None
        days = max(1, (dt_util.now().date() - self._benchmark_start_date).days)
        consumption = (
            (self._total_self_consumption_kwh - self._benchmark_start_self_consumption)
            + (self._tracked_grid_import_kwh - self._benchmark_start_grid_import)
        )
        if consumption <= 0:
            return None
        total_annual = consumption / days * 365
        if total_annual > 100_000:
            return None
        return total_annual

    @property
    def benchmark_annual_grid_import_kwh(self) -> float | None:
        """Jährlicher Netzbezug hochgerechnet (seit Benchmark-Start)."""
        if len(self._monthly_buckets) >= 12:
            grid = sum(b.get("grid_import", 0.0) for b in self._monthly_buckets.values())
            if 0 < grid < 100_000:
                return grid
        # Fallback: Extrapolation
        if self._benchmark_start_date is None:
            return None
        days = max(1, (dt_util.now().date() - self._benchmark_start_date).days)
        grid_since_start = self._tracked_grid_import_kwh - self._benchmark_start_grid_import
        if grid_since_start <= 0:
            return None
        annual = grid_since_start / days * 365
        if annual > 100_000:
            return None
        return annual

    @property
    def benchmark_own_heatpump_kwh(self) -> float | None:
        """WP-Jahresverbrauch hochgerechnet auf 1 Jahr.

        Priorität:
        1. Rolling 12-Monats-Buckets (genaueste Methode)
        2. Konfiguriertes WP-Datum + Gesamt-Sensorwert
        3. Delta-Tracking Extrapolation (Fallback)
        """
        if not self.benchmark_heatpump or not self.benchmark_heatpump_entity:
            return None
        # Bucket-basiert (beste Genauigkeit bei 12 Monaten)
        if len(self._monthly_buckets) >= 12:
            wp_total = sum(b.get("wp", 0.0) for b in self._monthly_buckets.values())
            if wp_total > 0:
                return wp_total
        # WP-Datum konfiguriert: Nutze aktuellen Sensorwert / Betriebstage
        if self.benchmark_heatpump_date:
            try:
                if isinstance(self.benchmark_heatpump_date, str):
                    wp_start = datetime.fromisoformat(self.benchmark_heatpump_date).date()
                else:
                    wp_start = self.benchmark_heatpump_date
                wp_days = max(1, (dt_util.now().date() - wp_start).days)
                state = self.hass.states.get(self.benchmark_heatpump_entity)
                if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    total_kwh = self._convert_energy_to_kwh(
                        self.benchmark_heatpump_entity, float(state.state)
                    )
                    if 0 < total_kwh < 500_000:
                        return (total_kwh / wp_days) * 365
            except (ValueError, TypeError):
                pass
        # Fallback: Delta-Tracking Extrapolation
        if self._wp_first_seen_date is None or self._tracked_wp_kwh <= 0:
            return None
        wp_days = max(1, (dt_util.now().date() - self._wp_first_seen_date).days)
        return self._tracked_wp_kwh / wp_days * 365

    @property
    def benchmark_household_consumption_kwh(self) -> float | None:
        """Haushaltsverbrauch ohne WP, hochgerechnet auf 1 Jahr."""
        total = self.benchmark_own_annual_consumption_kwh
        if total is None:
            return None
        wp = self.benchmark_own_heatpump_kwh or 0.0
        wp = min(wp, total)  # WP kann nicht mehr als Gesamtverbrauch sein
        return total - wp

    @property
    def benchmark_consumption_vs_avg(self) -> float | None:
        """Vergleich Haushaltsverbrauch (ohne WP) vs. Durchschnitt in %."""
        household = self.benchmark_household_consumption_kwh
        if household is None:
            return None
        avg = self.benchmark_avg_consumption_kwh
        if avg <= 0:
            return None
        return (household - avg) / avg * 100

    @property
    def benchmark_heatpump_vs_avg(self) -> float | None:
        """Vergleich WP-Verbrauch vs. WP-Durchschnitt in %."""
        own_wp = self.benchmark_own_heatpump_kwh
        if own_wp is None:
            return None
        avg_wp = self.benchmark_avg_heatpump_kwh
        if avg_wp is None or avg_wp <= 0:
            return None
        return (own_wp - avg_wp) / avg_wp * 100

    @property
    def benchmark_co2_avoided_kg(self) -> float | None:
        """CO2-Einsparung durch PV pro Jahr (kg)."""
        co2_factor = BENCHMARK_CO2_FACTORS.get(self.benchmark_country, BENCHMARK_CO2_FACTORS["AT"])
        # Bucket-basiert
        if len(self._monthly_buckets) >= 12:
            annual_pv = sum(
                b.get("self_consumption", 0.0) + b.get("feed_in", 0.0)
                for b in self._monthly_buckets.values()
            )
            if 0 < annual_pv < 100_000:
                return annual_pv * co2_factor
        # Fallback: Extrapolation
        if self._benchmark_start_date is None:
            return None
        days = max(1, (dt_util.now().date() - self._benchmark_start_date).days)
        pv_since_start = (
            (self._total_self_consumption_kwh - self._benchmark_start_self_consumption)
            + (self._total_feed_in_kwh - self._benchmark_start_feed_in)
        )
        if pv_since_start <= 0:
            return None
        daily_pv = pv_since_start / days
        annual_pv = daily_pv * 365
        if annual_pv > 100_000:
            return None
        return annual_pv * co2_factor

    @property
    def benchmark_annual_pv_production_kwh(self) -> float | None:
        """Hochgerechnete PV-Jahresproduktion (snapshot-basiert)."""
        # Bucket-basiert
        if len(self._monthly_buckets) >= 12:
            pv = sum(
                b.get("self_consumption", 0.0) + b.get("feed_in", 0.0)
                for b in self._monthly_buckets.values()
            )
            if 0 < pv < 100_000:
                return pv
        # Fallback: Extrapolation
        if self._benchmark_start_date is None:
            return None
        days = max(1, (dt_util.now().date() - self._benchmark_start_date).days)
        pv_since_start = (
            (self._total_self_consumption_kwh - self._benchmark_start_self_consumption)
            + (self._total_feed_in_kwh - self._benchmark_start_feed_in)
        )
        if pv_since_start <= 0:
            return None
        annual = pv_since_start / days * 365
        if annual > 100_000:
            return None
        return annual

    @property
    def total_installed_kwp(self) -> float:
        """Summe der installierten kWp aller Strings."""
        return sum(kwp for _, _, _, kwp in self.pv_strings if kwp > 0)

    @property
    def benchmark_specific_yield(self) -> float | None:
        """Spezifischer Ertrag in kWh/kWp (Jahresproduktion / installierte Leistung).

        Fallback auf gemessene Peaks wenn keine kWp konfiguriert.
        """
        annual = self.benchmark_annual_pv_production_kwh
        if annual is None:
            return None
        kwp = self.total_installed_kwp
        if kwp <= 0:
            # Fallback: gemessene Peaks
            peak_kw = self.get_total_peak_kw()
            kwp = peak_kw if peak_kw else 0.0
        if kwp <= 0:
            return None
        return round(annual / kwp, 0)

    @property
    def benchmark_efficiency_score(self) -> int | None:
        """Effizienz-Score 0-100.

        Gewichtung:
        - Autarkiegrad (35): Wie unabhängig vom Netz
        - Spezifischer Ertrag (25): Wie gut die Anlage genutzt wird (kWh/kWp vs 900 Referenz)
        - Eigenverbrauchsquote (20): Reduziert, da große Anlagen hier benachteiligt sind
        - Verbrauch vs. Durchschnitt (20): Reduziert, da WP-Nutzer sonst bestraft werden
        """
        # Mindestens Autarkie oder Verbrauchsvergleich muss vorhanden sein
        autarky = self.autarky_rate
        comparison = self.benchmark_consumption_vs_avg
        if autarky is None and comparison is None:
            return None

        # Autarkiegrad (35 Punkte) — 100% = 35, 0% = 0
        autarky_score = 0.0
        if autarky is not None:
            autarky_score = min(35, autarky * 0.35)

        # Spezifischer Ertrag (25 Punkte) — 900 kWh/kWp = 25, 0 = 0
        yield_score = 0.0
        specific = self.benchmark_specific_yield
        if specific is not None and specific > 0:
            # 900 kWh/kWp als Referenz (guter Wert für Mitteleuropa)
            yield_score = min(25, (specific / 900) * 25)

        # Eigenverbrauchsquote (20 Punkte) — 100% = 20, 0% = 0
        ratio_score = 0.0
        self_ratio = self.self_consumption_ratio
        if self_ratio is not None:
            ratio_score = min(20, self_ratio * 0.2)

        # Verbrauch vs. Durchschnitt (20 Punkte)
        # -50% = 20, 0% = 10, +50% = 0
        consumption_score = 0.0
        if comparison is not None:
            consumption_score = max(0, min(20, 10 - comparison * 0.2))

        return int(autarky_score + yield_score + ratio_score + consumption_score)

    @property
    def benchmark_rating(self) -> str | None:
        """Bewertung als Text."""
        score = self.benchmark_efficiency_score
        if score is None:
            return None
        if score >= 80:
            return "Hervorragend"
        if score >= 60:
            return "Sehr gut"
        if score >= 40:
            return "Gut"
        if score >= 20:
            return "Durchschnittlich"
        return "Verbesserungspotenzial"

    # =========================================================================
    # ENTITY MANAGEMENT
    # =========================================================================

    def register_entity_listener(self, cb, fast: bool = False) -> None:
        """Sensoren registrieren sich hier für Updates.

        fast=True: Listener bekommt auch jedes (gedrosselte) Leistungs-Update
        sofort — für PV-Überschuss-Sensoren, die zeitnah schalten müssen.
        """
        if cb not in self._entity_listeners:
            self._entity_listeners.append(cb)
        if fast and cb not in self._fast_listeners:
            self._fast_listeners.append(cb)

    def unregister_entity_listener(self, cb) -> None:
        """Entfernt einen Entity-Listener."""
        for listeners in (self._entity_listeners, self._fast_listeners):
            try:
                listeners.remove(cb)
            except ValueError:
                pass

    def _notify_throttled(self) -> None:
        """Gedrosseltes Update für reine Leistungs-/Anzeige-Änderungen (Befund #9).

        Schnelle Listener (PV-Überschuss) sofort, alle anderen Entities samt
        Helper-Sync höchstens alle NOTIFY_THROTTLE_S Sekunden. Ein ausstehendes
        Update wird nachgeholt, damit der letzte Stand nicht verloren geht.
        """
        if self._stopping:
            return
        elapsed = time.monotonic() - self._last_full_notify
        if elapsed >= NOTIFY_THROTTLE_S:
            self._notify_entities()
            return
        for cb in list(self._fast_listeners):
            try:
                cb()
            except Exception as e:
                _LOGGER.debug("Entity-Listener Fehler (ignoriert): %s", e)
        if self._notify_pending_unsub is None:
            from homeassistant.helpers.event import async_call_later
            self._notify_pending_unsub = async_call_later(
                self.hass, NOTIFY_THROTTLE_S - elapsed, self._flush_throttled_notify
            )

    @callback
    def _flush_throttled_notify(self, _now) -> None:
        """Holt ein gedrosseltes Update nach."""
        self._notify_pending_unsub = None
        self._notify_entities()

    def _notify_entities(self) -> None:
        """Informiert alle Entities über Zustandsänderungen."""
        if self._stopping:
            return
        self._last_full_notify = time.monotonic()
        if self._notify_pending_unsub is not None:
            self._notify_pending_unsub()
            self._notify_pending_unsub = None
        for cb in list(self._entity_listeners):
            try:
                cb()
            except Exception as e:
                _LOGGER.debug("Entity-Listener Fehler (ignoriert): %s", e)

        # Sync to helper after every update
        self._sync_to_helper()

        # Check for notifications
        self._check_milestones()
        self._check_quota_warnings()
        self._check_monthly_summary()

    def _sync_to_helper(self) -> None:
        """Synchronisiert die Gesamtersparnis zum Helper."""
        if not self.amortisation_helper:
            return
        # Race-Schutz: Ein gestoppter (alter) Controller darf nach Reload den
        # Helper nicht mehr mit seinem Stand überschreiben.
        if self._stopping:
            return
        # Race-Schutz: Nicht syncen bevor Restore abgeschlossen — sonst
        # überschreibt total_savings=0 den persistierten Helper-Wert.
        if not self._restored:
            return

        try:
            current_savings = self.total_savings
            state = self.hass.states.get(self.amortisation_helper)

            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    helper_value = float(state.state)
                    # Auf min/max des input_number begrenzen — sonst lehnt HA den
                    # set_value-Aufruf ab und der Helper bleibt stehen
                    h_min = state.attributes.get("min")
                    h_max = state.attributes.get("max")
                    target = clamp(
                        current_savings,
                        float(h_min) if h_min is not None else None,
                        float(h_max) if h_max is not None else None,
                    )
                    if target != current_savings and not getattr(self, "_helper_clamp_warned", False):
                        self._helper_clamp_warned = True
                        _LOGGER.warning(
                            "Gesamtersparnis %.2f € liegt außerhalb des Helper-Bereichs (%s…%s) — "
                            "bitte min/max von %s anpassen",
                            current_savings, h_min, h_max, self.amortisation_helper,
                        )
                    # Nur updaten wenn sich der Wert signifikant geändert hat (> 0.01 EUR)
                    if abs(helper_value - target) > 0.01:
                        self.hass.async_create_task(
                            self.hass.services.async_call(
                                "input_number",
                                "set_value",
                                {
                                    "entity_id": self.amortisation_helper,
                                    "value": round(target, 2),
                                },
                            )
                        )
                        _LOGGER.debug(
                            "Amortisation Helper synced: %.2f EUR → %s",
                            current_savings, self.amortisation_helper
                        )
                except (ValueError, TypeError) as e:
                    _LOGGER.warning("Helper sync error: %s", e)
        except Exception as e:
            _LOGGER.debug("Helper sync failed (ignoriert): %s", e)

    async def _restore_from_helper(self) -> bool:
        """Stellt die Gesamtersparnis vom Helper wieder her."""
        if not self.amortisation_helper or not self.restore_from_helper:
            return False

        try:
            state = self.hass.states.get(self.amortisation_helper)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                helper_value = float(state.state)

                if helper_value > 0:
                    # Berechne Eigenverbrauch/Einspeisung aus Gesamtersparnis
                    # Vereinfachung: Nutze nur savings_offset und accumulated values
                    _LOGGER.info(
                        "Restoring from helper %s: %.2f EUR",
                        self.amortisation_helper, helper_value
                    )

                    # Setze den Offset so, dass total_savings exakt dem Helper entspricht.
                    # total_savings = savings_self + earnings_feed + offset - yearly_costs
                    # → offset = helper - (savings_self + earnings_feed - yearly_costs)
                    # Jahreskosten MÜSSEN mit rein, sonst schrumpft der Helper bei jedem
                    # Neustart um total_yearly_costs (Befund #2). Kein max(0, …): der
                    # Helper ist die Wahrheit, ein negativer Offset ist legitim.
                    # Getrennt vom Options-Offset gespeichert (Befund #1), damit ein
                    # Options-Update ihn nicht überschreibt.
                    self._helper_offset = helper_savings_offset(
                        helper_value,
                        self.savings_self_consumption,
                        self.earnings_feed_in,
                        self.total_yearly_costs,
                    )

                    self._restored = True
                    self._notify_entities()
                    return True
        except (ValueError, TypeError) as e:
            _LOGGER.warning("Restore from helper failed: %s", e)

        return False

    # =========================================================================
    # NOTIFICATIONS
    # =========================================================================

    def _check_milestones(self) -> None:
        """Prüft und feuert Meilenstein-Events (25%, 50%, 75%, 100%)."""
        percent = self.amortisation_percent
        if percent is None:
            return

        milestones = [25, 50, 75, 100]

        for milestone in milestones:
            if percent >= milestone and milestone not in self._milestones_fired:
                self._milestones_fired.add(milestone)

                if milestone == 100:
                    profit = self.total_savings - self.installation_cost
                    message = f"PV-Anlage vollständig amortisiert! +{profit:.2f}€ Gewinn!"
                    event_type = "amortisation_complete"
                else:
                    message = f"{milestone}% der PV-Anlage amortisiert! Noch {self.remaining_cost:.2f}€ bis zur Amortisation."
                    event_type = "amortisation_milestone"

                self.hass.bus.async_fire("pv_management_event", {
                    "type": event_type,
                    "milestone": milestone,
                    "total_savings": round(self.total_savings, 2),
                    "remaining": round(self.remaining_cost, 2),
                    "installation_cost": self.installation_cost,
                    "message": message,
                })
                _LOGGER.info("Meilenstein erreicht: %s", message)

    def _check_quota_warnings(self) -> None:
        """Prüft Kontingent und feuert Warnungen."""
        if not self.quota_enabled:
            return

        consumed_percent = self.quota_consumed_percent
        reserve = self.quota_reserve_kwh
        remaining = self.quota_remaining_kwh

        # 80% Warnung
        if consumed_percent >= 80 and not self._quota_warning_80_sent:
            self._quota_warning_80_sent = True
            message = f"80% des Stromkontingents verbraucht! Noch {remaining:.0f} kWh übrig."
            self.hass.bus.async_fire("pv_management_event", {
                "type": "quota_warning_80",
                "consumed_percent": round(consumed_percent, 1),
                "remaining_kwh": round(remaining, 0),
                "reserve_kwh": round(reserve, 0),
                "message": message,
            })
            _LOGGER.info("Kontingent-Warnung: %s", message)

        # 100% Warnung
        if consumed_percent >= 100 and not self._quota_warning_100_sent:
            self._quota_warning_100_sent = True
            message = f"Stromkontingent aufgebraucht! {self.quota_yearly_kwh:.0f} kWh erreicht."
            self.hass.bus.async_fire("pv_management_event", {
                "type": "quota_warning_100",
                "consumed_percent": round(consumed_percent, 1),
                "remaining_kwh": 0,
                "message": message,
            })
            _LOGGER.info("Kontingent-Warnung: %s", message)

        # Über Budget
        if reserve < -10 and not self._quota_over_budget_sent:  # 10 kWh Toleranz
            self._quota_over_budget_sent = True
            message = f"Stromkontingent überschritten! {abs(reserve):.0f} kWh über Budget."
            self.hass.bus.async_fire("pv_management_event", {
                "type": "quota_over_budget",
                "consumed_percent": round(consumed_percent, 1),
                "over_budget_kwh": round(abs(reserve), 0),
                "message": message,
            })
            _LOGGER.warning("Kontingent überschritten: %s", message)

    def _roll_monthly_tracking(self, today: date) -> None:
        """Monatswechsel: Vormonat sichern, Monatswerte zurücksetzen.

        Zeitgesteuert (Mitternacht) UND im Energie-Update aufgerufen, damit der
        Reset nicht von Sensor-Events abhängt und der Monatsbericht am 1. die
        Werte des Vormonats bekommt statt ~0 (Befund #8).
        """
        if self._monthly_tracking_month is None or self._monthly_tracking_year is None:
            self._monthly_tracking_month = today.month
            self._monthly_tracking_year = today.year
            return
        if (self._monthly_tracking_year, self._monthly_tracking_month) == (today.year, today.month):
            return
        self._last_month_summary = {
            "year": self._monthly_tracking_year,
            "month": self._monthly_tracking_month,
            "grid_import_kwh": self._monthly_grid_import_kwh,
            "grid_import_cost": self._monthly_grid_import_cost,
        }
        self._monthly_grid_import_cost = 0.0
        self._monthly_grid_import_kwh = 0.0
        self._monthly_tracking_month = today.month
        self._monthly_tracking_year = today.year

    def _check_monthly_summary(self) -> None:
        """Sendet monatliche Zusammenfassung am 1. des Monats."""
        today = dt_util.now().date()

        # Nur am 1. des Monats und nur einmal pro Monat
        if today.day != 1:
            return
        if (self._monthly_summary_month, self._monthly_summary_year) == (today.month, today.year):
            return

        # Erst Monatswechsel sicherstellen, dann den gesicherten Vormonat melden
        self._roll_monthly_tracking(today)
        self._monthly_summary_month = today.month
        self._monthly_summary_year = today.year

        # Berechne Vormonat
        last_month = today - timedelta(days=1)
        month_name = last_month.strftime("%B %Y")

        # Monatliche Werte des abgeschlossenen Vormonats
        prev_year, prev_month = previous_month(today.year, today.month)
        summary = self._last_month_summary or {}
        if summary.get("year") == prev_year and summary.get("month") == prev_month:
            monthly_savings = float(summary.get("grid_import_cost") or 0.0)
            monthly_kwh = float(summary.get("grid_import_kwh") or 0.0)
        else:
            # Kein Tracking im Vormonat (z. B. Neuinstallation)
            monthly_savings = 0.0
            monthly_kwh = 0.0

        percent = self.amortisation_percent
        amortised = "amortisiert" if percent is None else f"{percent:.1f}% amortisiert"
        message = f"PV-Bericht {month_name}: {monthly_kwh:.0f} kWh Netzbezug, {amortised}"

        self.hass.bus.async_fire("pv_management_event", {
            "type": "monthly_summary",
            "month": month_name,
            "grid_import_kwh": round(monthly_kwh, 1),
            "grid_import_cost": round(monthly_savings, 2),
            "amortisation_percent": None if percent is None else round(percent, 1),
            "total_savings": round(self.total_savings, 2),
            "message": message,
        })
        _LOGGER.info("Monatliche Zusammenfassung: %s", message)

    def restore_state(self, data: dict[str, Any]) -> None:
        """Stellt den gespeicherten Zustand wieder her."""
        def safe_float(val, default=0.0):
            try:
                return float(val) if val is not None else default
            except (ValueError, TypeError):
                return default

        def safe_float_or_none(val):
            """Wie safe_float, aber gibt None zurück wenn kein Wert gespeichert war."""
            if val is None:
                return None
            try:
                return float(val)
            except (ValueError, TypeError):
                return None

        self._total_self_consumption_kwh = safe_float(data.get("total_self_consumption_kwh"))
        self._total_feed_in_kwh = safe_float(data.get("total_feed_in_kwh"))
        self._accumulated_savings_self = safe_float(data.get("accumulated_savings_self"))
        self._accumulated_earnings_feed = safe_float(data.get("accumulated_earnings_feed"))

        # Letzte Sensor-Werte wiederherstellen (Issue #8) — None wenn nie gespeichert
        self._last_pv_production_kwh = safe_float_or_none(data.get("last_pv_production_kwh"))
        self._last_grid_export_kwh = safe_float_or_none(data.get("last_grid_export_kwh"))
        self._last_grid_import_kwh = safe_float_or_none(data.get("last_grid_import_kwh"))

        # Baselines für Option-B-Berechnung wiederherstellen
        self._baseline_pv_production_kwh = safe_float_or_none(data.get("baseline_pv_production_kwh"))
        self._baseline_grid_export_kwh = safe_float_or_none(data.get("baseline_grid_export_kwh"))
        self._baseline_self_consumption_kwh = safe_float_or_none(data.get("baseline_self_consumption_kwh"))
        self._baseline_feed_in_kwh = safe_float_or_none(data.get("baseline_feed_in_kwh"))
        self._baseline_consumption_kwh = safe_float_or_none(data.get("baseline_consumption_kwh"))
        self._baseline_grid_import_kwh = safe_float_or_none(data.get("baseline_grid_import_kwh"))

        self._tracked_grid_import_kwh = safe_float(data.get("tracked_grid_import_kwh"))
        self._total_grid_import_cost = safe_float(data.get("total_grid_import_cost"))

        # Festgeschriebener €-Wert der Energie-Korrekturen (ab v2.6.0, Issue #19).
        # Fehlt er (Update von älterer Version), wird er in async_start() einmalig
        # mit dem dann gültigen Preis initialisiert.
        self._offset_self_applied_kwh = safe_float_or_none(data.get("energy_offset_self_applied_kwh"))
        self._offset_self_eur = safe_float_or_none(data.get("energy_offset_self_eur"))
        self._offset_export_applied_kwh = safe_float_or_none(data.get("energy_offset_export_applied_kwh"))
        self._offset_export_eur = safe_float_or_none(data.get("energy_offset_export_eur"))

        stat_id = data.get("feed_in_statistic_id")
        stat_eur = safe_float_or_none(data.get("feed_in_statistic_eur"))
        if stat_id and stat_eur is not None:
            self._feed_in_statistic_value = (str(stat_id), stat_eur)

        today = dt_util.now().date()

        # Daily tracking restore
        daily_reset_str = data.get("daily_reset_date")
        if daily_reset_str:
            try:
                daily_reset_date = date.fromisoformat(daily_reset_str)
                if daily_reset_date == today:
                    self._daily_grid_import_kwh = safe_float(data.get("daily_grid_import_kwh"))
                    self._daily_grid_import_cost = safe_float(data.get("daily_grid_import_cost"))
                    self._daily_feed_in_earnings = safe_float(data.get("daily_feed_in_earnings"))
                    self._daily_feed_in_kwh = safe_float(data.get("daily_feed_in_kwh"))
                    self._daily_tracking_date = today  # Prevent reset on first update
                    # Restore quota day start meter
                    qdsm = data.get("quota_day_start_meter")
                    if qdsm is not None:
                        self._quota_day_start_meter = safe_float(qdsm)
                        self._quota_day_start_date = today
            except (ValueError, TypeError):
                pass

        # Monthly tracking restore (Befund #8): Tracking-Monat mit setzen, sonst
        # setzt das erste Update nach dem Neustart die Monatswerte auf 0.
        # Stammt der Stand aus einem früheren Monat, wird er als dieser Monat
        # übernommen — _roll_monthly_tracking() sichert ihn dann als Vormonat
        # (Monatsbericht) und startet den neuen Monat bei 0.
        monthly_reset_month = data.get("monthly_reset_month")
        monthly_reset_year = data.get("monthly_reset_year")
        if monthly_reset_month is not None and monthly_reset_year is not None:
            try:
                m, y = int(monthly_reset_month), int(monthly_reset_year)
                if 1 <= m <= 12 and (y, m) <= (today.year, today.month):
                    self._monthly_grid_import_kwh = safe_float(data.get("monthly_grid_import_kwh"))
                    self._monthly_grid_import_cost = safe_float(data.get("monthly_grid_import_cost"))
                    self._monthly_tracking_month = m
                    self._monthly_tracking_year = y
            except (ValueError, TypeError):
                pass
        summary = data.get("last_month_summary")
        if isinstance(summary, dict):
            self._last_month_summary = dict(summary)
        try:
            if data.get("monthly_summary_month") is not None and data.get("monthly_summary_year") is not None:
                self._monthly_summary_month = int(data["monthly_summary_month"])
                self._monthly_summary_year = int(data["monthly_summary_year"])
        except (ValueError, TypeError):
            pass

        # Ausfallzeit seit dem letzten Speichern (Befund #7)
        saved_at = data.get("saved_at")
        if saved_at:
            saved_dt = dt_util.parse_datetime(str(saved_at))
            if saved_dt is not None:
                self._pending_downtime_s = max(0.0, (dt_util.utcnow() - saved_dt).total_seconds())

        # Helper-Offset (Fallback, falls der Helper beim Start nicht verfügbar ist)
        if self.restore_from_helper:
            self._helper_offset = safe_float_or_none(data.get("helper_offset"))

        first_seen = data.get("first_seen_date")
        if first_seen:
            try:
                if isinstance(first_seen, str):
                    self._first_seen_date = date.fromisoformat(first_seen)
                elif isinstance(first_seen, date):
                    self._first_seen_date = first_seen
            except (ValueError, TypeError):
                pass

        # WP Delta-Tracking wiederherstellen
        restored_wp = safe_float(data.get("tracked_wp_kwh"))
        # Sanity: wenn tracked > 50.000 kWh, war vermutlich Absolutwert statt Delta
        self._tracked_wp_kwh = restored_wp if restored_wp < 50000 else 0.0
        wp_first_seen = data.get("wp_first_seen_date")
        if wp_first_seen:
            try:
                self._wp_first_seen_date = date.fromisoformat(wp_first_seen) if isinstance(wp_first_seen, str) else wp_first_seen
            except (ValueError, TypeError):
                pass

        # PV-String Delta-Tracking wiederherstellen
        raw = data.get("string_tracked_kwh", {})
        self._string_tracked_kwh = {k: safe_float(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        s_first = data.get("string_first_seen_date")
        if s_first:
            try:
                self._string_first_seen_date = date.fromisoformat(s_first) if isinstance(s_first, str) else s_first
            except (ValueError, TypeError):
                pass
        raw_peak = data.get("string_peak_w", {})
        self._string_peak_w = {k: safe_float(v) for k, v in raw_peak.items()} if isinstance(raw_peak, dict) else {}
        # Daily Peak restore (nur wenn heute)
        dp_date = data.get("string_daily_peak_date")
        if dp_date:
            try:
                dp = date.fromisoformat(dp_date) if isinstance(dp_date, str) else dp_date
                if dp == dt_util.now().date():
                    raw_dp = data.get("string_daily_peak_w", {})
                    self._string_daily_peak_w = {k: safe_float(v) for k, v in raw_dp.items()} if isinstance(raw_dp, dict) else {}
                    self._string_daily_peak_date = dp
            except (ValueError, TypeError):
                pass

        # Benchmark-Snapshot wiederherstellen
        bsd = data.get("benchmark_start_date")
        if bsd:
            try:
                self._benchmark_start_date = date.fromisoformat(bsd) if isinstance(bsd, str) else bsd
            except (ValueError, TypeError):
                pass
        self._benchmark_start_self_consumption = safe_float(data.get("benchmark_start_self_consumption"))
        self._benchmark_start_grid_import = safe_float(data.get("benchmark_start_grid_import"))
        self._benchmark_start_feed_in = safe_float(data.get("benchmark_start_feed_in"))

        # Monthly Buckets wiederherstellen
        raw_buckets = data.get("monthly_buckets", {})
        if isinstance(raw_buckets, dict):
            self._monthly_buckets = {}
            for k, v in raw_buckets.items():
                try:
                    month = int(k)
                    if 1 <= month <= 12 and isinstance(v, dict):
                        self._monthly_buckets[month] = {
                            "self_consumption": safe_float(v.get("self_consumption")),
                            "grid_import": safe_float(v.get("grid_import")),
                            "feed_in": safe_float(v.get("feed_in")),
                            "wp": safe_float(v.get("wp")),
                        }
                except (ValueError, TypeError):
                    pass
        self._monthly_bucket_month = data.get("monthly_bucket_month")
        if self._monthly_bucket_month is not None:
            try:
                self._monthly_bucket_month = int(self._monthly_bucket_month)
            except (ValueError, TypeError):
                self._monthly_bucket_month = None

        self._restored = True
        _LOGGER.info(
            "PV Management Fixpreis restored: %.2f kWh self, %.2f kWh feed, %.2f€ savings",
            self._total_self_consumption_kwh,
            self._total_feed_in_kwh,
            self._accumulated_savings_self + self._accumulated_earnings_feed,
        )

        @callback
        def delayed_restore_notify(_now):
            self._notify_entities()

        from homeassistant.helpers.event import async_call_later
        # Handle merken, damit async_stop() den Timer bei Unload abbricht
        self._remove_listeners.append(
            async_call_later(self.hass, 5.0, delayed_restore_notify)
        )

    def _initialize_from_sensors(self) -> None:
        """Initialisiert die Werte mit den aktuellen Sensor-Totals.

        Wichtig: Wir initialisieren NUR, wenn ALLE konfigurierten Energie-Sensoren
        verfügbar sind. Sonst würde z. B. ein noch nicht ready Export-Sensor (= 0)
        dazu führen, dass Self-Consumption = PV-Total falsch initialisiert wird
        (Issue #4).
        """
        pv_total: float | None = None
        export_total: float | None = None

        if self.pv_production_entity:
            state = self.hass.states.get(self.pv_production_entity)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    pv_total = self._convert_energy_to_kwh(
                        self.pv_production_entity, float(state.state)
                    )
                except (ValueError, TypeError):
                    pass
            if pv_total is None:
                _LOGGER.info(
                    "PV-Sensor noch unavailable (%s), Init übersprungen — "
                    "wird automatisch beim ersten State-Update initialisiert",
                    self.pv_production_entity,
                )
                return

        if self.grid_export_entity:
            state = self.hass.states.get(self.grid_export_entity)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    export_total = self._convert_energy_to_kwh(
                        self.grid_export_entity, float(state.state)
                    )
                except (ValueError, TypeError):
                    pass
            if export_total is None:
                _LOGGER.info(
                    "Export-Sensor noch unavailable (%s), Init übersprungen — "
                    "wird automatisch beim ersten State-Update initialisiert",
                    self.grid_export_entity,
                )
                return
        else:
            export_total = 0.0  # Kein Export-Sensor konfiguriert (z. B. Nulleinspeisung)

        if pv_total is None or pv_total <= 0:
            _LOGGER.info("Keine historischen PV-Daten verfügbar, starte bei 0")
            return

        # A meter that did not start at zero with the PV carries kWh from before
        # it; those are not this system's export, and not missing self-consumption.
        feed_in = max(0.0, export_total - self.export_meter_at_start)
        losses = 0.0
        if self.battery_charge_entity and self.battery_discharge_entity:
            charge, discharge = self.battery_charge_total, self.battery_discharge_total
            if charge is None or discharge is None:
                _LOGGER.warning(
                    "Batterie-Zähler nicht verfügbar — Speicherverluste werden bei der "
                    "Initialisierung nicht abgezogen. Später über Zurücksetzen → Amortisation nachholen."
                )
            losses = battery_losses_kwh(charge, discharge)
        self_consumption = initial_self_consumption_kwh(pv_total, feed_in, losses)

        # Bei Fixpreis: Berechne mit dem Brutto-Preis (inkl. Netz/Steuern)
        savings_self = self_consumption * self.gross_price
        earnings_feed = feed_in * self.current_feed_in_tariff

        self._total_self_consumption_kwh = self_consumption
        self._total_feed_in_kwh = feed_in
        self._accumulated_savings_self = savings_self
        self._accumulated_earnings_feed = earnings_feed
        self._first_seen_date = dt_util.now().date()

        # Baselines synchron zur Initialisierung mitsetzen — wir snappen den
        # aktuellen Sensor-Stand als Referenzpunkt.
        self._baseline_pv_production_kwh = pv_total
        self._baseline_grid_export_kwh = export_total
        self._baseline_self_consumption_kwh = self_consumption
        self._baseline_feed_in_kwh = feed_in
        self._baseline_consumption_kwh = self._consumption_kwh
        self._baseline_grid_import_kwh = self._grid_import_kwh

        _LOGGER.info(
            "PV Management Fixpreis initialisiert: Eigenverbrauch=%.2f kWh (%.2f€), Einspeisung=%.2f kWh (%.2f€)",
            self_consumption, savings_self, feed_in, earnings_feed,
        )
        self._notify_entities()

    def get_state_for_storage(self) -> dict[str, Any]:
        """Zusätzliche Persistenz-Daten, die NICHT als State-Attribute erscheinen.

        Werden von TotalSavingsSensor.extra_restore_state_data zusammen mit den
        Attributen gespeichert und beim Restore an restore_state() übergeben.
        """
        return {
            # Festgeschriebener €-Wert der Energie-Korrekturen (Issue #19)
            "energy_offset_self_applied_kwh": self._offset_self_applied_kwh,
            "energy_offset_self_eur": self._offset_self_eur,
            "energy_offset_export_applied_kwh": self._offset_export_applied_kwh,
            "energy_offset_export_eur": self._offset_export_eur,
            # Letzte Sensor-Werte + Baselines (Befund #7): ohne sie ging die
            # Energie während einer HA-Downtime verloren (Baseline neu gesnappt).
            "last_pv_production_kwh": self._last_pv_production_kwh,
            "last_grid_export_kwh": self._last_grid_export_kwh,
            "last_grid_import_kwh": self._last_grid_import_kwh,
            "baseline_pv_production_kwh": self._baseline_pv_production_kwh,
            "baseline_grid_export_kwh": self._baseline_grid_export_kwh,
            "baseline_self_consumption_kwh": self._baseline_self_consumption_kwh,
            "baseline_feed_in_kwh": self._baseline_feed_in_kwh,
            "baseline_consumption_kwh": self._baseline_consumption_kwh,
            "baseline_grid_import_kwh": self._baseline_grid_import_kwh,
            "saved_at": dt_util.utcnow().isoformat(),
            # Monatsbericht (Befund #8)
            "last_month_summary": self._last_month_summary,
            "monthly_summary_month": self._monthly_summary_month,
            "monthly_summary_year": self._monthly_summary_year,
            # Helper-Offset (Befund #1)
            "helper_offset": self._helper_offset,
            # Erlös-Statistik: muss vor dem Helper-Restore bekannt sein, sonst
            # würde der Helper-Offset gegen den Akkumulator gerechnet.
            "feed_in_statistic_id": (self._feed_in_statistic_value or (None, None))[0],
            "feed_in_statistic_eur": (self._feed_in_statistic_value or (None, None))[1],
        }

    def get_string_production_kwh(self, entity_id: str) -> float:
        """Gibt die getrackte Produktion eines PV-Strings zurück."""
        return self._string_tracked_kwh.get(entity_id, 0.0)

    def get_string_daily_kwh(self, entity_id: str) -> float | None:
        """Gibt die durchschnittliche Tagesproduktion eines PV-Strings zurück."""
        if not self._string_first_seen_date:
            return None
        days = max(1, (dt_util.now().date() - self._string_first_seen_date).days)
        tracked = self._string_tracked_kwh.get(entity_id, 0.0)
        return tracked / days if tracked > 0 else None

    def get_string_percentage(self, entity_id: str) -> float | None:
        """Gibt den prozentualen Anteil eines PV-Strings an der Gesamtproduktion zurück."""
        total = sum(self._string_tracked_kwh.values())
        if total <= 0:
            return None
        return self._string_tracked_kwh.get(entity_id, 0.0) / total * 100

    def get_string_peak_kw(self, power_entity_id: str) -> float | None:
        """Peak-Leistung in kW (gerundet auf 1 Nachkommastelle)."""
        if not power_entity_id:
            return None
        peak = self._string_peak_w.get(power_entity_id, 0.0)
        return round(peak / 1000, 1) if peak > 0 else None

    def get_total_daily_production_kwh(self) -> float | None:
        """Durchschnittliche Tagesproduktion aller Strings zusammen."""
        if not self._string_first_seen_date or not self._string_tracked_kwh:
            return None
        days = max(1, (dt_util.now().date() - self._string_first_seen_date).days)
        total = sum(self._string_tracked_kwh.values())
        return round(total / days, 2) if total > 0 else None

    def get_total_peak_kw(self) -> float | None:
        """Summe aller String-Peaks in kW."""
        if not self._string_peak_w:
            return None
        total = sum(self._string_peak_w.values())
        return round(total / 1000, 1) if total > 0 else None

    def get_string_specific_yield(self, energy_entity_id: str, installed_kwp: float) -> float | None:
        """Spezifischer Ertrag eines Strings in kWh/kWp."""
        if installed_kwp <= 0:
            return None
        tracked = self._string_tracked_kwh.get(energy_entity_id, 0.0)
        if tracked <= 0 or self._string_first_seen_date is None:
            return None
        days = max(1, (dt_util.now().date() - self._string_first_seen_date).days)
        annual = tracked / days * 365
        return round(annual / installed_kwp, 0)

    def get_string_performance_ratio(self, power_entity_id: str, installed_kwp: float) -> float | None:
        """Performance Ratio: gemessener Peak / installierte Leistung in %."""
        if not power_entity_id or installed_kwp <= 0:
            return None
        peak_kw = self._string_peak_w.get(power_entity_id, 0.0) / 1000
        if peak_kw <= 0:
            return None
        return round(peak_kw / installed_kwp * 100, 1)

    def get_string_daily_peak_kw(self, power_entity_id: str) -> float | None:
        """Heutiger Peak eines Strings in kW."""
        if not power_entity_id:
            return None
        peak = self._string_daily_peak_w.get(power_entity_id, 0.0)
        return round(peak / 1000, 1) if peak > 0 else None

    def get_total_daily_peak_kw(self) -> float | None:
        """Summe aller String-Peaks heute in kW."""
        if not self._string_daily_peak_w:
            return None
        total = sum(self._string_daily_peak_w.values())
        return round(total / 1000, 1) if total > 0 else None

    def _process_energy_update(self) -> None:
        """
        Verarbeitet Energie-Updates.

        Total Self-Consumption + Feed-In werden via Option B (absolute
        Berechnung aus Baseline) bestimmt — robust gegen asynchrone
        PV/Export-Sensor-Events (Issue #4 reopened):

            total_self = baseline_self + (current_pv - baseline_pv)
                                       - (current_export - baseline_export)
            total_feed = baseline_feed + (current_export - baseline_export)

        Daily/Monthly Tracking bleibt inkrementell aus den effektiven Deltas
        (Differenz zur vorherigen Total). Strompreis-Tracking (Import) ist
        unproblematisch da Single-Sensor — bleibt rein inkrementell.
        """
        current_pv = self._pv_production_kwh
        current_export = self._grid_export_kwh
        current_import = self._grid_import_kwh

        # Nachholen, falls der Preissensor beim Start noch nicht verfügbar war
        if self._offset_self_eur is None or self._offset_export_eur is None:
            self._fix_offset_valuation()

        # Erst rechnen, wenn ALLE konfigurierten Energie-Sensoren einen echten
        # Wert geliefert haben — ein Default-0 würde gegen die persistierten
        # Baselines/_last_* verrechnet (Befund #7).
        for entity_id, attr in (
            (self.pv_production_entity, "_pv_production_kwh"),
            (self.grid_export_entity, "_grid_export_kwh"),
            (self.grid_import_entity, "_grid_import_kwh"),
            (self.consumption_entity, "_consumption_kwh"),
        ):
            if entity_id and attr not in self._energy_seen:
                self._notify_entities()
                return

        # Init-Guard: Wenn _last_* None → setze und return.
        if (self._last_pv_production_kwh is None
                or self._last_grid_export_kwh is None
                or self._last_grid_import_kwh is None):
            self._last_pv_production_kwh = current_pv
            self._last_grid_export_kwh = current_export
            self._last_grid_import_kwh = current_import
            _LOGGER.info(
                "Energie-Tracking initialisiert: PV=%.2f, Export=%.2f, Import=%.2f kWh",
                current_pv, current_export, current_import
            )
            return

        # Baseline-Migration: Bei bestehenden Installationen ohne Baseline-Daten
        # snappen wir den aktuellen Zustand. _total_self_consumption_kwh etc.
        # sind bereits restored — wir verwenden die als Baseline-Total.
        if (self._baseline_pv_production_kwh is None
                or self._baseline_grid_export_kwh is None
                or self._baseline_self_consumption_kwh is None
                or self._baseline_feed_in_kwh is None):
            self._baseline_pv_production_kwh = current_pv
            self._baseline_grid_export_kwh = current_export
            self._baseline_self_consumption_kwh = self._total_self_consumption_kwh
            self._baseline_feed_in_kwh = self._total_feed_in_kwh
            self._baseline_consumption_kwh = self._consumption_kwh
            self._baseline_grid_import_kwh = current_import
            _LOGGER.info(
                "Baseline initialisiert: PV=%.2f, Export=%.2f, Self=%.2f, Feed=%.2f kWh",
                current_pv, current_export,
                self._total_self_consumption_kwh, self._total_feed_in_kwh,
            )

        # Sensor-Reset Detection: aktueller Wert kleiner als Baseline →
        # Sensor zurückgesetzt (z.B. Wechselrichter getauscht). Re-baseline ohne
        # die bisherigen Totals zu zerstören.
        if current_pv < self._baseline_pv_production_kwh - 0.5 or current_export < self._baseline_grid_export_kwh - 0.5:
            _LOGGER.warning(
                "Sensor-Reset detektiert (PV: %.2f<%.2f oder Export: %.2f<%.2f) — re-baselining",
                current_pv, self._baseline_pv_production_kwh,
                current_export, self._baseline_grid_export_kwh,
            )
            self._baseline_pv_production_kwh = current_pv
            self._baseline_grid_export_kwh = current_export
            self._baseline_self_consumption_kwh = self._total_self_consumption_kwh
            self._baseline_feed_in_kwh = self._total_feed_in_kwh
            self._baseline_consumption_kwh = self._consumption_kwh
            self._baseline_grid_import_kwh = current_import
            self._last_pv_production_kwh = current_pv
            self._last_grid_export_kwh = current_export
            self._last_grid_import_kwh = current_import
            return

        # Option B: Totals aus Baselines absolut berechnen.
        # Bevorzugt Eigenverbrauch = Hausverbrauch - Netzbezug (batterie-, speicher-
        # und exportunabhaengig; korrekt auch bei vollem Speicher + laufender Einspeisung).
        # Fallback auf PV - Einspeisung, wenn kein Verbrauchs-/Netzbezugs-Sensor da ist.
        # (Issue #14 Folgefix: Eigenverbrauch waehrend Export wurde sonst nicht erfasst,
        # weil ein Netto-PV-Sensor "ins Haus" die Einspeisung doppelt abzieht.)
        if self.consumption_entity and self.grid_import_entity:
            current_consumption = self._consumption_kwh
            # Lazy-Init der neuen Baselines (Migration bestehender Installationen)
            if (self._baseline_consumption_kwh is None
                    or self._baseline_grid_import_kwh is None):
                self._baseline_consumption_kwh = current_consumption
                self._baseline_grid_import_kwh = current_import
            calculated_self_consumption = (
                self._baseline_self_consumption_kwh
                + (current_consumption - self._baseline_consumption_kwh)
                - (current_import - self._baseline_grid_import_kwh)
            )
        else:
            calculated_self_consumption = (
                self._baseline_self_consumption_kwh
                + (current_pv - self._baseline_pv_production_kwh)
                - (current_export - self._baseline_grid_export_kwh)
            )
        # Re-baseline on inconsistent baseline (Issue #8): if the self-consumption
        # total calculated from the live sensors is well BELOW the running total, the
        # baselines no longer match the source sensors — e.g. a consumption/grid-import
        # sensor was replaced/reset/recreated, or a stale total was inherited via
        # RestoreEntity (typical after a reinstall). The monotonic clamp (Issue #14)
        # would otherwise freeze the total PERMANENTLY (savings/amortisation stall).
        # -> Snap the baselines to the current readings; the total and accumulated
        # savings are preserved and tracking resumes from here. The PV/export reset
        # detection above only covers PV/export; this also catches consumption/
        # grid-import resets and stale restores.
        REBASELINE_TOLERANCE_KWH = 5.0
        if calculated_self_consumption < self._total_self_consumption_kwh - REBASELINE_TOLERANCE_KWH:
            _LOGGER.warning(
                "Baseline inconsistent with source sensors (calculated=%.1f < total=%.1f kWh) "
                "— re-baselining. Usual cause: consumption/grid-import sensor "
                "replaced/reset or a stale restore after a reinstall. "
                "Total & savings are kept, tracking resumes.",
                calculated_self_consumption, self._total_self_consumption_kwh,
            )
            self._baseline_pv_production_kwh = current_pv
            self._baseline_grid_export_kwh = current_export
            self._baseline_self_consumption_kwh = self._total_self_consumption_kwh
            self._baseline_feed_in_kwh = self._total_feed_in_kwh
            self._baseline_consumption_kwh = self._consumption_kwh
            self._baseline_grid_import_kwh = current_import
            self._last_pv_production_kwh = current_pv
            self._last_grid_export_kwh = current_export
            self._last_grid_import_kwh = current_import
            return

        # Eigenverbrauch ist ein TOTAL_INCREASING-Zaehler und darf NIE sinken
        # -> gegen bisherigen Total klemmen, effective_delta_self bleibt >= 0 (Issue #14).
        new_total_self_consumption = max(
            self._total_self_consumption_kwh,
            calculated_self_consumption,
        )
        new_total_feed_in = max(
            0.0,
            self._baseline_feed_in_kwh + (current_export - self._baseline_grid_export_kwh),
        )

        # Effective Deltas für Daily/Monthly Tracking
        effective_delta_self = new_total_self_consumption - self._total_self_consumption_kwh
        effective_delta_feed_in = new_total_feed_in - self._total_feed_in_kwh
        delta_import = current_import - self._last_grid_import_kwh

        # Sanity: unrealistische Sprünge ignorieren + re-baseline.
        # Beim ersten Update nach einem Restore wächst die Grenze mit der
        # Ausfallzeit, damit die Energie der Downtime nicht verworfen wird (#7).
        limit_kwh = max_delta_kwh(self._pending_downtime_s)
        self._pending_downtime_s = None
        if (abs(effective_delta_self) > limit_kwh
                or abs(effective_delta_feed_in) > limit_kwh
                or abs(delta_import) > limit_kwh):
            _LOGGER.warning(
                "Unrealistic delta detected (self=%.1f, feed=%.1f, import=%.1f, limit=%.0f kWh) — re-baselining",
                effective_delta_self, effective_delta_feed_in, delta_import, limit_kwh,
            )
            self._baseline_pv_production_kwh = current_pv
            self._baseline_grid_export_kwh = current_export
            self._baseline_self_consumption_kwh = self._total_self_consumption_kwh
            self._baseline_feed_in_kwh = self._total_feed_in_kwh
            self._baseline_consumption_kwh = self._consumption_kwh
            self._baseline_grid_import_kwh = current_import
            self._last_pv_production_kwh = current_pv
            self._last_grid_export_kwh = current_export
            self._last_grid_import_kwh = current_import
            return

        if delta_import < 0:
            # Import-Sensor zurückgesetzt
            self._last_grid_import_kwh = current_import
            delta_import = 0

        # Totals und Akkumulatoren aktualisieren
        self._total_self_consumption_kwh = new_total_self_consumption
        self._total_feed_in_kwh = new_total_feed_in

        # Tägliches Tracking: Reset bei Tageswechsel
        # dt_util.now() respektiert die HA-Zeitzone (dt_util.now().date() = OS-Zeit, Issue #7)
        today = dt_util.now().date()
        if self._daily_tracking_date != today:
            self._daily_grid_import_cost = 0.0
            self._daily_grid_import_kwh = 0.0
            self._daily_feed_in_earnings = 0.0
            self._daily_feed_in_kwh = 0.0
            self._daily_tracking_date = today
            # Quota: Zählerstand für Tagesbeginn merken
            if self._grid_import_kwh > 0:
                self._quota_day_start_meter = self._grid_import_kwh
                self._quota_day_start_date = today

        if effective_delta_self != 0 or effective_delta_feed_in != 0:
            # Bei Fixpreis: Brutto-Preis für Ersparnis (netto × Aufschlagfaktor)
            price_electricity = self.gross_price
            price_feed_in = self.current_feed_in_tariff

            savings_delta = effective_delta_self * price_electricity
            earnings_delta = effective_delta_feed_in * price_feed_in

            self._accumulated_savings_self += savings_delta
            self._accumulated_earnings_feed += earnings_delta
            # Daily Feed-In nur positive Deltas mitloggen (sonst Tagesreset-Drift)
            if effective_delta_feed_in > 0:
                self._daily_feed_in_earnings += earnings_delta
                self._daily_feed_in_kwh += effective_delta_feed_in

        # Strompreis-Tracking
        if delta_import > 0:
            import_cost = delta_import * self.gross_price

            self._tracked_grid_import_kwh += delta_import
            self._total_grid_import_cost += import_cost

            self._daily_grid_import_kwh += delta_import
            self._daily_grid_import_cost += import_cost

            self._roll_monthly_tracking(today)
            self._monthly_grid_import_kwh += delta_import
            self._monthly_grid_import_cost += import_cost

        # Monatlicher Bucket (Rolling 12-Month)
        current_month = today.month
        if self._monthly_bucket_month != current_month:
            self._monthly_buckets[current_month] = {
                "self_consumption": 0.0,
                "grid_import": 0.0,
                "feed_in": 0.0,
                "wp": 0.0,
            }
            self._monthly_bucket_month = current_month

        bucket = self._monthly_buckets[current_month]
        # effective_delta_self ist durch die monotone Klemmung oben immer >= 0
        # (Issue #14). effective_delta_feed_in/delta_import bleiben selbstkorrigierend.
        bucket["self_consumption"] += effective_delta_self
        bucket["grid_import"] += delta_import
        bucket["feed_in"] += effective_delta_feed_in

        self._last_pv_production_kwh = current_pv
        self._last_grid_export_kwh = current_export
        self._last_grid_import_kwh = current_import
        self._notify_entities()

    async def _async_update_feed_in_statistic(self) -> None:
        """Liest den kumulierten Einspeiseerlös (€) aus der Recorder-Statistik.

        Bei Fehlern oder fehlender Statistik bleibt der letzte Wert gültig;
        gab es noch keinen, rechnet earnings_feed_in mit dem Akkumulator.
        """
        stat_id = self.feed_in_statistic
        if not stat_id:
            return
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import get_last_statistics

            result = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
            )
            rows = (result or {}).get(stat_id) or []
            total = rows[0].get("sum") if rows else None
        except Exception as err:  # Recorder nicht bereit o. Ä.
            _LOGGER.debug("Erlös-Statistik %s nicht lesbar: %s", stat_id, err)
            return
        if self._stopping or stat_id != self.feed_in_statistic:
            return
        if total is None:
            if not self._feed_in_statistic_warned:
                self._feed_in_statistic_warned = True
                _LOGGER.warning(
                    "Erlös-Statistik %s hat keine Summe — bitte die Statistik-ID prüfen", stat_id
                )
            return
        self._feed_in_statistic_warned = False
        self._feed_in_statistic_value = (stat_id, float(total))
        self._notify_entities()

    async def _async_update_quota_seasonal(self) -> None:
        """Reads last year's grid import from recorder statistics.

        Sets self._quota_seasonal, or None when there is not enough history
        (then the linear projection is used).
        """
        start = self.quota_start_date
        end = self.quota_end_date
        if not self.quota_enabled or start is None or end is None or not self.grid_import_entity:
            self._quota_seasonal = None
            return
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import (
                statistic_during_period,
            )
        except ImportError:
            self._quota_seasonal = None
            return

        now = dt_util.now()
        tz = now.tzinfo
        end_dt = start_of_day(end, tz)
        if now >= end_dt:
            self._quota_seasonal = None
            return
        shift = timedelta(days=QUOTA_SEASONAL_SHIFT_DAYS)
        recent = timedelta(days=QUOTA_SEASONAL_RECENT_DAYS)
        stat_id = self.grid_import_entity

        def _change(t0: datetime, t1: datetime) -> float | None:
            result = statistic_during_period(
                self.hass, t0, t1, stat_id, {"change"}, None
            )
            value = (result or {}).get("change")
            return float(value) if value is not None else None

        def _query() -> dict[str, float | None]:
            return {
                "last_year_rest_kwh": _change(now - shift, end_dt - shift),
                "recent_kwh": _change(now - recent, now),
                "recent_last_year_kwh": _change(now - recent - shift, now - shift),
            }

        try:
            values = await get_instance(self.hass).async_add_executor_job(_query)
        except Exception as err:  # recorder not ready, statistic missing, ...
            _LOGGER.debug("Seasonal quota forecast unavailable: %s", err)
            self._quota_seasonal = None
            return

        # Last year's recent window must have data, otherwise the history does
        # not reach back far enough and the rest window would be incomplete.
        if not values["recent_last_year_kwh"] or values["last_year_rest_kwh"] is None:
            if self._quota_seasonal is not None:
                _LOGGER.info("Seasonal quota forecast: not enough history, using linear projection")
            self._quota_seasonal = None
        else:
            self._quota_seasonal = {
                "last_year_rest_kwh": max(0.0, values["last_year_rest_kwh"]),
                "recent_kwh": max(0.0, values["recent_kwh"] or 0.0),
                "recent_last_year_kwh": max(0.0, values["recent_last_year_kwh"]),
                "updated": now.isoformat(timespec="minutes"),
            }
        self._notify_entities()

    @callback
    def _handle_daily_rollover(self, now: datetime) -> None:
        """Garantierter Tages-Reset um Mitternacht (Issue #7).

        Unabhängig von Sensor-Events: GoodWe-Wechselrichter gehen nachts
        offline (Sensoren unavailable), dadurch lief der bisherige
        event-getriebene Reset in _process_energy_update() ggf. erst Stunden
        später (oder gar nicht). Dieser Zeit-Trigger feuert verlässlich.
        """
        today = dt_util.now().date()
        # Monatswechsel unabhängig von Sensor-Events (Befund #8)
        self._roll_monthly_tracking(today)
        if self._daily_tracking_date == today:
            return
        _LOGGER.debug("Mitternachts-Reset: Tageswerte werden zurückgesetzt (%s)", today)
        self._daily_grid_import_cost = 0.0
        self._daily_grid_import_kwh = 0.0
        self._daily_feed_in_earnings = 0.0
        self._daily_feed_in_kwh = 0.0
        self._daily_tracking_date = today
        # Quota: Zählerstand für Tagesbeginn merken
        if self._grid_import_kwh and self._grid_import_kwh > 0:
            self._quota_day_start_meter = self._grid_import_kwh
            self._quota_day_start_date = today
        self._notify_entities()

    @callback
    def _handle_periodic_refresh(self, now: datetime) -> None:
        """Periodischer Heartbeat (Issue #8).

        Erzwingt eine Neuberechnung + Render, auch wenn die Quell-Sensoren
        gerade keine State-Events feuern. Ohne diesen Tick blieb die
        Hauptseite (Amortisation/Autarkie/Ersparnis) bei spärlichen
        Sensor-Updates stehen. _process_energy_update() ist idempotent:
        ohne neue Deltas ändert sich nichts außer dem Render-Zeitpunkt.
        """
        try:
            if (self._last_pv_production_kwh is not None
                    and self._last_grid_export_kwh is not None
                    and self._last_grid_import_kwh is not None):
                self._process_energy_update()
            else:
                self._notify_entities()
        except Exception as e:
            _LOGGER.debug("Periodischer Refresh-Fehler (ignoriert): %s", e)

    @callback
    def _on_state_changed(self, event: Event) -> None:
        """Handler für Zustandsänderungen der überwachten Entities."""
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")

        if not new_state or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return

        try:
            value = float(new_state.state)
        except (ValueError, TypeError):
            return

        if self._first_seen_date is None:
            self._first_seen_date = dt_util.now().date()

        changed = False

        # Energie-Sensoren — Wh→kWh Konvertierung
        if entity_id == self.pv_production_entity:
            self._pv_production_kwh = self._convert_energy_to_kwh(entity_id, value)
            self._energy_seen.add("_pv_production_kwh")
            changed = True
        elif entity_id == self.grid_export_entity:
            self._grid_export_kwh = self._convert_energy_to_kwh(entity_id, value)
            self._energy_seen.add("_grid_export_kwh")
            changed = True
        elif entity_id == self.grid_import_entity:
            self._grid_import_kwh = self._convert_energy_to_kwh(entity_id, value)
            self._energy_seen.add("_grid_import_kwh")
            changed = True
        elif entity_id == self.consumption_entity:
            self._consumption_kwh = self._convert_energy_to_kwh(entity_id, value)
            self._energy_seen.add("_consumption_kwh")
        elif entity_id == self.pv_power_entity:
            self._pv_power = self._convert_power_to_w(entity_id, value)
            self._notify_throttled()
        elif entity_id == self.house_power_entity:
            self._house_power = self._convert_power_to_w(entity_id, value)
            self._notify_throttled()
        elif entity_id == self.shiftable_load_entity:
            self._shiftable_load_power = self._convert_power_to_w(entity_id, value)
            self._notify_throttled()
        elif entity_id in (self.battery_soc_entity, self.battery_charge_entity, self.battery_discharge_entity,
                           self.battery_power_entity, self.grid_power_entity):
            self._notify_throttled()
        elif entity_id == self.benchmark_heatpump_entity:
            value = self._convert_energy_to_kwh(entity_id, value)
            if self._wp_first_seen_date is None:
                self._wp_first_seen_date = dt_util.now().date()
            if self._last_wp_kwh is not None and value >= self._last_wp_kwh:
                delta = value - self._last_wp_kwh
                # Sanity check: max 200 kWh pro Update (verhindert Absolutwert als Delta)
                if delta < 200:
                    self._tracked_wp_kwh += delta
                    # WP-Bucket-Update
                    if self._monthly_bucket_month is not None and self._monthly_bucket_month in self._monthly_buckets:
                        self._monthly_buckets[self._monthly_bucket_month]["wp"] += delta
            self._last_wp_kwh = value
            self._notify_entities()

        # PV-Strings (Delta-Tracking) — Wh→kWh Konvertierung
        elif entity_id in self._string_entity_ids:
            value = self._convert_energy_to_kwh(entity_id, value)
            if self._string_first_seen_date is None:
                self._string_first_seen_date = dt_util.now().date()
            last = self._string_last_kwh.get(entity_id)
            if last is not None and value >= last:
                self._string_tracked_kwh[entity_id] = (
                    self._string_tracked_kwh.get(entity_id, 0.0) + (value - last)
                )
            self._string_last_kwh[entity_id] = value
            self._notify_throttled()

        # PV-String Power Peak-Tracking
        elif entity_id in self._string_power_entity_ids:
            value = self._convert_power_to_w(entity_id, value)
            current_peak = self._string_peak_w.get(entity_id, 0.0)
            if value > current_peak:
                self._string_peak_w[entity_id] = value
            # Daily Peak: bei neuem Tag resetten
            today = dt_util.now().date()
            if self._string_daily_peak_date != today:
                self._string_daily_peak_w = {}
                self._string_daily_peak_date = today
            daily_peak = self._string_daily_peak_w.get(entity_id, 0.0)
            if value > daily_peak:
                self._string_daily_peak_w[entity_id] = value
            self._notify_throttled()

        if changed:
            self._process_energy_update()

    async def async_start(self) -> None:
        """Startet das Tracking."""
        # Initiale Werte laden (mit Wh→kWh Konvertierung).
        # Wir tracken pro Sensor, ob er beim Start tatsächlich verfügbar war —
        # nur dann darf _last_* als Baseline gesetzt werden. Sonst riskieren wir
        # bei Reload mit noch nicht ready Wechselrichter, dass _last_* = 0 bleibt
        # und der nächste State-Update den ganzen Zählerstand als Delta einbucht
        # (Issue #8).
        sensor_available: dict[str, bool] = {}
        for entity_id, attr in [
            (self.pv_production_entity, "_pv_production_kwh"),
            (self.grid_export_entity, "_grid_export_kwh"),
            (self.grid_import_entity, "_grid_import_kwh"),
            (self.consumption_entity, "_consumption_kwh"),
        ]:
            sensor_available[attr] = False
            if entity_id:
                state = self.hass.states.get(entity_id)
                if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    try:
                        setattr(self, attr, self._convert_energy_to_kwh(entity_id, float(state.state)))
                        sensor_available[attr] = True
                        self._energy_seen.add(attr)
                    except (ValueError, TypeError):
                        pass

        # _last_* nur setzen wenn der Sensor wirklich verfügbar war UND Restore
        # noch keinen Wert geliefert hat. So bleibt der defensive None-Check in
        # _process_energy_update() der Schutzmechanismus für unklare Zustände.
        if sensor_available["_pv_production_kwh"] and self._last_pv_production_kwh is None:
            self._last_pv_production_kwh = self._pv_production_kwh
        if sensor_available["_grid_export_kwh"] and self._last_grid_export_kwh is None:
            self._last_grid_export_kwh = self._grid_export_kwh
        if sensor_available["_grid_import_kwh"] and self._last_grid_import_kwh is None:
            self._last_grid_import_kwh = self._grid_import_kwh

        # Initial values for power sensors (kW/MW → W conversion, Issue #10)
        for entity_id, attr in [
            (self.pv_power_entity, "_pv_power"),
            (self.house_power_entity, "_house_power"),
            (self.shiftable_load_entity, "_shiftable_load_power"),
        ]:
            if entity_id:
                state = self.hass.states.get(entity_id)
                if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    try:
                        setattr(self, attr, self._convert_power_to_w(entity_id, float(state.state)))
                    except (ValueError, TypeError):
                        pass

        # Quota: Auto-Capture Zählerstand nur wenn 0 eingetragen
        # Erst am/nach Startdatum erfassen, damit kein Verbrauch von vor der Periode mitgezählt wird
        # Wenn der User einen Wert > 0 manuell eingetragen hat, wird dieser NICHT überschrieben
        quota_start = self.quota_start_date
        if (self.quota_enabled and self.quota_start_meter == 0 and self._grid_import_kwh > 0
                and quota_start is not None and dt_util.now().date() >= quota_start):
            self.quota_start_meter = self._grid_import_kwh
            _LOGGER.info(
                "Quota: Zählerstand automatisch erfasst: %.2f kWh",
                self.quota_start_meter,
            )
            new_opts = {**self.entry.options, CONF_QUOTA_START_METER: self._grid_import_kwh}
            self.hass.config_entries.async_update_entry(self.entry, options=new_opts)

        # Quota: Tages-Zählerstand initialisieren
        if self._grid_import_kwh > 0:
            if self._quota_day_start_date != dt_util.now().date():
                self._quota_day_start_meter = self._grid_import_kwh
            self._quota_day_start_date = dt_util.now().date()

        # WP-Sensor initialisieren (last-Wert + first_seen_date)
        if self.benchmark_heatpump_entity:
            state = self.hass.states.get(self.benchmark_heatpump_entity)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    val = self._convert_energy_to_kwh(
                        self.benchmark_heatpump_entity, float(state.state)
                    )
                    self._last_wp_kwh = val
                    if self._wp_first_seen_date is None:
                        self._wp_first_seen_date = dt_util.now().date()
                except (ValueError, TypeError):
                    pass

        # PV-Strings initialisieren
        for _, entity_id, power_entity, _ in self.pv_strings:
            state = self.hass.states.get(entity_id)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    # Same conversion as in _on_state_changed — otherwise a Wh/MWh
                    # string sensor books a wrong first delta after startup
                    self._string_last_kwh[entity_id] = self._convert_energy_to_kwh(
                        entity_id, float(state.state)
                    )
                except (ValueError, TypeError):
                    pass
            if power_entity:
                p_state = self.hass.states.get(power_entity)
                if p_state and p_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    try:
                        val = self._convert_power_to_w(power_entity, float(p_state.state))
                        current = self._string_peak_w.get(power_entity, 0.0)
                        if val > current:
                            self._string_peak_w[power_entity] = val
                    except (ValueError, TypeError):
                        pass
        if self.pv_strings and self._string_first_seen_date is None:
            self._string_first_seen_date = dt_util.now().date()

        # Benchmark-Snapshot auto-initialisieren (frischer Start)
        if self.benchmark_enabled and self._benchmark_start_date is None:
            self._benchmark_start_date = dt_util.now().date()
            self._benchmark_start_self_consumption = self._total_self_consumption_kwh
            self._benchmark_start_grid_import = self._tracked_grid_import_kwh
            self._benchmark_start_feed_in = self._total_feed_in_kwh
            _LOGGER.info(
                "Benchmark-Snapshot initialisiert: date=%s, self=%.2f, grid=%.2f, feed=%.2f",
                self._benchmark_start_date,
                self._benchmark_start_self_consumption,
                self._benchmark_start_grid_import,
                self._benchmark_start_feed_in,
            )

        # €-Wert der Energie-Korrekturen festschreiben (Erstbewertung nach Update)
        # — VOR dem Helper-Restore, damit der Helper-Offset darauf aufsetzt.
        self._fix_offset_valuation()

        # Versuche zuerst vom Helper zu restoren (falls konfiguriert)
        if self.restore_from_helper and self.amortisation_helper:
            restored = await self._restore_from_helper()
            if restored:
                _LOGGER.info("Amortisation erfolgreich von Helper wiederhergestellt")

        @callback
        def delayed_init_check(_now: datetime) -> None:
            if self._stopping:
                return
            if not self._restored and self._total_self_consumption_kwh == 0:
                _LOGGER.info("Keine restored Daten, initialisiere von Sensoren")
                self._initialize_from_sensors()
            # Always mark as restored so sensors become available
            if not self._restored:
                self._restored = True
                self._notify_entities()

        from homeassistant.helpers.event import async_call_later
        # Handle merken, damit async_stop() den Timer bei Unload abbricht
        self._remove_listeners.append(
            async_call_later(self.hass, 60.0, delayed_init_check)
        )

        # Nur die konfigurierten Entities beobachten statt jedes State-Change-
        # Event im ganzen System (Befund #9)
        self._subscribe_state_listener()

        # Zeitbasierte Trigger (Issues #7 + #8) — unabhängig von Sensor-Events.
        from homeassistant.helpers.event import (
            async_track_time_change,
            async_track_time_interval,
        )
        # Garantierter Tages-Reset kurz nach Mitternacht (Issue #7)
        self._remove_listeners.append(
            async_track_time_change(
                self.hass, self._handle_daily_rollover,
                hour=0, minute=0, second=10,
            )
        )
        # Heartbeat alle 5 Minuten erzwingt Render der Hauptseite (Issue #8)
        self._remove_listeners.append(
            async_track_time_interval(
                self.hass, self._handle_periodic_refresh, timedelta(minutes=5),
            )
        )

        # Erlös-Statistik: kurz nach dem Start, dann stündlich. Immer registriert,
        # weil die Statistik auch ohne Reload in den Optionen gesetzt werden kann.
        @callback
        def _schedule_feed_in_statistic(_now: datetime) -> None:
            if not self._stopping and self.feed_in_statistic:
                self.hass.async_create_task(self._async_update_feed_in_statistic())

        self._remove_listeners.append(
            async_call_later(self.hass, 30.0, _schedule_feed_in_statistic)
        )
        self._remove_listeners.append(
            async_track_time_interval(
                self.hass, _schedule_feed_in_statistic, timedelta(hours=1),
            )
        )

        # Seasonal quota forecast: shortly after start, then hourly
        if self.quota_enabled and self.grid_import_entity:
            from homeassistant.helpers.event import async_call_later as _call_later

            @callback
            def _schedule_seasonal(_now: datetime) -> None:
                if self._stopping:
                    return
                self.hass.async_create_task(self._async_update_quota_seasonal())

            self._remove_listeners.append(
                _call_later(self.hass, 120.0, _schedule_seasonal)
            )
            self._remove_listeners.append(
                async_track_time_interval(
                    self.hass, _schedule_seasonal, timedelta(hours=1),
                )
            )

        # --- Load Forecast (24x7 profile) — nur wenn aktiviert + Verbrauchs-Entity da ist
        if self.forecast_enabled and self.consumption_entity:
            try:
                from .forecast import LoadForecaster
                self.forecaster = LoadForecaster(
                    hass=self.hass,
                    consumption_entity=self.consumption_entity,
                    hp_entity=self.forecast_hp_entity,
                    ev_entity=self.forecast_ev_entity,
                    weeks=int(self.forecast_weeks),
                    modal_drop=bool(self.forecast_modal_drop),
                    on_update=self._notify_entities,
                )
                await self.forecaster.async_start()
                _LOGGER.info(
                    "LoadForecaster gestartet: weeks=%s modal_drop=%s hp=%s ev=%s",
                    self.forecast_weeks, self.forecast_modal_drop,
                    self.forecast_hp_entity, self.forecast_ev_entity,
                )
            except Exception as e:
                _LOGGER.warning("LoadForecaster konnte nicht gestartet werden: %s", e)
                self.forecaster = None

        self._notify_entities()

    def _tracked_entity_ids(self) -> list[str]:
        """Alle Entities, deren Zustandsänderungen der Controller verarbeitet."""
        ids = {
            self.pv_production_entity, self.grid_export_entity,
            self.grid_import_entity, self.consumption_entity,
            self.pv_power_entity, self.house_power_entity, self.shiftable_load_entity,
            self.battery_soc_entity, self.battery_charge_entity, self.battery_discharge_entity,
            self.battery_power_entity, self.grid_power_entity,
            self.benchmark_heatpump_entity,
        }
        ids |= self._string_entity_ids
        ids |= self._string_power_entity_ids
        return sorted(e for e in ids if e)

    def _subscribe_state_listener(self) -> None:
        """(Neu-)Abonniert State-Changes der konfigurierten Entities.

        Wird auch nach Options-Änderungen ohne Reload aufgerufen, damit neu
        gewählte Sensoren sofort beobachtet werden.
        """
        from homeassistant.helpers.event import async_track_state_change_event

        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        if self._stopping:
            return
        entity_ids = self._tracked_entity_ids()
        if entity_ids:
            self._state_unsub = async_track_state_change_event(
                self.hass, entity_ids, self._on_state_changed
            )

    async def async_stop(self) -> None:
        """Stoppt das Tracking.

        Setzt zuerst _stopping, damit keine Entity-Updates und kein Helper-Sync
        mehr passieren, und bricht dann alle Listener und Timer ab.
        """
        self._stopping = True
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        if self._notify_pending_unsub is not None:
            self._notify_pending_unsub()
            self._notify_pending_unsub = None
        self._fast_listeners.clear()
        for remove in self._remove_listeners:
            try:
                remove()
            except Exception as e:
                _LOGGER.debug("Listener-Abmeldung fehlgeschlagen (ignoriert): %s", e)
        self._remove_listeners.clear()
        self._entity_listeners.clear()
        if self.forecaster is not None:
            try:
                await self.forecaster.async_stop()
            except Exception as e:
                _LOGGER.debug("Forecaster-Stop Fehler (ignoriert): %s", e)
            self.forecaster = None

    def _init_sensors_available(self) -> bool:
        """True, wenn alle für die Erstberechnung konfigurierten Zähler Werte liefern."""
        entity_ids = [self.pv_production_entity, self.grid_export_entity]
        if self.battery_charge_entity and self.battery_discharge_entity:
            entity_ids += [self.battery_charge_entity, self.battery_discharge_entity]
        for entity_id in filter(None, entity_ids):
            state = self.hass.states.get(entity_id)
            try:
                if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                    return False
                float(state.state)
            except (ValueError, TypeError):
                return False
        return True

    def reset_amortisation_tracking(self) -> bool:
        """Amortisation neu aus den Sensor-Totals initialisieren (Options → Reset).

        Baselines werden IMMER verworfen: Schlägt die Neu-Initialisierung fehl
        (Sensor unavailable), würden sonst die alten Baselines gegen die auf 0
        gesetzten Totals gerechnet. Der Helper-Offset wird ebenfalls verworfen —
        nach dem Reset gilt der neu berechnete Stand (+ Options-Offset), der
        dann in den Helper synchronisiert wird.

        Liefert ein benötigter Zähler gerade keinen Wert, passiert nichts (False):
        Sonst wäre der Stand gelöscht, ohne neu berechnet zu werden.
        """
        if not self._init_sensors_available():
            _LOGGER.warning("Amortisation nicht zurückgesetzt: PV-, Einspeise- oder Batterie-Zähler nicht verfügbar")
            return False
        self._total_self_consumption_kwh = 0.0
        self._total_feed_in_kwh = 0.0
        self._accumulated_savings_self = 0.0
        self._accumulated_earnings_feed = 0.0
        self._first_seen_date = None
        self._helper_offset = None
        self._baseline_pv_production_kwh = None
        self._baseline_grid_export_kwh = None
        self._baseline_self_consumption_kwh = None
        self._baseline_feed_in_kwh = None
        self._baseline_consumption_kwh = None
        self._baseline_grid_import_kwh = None
        self._initialize_from_sensors()
        self._last_pv_production_kwh = self._pv_production_kwh
        self._last_grid_export_kwh = self._grid_export_kwh
        self._notify_entities()
        return True

    def reset_grid_import_tracking(self) -> None:
        """Setzt das Strompreis-Tracking auf 0 zurück."""
        _LOGGER.info(
            "Strompreis-Tracking wird zurückgesetzt (war: %.2f kWh, %.2f €)",
            self._tracked_grid_import_kwh, self._total_grid_import_cost
        )
        self._tracked_grid_import_kwh = 0.0
        self._total_grid_import_cost = 0.0
        self._daily_grid_import_kwh = 0.0
        self._daily_grid_import_cost = 0.0
        self._monthly_grid_import_kwh = 0.0
        self._monthly_grid_import_cost = 0.0
        self._last_grid_import_kwh = self._grid_import_kwh
        self._notify_entities()

    def reset_benchmark_tracking(self) -> None:
        """Setzt Benchmark/WP-Tracking zurück — Snapshot der aktuellen Werte."""
        _LOGGER.info("Benchmark-Tracking wird zurückgesetzt (WP war: %.2f kWh)", self._tracked_wp_kwh)
        # WP-Tracking zurücksetzen
        self._tracked_wp_kwh = 0.0
        self._wp_first_seen_date = None
        self._last_wp_kwh = None
        # Benchmark-Startpunkt auf jetzt setzen
        self._benchmark_start_date = dt_util.now().date()
        self._benchmark_start_self_consumption = self._total_self_consumption_kwh
        self._benchmark_start_grid_import = self._tracked_grid_import_kwh
        self._benchmark_start_feed_in = self._total_feed_in_kwh
        # Monthly Buckets zurücksetzen
        self._monthly_buckets = {}
        self._monthly_bucket_month = None
        self._notify_entities()

    def reset_pv_strings_tracking(self) -> None:
        """Setzt PV-String-Tracking und Peaks zurück."""
        _LOGGER.info("PV-Strings-Tracking wird zurückgesetzt")
        self._string_tracked_kwh.clear()
        self._string_last_kwh.clear()
        self._string_first_seen_date = None
        self._string_peak_w.clear()
        self._string_daily_peak_w.clear()
        self._string_daily_peak_date = None
        self._notify_entities()


def _structure_signature(opts: dict[str, Any]) -> tuple:
    """Optionen, deren Änderung einen Reload erfordert (siehe Update-Listener)."""
    def val(key, default=None):
        v = opts.get(key, default)
        return default if v is None else v

    strings = tuple(
        (
            (opts.get(name_key) or "").strip(),
            opts.get(entity_key) or None,
            opts.get(power_key) or None,
            str(opts.get(kwp_key) or 0),
        )
        for name_key, entity_key, power_key, kwp_key in PV_STRING_CONFIGS
    )
    return (
        val(CONF_QUOTA_ENABLED, DEFAULT_QUOTA_ENABLED),
        val(CONF_BATTERY_SOC_ENTITY),
        val(CONF_BATTERY_CHARGE_ENTITY),
        val(CONF_BATTERY_DISCHARGE_ENTITY),
        val(CONF_BENCHMARK_ENABLED, DEFAULT_BENCHMARK_ENABLED),
        val(CONF_BENCHMARK_HEATPUMP, DEFAULT_BENCHMARK_HEATPUMP),
        val(CONF_FORECAST_ENABLED, DEFAULT_FORECAST_ENABLED),
        str(val(CONF_FORECAST_WEEKS, DEFAULT_FORECAST_WEEKS)),
        val(CONF_FORECAST_MODAL_DROP, DEFAULT_FORECAST_MODAL_DROP),
        val(CONF_FORECAST_HP_ENTITY),
        val(CONF_FORECAST_EV_ENTITY),
        val(CONF_GRID_EXPORT_ENTITY),
        val(CONF_GRID_IMPORT_ENTITY),
        val(CONF_CONSUMPTION_ENTITY),
        val(CONF_PV_POWER_ENTITY),
        val(CONF_HOUSE_POWER_ENTITY),
        strings,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Setup der Integration."""
    ctrl = PVManagementFixController(hass, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {DATA_CTRL: ctrl}

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await ctrl.async_start()

    async def handle_reset_grid_import(call):
        """Handle reset_grid_import service call."""
        for entry_data in hass.data.get(DOMAIN, {}).values():
            controller = entry_data.get(DATA_CTRL)
            if controller:
                controller.reset_grid_import_tracking()

    if not hass.services.has_service(DOMAIN, "reset_grid_import"):
        hass.services.async_register(DOMAIN, "reset_grid_import", handle_reset_grid_import)

    # async_on_unload: Listener wird beim Unload abgemeldet, sonst sammeln sich
    # bei jedem Reload weitere Update-Listener an (Befund #4)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True




async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Entlädt die Integration."""
    try:
        # Controller ZUERST stoppen (Listener, Timer, Helper-Sync), damit der
        # alte Controller während/nach dem Entladen der Plattformen nichts mehr
        # schreibt — sonst Race mit dem neuen Controller beim Reload (Befund #3).
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        ctrl = entry_data.get(DATA_CTRL) if entry_data else None
        if ctrl:
            await ctrl.async_stop()
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if unload_ok and DOMAIN in hass.data:
            hass.data[DOMAIN].pop(entry.entry_id, None)
        return unload_ok
    except Exception as e:
        _LOGGER.error("Fehler beim Entladen: %s", e)
        return False


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handler für Options-Updates. Reload bei strukturellen Änderungen."""
    try:
        if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
            ctrl = hass.data[DOMAIN][entry.entry_id].get(DATA_CTRL)
            if ctrl:
                # Reload bei strukturellen Änderungen: Quota/Batterie/Benchmark/
                # Forecast, Export-/Import-/Verbrauchs-Entity, Leistungssensoren
                # (PV-Überschuss) und PV-Strings — davon hängt ab, welche Entities
                # angelegt werden bzw. was nur beim Start aufgebaut wird.
                opts = {**entry.data, **entry.options}
                needs_reload = ctrl._structure_sig != _structure_signature(opts)

                if needs_reload:
                    _LOGGER.info("Strukturelle Änderung erkannt, Reload wird ausgeführt")
                    await hass.config_entries.async_reload(entry.entry_id)
                else:
                    ctrl._load_options()
                    # Geänderte Sensor-Auswahl sofort beobachten
                    ctrl._subscribe_state_listener()
                    # Geänderte Energie-Korrektur: nur das Delta zum jetzt gültigen
                    # Preis bewerten (Issue #19)
                    ctrl._fix_offset_valuation()
                    ctrl._notify_entities()
                    # Neu gewählte Erlös-Statistik sofort lesen
                    await ctrl._async_update_feed_in_statistic()
                    _LOGGER.info("PV Management Fixpreis Optionen aktualisiert")
    except Exception as e:
        _LOGGER.error("Fehler beim Aktualisieren der Optionen: %s", e)
