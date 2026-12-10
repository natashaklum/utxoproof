"""Exchange parser tests (Sprint 8; shapes UNVERIFIED vs live exports)."""

from decimal import Decimal
from pathlib import Path

import pytest

from utxoproof.binance_csv import parse_binance_csv
from utxoproof.bisq_csv import parse_bisq_csv
from utxoproof.coinbase_csv import (
    parse_coinbase_csv,
    parse_coinbase_file,
    parse_coinbase_json,
)
from utxoproof.exchange import to_manual_csv_rows
from utxoproof.price_overrides import PriceOverride

FIXTURES = Path(__file__).parent / "fixtures"


def test_coinbase_trades_and_cashflows() -> None:
    txs = parse_coinbase_csv(FIXTURES / "coinbase_2023.csv")
    by_ref = {tx.refid: tx for tx in txs}
    assert len(txs) == 3  # ETH row skipped
    buy = by_ref["coinbase-0"]
    assert (buy.kind, buy.btc, buy.eur_per_btc, buy.fee_eur) == (
        "BUY",
        Decimal("1"),
        Decimal("20000"),
        Decimal("10"),
    )
    assert by_ref["coinbase-1"].kind == "SELL"
    assert by_ref["coinbase-3"].kind == "WITHDRAWAL"
    assert all(tx.kyc_status == "kyc" and tx.exchange == "coinbase" for tx in txs)


def test_binance_fees_and_skip() -> None:
    txs = parse_binance_csv(FIXTURES / "binance_2023.csv")
    assert len(txs) == 2  # ETH row skipped
    assert txs[0].fee_eur == Decimal("0.0005") * Decimal("22000")  # BTC-denominated
    assert txs[1].fee_eur == Decimal("6")  # EUR-denominated
    assert all(tx.exchange == "binance" for tx in txs)


def test_bisq_is_non_kyc_and_reads_real_headers(tmp_path: Path) -> None:
    from utxoproof.bisq_csv import (
        parse_bisq_trade_history,
        parse_bisq_transactions,
    )

    txs, warnings = parse_bisq_trade_history(
        FIXTURES / "bisq_2023.csv", btc_eur=lambda _day: Decimal("30000")
    )
    assert warnings == []
    assert [(tx.kind, tx.kyc_status) for tx in txs] == [
        ("BUY", "non_kyc"),
        ("SELL", "non_kyc"),
        ("SELL", "non_kyc"),  # Buy XMR == sell BTC on a crypto market
    ]
    assert txs[0].source_type == "p2p_purchase"
    assert txs[0].market == "BTC/EUR"
    assert txs[0].has_fiat_leg is True
    assert txs[2].market == "XMR/BTC"
    assert txs[2].quote_currency == "XMR"
    assert txs[2].has_fiat_leg is False

    transfers, _warnings = parse_bisq_transactions(FIXTURES / "bisq_transactions_2023.csv")
    assert [(tx.kind, tx.txid[:4]) for tx in transfers] == [
        ("DEPOSIT", "aaaa"),
        ("WITHDRAWAL", "bbbb"),
    ]
    assert transfers[0].trade_refs == ("B1",)

    bad = tmp_path / "bisq_bad.csv"
    bad.write_text(
        "Trade ID,Date/Time,Market,Price,Amount in BTC,Amount,Currency,"
        "Offer type,Status\n"
        "X,2023-01-01T00:00:00Z,EUR/BTC,28000,0.1,2800,EUR,Sideways,Completed\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="direction"):
        parse_bisq_trade_history(bad, btc_eur=lambda _day: Decimal("30000"))

    assert len(parse_bisq_csv(FIXTURES / "bisq_2023.csv")) == 3


def test_coinbase_end_to_end_gain(tmp_path: Path) -> None:
    import csv

    from utxoproof.cli import compute_details

    rows = to_manual_csv_rows(parse_coinbase_csv(FIXTURES / "coinbase_2023.csv"))
    assert len(rows) == 3  # buy, sell, withdrawal (cashflow carried, no gain)
    assert rows[-1]["side"] == "WITHDRAWAL"
    csv_path = tmp_path / "coinbase.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["date", "side", "kind", "trade_refs", "btc", "eur_per_btc", "fee_eur"],
        )
        writer.writeheader()
        writer.writerows(rows)
    result = compute_details(csv_path, 2023)
    assert result["gain_loss_eur"] == Decimal("2490")  # 12495 - (20010 / 2)


def test_coinbase_financial_data_json() -> None:
    txs, warnings = parse_coinbase_json(FIXTURES / "coinbase_financial_data.json")
    by_ref = {tx.refid: tx for tx in txs}
    assert len(txs) == 9
    assert all(tx.exchange == "coinbase" for tx in txs)

    # A retail buy without a price is valued from its paired EUR ledger row.
    paired = by_ref["coinbase-coinbase-transaction-history-1"]
    assert (paired.kind, paired.btc, paired.eur_per_btc) == (
        "BUY",
        Decimal("0.10000000"),
        Decimal("30000.00"),
    )
    assert "paired fiat row" in paired.details

    stated = by_ref["coinbase-CB-RETAIL-2"]
    assert (stated.kind, stated.btc, stated.eur_per_btc, stated.fee_eur) == (
        "BUY",
        Decimal("0.25000000"),
        Decimal("20000.00"),
        Decimal("10.00"),
    )
    assert stated.market == "BTC/EUR"
    assert stated.quote_amount == Decimal("5000.00")

    # A Pro fill keeps its execution price, fee and market metadata.
    fill = by_ref["coinbase-CB-FILL-1"]
    assert (fill.kind, fill.btc, fill.eur_per_btc, fill.fee_eur) == (
        "BUY",
        Decimal("0.02000000"),
        Decimal("25000.00"),
        Decimal("1.25"),
    )
    assert fill.market == "BTC/EUR"
    assert fill.quote_amount == Decimal("500.00")
    assert fill.trade_refs == ("coinbase-CB-FILL-1",)
    assert by_ref["coinbase-CB-FILL-2"].kind == "SELL"

    withdrawal = by_ref["coinbase-CB-RETAIL-4"]
    assert withdrawal.kind == "WITHDRAWAL"
    assert withdrawal.source_type == "transfer"
    assert withdrawal.txid.startswith("aaaa")
    assert by_ref["coinbase-CB-RETAIL-5"].kind == "DEPOSIT"
    assert by_ref["coinbase-coinbase-pro-transaction-history-1"].kind == "WITHDRAWAL"
    assert by_ref["coinbase-coinbase-pro-transaction-history-2"].kind == "DEPOSIT"

    # ETH rows, EUR legs and account balances never enter the BTC records.
    assert not any(tx.btc == Decimal("0.5") for tx in txs)
    assert warnings == [
        "coinbase_financial_data.json:Coinbase transaction history:row:7: "
        "skipped BTC movement of 0.00100000 BTC with unknown type"
    ]


def test_coinbase_pro_match_rows_are_trades(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.5", "Balance": "0.5", '
        '"Profile_name": "default", "Time": "2023-04-02 10:00:00 UTC", "Type": "match"}, '
        '{"Account_currency": "EUR", "Amount": "-15000.00", "Balance": "0", '
        '"Profile_name": "default", "Time": "2023-04-02 10:00:00 UTC", "Type": "match"}, '
        '{"Account_currency": "BTC", "Amount": "-0.1", "Balance": "0.4", '
        '"Profile_name": "default", "Time": "2023-04-03 10:00:00 UTC", "Type": "match"}, '
        '{"Account_currency": "EUR", "Amount": "3500.00", "Balance": "3500", '
        '"Profile_name": "default", "Time": "2023-04-03 10:00:00 UTC", "Type": "match"}, '
        '{"Account_currency": "ETH", "Amount": "1.5", "Balance": "1.5", '
        '"Profile_name": "default", "Time": "2023-04-03 10:00:00 UTC", "Type": "match"}'
        "]}}",
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert [(tx.kind, tx.btc, tx.eur_per_btc, tx.quote_amount) for tx in txs] == [
        ("BUY", Decimal("0.5"), Decimal("30000.00"), Decimal("15000.00")),
        ("SELL", Decimal("0.1"), Decimal("35000.00"), Decimal("3500.00")),
    ]
    assert txs[0].fiat_amount == Decimal("15000.00")
    assert "match ledger row" in txs[0].details
    assert all(tx.market == "BTC/EUR" for tx in txs)


def test_coinbase_match_conversion_is_not_a_trade(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.2", "Time": "2023-05-01 10:00:00 UTC", '
        '"Type": "match_conversion"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert txs == []
    assert warnings == [
        "financial-data.json:Coinbase Pro transaction history:row:1: "
        "skipped BTC movement of 0.2 BTC with unknown type"
    ]


def test_coinbase_usd_fiat_leg_is_converted_to_eur(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.10000000", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Sell", '
        '"Fees": "0.50", "Fee currency": "USD"}, '
        '{"Account_currency": "USD", "Amount": "12.00000000000000", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Buy"}]}}',
        encoding="utf-8",
    )

    def fiat_eur(currency: str, _day: object) -> Decimal:
        assert currency == "USD"
        return Decimal("0.75")

    txs, warnings = parse_coinbase_json(export, fiat_eur=fiat_eur)
    assert warnings == []
    assert len(txs) == 1
    tx = txs[0]
    assert (tx.kind, tx.btc, tx.eur_per_btc) == (
        "SELL",
        Decimal("0.10000000"),
        Decimal("90.00"),
    )
    assert tx.quote_currency == "EUR"
    assert tx.quote_amount == Decimal("9.000")
    assert tx.fiat_amount == Decimal("9.000")
    assert tx.fee_eur == Decimal("0.375")
    assert tx.market == "BTC/USD"
    assert "USD 12.00000000000000 converted at 0.75 EUR/USD" in tx.details


def test_coinbase_usd_fill_is_converted_with_its_fee(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-10T12:00:00Z", "Trade ID": "F-USD", '
        '"Product": "BTC-USD", "Side": "buy", "Size": "0.01", '
        '"Size unit": "BTC", "Price": "20000.00", "Total": "200.00", '
        '"Fee": "1.25", "Fee currency": "USD"}]}}',
        encoding="utf-8",
    )

    def fiat_eur(currency: str, _day: object) -> Decimal:
        assert currency == "USD"
        return Decimal("0.8")

    txs, warnings = parse_coinbase_json(export, fiat_eur=fiat_eur)
    assert warnings == []
    assert len(txs) == 1
    tx = txs[0]
    assert (tx.kind, tx.btc, tx.eur_per_btc, tx.fee_eur) == (
        "BUY",
        Decimal("0.01"),
        Decimal("16000.00"),
        Decimal("1.0000"),
    )
    assert tx.market == "BTC/USD"
    assert tx.quote_currency == "EUR"
    assert tx.quote_amount == Decimal("160.00")
    assert tx.fiat_amount == Decimal("160.00")
    assert "USD 200.00 converted at 0.8 EUR/USD" in tx.details


def test_coinbase_usd_fill_dedupes_stated_usd_ledger_row(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {'
        '"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-10T12:00:00Z", "Trade ID": "F1", '
        '"Product": "BTC-USD", "Side": "buy", "Size": "0.01", '
        '"Price": "20000.00", "Total": "200.00"}], '
        '"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.01", '
        '"Time": "2023-01-10 12:00:00 UTC", "Type": "match", '
        '"Price": "20000.00", "Spot Price Currency": "USD"}, '
        '{"Account_currency": "USD", "Amount": "-200.00", '
        '"Time": "2023-01-10 12:00:00 UTC", "Type": "match"}]}}',
        encoding="utf-8",
    )

    txs, warnings = parse_coinbase_json(export, fiat_eur=lambda _currency, _day: Decimal("0.8"))
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].kind, txs[0].eur_per_btc, txs[0].refid) == (
        "BUY",
        Decimal("16000.00"),
        "coinbase-F1",
    )


def test_coinbase_json_btc_fee_uses_paired_price(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.1", '
        '"Time": "2022-02-01 10:00:00 UTC", "Type": "Buy", '
        '"Fees": "0.001", "Fee currency": "BTC"}, '
        '{"Account_currency": "EUR", "Amount": "-3000.00", '
        '"Time": "2022-02-01 10:00:00 UTC", "Type": "Buy"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].eur_per_btc, txs[0].fee_eur) == (
        Decimal("30000.00"),
        Decimal("30.000"),
    )


def test_coinbase_json_uses_stated_row_total_when_unpaired(tmp_path: Path) -> None:
    # An unpaired SELL with no Price but a stated Total derives its unit price
    # from the total instead of falling back to bundled history.
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.1", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Sell", '
        '"Total": "10.00", "Spot Price Currency": "EUR"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert txs[0].eur_per_btc == Decimal("100.00")
    assert txs[0].quote_amount == Decimal("10.00")
    assert "stated row total" in txs[0].details


def test_coinbase_json_pairs_fiat_leg_by_trade_id(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.1", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "match", "Trade ID": "T1"}, '
        '{"Account_currency": "EUR", "Amount": "3000.00", '
        '"Time": "2023-01-01 10:00:05 UTC", "Type": "match", "Trade ID": "T1"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].kind, txs[0].eur_per_btc, txs[0].quote_amount) == (
        "SELL",
        Decimal("30000.00"),
        Decimal("3000.00"),
    )
    assert "same trade id" in txs[0].details


def test_coinbase_json_pairs_unique_fiat_leg_on_same_day(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.1", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "Buy"}, '
        '{"Account_currency": "EUR", "Amount": "-3000.00", '
        '"Time": "2023-01-01 10:05:00 UTC", "Type": "Buy"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].kind, txs[0].eur_per_btc) == ("BUY", Decimal("30000.00"))
    assert "same date" in txs[0].details


def test_coinbase_json_does_not_pair_across_profiles(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.1", "Profile_name": "one", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "Buy"}, '
        '{"Account_currency": "EUR", "Amount": "-3000.00", "Profile_name": "two", '
        '"Time": "2023-01-01 10:05:00 UTC", "Type": "Buy"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export, btc_eur=lambda _day: Decimal("28000.00"))
    assert len(txs) == 1
    assert txs[0].eur_per_btc == Decimal("28000.00")
    assert "1 fiat ledger row(s) on the same day" in warnings[0]
    assert "none is an eligible counter-leg" in warnings[0]


def test_coinbase_json_reads_total_inclusive_of_fees(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.1", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "Sell", '
        '"Total (inclusive of fees)": "10.00", "Spot Price Currency": "EUR"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert txs[0].eur_per_btc == Decimal("100.00")
    assert "stated row total" in txs[0].details


def test_coinbase_trade_id_dedupes_ledger_against_fill(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {'
        '"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-01T10:00:00Z", "Trade ID": "T1", '
        '"Product": "BTC-EUR", "Side": "buy", "Size": "0.01", '
        '"Price": "20000.00", "Total": "200.00"}], '
        '"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.01", '
        '"Time": "2023-01-01 10:00:01 UTC", "Type": "match", "Trade ID": "T1"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].refid, txs[0].eur_per_btc) == ("coinbase-T1", Decimal("20000.00"))


def test_coinbase_json_uses_price_override_for_unpaired_sell(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.1", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Sell"}]}}',
        encoding="utf-8",
    )
    source = "financial-data.json:Coinbase transaction history:row:1"
    overrides = {source: PriceOverride(source, eur_amount=Decimal("10.00"))}
    txs, warnings = parse_coinbase_json(export, overrides=overrides)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].eur_per_btc, txs[0].quote_amount) == (
        Decimal("100.00"),
        Decimal("10.00"),
    )
    assert "user-supplied price override" in txs[0].details
    assert txs[0].source_evidence == source


def test_coinbase_json_override_suppresses_only_its_row(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "-0.1", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Sell"}, '
        '{"Account_currency": "BTC", "Amount": "-0.2", '
        '"Time": "2013-07-23 10:00:00 UTC", "Type": "Sell"}]}}',
        encoding="utf-8",
    )
    source = "financial-data.json:Coinbase transaction history:row:1"
    overrides = {source: PriceOverride(source, eur_amount=Decimal("10.00"))}
    txs, warnings = parse_coinbase_json(
        export,
        btc_eur=lambda _day: Decimal("80.00"),
        overrides=overrides,
    )
    assert len(txs) == 2
    assert len(warnings) == 1
    assert "row:2" in warnings[0]
    assert "no opposite fiat ledger row" in warnings[0]


def test_coinbase_json_price_override_wins_over_stated_price(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.1", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "Buy", '
        '"Price": "20000.00", "Spot Price Currency": "EUR"}]}}',
        encoding="utf-8",
    )
    source = "financial-data.json:Coinbase transaction history:row:1"
    overrides = {source: PriceOverride(source, eur_per_btc=Decimal("25000.00"))}
    txs, warnings = parse_coinbase_json(export, overrides=overrides)
    assert warnings == []
    assert (txs[0].eur_per_btc, txs[0].quote_amount) == (
        Decimal("25000.00"),
        Decimal("2500.00"),
    )


def test_coinbase_json_converts_unpaired_usd_row_total(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.1", '
        '"Time": "2013-07-22 10:00:00 UTC", "Type": "Sell", '
        '"Total": "10.00", "Spot Price Currency": "USD"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export, fiat_eur=lambda _currency, _day: Decimal("0.8"))
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].eur_per_btc, txs[0].quote_amount, txs[0].fee_eur) == (
        Decimal("80.0"),
        Decimal("8.000"),
        Decimal("0"),
    )
    assert txs[0].market == "BTC/USD"
    assert "USD row total converted" in txs[0].details


def test_coinbase_match_dedupes_against_fill_history(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {'
        '"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-01T10:00:00Z", "Trade ID": "F1", '
        '"Product": "BTC-EUR", "Side": "buy", "Size": "0.01", '
        '"Price": "20000.00", "Total": "200.00"}], '
        '"Coinbase Pro transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.01", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "match"}, '
        '{"Account_currency": "EUR", "Amount": "-200.00", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "match"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert len(txs) == 1
    assert (txs[0].kind, txs[0].eur_per_btc, txs[0].refid) == (
        "BUY",
        Decimal("20000.00"),
        "coinbase-F1",
    )


def test_coinbase_file_sniffs_csv_and_json() -> None:
    csv_txs, csv_warnings = parse_coinbase_file(FIXTURES / "coinbase_2023.csv")
    json_txs, json_warnings = parse_coinbase_file(FIXTURES / "coinbase_financial_data.json")
    assert csv_warnings == []
    assert len(csv_txs) == 3
    assert len(json_txs) == 9
    assert json_warnings


def test_coinbase_json_keeps_same_day_trades_with_different_prices(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {'
        '"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-01T10:00:00Z", "Trade ID": "F1", '
        '"Product": "BTC-EUR", "Side": "buy", "Size": "0.01", '
        '"Price": "20000.00", "Total": "200.00"}], '
        '"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.01", '
        '"Time": "2023-01-01 10:00:00 UTC", "Type": "Buy"}, '
        '{"Account_currency": "BTC", "Amount": "0.01", '
        '"Time": "2023-01-01 18:00:00 UTC", "Type": "Buy", "Price": "21000.00"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export)
    assert warnings == []
    assert [(tx.kind, tx.eur_per_btc) for tx in txs] == [
        ("BUY", Decimal("20000.00")),
        ("BUY", Decimal("21000.00")),
    ]


def test_coinbase_json_unpriced_trade_uses_price_history(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.5", '
        '"Time": "2023-04-01 12:00:00 UTC", "Type": "Buy"}]}}',
        encoding="utf-8",
    )
    txs, warnings = parse_coinbase_json(export, btc_eur=lambda _day: Decimal("28000.00"))
    assert len(txs) == 1
    assert txs[0].eur_per_btc == Decimal("28000.00")
    assert "bundled history" in warnings[0]
    assert "28000.00 EUR/BTC" in warnings[0]

    # Without any price source the parser refuses to invent one.
    with pytest.raises(ValueError, match="has no price"):
        parse_coinbase_json(export)


def test_coinbase_json_rejects_unsupported_market(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase Pro fill history": ['
        '{"Created at": "2023-01-01T10:00:00Z", "Product": "BTC-GBP", '
        '"Side": "buy", "Size": "0.01", "Price": "20000.00"}]}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="only EUR/USD markets"):
        parse_coinbase_json(export)


def test_coinbase_json_rejects_malformed_timestamp(tmp_path: Path) -> None:
    export = tmp_path / "financial-data.json"
    export.write_text(
        '{"Financial Data": {"Coinbase transaction history": ['
        '{"Account_currency": "BTC", "Amount": "0.5", '
        '"Time": "not-a-time", "Type": "Buy"}]}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unparseable timestamp"):
        parse_coinbase_json(export)


def test_coinbase_json_cli_import(tmp_path: Path) -> None:
    import csv

    from utxoproof.cli import main

    out = tmp_path / "manual.csv"
    assert (
        main(
            [
                "import",
                "--file",
                str(FIXTURES / "coinbase_financial_data.json"),
                "--type",
                "coinbase",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    with open(out, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 9
    assert rows[0]["date"] == "2022-02-01"
    assert rows[0]["side"] == "BUY"
    assert rows[0]["eur_per_btc"] == "30000.00"
    assert any(row["side"] == "DEPOSIT" for row in rows)
    assert any(row["side"] == "WITHDRAWAL" for row in rows)
