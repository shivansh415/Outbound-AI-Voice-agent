"""Inspect the google RealtimeModel signature to confirm audio modality defaults."""
import inspect
from livekit.plugins import google as g

for path, cls in [
    ("realtime", getattr(getattr(g, "realtime", None), "RealtimeModel", None)),
    ("beta.realtime", getattr(getattr(getattr(g, "beta", None), "realtime", None), "RealtimeModel", None)),
]:
    if cls is None:
        print(f"{path}: NOT AVAILABLE")
        continue
    print(f"\n=== {path}.RealtimeModel ===")
    sig = inspect.signature(cls.__init__)
    for name, p in sig.parameters.items():
        if name != "self":
            print(f"  {name} = {p.default}")
