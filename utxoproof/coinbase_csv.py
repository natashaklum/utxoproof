"""Coinbase retail CSV and legacy ``Financial Data`` JSON parsers.

The retail CSV shape is documented below. Older Coinbase/Coinbase Pro data
exports are JSON documents with a top-level ``"Financial Data"`` object and
lists such as ``"Coinbase Pro transaction history"`` or ``"Coinbase Pro fill
history"``. Their rows use title-case field names (``Account_currency``,
``Profile_name``, ``Time``, ``Type``) and may describe ledger movements rather
than trades.

Both shapes become the shared :class:`~utxoproof.exchange.ExchangeTx` records.
Only BTC legs enter the pool; fiat ledger rows are used to derive a price for a
paired BTC buy/sell when the export has no separate fill history. Coinbase Pro
labels both legs of a trade ``match``; the signed BTC leg becomes BUY/SELL and
the opposite EUR leg on the same timestamp supplies the exact fiat amount.
Pre-2014 exports carry USD legs and fills, converted to EUR through the
bundled ECB history. Unknown BTC movements stay visible as warnings instead of
being guessed.

CSV shape (UNVERIFIED against a live export; designed for easy correction)::

    Timestamp,Transaction Type,Asset,Quantity Transacted,Spot Price Currency,
    Spot Price at Transaction,Subtotal,Total (inclusive of fees),Fees,Notes

Buy/Sell rows for BTC become trades; Send/Receive become cashflow records;
everything else (rewards, conversions involving no BTC) is skipped.
"""

from __future__ import annotations

import csv
import datetime
import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from utxoproof.exchange import ExchangeTx
from utxoproof.price_overrides import PriceOverride, override_for

EXCHANGE = "coinbase"
PriceAt = Callable[[datetime.date], Decimal]
FiatRateAt = Callable[[str, datetime.date], Decimal]
FIAT_ASSETS = frozenset({"EUR", "USD"})

_ALIASES = {
    "time": ["Timestamp", "timestamp", "Time", "Date"],
    "type": ["Transaction Type", "Type", "type"],
    "asset": ["Asset", "asset", "Currency"],
    "quantity": ["Quantity Transacted", "Quantity", "Amount", "quantity"],
    "currency": ["Spot Price Currency", "Currency"],
    "price": ["Spot Price at Transaction", "Price", "Spot Price"],
    "fees": ["Fees", "Fees and/or Spread", "Fee", "fees"],
    "notes": ["Notes", "notes", "Details"],
}

BTC_ASSETS = {"BTC", "XBT"}
BUY_TYPES = {"buy"}
SELL_TYPES = {"sell"}
WITHDRAWAL_TYPES = {"send"}
DEPOSIT_TYPES = {"receive"}

JsonDict = dict[str, object]


@dataclass
class _LedgerRow:
    """A normalised row from a Coinbase transaction-history section."""

    section: str
    index: int
    date: datetime.date
    timestamp: datetime.datetime | None
    kind: str
    asset: str
    amount: Decimal
    price: Decimal
    quote_amount: Decimal
    quote_currency: str
    fee_amount: Decimal
    fee_currency: str
    refid: str
    trade_id: str
    link_id: str
    txid: str
    address: str
    profile: str
    status: str
    details: str


@dataclass
class _FiatLeg:
    """The opposite fiat leg of a trade, normalised to EUR."""

    currency: str
    amount: Decimal
    eur_amount: Decimal
    eur_per_unit: Decimal
    price: Decimal
    match: str = "same timestamp"


def _pick(row: dict[str, str], names: list[str]) -> str:
    for name in names:
        if name in row and row[name] not in (None, ""):
            return str(row[name])
    return ""


def _parse_time(value: str) -> datetime.date:
    value = value.strip().rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(value[:19], fmt).date()  # noqa: DTZ007
        except ValueError:
            continue
    raise ValueError(f"Unparseable Coinbase timestamp: {value!r}")


def parse_coinbase_csv(path: str | Path) -> list[ExchangeTx]:
    """Parse a Coinbase transaction-history CSV into BTC records."""
    path = Path(path)
    txs: list[ExchangeTx] = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for index, row in enumerate(csv.DictReader(f)):
            tx = _parse_row(index, row, str(path))
            if tx is not None:
                txs.append(tx)
    txs.sort(key=lambda tx: (tx.date.isoformat(), tx.refid))
    return txs


def _parse_row(index: int, row: dict[str, str], filename: str) -> ExchangeTx | None:
    if _pick(row, _ALIASES["asset"]).strip().upper() not in BTC_ASSETS:
        return None
    kind_raw = _pick(row, _ALIASES["type"]).strip().lower()
    if kind_raw in BUY_TYPES:
        kind = "BUY"
    elif kind_raw in SELL_TYPES:
        kind = "SELL"
    elif kind_raw in WITHDRAWAL_TYPES:
        kind = "WITHDRAWAL"
    elif kind_raw in DEPOSIT_TYPES:
        kind = "DEPOSIT"
    else:
        return None
    date = _parse_time(_pick(row, _ALIASES["time"]))
    btc = abs(Decimal(_pick(row, _ALIASES["quantity"]) or "0"))
    if btc == 0:
        return None
    price = Decimal(_pick(row, _ALIASES["price"]) or "0")
    fee = abs(Decimal(_pick(row, _ALIASES["fees"]) or "0"))
    refid = f"coinbase-{index}"
    return ExchangeTx(
        date,
        kind,
        btc,
        price,
        fee,
        refid,
        exchange=EXCHANGE,
        source_label=f"Coinbase {kind_raw} {btc} BTC",
        source_evidence=f"{filename}:row:{index}",
    )


# ---------------------------------------------------------------------------
# Legacy Financial Data JSON
# ---------------------------------------------------------------------------


def _norm_key(value: object) -> str:
    return "".join(character for character in str(value).lower() if character.isalnum())


def _json_dict(value: object) -> JsonDict | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _json_pick(row: JsonDict, *names: str) -> object | None:
    wanted = {_norm_key(name) for name in names}
    for key, value in row.items():
        if _norm_key(key) in wanted and value not in (None, ""):
            return value
    return None


def _text(value: object | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.replace("\u00a0", " ").split())
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    return ""


def _json_decimal(value: object | None, what: str, where: str) -> Decimal:
    text = _text(value).replace(" ", "")
    if not text:
        return Decimal("0")
    for token in ("BTC", "XBT", "EUR", "USD", "€", "$"):
        text = text.replace(token, "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{where}: unparseable {what}: {value!r}") from exc


def _json_time(value: object | None, where: str) -> tuple[datetime.date, datetime.datetime | None]:
    text = _text(value)
    if not text:
        raise ValueError(f"{where}: missing timestamp")
    # Coinbase exports commonly append a literal " UTC" instead of an ISO
    # offset. Also normalise the Unicode spaces that Java locale output uses.
    if text.upper().endswith(" UTC"):
        text = text[:-4] + "+00:00"
    iso = text.replace(" ", "T", 1).replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%m/%d/%Y %H:%M:%S",
            "%m/%d/%Y",
        ):
            try:
                parsed = datetime.datetime.strptime(text, fmt)  # noqa: DTZ007
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(f"{where}: unparseable timestamp {value!r}")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(datetime.UTC).replace(tzinfo=None)
    if ":" not in text:
        return parsed.date(), None
    return parsed.date(), parsed


def _json_parts(value: str) -> list[str]:
    return [part for part in re.split(r"[-/_: ]+", value.upper()) if part]


def _json_asset(row: JsonDict) -> str:
    raw = _text(
        _json_pick(
            row,
            "Asset",
            "Account_currency",
            "Account currency",
            "Size unit",
            "Base currency",
            "Symbol",
        )
    ).upper()
    if raw in ("BTC", "XBT", "BITCOIN"):
        return "BTC"
    if raw:
        return raw
    product = _text(_json_pick(row, "Product", "Market", "Pair", "Product ID", "Product Id"))
    parts = _json_parts(product)
    if any(part in ("BTC", "XBT") for part in parts):
        return "BTC"
    return ""


def _json_quote(row: JsonDict, asset: str) -> str:
    raw = _text(
        _json_pick(
            row,
            "Spot Price Currency",
            "Price Currency",
            "Quote currency",
            "Quote Currency",
            "Fiat currency",
            "Fiat Currency",
        )
    ).upper()
    if raw:
        return "BTC" if raw == "XBT" else raw
    currency = _text(_json_pick(row, "Currency")).upper()
    if currency and currency != asset:
        return "BTC" if currency == "XBT" else currency
    product = _text(_json_pick(row, "Product", "Market", "Pair", "Product ID", "Product Id"))
    parts = _json_parts(product)
    if len(parts) > 1:
        if parts[0] in ("BTC", "XBT"):
            return "BTC" if parts[1] == "XBT" else parts[1]
        if parts[-1] in ("BTC", "XBT"):
            return "BTC" if parts[0] == "XBT" else parts[0]
    # Belgian/Coinbase Europe exports are EUR by default. A non-EUR market is
    # rejected when the row is turned into a trade rather than silently
    # treating USD as EUR.
    return "EUR"


def _json_kind(value: object | None) -> str:
    text = _text(value).lower()
    if not text:
        return ""
    if "buy" in text:
        return "BUY"
    if "sell" in text:
        return "SELL"
    if "withdraw" in text or text.startswith("send") or text.startswith("sent"):
        return "WITHDRAWAL"
    if "deposit" in text or text.startswith("receive"):
        return "DEPOSIT"
    if "transfer" in text:
        return "TRANSFER"
    if text == "match" or text.endswith("_match"):
        # Coinbase Pro ledger rows label every trade leg "match" (OTC/RFQ
        # matches included). The BTC leg's sign says whether it was bought or
        # sold; the EUR leg supplies price. "match_conversion" is a fiat or
        # stablecoin conversion, not a BTC trade, so it stays unknown.
        return "MATCH"
    return ""


def _json_fee_parts(row: JsonDict, where: str) -> tuple[Decimal, str]:
    """Fee amount and its currency; an empty currency means the trade quote."""
    raw = _json_pick(row, "Fees", "Fee", "Fees and/or Spread", "Fee amount", "Fee Amount")
    fee_currency = _text(
        _json_pick(row, "Fee currency", "Fee Currency", "Fee unit", "Fee Unit")
    ).upper()
    if fee_currency == "XBT":
        fee_currency = "BTC"
    if not fee_currency:
        text = _text(raw).upper()
        if "BTC" in text or "XBT" in text:
            fee_currency = "BTC"
    return abs(_json_decimal(raw, "fee", where)), fee_currency


def _fiat_rate(
    currency: str,
    day: datetime.date,
    fiat_eur: FiatRateAt | None,
    where: str,
) -> Decimal:
    """EUR-per-unit rate for a supported fiat currency."""
    currency = currency.upper()
    if currency == "EUR":
        return Decimal("1")
    if currency not in FIAT_ASSETS:
        raise ValueError(f"{where}: unsupported fiat currency {currency}")
    if fiat_eur is None:
        raise ValueError(f"{where}: {currency} amount needs the bundled {currency}/EUR history")
    rate = fiat_eur(currency, day)
    if rate <= 0:
        raise ValueError(f"{where}: invalid {currency}/EUR rate {rate}")
    return rate


def _fee_eur(
    amount: Decimal,
    currency: str,
    eur_price: Decimal,
    day: datetime.date,
    fiat_eur: FiatRateAt | None,
    where: str,
) -> Decimal:
    """Value a fee in EUR; BTC fees use the trade's EUR unit price."""
    if amount == 0:
        return Decimal("0")
    currency = currency.upper()
    if currency in ("BTC", "XBT"):
        return amount * eur_price
    rate = _fiat_rate(currency or "EUR", day, fiat_eur, where)
    return amount * rate


def _json_trade_id(row: JsonDict) -> str:
    return _text(_json_pick(row, "Trade ID", "Trade Id", "trade_id"))


def _json_link_id(row: JsonDict) -> str:
    """Trade/order/transfer id shared by the two ledger legs of one event."""
    return _text(
        _json_pick(
            row,
            "Trade ID",
            "Trade Id",
            "trade_id",
            "Order ID",
            "Order Id",
            "OrderID",
            "Transfer ID",
            "Transfer Id",
            "transfer_id",
        )
    ).lower()


def _json_refid(row: JsonDict, section: str, index: int) -> str:
    raw = _text(
        _json_pick(
            row,
            "Trade ID",
            "Trade Id",
            "trade_id",
            "Order ID",
            "Order Id",
            "OrderID",
            "ID",
            "Id",
        )
    )
    if raw:
        return raw if raw.lower().startswith("coinbase") else f"coinbase-{raw}"
    slug = re.sub(r"[^a-z0-9]+", "-", section.lower()).strip("-") or "row"
    return f"coinbase-{slug}-{index + 1}"


def _json_where(path: Path, section: str, index: int) -> str:
    return f"{path.name}:{section or 'row'}:row:{index + 1}"


def _json_section_mode(section: str) -> str:
    text = section.lower()
    if "fill" in text or "trade history" in text or text.endswith("trades"):
        return "fill"
    return "transaction"


def _looks_like_fill(row: JsonDict, mode: str) -> bool:
    side = _text(_json_pick(row, "Side", "Direction", "Action"))
    if not side:
        return False
    size = _json_pick(row, "Size", "Quantity", "Amount", "Quantity Transacted")
    value = _json_pick(row, "Price", "Total", "Cost", "Subtotal")
    if not size or not value:
        return False
    if mode == "fill":
        return True
    return _json_pick(row, "Type", "Transaction Type", "Account_currency") is None


def _looks_like_ledger(row: JsonDict) -> bool:
    return bool(
        _json_pick(row, "Time", "Timestamp", "Date", "Created at", "Created At")
        and _json_pick(row, "Amount", "Quantity", "Quantity Transacted")
        and _json_pick(row, "Type", "Transaction Type", "Account_currency")
    )


def _iter_json_rows(value: object) -> Iterator[tuple[str, int, JsonDict]]:
    """Yield ``(section, index, row)`` for every list of objects in the export.

    The exact section names drift between export vintages, so sections are
    discovered structurally. Bank-account rows simply fail the later shape
    checks and are ignored.
    """
    if isinstance(value, dict):
        for raw_key, child in value.items():
            key = str(raw_key)
            rows = _json_dict(child)
            if isinstance(child, list):
                for index, item in enumerate(child):
                    row = _json_dict(item)
                    if row is not None:
                        yield key, index, row
            elif rows is not None:
                yield from _iter_json_rows(rows)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            row = _json_dict(item)
            if row is not None:
                yield "transactions", index, row


def _parse_fill_row(
    row: JsonDict,
    section: str,
    index: int,
    path: Path,
    fiat_eur: FiatRateAt | None,
) -> ExchangeTx | None:
    where = _json_where(path, section, index)
    asset = _json_asset(row)
    if asset != "BTC":
        return None
    kind = _json_kind(_json_pick(row, "Side", "Direction", "Action", "Type"))
    if kind not in ("BUY", "SELL"):
        return None
    btc = abs(
        _json_decimal(
            _json_pick(row, "Size", "Quantity", "Amount", "Quantity Transacted"),
            "BTC amount",
            where,
        )
    )
    if btc == 0:
        return None
    quote = _json_quote(row, asset)
    if quote not in FIAT_ASSETS:
        raise ValueError(f"{where}: only EUR/USD markets are supported (got {quote})")
    date = _json_time(
        _json_pick(row, "Created at", "Created At", "Time", "Timestamp", "Date"), where
    )[0]
    rate = _fiat_rate(quote, date, fiat_eur, where)
    quote_amount = abs(_json_decimal(_json_pick(row, "Total", "Cost", "Subtotal"), "total", where))
    price = abs(_json_decimal(_json_pick(row, "Price", "Unit Price", "Spot Price"), "price", where))
    if price == 0 and quote_amount > 0:
        price = quote_amount / btc
    if price == 0:
        raise ValueError(f"{where}: {kind} {btc} BTC has no price")
    if quote_amount == 0:
        quote_amount = btc * price
    fee_amount, fee_currency = _json_fee_parts(row, where)
    fee = _fee_eur(
        fee_amount,
        fee_currency or quote,
        price * rate,
        date,
        fiat_eur,
        where,
    )
    refid = _json_refid(row, section, index)
    status = _text(_json_pick(row, "Status", "State"))
    details = ""
    if quote != "EUR":
        details = f"USD {quote_amount} converted at {rate} EUR/USD"
    return ExchangeTx(
        date,
        kind,
        btc,
        price * rate,
        fee,
        refid,
        exchange=EXCHANGE,
        source_label=f"Coinbase {kind.lower()} {btc} BTC ({section})",
        source_evidence=f"{path.name}:{section}:row:{index + 1}",
        trade_refs=(refid,),
        market=f"BTC/{quote}",
        quote_currency="EUR",
        quote_amount=quote_amount * rate,
        has_fiat_leg=True,
        status=status,
        details=details,
    )


def _parse_ledger_row(row: JsonDict, section: str, index: int, path: Path) -> _LedgerRow | None:
    where = _json_where(path, section, index)
    asset = _json_asset(row)
    if asset != "BTC" and asset not in FIAT_ASSETS:
        return None
    kind = _json_kind(_json_pick(row, "Type", "Transaction Type", "Side", "Direction"))
    if not kind:
        amount = _json_decimal(_json_pick(row, "Amount", "Quantity"), "amount", where)
        if asset == "BTC" and amount != 0:
            date, _timestamp = _json_time(
                _json_pick(row, "Time", "Timestamp", "Date", "Created at", "Created At"), where
            )
            return _LedgerRow(
                section=section,
                index=index,
                date=date,
                timestamp=None,
                kind="",
                asset=asset,
                amount=amount,
                price=Decimal("0"),
                quote_amount=Decimal("0"),
                quote_currency="EUR",
                fee_amount=Decimal("0"),
                fee_currency="",
                refid=_json_refid(row, section, index),
                trade_id=_json_trade_id(row),
                link_id=_json_link_id(row),
                txid="",
                address="",
                profile=_text(_json_pick(row, "Profile_name", "Profile name", "Profile")),
                status="",
                details="",
            )
        return None
    date, timestamp = _json_time(
        _json_pick(row, "Time", "Timestamp", "Date", "Created at", "Created At"), where
    )
    amount = _json_decimal(
        _json_pick(row, "Amount", "Quantity", "Quantity Transacted"), "amount", where
    )
    if amount == 0:
        return None
    price = abs(
        _json_decimal(
            _json_pick(
                row,
                "Price",
                "Unit Price",
                "Price Per Unit",
                "Spot Price",
                "Spot Price at Transaction",
            ),
            "price",
            where,
        )
    )
    quote = _json_quote(row, asset)
    quote_amount = abs(
        _json_decimal(
            _json_pick(
                row,
                "Subtotal",
                "Total",
                "Cost",
                "Total (inclusive of fees)",
                "Total (inclusive of fees and/or spread)",
                "Fiat Amount",
                "Native Amount",
            ),
            "quote amount",
            where,
        )
    )
    fee_amount, fee_currency = _json_fee_parts(row, where)
    return _LedgerRow(
        section=section,
        index=index,
        date=date,
        timestamp=timestamp,
        kind=kind,
        asset=asset,
        amount=amount,
        price=price,
        quote_amount=quote_amount,
        quote_currency=quote,
        fee_amount=fee_amount,
        fee_currency=fee_currency,
        refid=_json_refid(row, section, index),
        trade_id=_json_trade_id(row),
        link_id=_json_link_id(row),
        txid=_text(
            _json_pick(
                row,
                "Transaction ID",
                "Transaction Id",
                "Tx ID",
                "TxId",
                "Hash",
                "TxHash",
            )
        ),
        address=_text(_json_pick(row, "Address", "To", "From")),
        profile=_text(_json_pick(row, "Profile_name", "Profile name", "Profile")),
        status=_text(_json_pick(row, "Status", "State")),
        details=_text(_json_pick(row, "Details", "Notes", "Memo")),
    )


def _duplicate_of_fill(
    row: _LedgerRow,
    fills: list[ExchangeTx],
    kind: str,
    fiat_eur: FiatRateAt | None,
    where: str,
) -> bool:
    """True when a ledger trade is the same event as a parsed fill row.

    The old export can carry one trade twice (a fill section plus a transaction
    ledger). A shared trade id is decisive; otherwise a same-day, same-side,
    same-size row is only treated as a duplicate when its stated price agrees
    with the fill (or is absent). Two genuinely separate trades keep their own
    rows. Prices are compared in EUR because a legacy USD row and its fill reach
    the parser in the same currency.
    """
    if row.trade_id:
        wanted = {row.trade_id.lower(), f"coinbase-{row.trade_id.lower()}"}
        if any(fill.refid.lower() in wanted for fill in fills):
            return True
    for fill in fills:
        if fill.date != row.date or fill.kind != kind or fill.btc != abs(row.amount):
            continue
        if not row.price:
            return True
        if row.quote_currency not in FIAT_ASSETS:
            continue
        row_price_eur = row.price * _fiat_rate(row.quote_currency, row.date, fiat_eur, where)
        if row_price_eur != fill.eur_per_btc:
            continue
        return True
    return False


def _fiat_leg_candidates(row: _LedgerRow, ledger_rows: list[_LedgerRow]) -> list[_LedgerRow]:
    """Opposite-sign fiat rows that could be the counter-leg of ``row``."""
    candidates: list[_LedgerRow] = []
    for other in ledger_rows:
        if other is row or other.amount == 0:
            continue
        if other.asset not in FIAT_ASSETS:
            continue
        if row.profile and other.profile and row.profile != other.profile:
            continue
        # Only a trade leg can explain a BTC trade; fee/convert rows with an
        # unknown type share the timestamp but are not a fiat counter-leg.
        if other.kind not in ("BUY", "SELL", "MATCH"):
            continue
        if other.amount * row.amount >= 0:
            continue
        candidates.append(other)
    return candidates


def _same_day_fiat_rows(row: _LedgerRow, ledger_rows: list[_LedgerRow]) -> list[_LedgerRow]:
    """Fiat rows on the trade date, including ones that cannot be paired."""
    return [
        other
        for other in ledger_rows
        if other is not row
        and other.asset in FIAT_ASSETS
        and other.amount != 0
        and other.date == row.date
    ]


def _paired_fiat_leg(
    row: _LedgerRow,
    ledger_rows: list[_LedgerRow],
    fiat_eur: FiatRateAt | None,
    where: str,
) -> _FiatLeg | None:
    """Find the opposite fiat leg and normalise its amount to EUR.

    Coinbase's fiat-side label is not authoritative (a sale can appear as
    ``Sell`` on BTC and ``Buy`` on the fiat account), so pairing uses the same
    timestamp, opposite sign and a unique candidate. A shared trade/order id is
    stronger than the timestamp; exports that split the two legs into different
    sections sometimes shift one timestamp, so the same calendar day is the
    last conservative fallback. Pre-2014 Coinbase sold BTC for USD; that leg is
    converted with the bundled ECB history.
    """
    candidates = _fiat_leg_candidates(row, ledger_rows)
    if not candidates:
        return None

    tiers: list[tuple[str, list[_LedgerRow]]] = []
    if row.link_id:
        tiers.append(
            (
                "same trade id",
                [other for other in candidates if other.link_id == row.link_id],
            )
        )
    if row.timestamp is not None:
        tiers.append(
            (
                "same timestamp",
                [other for other in candidates if other.timestamp == row.timestamp],
            )
        )
    tiers.append(("same date", [other for other in candidates if other.date == row.date]))
    for match, tier in tiers:
        if len(tier) != 1:
            continue
        other = tier[0]
        amount = abs(other.amount)
        rate = _fiat_rate(other.asset, other.date, fiat_eur, where)
        eur_amount = amount * rate
        # Cents are the meaningful precision for the unit price; the EUR amount
        # keeps its exact converted value for cashflow and bank matching.
        price = (eur_amount / abs(row.amount)).quantize(Decimal("0.01"))
        return _FiatLeg(other.asset, amount, eur_amount, rate, price, match)
    return None


def _ledger_to_tx(
    row: _LedgerRow,
    ledger_rows: list[_LedgerRow],
    fills: list[ExchangeTx],
    price_at: PriceAt | None,
    fiat_eur: FiatRateAt | None,
    overrides: Mapping[str, PriceOverride] | None,
    path: Path,
    warnings: list[str],
) -> ExchangeTx | None:
    where = _json_where(path, row.section, row.index)
    if row.asset != "BTC":
        return None
    btc = abs(row.amount)
    if btc == 0:
        return None
    if not row.kind:
        warnings.append(f"{where}: skipped BTC movement of {btc} BTC with unknown type")
        return None
    kind = row.kind
    if kind == "MATCH":
        kind = "BUY" if row.amount > 0 else "SELL"
    if kind in ("BUY", "SELL"):
        if _duplicate_of_fill(row, fills, kind, fiat_eur, where):
            return None
        market_currency = row.quote_currency
        if market_currency not in FIAT_ASSETS:
            raise ValueError(f"{where}: only EUR/USD markets are supported (got {market_currency})")
        price = row.price
        fee_currency = row.fee_currency or market_currency
        paired: _FiatLeg | None = None
        converted: _FiatLeg | None = None
        row_total = Decimal("0")
        pricing = "stated price"
        override = override_for(overrides, where)
        if override is not None:
            if override.eur_amount is not None:
                row_total = override.eur_amount
                price = row_total / btc
            else:
                if override.eur_per_btc is None:
                    raise ValueError(f"{where}: price override has no eur_per_btc")
                price = override.eur_per_btc
            market_currency = "EUR"
            fee_currency = row.fee_currency or "EUR"
            pricing = "user-supplied price override"
        elif price == 0:
            paired = _paired_fiat_leg(row, ledger_rows, fiat_eur, where)
            if paired is not None:
                price = paired.price
                market_currency = paired.currency
                fee_currency = row.fee_currency or paired.currency
                if paired.currency == "EUR":
                    pricing = "price implied by paired fiat row"
                else:
                    pricing = f"price implied by paired {paired.currency} row"
                    converted = paired
                if paired.match != "same timestamp":
                    pricing = f"{pricing} ({paired.match})"
            elif row.quote_amount > 0:
                row_total = row.quote_amount
                price = row_total / btc
                pricing = "price implied by stated row total"
            elif price_at is not None:
                price = price_at(row.date)
                market_currency = "EUR"
                pricing = f"bundled BTC/EUR close {price}"
                fiat_candidates = _fiat_leg_candidates(row, ledger_rows)
                if fiat_candidates:
                    note = f"{len(fiat_candidates)} opposite fiat ledger row(s) but no unique match"
                else:
                    nearby = _same_day_fiat_rows(row, ledger_rows)
                    if nearby:
                        note = (
                            f"{len(nearby)} fiat ledger row(s) on the same day "
                            "but none is an eligible counter-leg"
                        )
                    else:
                        note = "no opposite fiat ledger row"
                warnings.append(
                    f"{where}: no stated price for {kind} {btc} BTC; "
                    f"valued at {price} EUR/BTC from bundled history ({note}). "
                    f"Add a price_overrides.csv row for '{where}' with the actual "
                    "gross EUR amount to replace it"
                )
            else:
                raise ValueError(
                    f"{where}: {kind} {btc} BTC on {row.date.isoformat()} has no price; "
                    "include a fill/trade section or pass bundled price history"
                )
        if paired is not None:
            quote_amount = paired.eur_amount
        elif override is not None:
            quote_amount = row_total if row_total > 0 else btc * price
        else:
            if row_total > 0:
                quote_amount = row_total
            elif row.price > 0:
                quote_amount = row.quote_amount or btc * price
            else:
                quote_amount = btc * price
            if market_currency == "USD":
                rate = _fiat_rate("USD", row.date, fiat_eur, where)
                original_amount = quote_amount
                price = price * rate
                quote_amount = original_amount * rate
                converted = _FiatLeg("USD", original_amount, quote_amount, rate, price)
                pricing = "stated USD price" if row.price > 0 else "USD row total converted to EUR"
        fee = _fee_eur(row.fee_amount, fee_currency, price, row.date, fiat_eur, where)
        details = [pricing]
        if row.kind == "MATCH":
            details.append("Coinbase Pro match ledger row")
        if converted is not None:
            details.append(
                f"{converted.currency} {converted.amount} converted at "
                f"{converted.eur_per_unit} EUR/{converted.currency}"
            )
        if row.profile:
            details.append(f"profile {row.profile}")
        if row.details:
            details.append(row.details)
        return ExchangeTx(
            row.date,
            kind,
            btc,
            price,
            fee,
            row.refid,
            exchange=EXCHANGE,
            source_label=f"Coinbase {kind.lower()} {btc} BTC ({row.section})",
            source_evidence=f"{path.name}:{row.section}:row:{row.index + 1}",
            trade_refs=(row.refid,),
            market=f"BTC/{market_currency}",
            quote_currency="EUR",
            quote_amount=quote_amount,
            has_fiat_leg=True,
            status=row.status,
            details="; ".join(details),
        )
    if row.kind in ("DEPOSIT", "WITHDRAWAL", "TRANSFER"):
        kind = row.kind
        if kind == "TRANSFER":
            kind = "DEPOSIT" if row.amount > 0 else "WITHDRAWAL"
        details = [f"Coinbase {row.kind.lower()}"]
        if row.profile:
            details.append(f"profile {row.profile}")
        if row.details:
            details.append(row.details)
        return ExchangeTx(
            row.date,
            kind,
            btc,
            Decimal("0"),
            Decimal("0"),
            row.refid,
            exchange=EXCHANGE,
            source_type="transfer",
            source_label=f"Coinbase {kind.lower()} {btc} BTC",
            source_evidence=f"{path.name}:{row.section}:row:{row.index + 1}",
            txid=row.txid,
            address=row.address,
            details="; ".join(details),
        )
    warnings.append(f"{where}: skipped BTC {row.kind.lower()} movement of {btc} BTC")
    return None


def parse_coinbase_json(
    path: str | Path,
    btc_eur: PriceAt | None = None,
    fiat_eur: FiatRateAt | None = None,
    overrides: Mapping[str, PriceOverride] | None = None,
) -> tuple[list[ExchangeTx], list[str]]:
    """Parse an old Coinbase ``Financial Data`` JSON export.

    Transaction-history ledger rows are paired with their fiat leg when the
    export has no explicit fill price. EUR legs are used directly; pre-2014
    USD legs are converted with the supplied ``fiat_eur`` lookup. A separate
    fill/trade section always wins over an equivalent ledger row. Unknown BTC
    movements produce warnings rather than invented trades. ``overrides`` maps
    an exact source-row reference to a user-supplied EUR price and takes
    precedence over every inferred price.
    """
    path = Path(path)
    try:
        with open(path, encoding="utf-8-sig") as handle:
            data: object = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid Coinbase JSON export: {exc}") from exc
    fills: list[ExchangeTx] = []
    ledger_rows: list[_LedgerRow] = []
    for section, index, row in _iter_json_rows(data):
        if "balance" in section.lower():
            # Snapshot sections are not movements and must not become cashflows.
            continue
        mode = _json_section_mode(section)
        tx = None
        if _looks_like_fill(row, mode):
            tx = _parse_fill_row(row, section, index, path, fiat_eur)
        if tx is not None:
            fills.append(tx)
        elif _looks_like_ledger(row):
            parsed = _parse_ledger_row(row, section, index, path)
            if parsed is not None:
                ledger_rows.append(parsed)
    warnings: list[str] = []
    txs: list[ExchangeTx] = list(fills)
    seen_transfers: set[tuple[datetime.date, str, Decimal, str]] = set()
    for ledger_row in ledger_rows:
        tx = _ledger_to_tx(
            ledger_row,
            ledger_rows,
            fills,
            btc_eur,
            fiat_eur,
            overrides,
            path,
            warnings,
        )
        if tx is None:
            continue
        if tx.kind in ("DEPOSIT", "WITHDRAWAL"):
            key = (tx.date, tx.kind, tx.btc, tx.txid)
            if key in seen_transfers:
                continue
            seen_transfers.add(key)
        txs.append(tx)
    txs.sort(key=lambda tx: (tx.date.isoformat(), tx.refid))
    return txs, warnings


def parse_coinbase_file(
    path: str | Path,
    btc_eur: PriceAt | None = None,
    fiat_eur: FiatRateAt | None = None,
    overrides: Mapping[str, PriceOverride] | None = None,
) -> tuple[list[ExchangeTx], list[str]]:
    """Auto-detect the retail CSV or the old Financial Data JSON export."""
    path = Path(path)
    try:
        with open(path, encoding="utf-8-sig") as handle:
            prefix = handle.read(4096).lstrip()
    except UnicodeDecodeError:
        prefix = ""
    if path.suffix.lower() == ".json" or prefix.startswith(("{", "[")):
        return parse_coinbase_json(path, btc_eur=btc_eur, fiat_eur=fiat_eur, overrides=overrides)
    return parse_coinbase_csv(path), []
