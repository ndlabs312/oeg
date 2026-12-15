"""oeg — OpenEdge Gate: original clean-room edge-gateway firmware.

Layered so each subsystem can be tested without the appliance:
  schema     declarative object model + validation
  store      candidate/commit/rollback revisioned config store
  render     per-daemon configuration generation (spokes first, more later)
"""
__version__ = "0.1.0"
