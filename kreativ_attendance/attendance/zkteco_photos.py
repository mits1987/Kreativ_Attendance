"""Profile-picture sync from the EasyTime Pro / ZKTeco device.

WHY A SEPARATE MODULE
---------------------
The personnel roster (``/personnel/api/employees/``) carries NO picture. Every
record only has the face-enrolment placeholders (``face: "-"``,
``vl_face: "Ver 35:1"``). The pictures live in their own table on the device::

    GET /iclock/biophoto/table/?page=1&limit=100
    -> {"count": 77,
        "data": [{"get_emp_code": "137",
                  "first_name": "UMESHBHAI", "last_name": "CHAUHAN",
                  "bio_photo": "biophoto/<company_id>/137.jpg",
                  "user_photo": "<company_id>/137",
                  "register_time": "2026-12-13 18:00:40"}]}

and the JPEG itself is served from the device's own file store::

    GET /files/<bio_photo>    -> image/jpeg

``user_photo`` 404s for EVERY row (it is the personnel-portal avatar path);
``bio_photo`` is the one that actually serves the bytes.

WHERE THE PICTURE LANDS
-----------------------
``Employee.image`` is an "Attach Image" field and ERPNext copies it onto the
linked user's ``user_image`` on every Employee save (``Employee.update_user()``).
Both doctypes declare an ``image_field``, so one write puts the avatar in the
Employee list AND in the User list.

SAFETY
------
A face must never land on the wrong person. Every photo is matched to an
Employee through ``attendance_device_id`` AND the device's own name is
compared with the Employee's name. Any mismatch is skipped and reported,
never guessed.

HOW OFTEN THE DEVICE IS ASKED FOR THE PHOTOS
---------------------------------------------
The 5-minute punch sync NEVER touches photos - it only creates check-ins.
A photo is downloaded exactly when it is needed:

* once, when an employee is auto-created from a punch;
* once a day, and only for the people whose picture actually changed.

The device stamps every photo with the time it was registered
(``register_time``). That stamp is kept on the Employee
(``zkteco_photo_registered_at``), so the daily job can compare it with the
device's stamp and skip the download entirely when they match. In the steady
state the daily job costs ONE request - the photo index - not 77.
"""
from urllib.parse import quote

import frappe
import requests
from frappe.utils import now_datetime
from frappe.utils.file_manager import get_content_hash, save_file

from kreativ_attendance.attendance.zkteco_sync import (
    JWT_CACHE_KEY,
    _same_person,
    find_employee_by_code,
    get_device_roster,
    get_jwt_token,
)

# The device's photo table.
PHOTO_TABLE_ENDPOINT = "/iclock/biophoto/table/"
# The device serves the bytes from its own file store, under /files/.
PHOTO_FILE_PREFIX = "/files/"

PHOTO_CACHE_KEY = "zkteco_photo_index"
PHOTO_CACHE_TTL = 3600
PHOTO_PAGE_SIZE = 100
MAX_PHOTO_PAGES = 50

# Every file this module creates is named like this, so a later run can tell
# "our" picture from one HR uploaded by hand.
FILE_PREFIX = "zkteco_"
ATTACH_FOLDER = "Home/Attachments"

# Magic bytes of the formats the device serves.
IMAGE_SIGNATURES = (
    b"\xff\xd8\xff",  # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF87a",
    b"GIF89a",
)


class DeviceUnavailable(Exception):
    """The device could not be read.

    Raised instead of returning an empty photo list, because "the device has
    no photos" and "the device is unreachable" must never look the same. An
    empty list would silently mark every employee as "no photo" and the job
    would report success while doing nothing.
    """


def _device_base(cfg):
    return f"http://{cfg.server_ip}:{cfg.server_port}"


def _auth_headers():
    token, token_type = get_jwt_token()
    return {"Authorization": f"{token_type} {token}"}


def _normalise_stamp(value):
    """One string form for a timestamp, whatever it arrives as.

    The device gives a string, MySQL gives a datetime. Comparing them
    directly is always False, which would mean every photo is downloaded
    again on every single run - the exact thing the stamp exists to prevent.
    """
    if not value:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)[:19]


def _is_image(content):
    return bool(content) and content[:8].startswith(IMAGE_SIGNATURES)


def photo_url(cfg, bio_photo):
    """Absolute URL of a device photo.

    ``bio_photo`` is already a path below the device's file store
    ("biophoto/<company_id>/<code>.jpg"), so the URL is /files/<bio_photo>.
    """
    path = (bio_photo or "").strip().lstrip("/")
    if not path:
        return None
    return _device_base(cfg) + PHOTO_FILE_PREFIX + quote(path, safe="/")


def get_device_photos(cfg=None, use_cache=True):
    """Return ``{emp_code: photo_info}`` for every employee the device has a photo for.

    Each ``photo_info`` carries the device's own name for that person, so the
    caller can check the photo belongs to the Employee it is about to land on.

    Raises ``DeviceUnavailable`` when the device cannot be read. A device that
    answers "no photos" and a device that is switched off must never look the
    same to the caller.
    """
    cfg = cfg or frappe.get_single("ZKTeco Config")
    if use_cache:
        cached = frappe.cache().get_value(PHOTO_CACHE_KEY)
        if cached:
            return cached

    photos = _fetch_device_photos(cfg)

    if photos:
        frappe.cache().set_value(PHOTO_CACHE_KEY, photos, expires_in_sec=PHOTO_CACHE_TTL)
    return photos


def _fetch_device_photos(cfg):
    """Read the device's photo table, page by page."""
    photos = {}
    base = _device_base(cfg)
    page = 1
    total = None
    collected = 0

    while page <= MAX_PHOTO_PAGES:
        payload = _get_photo_page(base, page)

        rows = payload.get("data") or []
        if total is None:
            total = payload.get("count") or 0

        for row in rows:
            code = str(row.get("get_emp_code") or "").strip()
            bio_photo = (row.get("bio_photo") or "").strip()
            if not code or not bio_photo:
                continue
            photos[code] = {
                "emp_code": code,
                "bio_photo": bio_photo,
                "first_name": (row.get("first_name") or "").strip(),
                "last_name": (row.get("last_name") or "").strip(),
                "register_time": row.get("register_time"),
            }

        collected += len(rows)
        if not rows:
            break
        if total and collected >= total:
            break
        page += 1

    return photos


def _get_photo_page(base, page):
    """One page of the photo table, with a token refresh when it has expired.

    The device's JWT lives 300 seconds. A run that walks 77 photos can
    easily outlast it, and a 401 must not be mistaken for "the device has no
    photos".
    """
    last_error = None
    for attempt in (1, 2):
        try:
            resp = requests.get(
                base + PHOTO_TABLE_ENDPOINT,
                headers=_auth_headers(),
                params={"page": page, "limit": PHOTO_PAGE_SIZE},
                timeout=30,
            )
        except Exception as e:
            last_error = e
            if attempt == 2:
                raise DeviceUnavailable(f"could not reach the device: {e}")
            continue

        if resp.status_code == 401 and attempt == 1:
            # the token expired mid-run - drop it and ask for a new one
            frappe.cache().delete_value(JWT_CACHE_KEY)
            continue

        try:
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            last_error = e
            if attempt == 2:
                raise DeviceUnavailable(f"the device returned an error: {e}")

    raise DeviceUnavailable(f"could not read the device: {last_error}")


def download_photo(cfg, bio_photo):
    """Download one photo from the device. Returns the bytes, or None."""
    url = photo_url(cfg, bio_photo)
    if not url:
        return None

    for attempt in (1, 2):
        try:
            resp = requests.get(url, headers=_auth_headers(), timeout=30)
        except Exception:
            return None

        if resp.status_code == 401 and attempt == 1:
            # the token expired mid-run - drop it and ask for a new one
            frappe.cache().delete_value(JWT_CACHE_KEY)
            continue

        try:
            resp.raise_for_status()
        except Exception:
            return None

        content = resp.content
        if not _is_image(content):
            return None
        return content

    return None


def _device_photo_url(employee):
    """The picture the device has for this employee.

    On a site where the Aadhaar QR feature is on, the device picture is kept
    in its own field, so it can be compared with the device even while the
    Aadhaar picture is the one on show.
    """
    if _zkteco_photo_field_available():
        return frappe.db.get_value("Employee", employee, "zkteco_photo")
    return frappe.db.get_value("Employee", employee, "image")


def _current_image_hash(employee):
    """content_hash of the picture currently on the Employee (None if there is none)."""
    url = _device_photo_url(employee)
    if not url:
        return None, None
    file_row = frappe.db.get_value(
        "File", {"file_url": url}, ["name", "content_hash", "file_name"], as_dict=True
    )
    if not file_row:
        return url, None
    return url, file_row.content_hash


def _device_stamp(photo):
    """The device's 'when was this photo registered' stamp, normalised.

    ``None`` when the device did not give one - in that case the photo has to
    be downloaded to find out whether it changed.
    """
    return _normalise_stamp((photo or {}).get("register_time"))


def _photo_fields_available():
    """The tracking fields live in a patch, so a site that has not migrated
    since this feature landed does not have them yet. Every read and write of
    them has to survive that."""
    if not hasattr(frappe.local, "zkteco_photo_fields"):
        frappe.local.zkteco_photo_fields = frappe.db.has_column(
            "Employee", "zkteco_photo_registered_at"
        )
    return frappe.local.zkteco_photo_fields


def _applied_stamp(employee):
    """The stamp of the picture currently on the Employee."""
    if not _photo_fields_available():
        return None
    return _normalise_stamp(
        frappe.db.get_value("Employee", employee, "zkteco_photo_registered_at")
    )


def _remember_stamp(employee, device_stamp, bio_photo):
    """Write the device's stamp next to the picture."""
    if not _photo_fields_available():
        return
    if device_stamp:
        frappe.db.set_value(
            "Employee",
            employee,
            "zkteco_photo_registered_at",
            device_stamp,
            update_modified=False,
        )
    if bio_photo:
        frappe.db.set_value(
            "Employee", employee, "zkteco_photo_path", bio_photo, update_modified=False
        )


def _delete_superseded_photos(employee, keep_file_name):
    """Remove the zkteco picture this one replaced - but only ours, and only
    when nothing else still points at it."""
    removed = []
    user_id = frappe.db.get_value("Employee", employee, "user_id")
    for row in frappe.db.sql(
        """SELECT name, file_name, file_url FROM `tabFile`
           WHERE file_name LIKE %s
             AND ((attached_to_doctype='Employee' AND attached_to_name=%s)
               OR (attached_to_doctype='User' AND attached_to_name=%s))""",
        (FILE_PREFIX + "%", employee, user_id or "\0none\0"),
        as_dict=True,
    ):
        if row.file_name == keep_file_name:
            continue
        # another Employee or User may still use this exact file
        if frappe.db.exists("Employee", {"image": row.file_url}) or frappe.db.exists(
            "User", {"user_image": row.file_url}
        ):
            continue
        # the picture may be kept aside for the HR manager to choose from
        if _zkteco_photo_field_available() and frappe.db.exists(
            "Employee", {"zkteco_photo": row.file_url}
        ):
            continue
        frappe.delete_doc("File", row.name, ignore_permissions=True)
        removed.append(row.file_name)
    return removed


def _set_user_image(employee, user_id, url):
    """Make sure the linked User carries the picture too.

    ERPNext already does this in ``Employee.update_user()``, but that path is
    skipped when the Employee save fails validation, and it only fires for an
    employee that actually has a user. This is the belt to that braces.
    """
    if not user_id:
        return False
    current = frappe.db.get_value("User", user_id, "user_image")
    if current == url:
        return False
    frappe.db.set_value("User", user_id, "user_image", url, update_modified=False)
    return True


def _photo_source_field_available():
    """The Employee.photo_source column belongs to the Aadhaar QR feature
    (gravures_custom) and only exists on a site where that feature is on."""
    if not hasattr(frappe.local, "zkteco_photo_source_field"):
        frappe.local.zkteco_photo_source_field = frappe.db.has_column("Employee", "photo_source")
    return frappe.local.zkteco_photo_source_field


def _zkteco_photo_field_available():
    """The Employee.zkteco_photo column belongs to the Aadhaar QR feature
    (gravures_custom) and only exists on a site where that feature is on.

    On such a site the device picture is kept separately from the picture
    that is on show, so the HR manager can choose between the two.
    """
    if not hasattr(frappe.local, "zkteco_photo_field"):
        frappe.local.zkteco_photo_field = frappe.db.has_column("Employee", "zkteco_photo")
    return frappe.local.zkteco_photo_field


def _photo_source(employee):
    """Which picture of this employee is the official one."""
    if not _photo_source_field_available():
        return ""
    try:
        return frappe.db.get_value("Employee", employee, "photo_source") or ""
    except Exception:
        return ""


def _device_photo_may_be_shown(employee):
    """True when the device picture may replace the one on show.

    It may, unless the HR manager picked the Aadhaar picture or a picture
    somebody uploaded by hand.
    """
    source = _photo_source(employee)
    if source in ("", "ZKTeco"):
        return True
    if source == "Aadhaar":
        # an Aadhaar picture that is not there cannot be protected
        if not frappe.db.has_column("Employee", "aadhaar_photo"):
            return False
        return not frappe.db.get_value("Employee", employee, "aadhaar_photo")
    return False


def _remember_photo_source(doc):
    """Note that the picture on the Employee is the device's picture."""
    if not _photo_source_field_available():
        return
    try:
        if not doc.get("photo_source"):
            doc.photo_source = "ZKTeco"
    except Exception:
        pass


def _remember_photo_source_db(employee):
    """Note in the database that the picture on the Employee is the device's."""
    if not _photo_source_field_available():
        return
    try:
        if not frappe.db.get_value("Employee", employee, "photo_source"):
            frappe.db.set_value(
                "Employee", employee, "photo_source", "ZKTeco", update_modified=False
            )
    except Exception:
        pass


def sync_employee_photo(employee, emp_code, cfg=None, roster=None, dry_run=False, fresh=False):
    """Put the device's photo for ``emp_code`` onto ``employee``.

    ``fresh=True`` re-reads the device's photo index instead of using the
    cached one. The auto-create path needs that: a person hired an hour ago
    is not in an index that was cached an hour ago.

    Returns one of: ``updated``, ``unchanged``, ``no_photo``, ``name_mismatch``,
    ``device_name_conflict``, ``download_failed`` or ``error``.

    ``aadhaar_managed`` means the Employee carries the Aadhaar photo (the
    photo_source field of the Aadhaar QR feature) and the device picture was
    left alone.
    """
    cfg = cfg or frappe.get_single("ZKTeco Config")
    emp_code = str(emp_code or "").strip()

    # An Aadhaar photo on the Employee wins over the device's picture - but
    # the device picture is still fetched and kept, so the HR manager can
    # switch back and forth at any time.
    device_photo_may_be_shown = _device_photo_may_be_shown(employee)

    try:
        photos = get_device_photos(cfg, use_cache=not fresh)
    except DeviceUnavailable:
        return "device_unreachable"
    photo = photos.get(emp_code)
    if not photo:
        return "no_photo"
    roster = roster if roster is not None else get_device_roster(cfg)
    person = (roster or {}).get(emp_code) or {}

    device_name = f"{photo.get('first_name') or ''} {photo.get('last_name') or ''}".strip()
    roster_name = f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip()

    # The photo table and the roster are two different tables on the device.
    # If they disagree about who this person is, something is wrong upstream
    # and the picture must not be trusted.
    if device_name and roster_name and not _same_person(device_name, roster_name):
        return "device_name_conflict"

    erp_name = frappe.db.get_value("Employee", employee, "employee_name") or ""
    if device_name and erp_name and not _same_person(device_name, erp_name):
        return "name_mismatch"

    # THE POINT OF THIS MODULE: a photo that has not changed must not be
    # downloaded again. The device stamps every photo with the time it was
    # registered; if that stamp is the one already stored on the Employee,
    # the picture on disk is still the device's picture.
    device_stamp = _device_stamp(photo)
    if device_stamp and _applied_stamp(employee) == device_stamp:
        current_url = _device_photo_url(employee)
        if current_url:
            user_id = frappe.db.get_value("Employee", employee, "user_id")
            if (
                device_photo_may_be_shown
                and user_id
                and not frappe.db.get_value("User", user_id, "user_image")
            ):
                _set_user_image(employee, user_id, current_url)
            return "unchanged"

    content = download_photo(cfg, photo.get("bio_photo"))
    if not content:
        return "download_failed"

    content_hash = get_content_hash(content)
    current_url, current_hash = _current_image_hash(employee)
    if current_hash and current_hash == content_hash:
        # Same picture already on the employee - only the bookkeeping is
        # missing (this happens for photos applied before the stamp existed).
        _remember_stamp(employee, device_stamp, photo.get("bio_photo"))
        user_id = frappe.db.get_value("Employee", employee, "user_id")
        if (
            device_photo_may_be_shown
            and user_id
            and not frappe.db.get_value("User", user_id, "user_image")
        ):
            _set_user_image(employee, user_id, current_url)
        return "unchanged"

    if dry_run:
        return "updated"

    keep_separately = _zkteco_photo_field_available()
    file_doc = save_file(
        fname=f"{FILE_PREFIX}{emp_code}.jpg",
        content=content,
        dt="Employee",
        dn=employee,
        folder=ATTACH_FOLDER,
        decode=False,
        is_private=0,
        df="zkteco_photo" if keep_separately else "image",
    )
    url = file_doc.file_url

    user_id = frappe.db.get_value("Employee", employee, "user_id")

    # The proper Frappe way first: saving the Employee makes ERPNext copy the
    # picture onto the linked User by itself.
    try:
        doc = frappe.get_doc("Employee", employee)
        if keep_separately:
            doc.zkteco_photo = url
        if device_photo_may_be_shown:
            doc.image = url
            _remember_photo_source(doc)
        doc.save(ignore_permissions=True)
    except Exception:
        # A dirty Employee record (duplicate user, disabled user, bad dates)
        # must not stop the picture from landing.
        if keep_separately:
            frappe.db.set_value("Employee", employee, "zkteco_photo", url, update_modified=False)
        if device_photo_may_be_shown:
            frappe.db.set_value("Employee", employee, "image", url, update_modified=False)
            _remember_photo_source_db(employee)

    if device_photo_may_be_shown:
        _set_user_image(employee, user_id, url)
    _remember_stamp(employee, device_stamp, photo.get("bio_photo"))

    _delete_superseded_photos(employee, file_doc.file_name)

    frappe.db.commit()
    return "updated" if device_photo_may_be_shown else "aadhaar_managed"


def sync_profile_photos(dry_run=False):
    """Fetch every device photo onto its Employee (and the Employee's User).

    Idempotent: an employee whose picture is already the device's picture is
    left completely alone.
    """
    cfg = frappe.get_single("ZKTeco Config")
    report = {
        "enabled": 0,
        "device_photos": 0,
        "roster_size": 0,
        "updated": [],
        "unchanged": [],
        "skipped": [],
        "errors": [],
        "users_updated": 0,
        "started_at": now_datetime(),
    }

    if not cfg.get("sync_profile_photos"):
        report["skipped"].append({"reason": "sync_profile_photos is disabled in ZKTeco Config"})
        return report

    report["enabled"] = 1

    try:
        photos = get_device_photos(cfg, use_cache=False)
        roster = get_device_roster(cfg, use_cache=False)
    except DeviceUnavailable as e:
        report["errors"].append({"reason": f"the device could not be read: {e}"})
        return report
    except Exception as e:
        report["errors"].append({"reason": f"device unreachable: {e}"})
        return report

    report["device_photos"] = len(photos)
    report["roster_size"] = len(roster or {})

    for code in sorted(photos, key=lambda c: int(c) if c.isdigit() else 0):
        photo = photos[code]
        employee = find_employee_by_code(code, roster)
        if not employee:
            report["skipped"].append({"code": code, "reason": "no Employee for this device code"})
            continue

        try:
            status = sync_employee_photo(employee, code, cfg, roster, dry_run=dry_run)
        except Exception as e:
            report["errors"].append({"code": code, "employee": employee, "reason": str(e)})
            continue

        if status == "updated":
            report["updated"].append({"code": code, "employee": employee})
            user_id = frappe.db.get_value("Employee", employee, "user_id")
            if user_id and frappe.db.get_value("User", user_id, "user_image"):
                report["users_updated"] += 1
        elif status == "unchanged":
            report["unchanged"].append({"code": code, "employee": employee})
        else:
            report["skipped"].append(
                {
                    "code": code,
                    "employee": employee,
                    "reason": status,
                    "device_name": f"{photo.get('first_name') or ''} {photo.get('last_name') or ''}".strip(),
                    "erp_name": frappe.db.get_value("Employee", employee, "employee_name"),
                }
            )

    report["finished_at"] = now_datetime()
    return report


def scheduled_photo_sync():
    """Scheduler entry. Never raises - a dead device must not spam the log."""
    try:
        report = sync_profile_photos()
        frappe.logger().info(
            f"ZKTeco photo sync: {len(report['updated'])} updated, "
            f"{len(report['unchanged'])} unchanged, {len(report['skipped'])} skipped, "
            f"{len(report['errors'])} errors"
        )
        if report["errors"]:
            frappe.log_error(
                "\n".join(str(e) for e in report["errors"]),
                "ZKTeco Photo Sync",
            )
    except Exception as e:
        frappe.log_error(f"ZKTeco photo sync failed: {e}", "ZKTeco Photo Sync")
