"""Tests for the ZKTeco / EasyTime Pro profile-picture sync.

WHAT THESE TESTS PIN DOWN
--------------------------
1. The device serves the face photo from its own photo table and its own
   file store - NOT from the personnel roster (which carries no picture at
   all, only `face: "-"` / `vl_face: "Ver 35:1"` placeholders).
2. A face must NEVER land on the wrong Employee. Every photo is matched on
   the device code AND cross-checked against the Employee's name.
3. The picture has to reach BOTH the Employee (`image`) and the linked User
   (`user_image`), because those are the two lists the user asked for.
4. The sync is idempotent: running it twice must not write anything the
   second time.
"""
import io
import unittest
from unittest.mock import MagicMock, patch

import frappe

from kreativ_attendance.attendance import zkteco_photos


def _make_jpeg(shade=0):
    """A REAL jpeg.

    Frappe strips EXIF from uploaded images with PIL, so a fake byte string
    with the right magic bytes is not enough - PIL has to be able to open it.
    """
    from PIL import Image

    img = Image.new("RGB", (32, 32), (shade % 255, 80, 140))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


JPEG = _make_jpeg(10)
JPEG_CHANGED = _make_jpeg(200)

# Every Employee this file creates is named with this prefix. A real employee
# can never be called TESTZKTECO*, so the cleanup below can find every row it
# made - including the ones where the photo was REFUSED and no photo path was
# ever written. An earlier version of this file used real employee names
# ("UMESHBHAI CHAUHAN", "GAUTAM KUMAR") and cleaned up only on the mock
# photo path, so the rows where the photo was refused survived every run.
TEST_NAME_PREFIX = "TESTZKTECO"


def _person(tag, last="ALPHA"):
    """A first/last name pair that can never belong to a real employee."""
    return f"{TEST_NAME_PREFIX}{tag}", last


def _clean_up_test_rows():
    """Remove the rows a previous run of this file left behind.

    `sync_employee_photo` commits, so a rolled-back test transaction does not
    undo everything it wrote. Two markers are used, because either one alone
    misses rows:

    - the Employee NAME (TESTZKTECO*) - catches every row, including the ones
      where the photo was refused and no photo path was written;
    - the MOCK photo path ("biophoto/x/...") - a real device path always
      starts with the company's id ("biophoto/6b969e80..."), so this catches
      a row that somehow ended up with a picture but a different name.
    """
    for name, image in frappe.db.sql(
        """SELECT name, image FROM `tabEmployee`
           WHERE employee_name LIKE %s OR zkteco_photo_path LIKE 'biophoto/x/%%'""",
        (f"{TEST_NAME_PREFIX}%",),
    ):
        if image:
            for (file_name,) in frappe.db.sql(
                "SELECT name FROM `tabFile` WHERE file_url=%s", image
            ):
                frappe.delete_doc("File", file_name, ignore_permissions=True)
        frappe.db.set_value("Employee", name, "user_id", None, update_modified=False)
        frappe.delete_doc("Employee", name, ignore_permissions=True, force=True)

    for (name,) in frappe.db.sql(
        "SELECT name FROM `tabUser` WHERE email LIKE 'test.picture.user%@kreativ.com'"
    ):
        for (file_name,) in frappe.db.sql(
            "SELECT name FROM `tabFile` WHERE attached_to_doctype='User' AND attached_to_name=%s",
            name,
        ):
            frappe.delete_doc("File", file_name, ignore_permissions=True)
        frappe.delete_doc("User", name, ignore_permissions=True, force=True)

    frappe.db.commit()

DEVICE_TABLE_PAYLOAD = {
    "code": 0,
    "msg": "ok",
    "count": 2,
    "data": [
        {
            "id": "77",
            "get_emp_code": "137",
            "first_name": "UMESHBHAI",
            "last_name": "CHAUHAN",
            "email": "-",
            "user_photo": "6b969e80f3ff11e9afc7acde48001122/137",
            "bio_photo": "biophoto/6b969e80f3ff11e9afc7acde48001122/137.jpg",
            "register_time": "2026-12-13 18:00:40",
        },
        {
            "id": "78",
            "get_emp_code": "138",
            "first_name": "SOMEONE",
            "last_name": "ELSE",
            "user_photo": "6b969e80f3ff11e9afc7acde48001122/138",
            "bio_photo": "biophoto/6b969e80f3ff11e9afc7acde48001122/138.jpg",
            "register_time": "2026-12-13 18:00:40",
        },
    ],
}


def fake_response(payload=None, content=b"", status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.headers = {"content-type": "image/jpeg"}
    resp.json.return_value = payload or {}
    resp.raise_for_status.return_value = None
    return resp


class TestPhotoIndex(unittest.TestCase):
    """The device's photo table is read and turned into {code: photo}."""

    def test_photo_url_is_files_plus_bio_photo(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        url = zkteco_photos.photo_url(
            cfg, "biophoto/6b969e80f3ff11e9afc7acde48001122/137.jpg"
        )
        self.assertEqual(
            url,
            "http://10.0.0.1:8081/files/biophoto/6b969e80f3ff11e9afc7acde48001122/137.jpg",
        )

    def test_the_photo_table_is_the_source(self):
        """`bio_photo` is the field that works; `user_photo` 404s on the device."""
        self.assertEqual(
            zkteco_photos.PHOTO_TABLE_ENDPOINT, "/iclock/biophoto/table/"
        )
        self.assertEqual(zkteco_photos.PHOTO_FILE_PREFIX, "/files/")

    def test_get_device_photos_parses_the_table(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={"Authorization": "JWT x"}), \
             patch.object(zkteco_photos.requests, "get", return_value=fake_response(DEVICE_TABLE_PAYLOAD)):
            photos = zkteco_photos.get_device_photos(cfg, use_cache=False)

        self.assertEqual(sorted(photos), ["137", "138"])
        self.assertEqual(
            photos["137"]["bio_photo"], "biophoto/6b969e80f3ff11e9afc7acde48001122/137.jpg"
        )
        self.assertEqual(photos["137"]["first_name"], "UMESHBHAI")
        self.assertEqual(photos["137"]["last_name"], "CHAUHAN")

    def test_rows_without_a_photo_are_skipped(self):
        payload = {
            "count": 1,
            "data": [{"get_emp_code": "9", "bio_photo": "", "first_name": "X"}],
        }
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", return_value=fake_response(payload)):
            photos = zkteco_photos.get_device_photos(cfg, use_cache=False)
        self.assertEqual(photos, {})

    def test_an_unreachable_device_is_not_an_empty_device(self):
        """The behaviour changed on purpose: an unreachable device RAISES, so
        a caller can never mistake it for "the device has no photos"."""
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", side_effect=OSError("boom")):
            with self.assertRaises(zkteco_photos.DeviceUnavailable):
                zkteco_photos.get_device_photos(cfg, use_cache=False)


class TestADeadDeviceIsNotAnEmptyDevice(unittest.TestCase):
    """"The device has no photos" and "the device is switched off" must never
    look the same. An empty list used to mark every employee as "no photo"
    and the job reported success while doing nothing."""

    def test_an_unreachable_device_raises(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", side_effect=OSError("boom")):
            with self.assertRaises(zkteco_photos.DeviceUnavailable):
                zkteco_photos.get_device_photos(cfg, use_cache=False)

    def test_an_http_error_raises(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        resp = fake_response()
        resp.raise_for_status.side_effect = RuntimeError("500 Server Error")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", return_value=resp):
            with self.assertRaises(zkteco_photos.DeviceUnavailable):
                zkteco_photos.get_device_photos(cfg, use_cache=False)

    def test_an_expired_token_is_refreshed_and_the_page_retried(self):
        """The device's JWT lives 300 seconds. A run that walks 77 photos can
        outlast it, and a 401 must not be mistaken for "no photos"."""
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        unauthorized = fake_response(status_code=401)
        ok = fake_response(DEVICE_TABLE_PAYLOAD)

        with patch.object(zkteco_photos, "_auth_headers", return_value={}) as headers, \
             patch.object(zkteco_photos, "frappe") as fake_frappe, \
             patch.object(zkteco_photos.requests, "get", side_effect=[unauthorized, ok]) as get:
            fake_frappe.cache.return_value.get_value.return_value = None
            photos = zkteco_photos.get_device_photos(cfg, use_cache=False)

        self.assertEqual(sorted(photos), ["137", "138"])
        self.assertEqual(get.call_count, 2)
        fake_frappe.cache.return_value.delete_value.assert_called_once_with(
            zkteco_photos.JWT_CACHE_KEY
        )

    def test_the_employee_sync_reports_the_dead_device(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(
            zkteco_photos,
            "get_device_photos",
            side_effect=zkteco_photos.DeviceUnavailable("device is off"),
        ):
            status = zkteco_photos.sync_employee_photo("HR-EMP-1", "1", cfg, {})
        self.assertEqual(status, "device_unreachable")


class TestStampComparison(unittest.TestCase):
    """The stamp comes from the device as a string and comes back from MySQL
    as a datetime. Comparing them directly is ALWAYS false, which would mean
    every photo is downloaded again on every run."""

    def test_a_string_and_a_datetime_are_the_same_stamp(self):
        import datetime

        self.assertEqual(
            zkteco_photos._normalise_stamp("2026-12-13 18:00:40"),
            zkteco_photos._normalise_stamp(datetime.datetime(2026, 12, 13, 18, 0, 40)),
        )

    def test_an_empty_stamp_is_none(self):
        self.assertIsNone(zkteco_photos._normalise_stamp(None))
        self.assertIsNone(zkteco_photos._normalise_stamp(""))


class TestDownload(unittest.TestCase):
    def test_a_jpeg_is_accepted(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", return_value=fake_response(content=JPEG)):
            self.assertEqual(
                zkteco_photos.download_photo(cfg, "biophoto/x/1.jpg"), JPEG
            )

    def test_an_html_error_page_is_rejected(self):
        """The device answers a missing photo with an HTML 404 body. Storing
        that as a 'profile picture' would break the desk."""
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(
                 zkteco_photos.requests,
                 "get",
                 return_value=fake_response(content=b"<html>404 Not Found</html>"),
             ):
            self.assertIsNone(zkteco_photos.download_photo(cfg, "biophoto/x/1.jpg"))

    def test_a_network_error_is_rejected(self):
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")
        with patch.object(zkteco_photos, "_auth_headers", return_value={}), \
             patch.object(zkteco_photos.requests, "get", side_effect=OSError("boom")):
            self.assertIsNone(zkteco_photos.download_photo(cfg, "biophoto/x/1.jpg"))


class TestNameSafety(unittest.TestCase):
    """A face must never land on the wrong Employee."""

    def setUp(self):
        _clean_up_test_rows()

    def tearDown(self):
        _clean_up_test_rows()

    def _employee(self, name, employee_name, user_id=None):
        # ERPNext rebuilds `employee_name` from first/middle/last on every
        # save, so the helper has to split the name the same way - otherwise
        # the name check under test never sees the name it was given.
        parts = (employee_name or "").split(" ", 1)
        emp = frappe.get_doc(
            {
                "doctype": "Employee",
                "employee_name": employee_name,
                "first_name": parts[0],
                "last_name": parts[1] if len(parts) > 1 else "",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2024-01-01",
                "company": frappe.db.get_value("Company", {"is_group": 0}, "name"),
            }
        ).insert(ignore_permissions=True)
        if user_id:
            frappe.db.set_value("Employee", emp.name, "user_id", user_id)
        return emp.name

    def test_a_mismatched_name_is_refused(self):
        first, last = _person("A")
        emp = self._employee("TEST-PHOTO-A", f"{first} {last}")
        photos = {
            "120": {
                "emp_code": "120",
                "bio_photo": "biophoto/x/120.jpg",
                "first_name": "SOMEONE",
                "last_name": "ELSE",
            }
        }
        roster = {"120": {"first_name": "SOMEONE", "last_name": "ELSE"}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG) as dl:
            status = zkteco_photos.sync_employee_photo(emp, "120", cfg, roster)

        self.assertEqual(status, "name_mismatch")
        dl.assert_not_called()
        self.assertFalse(frappe.db.get_value("Employee", emp, "image"))

    def test_a_conflict_between_the_photo_table_and_the_roster_is_refused(self):
        """Two different device tables disagreeing about who this is means
        something is wrong upstream - the picture cannot be trusted."""
        first, last = _person("B")
        emp = self._employee("TEST-PHOTO-B", f"{first} {last}")
        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": first,
                "last_name": last,
            }
        }
        roster = {"137": {"first_name": "TOTALLY", "last_name": "DIFFERENT"}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG) as dl:
            status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        self.assertEqual(status, "device_name_conflict")
        dl.assert_not_called()

    def test_a_matching_name_is_accepted(self):
        first, last = _person("C")
        emp = self._employee("TEST-PHOTO-C", f"{first} {last}")
        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": first,
                "last_name": last,
            }
        }
        roster = {"137": {"first_name": first, "last_name": last}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG):
            status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        self.assertEqual(status, "updated")
        self.assertTrue(frappe.db.get_value("Employee", emp, "image"))

    def test_the_second_run_changes_nothing(self):
        first, last = _person("D")
        emp = self._employee("TEST-PHOTO-D", f"{first} {last}")
        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": first,
                "last_name": last,
            }
        }
        roster = {"137": {"first_name": first, "last_name": last}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG):
            first_status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)
            image_after_first = frappe.db.get_value("Employee", emp, "image")
            second_status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        self.assertEqual(first_status, "updated")
        self.assertEqual(second_status, "unchanged")
        self.assertEqual(frappe.db.get_value("Employee", emp, "image"), image_after_first)

    def test_an_unchanged_photo_is_NOT_downloaded_again(self):
        """THE WHOLE POINT. The device stamps each photo with the time it was
        registered. If that stamp is the one already stored on the Employee,
        the picture on disk is still the device's picture - so the daily job
        must not download it again."""
        if not zkteco_photos._photo_fields_available():
            self.skipTest("the photo tracking fields are not on this site yet")

        first, last = _person("E")
        emp = self._employee("TEST-PHOTO-E", f"{first} {last}")
        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": first,
                "last_name": last,
                "register_time": "2026-12-13 18:00:40",
            }
        }
        roster = {"137": {"first_name": first, "last_name": last}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG):
            zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        # the stamp is now on the employee
        self.assertEqual(
            zkteco_photos._normalise_stamp(
                frappe.db.get_value("Employee", emp, "zkteco_photo_registered_at")
            ),
            "2026-12-13 18:00:40",
        )

        # second run: the device must not be asked for the bytes again
        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG) as dl:
            status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        self.assertEqual(status, "unchanged")
        dl.assert_not_called()

    def test_a_changed_photo_is_downloaded_again(self):
        """When the device registers a NEW picture the stamp moves, and the
        new picture has to be fetched."""
        if not zkteco_photos._photo_fields_available():
            self.skipTest("the photo tracking fields are not on this site yet")

        first, last = _person("F")
        emp = self._employee("TEST-PHOTO-F", f"{first} {last}")
        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": first,
                "last_name": last,
                "register_time": "2026-12-13 18:00:40",
            }
        }
        roster = {"137": {"first_name": first, "last_name": last}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG):
            zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        # the device re-registers the same person with a newer picture
        photos["137"]["register_time"] = "2026-12-14 09:00:00"

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG_CHANGED) as dl:
            status = zkteco_photos.sync_employee_photo(emp, "137", cfg, roster)

        self.assertEqual(status, "updated")
        dl.assert_called_once()
        self.assertEqual(
            zkteco_photos._normalise_stamp(
                frappe.db.get_value("Employee", emp, "zkteco_photo_registered_at")
            ),
            "2026-12-14 09:00:00",
        )


class TestEmployeeAndUser(unittest.TestCase):
    """The picture has to reach BOTH lists."""

    def setUp(self):
        _clean_up_test_rows()

    def tearDown(self):
        _clean_up_test_rows()

    def test_the_picture_lands_on_the_employee_and_on_the_linked_user(self):
        employee_name = f"{TEST_NAME_PREFIX} PICTURE USER"
        email = f"test.picture.user+{frappe.generate_hash(length=6)}@kreativ.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": TEST_NAME_PREFIX,
                "last_name": "PICTURE USER",
                "enabled": 1,
                "send_welcome_email": 0,
            }
        ).insert(ignore_permissions=True)

        emp = frappe.get_doc(
            {
                "doctype": "Employee",
                "employee_name": employee_name,
                "first_name": TEST_NAME_PREFIX,
                "last_name": "PICTURE USER",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2024-01-01",
                "company": frappe.db.get_value("Company", {"is_group": 0}, "name"),
                "user_id": user.name,
            }
        ).insert(ignore_permissions=True)

        photos = {
            "137": {
                "emp_code": "137",
                "bio_photo": "biophoto/x/137.jpg",
                "first_name": TEST_NAME_PREFIX,
                "last_name": "PICTURE USER",
            }
        }
        roster = {"137": {"first_name": TEST_NAME_PREFIX, "last_name": "PICTURE USER"}}
        cfg = frappe._dict(server_ip="10.0.0.1", server_port="8081")

        with patch.object(zkteco_photos, "get_device_photos", return_value=photos), \
             patch.object(zkteco_photos, "download_photo", return_value=JPEG):
            status = zkteco_photos.sync_employee_photo(emp.name, "137", cfg, roster)

        self.assertEqual(status, "updated")
        employee_image = frappe.db.get_value("Employee", emp.name, "image")
        user_image = frappe.db.get_value("User", user.name, "user_image")

        self.assertTrue(employee_image, "Employee.image was not set")
        self.assertEqual(
            user_image, employee_image, "the User did not get the Employee's picture"
        )
        # the file really is on disk and really is a jpeg
        file_name = employee_image.rsplit("/", 1)[-1]
        path = frappe.get_site_path("public", "files", file_name)
        self.assertTrue(
            frappe.os.path.exists(path),
            f"the picture file is not on disk ({employee_image} -> {path})",
        )
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(3), b"\xff\xd8\xff")


class TestConfigGate(unittest.TestCase):
    def test_the_sync_is_off_unless_the_config_says_otherwise(self):
        """A site that has never asked for profile pictures must not get them."""
        cfg = frappe.get_single("ZKTeco Config")
        original = cfg.get("sync_profile_photos")
        cfg.db_set("sync_profile_photos", 0)
        try:
            report = zkteco_photos.sync_profile_photos()
        finally:
            cfg.db_set("sync_profile_photos", original)

        self.assertEqual(report["enabled"], 0)
        self.assertEqual(report["updated"], [])


class TestAutoCreateGetsAPhoto(unittest.TestCase):
    def test_the_auto_create_path_attaches_the_photo(self):
        """A person auto-created from a punch must land with their face, not
        as a blank row."""
        import inspect

        from kreativ_attendance.attendance import zkteco_sync

        source = inspect.getsource(zkteco_sync.auto_create_employee_from_transaction)
        self.assertIn(
            "sync_employee_photo",
            source,
            "auto_create_employee_from_transaction() must fetch the device photo",
        )
        self.assertIn(
            "except",
            source,
            "a photo failure must never undo the employee that was created",
        )
