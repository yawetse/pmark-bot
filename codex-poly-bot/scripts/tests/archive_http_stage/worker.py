"""Standalone synthetic read-only worker. Limits precede native imports."""
import resource
import sys
import json
import time

LIMIT = 2 * 1024 ** 3
resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
from fixture_store import catalog, query
root, group = sys.argv[1:]
mode = catalog(root)[group]["mode"]
if mode == "slow":
    time.sleep(30)
elif mode == "delayed":
    time.sleep(3)
print(json.dumps(query(root, group), allow_nan=False))
