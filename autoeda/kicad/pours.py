"""Which nets are left to their copper pours.

The router is not given a pour net: its pads are tied to the pour by plane vias (`stitch`), and the
pour connects them. That holds for a ground plane and for a supply plane on a layer of its own. It
does not hold for a supply pour that shares its layer with tracks (four layers: In2): the tracks cut
it into islands, and the reference board came back with 18 pieces of +3V3 that nothing joined. A
design marks such a pour `"routed": true` (`autoeda.fab.stacks.apply` does it); `build_board` names
the zone ROUTED, and then the router wires the net like any other and the pour only adds copper.
"""

ROUTED = "routed"


def pour_net_codes(board, only: set | None = None) -> set:
    """Net codes that pours connect and the router must leave alone. `only`: a routing run for those
    nets alone (by name), so every other net is left alone too."""
    if only:
        by_name = {str(n): net.GetNetCode() for n, net in board.GetNetsByName().items()}
        return {code for name, code in by_name.items() if code and name not in only}
    return {z.GetNetCode() for z in board.Zones()
            if not z.GetIsRuleArea() and z.GetNetCode() and z.GetZoneName() != ROUTED}


def routed_pour_nets(board) -> list:
    """Names of the nets whose pours are marked ROUTED: the router wires them, and wires them first."""
    return sorted({z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea() and z.GetZoneName() == ROUTED})
