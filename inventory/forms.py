from datetime import date

from django import forms
from django.db.models import Q

from tickets.views import find_user

from .models import CustomField, Device, SoftwareLicense

DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


PREFIX = "custom_"


def custom_form_field(cf):
    common = {"label": cf.name, "required": False, "help_text": cf.help_text}
    if cf.kind == CustomField.Kind.NUMBER:
        return forms.DecimalField(**common)
    if cf.kind == CustomField.Kind.DATE:
        return forms.DateField(widget=DATE, **common)
    if cf.kind == CustomField.Kind.CHOICE:
        return forms.ChoiceField(choices=[("", "—")] + [(o, o) for o in cf.options], **common)
    if cf.kind == CustomField.Kind.YESNO:
        return forms.ChoiceField(choices=[("", "—"), ("yes", "Yes"), ("no", "No")], **common)
    return forms.CharField(max_length=500, widget=forms.TextInput(attrs={"list": f"list-{cf.key}", "autocomplete": "off"}),
                           **common)


def to_json(cf, value):
    """A cleaned form value as stored in Device.custom; None = no value."""
    if value in (None, ""):
        return None
    if cf.kind == CustomField.Kind.NUMBER:
        return int(value) if value == value.to_integral_value() else float(value)
    if cf.kind == CustomField.Kind.DATE:
        return value.isoformat()
    if cf.kind == CustomField.Kind.YESNO:
        return value == "yes"
    return value.strip() if isinstance(value, str) else value


def from_json(cf, value):
    if value is None:
        return None
    if cf.kind == CustomField.Kind.DATE:
        return date.fromisoformat(value) if isinstance(value, str) else None
    if cf.kind == CustomField.Kind.YESNO:
        return "yes" if value else "no"
    return value


class DeviceForm(forms.ModelForm):
    """Add or edit an asset by hand: printers, UPSes, docks, anything without an agent.
    An agent that later reports from the same serial fills in the hardware fields
    (see agents.ingest.COMPUTER_FIELDS) and leaves the rest of this form alone."""

    owner = forms.CharField(label="Primary user", required=False,
                            widget=forms.TextInput(attrs={"list": "people", "autocomplete": "off",
                                                          "placeholder": "Name or email"}))

    class Meta:
        model = Device
        fields = [
            "hostname", "asset_type", "status", "manufacturer", "model", "serial_number", "asset_tag",
            "site", "location", "ip_address", "mac_address",
            "purchase_date", "purchase_price", "purchase_order", "warranty_expires",
            "notes", "retired", "retired_at", "retired_notes",
        ]
        labels = {
            "hostname": "Name / hostname", "asset_type": "Type", "serial_number": "Serial number",
            "ip_address": "IP address", "mac_address": "MAC address", "purchase_price": "Price ($)",
            "warranty_expires": "Warranty ends", "retired": "Retired (hidden from the asset list)",
            "status": "Status", "purchase_order": "Purchase order", "site": "Location", "location": "Where exactly",
            "retired_at": "Retired on", "retired_notes": "Retired notes",
        }
        widgets = {
            "purchase_date": DATE,
            "warranty_expires": DATE,
            "retired_at": DATE,
            "location": forms.TextInput(attrs={"list": "location-details", "autocomplete": "off",
                                               "placeholder": "Floor, room, rack, shelf..."}),
            "retired_notes": forms.TextInput(attrs={"placeholder": "eCycled, stolen, moved to archive..."}),
            "notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["asset_type"].empty_label = "Unclassified"
        self.fields["site"].empty_label = "Not set"
        self.fields["status"].empty_label = "No status"
        if self.instance.pk:
            # The page carries what each field showed, so changed_data means "the tech
            # changed it", not "differs from the row now" (an agent may have reported since).
            for field in self.fields.values():
                field.show_hidden_initial = True
        # Custom fields: all of them; the page shows only the ones for the chosen type.
        self.custom_fields = list(CustomField.objects.prefetch_related("types"))
        stored = self.instance.custom or {}
        for cf in self.custom_fields:
            field = self.fields[PREFIX + cf.key] = custom_form_field(cf)
            field.type_ids = " ".join(str(pk) for pk in sorted(t.pk for t in cf.types.all()))
            field.show_hidden_initial = bool(self.instance.pk)
            if cf.kind == CustomField.Kind.CHOICE and stored.get(cf.key) not in (None, *cf.options):
                field.choices = [*field.choices, (stored[cf.key], stored[cf.key])]  # a value no longer offered
            self.initial[PREFIX + cf.key] = from_json(cf, stored.get(cf.key))
        user = self.instance.primary_user if self.instance.pk else None
        if user:
            self.initial["owner"] = f"{user} <{user.email}>" if user.email else str(user)

    def clean_serial_number(self):
        serial = self.cleaned_data["serial_number"].strip()
        # Retiring one of two records that share a serial is how a duplicate gets cleared up.
        retiring = "retired" in self.fields and self.fields["retired"].clean(self.data.get(self.add_prefix("retired")))
        if serial and not retiring:
            twin = Device.objects.filter(serial_number__iexact=serial, retired=False).exclude(pk=self.instance.pk).first()
            if twin:
                raise forms.ValidationError(f"{twin.hostname} already has this serial number.")
        return serial

    def clean_owner(self):
        text = self.cleaned_data["owner"].strip()
        if not text:
            return None
        user = find_user(text)
        if user is None:
            raise forms.ValidationError("No one by that name or email.")
        return user

    def clean(self):
        data = super().clean()
        if data.get("retired") and not data.get("retired_at"):
            data["retired_at"] = date.today()
        return data

    def custom_bound_fields(self):
        return [self[PREFIX + cf.key] for cf in self.custom_fields]

    def apply_custom(self, only_changed):
        """Write custom values into instance.custom. Editing: only the ones the tech changed
        (another tech's edit of a different field in the meantime survives). Returns True if
        anything changed."""
        if only_changed:
            # Re-read: start from what is stored now, not what the page was loaded with.
            current = Device.objects.filter(pk=self.instance.pk).values_list("custom", flat=True).first()
            self.instance.custom = dict(current or {})
        custom = self.instance.custom = dict(self.instance.custom or {})
        touched = False
        for cf in self.custom_fields:
            name = PREFIX + cf.key
            if only_changed and name not in self.changed_data:
                continue
            value = to_json(cf, self.cleaned_data.get(name))
            if value is None:
                touched |= custom.pop(cf.key, None) is not None
            elif custom.get(cf.key) != value:
                custom[cf.key] = value
                touched = True
        return touched

    def save(self, commit=True):
        self.instance.primary_user = self.cleaned_data["owner"]
        if not self.instance.pk or not commit:
            self.apply_custom(only_changed=False)
            return super().save(commit)
        # Editing: write only what the tech changed. An agent report can land while the
        # form is open; a full save would put back its old IP, model, OS facts and so on.
        device = super().save(commit=False)
        # Changed by the tech, or no hidden copy came back (not our page): then save it.
        touched = [name for name in self.fields
                   if name in self.changed_data or self[name].html_initial_name not in self.data]
        fields = [f for f in touched if f in self.Meta.fields]
        if "owner" in touched:
            fields.append("primary_user")
        if "retired" in fields and "retired_at" not in fields and device.retired_at:
            fields.append("retired_at")  # filled in by clean()
        if self.apply_custom(only_changed=True):
            fields.append("custom")
        if fields:
            device.save(update_fields=[*fields, "updated_at"])
        return device


def pc_label(device):
    """How a license's PC is written in its form: the name, unless another asset has it too,
    then the asset tag, or #id when there's no tag (both read back by clean_on_pcs)."""
    shared = Device.objects.filter(hostname__iexact=device.hostname, retired=device.retired).exclude(pk=device.pk)
    if device.hostname and not shared.exists():
        return device.hostname
    return device.asset_tag or f"#{device.pk}"


class LicenseForm(forms.ModelForm):
    """A license key. Titles are typed one per line (an existing title is reused, a new one
    made); the PC by its name or asset tag. On edit the key box starts empty: a blank keeps
    the key, so editing never shows it (showing it is logged, on the Licenses page)."""

    titles = forms.CharField(label="Software", widget=forms.Textarea(attrs={"rows": 2}), required=False,
                             help_text="One title per line, as it shows in a PC's software list")
    on_pcs = forms.CharField(label="On PCs", widget=forms.Textarea(attrs={"rows": 2}), required=False,
                             help_text="The PCs it's activated on: name or asset tag, one per line")

    class Meta:
        model = SoftwareLicense
        fields = ["name", "key", "seat_limit", "is_volume", "expires_on", "retired", "notes"]
        labels = {"is_volume": "Volume license", "retired": "Retired (kept, not counted)", "seat_limit": "Seats"}
        widgets = {"key": forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
                   "expires_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "notes": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["key"].required = False
        self.fields["titles"].help_text = "One title per line, as it shows in a PC's software list (an upgrade key can cover two)"
        if self.instance.pk:
            self.initial["titles"] = "\n".join(sorted(s.name for s in self.instance.software.all()))
            self.initial["on_pcs"] = "\n".join(sorted(pc_label(d) for d in self.instance.devices.all()))
            self.initial["key"] = ""
            self.fields["key"].widget.attrs["placeholder"] = (
                "Leave blank to keep it (" + self.instance.masked_key + ")" if self.instance.key else "No key")

    def clean_key(self):
        key = self.cleaned_data.get("key", "").strip()
        return key if key or not self.instance.pk else self.instance.key

    def clean_titles(self):
        titles = []
        for line in self.cleaned_data.get("titles", "").splitlines():
            line = line.strip()[:255]
            if line and line.lower() not in {t.lower() for t in titles}:
                titles.append(line)
        if len(titles) > 20:
            raise forms.ValidationError("At most 20 titles.")
        return titles

    def clean_on_pcs(self):
        devices, errors = [], []
        for text in dict.fromkeys(t.strip() for t in self.cleaned_data.get("on_pcs", "").splitlines()):
            if not text:
                continue
            if text.startswith("#") and text[1:].isdigit():  # see pc_label()
                found = list(Device.objects.filter(pk=int(text[1:])))
            else:
                found = list(Device.objects.filter(Q(hostname__iexact=text) | Q(asset_tag__iexact=text))
                             .order_by("retired", "pk")[:2])
            if not found:
                errors.append(f"No asset named or tagged {text!r}.")
            elif len(found) > 1 and found[0].retired == found[1].retired:
                errors.append(f"More than one asset is called {text!r}; use its asset tag (or #id, the "
                              f"number in its address).")
            else:
                devices.append(found[0])
        if errors:
            raise forms.ValidationError(errors)
        if len(devices) > 500:
            raise forms.ValidationError("At most 500 PCs.")
        return devices

    def save(self, commit=True):
        from .models import Software
        lic = super().save(commit=False)
        lic.save()
        lic.devices.set(self.cleaned_data["on_pcs"])
        software = []
        for title in self.cleaned_data["titles"]:
            match = Software.objects.filter(name__iexact=title).order_by("pk").first()
            software.append(match or Software.objects.create(name=title))
        lic.software.set(software)
        return lic
