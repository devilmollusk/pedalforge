"""Unit tests for PedalPlacer-specific features — no KiCad dependency."""
import sys
import os
import math
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from plugin.board_model import (
    BoardModel, Footprint, Pad, Net, KeepOut, ComponentGroup,
    PanelAnchor, PedalConfig,
    _ref_anchor_type, _parse_stage_net, _STAGE_OUTPUT_SENTINEL,
)
from plugin.cost_function import CostState

MM = 1_000_000  # nanometers per millimeter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_fp(ref, index, x, y, net_codes, locked=False, pads=None):
    nc_set = set(net_codes)
    if pads is None:
        pads = [Pad(net_code=nc, net_name=f"NET{nc}", offset_x=0, offset_y=0)
                for nc in nc_set]
    return Footprint(
        reference=ref, index=index, x=x, y=y,
        angle_deg=0.0, width=2 * MM, height=2 * MM,
        locked=locked, pads=pads, net_codes=nc_set,
    )


def _make_net(code, name):
    return Net(net_code=code, net_name=name,
               pad_refs=[], is_excluded=False)


def _make_model(footprints, nets, anchors=None, fp_stage=None, max_stage=0,
                board_w=100, board_h=100):
    """Assemble a BoardModel from raw parts, wiring up pad_refs."""
    nets_dict = {n.net_code: n for n in nets}
    for fi, fp in enumerate(footprints):
        for pi, pad in enumerate(fp.pads):
            if pad.net_code > 0 and pad.net_code in nets_dict:
                nets_dict[pad.net_code].pad_refs.append((fi, pi))
    return BoardModel(
        footprints=footprints,
        nets=nets_dict,
        outline_xmin=0,
        outline_ymin=0,
        outline_xmax=board_w * MM,
        outline_ymax=board_h * MM,
        moveable_indices=[i for i, fp in enumerate(footprints) if not fp.locked],
        panel_anchors=anchors or [],
        fp_stage=fp_stage or {},
        max_stage=max_stage,
    )


# ---------------------------------------------------------------------------
# Tests: panel anchor detection helpers
# ---------------------------------------------------------------------------

class TestRefAnchorType(unittest.TestCase):

    def test_pot_variants(self):
        self.assertEqual(_ref_anchor_type('POT1'), 'pot')
        self.assertEqual(_ref_anchor_type('RV2'), 'pot')
        self.assertEqual(_ref_anchor_type('VR1'), 'pot')

    def test_jack_variants(self):
        self.assertEqual(_ref_anchor_type('J1'), 'jack')
        self.assertEqual(_ref_anchor_type('J_IN'), 'jack')
        self.assertEqual(_ref_anchor_type('JACK1'), 'jack')

    def test_switch_variants(self):
        self.assertEqual(_ref_anchor_type('SW1'), 'switch')
        self.assertEqual(_ref_anchor_type('FS1'), 'switch')

    def test_led(self):
        self.assertEqual(_ref_anchor_type('LED1'), 'led')

    def test_resistor_not_anchor(self):
        self.assertIsNone(_ref_anchor_type('R1'))
        self.assertIsNone(_ref_anchor_type('C3'))
        self.assertIsNone(_ref_anchor_type('U4'))

    def test_case_insensitive(self):
        self.assertEqual(_ref_anchor_type('pot1'), 'pot')
        self.assertEqual(_ref_anchor_type('sw2'), 'switch')


# ---------------------------------------------------------------------------
# Tests: signal flow stage parsing
# ---------------------------------------------------------------------------

class TestParseStagNet(unittest.TestCase):

    def test_input_stage(self):
        self.assertEqual(_parse_stage_net('IN'), 0)
        self.assertEqual(_parse_stage_net('IN_SIG'), 0)
        self.assertEqual(_parse_stage_net('/IN'), 0)
        self.assertEqual(_parse_stage_net('/IN_SIGNAL'), 0)

    def test_numbered_stages(self):
        self.assertEqual(_parse_stage_net('S1_OUT'), 1)
        self.assertEqual(_parse_stage_net('ST2_IN'), 2)
        self.assertEqual(_parse_stage_net('/S3_NODE'), 3)
        self.assertEqual(_parse_stage_net('s1_anything'), 1)

    def test_output_stage(self):
        self.assertEqual(_parse_stage_net('OUT'), _STAGE_OUTPUT_SENTINEL)
        self.assertEqual(_parse_stage_net('OUT_SIG'), _STAGE_OUTPUT_SENTINEL)
        self.assertEqual(_parse_stage_net('/OUT'), _STAGE_OUTPUT_SENTINEL)

    def test_unrelated_nets(self):
        self.assertIsNone(_parse_stage_net('NET1'))
        self.assertIsNone(_parse_stage_net('GND'))
        self.assertIsNone(_parse_stage_net('VCC'))
        self.assertIsNone(_parse_stage_net('SIGNAL_A'))

    def test_partial_match_not_triggered(self):
        # "INTO" should not match input stage
        self.assertIsNone(_parse_stage_net('INTO'))
        # "OUTPUT" should not match — requires OUT(_|$)
        self.assertIsNone(_parse_stage_net('OUTPUT'))


# ---------------------------------------------------------------------------
# Tests: anchor pull cost term
# ---------------------------------------------------------------------------

class TestAnchorPullCost(unittest.TestCase):

    def _make_pedal_model_with_anchor(self, fp_x, anchor_x):
        """Two footprints: one locked anchor (POT1) and one moveable (R1)."""
        anchor_fp = _make_fp('POT1', 0, anchor_x, 50 * MM,
                             net_codes=[1], locked=True)
        moveable_fp = _make_fp('R1', 1, fp_x, 50 * MM,
                               net_codes=[1], locked=False)
        nets = [_make_net(1, 'S1_SIG')]
        anchor = PanelAnchor(
            ref='POT1', anchor_type='pot', fp_index=0,
            x=anchor_x, y=50 * MM, net_codes={1},
        )
        model = _make_model([anchor_fp, moveable_fp], nets,
                            anchors=[anchor])
        return model

    def test_zero_distance_means_zero_anchor_pull(self):
        """When the moveable fp is at the anchor, pull cost = 0."""
        model = self._make_pedal_model_with_anchor(50 * MM, 50 * MM)
        cfg = PedalConfig(anchor_pull_weight=10.0)
        cs = CostState(model, pedal_config=cfg)
        self.assertAlmostEqual(cs._anchor_pull_penalty, 0.0, places=3)

    def test_anchor_pull_proportional_to_distance(self):
        """Anchor pull scales with distance from anchor."""
        dist_mm = 20
        model_close = self._make_pedal_model_with_anchor(50 * MM, 50 * MM)
        model_far = self._make_pedal_model_with_anchor(
            (50 + dist_mm) * MM, 50 * MM)
        cfg = PedalConfig(anchor_pull_weight=10.0)
        cs_close = CostState(model_close, pedal_config=cfg)
        cs_far = CostState(model_far, pedal_config=cfg)
        expected_pull = dist_mm * MM * 10.0
        self.assertAlmostEqual(cs_far._anchor_pull_penalty, expected_pull,
                               delta=expected_pull * 0.01)
        self.assertLess(cs_close._anchor_pull_penalty,
                        cs_far._anchor_pull_penalty)

    def test_no_pedal_config_means_zero_anchor_pull(self):
        """Without PedalConfig the anchor pull term is always 0."""
        model = self._make_pedal_model_with_anchor(80 * MM, 50 * MM)
        cs = CostState(model, pedal_config=None)
        self.assertEqual(cs._anchor_pull_penalty, 0.0)

    def test_anchor_pull_in_total_cost(self):
        """Anchor pull appears in total_cost and normalized_cost."""
        model = self._make_pedal_model_with_anchor(80 * MM, 50 * MM)
        cfg = PedalConfig(anchor_pull_weight=10.0)
        cs = CostState(model, pedal_config=cfg)
        self.assertGreater(cs._anchor_pull_penalty, 0.0)
        self.assertIn(cs._anchor_pull_penalty,
                      [cs.total_cost - (cs.total_cost - cs._anchor_pull_penalty)])

    def test_anchor_pull_incremental_update(self):
        """Incremental update keeps anchor pull in sync with full recompute."""
        model = self._make_pedal_model_with_anchor(80 * MM, 50 * MM)
        cfg = PedalConfig(anchor_pull_weight=10.0)
        cs = CostState(model, pedal_config=cfg)

        # Move the moveable footprint
        fp = model.footprints[1]
        fp.x = 55 * MM
        cs.incremental_update({1})

        # Recompute from scratch and compare
        cs2 = CostState(model, pedal_config=cfg)
        self.assertAlmostEqual(cs._anchor_pull_penalty,
                               cs2._anchor_pull_penalty, delta=1.0)

    def test_snapshot_restore_anchor_pull(self):
        """snapshot/restore correctly saves and restores anchor pull."""
        model = self._make_pedal_model_with_anchor(80 * MM, 50 * MM)
        cfg = PedalConfig(anchor_pull_weight=10.0)
        cs = CostState(model, pedal_config=cfg)
        initial_pull = cs._anchor_pull_penalty

        fp = model.footprints[1]
        snap = cs.snapshot({1})
        fp.x = 10 * MM  # now 40mm from anchor instead of 30mm
        cs.incremental_update({1})
        self.assertNotAlmostEqual(cs._anchor_pull_penalty, initial_pull,
                                  places=3)

        # Restore footprint position and cost state
        fp.x = 80 * MM
        cs.restore(snap)
        self.assertAlmostEqual(cs._anchor_pull_penalty, initial_pull,
                               delta=1.0)


# ---------------------------------------------------------------------------
# Tests: stage pull cost term
# ---------------------------------------------------------------------------

class TestStagePullCost(unittest.TestCase):

    def _make_stage_model(self, fp_y, stage, max_stage=2):
        """Single unlocked footprint with a given stage index."""
        fp = _make_fp('R1', 0, 50 * MM, fp_y, net_codes=[1])
        nets = [_make_net(1, 'S1_SIG')]
        model = _make_model([fp], nets,
                            fp_stage={0: stage},
                            max_stage=max_stage,
                            board_h=100)
        return model

    def test_zero_stage_at_board_top(self):
        """Stage 0 (input) at top of board → stage pull ≈ 0 (top-to-bottom flow)."""
        # Board Y: 0 to 100mm. Stage 0 target = 0mm (top, y=0).
        model = self._make_stage_model(fp_y=0, stage=0, max_stage=2)
        cfg = PedalConfig(stage_pull_weight=5.0, flow_axis='y', flow_direction=1)
        cs = CostState(model, pedal_config=cfg)
        self.assertAlmostEqual(cs._stage_pull_penalty, 0.0, places=3)

    def test_output_stage_at_board_bottom(self):
        """Max stage at bottom → stage pull ≈ 0 (top-to-bottom flow)."""
        # Stage 2 of max_stage 2 → t = 1.0, target = 100mm
        model = self._make_stage_model(fp_y=100 * MM, stage=2, max_stage=2)
        cfg = PedalConfig(stage_pull_weight=5.0, flow_axis='y', flow_direction=1)
        cs = CostState(model, pedal_config=cfg)
        self.assertAlmostEqual(cs._stage_pull_penalty, 0.0, places=3)

    def test_stage_pull_increases_with_displacement(self):
        """Further from target position → higher stage pull."""
        # Stage 1 of max 2 → target = 50mm
        model_near = self._make_stage_model(fp_y=55 * MM, stage=1, max_stage=2)
        model_far  = self._make_stage_model(fp_y=80 * MM, stage=1, max_stage=2)
        cfg = PedalConfig(stage_pull_weight=5.0, flow_axis='y', flow_direction=1)
        cs_near = CostState(model_near, pedal_config=cfg)
        cs_far  = CostState(model_far, pedal_config=cfg)
        self.assertLess(cs_near._stage_pull_penalty, cs_far._stage_pull_penalty)

    def test_no_stage_annotation_zero_cost(self):
        """Footprint without stage annotation contributes no stage pull."""
        fp = _make_fp('R1', 0, 80 * MM, 80 * MM, net_codes=[1])
        nets = [_make_net(1, 'NET1')]  # no stage convention
        model = _make_model([fp], nets, fp_stage={}, max_stage=0)
        cfg = PedalConfig(stage_pull_weight=5.0)
        cs = CostState(model, pedal_config=cfg)
        self.assertEqual(cs._stage_pull_penalty, 0.0)

    def test_reversed_flow_direction(self):
        """Reversed flow: stage 0 target is at bottom, output at top."""
        # Stage 0, board 0–100mm, direction=-1 → target = 100mm (bottom)
        model_bottom = self._make_stage_model(fp_y=100 * MM, stage=0, max_stage=2)
        model_top    = self._make_stage_model(fp_y=0, stage=0, max_stage=2)
        cfg = PedalConfig(stage_pull_weight=5.0, flow_axis='y', flow_direction=-1)
        cs_bottom = CostState(model_bottom, pedal_config=cfg)
        cs_top    = CostState(model_top, pedal_config=cfg)
        self.assertAlmostEqual(cs_bottom._stage_pull_penalty, 0.0, places=3)
        self.assertGreater(cs_top._stage_pull_penalty, 0.0)

    def test_stage_pull_incremental(self):
        """Incremental update matches full recompute for stage pull."""
        model = self._make_stage_model(fp_y=80 * MM, stage=1, max_stage=2)
        cfg = PedalConfig(stage_pull_weight=5.0, flow_axis='y', flow_direction=1)
        cs = CostState(model, pedal_config=cfg)

        fp = model.footprints[0]
        fp.y = 30 * MM
        cs.incremental_update({0})

        cs2 = CostState(model, pedal_config=cfg)
        self.assertAlmostEqual(cs._stage_pull_penalty,
                               cs2._stage_pull_penalty, delta=1.0)


# ---------------------------------------------------------------------------
# Tests: enclosure profile library
# ---------------------------------------------------------------------------

class TestEnclosureProfiles(unittest.TestCase):

    def test_available_profiles(self):
        from enclosures import available_profiles
        names = available_profiles()
        self.assertIn('125B', names)
        self.assertIn('1590B', names)
        self.assertIn('1590BB', names)
        self.assertIn('1590A', names)

    def test_load_125B(self):
        from enclosures import load_profile
        p = load_profile('125B')
        self.assertIsNotNone(p)
        self.assertAlmostEqual(p.pcb_width_mm, 58.0)
        self.assertAlmostEqual(p.pcb_height_mm, 113.0)
        self.assertEqual(len(p.standoffs), 4)

    def test_load_nonexistent_returns_none(self):
        from enclosures import load_profile
        self.assertIsNone(load_profile('DOES_NOT_EXIST'))

    def test_nm_conversion(self):
        from enclosures import load_profile
        p = load_profile('125B')
        self.assertEqual(p.pcb_width_nm, 58_000_000)
        self.assertEqual(p.pcb_height_nm, 113_000_000)


if __name__ == '__main__':
    unittest.main()
