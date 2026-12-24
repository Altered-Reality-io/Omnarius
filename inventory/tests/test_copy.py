from datetime import date
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import assets
from inventory.models import AssetType, CustomField, Device, DeviceEvent, Site


def kind(name):
    return AssetType.objects.get(name=name)


class CopyTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.cf = CustomField.objects.create(name="Panel", kind=CustomField.Kind.TEXT)
        self.lcd = Device.objects.create(
            hostname="LCD-17-004", asset_type=kind("Monitor"), manufacturer="Dell", model="P2422H",
            serial_number="CN0001", asset_tag="AT000500", site=Site.objects.get_or_create(name="Office")[0], location="2nd floor",
            purchase_date=date(2026, 11, 2), purchase_price=Decimal("189.99"), purchase_order="PO-77",
            warranty_expires=date(2029, 11, 2), primary_user=self.avery, notes="Has a dead pixel",
            ip_address="10.0.0.9", custom={self.cf.key: "IPS"})
        Device.objects.create(hostname="LCD-17-005")  # taken
        self.client.force_login(self.tech)

    def test_form_starts_as_a_copy(self):
        form = self.client.get(reverse("device_new") + f"?copy={self.lcd.pk}").context["form"]
        initial = {name: form[name].value() for name in ("hostname", "asset_type", "manufacturer", "model",
                   "purchase_price", "purchase_order", "serial_number", "asset_tag", "owner", "notes", "ip_address")}
        self.assertEqual(initial["hostname"], "LCD-17-006")  # next free name
        self.assertEqual((initial["asset_type"], initial["model"], initial["purchase_price"], initial["purchase_order"]),
                         (kind("Monitor").pk, "P2422H", Decimal("189.99"), "PO-77"))
        self.assertEqual([initial[k] or "" for k in ("serial_number", "asset_tag", "owner", "notes", "ip_address")],
                         ["", "", "", "", ""])
        self.assertEqual(form["custom_" + self.cf.key].value(), "IPS")

    def test_add_and_copy_again(self):
        form = self.client.get(reverse("device_new") + f"?copy={self.lcd.pk}").context["form"]
        data = {name: form[name].value() or "" for name in form.fields}
        data.update(serial_number="CN0002", hostname="LCD-17-006", again="1")
        response = self.client.post(reverse("device_new") + f"?copy={self.lcd.pk}", data)
        new = Device.objects.get(serial_number="CN0002")
        self.assertRedirects(response, reverse("device_new") + f"?copy={new.pk}", fetch_redirect_response=False)
        self.assertEqual((new.model, new.warranty_expires, new.custom, new.primary_user),
                         ("P2422H", date(2029, 11, 2), {self.cf.key: "IPS"}, None))
        self.assertEqual(new.events.get(kind=DeviceEvent.Kind.ADDED).detail, "copied from LCD-17-004")
        self.assertEqual(self.client.get(response["Location"]).context["form"]["hostname"].value(), "LCD-17-007")

    def test_next_name(self):
        self.assertEqual(assets.next_name("PRN9"), "PRN10")
        self.assertEqual(assets.next_name("Front desk printer"), "")
        self.assertEqual(assets.next_name(""), "")

    def test_copy_button_and_bad_ids(self):
        self.assertContains(self.client.get(reverse("device", args=[self.lcd.pk])), f"?copy={self.lcd.pk}")
        self.assertEqual(self.client.get(reverse("device_new") + "?copy=99999").status_code, 200)
        self.assertEqual(self.client.get(reverse("device_new") + "?copy=x").status_code, 200)
