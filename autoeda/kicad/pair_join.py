"""Replace overlapping reversible connector escapes with a shared via junction."""

from __future__ import annotations

import math

from autoeda.kicad.audit_geom import seg_dist


def join_at_via(first, link, verify):
    """Only merge if the link via already touches the first trace on the pad face.

    The link runs from the alternate contact to the primary one. Replace its
    last surface run and the corresponding start of the primary escape with
    one short join. Keep the first exit point beyond the via and verify the
    replacement against existing copper, including the opposite conductor.
    """
    net = link["net"]
    vias = [t for t in link["items"] if t["kind"] == "via"]
    if not vias:
        return
    site = vias[-1]["c"]
    radius = vias[-1]["d"] / 2
    tail = []
    for t in reversed(link["items"]):
        if t["kind"] != "seg":
            continue
        tail.append(t)
        if t["a"] == site:
            break
    if not tail or tail[-1]["a"] != site:
        return
    pad = tail[0]["b"]
    layer = tail[0]["layer"]
    if math.dist(pad, site) > 2.0 or any(t["layer"] != layer for t in tail):
        return
    head = []
    for t in first["items"]:
        if t["net"] != net:
            continue
        if t["kind"] != "seg" or t["layer"] != layer or (not head and t["a"] != pad):
            return
        head.append(t)
        if math.dist(pad, t["a"]) > 2.0:
            return
        if seg_dist(site, t["a"], t["b"]) < radius + t["w"] / 2:
            if math.dist(site, t["b"]) > radius:
                break
    else:
        return
    end = head[-1]["b"]
    if math.dist(pad, end) <= math.dist(pad, site):
        return
    shared = math.dist(pad, site)
    replacement = [head[0] | {"b": site}, head[-1] | {"a": site}]
    if shared < 1e-5 or verify(replacement):
        return
    old_length = sum(math.dist(t["a"], t["b"]) for t in head)
    delta = shared + math.dist(site, end) - old_length
    old_tail = sum(math.dist(t["a"], t["b"]) for t in tail)
    if delta > 0.25 or shared > old_tail + 0.001:
        return
    start = first["items"].index(head[0])
    if first["items"][start : start + len(head)] != head:
        return
    first["items"][start : start + len(head)] = replacement
    for key in ("length", "fanout_mm"):
        first[key][net] = round(first[key][net] + delta, 3)
    link["items"] = [t for t in link["items"] if all(t is not item for item in tail)]
    link["length_mm"] = round(link["length_mm"] - old_tail + shared, 3)
    link["junction_mm"] = site
    link["shared_mm"] = round(shared, 3)
