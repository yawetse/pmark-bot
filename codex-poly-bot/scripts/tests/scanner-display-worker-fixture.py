"""Isolated, synthetic-only worker test fixture; not a runtime entry point."""
import json
import resource
import sys
import time

# Enforce an address-space ceiling before Arrow/native dependency imports.
# This is an OS virtual-address-space limit, not a measured production RSS cap.
LIMIT = 2 * 1024 * 1024 * 1024
resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
mode = sys.argv[1]
if mode == "timeout":
    time.sleep(30)
    sys.exit(1)
elif mode == "memory":
    # This exceeds the hard limit and must fail without returning partial data.
    assert resource.getrlimit(resource.RLIMIT_AS) == (LIMIT, LIMIT)
    try:
        bytearray(LIMIT + 1)
    except MemoryError:
        sys.exit(42)
    sys.exit(2)
elif mode != "normal":
    sys.exit(3)
from test_scanner_linked_display import display, fixture
args, _ = fixture()
print(json.dumps(display.read_display(**args), allow_nan=False))
