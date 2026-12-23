from flask import Flask, g

from cps.db import CalibreDB


def test_teardown_removes_session_and_disposes_its_engine():
    app = Flask(__name__)
    database = CalibreDB()

    class Engine:
        def __init__(self):
            self.disposed = False

        def dispose(self):
            self.disposed = True

    class Session:
        def __init__(self, engine):
            self.engine = engine
            self.removed = False

        def get_bind(self):
            return self.engine

        def remove(self):
            self.removed = True

    engine = Engine()
    session = Session(engine)
    with app.app_context():
        g.lib_sql = session
        database.teardown(None)

        assert "lib_sql" not in g

    assert session.removed
    assert engine.disposed
