"""Independent producer-shaped pages for contract and ingestion tests."""
import json
import pytest
from tests.support import TEST_ROOT

@pytest.fixture
def page():
    return json.loads((TEST_ROOT / "fixtures/csms_export_v1_page.json").read_text(encoding="utf-8"))
