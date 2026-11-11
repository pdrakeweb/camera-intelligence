"""Bayesian presence hints from NON-camera evidence.

Port of the v0.6.3 integration's ``presence_hints.py`` with the household
mapping moved into config. The math and default weights are unchanged.

CIRCULARITY RULE: camera classifications never feed these hints.
  person hints  <- person entity / phone tracker / time of day ONLY.
  vehicle hints <- key trackers / person hints / drivers-home count /
                   time of day ONLY.
The state engine may consume vehicle hints as a prior (how long an unseen
vehicle must stay unseen before it is declared away), so visual evidence
enters exactly once.

Evidence hierarchy: keys dominate > driver presence > time-of-day prior >
generic drivers-home count (weak). Away readings outweigh home readings for
people because a phone left on a charger falsely reads "home".
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .config import AgentConfig, HintWeights, PersonConfig, VehicleConfig

STATE_HOME = "home"
STATE_AWAY = "not_home"


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _usable(states: dict[str, str | None], entity_id: str | None) -> str | None:
    if not entity_id:
        return None
    s = states.get(entity_id)
    if s in (None, "unavailable", "unknown"):
        return None
    return s


def vehicle_time_bucket(now: datetime, w: HintWeights) -> tuple[str, float]:
    hour = now.hour
    if hour >= 22 or hour < 6:
        return "night", w.prior_night
    if now.weekday() < 5 and 9 <= hour < 17:
        return "weekday_day", w.prior_workday
    return "other", w.prior_other


def person_time_bucket(now: datetime, w: HintWeights) -> tuple[str, float]:
    if now.hour >= 23 or now.hour < 5:
        return "night", w.person_prior_night
    return "day", w.person_prior_day


def key_evidence(
    states: dict[str, str | None], keys: list[str], w: HintWeights
) -> tuple[float, dict]:
    observed = {k: (_usable(states, k) or "missing") for k in keys}
    known = [s for s in observed.values() if s != "missing"]
    if not known:
        return 0.0, {"states": observed, "weight": 0.0, "note": "no key data"}
    if len(known) >= 2:
        away = sum(1 for s in known if s == STATE_AWAY)
        home = sum(1 for s in known if s == STATE_HOME)
        if away == 0 and home > 0:
            weight, note = w.both_keys_home, "both keys home"
        elif home == 0 and away > 0:
            weight, note = w.both_keys_away, "both keys away"
        else:
            weight, note = w.one_key_away, "one key away"
        return weight, {"states": observed, "weight": weight, "note": note}
    s = known[0]
    if s == STATE_HOME:
        return w.single_key_home, {
            "states": observed,
            "weight": w.single_key_home,
            "note": "key home",
        }
    if s == STATE_AWAY:
        return w.single_key_away, {
            "states": observed,
            "weight": w.single_key_away,
            "note": "key away",
        }
    return 0.0, {"states": observed, "weight": 0.0, "note": "key state not home/away"}


def person_hint(
    states: dict[str, str | None], person: PersonConfig, now: datetime, w: HintWeights
) -> tuple[float, dict]:
    bucket, prior = person_time_bucket(now, w)
    if person.prior_override is not None:
        prior = person.prior_override
        bucket = f"{bucket}+away-base-rate"
    total = _logit(prior)
    evidence = []
    for source, entity, w_home, w_away in (
        ("person_entity", person.person, w.person_home, w.person_away),
        ("phone", person.phone, w.phone_home, w.phone_away),
    ):
        if entity is None:
            continue
        s = _usable(states, entity)
        if s == STATE_HOME:
            weight = w_home
        elif s == STATE_AWAY:
            weight = w_away
        else:
            weight = 0.0
        total += weight
        item = {"source": source, "entity": entity, "state": s, "weight": weight}
        if s is None:
            item["note"] = "missing"
        evidence.append(item)
    probability = min(0.98, max(0.02, _sigmoid(total)))
    return probability, {
        "person": person.id,
        "name": person.name,
        "time_bucket": bucket,
        "prior": round(prior, 3),
        "evidence": evidence,
        "total_log_odds": round(total, 3),
        "probability": round(probability, 4),
    }


def vehicle_hint(
    states: dict[str, str | None],
    vehicle: VehicleConfig,
    persons: dict[str, PersonConfig],
    person_probs: dict[str, float],
    drivers_home_ids: list[str],
    driver_ids: list[str],
    now: datetime,
    w: HintWeights,
) -> tuple[float, dict]:
    bucket, prior = vehicle_time_bucket(now, w)
    total = _logit(prior)
    key_w, key_detail = key_evidence(states, vehicle.keys, w)
    total += key_w

    drv_total = 0.0
    details = []
    for d in vehicle.drivers:
        if d.person not in persons:
            continue
        p = person_probs[d.person]
        weight = w.driver_primary if d.role == "primary" else w.driver_secondary
        contrib = weight * (2 * p - 1)
        drv_total += contrib
        details.append(
            {
                "driver": d.person,
                "role": d.role,
                "person_hint": round(p, 4),
                "weight": weight,
                "contribution": round(contrib, 3),
            }
        )
    count_term = (len(drivers_home_ids) - len(driver_ids)) * w.drivers_home_count
    drv_total += count_term
    total += drv_total

    probability = min(0.99, max(0.01, _sigmoid(total)))
    return probability, {
        "vehicle": vehicle.id,
        "time_bucket": bucket,
        "prior": round(prior, 3),
        "evidence": [
            {"source": "keys", **key_detail},
            {
                "source": "drivers",
                "driver_specific": details,
                "drivers_home": len(drivers_home_ids),
                "count_term": round(count_term, 3),
            },
        ],
        "total_log_odds": round(total, 3),
        "probability": round(probability, 4),
    }


@dataclass
class HintResult:
    vehicles: dict[str, tuple[float, dict]] = field(default_factory=dict)
    persons: dict[str, tuple[float, dict]] = field(default_factory=dict)
    drivers_home: list[str] = field(default_factory=list)
    drivers_away: list[str] = field(default_factory=list)


def watched_entities(cfg: AgentConfig) -> list[str]:
    ids: list[str] = []
    for p in cfg.hints.persons:
        ids.append(p.person)
        if p.phone:
            ids.append(p.phone)
    for v in cfg.vehicles:
        ids.extend(v.keys)
    return list(dict.fromkeys(ids))


def compute_hints(cfg: AgentConfig, states: dict[str, str | None], now: datetime) -> HintResult:
    """Compute every person and vehicle hint for one set of entity states."""
    w = cfg.hints.weights
    persons = {p.id: p for p in cfg.hints.persons}
    driver_ids = [p.id for p in cfg.hints.persons if p.driver]
    result = HintResult()
    for p in cfg.hints.persons:
        result.persons[p.id] = person_hint(states, p, now, w)
    probs = {pid: r[0] for pid, r in result.persons.items()}
    result.drivers_home = [pid for pid in driver_ids if probs[pid] >= 0.5]
    result.drivers_away = [pid for pid in driver_ids if probs[pid] < 0.5]
    for v in cfg.vehicles:
        result.vehicles[v.id] = vehicle_hint(
            states, v, persons, probs, result.drivers_home, driver_ids, now, w
        )
    return result
