"""Houdini adapter: apply an HDRI to Dome Lights, Python Panel entry."""

import hou

from . import widget

DOME_PARM = "xn__inputstexturefile_r3ah"
ENV_PARM = "env_map"


def _is_dome(node):
    return node.type().category() == hou.lopNodeTypeCategory() and node.type().name().startswith("domelight")


def _is_envlight(node):
    return node.type().category() == hou.objNodeTypeCategory() and node.type().name() == "envlight"


def selected_targets():
    return [n for n in hou.selectedNodes() if _is_dome(n) or _is_envlight(n)]


def _current_lop_network():
    """LOP network shown in the active network editor, else /stage."""
    for pane in hou.ui.paneTabs():
        if isinstance(pane, hou.NetworkEditor) and pane.isCurrentTab():
            net = pane.pwd()
            if net.childTypeCategory() == hou.lopNodeTypeCategory():
                return net
    return hou.node("/stage")


def target_text():
    targets = selected_targets()
    if not targets:
        return "Target: new Dome Light"
    if len(targets) == 1:
        return "Target: " + targets[0].path()
    return "Target: {} lights".format(len(targets))


def apply(item, path):
    """Set the texture on selected Dome Lights / Environment Lights; create a Dome Light if none."""
    with hou.undos.group("Set HDRI: " + item.name):
        targets = selected_targets()
        if not targets:
            dome = _current_lop_network().createNode("domelight::3.0", "domelight1")
            dome.moveToGoodPosition()
            dome.setSelected(True, clear_all_selected=True)
            dome.setDisplayFlag(True)
            targets = [dome]
        for node in targets:
            node.parm(DOME_PARM if _is_dome(node) else ENV_PARM).set(path)
    where = targets[0].path() if len(targets) == 1 else "{} lights".format(len(targets))
    return "{} -> {}".format(item.name, where)


def create_interface():
    return widget.HdriBrowser(on_apply=apply, target_text=target_text)
