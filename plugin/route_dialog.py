"""
route_dialog.py — PedalForge routing-priority dialog.

Shows all board nets classified into priority groups.  The user can:
  • Drag groups up / down to change the order freerouting sees them.
  • Double-click a net (or use Move To) to reassign it to another group.
  • Click "Export DSN" to export a prioritised DSN ready for freerouting.

The dialog reads net / pad data directly from the live board — no DSN file
needs to exist beforehand.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

import pcbnew
import wx
import wx.lib.mixins.listctrl as listmix

from .dsn_reorder import (
    DsnNet,
    NetPriority,
    PRIORITY_LABELS,
    classify_net,
)


# ---------------------------------------------------------------------------
# Helpers — build DsnNet list from a live board (no DSN required)
# ---------------------------------------------------------------------------

def _ref_prefix(ref: str) -> str:
    m = re.match(r"([A-Z]+)", ref.upper())
    return m.group(1) if m else ""


def nets_from_board(board: pcbnew.BOARD) -> List[DsnNet]:
    """
    Build a list of DsnNet objects from the live board's pad / net data.
    The raw_block is left empty; it's only needed for DSN writing.
    """
    # net_name → set of component reference prefixes
    net_refs: Dict[str, List[str]] = defaultdict(list)
    net_pins: Dict[str, List[str]] = defaultdict(list)

    for pad in board.GetPads():
        net_name = pad.GetNetname()
        if not net_name:
            continue
        fp = pad.GetParentFootprint()
        ref = fp.GetReference() if fp else ""
        pad_num = pad.GetNumber()
        pin_id = f"{ref}-{pad_num}"
        net_refs[net_name].append(_ref_prefix(ref))
        net_pins[net_name].append(pin_id)

    nets: List[DsnNet] = []
    for name, pins in net_pins.items():
        prefixes = set(net_refs[name]) - {""}
        net = DsnNet(
            name=name,
            pins=pins,
            raw_block="",
            ref_prefixes=prefixes,
        )
        net.priority = classify_net(net)
        nets.append(net)

    # Stable sort by auto-detected priority so the initial display is tidy
    nets.sort(key=lambda n: (n.priority, n.name))
    return nets


# ---------------------------------------------------------------------------
# Priority group model used by the dialog
# ---------------------------------------------------------------------------

class _GroupModel:
    """
    Maintains the ordered list of groups and which nets belong to each.
    Groups can be reordered; nets can be moved between groups.
    """

    def __init__(self, nets: List[DsnNet]):
        # Ordered list of active priorities (excludes UNCONNECTED unless present)
        self._order: List[NetPriority] = []
        self._groups: Dict[NetPriority, List[DsnNet]] = defaultdict(list)

        for net in nets:
            p = net.priority
            if p not in self._groups or p not in self._order:
                if p not in self._order:
                    self._order.append(p)
            self._groups[p].append(net)

        # Ensure all canonical priorities appear in order, even if empty
        canonical = list(NetPriority)
        present = set(self._order)
        full_order: List[NetPriority] = []
        for p in canonical:
            if p in present:
                full_order.append(p)
        # Append any that came from the nets but aren't in canonical (shouldn't happen)
        for p in self._order:
            if p not in full_order:
                full_order.append(p)
        self._order = full_order

    # -- Group order --

    @property
    def order(self) -> List[NetPriority]:
        return list(self._order)

    def move_group_up(self, priority: NetPriority) -> bool:
        idx = self._order.index(priority)
        if idx == 0:
            return False
        self._order[idx], self._order[idx - 1] = self._order[idx - 1], self._order[idx]
        return True

    def move_group_down(self, priority: NetPriority) -> bool:
        idx = self._order.index(priority)
        if idx == len(self._order) - 1:
            return False
        self._order[idx], self._order[idx + 1] = self._order[idx + 1], self._order[idx]
        return True

    # -- Net membership --

    def nets_for(self, priority: NetPriority) -> List[DsnNet]:
        return list(self._groups.get(priority, []))

    def move_net(self, net: DsnNet, new_priority: NetPriority) -> None:
        old = self._groups.get(net.priority, [])
        if net in old:
            old.remove(net)
        net.priority = new_priority
        net.user_override = True
        self._groups[new_priority].append(net)

    def all_nets_ordered(self) -> List[DsnNet]:
        """Return all nets in final priority order (for DSN writing)."""
        result: List[DsnNet] = []
        for i, p in enumerate(self._order):
            for net in self._groups.get(p, []):
                # Assign a synthetic numeric priority for sort stability in dsn_reorder
                net.priority = NetPriority(i) if i < len(NetPriority) else NetPriority.OTHER
            result.extend(self._groups.get(p, []))
        return result

    def group_label(self, priority: NetPriority) -> str:
        return PRIORITY_LABELS.get(priority, str(priority))

    def net_count(self, priority: NetPriority) -> int:
        return len(self._groups.get(priority, []))


# ---------------------------------------------------------------------------
# Net list control (right panel)
# ---------------------------------------------------------------------------

class _NetListCtrl(wx.ListCtrl, listmix.ListCtrlAutoWidthMixin):
    def __init__(self, parent):
        super().__init__(parent, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_SUNKEN)
        listmix.ListCtrlAutoWidthMixin.__init__(self)
        self.InsertColumn(0, "Net Name", width=200)
        self.InsertColumn(1, "Connected To", width=250)

    def populate(self, nets: List[DsnNet]) -> None:
        self.DeleteAllItems()
        for i, net in enumerate(nets):
            self.InsertItem(i, net.name)
            # Summarise pin refs e.g. "J1, Q1, R2, C4"
            refs = sorted({p.split("-")[0] for p in net.pins})
            self.SetItem(i, 1, ", ".join(refs[:8]) + ("…" if len(refs) > 8 else ""))

    def selected_index(self) -> Optional[int]:
        idx = self.GetFirstSelected()
        return idx if idx >= 0 else None


# ---------------------------------------------------------------------------
# Main dialog
# ---------------------------------------------------------------------------

class NetPriorityDialog(wx.Dialog):
    """
    PedalForge routing-priority dialog.

    Args:
        parent  — parent wx.Window
        board   — live pcbnew.BOARD
        dsn_path — suggested DSN output path (usually <board>.dsn in project dir)
    """

    def __init__(
        self,
        parent: wx.Window,
        board: pcbnew.BOARD,
        dsn_path: str = "",
    ):
        super().__init__(
            parent,
            title="PedalForge — Route Priority",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._board = board
        self._nets = nets_from_board(board)
        self._model = _GroupModel(self._nets)
        self._dsn_path = dsn_path
        self._selected_priority: Optional[NetPriority] = None
        self._export_params: Optional[tuple] = None   # set by Export/Route Now; read by Run() after Destroy
        self._is_route_now: bool = False

        self._build_ui()
        self._refresh_group_list()
        if self._model.order:
            self._group_list.SetSelection(0)
            self._on_group_selected(None)

        self.SetMinSize(wx.Size(680, 500))
        self.Fit()
        self.SetSize(wx.Size(max(680, self.GetSize().x), max(500, self.GetSize().y)))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = wx.BoxSizer(wx.VERTICAL)

        # ── Header ────────────────────────────────────────────────────
        hdr = wx.StaticText(
            self,
            label="Check groups to route this pass.  Use ▲/▼ to set order.  Double-click a net to reassign it.",
        )
        hdr.SetForegroundColour(wx.Colour(80, 80, 80))
        root.Add(hdr, 0, wx.ALL, 8)

        # ── Split panel ───────────────────────────────────────────────
        split = wx.BoxSizer(wx.HORIZONTAL)

        # Left: group checklist + up/down
        left = wx.StaticBoxSizer(wx.VERTICAL, self, "Route this pass")
        self._group_list = wx.CheckListBox(self, style=wx.LB_SINGLE, size=wx.Size(220, -1))
        self._group_list.Bind(wx.EVT_LISTBOX, self._on_group_selected)
        self._group_list.Bind(wx.EVT_CHECKLISTBOX, self._on_group_checked)
        left.Add(self._group_list, 1, wx.EXPAND | wx.ALL, 4)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self._btn_up   = wx.Button(self, label="▲ Up",   size=wx.Size(80, -1))
        self._btn_down = wx.Button(self, label="▼ Down", size=wx.Size(80, -1))
        self._btn_up.Bind(wx.EVT_BUTTON, self._on_group_up)
        self._btn_down.Bind(wx.EVT_BUTTON, self._on_group_down)
        btn_row.Add(self._btn_up,   0, wx.RIGHT, 4)
        btn_row.Add(self._btn_down, 0)
        left.Add(btn_row, 0, wx.ALL, 4)

        # Check-all / uncheck-all
        chk_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_all  = wx.Button(self, label="All",  size=wx.Size(50, -1))
        btn_none = wx.Button(self, label="None", size=wx.Size(50, -1))
        btn_all.Bind(wx.EVT_BUTTON,  lambda _: self._check_all(True))
        btn_none.Bind(wx.EVT_BUTTON, lambda _: self._check_all(False))
        chk_row.Add(wx.StaticText(self, label="Select:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        chk_row.Add(btn_all,  0, wx.RIGHT, 4)
        chk_row.Add(btn_none, 0)
        left.Add(chk_row, 0, wx.ALL, 4)

        split.Add(left, 0, wx.EXPAND | wx.ALL, 4)

        # Right: net list + move-to
        right = wx.StaticBoxSizer(wx.VERTICAL, self, "Nets in selected group")
        self._net_list = _NetListCtrl(self)
        self._net_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_net_double_click)
        right.Add(self._net_list, 1, wx.EXPAND | wx.ALL, 4)

        move_row = wx.BoxSizer(wx.HORIZONTAL)
        move_row.Add(wx.StaticText(self, label="Move selected net to:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self._move_choice = wx.Choice(self, choices=[])
        move_row.Add(self._move_choice, 1, wx.EXPAND | wx.RIGHT, 6)
        btn_move = wx.Button(self, label="Move")
        btn_move.Bind(wx.EVT_BUTTON, self._on_move_net)
        move_row.Add(btn_move, 0)
        right.Add(move_row, 0, wx.EXPAND | wx.ALL, 4)

        split.Add(right, 1, wx.EXPAND | wx.ALL, 4)
        root.Add(split, 1, wx.EXPAND)

        # ── DSN output path ───────────────────────────────────────────
        path_box = wx.StaticBoxSizer(wx.HORIZONTAL, self, "DSN output path")
        self._dsn_ctrl = wx.TextCtrl(self, value=self._dsn_path)
        btn_browse = wx.Button(self, label="Browse…")
        btn_browse.Bind(wx.EVT_BUTTON, self._on_browse)
        path_box.Add(self._dsn_ctrl, 1, wx.EXPAND | wx.ALL, 4)
        path_box.Add(btn_browse, 0, wx.ALL, 4)
        root.Add(path_box, 0, wx.EXPAND | wx.ALL, 4)

        # ── Buttons ───────────────────────────────────────────────────
        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        btn_reset  = wx.Button(self, label="Reset to Auto")
        btn_export = wx.Button(self, label="Export DSN")
        btn_route  = wx.Button(self, label="Route Now ▶")
        btn_cancel = wx.Button(self, id=wx.ID_CANCEL, label="Cancel")
        btn_reset.Bind(wx.EVT_BUTTON, self._on_reset)
        btn_export.Bind(wx.EVT_BUTTON, self._on_export)
        btn_route.Bind(wx.EVT_BUTTON, self._on_route_now)
        btn_route.SetToolTip("Export DSN then launch freerouting automatically")
        btn_sizer.Add(btn_reset,  0, wx.RIGHT, 8)
        btn_sizer.AddStretchSpacer()
        btn_sizer.Add(btn_cancel, 0, wx.RIGHT, 8)
        btn_sizer.Add(btn_export, 0, wx.RIGHT, 6)
        btn_sizer.Add(btn_route,  0)
        root.Add(btn_sizer, 0, wx.EXPAND | wx.ALL, 8)

        self.SetSizerAndFit(root)

    # ------------------------------------------------------------------
    # Group list helpers
    # ------------------------------------------------------------------

    def _refresh_group_list(self) -> None:
        # Preserve which priorities are checked and which row is selected
        old_checked: set = set()
        if hasattr(self, "_group_priorities"):
            for i, p in enumerate(self._group_priorities):
                if self._group_list.IsChecked(i):
                    old_checked.add(p)
        sel = self._group_list.GetSelection()

        self._group_list.Clear()
        self._group_priorities: List[NetPriority] = []

        for p in self._model.order:
            count = self._model.net_count(p)
            label = f"{self._model.group_label(p)}  ({count})"
            self._group_list.Append(label)
            self._group_priorities.append(p)

        # Restore or default checked state (default: all checked)
        for i, p in enumerate(self._group_priorities):
            checked = (p in old_checked) if old_checked else True
            self._group_list.Check(i, checked)

        if sel != wx.NOT_FOUND and sel < self._group_list.GetCount():
            self._group_list.SetSelection(sel)

        # Refresh move-to choices
        self._move_choice.Clear()
        for p in self._model.order:
            self._move_choice.Append(self._model.group_label(p))

    def _current_group_priority(self) -> Optional[NetPriority]:
        idx = self._group_list.GetSelection()
        if idx == wx.NOT_FOUND or idx >= len(self._group_priorities):
            return None
        return self._group_priorities[idx]

    def _checked_priorities(self) -> set:
        """Return the set of NetPriority values currently checked."""
        result = set()
        for i, p in enumerate(self._group_priorities):
            if self._group_list.IsChecked(i):
                result.add(p)
        return result

    def _check_all(self, state: bool) -> None:
        for i in range(self._group_list.GetCount()):
            self._group_list.Check(i, state)

    def _on_group_checked(self, _evt) -> None:
        """Checkbox toggled — nothing else needed, state read at export time."""
        pass

    # ------------------------------------------------------------------
    # Event handlers — groups
    # ------------------------------------------------------------------

    def _on_group_selected(self, _evt) -> None:
        p = self._current_group_priority()
        if p is None:
            return
        self._selected_priority = p
        self._net_list.populate(self._model.nets_for(p))

    def _on_group_up(self, _evt) -> None:
        p = self._current_group_priority()
        if p is None:
            return
        if self._model.move_group_up(p):
            new_idx = self._group_priorities.index(p) - 1
            self._refresh_group_list()
            # Reselect moved group
            try:
                new_idx = self._model.order.index(p)
                self._group_list.SetSelection(new_idx)
                self._on_group_selected(None)
            except ValueError:
                pass

    def _on_group_down(self, _evt) -> None:
        p = self._current_group_priority()
        if p is None:
            return
        if self._model.move_group_down(p):
            self._refresh_group_list()
            try:
                new_idx = self._model.order.index(p)
                self._group_list.SetSelection(new_idx)
                self._on_group_selected(None)
            except ValueError:
                pass

    # ------------------------------------------------------------------
    # Event handlers — nets
    # ------------------------------------------------------------------

    def _on_net_double_click(self, _evt) -> None:
        """Open a quick-assign dialog on double-click."""
        idx = self._net_list.selected_index()
        if idx is None:
            return
        p = self._current_group_priority()
        if p is None:
            return
        nets = self._model.nets_for(p)
        if idx >= len(nets):
            return
        net = nets[idx]

        choices = [self._model.group_label(gp) for gp in self._model.order]
        dlg = wx.SingleChoiceDialog(
            self,
            f'Move "{net.name}" to:',
            "Reassign Net",
            choices,
        )
        current_idx = self._model.order.index(p) if p in self._model.order else 0
        dlg.SetSelection(current_idx)
        if dlg.ShowModal() == wx.ID_OK:
            new_p = self._model.order[dlg.GetSelection()]
            if new_p != p:
                self._model.move_net(net, new_p)
                self._refresh_group_list()
                # Reselect current group
                try:
                    gi = self._model.order.index(p)
                    self._group_list.SetSelection(gi)
                    self._on_group_selected(None)
                except ValueError:
                    pass
        dlg.Destroy()

    def _on_move_net(self, _evt) -> None:
        idx = self._net_list.selected_index()
        if idx is None:
            wx.MessageBox("Select a net first.", "PedalForge", wx.OK | wx.ICON_INFORMATION)
            return
        p = self._current_group_priority()
        if p is None:
            return
        nets = self._model.nets_for(p)
        if idx >= len(nets):
            return
        net = nets[idx]

        choice_idx = self._move_choice.GetSelection()
        if choice_idx == wx.NOT_FOUND:
            return
        new_p = self._model.order[choice_idx]
        if new_p == p:
            return

        self._model.move_net(net, new_p)
        self._refresh_group_list()
        try:
            gi = self._model.order.index(p)
            self._group_list.SetSelection(gi)
            self._on_group_selected(None)
        except ValueError:
            pass

    # ------------------------------------------------------------------
    # Reset / browse / export
    # ------------------------------------------------------------------

    def _on_reset(self, _evt) -> None:
        """Revert all nets to auto-detected priorities."""
        for net in self._nets:
            net.user_override = False
            net.priority = classify_net(net)
        self._model = _GroupModel(self._nets)
        self._refresh_group_list()
        if self._model.order:
            self._group_list.SetSelection(0)
            self._on_group_selected(None)

    def _on_browse(self, _evt) -> None:
        dlg = wx.FileDialog(
            self,
            message="Save prioritised DSN as…",
            defaultDir=os.path.dirname(self._dsn_ctrl.GetValue() or "."),
            defaultFile=os.path.basename(self._dsn_ctrl.GetValue() or "board.dsn"),
            wildcard="Specctra DSN (*.dsn)|*.dsn|All files (*.*)|*.*",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        )
        if dlg.ShowModal() == wx.ID_OK:
            self._dsn_ctrl.SetValue(dlg.GetPath())
        dlg.Destroy()

    def _collect_export_params(self) -> Optional[tuple]:
        """
        Validate the output path and collect export parameters from the current
        UI state.  Returns (out_path, overrides, included_net_names) or None if
        the output path is not set.

        No pcbnew calls are made here — this is safe to call from inside a
        modal event handler.
        """
        out_path = self._dsn_ctrl.GetValue().strip()
        if not out_path:
            wx.MessageBox("Set an output DSN path first.", "PedalForge", wx.OK | wx.ICON_WARNING)
            return None

        overrides = {}
        checked = self._checked_priorities()
        all_checked = (len(checked) == len(self._group_priorities))
        included_net_names: Optional[set] = None if all_checked else set()

        for i, p in enumerate(self._model.order):
            synthetic = NetPriority(min(i, len(NetPriority) - 1))
            for net in self._model.nets_for(p):
                net.priority = synthetic
                overrides[net.name] = synthetic
                if not all_checked and p in checked:
                    included_net_names.add(net.name)

        return out_path, overrides, included_net_names

    def _on_export(self, _evt) -> None:
        params = self._collect_export_params()
        if params is None:
            return
        # Store params for Run() to consume after Destroy() — no pcbnew here.
        self._export_params = params
        self._is_route_now = False
        self.EndModal(wx.ID_OK)

    def _on_route_now(self, _evt) -> None:
        params = self._collect_export_params()
        if params is None:
            return
        # Store params for Run() to consume after Destroy() — no pcbnew here.
        self._export_params = params
        self._is_route_now = True
        self.EndModal(wx.ID_OK)
