__version__ = "0.2.0"

try:
    from .pedal_action import PedalForgeAction, PedalForgeRouteAction
    PedalForgeAction().register()
    PedalForgeRouteAction().register()
except ImportError:
    # Running outside KiCad (e.g., unit tests) — pcbnew not available
    pass
