__version__ = "0.1.0"

try:
    from .pedal_action import PedalPlacerAction
    PedalPlacerAction().register()
except ImportError:
    # Running outside KiCad (e.g., unit tests) — pcbnew not available
    pass
