"""Read-only Maharashtra location reference (State -> District -> Taluka -> Village).

Backed by the supplied `villages.db`. Nothing is invented: Marathi names exist only for villages,
and villages without one fall back to their English name.
"""
from __future__ import annotations

import sqlite3
from functools import lru_cache

STATE = "Maharashtra"
_T = "india_locations_master"


class LocationService:
    def __init__(self, path: str):
        self._path = path

    def _q(self, sql: str, params: tuple = ()) -> list[tuple]:
        con = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def states(self) -> list[dict]:
        return [{"name": STATE}]

    @lru_cache(maxsize=1)
    def districts(self) -> list[dict]:
        rows = self._q(f"select distinct district_code, district_name from {_T} where district_code is not null order by district_name")
        return [{"code": c, "name": n} for c, n in rows]

    @lru_cache(maxsize=64)
    def talukas(self, district_code: str) -> list[dict]:
        rows = self._q(
            f"select distinct sub_district_code, sub_district_name from {_T} where district_code = ? order by sub_district_name",
            (district_code,))
        return [{"code": c, "name": n} for c, n in rows]

    def villages(self, taluka_code: str, q: str = "", limit: int = 100, offset: int = 0) -> list[dict]:
        sql = f"select village_code, village_name, village_name_2 from {_T} where sub_district_code = ?"
        params: list = [taluka_code]
        if q.strip():
            sql += " and (village_name like ? or village_name_2 like ?)"
            params += [f"%{q.strip()}%"] * 2
        sql += " order by village_name limit ? offset ?"
        params += [limit, offset]
        return [{"code": c, "name": n, "name_mr": m or n} for c, n, m in self._q(sql, tuple(params))]

    def resolve(self, district_code: str, taluka_code: str, village_code: str) -> dict | None:
        """Validate that the three codes form a real chain and return their names."""
        rows = self._q(
            f"select district_name, sub_district_name, village_name, village_name_2 from {_T} "
            "where district_code = ? and sub_district_code = ? and village_code = ? limit 1",
            (district_code, taluka_code, village_code))
        if not rows:
            return None
        d, t, v, vm = rows[0]
        return {"district_name": d, "taluka_name": t, "village_name": v, "village_name_mr": vm or v}
