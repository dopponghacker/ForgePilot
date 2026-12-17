"""Check that the unauthenticated dashboard is served locally and gates fleet data."""

import os
import urllib.request

base = os.environ.get("STAGE2_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
with urllib.request.urlopen(base + "/dashboard", timeout=3) as response:
    html = response.read().decode("utf-8")
    assert response.status == 200, response.status
    assert 'data-testid="dashboard-token" type="text"' in html
    assert '<main id="dashboard-data" hidden>' in html
    assert 'data-testid="summary-day"' in html
print("dashboard status=200; ops-token gate present; fleet panel hidden before authentication")
