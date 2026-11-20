"""Per-target tabular features: Freeman et al. (2016) style RBA statistics plus account behaviour.

The RBA dataset was synthesised for the Freeman model, which scores a login by comparing each feature
value's global probability with its probability in the user's own history:

    risk  ~  prod_k  p(value_k) / p(value_k | user)

For every entity type (ip, asn, country, region, city, ua, browser, os, device) of the analysed login:

  seen       the account used this value before (whole past)
  n_user     log1p(times the account used it)
  recency    log1p(hours since the account last used it); "never" = 2 years
  lp_user    log p(value | user), smoothed
  lp_global  log p(value) over all logins in the previous ``global_window_days``
  attack     share of those global logins flagged as attack IP
  fail       share of those global logins that failed
  freeman    lp_global - lp_user (the model's per-feature risk term)

plus account activity (bursts, failed attempts, dormancy, age), a comparison with the account's
previous login (changed country/ASN/IP/UA/device, gap, speed of change) and the paper's per-login
features. Everything uses only logins strictly before the analysed one; labels are never used.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import polars as pl

from .config import DAY_MS, ENTITY_TYPES, HOUR_MS
from .context import WindowIndex, pair_key
from .utils import timed

log = logging.getLogger(__name__)

NEVER_HOURS = 2 * 365 * 24
FREEMAN_TYPES = ("ip", "asn", "country", "ua", "browser", "os", "device")  # the features Freeman et al. use
PREVIOUS_LOGIN_TYPES = ("ip", "asn", "country", "ua", "device")

# The paper's per-login features (log RTT, hour, day of week, weekend, attack IP).
LOGIN_FEATURES = ("rtt_z", "rtt_missing", "hour_sin", "hour_cos", "dow_sin", "dow_cos", "weekend", "attack_ip")


def login_features(sessions: pl.DataFrame, rtt_mean: float, rtt_std: float) -> np.ndarray:
    """LOGIN_FEATURES for every row of ``sessions`` (columns ts_ms, rtt, attack_ip)."""
    f = sessions.select(
        pl.col("rtt").log1p().alias("log_rtt"),
        pl.from_epoch("ts_ms", time_unit="ms").alias("dt"),
        pl.col("attack_ip").cast(pl.Float32),
    ).select(
        ((pl.col("log_rtt") - rtt_mean) / rtt_std).fill_null(0.0).fill_nan(0.0).alias("rtt_z"),
        pl.col("log_rtt").is_null().cast(pl.Float32).alias("rtt_missing"),
        (pl.col("dt").dt.hour() + pl.col("dt").dt.minute() / 60.0).alias("hour"),
        (pl.col("dt").dt.weekday() - 1).alias("dow"),  # Monday = 0
        "attack_ip",
    )
    hour = f["hour"].to_numpy() * (2 * np.pi / 24)
    dow = f["dow"].to_numpy() * (2 * np.pi / 7)
    return np.column_stack(
        [
            f["rtt_z"].to_numpy(),
            f["rtt_missing"].to_numpy(),
            np.sin(hour),
            np.cos(hour),
            np.sin(dow),
            np.cos(dow),
            f["dow"].to_numpy() >= 5,
            f["attack_ip"].to_numpy(),
        ]
    ).astype(np.float32)


@dataclass(frozen=True)
class FeatureConfig:
    own_window_days: float = 90.0
    global_window_days: float = 30.0


class TabularFeatures:
    def __init__(
        self,
        user: np.ndarray,
        ts_rel: np.ndarray,
        codes: dict[str, np.ndarray],
        success: np.ndarray,
        attack: np.ndarray,
        cfg: FeatureConfig,
    ):
        self.user = user
        self.ts = ts_rel
        self.codes = codes
        self.fail = (~success).astype(np.int64)
        self.attack = attack.astype(np.int64)
        self.cfg = cfg
        self.ts_sorted = np.sort(ts_rel)

    def compute(self, targets: np.ndarray) -> dict[str, np.ndarray]:
        cols: dict[str, np.ndarray] = {}
        t = self.ts[targets]
        own_window = int(self.cfg.own_window_days * DAY_MS)
        global_window = int(self.cfg.global_window_days * DAY_MS)

        def put(name: str, value: np.ndarray) -> None:
            cols[name] = np.asarray(value, dtype=np.float32)

        # ---- account activity
        with timed(log, "account features"):
            by_user = WindowIndex(self.user, self.ts)
            u = self.user[targets]
            start, hi = by_user.bounds(u, t)
            lo_own, _ = by_user.bounds(u, t, own_window)
            lo_day, _ = by_user.bounds(u, t, DAY_MS)
            lo_hour, _ = by_user.bounds(u, t, HOUR_MS)
            fails = by_user.prefix(self.fail)
            n_prior = hi - start
            n_own = hi - lo_own
            has_prev = n_prior > 0
            put("acc_first_login", ~has_prev)
            put("acc_n_prior", np.log1p(n_prior))
            put("acc_n_window", np.log1p(n_own))
            put("acc_n_24h", np.log1p(hi - lo_day))
            put("acc_n_1h", np.log1p(hi - lo_hour))
            put("acc_fail_24h", np.log1p(fails[hi] - fails[lo_day]))
            put("acc_fail_1h", np.log1p(fails[hi] - fails[lo_hour]))
            put("acc_fail_rate_window", (fails[hi] - fails[lo_own]) / np.maximum(n_own, 1))
            first_seen = np.where(has_prev, by_user.time_at(np.minimum(start, len(by_user.packed) - 1)), t)
            put("acc_age_days", np.log1p((t - first_seen) / DAY_MS))

            prev = by_user.rows[np.maximum(hi - 1, 0)]
            gap_hours = np.where(has_prev, (t - self.ts[prev]) / HOUR_MS, NEVER_HOURS)
            put("prev_gap_hours", np.log1p(gap_hours))
            put("prev_success", np.where(has_prev, self.fail[prev] == 0, 0))
            for name in PREVIOUS_LOGIN_TYPES:
                c = self.codes[name]
                changed = has_prev & (c[prev] != c[targets])
                put(f"prev_{name}_changed", changed)
                if name in ("country", "asn"):
                    put(f"prev_{name}_change_speed", changed / (1.0 + gap_hours))
            del by_user, fails

        # ---- Freeman statistics per entity type
        right = np.searchsorted(self.ts_sorted, t, side="left")
        n_global = right - np.searchsorted(self.ts_sorted, t - global_window, side="left")
        freeman = np.zeros(len(targets), dtype=np.float64)
        for name in ENTITY_TYPES:
            with timed(log, f"Freeman features {name}"):
                codes = self.codes[name]
                valid_rows = codes >= 0
                pair = np.full(len(codes), -1, dtype=np.int64)
                pair[valid_rows] = np.unique(pair_key(self.user[valid_rows], codes[valid_rows]), return_inverse=True)[1]

                c = codes[targets]
                ok = c >= 0
                by_pair = WindowIndex(pair, self.ts)
                p_lo, p_hi = by_pair.bounds(np.where(ok, pair[targets], 0), t)
                n_user = np.where(ok, p_hi - p_lo, 0)
                last = np.where(n_user > 0, by_pair.time_at(np.maximum(p_hi - 1, 0)), 0)
                recency = np.where(n_user > 0, (t - last) / HOUR_MS, NEVER_HOURS)
                lp_user = np.log((n_user + 0.5) / (n_prior + 1.0))
                del by_pair, pair

                by_value = WindowIndex(codes, self.ts)
                v_lo, v_hi = by_value.bounds(np.where(ok, c, 0), t, global_window)
                n_value = np.where(ok, v_hi - v_lo, 0)
                attack = by_value.prefix(self.attack)
                fail = by_value.prefix(self.fail)
                lp_global = np.log((n_value + 1.0) / (n_global + 1.0))
                denom = np.maximum(n_value, 1)
                attack_share = np.where(ok, (attack[v_hi] - attack[v_lo]) / denom, 0)
                fail_share = np.where(ok, (fail[v_hi] - fail[v_lo]) / denom, 0)
                del by_value, attack, fail

                term = np.where(ok, lp_global - lp_user, 0.0)
                if name in FREEMAN_TYPES:
                    freeman += term
                put(f"{name}_missing", ~ok)
                put(f"{name}_seen", n_user > 0)
                put(f"{name}_n_user", np.log1p(n_user))
                put(f"{name}_recency", np.log1p(recency))
                put(f"{name}_lp_user", np.where(ok, lp_user, 0))
                put(f"{name}_lp_global", np.where(ok, lp_global, 0))
                put(f"{name}_attack", attack_share)
                put(f"{name}_fail", fail_share)
                put(f"{name}_freeman", term)
        put("freeman_score", freeman)
        return cols
