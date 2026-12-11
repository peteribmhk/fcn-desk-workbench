#!/usr/bin/env python3
"""Skew-aware worst-of FCN predictor built on QuantLib (indicative only).

Why this exists
---------------
`fcn_model.py` uses one flat vol per leg (the ATM straddle). An issuer prices the
downside put at the strike, where the vol is much higher for deep strikes. This
engine prices each leg at **its put implied vol at the strike** (read from the daily
screen's `put_iv_6m`, 50/60/70% of spot), and uses QuantLib's correlated
multi-asset path generator, so the same engine can later be swapped to Heston or
local vol inside QuantLib without changing the payoff code.

Structure priced (Asian strike-only FCN)
----------------------------------------
  * fixed coupon every month while alive,
  * KO when every leg has closed >= KO on some month-end ("memory"; --no-memory to switch off),
  * no KI: at maturity, if the worst ends below the strike, delivery of the worst at the strike
    (value worst / strike),
  * investor pays RO (issue price); issuer keeps a margin.

    RO - margin = coupon/12 * E[sum DF over paid months] + E[DF * redemption]

The margin is a calibration input: fit it privately to real issuer quotes
(templates/quote-calibration.md) and pass it with --margin. Never commit real levels.

Examples
--------
    # coupon for given strikes, legs read from daily/latest.json
    python scripts/fcn_quantlib.py --tickers MRVL NVDA --strikes 50 55 60 --ro 97
    # strike for given coupons (the format most issuer sheets use)
    python scripts/fcn_quantlib.py --tickers AMD AVGO --coupons 12 16 20 --ro 97
    # manual vols instead of the screen (one vol per leg, used at every strike)
    python scripts/fcn_quantlib.py --vols 0.80 0.65 --coupons 16 --ro 97
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import QuantLib as ql

REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- inputs

def leg_vol_at(entry: dict, moneyness: float, fallback_scale: float) -> tuple[float, str]:
    """Vol for one leg at strike = moneyness * spot.

    Uses the screen's 6M put IV at 50/60/70% (linear in moneyness, flat outside);
    falls back to ATM vol x fallback_scale when no put IV was captured.
    """
    pts = sorted((int(k) / 100, v["iv"]) for k, v in (entry.get("put_iv_6m") or {}).items() if v.get("iv"))
    if pts:
        if moneyness <= pts[0][0]:
            return pts[0][1], "put IV"
        if moneyness >= pts[-1][0]:
            # between the highest put strike and ATM: interpolate toward ATM vol if known
            atm = entry.get("vol")
            if atm and pts[-1][0] < 1.0:
                w = min(1.0, (moneyness - pts[-1][0]) / (1.0 - pts[-1][0]))
                return pts[-1][1] * (1 - w) + atm * w, "put IV/ATM"
            return pts[-1][1], "put IV"
        for (m0, v0), (m1, v1) in zip(pts, pts[1:]):
            if m0 <= moneyness <= m1:
                return v0 + (v1 - v0) * (moneyness - m0) / (m1 - m0), "put IV"
    if entry.get("vol"):
        return entry["vol"] * fallback_scale, f"ATM x{fallback_scale:g}"
    raise ValueError(f"no vol for {entry.get('ticker')}")


# --------------------------------------------------------------------------- engine

class FCNEngine:
    def __init__(self, n_legs: int, corr: float, tenor_m: int = 6, rate: float = 0.0415,
                 funding: float = 0.005, ko: float = 1.0, memory: bool = True,
                 paths: int = 20000, seed: int = 42):
        self.n, self.corr, self.tenor_m, self.rate = n_legs, corr, tenor_m, rate
        self.funding, self.ko, self.memory, self.paths, self.seed = funding, ko, memory, paths, seed
        self.today = ql.Date.todaysDate()
        ql.Settings.instance().evaluationDate = self.today
        self.dc = ql.Actual365Fixed()
        self.times = [m / 12 for m in range(1, tenor_m + 1)]
        self.df = [math.exp(-(rate + funding) * t) for t in self.times]

    def simulate(self, vols: list[float]) -> dict:
        """Paths of all legs at month-ends (normalized to spot 1). Returns stats for valuation."""
        rate_ts = ql.YieldTermStructureHandle(ql.FlatForward(self.today, self.rate, self.dc))
        div_ts = ql.YieldTermStructureHandle(ql.FlatForward(self.today, 0.0, self.dc))
        procs = []
        for v in vols:
            spot = ql.QuoteHandle(ql.SimpleQuote(1.0))
            vol_ts = ql.BlackVolTermStructureHandle(ql.BlackConstantVol(self.today, ql.NullCalendar(), v, self.dc))
            procs.append(ql.BlackScholesMertonProcess(spot, div_ts, rate_ts, vol_ts))
        matrix = ql.Matrix(self.n, self.n)
        for i in range(self.n):
            for j in range(self.n):
                matrix[i][j] = 1.0 if i == j else self.corr
        process = ql.StochasticProcessArray(procs, matrix)
        grid = ql.TimeGrid(self.times)
        rsg = ql.GaussianRandomSequenceGenerator(
            ql.UniformRandomSequenceGenerator(self.n * (len(grid) - 1), ql.UniformRandomGenerator(self.seed)))
        gen = ql.GaussianMultiPathGenerator(process, list(grid), rsg, False)

        annuity, first_ko, worst_t = 0.0, [], []
        for k in range(self.paths):
            sample = gen.next().value() if k % 2 == 0 else gen.antithetic().value()
            seen = [False] * self.n
            ko_at = None
            for m in range(self.tenor_m):
                closes = [sample[i][m + 1] for i in range(self.n)]
                for i in range(self.n):
                    hit = closes[i] >= self.ko
                    seen[i] = (seen[i] or hit) if self.memory else hit
                annuity += self.df[m]
                if all(seen):
                    ko_at = m
                    break
            first_ko.append(ko_at)
            worst_t.append(min(sample[i][self.tenor_m] for i in range(self.n)) if ko_at is None else None)
        return {"annuity": annuity / self.paths, "first_ko": first_ko, "worst_t": worst_t}

    def value(self, sim: dict, strike: float) -> dict:
        red, losses, life = 0.0, 0, 0.0
        for ko_at, w in zip(sim["first_ko"], sim["worst_t"]):
            if ko_at is not None:
                red += self.df[ko_at]
                life += ko_at + 1
            else:
                life += self.tenor_m
                if w < strike:
                    red += self.df[-1] * w / strike
                    losses += 1
                else:
                    red += self.df[-1]
        n = len(sim["first_ko"])
        return {"pv_red": red / n, "annuity": sim["annuity"], "p_loss": losses / n, "life_m": life / n}

    @staticmethod
    def coupon(stats: dict, ro: float, margin: float) -> float:
        return (ro - margin - stats["pv_red"]) / stats["annuity"] * 12


# --------------------------------------------------------------------------- driver

def main() -> None:
    ap = argparse.ArgumentParser(description="Skew-aware worst-of strike-only FCN predictor (QuantLib). Indicative only.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--tickers", nargs="+", help="Legs; vols read from daily/latest.json")
    src.add_argument("--vols", type=float, nargs="+", help="Manual vol per leg (no skew)")
    want = ap.add_mutually_exclusive_group(required=True)
    want.add_argument("--strikes", type=float, nargs="+", help="Strikes in %% of spot -> coupon")
    want.add_argument("--coupons", type=float, nargs="+", help="Coupons in %% p.a. -> strike")
    ap.add_argument("--screen", default=str(REPO / "daily" / "latest.json"))
    ap.add_argument("--corr", type=float, default=0.5)
    ap.add_argument("--ro", type=float, default=100.0, help="Issue price in %%")
    ap.add_argument("--margin", type=float, default=1.5, help="Issuer margin in %% (calibrate privately)")
    ap.add_argument("--fallback-scale", type=float, default=1.0,
                    help="ATM vol multiplier used only when a leg has no put IV (calibrate privately)")
    ap.add_argument("--rate", type=float, default=4.15)
    ap.add_argument("--tenor", type=int, default=6)
    ap.add_argument("--ko", type=float, default=100.0)
    ap.add_argument("--no-memory", action="store_true")
    ap.add_argument("--paths", type=int, default=20000)
    args = ap.parse_args()

    entries = []
    if args.tickers:
        screen = json.loads(Path(args.screen).read_text(encoding="utf-8"))
        names = {n["ticker"]: n for n in screen["names"]}
        missing = [t for t in args.tickers if t not in names]
        if missing:
            raise SystemExit(f"Not in the screen: {', '.join(missing)}. Use --vols or add them to watchlist.csv.")
        entries = [names[t] for t in args.tickers]
        print(f"Screen: {screen.get('generated_hkt')} (US close {screen.get('us_close')})")
        n = len(entries)
    else:
        n = len(args.vols)
    eng = FCNEngine(n, args.corr, args.tenor, args.rate / 100, ko=args.ko / 100,
                    memory=not args.no_memory, paths=args.paths)
    ro, margin = args.ro / 100, args.margin / 100

    def vols_at(k: float) -> tuple[list[float], list[str]]:
        if args.vols:
            return args.vols, ["manual"] * n
        out = [leg_vol_at(e, k, args.fallback_scale) for e in entries]
        return [v for v, _ in out], [s for _, s in out]

    label = " / ".join(args.tickers) if args.tickers else " / ".join(f"{v:.0%}" for v in args.vols)
    print("Indicative only. Not a firm quote.")
    print(f"{label} | {args.tenor}M, KO {args.ko:.0f}% monthly{' (memory)' if not args.no_memory else ''}, "
          f"strike-only, RO {args.ro:g}, margin {args.margin:g}%, corr {args.corr:g}, rate {args.rate:g}%")

    if args.strikes:
        for s in args.strikes:
            k = s / 100
            vols, srcs = vols_at(k)
            st = eng.value(eng.simulate(vols), k)
            print(f"  strike {s:5.1f}% -> coupon {eng.coupon(st, ro, margin)*100:5.1f}% p.a. | "
                  f"P(loss) {st['p_loss']:.0%}, life {st['life_m']:.1f}m | vols "
                  + ", ".join(f"{v:.0%} ({src})" for v, src in zip(vols, srcs)))
    else:
        grid = [x / 100 for x in range(40, 96, 3)]
        curve = []
        for k in grid:
            vols, _ = vols_at(k)
            st = eng.value(eng.simulate(vols), k)
            curve.append((k, eng.coupon(st, ro, margin), st))
        for c in args.coupons:
            target = c / 100
            hit = None
            for (k0, c0, s0), (k1, c1, s1) in zip(curve, curve[1:]):
                if c0 <= target <= c1:
                    w = (target - c0) / (c1 - c0) if c1 != c0 else 0
                    hit = (k0 + w * (k1 - k0), s0["p_loss"] + w * (s1["p_loss"] - s0["p_loss"]))
                    break
            if hit:
                print(f"  coupon {c:4.1f}% -> strike {hit[0]*100:5.1f}% | P(loss) {hit[1]:.0%}")
            else:
                print(f"  coupon {c:4.1f}% -> outside the 40-95% strike range")


if __name__ == "__main__":
    main()
