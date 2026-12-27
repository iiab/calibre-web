import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from cps import ub


def test_read_book_migration_removes_duplicates_and_enforces_uniqueness(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    ub.Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO book_read_link (book_id, user_id, read_status, times_started_reading) "
            "VALUES (7, 3, 0, 0)"
        ))
        connection.execute(text(
            "INSERT INTO book_read_link (book_id, user_id, read_status, times_started_reading) "
            "VALUES (7, 3, 1, 0)"
        ))

    ub.migrate_read_book_table(engine)

    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT COUNT(*) FROM book_read_link WHERE book_id = 7 AND user_id = 3"
        )).scalar_one() == 1

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO book_read_link (book_id, user_id, read_status, times_started_reading) "
                "VALUES (7, 3, 0, 0)"
            ))
