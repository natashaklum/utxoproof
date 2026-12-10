"""User-supplied Coinbase price override tests."""

from decimal import Decimal
from pathlib import Path

import pytest

from utxoproof.price_overrides import load_price_overrides


def test_load_price_overrides_reads_both_value_columns(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text(
        "Source,EUR Amount,EUR per BTC\n"
        "financial-data.json:Coinbase transaction history:row:7,10.00,\n"
        "financial-data.json:Coinbase transaction history:row:8,,25000\n",
        encoding="utf-8",
    )
    overrides = load_price_overrides([path])
    first = overrides["financial-data.json:Coinbase transaction history:row:7"]
    second = overrides["financial-data.json:Coinbase transaction history:row:8"]
    assert (first.eur_amount, first.eur_per_btc) == (Decimal("10.00"), None)
    assert (second.eur_amount, second.eur_per_btc) == (None, Decimal("25000"))


def test_load_price_overrides_rejects_ambiguous_row(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text("source,eur_amount,eur_per_btc\nrow:1,10,100\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not both"):
        load_price_overrides([path])


def test_load_price_overrides_requires_a_value(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text("source,eur_amount\nrow:1,\n", encoding="utf-8")
    with pytest.raises(ValueError, match="fill eur_amount or eur_per_btc"):
        load_price_overrides([path])


def test_load_price_overrides_rejects_duplicate_source(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text("source,eur_amount\nrow:1,10\nrow:1,11\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_price_overrides([path])


def test_load_price_overrides_rejects_non_positive_value(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text("source,eur_per_btc\nrow:1,0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be positive"):
        load_price_overrides([path])


def test_load_price_overrides_requires_source_column(tmp_path: Path) -> None:
    path = tmp_path / "price_overrides.csv"
    path.write_text("row,eur_amount\nrow:1,10\n", encoding="utf-8")
    with pytest.raises(ValueError, match="source"):
        load_price_overrides([path])
