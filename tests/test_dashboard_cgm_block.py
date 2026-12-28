"""Блок CGM дашборда: TIR из общего хелпера, точки из будущего отсечены в SQL.

date_trunc/percentile_cont в SQLite нет, поэтому сессия — подделка, которая
отвечает по тексту запроса; фильтр по времени проверяем по самому SQL.
"""

from datetime import datetime, timedelta, timezone

import dashboard_generator as dg

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Db:
    def __init__(self, points):
        self.points = points
        self.sql = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        if "LIMIT 1" in sql:
            return _Result([(self.points[-1][1], self.points[-1][0])])
        if "date_trunc" in sql:
            return _Result([])
        if "avg(value)" in sql:
            return _Result([(7.0,)])
        return _Result(self.points)


def _block():
    points = [(NOW - timedelta(minutes=120 - 5 * i), 6.0) for i in range(12)]
    points += [(NOW - timedelta(minutes=60 - 15 * i), 12.0) for i in range(4)]
    db = _Db(points)
    return dg._build_cgm_block(db, 1), db


def test_tir_weighted_by_time():
    block, _ = _block()
    assert (block["tir_pct"], block["tir_low_pct"], block["tir_high_pct"]) == (50.0, 0.0, 50.0)


def test_every_query_has_upper_time_bound():
    _, db = _block()
    assert db.sql and all("ts <= NOW() + INTERVAL '10 minutes'" in q for q in db.sql)
