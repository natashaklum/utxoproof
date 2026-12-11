"""KYC propagation + mixing detection (hand-crafted graph, Sec. 12)."""

import sqlite3
from decimal import Decimal

from utxoproof.kyc import (
    compute_output_kyc,
    create_sample_graph,
    detect_mixing_events,
    kyc_summary,
    propagate_graph,
    seed_source_kyc,
)


def _graph_db() -> sqlite3.Connection:
    return create_sample_graph()


def test_compute_output_kyc_pure() -> None:
    assert compute_output_kyc([(100, Decimal("1")), (100, Decimal("1"))]) == (
        "kyc",
        Decimal("1"),
    )
    assert compute_output_kyc([(100, Decimal("0"))]) == ("non_kyc", Decimal("0"))
    status, fraction = compute_output_kyc([(100000000, Decimal("1")), (100000000, Decimal("0"))])
    assert status == "mixed" and fraction == Decimal("0.5")
    assert compute_output_kyc([]) == ("unknown", Decimal("0"))
    assert compute_output_kyc([(0, Decimal("1"))]) == ("unknown", Decimal("0"))


def test_seed_and_propagate() -> None:
    db = _graph_db()
    assert seed_source_kyc(db) == 2
    assert propagate_graph(db) == 3  # C:0, C:1, D:0
    rows = dict(db.execute("SELECT txid || ':' || vout, kyc_status FROM tx_outputs").fetchall())
    assert rows == {
        "A:0": "kyc",
        "B:0": "non_kyc",
        "C:0": "mixed",
        "C:1": "mixed",
        "D:0": "mixed",
    }
    assert db.execute(
        "SELECT kyc_fraction FROM tx_outputs WHERE txid='C' AND vout=0"
    ).fetchone() == ("0.5",)


def test_mixing_detection_and_summary() -> None:
    db = _graph_db()
    seed_source_kyc(db)
    propagate_graph(db)
    events = detect_mixing_events(db)
    # C originates the mix (pure kyc + pure non-kyc); D merely spends it on.
    assert [(e["txid"], e["originating"]) for e in events] == [("C", True), ("D", False)]
    assert events[0]["kyc_inputs"] == 1 and events[0]["non_kyc_inputs"] == 1
    # Unspent: C:1 (mixed) + D:0 (mixed).
    assert kyc_summary(db) == {"kyc": 0, "non_kyc": 0, "mixed": 2, "unknown": 0}


def test_propagate_graph_handles_a_long_chain_once() -> None:
    """A deep wallet must not re-scan every unknown output on each pass."""
    from utxoproof.db import open_memory_db

    db = open_memory_db()
    depth = 400
    for index in range(depth + 1):
        db.execute(
            "INSERT INTO transactions (txid, block_time) VALUES (?, ?)",
            (f"tx{index}", f"2023-01-{index % 28 + 1:02d}"),
        )
        db.execute(
            "INSERT INTO tx_outputs (txid, vout, value_sat, source_type) VALUES (?, 0, ?, ?)",
            (
                f"tx{index}",
                100_000_000,
                "exchange_purchase" if index == 0 else None,
            ),
        )
        if index:
            db.execute(
                "INSERT INTO tx_inputs (txid, input_index, prev_txid, prev_vout) "
                "VALUES (?, 0, ?, 0)",
                (f"tx{index}", f"tx{index - 1}"),
            )
    db.commit()

    assert seed_source_kyc(db) == 1
    assert propagate_graph(db) == depth
    rows = db.execute(
        "SELECT kyc_status, kyc_fraction FROM tx_outputs WHERE txid=? AND vout=0",
        (f"tx{depth}",),
    ).fetchone()
    assert rows == ("kyc", "1")


def test_propagate_graph_waits_for_one_unknown_parent_edge() -> None:
    """Spending two outputs of one parent must not queue the child twice."""
    from utxoproof.db import open_memory_db

    db = open_memory_db()
    for txid in ("root", "parent", "child", "other", "grandchild"):
        db.execute(
            "INSERT INTO transactions (txid, block_time) VALUES (?, '2023-01-01')",
            (txid,),
        )
    db.execute(
        "INSERT INTO tx_outputs (txid, vout, value_sat, source_type) "
        "VALUES ('root', 0, 100000000, 'exchange_purchase')"
    )
    db.execute("INSERT INTO tx_outputs (txid, vout, value_sat) VALUES ('parent', 0, 60000000)")
    db.execute("INSERT INTO tx_outputs (txid, vout, value_sat) VALUES ('parent', 1, 40000000)")
    db.execute("INSERT INTO tx_outputs (txid, vout, value_sat) VALUES ('child', 0, 99000000)")
    db.execute("INSERT INTO tx_outputs (txid, vout, value_sat) VALUES ('other', 0, 100000000)")
    db.execute("INSERT INTO tx_outputs (txid, vout, value_sat) VALUES ('grandchild', 0, 190000000)")
    db.execute(
        "INSERT INTO tx_inputs (txid, input_index, prev_txid, prev_vout) VALUES "
        "('parent', 0, 'root', 0), ('child', 0, 'parent', 0), ('child', 1, 'parent', 1), "
        "('grandchild', 0, 'child', 0), ('grandchild', 1, 'other', 0)"
    )
    db.commit()

    seed_source_kyc(db)
    assert propagate_graph(db) == 3  # parent (2 outputs) + child; grandchild waits for 'other'
    rows = dict(db.execute("SELECT txid || ':' || vout, kyc_status FROM tx_outputs").fetchall())
    assert rows["parent:0"] == "kyc"
    assert rows["child:0"] == "kyc"
    assert rows["grandchild:0"] == "unknown"
