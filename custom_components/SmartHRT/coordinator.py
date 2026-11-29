"""Coordinator central de SmartHRT : machine à états, modèle thermique et persistance."""

import asyncio
import logging
from datetime import datetime, timedelta
from datetime import time as dt_time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceNotFound
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter

from .const import (
    CONF_NAME,
    CONF_RECOVERYCALC_HOUR,
    CONF_SENSOR_INTERIOR_TEMP,
    CONF_TARGET_HOUR,
    CONF_TSP,
    CONF_WEATHER_ENTITY,
    DEFAULT_RCTH,
    DEFAULT_RECOVERYCALC_HOUR,
    DEFAULT_RELAXATION_FACTOR,
    DEFAULT_RPTH,
    DEFAULT_TSP,
    DOMAIN,
    FORECAST_HOURS,
    MAX_PLAUSIBLE_TEMP_RATE_C_PER_HOUR,
    MIN_DURATION_THRESHOLD_HOURS,
    MIN_LEARNING_DURATION_HOURS,
    MIN_TEMP_JUMP_FALLBACK_C,
    MIN_TEMP_JUMP_FLOOR_C,
    TEMP_DECREASE_THRESHOLD,
    WIND_HIGH,
    WIND_LOW,
    TimerKey,
)
from .core import (
    TRANSITION_ACTIONS,
    VALID_TRANSITIONS,
    Action,
    SmartHRTState,
    SmartHRTStateMachine,
    StateTransitionResult,
    ThermalCoefficients,
    ThermalConfig,
    ThermalSolver,
    ThermalState,
)
from .data_model import SmartHRTData
from .timer_manager import TimerManager

_LOGGER = logging.getLogger(__name__)


class SmartHRTCoordinator(DataUpdateCoordinator[SmartHRTData]):
    """Coordinateur central de SmartHRT, piloté par événements et triggers (pas de polling)."""

    STORAGE_VERSION = 1

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"SmartHRT {entry.data.get(CONF_NAME, 'SmartHRT')}",
            update_interval=None,  # Pas de polling automatique, mises à jour manuelles
        )

        self._entry = entry
        self._unsub_listeners: list = []
        # Tâches fire-and-forget (sauvegardes) conservées pour pouvoir les
        # attendre/annuler dans async_unload ; purgées à la complétion.
        self._background_tasks: set[asyncio.Task] = set()
        # Dernier relevé intérieur accepté et son timestamp, utilisés pour borner
        # le taux de variation plausible (°C/h). Distinct de data.interior_temp
        # pour ne pas mélanger état persisté/exposé et validation interne.
        self._last_interior_temp: float | None = None
        self._last_interior_temp_timestamp: datetime | None = None
        self._timer_manager = TimerManager(hass)
        # Les coefficients appris (RCth, RPth) et l'état survivent aux redémarrages
        self._store: Store = Store(
            hass, self.STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )

        # Les réglages dynamiques (tsp, heures) sont déplacés de entry.data vers
        # entry.options par l'options flow : options a priorité sur data.
        config = {**entry.data, **entry.options}
        self.data = SmartHRTData(
            name=config.get(CONF_NAME, "SmartHRT"),
            tsp=config.get(CONF_TSP, DEFAULT_TSP),
            target_hour=self._parse_time(config.get(CONF_TARGET_HOUR, "06:00:00")),
            recoverycalc_hour=self._parse_time(
                config.get(CONF_RECOVERYCALC_HOUR, DEFAULT_RECOVERYCALC_HOUR)
            ),
        )

        # Démarrage en INITIALIZING ; la transition vers l'état restauré est faite
        # par _restore_state_after_restart().
        log_prefix = f"[{self.data.name}#{entry.entry_id[:8]}]"
        self._state_machine = SmartHRTStateMachine(
            SmartHRTState.INITIALIZING,
            transition_actions=TRANSITION_ACTIONS,
            logger=_LOGGER,  # type: ignore[arg-type]
            log_prefix=log_prefix,
        )
        self._state_machine.on_enter(SmartHRTState.HEATING_ON, self._on_state_entered)
        self._state_machine.on_enter(
            SmartHRTState.DETECTING_LAG, self._on_state_entered
        )
        self._state_machine.on_enter(SmartHRTState.MONITORING, self._on_state_entered)
        self._state_machine.on_enter(SmartHRTState.RECOVERY, self._on_state_entered)
        self._state_machine.on_enter(
            SmartHRTState.HEATING_PROCESS, self._on_state_entered
        )

        self._interior_temp_sensor_id = entry.data.get(CONF_SENSOR_INTERIOR_TEMP)
        self._weather_entity_id = entry.data.get(CONF_WEATHER_ENTITY)

        thermal_config = ThermalConfig(
            wind_low_kmh=WIND_LOW,
            wind_high_kmh=WIND_HIGH,
            default_rcth=DEFAULT_RCTH,
            default_rpth=DEFAULT_RPTH,
            default_relaxation_factor=DEFAULT_RELAXATION_FACTOR,
        )
        self._thermal_solver = ThermalSolver(
            thermal_config, logger=_LOGGER, log_prefix=log_prefix
        )

    def _log_prefix(self) -> str:
        """Préfixe de log (nom + entry_id) pour distinguer plusieurs instances."""
        return f"[{self.data.name}#{self._entry.entry_id[:8]}]"

    # ─────────────────────────────────────────────────────────────────────────
    # Conversion des unités de température
    # ─────────────────────────────────────────────────────────────────────────

    def _get_sensor_unit(self, entity_id: str) -> str:
        """Unité de température d'un capteur (CELSIUS par défaut).

        Weather : attribut temperature_unit ; sensor : unit_of_measurement.
        """
        state = self.hass.states.get(entity_id)
        if state and state.attributes:
            # Weather entities: lire l'attribut temperature_unit
            if entity_id.startswith("weather."):
                unit = state.attributes.get("temperature_unit")
                if unit == UnitOfTemperature.FAHRENHEIT:
                    return UnitOfTemperature.FAHRENHEIT
                # Défaut pour weather: Celsius (Météo France, etc.)
                return UnitOfTemperature.CELSIUS
            # Sensor entities: unit_of_measurement reflète l'unité exposée
            unit = state.attributes.get("unit_of_measurement")
            if unit == UnitOfTemperature.FAHRENHEIT:
                return UnitOfTemperature.FAHRENHEIT
        return UnitOfTemperature.CELSIUS

    def _normalize_to_celsius(
        self, temp: float | None, source_unit: str = UnitOfTemperature.CELSIUS
    ) -> float | None:
        """Convertit une température vers °C (le ThermalSolver travaille en °C)."""
        if temp is None:
            return None
        if source_unit == UnitOfTemperature.FAHRENHEIT:
            return TemperatureConverter.convert(
                temp, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
            )
        return temp

    # ─────────────────────────────────────────────────────────────────────────
    # Conversion des unités de vitesse du vent
    # ─────────────────────────────────────────────────────────────────────────

    def _get_wind_speed_unit(self, entity_id: str) -> UnitOfSpeed:
        """Unité de vitesse du vent d'un capteur (km/h par défaut).

        Weather : attribut wind_speed_unit ; sensor : unit_of_measurement.
        """
        state = self.hass.states.get(entity_id)
        if state and state.attributes:
            # Weather entities: lire l'attribut wind_speed_unit
            if entity_id.startswith("weather."):
                unit = state.attributes.get("wind_speed_unit")
                if unit in (
                    UnitOfSpeed.MILES_PER_HOUR,
                    UnitOfSpeed.KILOMETERS_PER_HOUR,
                    UnitOfSpeed.KNOTS,
                    UnitOfSpeed.FEET_PER_SECOND,
                    UnitOfSpeed.METERS_PER_SECOND,
                ):
                    return UnitOfSpeed(unit)
                # Fallback: la plupart des weather integrations utilisent km/h
                return UnitOfSpeed.KILOMETERS_PER_HOUR
            # Sensor entities: unit_of_measurement reflète l'unité exposée
            unit = state.attributes.get("unit_of_measurement")
            if unit in (
                UnitOfSpeed.MILES_PER_HOUR,
                UnitOfSpeed.KILOMETERS_PER_HOUR,
                UnitOfSpeed.KNOTS,
                UnitOfSpeed.FEET_PER_SECOND,
                UnitOfSpeed.METERS_PER_SECOND,
            ):
                return UnitOfSpeed(unit)
        # Fallback: km/h (unité la plus courante pour le vent)
        return UnitOfSpeed.KILOMETERS_PER_HOUR

    def _normalize_to_ms(
        self,
        speed: float | None,
        source_unit: UnitOfSpeed = UnitOfSpeed.METERS_PER_SECOND,
    ) -> float | None:
        """Convertit une vitesse de vent vers m/s (unité du ThermalSolver)."""
        if speed is None:
            return None
        if source_unit == UnitOfSpeed.METERS_PER_SECOND:
            return speed
        return SpeedConverter.convert(speed, source_unit, UnitOfSpeed.METERS_PER_SECOND)

    def _normalize_to_kmh(
        self,
        speed: float | None,
        source_unit: UnitOfSpeed = UnitOfSpeed.KILOMETERS_PER_HOUR,
    ) -> float | None:
        """Convertit une vitesse de vent vers km/h (unité de wind_speed_forecast_avg)."""
        if speed is None:
            return None
        if source_unit == UnitOfSpeed.KILOMETERS_PER_HOUR:
            return speed
        return SpeedConverter.convert(
            speed, source_unit, UnitOfSpeed.KILOMETERS_PER_HOUR
        )

    def _on_state_entered(
        self, _old_state: SmartHRTState, new_state: SmartHRTState
    ) -> None:
        """Synchronise l'état exposé avec la machine à états."""
        self.data.current_state = new_state

    def transition_to(self, new_state: SmartHRTState) -> bool:
        """Effectue une transition d'état si elle est valide (logs émis par la machine à états)."""
        return self._state_machine.transition_to(new_state)

    def _apply_state_transition_with_actions(
        self,
        new_state: SmartHRTState,
        updates: dict[str, object] | None = None,
        omit_actions: set[Action] | None = None,
    ) -> list[Action] | None:
        current = self._state_machine.state
        valid_targets = VALID_TRANSITIONS.get(current, set())
        if not self._state_machine.can_transition(current, new_state):
            _LOGGER.warning(
                "%s Transition invalide %s → %s (autorisées: %s)",
                self._log_prefix(),
                current.value,
                new_state.value,
                (
                    ", ".join(s.value for s in valid_targets)
                    if valid_targets
                    else "aucune"
                ),
            )
            return None

        self.data.update(current_state=new_state, **(updates or {}))
        self._state_machine._force_state_unsafe(new_state, run_callbacks=False)

        actions = self._state_machine.actions_for_transition(current, new_state)
        if omit_actions:
            actions = [action for action in actions if action not in omit_actions]
        return actions

    def transition_with_actions(
        self, new_state: SmartHRTState
    ) -> StateTransitionResult:
        """Effectue une transition et retourne les actions à exécuter (logs émis par la machine à états)."""
        return self._state_machine.transition_with_actions(new_state)

    def _execute_actions(self, actions: list[Action]) -> None:
        """Exécute les actions émises par la machine à états (handlers sync et async)."""
        if not actions:
            return

        action_handlers = {
            Action.SNAPSHOT_RECOVERY_START: self._snapshot_recovery_start,
            Action.SNAPSHOT_RECOVERY_END: self._snapshot_recovery_end,
            Action.CALCULATE_RCTH: self._calculate_rcth_at_recovery_start,
            Action.CALCULATE_RPTH: self._calculate_rpth_at_recovery_end,
            Action.SAVE_DATA: self._save_learned_data,
            Action.SCHEDULE_RECOVERY_UPDATE: self._schedule_recovery_update_from_data,
            Action.CANCEL_RECOVERY_TIMER: self._cancel_recovery_start_timer,
        }

        _LOGGER.debug(
            "%s Exécution actions: %s",
            self._log_prefix(),
            [a.value for a in actions],
        )

        for action in actions:
            handler = action_handlers.get(action)
            if not handler:
                _LOGGER.warning(
                    "%s Action non gérée: %s", self._log_prefix(), action.value
                )
                continue
            try:
                result = handler()
                if asyncio.iscoroutine(result):
                    self.hass.async_create_task(result)
            except Exception as e:
                _LOGGER.error(
                    "%s Erreur lors de l'action %s: %s",
                    self._log_prefix(),
                    action.value,
                    e,
                )

    def _cancel_recovery_start_timer(self) -> None:
        """Annule le trigger de recovery_start si présent."""
        self._timer_manager.cancel(TimerKey.RECOVERY_START)

    def _snapshot_recovery_start(self) -> None:
        """Snapshot des données au démarrage de relance."""
        self.data.time_recovery_start = dt_util.now()
        self.data.temp_recovery_start = self.data.interior_temp or 17.0
        self.data.text_recovery_start = self.data.exterior_temp or 0.0

    def _snapshot_recovery_end(self) -> None:
        """Snapshot des données à la fin de relance."""
        self.data.time_recovery_end = dt_util.now()
        self.data.temp_recovery_end = self.data.interior_temp or 17.0
        self.data.text_recovery_end = self.data.exterior_temp or 0.0

    def _calculate_rcth_at_recovery_start(self) -> None:
        """Calcule RCth au démarrage de relance."""
        self.calculate_rcth_at_recovery_start()

    def _calculate_rpth_at_recovery_end(self) -> None:
        """Calcule RPth à la fin de relance."""
        self.calculate_rpth_at_recovery_end()

    def _schedule_recovery_update_from_data(self) -> None:
        """Programme la mise à jour de relance si une heure est connue."""
        if self.data.recovery_update_hour:
            self._schedule_recovery_update(self.data.recovery_update_hour)

    def force_state(self, new_state: SmartHRTState) -> None:
        """Force un changement d'état sans validation (fallback et services admin uniquement)."""
        old_state = self._state_machine.state
        if new_state == old_state:
            return

        self.data.update(current_state=new_state)
        self._state_machine._force_state_unsafe(new_state, run_callbacks=False)

        _LOGGER.info(
            "%s État forcé %s → %s",
            self._log_prefix(),
            old_state.value,
            new_state.value,
        )

    async def _async_update_data(self) -> SmartHRTData:
        """Retourne les données courantes (mises à jour pilotées par événements, pas par polling)."""
        return self.data

    @staticmethod
    def _parse_time(time_str: str) -> dt_time:
        """Parse une chaîne de temps en objet time"""
        try:
            parts = time_str.split(":")
            return dt_time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            return dt_time(6, 0, 0)

    # ─────────────────────────────────────────────────────────────────────────
    # Setup / Unload
    # ─────────────────────────────────────────────────────────────────────────

    def _create_tracked_task(self, coro, name: str | None = None) -> asyncio.Task:
        """Crée une tâche de fond dont la référence est conservée pour async_unload().

        `name` n'est pas transmis à hass.async_create_task() : le MockHass des
        tests n'accepte pas ce kwarg. Il sert uniquement à task.set_name().
        """
        task = self.hass.async_create_task(coro)
        if name and hasattr(task, "set_name"):
            task.set_name(name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def async_setup(self) -> None:
        """Configuration asynchrone ; les opérations météo sont différées pour ne pas bloquer le setup."""
        _LOGGER.debug(
            "%s Configuration - TSP=%.1f°C, target_hour=%s, recoverycalc_hour=%s",
            self._log_prefix(),
            self.data.tsp,
            self.data.target_hour,
            self.data.recoverycalc_hour,
        )

        await self._restore_learned_data()

        await self._update_initial_states()
        self._setup_listeners()
        self._setup_time_triggers()

        # Ne dépend pas de la météo
        await self._restore_state_after_restart()

        # Initialisation météo différée : les service calls peuvent prendre >1s
        if self._weather_entity_id:
            weather = self.hass.states.get(self._weather_entity_id)
            if weather is None:
                _LOGGER.debug(
                    "%s Entité météo %s pas encore disponible, initialisation différée",
                    self._log_prefix(),
                    self._weather_entity_id,
                )
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._on_homeassistant_started
                )
            else:
                self.hass.async_create_task(
                    self._complete_weather_setup(),
                    name=f"SmartHRT {self.data.name} weather setup",
                )
        else:
            self.hass.async_create_task(
                self._complete_weather_setup(),
                name=f"SmartHRT {self.data.name} weather setup",
            )

    async def _on_homeassistant_started(self, event: Event) -> None:
        """Initialise la météo une fois toutes les intégrations chargées."""
        _LOGGER.info(
            "%s Home Assistant démarré, initialisation météo de %s",
            self._log_prefix(),
            self._weather_entity_id,
        )
        await self._complete_weather_setup()

    async def _complete_weather_setup(self) -> None:
        """Termine l'initialisation des fonctionnalités dépendantes de la météo."""
        await self._update_weather_forecasts()

        # Ne pas écraser recovery_start_hour si déjà valide pour aujourd'hui
        now = dt_util.now()
        should_recalculate = True
        if self.data.recovery_start_hour:
            if self.data.recovery_start_hour.date() == now.date():
                _LOGGER.debug(
                    "%s recovery_start_hour déjà défini pour aujourd'hui (%s), pas de recalcul",
                    self._log_prefix(),
                    self.data.recovery_start_hour.strftime("%H:%M"),
                )
                should_recalculate = False

        if should_recalculate:
            self.calculate_recovery_time()

        if self.data.recovery_start_hour and self.data.recovery_start_hour > now:
            self._schedule_recovery_start(self.data.recovery_start_hour)

        # Le trigger est toujours programmé pour maintenir la chaîne de mises à jour active
        if self.data.smartheating_mode and self.data.recovery_start_hour:
            update_time = self.calculate_recovery_update_time()
            if update_time:
                self.data.recovery_update_hour = update_time
                self._schedule_recovery_update(update_time)

    async def _restore_learned_data(self) -> None:
        """Restaure les coefficients appris (RCth, RPth) et l'état persistés."""
        stored_data = await self._store.async_load()
        if stored_data:
            _LOGGER.info(
                "%s Restoration des données apprises depuis le stockage",
                self._log_prefix(),
            )

            # Migration de l'ancien format (valeurs complexes encodées via __type__)
            if self._is_legacy_format(stored_data):
                _LOGGER.debug("%s Migration depuis l'ancien format", self._log_prefix())
                stored_data = SmartHRTData.migrate_legacy_format(stored_data)

            self.data = SmartHRTData.from_dict(stored_data, defaults=self.data)

            _LOGGER.debug(
                "%s Données restaurées: state=%s, rcth=%.2f, rpth=%.2f, recovery_calc_mode=%s, temp_forecast=%.1f°C, wind_forecast=%.1f",
                self._log_prefix(),
                self.data.current_state,
                self.data.rcth,
                self.data.rpth,
                self.data.recovery_calc_mode,
                self.data.temperature_forecast_avg,
                self.data.wind_speed_forecast_avg,
            )
        else:
            _LOGGER.debug(
                "%s Aucune donnée apprise trouvée, utilisation des défauts",
                self._log_prefix(),
            )

        # La transition est différée à _restore_state_after_restart(), après
        # vérification de cohérence de l'état persisté (on reste en INITIALIZING).
        _LOGGER.debug(
            "%s État persisté: %s (transition différée)",
            self._log_prefix(),
            self.data.current_state.value,
        )

    def _is_legacy_format(self, data: dict) -> bool:
        """Détecte l'ancien format de persistance (current_state en string simple)."""
        # Si current_state est une string simple (pas un dict), c'est l'ancien format
        current_state = data.get("current_state")
        if isinstance(current_state, str):
            return True
        # Si c'est un dict avec __type__, c'est le nouveau format
        if isinstance(current_state, dict) and "__type__" in current_state:
            return False
        # Par défaut, considérer comme nouveau format
        return False

    async def _save_learned_data(self) -> None:
        """Sauvegarde coefficients appris et état (après chaque transition et cycle d'apprentissage)."""
        data_to_store = self.data.as_dict()
        await self._store.async_save(data_to_store)
        _LOGGER.debug(
            "%s Données apprises et état sauvegardés en stockage", self._log_prefix()
        )

    def _setup_listeners(self) -> None:
        """Configure les listeners : température intérieure, entité météo, prévisions horaires."""
        sensors = [s for s in [self._interior_temp_sensor_id] if s]

        if sensors:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, sensors, self._on_sensor_state_change
                )
            )

        if self._weather_entity_id:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, [self._weather_entity_id], self._on_weather_state_change
                )
            )

        # Prévisions météo mises à jour toutes les heures
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass, self._hourly_forecast_update, timedelta(hours=1)
            )
        )

    def _setup_time_triggers(self) -> None:
        """Configure les déclencheurs horaires (recoverycalc_hour, target_hour, recovery start/update)."""
        self._cancel_time_triggers()

        now = dt_util.now()

        # target_hour et recoverycalc_hour sont requis
        if not self.data.target_hour or not self.data.recoverycalc_hour:
            _LOGGER.error(
                "%s target_hour ou recoverycalc_hour non défini, triggers non configurés",
                self._log_prefix(),
            )
            return

        # Trigger pour recoverycalc_hour (arrêt chauffage le soir)
        recoverycalc_dt = now.replace(
            hour=self.data.recoverycalc_hour.hour,
            minute=self.data.recoverycalc_hour.minute,
            second=0,
            microsecond=0,
        )
        if recoverycalc_dt <= now:
            recoverycalc_dt += timedelta(days=1)

        self._timer_manager.schedule(
            TimerKey.RECOVERYCALC_HOUR,
            self._on_recoverycalc_hour,
            recoverycalc_dt,
        )

        # Trigger pour target_hour (fin de relance / réveil)
        target_dt = now.replace(
            hour=self.data.target_hour.hour,
            minute=self.data.target_hour.minute,
            second=0,
            microsecond=0,
        )
        if target_dt <= now:
            target_dt += timedelta(days=1)

        self._timer_manager.schedule(
            TimerKey.TARGET_HOUR,
            self._on_target_hour,
            target_dt,
        )

        # Trigger pour recovery_start_hour (démarrage relance)
        if self.data.recovery_start_hour:
            recovery_start = self.data.recovery_start_hour
            if recovery_start.tzinfo is None:
                recovery_start = dt_util.as_local(recovery_start)
            if recovery_start > now:
                self._timer_manager.schedule(
                    TimerKey.RECOVERY_START,
                    self._on_recovery_start_hour,
                    recovery_start,
                )
                _LOGGER.info(
                    "%s Trigger RECOVERY_START programmé pour %s",
                    self._log_prefix(),
                    recovery_start.time(),
                )
            else:
                _LOGGER.debug(
                    "%s recovery_start_hour %s est dans le passé, trigger non programmé",
                    self._log_prefix(),
                    recovery_start,
                )

        # Trigger pour recovery_update_hour (mise à jour calcul)
        if self.data.recovery_update_hour:
            recovery_update = self.data.recovery_update_hour
            if recovery_update.tzinfo is None:
                recovery_update = dt_util.as_local(recovery_update)
            if recovery_update > now:
                self._timer_manager.schedule(
                    TimerKey.RECOVERY_UPDATE,
                    self._on_recovery_update_hour,
                    recovery_update,
                )

    def _cancel_time_triggers(self) -> None:
        """Annule les déclencheurs horaires."""
        self._timer_manager.cancel(TimerKey.RECOVERYCALC_HOUR)
        self._timer_manager.cancel(TimerKey.TARGET_HOUR)
        self._timer_manager.cancel(TimerKey.RECOVERY_START)
        self._timer_manager.cancel(TimerKey.RECOVERY_UPDATE)

    async def async_unload(self) -> None:
        """Déchargement du coordinateur."""
        self._timer_manager.cancel_all()

        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

        # Attendre/annuler les sauvegardes en cours : elles ne doivent pas
        # accéder à self._store après le déchargement.
        if self._background_tasks:
            pending = list(self._background_tasks)
            _LOGGER.debug(
                "%s Attente de %d tâche(s) de fond avant déchargement",
                self._log_prefix(),
                len(pending),
            )
            done, still_pending = await asyncio.wait(pending, timeout=5)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
            self._background_tasks.clear()

    # ─────────────────────────────────────────────────────────────────────────
    # État initial et callbacks
    # ─────────────────────────────────────────────────────────────────────────

    async def _update_initial_states(self) -> None:
        """Récupère les états initiaux des capteurs (températures converties en °C)."""
        if self._interior_temp_sensor_id:
            state = self.hass.states.get(self._interior_temp_sensor_id)
            if state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    raw_temp = float(state.state)
                    source_unit = self._get_sensor_unit(self._interior_temp_sensor_id)
                    self.data.interior_temp = self._normalize_to_celsius(
                        raw_temp, source_unit
                    )
                except ValueError:
                    pass

        self._update_weather_data()

    @callback
    def _on_sensor_state_change(self, event) -> None:
        """Callback sur changement d'état du capteur de température intérieure."""
        new_state = event.data.get("new_state")
        if not new_state or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return

        entity_id = new_state.entity_id

        if entity_id == self._interior_temp_sensor_id:
            try:
                raw_temp = float(new_state.state)
                source_unit = self._get_sensor_unit(entity_id)
                normalized_temp = self._normalize_to_celsius(raw_temp, source_unit)

                # Rejette les sauts implausibles (glitch capteur/réseau) qui
                # corrompraient l'apprentissage RCth/RPth. L'intervalle entre deux
                # lectures étant variable, on borne le taux de variation (°C/h),
                # avec un plancher (MIN_TEMP_JUMP_FLOOR_C) pour que le bruit/arrondi
                # de lectures très rapprochées ne soit pas rejeté à tort.
                last_temp = self._last_interior_temp
                last_timestamp = self._last_interior_temp_timestamp
                reading_time = new_state.last_updated

                if last_temp is not None:
                    if last_timestamp is not None:
                        elapsed_hours = (
                            reading_time - last_timestamp
                        ).total_seconds() / 3600
                    else:
                        elapsed_hours = 0

                    if elapsed_hours > 0:
                        max_allowed = max(
                            MIN_TEMP_JUMP_FLOOR_C,
                            MAX_PLAUSIBLE_TEMP_RATE_C_PER_HOUR * elapsed_hours,
                        )
                    else:
                        # Timestamp manquant ou lectures simultanées: repli
                        # sur un seuil plat conservateur.
                        max_allowed = MIN_TEMP_JUMP_FALLBACK_C

                    delta = abs(normalized_temp - last_temp)
                    if delta > max_allowed:
                        _LOGGER.warning(
                            "%s Saut de température implausible ignoré: "
                            "%.1f°C → %.1f°C (delta=%.1f°C > max_allowed=%.1f°C "
                            "sur %.2fh), valeur précédente conservée",
                            self._log_prefix(),
                            last_temp,
                            normalized_temp,
                            delta,
                            max_allowed,
                            elapsed_hours,
                        )
                        return

                self._last_interior_temp = normalized_temp
                self._last_interior_temp_timestamp = reading_time

                self.data.interior_temp = normalized_temp
                self._check_temperature_thresholds()
            except ValueError:
                pass

        self.async_set_updated_data(self.data)

    @callback
    def _on_weather_state_change(self, event) -> None:
        """Met à jour données météo et moyenne de vent quand l'entité météo change."""
        new_state = event.data.get("new_state")
        if not new_state or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return

        self._update_weather_data()
        self._update_wind_speed_average()
        self.async_set_updated_data(self.data)

    @callback
    def _hourly_forecast_update(self, _now) -> None:
        """Mise à jour horaire des prévisions météo."""
        self.hass.async_create_task(self._update_weather_forecasts())

    # ─────────────────────────────────────────────────────────────────────────
    # Déclencheurs horaires (équivalent des automations YAML)
    # ─────────────────────────────────────────────────────────────────────────

    @callback
    def _on_recoverycalc_hour(self, _now) -> None:
        """Appelé à l'heure de coupure du chauffage (recoverycalc_hour)."""
        _LOGGER.info("%s Heure de coupure chauffage atteinte", self._log_prefix())

        if not self.data.smartheating_mode:
            self._reschedule_recoverycalc_hour()
            return

        self.hass.async_create_task(self._async_on_recoverycalc_hour())

    async def _async_on_recoverycalc_hour(self) -> None:
        """Transition HEATING_ON → DETECTING_LAG : snapshot des valeurs courantes et calcul initial."""
        # Première exécution : constantes thermiques par défaut
        if self.data.rcth_lw <= 0:
            self.data.rcth_lw = 50.0
            self.data.rcth_hw = 50.0
            self.data.rpth_lw = 50.0
            self.data.rpth_hw = 50.0
            _LOGGER.info("%s Initialisation des constantes à 50", self._log_prefix())

        # Snapshot avant refroidissement
        self.data.time_recovery_calc = dt_util.now()
        self.data.temp_recovery_calc = self.data.interior_temp or 17.0
        self.data.text_recovery_calc = self.data.exterior_temp or 0.0

        # Réinitialise le flag d'apprentissage au début de chaque cycle
        self.data.rcth_learning_disabled = False

        if not self.transition_to(SmartHRTState.DETECTING_LAG):
            self.force_state(SmartHRTState.DETECTING_LAG)
        _LOGGER.debug("%s Transition vers état DETECTING_LAG", self._log_prefix())

        prev_recovery_start = self.data.recovery_start_hour

        self.calculate_recovery_time()

        now = dt_util.now()
        if (
            self.data.recovery_start_hour
            and prev_recovery_start != self.data.recovery_start_hour
            and self.data.recovery_start_hour > now
        ):
            self._schedule_recovery_start(self.data.recovery_start_hour)

        # Toujours programmer la mise à jour de recovery_update_hour
        # pour maintenir la chaîne de mises à jour active
        update_time = self.calculate_recovery_update_time()
        if update_time:
            self.data.recovery_update_hour = update_time
            self._schedule_recovery_update(update_time)

        self._reschedule_recoverycalc_hour()

        await self._save_learned_data()

        self.async_set_updated_data(self.data)

    @callback
    def _on_recovery_start_hour(self, _now) -> None:
        """Appelé à l'heure calculée de démarrage de la relance.

        Si encore en DETECTING_LAG (baisse de 0,2°C jamais détectée : pièce très
        isolée ou temps doux), force la sortie de secours vers MONITORING.
        """
        _LOGGER.info("%s Heure de démarrage relance atteinte", self._log_prefix())

        if not self.data.smartheating_mode:
            return

        # Éviter de déclencher si on est déjà en RECOVERY ou HEATING_PROCESS
        if self.data.current_state in (
            SmartHRTState.RECOVERY,
            SmartHRTState.HEATING_PROCESS,
        ):
            _LOGGER.debug(
                "%s Relance ignorée, déjà en état %s",
                self._log_prefix(),
                self.data.current_state,
            )
            return

        if self.data.current_state == SmartHRTState.DETECTING_LAG:
            now = dt_util.now()
            lag_duration_hours = 0.0
            if self.data.time_recovery_calc is not None:
                lag_duration_hours = (
                    now.timestamp() - self.data.time_recovery_calc.timestamp()
                ) / 3600

            _LOGGER.warning(
                "%s ══════════════════════════════════════════════════",
                self._log_prefix(),
            )
            _LOGGER.warning(
                "%s SORTIE DE SECOURS DETECTING_LAG DÉCLENCHÉE",
                self._log_prefix(),
            )
            _LOGGER.warning(
                "%s Cause: Baisse de température (0.2°C) non détectée",
                self._log_prefix(),
            )
            _LOGGER.warning(
                "%s Durée en DETECTING_LAG: %.1fh (depuis %s)",
                self._log_prefix(),
                lag_duration_hours,
                (
                    self.data.time_recovery_calc.strftime("%H:%M")
                    if self.data.time_recovery_calc
                    else "?"
                ),
            )
            _LOGGER.warning(
                "%s Temp snapshot: %.1f°C → Temp actuelle: %.1f°C (delta: %.2f°C)",
                self._log_prefix(),
                self.data.temp_recovery_calc,
                self.data.interior_temp or 0,
                (self.data.interior_temp or 0) - self.data.temp_recovery_calc,
            )
            _LOGGER.warning(
                "%s Action: Forçage DETECTING_LAG → MONITORING, apprentissage RCth désactivé",
                self._log_prefix(),
            )
            _LOGGER.warning(
                "%s ══════════════════════════════════════════════════",
                self._log_prefix(),
            )

            # Désactiver l'apprentissage RCth pour ce cycle (pente thermique non fiable)
            self.data.rcth_learning_disabled = True
            self._on_temperature_decrease_detected()

            # Après le recalcul, vérifier si on doit démarrer immédiatement
            if (
                self.data.recovery_start_hour is not None
                and now >= self.data.recovery_start_hour
            ):
                _LOGGER.info(
                    "%s Relance IMMÉDIATE (now >= recovery_start_hour recalculé)",
                    self._log_prefix(),
                )
                self.on_recovery_start()
            else:
                _LOGGER.info(
                    "%s Relance DIFFÉRÉE → nouveau recovery_start_hour: %s",
                    self._log_prefix(),
                    (
                        self.data.recovery_start_hour.strftime("%H:%M")
                        if self.data.recovery_start_hour
                        else "non défini"
                    ),
                )
            return

        self.on_recovery_start()

    @callback
    def _on_target_hour(self, _now) -> None:
        """Appelé à l'heure cible (target_hour / réveil).

        Si la température n'est jamais descendue sous la cible (pas de relance
        nécessaire), transition directe MONITORING → HEATING_ON sans calcul de RPth.
        """
        _LOGGER.info("%s Heure cible atteinte", self._log_prefix())

        if self.data.smartheating_mode:
            if self.data.rp_calc_mode:
                # Cas normal: en RECOVERY ou HEATING_PROCESS → fin de relance
                self.on_recovery_end()
            elif self.data.current_state == SmartHRTState.MONITORING:
                _LOGGER.info(
                    "%s Pas de relance nécessaire (temp >= cible), "
                    "transition directe vers HEATING_ON",
                    self._log_prefix(),
                )
                # La transition avec actions annule les timers
                result = self.transition_with_actions(SmartHRTState.HEATING_ON)
                if result.success:
                    self._execute_actions(result.actions)
                else:
                    # Repli si la transition échoue
                    self._timer_manager.cancel(TimerKey.RECOVERY_START)
                    self._timer_manager.cancel(TimerKey.RECOVERY_UPDATE)
                    self.force_state(SmartHRTState.HEATING_ON)
                    self._create_tracked_task(
                        self._save_learned_data(),
                        name=f"SmartHRT {self.data.name} save",
                    )
                self.async_set_updated_data(self.data)

        self._reschedule_target_hour()

    @callback
    def _on_recovery_update_hour(self, _now) -> None:
        """Appelé pour mettre à jour le calcul de l'heure de relance."""
        if not self.data.smartheating_mode:
            return

        _LOGGER.debug("%s Mise à jour du calcul de relance", self._log_prefix())
        self.hass.async_create_task(self._async_on_recovery_update_hour())

    async def _async_on_recovery_update_hour(self) -> None:
        """Exécute les calculs de mise à jour.

        Snooze : si la durée estimée de relance est inférieure à
        MIN_DURATION_THRESHOLD_HOURS (15 min), aucune relance n'est programmée
        et le système reste en MONITORING.
        """
        prev_recovery_start = self.data.recovery_start_hour
        was_trigger_active = self._timer_manager.is_active(TimerKey.RECOVERY_START)

        if self.data.recovery_calc_mode:
            self.calculate_rcth_fast()
            self.calculate_recovery_time()

            now = dt_util.now()

            if self.data.recovery_duration_hours < MIN_DURATION_THRESHOLD_HOURS:
                # Durée insuffisante : snooze, on annule tout trigger existant
                if self._timer_manager.is_active(TimerKey.RECOVERY_START):
                    self._timer_manager.cancel(TimerKey.RECOVERY_START)
                    _LOGGER.info(
                        "%s [Snooze] Durée estimée %.1f min < seuil %d min "
                        "→ relance annulée, reste en MONITORING",
                        self._log_prefix(),
                        self.data.recovery_duration_hours * 60,
                        int(MIN_DURATION_THRESHOLD_HOURS * 60),
                    )
                else:
                    _LOGGER.debug(
                        "%s [Snooze] Durée estimée %.1f min < seuil %d min "
                        "→ pas de relance programmée",
                        self._log_prefix(),
                        self.data.recovery_duration_hours * 60,
                        int(MIN_DURATION_THRESHOLD_HOURS * 60),
                    )
            elif self.data.recovery_start_hour and self.data.recovery_start_hour > now:
                # Reprogrammer si: heure changée OU trigger annulé (sortie de snooze)
                trigger_needs_update = (
                    prev_recovery_start != self.data.recovery_start_hour
                    or not was_trigger_active
                )
                if trigger_needs_update:
                    self._schedule_recovery_start(self.data.recovery_start_hour)
                    if not was_trigger_active:
                        _LOGGER.info(
                            "%s Sortie de snooze → relance reprogrammée à %s",
                            self._log_prefix(),
                            self.data.recovery_start_hour.strftime("%H:%M:%S"),
                        )

        # Toujours reprogrammer le prochain trigger de mise à jour
        # pour maintenir la chaîne active même si recovery_calc_mode est off
        update_time = self.calculate_recovery_update_time()

        if update_time:
            self.data.recovery_update_hour = update_time
            self._schedule_recovery_update(update_time)
            _LOGGER.debug(
                "%s Prochaine mise à jour programmée: %s",
                self._log_prefix(),
                update_time,
            )

        self.async_set_updated_data(self.data)

    def _reschedule_recoverycalc_hour(self) -> None:
        """Reprogramme recoverycalc_hour : aujourd'hui si l'heure n'est pas passée, demain sinon.

        Évite de sauter un jour quand un cycle est forcé manuellement avant l'heure de coupure.
        """
        if not self.data.recoverycalc_hour:
            return
        now = dt_util.now()
        next_trigger = now.replace(
            hour=self.data.recoverycalc_hour.hour,
            minute=self.data.recoverycalc_hour.minute,
            second=0,
            microsecond=0,
        )
        if next_trigger <= now:
            next_trigger += timedelta(days=1)

        self._timer_manager.schedule(
            TimerKey.RECOVERYCALC_HOUR,
            self._on_recoverycalc_hour,
            next_trigger,
        )
        _LOGGER.debug(
            "%s Timer RECOVERYCALC_HOUR reprogrammé pour %s",
            self._log_prefix(),
            next_trigger,
        )

    def _reschedule_target_hour(self) -> None:
        """Reprogramme target_hour : aujourd'hui si l'heure n'est pas passée, demain sinon."""
        if not self.data.target_hour:
            return
        now = dt_util.now()
        next_trigger = now.replace(
            hour=self.data.target_hour.hour,
            minute=self.data.target_hour.minute,
            second=0,
            microsecond=0,
        )
        if next_trigger <= now:
            next_trigger += timedelta(days=1)

        self._timer_manager.schedule(
            TimerKey.TARGET_HOUR,
            self._on_target_hour,
            next_trigger,
        )
        _LOGGER.debug(
            "%s Timer TARGET_HOUR reprogrammé pour %s",
            self._log_prefix(),
            next_trigger,
        )

    def _schedule_recovery_start(self, trigger_time: datetime) -> None:
        """Programme le déclencheur de démarrage de relance (remplace le précédent)."""
        was_active = self._timer_manager.is_active(TimerKey.RECOVERY_START)

        # schedule() annule automatiquement l'ancien timer
        self._timer_manager.schedule(
            TimerKey.RECOVERY_START,
            self._on_recovery_start_hour,
            trigger_time,
        )

        if was_active:
            _LOGGER.debug(
                "%s Trigger reprogrammé: annulation du précédent, nouveau à %s",
                self._log_prefix(),
                trigger_time,
            )
        else:
            _LOGGER.debug(
                "%s Nouveau trigger recovery_start programmé: %s",
                self._log_prefix(),
                trigger_time,
            )

    @callback
    def _schedule_recovery_update(self, trigger_time: datetime) -> None:
        """Programme le déclencheur de mise à jour du calcul."""
        _LOGGER.debug(
            "%s Programmation prochaine mise à jour: %s",
            self._log_prefix(),
            trigger_time,
        )
        # schedule() annule automatiquement l'ancien timer
        self._timer_manager.schedule(
            TimerKey.RECOVERY_UPDATE,
            self._on_recovery_update_hour,
            trigger_time,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Données météo
    # ─────────────────────────────────────────────────────────────────────────

    def _update_weather_data(self) -> None:
        """Met à jour les données météo actuelles (entité configurée, températures en °C, vent en m/s)."""
        if not self._weather_entity_id:
            _LOGGER.debug(
                "%s Aucune entité météo configurée, mise à jour météo ignorée",
                self._log_prefix(),
            )
            return

        weather = self.hass.states.get(self._weather_entity_id)
        if weather is None:
            _LOGGER.warning(
                "%s Entité météo %s non trouvée",
                self._log_prefix(),
                self._weather_entity_id,
            )
            return

        if (temp := weather.attributes.get("temperature")) is not None:
            raw_temp = float(temp)
            source_unit = self._get_sensor_unit(self._weather_entity_id)
            self.data.exterior_temp = self._normalize_to_celsius(raw_temp, source_unit)

        if (wind := weather.attributes.get("wind_speed")) is not None:
            raw_wind = float(wind)
            wind_unit = self._get_wind_speed_unit(self._weather_entity_id)
            self.data.wind_speed = self._normalize_to_ms(raw_wind, wind_unit) or 0.0
            self.data.wind_speed_history.append(self.data.wind_speed)

        self._calculate_windchill()

    def _update_wind_speed_average(self) -> None:
        """Calcule la moyenne de vitesse du vent sur 4h"""
        if self.data.wind_speed_history:
            self.data.wind_speed_avg = sum(self.data.wind_speed_history) / len(
                self.data.wind_speed_history
            )

    async def _update_weather_forecasts(self) -> None:
        """Met à jour les prévisions météo (température en °C, vent en km/h)."""
        if not self._weather_entity_id:
            _LOGGER.debug(
                "%s Aucune entité météo configurée, mise à jour prévisions ignorée",
                self._log_prefix(),
            )
            return

        entity_id = self._weather_entity_id
        source_unit = self._get_sensor_unit(entity_id)
        wind_source_unit = self._get_wind_speed_unit(entity_id)

        try:
            if not self.hass.services.has_service("weather", "get_forecasts"):
                _LOGGER.debug(
                    "%s Service weather.get_forecasts pas encore disponible (démarrage en cours)",
                    self._log_prefix(),
                )
                return

            forecast_response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"type": "hourly"},
                target={"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )

            if forecast_response and entity_id in forecast_response:
                entity_forecast = forecast_response[entity_id]
                if isinstance(entity_forecast, dict):
                    forecast_list = entity_forecast.get("forecast", [])
                    if isinstance(forecast_list, list):
                        forecasts = forecast_list[:FORECAST_HOURS]

                        if forecasts:
                            temps: list[float] = []
                            winds: list[float] = []

                            for f in forecasts:
                                if isinstance(f, dict):
                                    temp_val = f.get("temperature")
                                    if isinstance(temp_val, (int, float)):
                                        temp_c = self._normalize_to_celsius(
                                            float(temp_val), source_unit
                                        )
                                        if temp_c is not None:
                                            temps.append(temp_c)

                                    wind_val = f.get("wind_speed")
                                    if isinstance(wind_val, (int, float)):
                                        wind_kmh = self._normalize_to_kmh(
                                            float(wind_val), wind_source_unit
                                        )
                                        if wind_kmh is not None:
                                            winds.append(wind_kmh)

                            if temps:
                                self.data.temperature_forecast_avg = sum(temps) / len(
                                    temps
                                )

                            if winds:
                                self.data.wind_speed_forecast_avg = sum(winds) / len(
                                    winds
                                )

                            _LOGGER.debug(
                                "%s Prévisions mises à jour: temp=%.1f°C, vent=%.1fkm/h",
                                self._log_prefix(),
                                self.data.temperature_forecast_avg,
                                self.data.wind_speed_forecast_avg,
                            )
        except ServiceNotFound:
            _LOGGER.debug(
                "%s Service weather.get_forecasts non disponible au démarrage",
                self._log_prefix(),
            )
        except Exception as ex:
            _LOGGER.warning(
                "%s Erreur lors de la récupération des prévisions météo: %s",
                self._log_prefix(),
                ex,
            )

    def _calculate_windchill(self) -> None:
        """Calcule la température ressentie (windchill) via le ThermalSolver."""
        if self.data.exterior_temp is None:
            return

        self.data.windchill = self._thermal_solver.calculate_windchill(
            self.data.exterior_temp,
            self.data.wind_speed,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Compensation météo : interpolation linéaire selon le vent
    # ─────────────────────────────────────────────────────────────────────────

    def _get_interpolated_rcth(self, wind_kmh: float) -> float:
        """Retourne RCth interpolé selon le vent."""
        coeffs = self._build_thermal_coefficients()
        return self._thermal_solver.get_interpolated_rcth(coeffs, wind_kmh)

    def _get_interpolated_rpth(self, wind_kmh: float) -> float:
        """Retourne RPth interpolé selon le vent."""
        coeffs = self._build_thermal_coefficients()
        return self._thermal_solver.get_interpolated_rpth(coeffs, wind_kmh)

    def _build_thermal_coefficients(self) -> ThermalCoefficients:
        """Construit un ThermalCoefficients depuis les données actuelles."""
        return ThermalCoefficients(
            rcth=self.data.rcth,
            rpth=self.data.rpth,
            rcth_lw=self.data.rcth_lw,
            rcth_hw=self.data.rcth_hw,
            rpth_lw=self.data.rpth_lw,
            rpth_hw=self.data.rpth_hw,
            rcth_calculated=self.data.rcth_calculated,
            rpth_calculated=self.data.rpth_calculated,
            rcth_fast=self.data.rcth_fast,
            relaxation_factor=self.data.relaxation_factor,
            last_rcth_error=self.data.last_rcth_error,
            last_rpth_error=self.data.last_rpth_error,
        )

    def _build_thermal_state(self) -> ThermalState:
        """Construit un ThermalState depuis les données actuelles."""
        return ThermalState(
            interior_temp=self.data.interior_temp,
            exterior_temp=self.data.exterior_temp,
            windchill=self.data.windchill,
            wind_speed_ms=self.data.wind_speed,
            wind_speed_avg_ms=self.data.wind_speed_avg,
            temperature_forecast_avg=self.data.temperature_forecast_avg,
            wind_speed_forecast_avg_kmh=self.data.wind_speed_forecast_avg,
            tsp=self.data.tsp,
            target_hour=self.data.target_hour or dt_time(6, 0),
            now=dt_util.now(),
            temp_recovery_calc=self.data.temp_recovery_calc,
            text_recovery_calc=self.data.text_recovery_calc,
            temp_recovery_start=self.data.temp_recovery_start,
            text_recovery_start=self.data.text_recovery_start,
            temp_recovery_end=self.data.temp_recovery_end,
            text_recovery_end=self.data.text_recovery_end,
            time_recovery_calc=self.data.time_recovery_calc,
            time_recovery_start=self.data.time_recovery_start,
            time_recovery_end=self.data.time_recovery_end,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Calculs thermiques d'anticipation
    # ─────────────────────────────────────────────────────────────────────────

    def calculate_recovery_time(self) -> None:
        """Calcule l'heure de démarrage de la relance via le ThermalSolver.

        Stocke aussi la durée estimée (utilisée pour le Snooze).
        """
        now = dt_util.now()
        state = self._build_thermal_state()
        coeffs = self._build_thermal_coefficients()

        result = self._thermal_solver.calculate_recovery_duration(state, coeffs, now)

        self.data.recovery_start_hour = result.recovery_start_hour
        self.data.recovery_duration_hours = result.duration_hours

        # Le scheduling du trigger est fait par l'appelant (async_track_point_in_time
        # doit être appelé depuis le thread principal).

        _LOGGER.debug(
            "%s Recovery time: %s (%.2fh avant target)",
            self._log_prefix(),
            self.data.recovery_start_hour,
            result.duration_hours,
        )

    def calculate_recovery_update_time(self) -> datetime | None:
        """Calcule l'heure de mise à jour de la relance via le ThermalSolver.

        Reprogramme dans max(temps_restant/3, 0) s, plafonné à 1200 s (20 min) ;
        à moins de 30 min de la relance, programme à 3600 s pour arrêter la chaîne.
        """
        if self.data.recovery_start_hour is None:
            return None

        now = dt_util.now()
        update_time = self._thermal_solver.calculate_recovery_update_time(
            self.data.recovery_start_hour,
            now,
        )

        if update_time:
            _LOGGER.debug(
                "%s Recovery update time calculated: %s",
                self._log_prefix(),
                update_time,
            )

        return update_time

    def calculate_rcth_fast(self) -> None:
        """Calcule l'évolution dynamique de RCth via le ThermalSolver."""
        if (
            self.data.interior_temp is None
            or self.data.exterior_temp is None
            or self.data.time_recovery_calc is None
        ):
            return

        dt_hours = (dt_util.now() - self.data.time_recovery_calc).total_seconds() / 3600

        result = self._thermal_solver.calculate_rcth_fast(
            interior_temp=self.data.interior_temp,
            exterior_temp=self.data.exterior_temp,
            temp_at_start=self.data.temp_recovery_calc,
            text_at_start=self.data.text_recovery_calc,
            time_since_start_hours=dt_hours,
        )

        if result is not None:
            self.data.rcth_fast = result

    def calculate_rcth_at_recovery_start(self) -> None:
        """Calcule RCth au démarrage de la relance via le ThermalSolver.

        Désactivé si rcth_learning_disabled est actif (sortie de secours
        DETECTING_LAG sans baisse de température détectée) pour protéger le modèle.
        """
        if self.data.rcth_learning_disabled:
            _LOGGER.info(
                "%s Calcul RCth annulé: apprentissage désactivé "
                "(sortie de secours DETECTING_LAG)",
                self._log_prefix(),
            )
            return

        if (
            self.data.time_recovery_start is None
            or self.data.time_recovery_calc is None
        ):
            return

        result = self._thermal_solver.calculate_rcth_at_recovery(
            temp_recovery_calc=self.data.temp_recovery_calc,
            temp_recovery_start=self.data.temp_recovery_start,
            text_recovery_calc=self.data.text_recovery_calc,
            text_recovery_start=self.data.text_recovery_start,
            time_recovery_calc=self.data.time_recovery_calc,
            time_recovery_start=self.data.time_recovery_start,
        )

        if result is not None:
            self.data.rcth_calculated = result

        if self.data.recovery_adaptive_mode:
            self._update_coefficients("rcth")

    def calculate_rpth_at_recovery_end(self) -> None:
        """Calcule RPth à la fin de la relance via le ThermalSolver.

        Annulé si la durée réelle de chauffe < MIN_LEARNING_DURATION_HOURS (15 min)
        (Snooze passif ou apports extérieurs) pour ne pas corrompre le modèle.
        Utilise wind_speed_avg (moyenne 4h) pour l'interpolation RCth.
        """
        if self.data.time_recovery_start is None or self.data.time_recovery_end is None:
            return

        actual_heating_duration_hours = (
            self.data.time_recovery_end.timestamp()
            - self.data.time_recovery_start.timestamp()
        ) / 3600

        if actual_heating_duration_hours < MIN_LEARNING_DURATION_HOURS:
            _LOGGER.info(
                "%s [Learning Guard] Durée réelle de chauffe %.1f min < seuil %d min "
                "→ calcul RPth annulé pour protéger le modèle thermique",
                self._log_prefix(),
                actual_heating_duration_hours * 60,
                int(MIN_LEARNING_DURATION_HOURS * 60),
            )
            return

        # wind_speed_avg (m/s) → km/h
        wind_kmh = self.data.wind_speed_avg * 3.6
        rcth_interpol = self._get_interpolated_rcth(wind_kmh)

        result = self._thermal_solver.calculate_rpth_at_recovery(
            temp_recovery_start=self.data.temp_recovery_start,
            temp_recovery_end=self.data.temp_recovery_end,
            text_recovery_start=self.data.text_recovery_start,
            text_recovery_end=self.data.text_recovery_end,
            time_recovery_start=self.data.time_recovery_start,
            time_recovery_end=self.data.time_recovery_end,
            rcth_interpolated=rcth_interpol,
        )

        if result is not None:
            self.data.rpth_calculated = result

        if self.data.recovery_adaptive_mode:
            self._update_coefficients("rpth")

    def _update_coefficients(self, coef_type: str) -> None:
        """Met à jour les coefficients avec relaxation via le ThermalSolver (vent moyen 4h)."""
        # wind_speed_avg (m/s) → km/h
        wind_kmh = self.data.wind_speed_avg * 3.6

        if coef_type == "rcth":
            result = self._thermal_solver.update_coefficients(
                coef_type="rcth",
                current_lw=self.data.rcth_lw,
                current_hw=self.data.rcth_hw,
                current_main=self.data.rcth,
                calculated_value=self.data.rcth_calculated,
                wind_kmh=wind_kmh,
                relaxation_factor=self.data.relaxation_factor,
            )
            self.data.rcth_lw = result.coef_lw
            self.data.rcth_hw = result.coef_hw
            self.data.rcth = result.coef_main
            self.data.last_rcth_error = result.error
            # La sauvegarde est effectuée par l'appelant
        else:
            result = self._thermal_solver.update_coefficients(
                coef_type="rpth",
                current_lw=self.data.rpth_lw,
                current_hw=self.data.rpth_hw,
                current_main=self.data.rpth,
                calculated_value=self.data.rpth_calculated,
                wind_kmh=wind_kmh,
                relaxation_factor=self.data.relaxation_factor,
            )
            self.data.rpth_lw = result.coef_lw
            self.data.rpth_hw = result.coef_hw
            self.data.rpth = result.coef_main
            self.data.last_rpth_error = result.error
            # La sauvegarde est effectuée par l'appelant

    # ─────────────────────────────────────────────────────────────────────────
    # Événements chauffage
    # ─────────────────────────────────────────────────────────────────────────

    def _check_temperature_thresholds(self) -> None:
        """Gère la détection du lag de température et la fin de relance."""
        if self.data.interior_temp is None:
            return

        # Une baisse de 0.2°C confirme l'arrêt réel du chauffage
        if self.data.temp_lag_detection_active:
            temp_threshold = self.data.temp_recovery_calc - TEMP_DECREASE_THRESHOLD

            if self.data.interior_temp <= temp_threshold:
                # Le refroidissement réel commence
                self._on_temperature_decrease_detected()
            elif self.data.interior_temp > self.data.temp_recovery_calc:
                # Température en hausse : le snapshot de référence est relevé
                self.data.temp_recovery_calc = self.data.interior_temp

        # Consigne atteinte pendant la relance
        if self.data.rp_calc_mode and self.data.interior_temp >= self.data.tsp:
            self.on_recovery_end()

    def _on_temperature_decrease_detected(self) -> None:
        """Transition DETECTING_LAG → MONITORING quand la température commence réellement à baisser."""
        if self.data.time_recovery_calc is None:
            return

        now = dt_util.now()

        # Plafonné à 3h (10799 s)
        self.data.stop_lag_duration = min(
            (now.timestamp() - self.data.time_recovery_calc.timestamp()), 10799
        )

        # Snapshots remis à jour avec les vraies valeurs de départ du refroidissement
        self.data.temp_recovery_calc = self.data.interior_temp or 17.0
        self.data.text_recovery_calc = self.data.exterior_temp or 0.0
        self.data.time_recovery_calc = now

        if not self.transition_to(SmartHRTState.MONITORING):
            self.force_state(SmartHRTState.MONITORING)
        _LOGGER.debug("%s Transition vers état MONITORING", self._log_prefix())

        self.calculate_recovery_time()

        update_time = self.calculate_recovery_update_time()
        if update_time:
            self.data.recovery_update_hour = update_time
            self._schedule_recovery_update(update_time)

        _LOGGER.info(
            "%s Baisse de température détectée après %.0fs de lag",
            self._log_prefix(),
            self.data.stop_lag_duration,
        )

        self._create_tracked_task(
            self._save_learned_data(), name=f"SmartHRT {self.data.name} save"
        )

        self.async_set_updated_data(self.data)

    # ─────────────────────────────────────────────────────────────────────────
    # Restauration de l'état avec auto-correction
    # ─────────────────────────────────────────────────────────────────────────

    def _is_night_period(
        self, current_time: dt_time, target: dt_time, recoverycalc: dt_time
    ) -> bool:
        """Indique si on est en période nocturne (entre recoverycalc et target, MONITORING attendu).

        current_time est l'heure murale locale : aucune arithmétique de date.
        """
        # Cas dégénéré target == recoverycalc (erreur de configuration) : la plage
        # serait vide, on le signale plutôt que de retourner False silencieusement.
        if target == recoverycalc:
            _LOGGER.warning(
                "%s target_hour == recoverycalc_hour (%s), configuration "
                "invalide - période nocturne indéterminée, on suppose False",
                self._log_prefix(),
                target,
            )
            return False

        if target < recoverycalc:
            # Cas normal: target=06:00, recoverycalc=23:00
            # Nuit = après 23:00 OU avant 06:00
            return current_time >= recoverycalc or current_time < target
        else:
            # Cas atypique: recoverycalc=13:30, target=17:30
            # "Nuit" = entre 13:30 et 17:30
            return recoverycalc <= current_time < target

    def _is_state_coherent(self, persisted_state: SmartHRTState, now: datetime) -> bool:
        """Vérifie si l'état persisté est cohérent avec l'heure actuelle.

        1. HEATING_ON est toujours valide (état par défaut sûr)
        2. MONITORING/DETECTING_LAG sont valides la nuit (après recoverycalc, avant target)
        3. RECOVERY/HEATING_PROCESS sont valides si recovery_start_hour <= now < target
        """
        if persisted_state == SmartHRTState.HEATING_ON:
            return True

        current_time = now.time()
        target = self.data.target_hour
        recoverycalc = self.data.recoverycalc_hour

        # Sans target ou recoverycalc, la cohérence est indéterminable
        if not target or not recoverycalc:
            return False

        is_night = self._is_night_period(current_time, target, recoverycalc)

        # Garde naïf/aware avant toute comparaison. self.data.recovery_start_hour
        # n'est pas modifié durablement (`now` peut légitimement être naïf selon
        # l'appelant). On ne localise qu'en cas de vrai désaccord entre les deux
        # opérandes : certains tests patchent dt_util sans configurer as_local,
        # qui renverrait alors un MagicMock au lieu d'un datetime.
        recovery_start_hour = self.data.recovery_start_hour
        if recovery_start_hour is not None:
            rsh_naive = recovery_start_hour.tzinfo is None
            now_naive = now.tzinfo is None
            if rsh_naive and not now_naive:
                recovery_start_hour = dt_util.as_local(recovery_start_hour)
            elif now_naive and not rsh_naive:
                now = dt_util.as_local(now)

        # MONITORING/DETECTING_LAG valides la nuit OU si recovery_start_hour est proche (< 6h)
        if persisted_state in (SmartHRTState.MONITORING, SmartHRTState.DETECTING_LAG):
            if is_night:
                return True
            if recovery_start_hour and recovery_start_hour > now:
                hours_until_recovery = (
                    recovery_start_hour - now
                ).total_seconds() / 3600
                if hours_until_recovery < 6:
                    return True
            return False

        if persisted_state in (SmartHRTState.RECOVERY, SmartHRTState.HEATING_PROCESS):
            if not recovery_start_hour:
                return False
            # recovery_start_hour doit être récent (< 24h)
            hours_since_recovery = (now - recovery_start_hour).total_seconds() / 3600
            if hours_since_recovery > 24:
                return False
            # Valide si : recovery_start_hour <= now ET current_time < target
            return now >= recovery_start_hour and current_time < target

        return False

    def _restore_triggers_for_state(self, state: SmartHRTState, now: datetime) -> None:
        """Reprogramme les triggers appropriés pour l'état restauré."""
        if state == SmartHRTState.MONITORING:
            self._reschedule_target_hour()
            if self.data.recovery_start_hour:
                # recovery_start_hour doit être d'aujourd'hui
                if self.data.recovery_start_hour.date() == now.date():
                    if self.data.recovery_start_hour > now:
                        self._schedule_recovery_start(self.data.recovery_start_hour)
                    else:
                        # Heure dépassée aujourd'hui : démarrage immédiat
                        _LOGGER.info(
                            "%s Heure de relance dépassée, démarrage immédiat",
                            self._log_prefix(),
                        )
                        self.on_recovery_start()
                else:
                    # Date périmée → recalculer recovery_start_hour
                    _LOGGER.info(
                        "%s recovery_start_hour périmé (%s), recalcul",
                        self._log_prefix(),
                        self.data.recovery_start_hour,
                    )
                    self.calculate_recovery_time()
                    if (
                        self.data.recovery_start_hour
                        and self.data.recovery_start_hour > now
                    ):
                        self._schedule_recovery_start(self.data.recovery_start_hour)

        elif state == SmartHRTState.DETECTING_LAG:
            # La surveillance de température reprend automatiquement ; seul TARGET_HOUR est à reprogrammer
            self._reschedule_target_hour()

        elif state in (SmartHRTState.RECOVERY, SmartHRTState.HEATING_PROCESS):
            if not self.data.target_hour:
                return
            target_dt = now.replace(
                hour=self.data.target_hour.hour,
                minute=self.data.target_hour.minute,
                second=0,
                microsecond=0,
            )
            if now >= target_dt:
                # Target dépassée : fin du cycle
                self.on_recovery_end()
            else:
                self._reschedule_target_hour()

        elif state == SmartHRTState.HEATING_ON:
            # Timers perdus au redémarrage
            self._reschedule_recoverycalc_hour()
            self._reschedule_target_hour()

    async def _restore_state_after_restart(self) -> None:
        """Restaure l'état après redémarrage.

        L'état persisté fait foi, avec une vérification de cohérence minimale ;
        en cas d'incohérence, l'état est déduit (MONITORING ou HEATING_ON).
        Transition depuis INITIALIZING vers l'état cible.
        """
        persisted_state = self.data.current_state
        now = dt_util.now()

        _LOGGER.info(
            "%s Restauration - État persisté: %s",
            self._log_prefix(),
            persisted_state.value,
        )

        if self._is_state_coherent(persisted_state, now):
            target_state = persisted_state
            _LOGGER.info(
                "%s État %s cohérent, transition INITIALIZING → %s",
                self._log_prefix(),
                persisted_state.value,
                target_state.value,
            )
        else:
            target_state = self._deduce_correct_state(now)
            _LOGGER.warning(
                "%s État incohérent %s pour l'heure actuelle, correction vers %s",
                self._log_prefix(),
                persisted_state.value,
                target_state.value,
            )
            self.data.current_state = target_state

        if self._state_machine.state == SmartHRTState.INITIALIZING:
            result = self._state_machine.transition_with_actions(target_state)
            if result.success:
                _LOGGER.info(
                    "%s Transition INITIALIZING → %s réussie",
                    self._log_prefix(),
                    target_state.value,
                )
                self._execute_actions(result.actions)
            else:
                _LOGGER.warning(
                    "%s Échec transition vers %s, forçage",
                    self._log_prefix(),
                    target_state.value,
                )
                self._state_machine._force_state_unsafe(target_state)
        else:
            # Cas rare : machine déjà sortie de INITIALIZING
            self.force_state(target_state)

        if target_state != persisted_state:
            await self._save_learned_data()

        self._restore_triggers_for_state(target_state, now)
        self.async_set_updated_data(self.data)

    def _deduce_correct_state(self, now: datetime) -> SmartHRTState:
        """Déduit l'état correct selon l'heure (utilisé quand l'état persisté est incohérent)."""
        current_time = now.time()
        target = self.data.target_hour
        recoverycalc = self.data.recoverycalc_hour

        # Garde naïf/aware : même logique que dans _is_state_coherent (conversion
        # uniquement en cas de désaccord réel).
        recovery_start_hour = self.data.recovery_start_hour
        if recovery_start_hour is not None:
            rsh_naive = recovery_start_hour.tzinfo is None
            now_naive = now.tzinfo is None
            if rsh_naive and not now_naive:
                recovery_start_hour = dt_util.as_local(recovery_start_hour)
            elif now_naive and not rsh_naive:
                now = dt_util.as_local(now)

        # recovery_start_hour dans le futur proche : MONITORING
        if recovery_start_hour and recovery_start_hour > now:
            hours_until = (recovery_start_hour - now).total_seconds() / 3600
            if hours_until < 6:
                _LOGGER.info(
                    "%s État déduit: MONITORING (recovery_start_hour dans %.1fh)",
                    self._log_prefix(),
                    hours_until,
                )
                return SmartHRTState.MONITORING

        # Période nocturne : MONITORING
        if target and recoverycalc:
            is_night = self._is_night_period(current_time, target, recoverycalc)
            if is_night:
                _LOGGER.info(
                    "%s État déduit: MONITORING (période nocturne)",
                    self._log_prefix(),
                )
                return SmartHRTState.MONITORING

        # Défaut : HEATING_ON (état sûr)
        _LOGGER.info(
            "%s État déduit: HEATING_ON (défaut)",
            self._log_prefix(),
        )
        return SmartHRTState.HEATING_ON

    def on_heating_stop(self) -> None:
        """Appelé quand le chauffage s'arrête (service manuel)"""
        self.data.time_recovery_calc = dt_util.now()
        self.data.temp_recovery_calc = self.data.interior_temp or 17.0
        self.data.text_recovery_calc = self.data.exterior_temp or 0.0
        self.calculate_recovery_time()
        if (
            self.data.recovery_start_hour
            and self.data.current_state == SmartHRTState.MONITORING
        ):
            try:
                self._schedule_recovery_start(self.data.recovery_start_hour)
            except Exception as e:
                _LOGGER.warning(
                    "%s Erreur reprogrammation trigger: %s", self._log_prefix(), e
                )
        self.async_set_updated_data(self.data)

    def on_recovery_start(self) -> None:
        """Transition MONITORING → RECOVERY → HEATING_PROCESS au début de la relance."""
        now = dt_util.now()
        updates = {
            "time_recovery_start": now,
            "temp_recovery_start": self.data.interior_temp or 17.0,
            "text_recovery_start": self.data.exterior_temp or 0.0,
        }
        actions = self._apply_state_transition_with_actions(
            SmartHRTState.RECOVERY,
            updates=updates,
            omit_actions={Action.SNAPSHOT_RECOVERY_START},
        )
        if actions is None:
            self.data.update(**updates)
            self.force_state(SmartHRTState.RECOVERY)
            actions = [
                Action.CANCEL_RECOVERY_TIMER,
                Action.CALCULATE_RCTH,
                Action.SAVE_DATA,
            ]
        _LOGGER.debug("%s Transition vers état RECOVERY", self._log_prefix())

        pre_actions = [action for action in actions if action != Action.SAVE_DATA]
        if pre_actions:
            self._execute_actions(pre_actions)

        # Notifie HA de l'état RECOVERY avant HEATING_PROCESS pour qu'il apparaisse
        # dans l'historique.
        self.async_set_updated_data(self.data)

        if not self.transition_to(SmartHRTState.HEATING_PROCESS):
            self.force_state(SmartHRTState.HEATING_PROCESS)
        _LOGGER.debug("%s Transition vers état HEATING_PROCESS", self._log_prefix())

        if Action.SAVE_DATA in actions:
            self._execute_actions([Action.SAVE_DATA])

        _LOGGER.info(
            "%s Début de relance - Tint=%.1f°C, RCth calculé=%.2f",
            self._log_prefix(),
            self.data.temp_recovery_start,
            self.data.rcth_calculated,
        )

        self.async_set_updated_data(self.data)

    def on_recovery_end(self) -> None:
        """Transition HEATING_PROCESS → HEATING_ON à la fin de la relance (consigne atteinte ou target_hour)."""
        if not self.data.rp_calc_mode:
            return

        pre_actions = []
        now = dt_util.now()
        updates = {
            "time_recovery_end": now,
            "temp_recovery_end": self.data.interior_temp or 17.0,
            "text_recovery_end": self.data.exterior_temp or 0.0,
        }
        actions = self._apply_state_transition_with_actions(
            SmartHRTState.HEATING_ON,
            updates=updates,
            omit_actions={Action.SNAPSHOT_RECOVERY_END},
        )
        if actions is None:
            self.data.update(**updates)
            self.force_state(SmartHRTState.HEATING_ON)
            actions = [
                Action.CALCULATE_RPTH,
                Action.SAVE_DATA,
            ]
        _LOGGER.debug(
            "%s Transition vers état HEATING_ON - Cycle terminé", self._log_prefix()
        )

        pre_actions = [action for action in actions if action != Action.SAVE_DATA]
        if pre_actions:
            self._execute_actions(pre_actions)

        if Action.SAVE_DATA in actions:
            self._execute_actions([Action.SAVE_DATA])

        _LOGGER.info(
            "%s Fin de relance - Tint=%.1f°C, RPth calculé=%.2f",
            self._log_prefix(),
            self.data.temp_recovery_end,
            self.data.rpth_calculated,
        )

        # Reprogramme les timers du prochain cycle (évite de les perdre si le cycle
        # a été forcé manuellement)
        self._reschedule_recoverycalc_hour()
        self._reschedule_target_hour()

        self.async_set_updated_data(self.data)

    def _on_recovery_end(self) -> None:
        """Alias interne de on_recovery_end."""
        self.on_recovery_end()

    # ─────────────────────────────────────────────────────────────────────────
    # Méthodes façade pour les services
    # ─────────────────────────────────────────────────────────────────────────

    async def async_manual_stop_heating(self) -> dict[str, Any]:
        """Arrêt manuel : retour à HEATING_ON, timers de relance annulés, timers quotidiens reprogrammés, sauvegarde."""
        self._timer_manager.cancel(TimerKey.RECOVERY_START)
        self._timer_manager.cancel(TimerKey.RECOVERY_UPDATE)

        if not self.transition_to(SmartHRTState.HEATING_ON):
            self.force_state(SmartHRTState.HEATING_ON)

        self._reschedule_recoverycalc_hour()
        self._reschedule_target_hour()

        await self._save_learned_data()
        self.async_set_updated_data(self.data)

        _LOGGER.info("%s Arrêt manuel du chauffage effectué", self._log_prefix())

        return {
            "success": True,
            "state": str(self.data.current_state),
            "message": "Chauffage arrêté et réinitialisé",
        }

    async def async_start_heating_cycle(self) -> dict[str, Any]:
        """Démarre un nouveau cycle (équivaut au passage de recoverycalc_hour)."""
        await self._async_on_recoverycalc_hour()

        _LOGGER.info(
            "%s Nouveau cycle de chauffage démarré manuellement", self._log_prefix()
        )

        return {
            "success": True,
            "state": str(self.data.current_state),
            "recovery_start_hour": (
                self.data.recovery_start_hour.isoformat()
                if self.data.recovery_start_hour
                else None
            ),
            "message": "Cycle de chauffage démarré",
        }

    async def async_manual_start_recovery(self) -> dict[str, Any]:
        """Démarrage manuel de la relance, avec sauvegarde."""
        self.on_recovery_start()
        await self._save_learned_data()

        _LOGGER.info("%s Relance démarrée manuellement", self._log_prefix())

        return {
            "success": True,
            "state": str(self.data.current_state),
            "time_recovery_start": (
                self.data.time_recovery_start.isoformat()
                if self.data.time_recovery_start
                else None
            ),
            "rcth_calculated": self.data.rcth_calculated,
            "message": "Relance démarrée",
        }

    async def async_manual_end_recovery(self) -> dict[str, Any]:
        """Fin manuelle de la relance, avec sauvegarde."""
        self.on_recovery_end()
        await self._save_learned_data()

        _LOGGER.info("%s Relance terminée manuellement", self._log_prefix())

        return {
            "success": True,
            "state": str(self.data.current_state),
            "time_recovery_end": (
                self.data.time_recovery_end.isoformat()
                if self.data.time_recovery_end
                else None
            ),
            "rpth_calculated": self.data.rpth_calculated,
            "message": "Relance terminée",
        }

    async def async_force_monitoring(self) -> dict[str, Any]:
        """Force la sortie de DETECTING_LAG vers MONITORING.

        Pour le cas où la baisse de 0.2°C n'est jamais détectée (pièces très
        isolées, temps doux) ; désactive l'apprentissage RCth pour ce cycle.
        """
        from .core import SmartHRTState

        if self.data.current_state != SmartHRTState.DETECTING_LAG:
            return {
                "success": False,
                "state": str(self.data.current_state),
                "error": f"État actuel {self.data.current_state} != DETECTING_LAG",
                "message": "Service disponible uniquement en état DETECTING_LAG",
            }

        _LOGGER.warning(
            "%s ══════════════════════════════════════════════════",
            self._log_prefix(),
        )
        _LOGGER.warning(
            "%s SORTIE MANUELLE DE DETECTING_LAG (service force_monitoring)",
            self._log_prefix(),
        )
        _LOGGER.warning(
            "%s ══════════════════════════════════════════════════",
            self._log_prefix(),
        )

        self.data.rcth_learning_disabled = True
        self._on_temperature_decrease_detected()

        await self._save_learned_data()

        return {
            "success": True,
            "state": str(self.data.current_state),
            "rcth_learning_disabled": self.data.rcth_learning_disabled,
            "recovery_start_hour": (
                self.data.recovery_start_hour.isoformat()
                if self.data.recovery_start_hour
                else None
            ),
            "message": "Transition forcée vers MONITORING, apprentissage RCth désactivé",
        }

    def get_state_dict(self) -> dict[str, Any]:
        """Retourne l'état complet du coordinateur (service get_state)."""
        return {
            "success": True,
            "state": str(self.data.current_state),
            "smartheating_mode": self.data.smartheating_mode,
            "recovery_calc_mode": self.data.recovery_calc_mode,
            "rp_calc_mode": self.data.rp_calc_mode,
            "temp_lag_detection_active": self.data.temp_lag_detection_active,
            "interior_temp": self.data.interior_temp,
            "exterior_temp": self.data.exterior_temp,
            "target_hour": (
                self.data.target_hour.isoformat() if self.data.target_hour else None
            ),
            "recoverycalc_hour": (
                self.data.recoverycalc_hour.isoformat()
                if self.data.recoverycalc_hour
                else None
            ),
            "recovery_start_hour": (
                self.data.recovery_start_hour.isoformat()
                if self.data.recovery_start_hour
                else None
            ),
            "time_to_recovery_hours": self.get_time_to_recovery_hours(),
            "rcth": self.data.rcth,
            "rpth": self.data.rpth,
        }

    async def async_trigger_calculation(self) -> dict[str, Any]:
        """Force un recalcul du temps de relance."""
        self.calculate_recovery_time()
        self.async_set_updated_data(self.data)

        return {
            "success": True,
            "recovery_start_hour": (
                self.data.recovery_start_hour.isoformat()
                if self.data.recovery_start_hour
                else None
            ),
            "time_to_recovery_hours": self.get_time_to_recovery_hours(),
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Méthode générique pour les setters
    # ─────────────────────────────────────────────────────────────────────────

    def _update_and_recalculate(
        self,
        attr_name: str,
        value: float | dt_time,
        recalculate: bool = True,
        reschedule: bool = True,
        persist: bool = False,
    ) -> None:
        """Met à jour un attribut de self.data puis recalcule, reprogramme, notifie et persiste.

        recalculate : recalcule recovery_time, sauf en HEATING_ON/HEATING_PROCESS
            pour ne pas perturber un cycle de chauffage en cours.
        reschedule : reprogramme le trigger de relance si en MONITORING (erreurs
            interceptées pour ne pas faire échouer le setter).
        persist : sauvegarde les données après modification.
        """
        setattr(self.data, attr_name, value)

        # Autorisé dans : INITIALIZING, DETECTING_LAG, MONITORING
        if recalculate and self.data.current_state not in (
            SmartHRTState.HEATING_ON,
            SmartHRTState.HEATING_PROCESS,
        ):
            self.calculate_recovery_time()
        elif recalculate:
            _LOGGER.debug(
                "%s Coefficient %s mis à jour mais recalcul ignoré (état: %s)",
                self._log_prefix(),
                attr_name,
                self.data.current_state.value,
            )

        if (
            reschedule
            and self.data.recovery_start_hour
            and self.data.current_state == SmartHRTState.MONITORING
        ):
            try:
                self._schedule_recovery_start(self.data.recovery_start_hour)
            except Exception as e:
                _LOGGER.warning(
                    "%s Erreur reprogrammation trigger: %s",
                    self._log_prefix(),
                    e,
                )

        self.async_set_updated_data(self.data)

        if persist:
            self._create_tracked_task(
                self._save_learned_data(),
                name=f"SmartHRT {self.data.name} save",
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Setters publics
    # ─────────────────────────────────────────────────────────────────────────

    def set_tsp(self, value: float) -> None:
        """Définit la température de consigne (TSP)."""
        self._update_and_recalculate("tsp", value, persist=True)

    def set_target_hour(self, value: dt_time) -> None:
        """Définit l'heure cible (réveil)."""
        old_recovery_start = self.data.recovery_start_hour
        self._update_and_recalculate(
            "target_hour",
            value,
            reschedule=False,  # Géré par _setup_time_triggers
            persist=True,
        )
        new_recovery_start = self.data.recovery_start_hour
        _LOGGER.info(
            "%s target_hour=%s → recovery_start_hour: %s → %s",
            self._log_prefix(),
            value,
            old_recovery_start.time() if old_recovery_start else None,
            new_recovery_start.time() if new_recovery_start else None,
        )
        self._setup_time_triggers()

    def set_recoverycalc_hour(self, value: dt_time) -> None:
        """Définit l'heure de coupure chauffage."""
        self._update_and_recalculate(
            "recoverycalc_hour",
            value,
            recalculate=False,
            reschedule=False,
            persist=True,
        )
        self._setup_time_triggers()

    def set_smartheating_mode(self, value: bool) -> None:
        """Active/désactive le mode chauffage intelligent."""
        self.data.smartheating_mode = value
        self.async_set_updated_data(self.data)
        self._create_tracked_task(
            self._save_learned_data(), name=f"SmartHRT {self.data.name} save"
        )

    def set_recovery_adaptive_mode(self, value: bool) -> None:
        """Active/désactive le mode adaptatif."""
        self.data.recovery_adaptive_mode = value
        self.async_set_updated_data(self.data)
        self._create_tracked_task(
            self._save_learned_data(), name=f"SmartHRT {self.data.name} save"
        )

    def set_adaptive_mode(self, value: bool) -> None:
        """Alias pour set_recovery_adaptive_mode."""
        self.set_recovery_adaptive_mode(value)

    def set_rcth(self, value: float) -> None:
        """Définit le coefficient thermique RCth."""
        self._update_and_recalculate("rcth", value)

    def set_rpth(self, value: float) -> None:
        """Définit le coefficient thermique RPth."""
        self._update_and_recalculate("rpth", value)

    def set_relaxation_factor(self, value: float) -> None:
        """Définit le facteur de relaxation."""
        self._update_and_recalculate(
            "relaxation_factor", value, recalculate=False, reschedule=False, persist=True
        )

    def set_rcth_lw(self, value: float) -> None:
        """Définit RCth pour vent faible."""
        self._update_and_recalculate("rcth_lw", value)

    def set_rcth_hw(self, value: float) -> None:
        """Définit RCth pour vent fort."""
        self._update_and_recalculate("rcth_hw", value)

    def set_rpth_lw(self, value: float) -> None:
        """Définit RPth pour vent faible."""
        self._update_and_recalculate("rpth_lw", value)

    def set_rpth_hw(self, value: float) -> None:
        """Définit RPth pour vent fort."""
        self._update_and_recalculate("rpth_hw", value)

    # ─────────────────────────────────────────────────────────────────────────
    # Méthodes publiques pour les services
    # ─────────────────────────────────────────────────────────────────────────

    async def reset_learning(self) -> None:
        """Réinitialise les coefficients thermiques appris (RCth, RPth et variantes vent) et leurs erreurs."""
        _LOGGER.info(
            "%s Resetting learned coefficients to defaults", self._log_prefix()
        )
        self.data.rcth = DEFAULT_RCTH
        self.data.rpth = DEFAULT_RPTH
        self.data.rcth_lw = DEFAULT_RCTH
        self.data.rcth_hw = DEFAULT_RCTH
        self.data.rpth_lw = DEFAULT_RPTH
        self.data.rpth_hw = DEFAULT_RPTH
        self.data.rcth_calculated = 0.0
        self.data.rpth_calculated = 0.0
        self.data.rcth_fast = 0.0
        self.data.last_rcth_error = 0.0
        self.data.last_rpth_error = 0.0

        await self._save_learned_data()

        self.calculate_recovery_time()
        self.async_set_updated_data(self.data)

    def get_time_to_recovery_hours(self) -> float | None:
        """Heures restantes avant la relance, ou None si recovery_start_hour n'est pas défini."""
        if self.data.recovery_start_hour is None:
            return None

        now = dt_util.now()
        recovery_time = self.data.recovery_start_hour

        if recovery_time.tzinfo is None:
            recovery_time = dt_util.as_local(recovery_time)

        delta = recovery_time - now
        hours = delta.total_seconds() / 3600

        # 0 si l'heure est passée
        return max(0, round(hours, 2))
