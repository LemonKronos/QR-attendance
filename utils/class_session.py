"""In-memory attendance sessions and the GPS check.

Everything here lives in server memory only (the app has no database besides
the Google Sheet). It holds, per class:

  * the session id and its expiry (10 minutes; "Renew" restarts the clock),
  * the session settings chosen by the lecturer (how often the QR and the
    on-screen code change, and the allowed GPS distance),
  * the lecturer's location (set from the teacher page),
  * the location every student reported on their last "Gửi" press.

GPS FLAGS ARE DERIVED, NOT STORED WITH THE LOCATIONS.
The flag text ends up in the Google Sheet cell. Whenever a location changes
(student sends again, lecturer sets/updates the location) the GPS flags are
recomputed from the stored locations and replaced in the sheet. When the
session expires or is stopped, ALL coordinates are deleted from memory; the
flag text already written to the sheet stays.

Rules (agreed with the lecturer):
  * No lecturer location  -> nobody is flagged for GPS.
  * Nobody is ever blocked, only flagged with a plain-language reason.
  * The allowed radius is set by the lecturer (default 500 m). The distance is
    reduced by both devices' reported accuracy, so a poor laptop fix does not
    produce false "out of range" flags.
  * Renew keeps locations. Stop / natural expiry deletes them.
  * Deleting happens lazily (Streamlit has no timer): sweep_expired() runs on
    every page load and every second from the lecturer's live QR display.
"""

import logging
import math
import secrets
import statistics
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from utils import gsheets_api, security

logger = logging.getLogger(__name__)

# Above this accuracy radius a location is too vague to judge anything.
GPS_LOW_ACCURACY_METERS = 1000

# Lecturer-adjustable settings: default value and the allowed range of each.
DEFAULT_GPS_RADIUS_METERS = 500
MIN_GPS_RADIUS_METERS = 20
MAX_GPS_RADIUS_METERS = 5000
MIN_QR_ROTATION_SECONDS = 10
MAX_QR_ROTATION_SECONDS = 300
MIN_SCREEN_CODE_PERIOD_SECONDS = 5
MAX_SCREEN_CODE_PERIOD_SECONDS = 120

FLAG_OUT_OF_RANGE = "OUT_OF_RANGE"
FLAG_GPS_DENIED = "GPS_DENIED"
FLAG_LOW_ACCURACY = "GPS_LOW_ACCURACY"

STATUS_OK = "ok"

OUTCOME_SET = "set"
OUTCOME_KEPT_BETTER = "kept_better"
OUTCOME_NO_SESSION = "no_session"


@dataclass
class GeoFix:
    latitude: float
    longitude: float
    accuracy: float
    taken_at: float


@dataclass
class StudentGeo:
    status: str  # "ok", "denied", "timeout", "unavailable", "unsupported", "skipped"
    fix: Optional[GeoFix] = None


@dataclass(frozen=True)
class SessionSettings:
    qr_rotation_seconds: int = security.DEFAULT_QR_ROTATION_SECONDS
    screen_code_period_seconds: int = security.DEFAULT_SCREEN_CODE_PERIOD_SECONDS
    gps_radius_meters: int = DEFAULT_GPS_RADIUS_METERS


def _clamp(value, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, int(value)))


def clamp_settings(settings: SessionSettings) -> SessionSettings:
    """Keep every setting inside its allowed range, whatever the caller sent."""
    return SessionSettings(
        qr_rotation_seconds=_clamp(
            settings.qr_rotation_seconds, MIN_QR_ROTATION_SECONDS, MAX_QR_ROTATION_SECONDS
        ),
        screen_code_period_seconds=_clamp(
            settings.screen_code_period_seconds,
            MIN_SCREEN_CODE_PERIOD_SECONDS,
            MAX_SCREEN_CODE_PERIOD_SECONDS,
        ),
        gps_radius_meters=_clamp(
            settings.gps_radius_meters, MIN_GPS_RADIUS_METERS, MAX_GPS_RADIUS_METERS
        ),
    )


@dataclass
class ClassSession:
    class_name: str  # real tab name, used to write the Google Sheet
    session_id: str
    expires_at: float
    settings: SessionSettings = field(default_factory=SessionSettings)
    teacher_fix: Optional[GeoFix] = None
    students: dict = field(default_factory=dict)  # student_id -> StudentGeo


_lock = threading.RLock()
_sessions = {}  # normalized class name -> ClassSession
# Ids only (no personal data): lets a stopped/expired session's old QR links die.
_closed_session_ids = set()


def _key(class_name: str) -> str:
    return " ".join(class_name.split()).casefold()


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------

def _close_locked(key: str) -> None:
    session = _sessions.pop(key, None)
    if session is not None:
        _closed_session_ids.add(session.session_id)
        logger.info("Attendance session closed; location data deleted (class=%r)", key)


def sweep_expired() -> int:
    """Delete every expired session together with all its coordinates."""
    with _lock:
        expired_keys = [key for key, s in _sessions.items() if s.expires_at <= _now()]
        for key in expired_keys:
            _close_locked(key)
        return len(expired_keys)


def start_session(class_name: str, settings: SessionSettings = None) -> ClassSession:
    """Create a session, or RENEW the running one (keeps all locations).

    `settings` only applies to a NEW session; to change a running session use
    update_settings().
    """
    with _lock:
        sweep_expired()
        key = _key(class_name)
        session = _sessions.get(key)
        new_expiry = _now() + security.QR_VALIDITY_SECONDS
        if session is None:
            session = ClassSession(
                class_name=class_name,
                session_id=secrets.token_urlsafe(9),
                expires_at=new_expiry,
                settings=clamp_settings(settings or SessionSettings()),
            )
            _sessions[key] = session
        else:
            session.expires_at = new_expiry
        return session


def update_settings(class_name: str, settings: SessionSettings) -> Optional[bool]:
    """Apply new settings to the running session.

    Returns None when no session is running, otherwise True when the GPS radius
    changed (the caller must then recompute the GPS flags) or False.
    """
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return None
        new_settings = clamp_settings(settings)
        radius_changed = new_settings.gps_radius_meters != session.settings.gps_radius_meters
        session.settings = new_settings
        return radius_changed


def get_session_settings(class_name: str) -> Optional[SessionSettings]:
    with _lock:
        session = get_open_session(class_name)
        return session.settings if session is not None else None


def stop_session(class_name: str) -> None:
    with _lock:
        _close_locked(_key(class_name))


def get_open_session(class_name: str) -> Optional[ClassSession]:
    with _lock:
        sweep_expired()
        return _sessions.get(_key(class_name))


def is_session_closed(session_id: str) -> bool:
    with _lock:
        return session_id in _closed_session_ids


# ---------------------------------------------------------------------------
# Distance + flag rules
# ---------------------------------------------------------------------------

def distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = phi2 - phi1
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    return 2 * earth_radius * math.asin(math.sqrt(a))


def _format_distance(meters: float) -> str:
    return f"{meters:.0f} m" if meters < 1000 else f"{meters / 1000:.1f} km"


def _flags_for(teacher_fix: Optional[GeoFix], student_geo: StudentGeo, radius_meters: int) -> list:
    if teacher_fix is None:
        return []  # no reference point: GPS is ignored for everybody

    if student_geo.status != STATUS_OK or student_geo.fix is None:
        return [f"{FLAG_GPS_DENIED}: no location from the student's device ({student_geo.status})"]

    fix = student_geo.fix
    if fix.accuracy > GPS_LOW_ACCURACY_METERS:
        return [f"{FLAG_LOW_ACCURACY}: ±{fix.accuracy:.0f} m, location too vague to verify"]

    distance = distance_meters(teacher_fix.latitude, teacher_fix.longitude, fix.latitude, fix.longitude)
    # Definitely outside only when even the best case (both errors in the
    # student's favour) is still beyond the radius.
    if distance - fix.accuracy - teacher_fix.accuracy > radius_meters:
        return [f"{FLAG_OUT_OF_RANGE}: about {_format_distance(distance)} from the lecturer (±{fix.accuracy:.0f} m)"]
    return []


def _build_student_geo(status: str, latitude, longitude, accuracy) -> StudentGeo:
    if status == STATUS_OK and latitude is not None and longitude is not None:
        fix = GeoFix(float(latitude), float(longitude), float(accuracy or 0.0), _now())
        return StudentGeo(STATUS_OK, fix)
    return StudentGeo(status if status != STATUS_OK else "unavailable", None)


# ---------------------------------------------------------------------------
# Student locations
# ---------------------------------------------------------------------------

def preview_gps_flags(class_name: str, status: str, latitude, longitude, accuracy) -> list:
    """The flags a student WOULD get right now. Changes nothing."""
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return []
        return _flags_for(
            session.teacher_fix,
            _build_student_geo(status, latitude, longitude, accuracy),
            session.settings.gps_radius_meters,
        )


def record_student_location(
    class_name: str, student_id: str, status: str, latitude, longitude, accuracy
) -> Optional[list]:
    """Remember the student's latest location (replacing the previous one).

    Returns the student's current GPS flags, or None when no session is open
    (then nothing is stored).
    """
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return None
        student_geo = _build_student_geo(status, latitude, longitude, accuracy)
        session.students[student_id] = student_geo
        return _flags_for(session.teacher_fix, student_geo, session.settings.gps_radius_meters)


# ---------------------------------------------------------------------------
# Lecturer location
# ---------------------------------------------------------------------------

def set_teacher_location(
    class_name: str, latitude: float, longitude: float, accuracy: float, force: bool = False
) -> str:
    """Store the lecturer's location.

    A new fix replaces the old one only if it is at least as accurate (so a
    poor laptop fix cannot overwrite a good phone fix), unless force=True.
    """
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return OUTCOME_NO_SESSION
        old_fix = session.teacher_fix
        if old_fix is not None and accuracy > old_fix.accuracy and not force:
            return OUTCOME_KEPT_BETTER
        session.teacher_fix = GeoFix(float(latitude), float(longitude), float(accuracy), _now())
        return OUTCOME_SET


def get_teacher_status(class_name: str) -> dict:
    """Non-sensitive summary for the teacher page (no coordinates)."""
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return {"session_open": False}
        fix = session.teacher_fix
        student_accuracies = [
            student_geo.fix.accuracy
            for student_geo in session.students.values()
            if student_geo.status == STATUS_OK and student_geo.fix is not None
        ]
        return {
            "session_open": True,
            "settings": session.settings,
            "student_accuracy_median": (
                statistics.median(student_accuracies) if student_accuracies else None
            ),
            "has_location": fix is not None,
            "accuracy": fix.accuracy if fix else 0.0,
            "set_at": fix.taken_at if fix else 0.0,
            "students_with_location": sum(1 for g in session.students.values() if g.status == STATUS_OK),
            "students_total": len(session.students),
        }


def recompute_all_gps_flags(class_name: str):
    """Recompute every stored student's GPS flags and write them to the sheet."""
    with _lock:
        session = get_open_session(class_name)
        if session is None:
            return gsheets_api.AttendanceResult(True, "Không có phiên đang chạy")
        sheet_class_name = session.class_name
        flags_by_student = {
            student_id: _flags_for(
                session.teacher_fix, student_geo, session.settings.gps_radius_meters
            )
            for student_id, student_geo in session.students.items()
        }
    # The (slow) Google Sheets call happens outside the lock.
    return gsheets_api.apply_gps_flags(sheet_class_name, flags_by_student)


# ---------------------------------------------------------------------------
# Radius quality warnings (shown to the lecturer next to the radius setting)
# ---------------------------------------------------------------------------

def build_gps_radius_warnings(
    radius_meters: int,
    teacher_accuracy: Optional[float] = None,
    student_accuracy_median: Optional[float] = None,
) -> list:
    """Plain-language warnings about how trustworthy a radius is, given GPS quality.

    A student is flagged only when  distance - both accuracies > radius, i.e.
    when the distance is above  radius + both accuracies. So a radius smaller
    than the typical GPS error does not give "radius" precision.
    """
    warnings = []

    if radius_meters < 100:
        warnings.append(
            f"Bán kính {radius_meters} m nhỏ hơn sai số GPS trong nhà thông thường "
            "(khoảng 20-100 m, có khi hơn, nhất là ở tầng cao hoặc phòng kín). "
            "Kiểm tra sẽ kém chính xác; nên dùng từ 100 m trở lên."
        )

    known_error = (teacher_accuracy or 0.0) + (student_accuracy_median or 0.0)
    if known_error > 0 and known_error >= radius_meters * 0.5:
        teacher_text = f"±{teacher_accuracy:.0f} m" if teacher_accuracy else "chưa có"
        student_text = (
            f"±{student_accuracy_median:.0f} m" if student_accuracy_median else "chưa có dữ liệu"
        )
        warnings.append(
            f"Hệ thống trừ sai số GPS khi so khoảng cách (vị trí lớp học {teacher_text}, "
            f"sinh viên thường {student_text}). Với bán kính {radius_meters} m, thực tế chỉ "
            f"gắn cờ người cách lớp khoảng {radius_meters + known_error:.0f} m trở lên."
        )

    if radius_meters > 1000:
        warnings.append(
            f"Bán kính {radius_meters} m rất lớn: gần như không phân biệt được sinh viên "
            "đang ở trong lớp với người ở ngoài khuôn viên."
        )

    return warnings