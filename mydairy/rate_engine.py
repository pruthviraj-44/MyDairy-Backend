"""Cumulative step-slab Fat x SNF rate engine.

Rate(fat, snf) = base_price + cumulative_fat_steps + cumulative_snf_steps
Each 0.1 step above the base anchor adds its slab's increment onto the
previous running price (Previous Rate + Current Increment).
Values above max are capped; values below the base anchor are rejected.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class Slab:
    upto: float
    increment: float


def _default_fat_slabs() -> list[Slab]:
    return [Slab(4.2, 0.40), Slab(5.5, 0.30), Slab(7.0, 0.20)]


def _default_snf_slabs() -> list[Slab]:
    return [Slab(8.5, 0.20), Slab(9.5, 0.10)]


@dataclass
class RateConfig:
    base_fat: float = 3.0
    base_snf: float = 8.0
    base_price: float = 25.0
    max_fat: float = 7.0
    max_snf: float = 9.5
    fat_slabs: list[Slab] = field(default_factory=_default_fat_slabs)
    snf_slabs: list[Slab] = field(default_factory=_default_snf_slabs)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "RateConfig":
        d = dict(d)
        d["fat_slabs"] = [Slab(**s) for s in d.get("fat_slabs", [])]
        d["snf_slabs"] = [Slab(**s) for s in d.get("snf_slabs", [])]
        return cls(**d)


def _tenths(x: float) -> int:
    return int(round(float(x) * 10))


class RateEngine:
    def __init__(self, config: RateConfig | None = None):
        self.config = config or RateConfig()

    @staticmethod
    def _increment(slabs: list[Slab], tenth: int) -> float:
        for s in sorted(slabs, key=lambda s: s.upto):
            if tenth <= _tenths(s.upto):
                return s.increment
        return 0.0  # beyond last slab: capped

    def _cumulative(self, base: float, top: float, slabs: list[Slab]) -> list[float]:
        """Running additions for every 0.1 step from base to top (index 0 = base)."""
        out, running = [0.0], 0.0
        for t in range(_tenths(base) + 1, _tenths(top) + 1):
            running += self._increment(slabs, t)
            out.append(running)
        return out

    def rate(self, fat: float, snf: float) -> float:
        c = self.config
        ft, st = _tenths(fat), _tenths(snf)
        if ft < _tenths(c.base_fat) or st < _tenths(c.base_snf):
            raise ValueError(f"Below base quality ({c.base_fat} fat / {c.base_snf} SNF)")
        ft, st = min(ft, _tenths(c.max_fat)), min(st, _tenths(c.max_snf))
        fat_cum = self._cumulative(c.base_fat, ft / 10, c.fat_slabs)[-1]
        snf_cum = self._cumulative(c.base_snf, st / 10, c.snf_slabs)[-1]
        return round(c.base_price + fat_cum + snf_cum, 2)

    def chart(self) -> dict:
        """Full Fat x SNF lookup table: {'fats': [...], 'snfs': [...], 'rows': [[rate]]}."""
        c = self.config
        fat_cum = self._cumulative(c.base_fat, c.max_fat, c.fat_slabs)
        snf_cum = self._cumulative(c.base_snf, c.max_snf, c.snf_slabs)
        fats = [round(c.base_fat + i / 10, 1) for i in range(len(fat_cum))]
        snfs = [round(c.base_snf + j / 10, 1) for j in range(len(snf_cum))]
        rows = [[round(c.base_price + f + s, 2) for s in snf_cum] for f in fat_cum]
        return {"fats": fats, "snfs": snfs, "rows": rows}
