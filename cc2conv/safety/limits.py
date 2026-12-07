"""CC2 + CANVAS hardware and volumetric limits."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CC2Limits:
    nozzle_diameter: float = 0.4
    bed_width: float = 256.0
    bed_depth: float = 256.0
    bed_height: float = 256.0
    canvas_slots: int = 4
    min_layer_height: float = 0.08
    max_layer_height: float = 0.28
    min_first_layer_height: float = 0.12
    max_first_layer_height: float = 0.32
    min_line_width: float = 0.30
    max_line_width: float = 0.80
    max_bed_temp: float = 110.0
    max_nozzle_temp: float = 300.0
    min_nozzle_temp: float = 170.0
    max_speed_xy: float = 500.0
    max_accel_xy: float = 20000.0


CC2_LIMITS = CC2Limits()
