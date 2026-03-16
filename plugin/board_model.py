"""Extract KiCad board data into pure Python structures for the optimizer."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import List, Dict, Tuple, Set, Optional


# ---------------------------------------------------------------------------
# Panel anchor detection
# ---------------------------------------------------------------------------
# Maps reference prefix → anchor type. Matched against the start of the
# uppercase reference designator (e.g. "POT1" → "pot", "J3" → "jack").
_PANEL_ANCHOR_PREFIXES: Dict[str, str] = {
    'POT': 'pot',
    'RV':  'pot',
    'VR':  'pot',
    'J':   'jack',
    'JACK': 'jack',
    'SW':  'switch',
    'FS':  'switch',
    'LED': 'led',
    'D_LED': 'led',
}


def _ref_anchor_type(ref: str) -> Optional[str]:
    """Return panel anchor type for a reference designator, or None."""
    r = ref.upper()
    # Longest prefix match wins (so 'JACK' beats 'J')
    best = None
    best_len = 0
    for prefix, atype in _PANEL_ANCHOR_PREFIXES.items():
        if r.startswith(prefix) and len(prefix) > best_len:
            best = atype
            best_len = len(prefix)
    return best


# ---------------------------------------------------------------------------
# Signal flow stage parsing
# ---------------------------------------------------------------------------
# Net naming convention:
#   IN or IN_*         → stage 0  (input)
#   S1_* or ST1_*      → stage 1
#   S2_* or ST2_*      → stage 2  ... etc.
#   OUT or OUT_*       → output stage (mapped to max_stage after full scan)
#
# All matches are case-insensitive. A leading '/' (KiCad hierarchical
# separator) is stripped before matching.

_STAGE_INPUT_RE  = re.compile(r'^in(_|$)',       re.IGNORECASE)
_STAGE_OUTPUT_RE = re.compile(r'^out(_|$)',      re.IGNORECASE)
_STAGE_NUM_RE    = re.compile(r'^st?(\d+)_',     re.IGNORECASE)

_STAGE_OUTPUT_SENTINEL = 9999  # replaced with max_stage + 1 after full scan


def _parse_stage_net(net_name: str) -> Optional[int]:
    """Return the stage index encoded in a net name, or None."""
    n = net_name.lstrip('/')
    if _STAGE_INPUT_RE.match(n):
        return 0
    m = _STAGE_NUM_RE.match(n)
    if m:
        return int(m.group(1))
    if _STAGE_OUTPUT_RE.match(n):
        return _STAGE_OUTPUT_SENTINEL
    return None


# ---------------------------------------------------------------------------
# Power net detection — net name patterns that are unambiguously power/ground.
# Strips a leading '/' (KiCad hierarchical prefix) before matching.
# Used to exclude power nets from HPWL: their contribution is a large constant
# that can't be optimised and dominates the incremental HPWL computation.
_POWER_NAME_PREFIXES = (
    'GND', 'AGND', 'DGND', 'PGND', 'SGND',  # ground variants
    'VSS',                                     # ground (CMOS)
    'VCC', 'VDD', 'VEE',                       # supply rails
    'VBAT', 'VBUS',                            # battery / USB bus
)
_POWER_VOLTAGE_RE = re.compile(r'^[+\-]\d[\d.]*V', re.IGNORECASE)


def _is_power_net_name(name: str) -> bool:
    """Return True if the net name looks like a power or ground net."""
    n = name.lstrip('/').upper()
    if any(n.startswith(p) for p in _POWER_NAME_PREFIXES):
        return True
    # +3V3, +5V, +3.3V, -12V, etc.
    return bool(_POWER_VOLTAGE_RE.match(n))


# All positions/dimensions in nanometers (KiCad native units: 1 mm = 1_000_000 nm)

@dataclass
class Pad:
    """A single pad on a footprint."""
    net_code: int               # 0 = unconnected
    net_name: str
    offset_x: int              # pad offset from footprint center at 0° rotation (nm)
    offset_y: int

    def abs_position(self, fp_x: int, fp_y: int, angle_deg: float) -> Tuple[int, int]:
        """Compute absolute pad position given footprint center and rotation.

        KiCad uses clockwise rotation (Y-axis points down), so we negate
        the angle to convert to standard math (CCW) trigonometry.
        """
        rad = math.radians(-angle_deg)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        rx = int(self.offset_x * cos_a - self.offset_y * sin_a)
        ry = int(self.offset_x * sin_a + self.offset_y * cos_a)
        return (fp_x + rx, fp_y + ry)


@dataclass
class Footprint:
    """A component on the board."""
    reference: str             # "U1", "R3"
    index: int                 # position in the footprints list
    x: int                     # center x (nm)
    y: int                     # center y (nm)
    angle_deg: float           # rotation in degrees (any angle)
    width: int                 # bounding box width at 0° rotation (nm)
    height: int                # bounding box height at 0° rotation (nm)
    locked: bool
    pads: List[Pad] = field(default_factory=list)
    net_codes: Set[int] = field(default_factory=set)
    cx_offset: int = 0         # bbox center x offset from fp origin at 0° (nm)
    cy_offset: int = 0         # bbox center y offset from fp origin at 0° (nm)
    # Cached trig values for abs_position (updated via set_angle)
    _cos_a: float = field(init=False, repr=False, default=1.0)
    _sin_a: float = field(init=False, repr=False, default=0.0)

    def __post_init__(self):
        self._update_trig()

    def _update_trig(self):
        rad = math.radians(-self.angle_deg)
        self._cos_a = math.cos(rad)
        self._sin_a = math.sin(rad)

    def set_angle(self, angle_deg: float):
        """Set rotation angle and update cached trig values."""
        self.angle_deg = angle_deg
        self._update_trig()

    @property
    def bbox(self) -> Tuple[int, int, int, int]:
        """Return (xmin, ymin, xmax, ymax) accounting for rotation.

        The bbox center may not coincide with the footprint origin (e.g. for
        asymmetric connectors whose courtyard extends further on one side).
        cx_offset / cy_offset are the bbox-center offsets at 0° rotation;
        abs_position() rotates them into world space.
        """
        cx = self.x + int(self.cx_offset * self._cos_a - self.cy_offset * self._sin_a)
        cy = self.y + int(self.cx_offset * self._sin_a + self.cy_offset * self._cos_a)
        if int(self.angle_deg) % 180 == 90:
            hw, hh = self.height // 2, self.width // 2
        else:
            hw, hh = self.width // 2, self.height // 2
        return (cx - hw, cy - hh, cx + hw, cy + hh)


@dataclass
class Net:
    """A net with references to its pads."""
    net_code: int
    net_name: str
    pad_refs: List[Tuple[int, int]] = field(default_factory=list)  # (fp_index, pad_index)
    is_excluded: bool = False  # True → excluded from HPWL (large constant, can't be optimised)


@dataclass
class KeepOut:
    """A rectangular keep-out zone."""
    xmin: int
    ymin: int
    xmax: int
    ymax: int


@dataclass
class ComponentGroup:
    """A group of footprints that must move as a rigid body."""
    member_indices: List[int]   # footprint indices in this group
    locked: bool = False


@dataclass
class PanelAnchor:
    """A locked, panel-mounted component (pot, jack, switch, LED).

    Its XY position is fixed by the enclosure drill pattern.  Unlocked
    components that share a net with an anchor are pulled toward it by
    the anchor-pull cost term.
    """
    ref: str
    anchor_type: str          # 'pot', 'jack', 'switch', 'led'
    fp_index: int             # index into BoardModel.footprints
    x: int                    # board-space position (nm)
    y: int
    net_codes: Set[int] = field(default_factory=set)


@dataclass
class PedalConfig:
    """Pedal-specific optimizer settings (weights + flow axis).

    Kept separate from SAConfig so it can be added/removed without
    touching the core annealing logic.
    """
    anchor_pull_weight: float = 10.0   # per nm of distance to nearest anchor
    stage_pull_weight: float  = 5.0    # per nm deviation from target flow pos
    flow_axis: str = 'y'               # 'y' (top→bottom) or 'x' (left→right)
    flow_direction: int = 1            # +1 = increasing coord, -1 = decreasing


@dataclass
class BoardModel:
    """Complete board state for the optimizer — pure Python, no pcbnew."""
    footprints: List[Footprint]
    nets: Dict[int, Net]
    outline_xmin: int
    outline_ymin: int
    outline_xmax: int
    outline_ymax: int
    keepouts: List[KeepOut] = field(default_factory=list)
    moveable_indices: List[int] = field(default_factory=list)
    outline_polygon: Optional[List[Tuple[int, int]]] = None  # board outline vertices (nm)
    component_groups: List[ComponentGroup] = field(default_factory=list)
    # Map from fp_index → group index (None if not grouped)
    fp_to_group: Dict[int, int] = field(default_factory=dict)
    # Pedal-specific fields (empty/zero when not in pedal mode)
    panel_anchors: List[PanelAnchor] = field(default_factory=list)
    fp_stage: Dict[int, int] = field(default_factory=dict)  # fp_index → stage index
    max_stage: int = 0  # highest stage index (output stage)


def extract_board_model(board, selected_only: bool = False) -> BoardModel:
    """
    Extract board data from a pcbnew.BOARD into a BoardModel.

    This is the ONLY function in the optimizer that reads pcbnew APIs.
    It runs once at the start of optimization.

    If selected_only is True, only footprints currently selected in the
    KiCad editor will be moveable; all others are treated as locked.
    """
    footprints = []
    nets: Dict[int, Net] = {}

    # Margin around pad extents for the placement bounding box (0.25 mm).
    # With pad physical sizes included in the extent calculation,
    # 0.25 mm closely matches IPC courtyard envelopes.
    PAD_MARGIN = 250_000

    for i, fp in enumerate(board.GetFootprints()):
        pos = fp.GetPosition()
        angle = fp.GetOrientationDegrees() % 360.0

        pads_list = []
        fp_net_codes: Set[int] = set()

        # Track extents at 0° rotation to compute a tight bounding box.
        # Initialise to None; set from first pad or courtyard data.
        ext_xmin = ext_xmax = ext_ymin = ext_ymax = None

        # KiCad uses CW rotation (Y-down), so un-rotate with +angle
        # (not -angle) to recover canonical 0° pad offsets.
        rad = math.radians(angle)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)

        for j, pad in enumerate(fp.Pads()):
            pad_pos = pad.GetPosition()
            nc = pad.GetNetCode()

            # Un-rotate pad offset to get canonical offset at 0°
            dx = pad_pos.x - pos.x
            dy = pad_pos.y - pos.y
            offset_x = int(dx * cos_a - dy * sin_a)
            offset_y = int(dx * sin_a + dy * cos_a)

            # Pad physical size — use max dimension as conservative extent
            # (handles pads with custom rotation relative to footprint)
            pad_size = pad.GetSize()
            pad_half = max(pad_size.x, pad_size.y) // 2

            # Expand extents to include this pad
            if ext_xmin is None:
                ext_xmin = offset_x - pad_half
                ext_xmax = offset_x + pad_half
                ext_ymin = offset_y - pad_half
                ext_ymax = offset_y + pad_half
            else:
                ext_xmin = min(ext_xmin, offset_x - pad_half)
                ext_xmax = max(ext_xmax, offset_x + pad_half)
                ext_ymin = min(ext_ymin, offset_y - pad_half)
                ext_ymax = max(ext_ymax, offset_y + pad_half)

            p = Pad(
                net_code=nc,
                net_name=pad.GetNetname(),
                offset_x=offset_x,
                offset_y=offset_y,
            )
            pads_list.append(p)

            if nc > 0:
                fp_net_codes.add(nc)
                if nc not in nets:
                    nets[nc] = Net(net_code=nc, net_name=pad.GetNetname())

        # Also expand extents from the courtyard outline.
        # fp.GraphicalItems() includes FP_SHAPE items on F_CrtYd / B_CrtYd.
        # Their GetStart()/GetEnd() coordinates are in BOARD (world) space,
        # so we apply the same (translate → un-rotate) transform used for pads
        # above to get footprint-local (0°) coordinates.
        # This catches components (inductors, connectors) whose body extends
        # well beyond their pad extents.
        try:
            import pcbnew as _pcbnew
            for item in fp.GraphicalItems():
                if item.GetLayer() not in (_pcbnew.F_CrtYd, _pcbnew.B_CrtYd):
                    continue
                pts_world = []
                try:
                    # For circles, GetStart() is the center and GetEnd() is a point on the perimeter.
                    # Just adding them would only bound a single quadrant! 
                    is_circle = False
                    if hasattr(item, 'GetShape'):
                        shape_val = item.GetShape()
                        is_circle = shape_val in (getattr(_pcbnew, 'S_CIRCLE', -1), getattr(_pcbnew, 'SHAPE_T_CIRCLE', -1))
                    
                    if is_circle and hasattr(item, 'GetCenter') and hasattr(item, 'GetRadius'):
                        c = item.GetCenter()
                        r = item.GetRadius()
                        class Pt:
                            def __init__(self, x, y):
                                self.x = x
                                self.y = y
                        
                        # Calculate local center coordinates
                        tx_c = c.x - pos.x
                        ty_c = c.y - pos.y
                        lcx = tx_c * cos_a - ty_c * sin_a
                        lcy = tx_c * sin_a + ty_c * cos_a
                        
                        # Generate world points that un-rotate perfectly to the local 2r x 2r bounding box
                        def local_to_world(lx, ly):
                            return Pt(pos.x + lx * cos_a + ly * sin_a, pos.y - lx * sin_a + ly * cos_a)
                            
                        pts_world.append(local_to_world(lcx - r, lcy - r))
                        pts_world.append(local_to_world(lcx + r, lcy - r))
                        pts_world.append(local_to_world(lcx - r, lcy + r))
                        pts_world.append(local_to_world(lcx + r, lcy + r))
                    else:
                        pts_world.append(item.GetStart())
                        pts_world.append(item.GetEnd())
                except AttributeError:
                    pass
                try:
                    shape = item.GetPolyShape()
                    if shape.OutlineCount() > 0:
                        outline = shape.Outline(0)
                        for vi in range(outline.PointCount()):
                            pts_world.append(outline.CPoint(vi))
                except AttributeError:
                    pass
                for pt in pts_world:
                    tx = pt.x - pos.x
                    ty = pt.y - pos.y
                    lx = int(tx * cos_a - ty * sin_a)
                    ly = int(tx * sin_a + ty * cos_a)
                    if ext_xmin is None:
                        ext_xmin = lx; ext_xmax = lx
                        ext_ymin = ly; ext_ymax = ly
                    else:
                        ext_xmin = min(ext_xmin, lx); ext_xmax = max(ext_xmax, lx)
                        ext_ymin = min(ext_ymin, ly); ext_ymax = max(ext_ymax, ly)
        except Exception:
            pass  # courtyard graphics not available; pad extents alone are used

        if ext_xmin is None:
            ext_xmin = ext_xmax = ext_ymin = ext_ymax = 0

        # Bounding box = union of pad + courtyard extents, plus margin.
        # PAD_MARGIN is added symmetrically so it doesn't shift the center.
        fp_width = (ext_xmax - ext_xmin) + 2 * PAD_MARGIN
        fp_height = (ext_ymax - ext_ymin) + 2 * PAD_MARGIN
        # Ensure minimum size for single-pad / no-pad footprints
        fp_width  = max(fp_width,  2 * PAD_MARGIN)
        fp_height = max(fp_height, 2 * PAD_MARGIN)

        # Center of the bbox may not coincide with the fp origin for asymmetric
        # footprints (e.g. connectors with courtyard offset to one side).
        # Store the local (0°) offset so bbox property can apply abs_position().
        fp_cx_offset = (ext_xmin + ext_xmax) // 2
        fp_cy_offset = (ext_ymin + ext_ymax) // 2

        is_locked = fp.IsLocked() or (selected_only and not fp.IsSelected())
        f = Footprint(
            reference=fp.GetReference(),
            index=i,
            x=pos.x,
            y=pos.y,
            angle_deg=angle,
            width=fp_width,
            height=fp_height,
            cx_offset=fp_cx_offset,
            cy_offset=fp_cy_offset,
            locked=is_locked,
            pads=pads_list,
            net_codes=fp_net_codes,
        )
        footprints.append(f)

    # Build pad_refs for each net
    for fi, fp in enumerate(footprints):
        for pi, pad in enumerate(fp.pads):
            if pad.net_code > 0:
                nets[pad.net_code].pad_refs.append((fi, pi))

    # Board outline bounding box
    bbox = board.GetBoardEdgesBoundingBox()
    ox = bbox.GetX()
    oy = bbox.GetY()

    # Extract keep-out zones
    keepouts: List[KeepOut] = []
    for zone in board.Zones():
        if zone.GetIsRuleArea():
            outline = zone.Outline()
            if outline:
                zb = outline.BBox()
                keepouts.append(KeepOut(
                    xmin=zb.GetX(),
                    ymin=zb.GetY(),
                    xmax=zb.GetX() + zb.GetWidth(),
                    ymax=zb.GetY() + zb.GetHeight(),
                ))

    # Extract component groups
    component_groups: List[ComponentGroup] = []
    fp_to_group: Dict[int, int] = {}
    try:
        import pcbnew as _pcbnew
        # Build UUID → footprint index map
        uuid_to_idx: Dict[str, int] = {}
        for fp_obj in board.GetFootprints():
            uid = str(fp_obj.m_Uuid.AsString())
            ref = fp_obj.GetReference()
            for f in footprints:
                if f.reference == ref:
                    uuid_to_idx[uid] = f.index
                    break

        for grp in board.Groups():
            member_uuids = []
            for item in grp.GetItems():
                uid = str(item.m_Uuid.AsString())
                if uid in uuid_to_idx:
                    member_uuids.append(uid)

            if len(member_uuids) >= 2:
                indices = [uuid_to_idx[u] for u in member_uuids]
                grp_locked = grp.IsLocked() or any(
                    footprints[i].locked for i in indices)
                gi = len(component_groups)
                component_groups.append(ComponentGroup(
                    member_indices=indices, locked=grp_locked))
                for idx in indices:
                    fp_to_group[idx] = gi
    except Exception:
        pass  # group extraction not available

    # Build moveable list: exclude locked footprints and locked-group members.
    # For unlocked groups, include only ONE representative per group to avoid
    # selecting the same group multiple times.
    locked_by_group: Set[int] = set()
    group_reps: Set[int] = set()
    for grp in component_groups:
        if grp.locked:
            locked_by_group.update(grp.member_indices)
        else:
            # Use the first member as the group representative
            group_reps.add(grp.member_indices[0])
            # Exclude other members from moveable
            for idx in grp.member_indices[1:]:
                locked_by_group.add(idx)

    moveable = [i for i, fp in enumerate(footprints)
                if not fp.locked and i not in locked_by_group]

    # Extract board outline polygon for non-rectangular boards
    outline_polygon: Optional[List[Tuple[int, int]]] = None
    try:
        import pcbnew as _pcbnew
        poly_set = _pcbnew.SHAPE_POLY_SET()
        board.GetBoardPolygonOutlines(poly_set)
        if poly_set.OutlineCount() > 0:
            outline = poly_set.Outline(0)
            pts = []
            for vi in range(outline.PointCount()):
                pt = outline.CPoint(vi)
                pts.append((pt.x, pt.y))
            if len(pts) >= 3:
                outline_polygon = pts
    except Exception:
        pass  # polygon extraction not available; rectangular bbox used

    # Mark power/ground nets — excluded from HPWL (their contribution is a large
    # constant and can't be reduced by placement).
    #
    # Two complementary methods:
    #   1. #PWR phantom footprints (KiCad 5/6 boards): any net referenced by a
    #      footprint whose reference starts with '#PWR' is a power net.
    #   2. Net name pattern matching (all boards including KiCad 7): net names
    #      matching common power/ground patterns (GND*, VCC*, +nV, etc.).
    for fp in footprints:
        if fp.reference.startswith('#PWR'):
            for nc in fp.net_codes:
                if nc in nets:
                    nets[nc].is_excluded = True
    for nc, net in nets.items():
        if not net.is_excluded and _is_power_net_name(net.net_name):
            net.is_excluded = True

    # -----------------------------------------------------------------------
    # Panel anchor detection
    # Locked footprints whose reference matches a panel-component pattern
    # become PanelAnchor objects.  Their fixed positions are used by the
    # anchor-pull cost term to draw connected unlocked components toward them.
    # -----------------------------------------------------------------------
    panel_anchors: List[PanelAnchor] = []
    for fp in footprints:
        if not fp.locked:
            continue
        atype = _ref_anchor_type(fp.reference)
        if atype is None:
            continue
        panel_anchors.append(PanelAnchor(
            ref=fp.reference,
            anchor_type=atype,
            fp_index=fp.index,
            x=fp.x,
            y=fp.y,
            net_codes=set(fp.net_codes),
        ))

    # -----------------------------------------------------------------------
    # Signal flow stage assignment
    # Parse net names for stage annotations and assign each footprint to the
    # earliest stage it participates in.  Power nets are skipped.
    # Output-stage nets (OUT / OUT_*) use sentinel 9999, normalised below.
    # -----------------------------------------------------------------------
    fp_stage: Dict[int, int] = {}
    for fi, fp in enumerate(footprints):
        min_stage: Optional[int] = None
        for nc in fp.net_codes:
            net = nets.get(nc)
            if net is None or net.is_excluded:
                continue
            s = _parse_stage_net(net.net_name)
            if s is not None:
                if min_stage is None or s < min_stage:
                    min_stage = s
        if min_stage is not None:
            fp_stage[fi] = min_stage

    numbered = [s for s in fp_stage.values() if s != _STAGE_OUTPUT_SENTINEL]
    max_stage = (max(numbered) + 1) if numbered else 0
    for fi in list(fp_stage.keys()):
        if fp_stage[fi] == _STAGE_OUTPUT_SENTINEL:
            fp_stage[fi] = max_stage

    return BoardModel(
        footprints=footprints,
        nets=nets,
        outline_xmin=ox,
        outline_ymin=oy,
        outline_xmax=ox + bbox.GetWidth(),
        outline_ymax=oy + bbox.GetHeight(),
        keepouts=keepouts,
        moveable_indices=moveable,
        outline_polygon=outline_polygon,
        component_groups=component_groups,
        fp_to_group=fp_to_group,
        panel_anchors=panel_anchors,
        fp_stage=fp_stage,
        max_stage=max_stage,
    )
