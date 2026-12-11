## Heat (`autoeda/checks/thermal.py`)

General, not per board. Who is hot is computed: each part's dissipation from its kind, the voltages of
its nets and the average current of the rail it feeds (`nets[rail].load_a`; `min_voltage` on a battery
net; `draws_a` on a module; a linear charger's current from its programming resistor when the model
gives `thermal.charge_a`; a power-path charger has two outputs, so its model names the cell's pin in
`thermal.battery_pin`). Who minds is declared: `thermal.sensitive` in a part model, and the battery
of the product concept. How far is four rules of thumb, the same for every board unless
`design.thermal` overrides them: a source is 0.1 W or more; sensitive parts stay 12 mm from every
source; a source of 0.75 W or more may not sit over the cell or within 2 mm of it. The placer applies
them (no hand-written `away` lists for heat), the design check lists the sources with the arithmetic
and warns when a part's heat cannot be estimated for lack of a current. The distances are starting
points; the spec's thermal test is what decides.
