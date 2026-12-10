"""User-supplied EUR prices for exchange rows the export left unpriced.

An old Coinbase export can contain a BTC sale without a fiat counter-leg (for
example a 2013 broker sale paid out to a bank account). The parser must not
invent a price; it falls back to the bundled daily close and warns. This module
lets the owner supply the gross EUR amount or unit price per source row, keyed
by the exact ``file.json:section:row:N`` reference shown in the warning.

CSV columns::

    source,eur_amount
    financial-data.json:Coinbase transaction history:row:7,8.37

Use ``eur_per_btc`` instead of ``eur_amount`` when only the unit price is
known. At least one value column is required; both on one row is ambiguous and
rejected. Values must be positive.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True)
class PriceOverride:
    """A positive EUR price, either as a gross amount or per BTC."""

    source: str
    eur_per_btc: Decimal | None = None
    eur_amount: Decimal | None = None


def _column(value: object | None) -> str:
    return "".join(character for character in str(value or "").lower() if character.isalnum())


def _decimal(value: str | None, what: str, path: Path, line: int) -> Decimal | None:
    text = (value or "").strip().replace(" ", "")
    if not text:
        return None
    for token in ("EUR", "€"):
        text = text.replace(token, "")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{path}:{line}: invalid {what}: {value!r}") from exc
    if parsed <= 0:
        raise ValueError(f"{path}:{line}: {what} must be positive, got {parsed}")
    return parsed


def load_price_overrides(paths: Iterable[str | Path]) -> dict[str, PriceOverride]:
    """Read one or more override CSV files, keyed by source-row reference."""
    overrides: dict[str, PriceOverride] = {}
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        with open(path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fields = {_column(field) for field in (reader.fieldnames or [])}
            if "source" not in fields:
                raise ValueError(f"{path}: price overrides need a 'source' column")
            if "euramount" not in fields and "eurperbtc" not in fields:
                raise ValueError(f"{path}: price overrides need 'eur_amount' or 'eur_per_btc'")
            for line, raw_row in enumerate(reader, start=2):
                row = {_column(key): value for key, value in raw_row.items()}
                source = (row.get("source") or "").strip()
                if not source:
                    continue
                amount = _decimal(row.get("euramount"), "eur_amount", path, line)
                price = _decimal(row.get("eurperbtc"), "eur_per_btc", path, line)
                if amount is None and price is None:
                    raise ValueError(f"{path}:{line}: fill eur_amount or eur_per_btc for {source}")
                if amount is not None and price is not None:
                    raise ValueError(f"{path}:{line}: give eur_amount or eur_per_btc, not both")
                if source in overrides:
                    raise ValueError(f"{path}:{line}: duplicate price override for {source}")
                overrides[source] = PriceOverride(source, price, amount)
    return overrides


def override_for(
    overrides: Mapping[str, PriceOverride] | None, source: str
) -> PriceOverride | None:
    """Exact source-row lookup; no fuzzy date/amount matching."""
    return overrides.get(source) if overrides else None
