"""Search returns ranked results unless the caller sets a cutoff."""
import pytest

from routers.memory import MemorySearch
from routers.vectors import VectorSearch


@pytest.mark.parametrize("search", [
    lambda **given: MemorySearch(query="q", **given),
    lambda **given: VectorSearch(query="q", **given),
])
def test_no_cutoff_unless_the_caller_sets_one(search):
    assert search().threshold == 0
    assert search(threshold=0.7).threshold == 0.7
