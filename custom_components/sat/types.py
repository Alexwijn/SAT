from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Optional


@dataclass(frozen=True, slots=True)
class SustainedRuntime:
    """Normalized state for sustained-condition timers."""
    started_at: float
    initialized: bool
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class Percentiles:
    """Summary percentiles for a sampled metric."""
    p50: Optional[float] = None
    p90: Optional[float] = None


class BoilerStatus(Enum):
    """Device operating status, grouped by idle, preheat, modulation, and cooling phases."""

    # Idle/unknown
    OFF = "off"
    IDLE = "idle"
    INSUFFICIENT_DATA = "insufficient_data"

    # Preheat / ignition
    PREHEATING = "preheating"
    AT_SETPOINT_BAND = "at_setpoint_band"
    STALLED_IGNITION = "stalled_ignition"

    # Modulation / active heating
    MODULATING_UP = "modulating_up"
    MODULATING_DOWN = "modulating_down"
    IGNITION_SURGE = "ignition_surge"
    CENTRAL_HEATING = "central_heating"
    HEATING_HOT_WATER = "heating_hot_water"

    # Cooling / safety / cycling
    COOLING = "cooling"
    ANTI_CYCLING = "anti_cycling"
    PUMP_STARTING = "pump_starting"
    WAITING_FOR_FLAME = "waiting_for_flame"
    OVERSHOOT_COOLING = "overshoot_cooling"
    POST_CYCLE_SETTLING = "post_cycle_settling"


class RoomBalanceStatus(str, Enum):
    """How well a room is supplied with heat compared to the rest of the house."""
    BALANCED = "balanced"
    ROOM_FAULT = "room_fault"
    OVERSUPPLIED = "oversupplied"
    UNDERSUPPLIED = "undersupplied"
    SENSOR_MISMATCH = "sensor_mismatch"
    INSUFFICIENT_DATA = "insufficient_data"


class CycleKind(str, Enum):
    """Cycle category for tracking heating vs hot water activity."""
    MIXED = "mixed"
    UNKNOWN = "unknown"
    CENTRAL_HEATING = "central_heating"
    DOMESTIC_HOT_WATER = "domestic_hot_water"


class CycleClassification(str, Enum):
    """Cycle quality classification, including duration and overshoot/underheat behavior."""
    # Good/unknown
    GOOD = "good"
    UNCERTAIN = "uncertain"
    INSUFFICIENT_DATA = "insufficient_data"

    # Overshoot/underheat outcomes
    OVERSHOOT = "overshoot"
    UNDERHEAT = "underheat"

    # PWM short cycling
    SHORT_CYCLING = "short_cycling"


class HeaterState(str, Enum):
    """Binary device on/off state."""
    ON = "on"
    OFF = "off"


class PWMStatus(str, Enum):
    """Pulse-width modulation controller state."""
    ON = "on"
    OFF = "off"
    IDLE = "idle"


class ControlSignal(StrEnum):
    """Signal that heating control cannot do without."""
    INSIDE_TEMPERATURE = "inside_temperature"
    OUTSIDE_TEMPERATURE = "outside_temperature"
    ROOM_TEMPERATURES = "room_temperatures"
    BOILER = "boiler"


class InsideSource(StrEnum):
    """Where the inside temperature comes from."""
    SENSOR = "sensor"
    THERMOSTAT = "thermostat"
    RADIATORS = "radiators"


class HeatingBlock(StrEnum):
    """Why heating is blocked."""
    HVAC_OFF = "hvac_off"
    INPUTS_MISSING = "inputs_missing"
    WINDOW = "window"
    HOT_WATER = "hot_water"
    VALVES_CLOSED = "valves_closed"


class ValveControlMode(StrEnum):
    """How far the recognised radiator valves are commanded."""
    OFF = "off"
    OPENING = "opening"
    STEERING = "steering"
    TEMPERATURE = "temperature"


class HeatingFailure(StrEnum):
    """How the heating of a room fails."""
    NOT_WARMING = "room_not_warming"
    UNWANTED_HEAT = "room_unwanted_heat"


class FailSafePhase(StrEnum):
    """What SAT does with the boiler while a signal is missing."""
    CONTROLLING = "controlling"
    HOLDING = "holding"
    RELEASED = "released"


class CycleControlMode(str, Enum):
    """Control mode used during a cycle."""
    PWM = "pwm"
    CONTINUOUS = "continuous"


class HeatingCurveRecommendation(str, Enum):
    """Suggested heating curve adjustment."""
    INCREASE = "increase"
    DECREASE = "decrease"
    HOLD = "hold"
    INSUFFICIENT_SAMPLES = "insufficient_samples"


class HeatingCurveConfidence(str, Enum):
    """Trust level of a heating curve recommendation."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class NightWind(StrEnum):
    """Wind band of a night class."""
    CALM = "calm"
    BREEZY = "breezy"
    STORM = "storm"


class RelativeModulationState(str, Enum):
    """Relative modulation mode/state used for control decisions."""
    OFF = "off"
    COLD = "cold"
    PWM_OFF = "pwm_off"
    HOT_WATER = "hot_water"


class HeatSource(StrEnum):
    """What produces the heat."""
    BOILER = "boiler"
    HEAT_PUMP = "heat_pump"

    @property
    def minimum_on_time_seconds(self) -> int:
        """Return the shortest run a duty cycle may ask for."""
        return 600 if self == HeatSource.HEAT_PUMP else 180

    @property
    def maximum_cycles_per_hour(self) -> int:
        """Return the most cycles an hour that leave room for the minimum on and off time."""
        return 3600 // (2 * self.minimum_on_time_seconds)

    @property
    def highest_cycles_per_hour_choice(self) -> int:
        """Return the highest cycles per hour setting that is offered."""
        return min(4, self.maximum_cycles_per_hour)


class HeatingSystem(StrEnum):
    UNKNOWN = "unknown"
    RADIATORS = "radiators"
    UNDERFLOOR = "underfloor"

    @property
    def base_offset(self) -> float:
        return 20 if self == HeatingSystem.UNDERFLOOR else 27.2

    @property
    def maximum_setpoint(self) -> float:
        """Return the highest flow temperature that can be configured."""
        return 55 if self == HeatingSystem.UNDERFLOOR else 100

    @property
    def cycles_per_hour_choices(self) -> int:
        """Return how many cycles per hour settings are offered."""
        return 3 if self == HeatingSystem.UNDERFLOOR else 2


class HeatingMode(StrEnum):
    ECO = "eco"
    COMFORT = "comfort"
