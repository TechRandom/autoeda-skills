# Routing and troubleshooting

## Before routing

Read `design.json` and `place.json` from the run folder. Compare connector locations, fixed poses, mounting keep-outs and critical loop lengths with the specification. Define the fabrication stack and net classes. Check critical traces on the chosen stack using the impedance and layer estimates. Treat the estimates as planning aids.

Inspect `fenced.png` when a pad has no escape. Check the narrowest channel between actual pads, its clearance on both sides and the diameter of any required via. Give the affected parts more space before increasing layer count. Retain the reason for every new attempt.

## When a route fails

- Use `route.json` and `events.log` to distinguish router failure, timeout, an unreachable pin and a completed route with remaining opens.
- Inspect the copper near the exact coordinates. Check locked fan-out and any layer constraints. A zone that shares a layer with tracks can split into islands after refill.
- Preserve good placements and any manually reviewed traces in their original run. Try a new run from revised inputs. For an existing hand-routed PCB, use `--from-pcb` to inspect it without rerouting.
- A net or pin change needs a new electrical review. Avoid lowering manufacturing constraints to get a pass.

## Inspect the result

Read `verify.json`, `out/audit.json` and both SVG views under `out/review/`. DRC runs on separate copies for project rules, fabrication constraints and preferences. Treat mandatory failures and disconnected items as blockers.

Use the realized width, via count, drop and loss at each declared load. Review any long narrow sections away from pads. Look for discontinuous reference planes, crossing plane splits, pair skew, long branches to protection parts, and switching copper near sensitive inputs. Document the missing checks for planes, multiple sources and return currents. The detailed audit inputs and limitations are in `docs/routing-audit.md`.

The public rotation table starts empty. Verify all placements, including bottom orientation and polarity, against the supplier preview before recording corrections.
