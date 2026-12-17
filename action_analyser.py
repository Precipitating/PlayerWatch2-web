"""Estimate useful action clip boundaries from WhoScored match events.

For passes, the pass event timestamp marks the passer's action. The ball may
still be travelling, so the clip is extended to the next identifiable touch:
a teammate touch means receipt/control; an opponent touch means interception
or another defensive intervention. If no touch is found, a bounded fallback
is used. This is event-level estimation, not frame-accurate ball tracking.
"""
from __future__ import annotations

from typing import Any

PERIOD_START_MINUTE = {"FirstHalf": 0, "SecondHalf": 45}

TOUCH_EVENT_TYPES = {
    "Pass", "BallTouch", "TakeOn", "BallRecovery", "Aerial", "Tackle",
    "Interception", "Clearance", "BlockedPass", "Dispossessed",
    "ShieldBallOpp", "SavedShot", "MissedShots", "Save", "Claim",
    "KeeperPickup", "KeeperSweeper", "Punch", "Smother", "Challenge",
    "Goal", "PenaltyFaced",
}
OUTCOME_EVENTS = {"Out", "BallOut", "OffsideGiven", "CornerAwarded", "End"}
SHOT_EVENTS = {"MissedShots", "SavedShot"}
CONTACT_EVENTS = {"Tackle", "Interception", "Challenge", "Aerial", "BallRecovery", "Clearance", "TakeOn", "Dispossessed", "ShieldBallOpp"}

DEFAULT_PASS_FALLBACK = 3.0
DEFAULT_MAX_PASS_EXTENSION = 5.0
DEFAULT_SHOT_FALLBACK = 2.0


def _display_name(event: dict[str, Any], key: str) -> str | None:
    value = event.get(key)
    return value.get("displayName") if isinstance(value, dict) else None


def _period(event: dict[str, Any]) -> str | None:
    return _display_name(event, "period")


def _event_type(event: dict[str, Any]) -> str | None:
    return _display_name(event, "type")


def _outcome(event: dict[str, Any]) -> str | None:
    return _display_name(event, "outcomeType")


def _event_seconds(event: dict[str, Any]) -> float | None:
    period = _period(event)
    if period not in PERIOD_START_MINUTE:
        return None
    try:
        minute = float(event.get("minute", 0) or 0)
        second = float(event.get("second", 0) or 0)
    except (TypeError, ValueError):
        return None
    return max(0.0, (minute - PERIOD_START_MINUTE[period]) * 60.0 + second)


def _is_touch(event: dict[str, Any]) -> bool:
    return event.get("isTouch") is True or _event_type(event) in TOUCH_EVENT_TYPES


def _coordinate_distance(event: dict[str, Any], target_x: Any, target_y: Any) -> float | None:
    """Distance in WhoScored's 0-100 pitch coordinates, if both are present."""
    try:
        x, y = float(event.get("x")), float(event.get("y"))
        tx, ty = float(target_x), float(target_y)
    except (TypeError, ValueError):
        return None
    return ((x - tx) ** 2 + (y - ty) ** 2) ** 0.5


def _find_pass_endpoint(
    events: list[dict[str, Any]], pass_index: int, pass_time: float,
    config: dict[str, Any],
) -> tuple[float, str, str | None]:
    """Find the next touch after a pass, or return a bounded fallback."""
    pass_event = events[pass_index]
    passer_id = str(pass_event.get("playerId") or "")
    passer_team = pass_event.get("teamId")
    max_extension = max(0.5, float(config.get("max_pass_extension", DEFAULT_MAX_PASS_EXTENSION)))
    fallback = max(0.5, float(config.get("pass_fallback", DEFAULT_PASS_FALLBACK)))
    fallback = min(fallback, max_extension)
    target_x, target_y = pass_event.get("endX"), pass_event.get("endY")

    for candidate in events[pass_index + 1:]:
        if _period(candidate) != _period(pass_event):
            break
        candidate_time = _event_seconds(candidate)
        if candidate_time is None:
            continue
        elapsed = candidate_time - pass_time
        if elapsed < 0:
            continue
        if elapsed > max_extension:
            break

        candidate_type = _event_type(candidate)
        if candidate_type in OUTCOME_EVENTS:
            return candidate_time, "out_of_play_or_restart", None

        candidate_id = str(candidate.get("playerId") or "")
        if not candidate_id or candidate_id == passer_id or not _is_touch(candidate):
            continue

        candidate_team = candidate.get("teamId")
        distance = _coordinate_distance(candidate, target_x, target_y)
        if candidate_team == passer_team:
            # The next teammate touch is the best available event-level proxy
            # for receiving/control. Coordinates are retained as diagnostic
            # confidence information, not used to reject a legitimate touch.
            reason = "receiver_touch" if distance is None or distance <= 22 else "teammate_touch"
        else:
            reason = "opponent_interception_or_touch"
        return candidate_time, reason, candidate_id

    return pass_time + fallback, "pass_fallback", None


def _find_shot_endpoint(
    events: list[dict[str, Any]], shot_index: int, shot_time: float,
    config: dict[str, Any],
) -> tuple[float, str]:
    """Include the next recorded shot outcome/touch where available."""
    max_extension = max(0.5, float(config.get("max_shot_extension", 4.0)))
    fallback = max(0.5, float(config.get("shot_fallback", DEFAULT_SHOT_FALLBACK)))
    for candidate in events[shot_index + 1:]:
        if _period(candidate) != _period(events[shot_index]):
            break
        candidate_time = _event_seconds(candidate)
        if candidate_time is None:
            continue
        elapsed = candidate_time - shot_time
        if elapsed < 0:
            continue
        if elapsed > max_extension:
            break
        if _event_type(candidate) in OUTCOME_EVENTS:
            return candidate_time, "shot_outcome_event"
        if _is_touch(candidate):
            return candidate_time, "shot_follow_up_touch"
    return shot_time + fallback, "shot_fallback"



def _find_action_followup_endpoint(
    events: list[dict[str, Any]], event_index: int, event_time: float,
    config: dict[str, Any],
) -> tuple[float, str]:
    """Include the next recorded touch after a challenge/defensive action."""
    max_extension = max(0.5, float(config.get("max_action_extension", 2.5)))
    fallback = max(0.5, float(config.get("action_fallback", 1.0)))
    for candidate in events[event_index + 1:]:
        if _period(candidate) != _period(events[event_index]):
            break
        candidate_time = _event_seconds(candidate)
        if candidate_time is None:
            continue
        elapsed = candidate_time - event_time
        if elapsed < 0:
            continue
        if elapsed > max_extension:
            break
        if _event_type(candidate) in OUTCOME_EVENTS:
            return candidate_time, "action_outcome_event"
        if _is_touch(candidate):
            return candidate_time, "action_follow_up_touch"
    return event_time + fallback, "action_fallback"


def _is_own_goal(event: dict[str, Any]) -> bool:
    """Return True when WhoScored explicitly marks the goal as an own goal."""
    # Be tolerant of schema variants found in cached/live WhoScored payloads.
    for key in ("isOwnGoal", "ownGoal", "is_own_goal", "own_goal"):
        value = event.get(key)
        if value is True or (isinstance(value, str) and value.strip().lower() in {"true", "1", "yes"}):
            return True

    qualifiers = event.get("qualifiers") or []
    if isinstance(qualifiers, dict):
        qualifiers = [qualifiers]
    if isinstance(qualifiers, list):
        for qualifier in qualifiers:
            if not isinstance(qualifier, dict):
                continue
            qualifier_type = qualifier.get("type")
            names = [qualifier.get("displayName"), qualifier.get("name")]
            if isinstance(qualifier_type, dict):
                names.extend((qualifier_type.get("displayName"), qualifier_type.get("name")))
            elif isinstance(qualifier_type, str):
                names.append(qualifier_type)
            if any(str(name or "").replace(" ", "").replace("_", "").lower() == "owngoal" for name in names):
                return True
    return False

def analyse_player_actions(
    match_events: list[dict[str, Any]],
    players: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return qualifying actions for each selected player.

    Each action has `start` at the selected player's event timestamp and `end`
    at the estimated outcome. The clipper subtracts pre-action padding and adds
    post-action padding. Period calibration is applied by scrape_events.py.
    """
    config = config or {}
    results: dict[str, list[dict[str, Any]]] = {str(pid): [] for pid in players}

    # WhoScored's event array is chronological; preserve its order for events
    # with identical whole-second timestamps, which matters for pass reception.
    for index, event in enumerate(match_events):
        period = _period(event)
        timestamp = _event_seconds(event)
        if period not in PERIOD_START_MINUTE or timestamp is None:
            continue

        player_id = str(event.get("playerId") or "")
        player = players.get(player_id)
        if player is None:
            continue

        kind = _event_type(event)
        outcome = _outcome(event)
        if kind in {"SubstitutionOn", "SubstitutionOff"}:
            continue
        if player.filtered_events and kind not in player.filtered_events:
            continue
        if player.action_conclusion and not player.event_is_action_conclusion(outcome):
            continue

        end_time = timestamp
        endpoint_reason = "event_timestamp"
        receiver_id = None
        goal_celebration = False

        if kind == "Goal" and not _is_own_goal(event) and not getattr(player, "manual_end", False):
            # Goal events are attributed to the scorer's playerId in the event
            # stream. The selected-player filter above therefore prevents a
            # teammate's or opponent's goal from extending this player's clip.
            celebration_duration = max(0.0, float(config.get("goal_celebration_duration", 8.0)))
            end_time = timestamp + celebration_duration
            endpoint_reason = "goal_celebration"
            goal_celebration = True
        elif kind == "Pass" and not getattr(player, "manual_end", False):
            end_time, endpoint_reason, receiver_id = _find_pass_endpoint(
                match_events, index, timestamp, config
            )
        elif kind in SHOT_EVENTS and not getattr(player, "manual_end", False):
            end_time, endpoint_reason = _find_shot_endpoint(
                match_events, index, timestamp, config
            )
        elif kind in CONTACT_EVENTS and not getattr(player, "manual_end", False):
            end_time, endpoint_reason = _find_action_followup_endpoint(
                match_events, index, timestamp, config
            )
        elif getattr(player, "manual_end", False):
            # Preserve the original Manual Offset option as an override.
            end_time = timestamp + max(0.0, float(getattr(player, "end_offset", 0) or 0))
            endpoint_reason = "manual_end_override"

        results[player_id].append({
            "start": timestamp,
            "end": max(timestamp, end_time),
            "type": kind,
            "outcome": outcome,
            "period": period,
            "endpoint_reason": endpoint_reason,
            "receiver_player_id": receiver_id,
            "goal_celebration": goal_celebration,
        })

    return results
