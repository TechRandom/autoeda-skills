"""A stand-in for `ngspice_con -b deck.cir`, so the simulation tests can exercise failure handling
without the real solver. Behaviour from FAKE_NGSPICE:

  converge   prints ngspice's complaint about a transient that would not converge and exits 1
  wrong      prints every expected result as 1e9 (a result that disagrees with the hand calculation)
  silent     exits 0 and prints nothing useful (results missing)
"""

import os
import re
import sys

args = sys.argv[1:]
if "-v" in args:
    print("******\n** ngspice-fake : Circuit level simulation program\n******")
    sys.exit(0)
deck = open(args[-1], encoding="utf-8").read()
names = sorted(set(re.findall(r"\bres_[a-z0-9_]+", deck)))
mode = os.environ.get("FAKE_NGSPICE", "converge")
if mode == "converge":
    print("Warning: singular matrix:  check node out")
    print("doAnalyses: TRAN:  Timestep too small; time = 1e-09, timestep = 1.25e-17: cause unrecorded.")
    print("Error: no convergence in transient analysis")
    sys.exit(1)
if mode == "wrong":
    for n in names:
        print(f"{n} = 1.000000e+09")
    sys.exit(0)
print("ngspice-fake done")
