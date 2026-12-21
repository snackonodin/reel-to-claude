import sqlite3

import pytest

import every_order

pytestmark = pytest.mark.skipif(not hasattr(sqlite3.Connection, "serialize"), reason="needs Python 3.11 or newer")


@pytest.mark.parametrize("title", ["one shared reel", *every_order.PLANTED])
def test_every_order(title):
    """The quick ones. Run tests/every_order.py for all of them."""
    good, text = every_order.check(title)
    assert good, text
