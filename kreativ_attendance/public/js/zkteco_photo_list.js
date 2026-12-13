// ---------------------------------------------------------------------------
// Face photos in the Employee and User lists.
//
// Frappe's list grid has no slot for an `Attach Image` field: only fields
// of type "Image" render as a thumbnail, and Attach Image cannot be added
// as a list column at all. The photo value is already part of every row's
// payload (`meta.image_field` is added to the fetched fields), so showing
// the face in the list costs no extra server call.
//
// Registered through the `doctype_list_js` hook of kreativ_attendance, which
// is installed only on the sites that talk to a ZKTeco device. It never
// touches a site without the device.
//
// If Frappe's row markup changes, the lookup below simply finds nothing and
// no avatar is drawn - the list keeps working, just without the picture.
// ---------------------------------------------------------------------------

(function () {
	const PHOTO_FIELDS = {
		Employee: "image",
		User: "user_image",
	};

	const STYLE_ID = "zkteco-photo-list-style";

	function ensure_style() {
		if (document.getElementById(STYLE_ID)) {
			return;
		}
		const style = document.createElement("style");
		style.id = STYLE_ID;
		style.textContent =
			".zkteco-list-avatar {" +
			"width: 26px; height: 26px; border-radius: 50%; object-fit: cover;" +
			"margin-right: 8px; vertical-align: middle; flex-shrink: 0;" +
			"background: var(--surface-color-2, #f5f5f5);" +
			"}";
		document.head.appendChild(style);
	}

	function install(doctype, fieldname) {
		if (!frappe.listview_settings) {
			frappe.listview_settings = {};
		}

		const settings = (frappe.listview_settings[doctype] =
			frappe.listview_settings[doctype] || {});

		// the doctype's list code can be evaluated more than once in a page
		// lifetime - never install twice
		if (settings.__zkteco_photo_avatar) {
			return;
		}
		settings.__zkteco_photo_avatar = true;

		const previous_onload = settings.onload;

		settings.onload = function (listview) {
			if (previous_onload) {
				previous_onload.call(this, listview);
			}

			if (!listview || listview.__zkteco_photo_avatar_installed) {
				return;
			}
			listview.__zkteco_photo_avatar_installed = true;

			ensure_style();

			const original = listview.get_subject_element.bind(listview);

			listview.get_subject_element = function (doc, title) {
				const element = original(doc, title);
				const url = doc && doc[fieldname];

				if (url) {
					const image = document.createElement("img");
					image.className = "zkteco-list-avatar";
					image.src = url;
					image.alt = "";
					image.loading = "lazy";

					// the subject cell keeps the link in a `span.ellipsis`;
					// put the face right in front of the name
					const holder = element.querySelector("span.ellipsis") || element;
					holder.insertBefore(image, holder.firstChild);
				}

				return element;
			};
		};
	}

	Object.keys(PHOTO_FIELDS).forEach(function (doctype) {
		install(doctype, PHOTO_FIELDS[doctype]);
	});
})();
