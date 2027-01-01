"""Search of names typed in any alphabet: one folding rule on every connection."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, String, Table, insert, select

from pandrator.web.db.database import create_database_engine
from pandrator.web.db.text_search import casefold_text, name_contains


def test_casefold_text_folds_the_way_people_type() -> None:
    assert casefold_text("Łukasz") == casefold_text("łukasz") == "łukasz"
    assert casefold_text("Straße") == casefold_text("STRASSE") == "strasse"
    assert casefold_text("U\u0308ber") == casefold_text("Über") == "über"
    assert casefold_text("Дождь") == "дождь"
    assert casefold_text(None) is None


def test_every_pooled_connection_has_the_folding_function(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "pandrator.sqlite3")
    connections = [engine.raw_connection(), engine.raw_connection()]
    try:
        for connection in connections:
            cursor = connection.cursor()
            assert cursor.execute("SELECT casefold_text('Straße')").fetchone()[0] == "strasse"
            cursor.close()
    finally:
        for connection in connections:
            connection.close()
        engine.dispose()


def test_name_contains_matches_folded_text_and_keeps_wildcards_literal(tmp_path: Path) -> None:
    values = ("Łukasz", "Straße", "STRASSE", "Über", "50% off", "500 days", "a_b", "axb")
    engine = create_database_engine(tmp_path / "pandrator.sqlite3")
    metadata = MetaData()
    labels = Table(
        "labels",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("label", String(255)),
    )
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(insert(labels), [{"label": value} for value in values])

            def found(query: str) -> set[str]:
                statement = select(labels.c.label).where(name_contains(query, labels.c.label))
                return set(connection.execute(statement).scalars())

            assert found("łuk") == {"Łukasz"}
            assert found("ŁUK") == {"Łukasz"}
            assert found("straße") == {"Straße", "STRASSE"}
            assert found("U\u0308ber") == {"Über"}
            assert found("50%") == {"50% off"}
            assert found("a_b") == {"a_b"}
            assert found("") == set(values)
    finally:
        engine.dispose()
