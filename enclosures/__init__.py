"""Enclosure profile library for PedalPlacer."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Tuple, Optional


_PROFILES_DIR = os.path.join(os.path.dirname(__file__), 'profiles')


@dataclass
class EnclosureProfile:
    """Geometric data for a pedal enclosure."""
    name: str
    pcb_width_mm: float
    pcb_height_mm: float
    standoffs: List[Tuple[float, float]]           # (x, y) in mm from PCB center
    standoff_keepout_radius_mm: float = 3.5
    notes: str = ''

    @property
    def pcb_width_nm(self) -> int:
        return int(self.pcb_width_mm * 1_000_000)

    @property
    def pcb_height_nm(self) -> int:
        return int(self.pcb_height_mm * 1_000_000)

    @property
    def standoff_keepout_radius_nm(self) -> int:
        return int(self.standoff_keepout_radius_mm * 1_000_000)


def load_profile(name: str) -> Optional[EnclosureProfile]:
    """Load an enclosure profile by name (e.g. '125B'). Returns None if not found."""
    path = os.path.join(_PROFILES_DIR, f'{name}.json')
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            data = json.load(f)
        return EnclosureProfile(
            name=data['name'],
            pcb_width_mm=data['pcb_width_mm'],
            pcb_height_mm=data['pcb_height_mm'],
            standoffs=[(s[0], s[1]) for s in data.get('standoffs', [])],
            standoff_keepout_radius_mm=data.get('standoff_keepout_radius_mm', 3.5),
            notes=data.get('notes', ''),
        )
    except Exception:
        return None


def available_profiles() -> List[str]:
    """Return sorted list of available profile names."""
    names = []
    if os.path.isdir(_PROFILES_DIR):
        for fn in os.listdir(_PROFILES_DIR):
            if fn.endswith('.json'):
                names.append(fn[:-5])
    return sorted(names)