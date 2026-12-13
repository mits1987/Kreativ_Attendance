# Copyright (c) 2026, Mitesh and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class ZKTecoConfig(Document):
	@frappe.whitelist()
	def test_connection(self):
		"""The form's "Test Connection" button calls the DOCUMENT method.

		`frappe.call` with a dotted path goes through
		`override_whitelisted_methods`, but `frm.call("test_connection")` on a
		Single calls `run_doc_method`, which looks the method up on the
		document. Without this method the button died with
		"'ZKTecoConfig' object has no attribute 'test_connection'".
		"""
		from kreativ_attendance.attendance.zkteco_sync import test_connection

		return test_connection()

	@frappe.whitelist()
	def sync_profile_photos(self):
		"""Fetch every device face photo onto its Employee (and the Employee's User).

		The button on the form calls the DOCUMENT method (same reason as
		`test_connection` above), so this must live on the document class.
		"""
		from kreativ_attendance.attendance.zkteco_photos import sync_profile_photos

		return sync_profile_photos()
