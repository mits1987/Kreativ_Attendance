"""Add the ZKTeco photo-tracking fields to Employee.

WHY
---
The device tells us WHEN a face photo was registered on it
(`register_time` in the biophoto table). Without that stamp stored next to
the picture, every sync would have to download all ~77 photos just to find
out whether anything changed - 77 requests a day for a photo that has not
moved.

With the stamp on the Employee, an unchanged photo costs ZERO downloads:
the daily job reads the device's photo index (one request), compares the
register_time with the one stored here, and only downloads when they differ.

The fields are bookkeeping only - nothing in the payroll or attendance maths
reads them.
"""
import frappe


def execute():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields(
        {
            "Employee": [
                {
                    "fieldname": "zkteco_photo_registered_at",
                    "fieldtype": "Datetime",
                    "label": "ZKTeco Photo Registered At",
                    "insert_after": "attendance_device_id",
                    "read_only": 1,
                    "no_copy": 1,
                    "description": "When the device registered the profile picture now on this employee. Used to skip re-downloading a picture that has not changed.",
                },
                {
                    "fieldname": "zkteco_photo_path",
                    "fieldtype": "Data",
                    "label": "ZKTeco Photo Path",
                    "insert_after": "zkteco_photo_registered_at",
                    "read_only": 1,
                    "no_copy": 1,
                    "description": "The path of the profile picture on the device (its biophoto table).",
                },
            ]
        },
        ignore_validate=True,
    )

    print("Custom fields 'ZKTeco Photo Registered At' and 'ZKTeco Photo Path' created on Employee.")
