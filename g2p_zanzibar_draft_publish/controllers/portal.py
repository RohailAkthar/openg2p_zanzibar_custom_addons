import logging
import json
import re
import base64
import requests
from datetime import datetime, date
from psycopg2 import errors as pg_errors
from odoo import http, fields
from odoo.http import request

_logger = logging.getLogger(__name__)

# Simple test route outside of class to test basic routing
@http.route("/zanzibar_test", type="json", auth="user", csrf=False)
def simple_test():
    return {"status": "SUCCESS", "message": "Zanzibar module is loaded!"}

from odoo.addons.g2p_social_registry_model.controllers.main import G2PSocialRegistryModel
from .zanid_client import ZanidClient, RESPONSE_CODES


class MockPhone:
    def __init__(self, no):
        self.phone_no = no

class MockID:
    def __init__(self, type_id, val):
        self.id_type = type_id
        self.value = val

class MockPartner:
    def __init__(self, draft_rec, env):
        self._draft = draft_rec
        self.env = env
        self._data = {}
        if draft_rec.partner_data:
            try:
                self._data = json.loads(draft_rec.partner_data)
            except Exception as e:
                _logger.error("JSON parse error: %s", e)

        self.id = draft_rec.id
        self.name = draft_rec.name or ''
        self.given_name = draft_rec.given_name or ''
        self.family_name = draft_rec.family_name or ''
        self.middle_name = draft_rec.middle_name or ''
        self.gender = draft_rec.gender or False
        self.birthdate = draft_rec.birthdate_date or False
        self.state = draft_rec.state or 'draft'
        
        # Build mock relations required by QWeb templates
        # Handle both IDs (from portal updates) and Names (from old imports)
        reg_val = self._data.get('region') or self._data.get('region_id')
        self.region = env['g2p.region'].sudo()
        if isinstance(reg_val, int):
            self.region = self.region.browse(reg_val)
        elif isinstance(reg_val, str):
            self.region = self.region.search([('name', '=ilike', reg_val.strip())], limit=1)
        if not self.region.exists():
            self.region = env['g2p.region'].sudo()
            
        dist_val = self._data.get('district') or self._data.get('district_id')
        self.district = env['g2p.district'].sudo()
        if isinstance(dist_val, int):
            self.district = self.district.browse(dist_val)
        elif isinstance(dist_val, str):
            # District search depends on region if available
            domain = [('name', '=ilike', dist_val.strip())]
            if self.region:
                domain = ['&'] + domain + [('province_id', '=', self.region.id)]
            self.district = self.district.search(domain, limit=1)
        if not self.district.exists():
            self.district = env['g2p.district'].sudo()
            
        # Robust phone handling: Template uses phone_number_ids and beneficiary_phone_number_ids
        mobile = self._data.get('phone') or self._data.get('mobile') or draft_rec.phone or ''
        self.phone = mobile
        self.phone_number_ids = [MockPhone(mobile)] if mobile else []
        self.beneficiary_phone_number_ids = [MockPhone(mobile)] if mobile else []
        
        self.reg_ids = []
        zan_id_str = self._data.get('zan_id') or self._data.get('benf_zan_id') or draft_rec.zan_id
        if zan_id_str:
            id_type = env["g2p.id.type"].sudo().search([("name", "=", "Zanzibar ID")], limit=1)
            if id_type:
                self.reg_ids.append(MockID(id_type, zan_id_str))
                
        # Used directly by snippet
        self.benf_zan_id = zan_id_str or ''
        
        # Explicit fields for template compatibility
        self.active = True
        self.write_date = draft_rec.write_date or fields.Datetime.now()
        self.address = self._data.get('address') or ''
        self.street = self._data.get('street') or ''
        self.shehia_display = getattr(draft_rec, 'shehia_display', '') or self._data.get('street2') or ''
        if not self.street and self.address and ',' in self.address:
            self.street = self.address.split(',')[0].strip()
        if not self.shehia_display and self.address and ',' in self.address:
            self.shehia_display = self.address.split(',')[1].strip()
        self.street2 = self.shehia_display
        self.benf_post_code = self._data.get('benf_post_code') or ''
        self.disability = self._data.get('disability') or ''
        self.type_of_disability = self._data.get('type_of_disability') or (getattr(draft_rec, 'type_of_disability', '') or '')
        self.rejection_reason = getattr(draft_rec, 'rejection_reason', '') or ''
        self.rejected_by_name = draft_rec.rejected_by_user_id.name if (hasattr(draft_rec, 'rejected_by_user_id') and draft_rec.rejected_by_user_id) else ''
        self.is_receiving_allowance = self._data.get('is_receiving_allowance') or ''
        self.has_health_insurance = self._data.get('has_health_insurance') or ''

        # Nominee address fields
        self.nominee_region = self._data.get('nominee_region', False)
        self.nominee_district = self._data.get('nominee_district', False)
        self.nominee_shehia = self._data.get('nominee_shehia') or getattr(draft_rec, 'nominee_shehia', '') or ''

        # Image fields: image_data_uri() expects bytes, not str
        # Convert base64 strings from JSON to bytes for template compatibility
        for img_field in ('image_1920', 'beneficiary_image', 'nominee_image', 'zan_image'):
            img_val = self._data.get(img_field)
            if img_val and isinstance(img_val, str):
                setattr(self, img_field, img_val.encode('utf-8'))
            else:
                setattr(self, img_field, img_val)

    def __getattr__(self, name):
        # Fallback to data dictionary
        return self._data.get(name, False)
        
    def __getitem__(self, key):
        # Make object subscriptable
        if hasattr(self, key):
            return getattr(self, key)
        elif key in self._data:
            return self._data[key]
        else:
            return False
            
    def __bool__(self):
        return True


class PartnerRow:
    def __init__(self, partner):
        self._partner = partner
        self.id = partner.id
        self.active = partner.active
        self.write_date = partner.write_date
        self.state = "published"

        # Robust retrieval of Zanzibar ID with fallbacks
        zan_id = getattr(partner, 'benf_zan_id', False)
        if not zan_id:
            zanzibar_id_rec = partner.reg_ids.filtered(lambda r: r.id_type.name == 'Zanzibar ID')
            zan_id = zanzibar_id_rec[0].value if zanzibar_id_rec else ''
        
        # Final fallback to original draft record if available via many2one link
        if not zan_id and hasattr(partner, 'draft_record_id') and partner.draft_record_id:
            zan_id = partner.draft_record_id.zan_id
            
        self.benf_zan_id = zan_id or ''

        # Address & Geographical Fields
        self.region = getattr(partner, 'region_id', partner.env['g2p.region'])
        self.district = getattr(partner, 'district_id', partner.env['g2p.district'])
        self.street = getattr(partner, 'street', '') or ''
        self.street2 = getattr(partner, 'street2', '') or getattr(partner, 'shehia_display', '') or ''
        if not self.street2 and hasattr(partner, 'shehia_id') and partner.shehia_id:
            self.street2 = partner.shehia_id.name
        if not self.street and getattr(partner, 'address', '') and ',' in partner.address:
            self.street = partner.address.split(',')[0].strip()
        if not self.street2 and getattr(partner, 'address', '') and ',' in partner.address:
            self.street2 = partner.address.split(',')[1].strip()
        self.shehia_display = self.street2
        self.nominee_shehia = getattr(partner, 'nominee_shehia', '') or ''

    def __getattr__(self, name):
        return getattr(self._partner, name)

    def __getitem__(self, key):
        return getattr(self._partner, key, False)

    def __bool__(self):
        return True

class ZanzibarPortalDraft(G2PSocialRegistryModel):

    def _get_zanid_client(self):
        import os
        from odoo.tools import config
        params = request.env["ir.config_parameter"].sudo()
        
        # Configuration is retrieved with fallback order:
        # 1. Environment variables (e.g. ZANID_BASE_URL)
        # 2. odoo.conf file options (e.g. zanid_base_url or zanid.base_url)
        # 3. ir.config_parameter database records (e.g. zanid.base_url or zanid_base_url)
        def _get_cfg(env_key, conf_key, param_key):
            val = (
                os.environ.get(env_key)
                or config.get(conf_key)
                or config.get(param_key)
                or params.get_param(param_key)
                or params.get_param(conf_key)
            )
            return val.strip() if isinstance(val, str) else val

        base_url = _get_cfg("ZANID_BASE_URL", "zanid_base_url", "zanid.base_url")
        x_road_client = _get_cfg("ZANID_X_ROAD_CLIENT", "zanid_x_road_client", "zanid.x_road_client")
        api_key = _get_cfg("ZANID_API_KEY", "zanid_api_key", "zanid.api_key")
        private_key_password = _get_cfg("ZANID_PRIVATE_KEY_PASSWORD", "zanid_private_key_password", "zanid.private_key_password")
        private_key_path = _get_cfg("ZANID_PRIVATE_KEY_PATH", "zanid_private_key_path", "zanid.private_key_path")
        
        env_verify_ssl = _get_cfg("ZANID_VERIFY_SSL", "zanid_verify_ssl", "zanid.verify_ssl")
        if env_verify_ssl is not None:
            verify_ssl = str(env_verify_ssl).strip().lower() in ("true", "1", "yes")
        else:
            verify_ssl = True
            
        # Timeout (must be > 0; urllib3/requests rejects timeout <= 0)
        timeout = 30
        env_timeout = _get_cfg("ZANID_TIMEOUT", "zanid_timeout", "zanid.timeout")
        if env_timeout is not None:
            try:
                parsed_timeout = int(env_timeout)
                if parsed_timeout > 0:
                    timeout = parsed_timeout
            except (ValueError, TypeError):
                timeout = 30

        if not base_url:
            raise ValueError("ZANID Base URL (ZANID_BASE_URL / zanid_base_url / zanid.base_url) is not configured.")
        if not x_road_client:
            raise ValueError("ZANID X-Road Client (ZANID_X_ROAD_CLIENT / zanid_x_road_client / zanid.x_road_client) is not configured.")
        if not api_key:
            raise ValueError("ZANID API key (ZANID_API_KEY / zanid_api_key / zanid.api_key) is not configured.")
        if not private_key_password:
            raise ValueError("ZANID private key password (ZANID_PRIVATE_KEY_PASSWORD / zanid_private_key_password / zanid.private_key_password) is not configured.")
        if not private_key_path or not os.path.exists(private_key_path):
            raise ValueError(f"ZANID private key path ({private_key_path}) is not found or not configured.")

        return ZanidClient(
            base_url=base_url,
            private_key_path=private_key_path,
            private_key_password=private_key_password,
            api_key=api_key,
            x_road_client=x_road_client,
            verify_ssl=verify_ssl,
            timeout=timeout
        )

    @http.route("/portal/registration/zan_id_lookup", type="json", auth="user", csrf=False)
    def zan_id_lookup(self, zan_id):
        if not zan_id:
            return {"status": "ERROR", "message": "Zan ID is required"}

        # 1. Check in database (Mirror from main.py)
        id_type = request.env["g2p.id.type"].sudo().search([("name", "=", "Zanzibar ID")], limit=1)
        if not id_type:
            return {"status": "ERROR", "message": "Zanzibar ID type not found in system"}

        # Check for any "active" (non-rejected) record in draft or published state
        active_rec = request.env['draft.record'].sudo().search([
            ('zan_id', '=', zan_id.strip()),
            ('state', '!=', 'rejected')
        ], limit=1)

        if active_rec:
            if active_rec.state == 'published':
                return {
                    "status": "ALREADY_EXISTS",
                    "message": "Beneficiary with this Zan ID already exists in the system."
                }
            else:
                return {
                    "status": "ALREADY_EXISTS_IN_DRAFT",
                    "message": "Beneficiary with this Zan ID already exists in Not Verified records."
                }

        # If no active draft found (all are rejected or none exist), 
        # check if there's a record in the registry
        reg_id = (
            request.env["g2p.reg.id"]
            .sudo()
            .search([("id_type", "=", id_type.id), ("value", "=", zan_id.strip())], limit=1)
        )

        if reg_id and reg_id.partner_id:
            # It's in the registry. Is it "Rejected"?
            # We treat it as rejected if an accompanying rejected draft exists
            # and we've already confirmed no active draft exists.
            has_rejected_draft = request.env['draft.record'].sudo().search([
                ('zan_id', '=', zan_id.strip()),
                ('state', '=', 'rejected')
            ], limit=1)

            if not has_rejected_draft:
                return {
                    "status": "ALREADY_EXISTS",
                    "message": "Beneficiary with this Zan ID already exists in the system."
                }

        # 3. Call External API (ZANID Stakeholder Gateway)
        try:
            client = self._get_zanid_client()
            result = client.query_demographic(zanid=zan_id.strip(), endpoint_suffix="demographic")
            
            payload = result.get("payload", {})
            code = payload.get("code")
            
            if code == 9000:
                api_data = payload.get("data", {})
                
                # Retrieve fields from the response
                first_name = api_data.get("PRSN_FIRST_NAME") or ""
                middle_name = api_data.get("PRSN_MIDLE_NAME") or ""
                last_name = api_data.get("PRSN_LAST_NAME") or ""
                dob_val = api_data.get("PRSN_BIRTH_DATE") or ""
                gender_str = api_data.get("PRSN_SEX") or ""
                # Do not give kin mobile number in beneficiary mobile field; only use person's mobile if provided
                mobile_val = (
                    api_data.get("PRSN_MOBILE")
                    or api_data.get("PRSN_PHONE")
                    or api_data.get("PRSN_PERSON_PHONE")
                    or api_data.get("mobile_number")
                    or ""
                )
                street_val = api_data.get("PRSN_RES_ADDRESS") or ""
                street2_val = api_data.get("PRSN_RES_WARD") or api_data.get("PRSN_PLACE_SHEHIA") or ""
                post_code = api_data.get("PRSN_POST_CODE") or ""
                beneficiary_image = api_data.get("PRSN_PHOTO") or ""
                
                # District and Region mapping
                region_id = ""
                district_id = ""
                district_name = api_data.get("PRSN_RES_DISTRICT")
                if district_name:
                    district_name = district_name.strip()
                    clean_district_name = district_name.replace('"', '').strip()
                    district_rec = request.env["g2p.district"].sudo().search([
                        '|', '|', '|',
                        ('name', '=ilike', district_name),
                        ('name', '=ilike', clean_district_name),
                        ('name', '=ilike', f"{clean_district_name}%"),
                        ('name', '=ilike', f"%{clean_district_name}%")
                    ], limit=1)
                    if district_rec:
                        district_id = district_rec.id
                        if district_rec.province_id:
                            region_id = district_rec.province_id.id

                # Gender mapping
                gender_val = ""
                if gender_str:
                    gender_str = gender_str.strip().lower()
                    domain = ['|', ('code', '=ilike', gender_str), ('value', '=ilike', gender_str)]
                    found = request.env["gender.type"].sudo().search(domain, limit=1)
                    if found:
                        gender_val = found.value
                    else:
                        if gender_str in ['female', 'f', 'woman']:
                            gender_val = 'female'
                        elif gender_str in ['male', 'm', 'man']:
                            gender_val = 'male'
                        else:
                            gender_val = gender_str

                # Date parsing & formatting to YYYY-MM-DD for HTML5 date input
                dob_date = None
                if dob_val:
                    try:
                        dob_date = datetime.strptime(dob_val, "%d-%m-%Y").date()
                    except ValueError:
                        try:
                            dob_date = datetime.strptime(dob_val, "%Y-%m-%d").date()
                        except ValueError:
                            dob_date = None

                formatted_dob = dob_date.strftime("%Y-%m-%d") if dob_date else dob_val

                data = {
                    "status": "SUCCESS",
                    "firstname": first_name,
                    "lastname": last_name,
                    "middle_name": middle_name,
                    "dob": formatted_dob,
                    "gender": gender_val,
                    "mobile": mobile_val,
                    "street": street_val,
                    "street2": "",
                    "benf_post_code": post_code,
                    "region": region_id,
                    "district": district_id,
                    "beneficiary_image": beneficiary_image,
                }

                # Age Validation
                if dob_date:
                    today = date.today()
                    age = today.year - dob_date.year - ((today.month, today.day) < (dob_date.month, dob_date.day))
                    if age < 69:
                        return {
                            "status": "NOT_ELIGIBLE", 
                            "message": f"The citizen is {age} years old. Eligibility requires the citizen to be at least 70 years old."
                        }

                return data
            else:
                return {"status": "NOT_FOUND", "message": "Zan ID is not found in the ZCSRA."}
                
        except Exception as e:
            _logger.exception("Error during Zan ID lookup: %s", e)
            return {"status": "ERROR", "message": str(e)}

    @http.route("/portal/registration/phone_lookup", type="json", auth="user", csrf=False)
    def phone_lookup(self, phone):
        if not phone:
            return {"status": "ERROR", "message": "Phone number is required"}

        # Clean phone number (remove spaces, dashes, etc.)
        clean_phone = "".join(char for char in phone if char.isdigit())

        # 1. Check in draft records via g2p.phone.number relationship
        # First find phone records, then check if they belong to draft records
        phone_records = (
            request.env["g2p.phone.number"]
            .sudo()
            .search([("phone_no", "=", clean_phone), ("phone_owner", "=", "beneficiary")])
        )

        for phone_rec in phone_records:
            # Check if this phone belongs to a draft record
            if phone_rec.partner_id and any(d.state != 'rejected' for d in phone_rec.partner_id.draft_record_ids):
                return {
                    "status": "ALREADY_EXISTS_IN_DRAFT",
                    "message": "Beneficiary with this phone number already exists in Not Verified records."
                }

        for phone_rec in phone_records:
            # Check if this phone belongs to a published partner with NO non-rejected draft records
            if phone_rec.partner_id and not any(d.state != 'rejected' for d in phone_rec.partner_id.draft_record_ids):
                # If there is a rejected draft, we allow it.
                # If there are NO drafts (e.g. direct import), we still block it as it's "in the system".
                if not any(d.state == 'rejected' for d in phone_rec.partner_id.draft_record_ids):
                    return {
                        "status": "ALREADY_EXISTS",
                        "message": "Beneficiary with this phone number already exists in the system."
                    }

        # 3. Return success if phone is available
        return {
            "status": "SUCCESS",
            "message": "Phone number is available for registration."
        }

    @http.route("/portal/registration/nominee_phone_lookup", type="json", auth="user", csrf=False)
    def nominee_phone_lookup(self, phone):
        if not phone:
            return {"status": "ERROR", "message": "Nominee phone number is required"}

        # Clean phone number (remove spaces, dashes, etc.)
        clean_phone = "".join(char for char in phone if char.isdigit())

        # Check in draft records via nominee_mobile field (ignore rejected)
        draft_records_with_nominee_phone = (
            request.env["draft.record"]
            .sudo()
            .search([("nominee_mobile", "=", clean_phone), ("state", "!=", "rejected")], limit=1)
        )

        if draft_records_with_nominee_phone:
            return {
                "status": "ALREADY_EXISTS_IN_DRAFT",
                "message": "Nominee with this phone number already exists in Not Verified records."
            }

        # Check in published partners via nominee_mobile field
        published_partners_with_nominee_phone = (
            request.env["res.partner"]
            .sudo()
            .search([("nominee_mobile", "=", clean_phone)], limit=1)
        )

        if published_partners_with_nominee_phone:
            # Check if there's an accompanying rejected draft
            has_rejected_draft = request.env['draft.record'].sudo().search([
                ('nominee_mobile', '=', clean_phone),
                ('state', '=', 'rejected')
            ], limit=1)

            if not has_rejected_draft:
                return {
                    "status": "ALREADY_EXISTS",
                    "message": "Nominee with this phone number already exists in the system."
                }

        return {
            "status": "SUCCESS",
            "message": "Nominee phone number is available for registration."
        }

    @http.route("/portal/registration/nominee_zan_id_lookup", type="json", auth="user", csrf=False)
    def nominee_zan_id_lookup(self, nominee_zanid):
        if not nominee_zanid:
            return {"status": "ERROR", "message": "Zan ID is required"}

        # 1. Check in database (Disabled: multiple beneficiaries can have the same nominee)

        # 2. Call External API (ZANID Stakeholder Gateway)
        try:
            client = self._get_zanid_client()
            result = client.query_demographic(zanid=nominee_zanid.strip(), endpoint_suffix="demographic")
            
            payload = result.get("payload", {})
            code = payload.get("code")
            
            if code == 9000:
                api_data = payload.get("data", {})
                
                # Retrieve fields from the response
                first_name = api_data.get("PRSN_FIRST_NAME") or ""
                middle_name = api_data.get("PRSN_MIDLE_NAME") or ""
                last_name = api_data.get("PRSN_LAST_NAME") or ""
                gender_str = api_data.get("PRSN_SEX") or ""
                # Nominee phone number fetched from ZANID system
                mobile_val = (
                    api_data.get("PRSN_MOBILE")
                    or api_data.get("PRSN_PHONE")
                    or api_data.get("PRSN_PERSON_PHONE")
                    # or api_data.get("PRSN_KIN_PHONE")
                    or api_data.get("mobile_number")
                    or ""
                )
                street_val = api_data.get("PRSN_RES_ADDRESS") or ""
                # Shehia is not pulled from external system; user selects from dropdown based on region and district
                post_code = api_data.get("PRSN_POST_CODE") or ""
                nominee_image = api_data.get("PRSN_PHOTO") or ""
                
                # District and Region mapping
                region_id = ""
                district_id = ""
                district_name = api_data.get("PRSN_RES_DISTRICT")
                if district_name:
                    district_name = district_name.strip()
                    clean_district_name = district_name.replace('"', '').strip()
                    district_rec = request.env["g2p.district"].sudo().search([
                        '|', '|', '|',
                        ('name', '=ilike', district_name),
                        ('name', '=ilike', clean_district_name),
                        ('name', '=ilike', f"{clean_district_name}%"),
                        ('name', '=ilike', f"%{clean_district_name}%")
                    ], limit=1)
                    if district_rec:
                        district_id = district_rec.code or ""
                        if district_rec.province_id:
                            region_id = district_rec.province_id.code or ""

                # Gender mapping
                gender_val = ""
                if gender_str:
                    gender_str = gender_str.strip().lower()
                    domain = ['|', ('code', '=ilike', gender_str), ('value', '=ilike', gender_str)]
                    found = request.env["gender.type"].sudo().search(domain, limit=1)
                    if found:
                        gender_val = found.value

                mapped_data = {
                    "status": "SUCCESS",
                    "message": "Found!",
                    "nominee_first_name": first_name,
                    "nominee_middle_name": middle_name,
                    "nominee_last_name": last_name,
                    "nominee_gender": gender_val,
                    "nominee_mobile": mobile_val,
                    "nominee_house_street": street_val,
                    "nominee_shehia": "",  # Selected manually from filtered dropdown
                    "nominee_rel_benf": "",  # To be filled by user
                    "nominee_region": region_id,
                    "nominee_district": district_id,
                    "nominee_post_code": post_code,
                    "nominee_image": nominee_image,
                }
                return mapped_data
            else:
                return {"status": "NOT_FOUND", "message": "Zan ID is not found in the ZCSRA."}
        except Exception as e:
            _logger.exception("Error during nominee Zan ID lookup: %s", e)
            return {"status": "ERROR", "message": str(e)}

    @http.route(
        ["/portal/registration/group/create/submit"],
        type="http",
        auth="user",
        website=True,
        csrf=False,
    )
    def group_create_submit(self, **kw):
        try:
            head_name = kw.get("name")
            
            # Mirror additional_data dict from main.py (lines 200-230)
            additional_data = {
                "name": head_name,
                "birthdate": kw.get("birthdate"),
                "gender": kw.get("gender"),
                "email": kw.get("email"),
                "address": kw.get("address"),
                # Social Status Information
                "num_preg_lact_women": int(kw.get("num_preg_lact_women", 0))
                if kw.get("num_preg_lact_women")
                else 0,
                "num_malnourished_children": int(kw.get("num_malnourished_children", 0))
                if kw.get("num_malnourished_children")
                else 0,
                "num_disabled": int(kw.get("num_disabled", 0)) if kw.get("num_disabled") else 0,
                "type_of_disability": kw.get("type_of_disability"),
                # Economic Status Information
                "caste_ethnic_group": kw.get("caste_ethnic_group"),
                "belong_to_protected_groups": kw.get("belong_to_protected_groups"),
                "other_vulnerable_status": kw.get("other_vulnerable_status"),
                "income_sources": kw.get("income_sources"),
                "annual_income": kw.get("annual_income", False),
                "owns_two_wheeler": kw.get("owns_two_wheeler"),
                "owns_three_wheeler": kw.get("owns_three_wheeler"),
                "owns_four_wheeler": kw.get("owns_four_wheeler"),
                "owns_cart": kw.get("owns_cart"),
                "land_ownership": kw.get("land_ownership"),
                "type_of_land_owned": kw.get("type_of_land_owned"),
                "land_size": float(kw.get("land_size", 0.0)) if kw.get("land_size") else 0.0,
                "owns_house": kw.get("owns_house"),
                "owns_livestock": kw.get("owns_livestock"),
            }

            # Mandatory flags for group draft
            partner_data = additional_data.copy()
            partner_data.update({
                "is_registrant": True,
                "is_group": True,
                "db_import": "yes",
                "user_id": request.env.user.id,
            })
            
            # Create the draft record for the group
            vals = {
                'name': head_name,
                'given_name': head_name.split(" ")[0] if head_name else "",
                'family_name': head_name.split(" ")[-1] if head_name else "",
                'registration_date': fields.Date.today(),
                'state': 'draft',
                'partner_data': json.dumps(partner_data),
            }
            request.env['draft.record'].sudo().create(vals)
            
            return request.redirect("/portal/registration/group")

        except Exception as e:
            _logger.exception("Error while submitting group registration: %s", str(e))
            return request.render(
                "g2p_registration_portal_base.error_template",
                {"error_message": f"An error occurred: {str(e)}"},
            )

    @http.route("/portal/registration/individual", type="http", auth="user")
    def individual_list(self, **kw):
        self.check_roles("Agent")
        
        # Get draft records
        draft_records = request.env["draft.record"].sudo().search([
            ('state', 'in', ['draft', 'published', 'rejected'])
        ], order='write_date desc, id desc')
        
        # Get published partners (res.partner records that were created from drafts)
        # Check if draft_record_id field exists
        if 'draft_record_id' in request.env["res.partner"]._fields:
            published_partners = request.env["res.partner"].sudo().search([
                ('is_registrant', '=', True),
                ('is_group', '=', False),
                ('db_import', '=', 'yes'),
                ('draft_record_id', '!=', False),
            ], order='write_date desc, id desc')
        else:
            # Fallback for when field doesn't exist yet (during upgrade)
            published_partners = request.env["res.partner"].sudo().search([
                ('is_registrant', '=', True),
                ('is_group', '=', False),
                ('db_import', '=', 'yes'),
            ], order='write_date desc, id desc')
        
        # Combine both lists
        all_individuals = []
        
        # Add draft records
        for draft in draft_records:
            mock_partner = MockPartner(draft, request.env)
            all_individuals.append(mock_partner)
        
        # Add published partners
        for partner in published_partners:
            # Only show if the original draft record still exists (if field exists)
            show_partner = True
            if 'draft_record_id' in request.env["res.partner"]._fields:
                if partner.draft_record_id and partner.draft_record_id.exists():
                    show_partner = True
                else:
                    show_partner = False
            
            if show_partner:
                all_individuals.append(PartnerRow(partner))
            
        return request.render("g2p_registration_portal_base.individual_list", {"individual": all_individuals})

    def _get_reg_ids_command(self, kw):
        reg_ids = []
        if kw.get("benf_zan_id"):
            id_type = request.env["g2p.id.type"].sudo().search([("name", "=", "Zanzibar ID")], limit=1)
            if id_type:
                reg_ids.append((0, 0, {
                    "id_type": id_type.id,
                    "value": kw.get("benf_zan_id"),
                    "status": "valid",
                }))
        if kw.get("nominee_zanid"):
            id_type = request.env["g2p.id.type"].sudo().search([("name", "=", "Nominee Zanzibar ID")], limit=1)
            if id_type:
                reg_ids.append((0, 0, {
                    "id_type": id_type.id,
                    "value": kw.get("nominee_zanid"),
                    "status": "valid",
                }))
        return reg_ids

    def _validate_tz_phone(self, phone, strict_length=False, required=False):
        """Validate Tanzania phone number format.
        After stripping +255/255/0 prefix, the local number must start with 6 or 7.
        If strict_length is True (beneficiary mobile), it must also be exactly 9 digits.
        If required is True, empty/missing phone is rejected.
        Returns error message or None if valid.
        """
        if not phone:
            return "is required." if required else None
        # Strip common prefixes to get local number
        local = str(phone).strip()
        if local.startswith('+255'):
            local = local[4:]
        elif local.startswith('255'):
            local = local[3:]
        elif local.startswith('0'):
            local = local[1:]
        if not local and required:
            return "is required."
        if strict_length:
            # Beneficiary: must start with 6 or 7 and be exactly 9 digits
            if not re.match(r'^[67][0-9]{8}$', local):
                return "must start with 6 or 7 after +255 and be 9 digits."
        # Nominee: must start with 6 or 7 (no length restriction)
        elif local and not re.match(r'^[67][0-9]*$', local):
            return "must start with 6 or 7 after +255."
        return None

    def _get_zan_id_duplicate_error(self, zan_id):
        """Applied at submit time, matching the effective lookup rules
        (g2p_portal_update_restriction): one record per Zan ID for its whole life.
        A rejected record must be updated, not registered again.
        Returns an error message, or None if the Zan ID may be registered.
        """
        if not zan_id:
            return None
        Draft = request.env["draft.record"].sudo()
        # Prefer an active (non-rejected) record; fall back to a rejected one.
        existing = Draft.search(
            [("zan_id", "=", zan_id), ("state", "!=", "rejected")], order="id desc", limit=1
        ) or Draft.search([("zan_id", "=", zan_id)], order="id desc", limit=1)
        if existing:
            if existing.state == "rejected":
                return (
                    "This Zan ID already has a rejected record (ID %s). "
                    "Please update that record instead of registering again." % existing.id
                )
            if existing.state == "published":
                return "Beneficiary with this Zan ID already exists in the system."
            return "Beneficiary with this Zan ID already exists in Not Verified records."

        id_type = request.env["g2p.id.type"].sudo().search([("name", "=", "Zanzibar ID")], limit=1)
        if id_type:
            reg_id = request.env["g2p.reg.id"].sudo().search(
                [("id_type", "=", id_type.id), ("value", "=", zan_id)], limit=1
            )
            if reg_id and reg_id.partner_id:
                return "Beneficiary with this Zan ID already exists in the system."
        return None

    def _validate_id_type(self, id_type_name, value):
        """Validate an ID value against the regex pattern defined in the ID Type configuration.
        Returns error message or None if valid.
        """
        if not value:
            return None
        id_type = request.env["g2p.id.type"].sudo().search([("name", "=", id_type_name)], limit=1)
        if id_type and id_type.id_validation:
            if not re.match(id_type.id_validation, value):
                return f"Invalid format for {id_type_name}. Please match the required pattern."
        return None

    @http.route(
        ["/portal/registration/individual/create/submit"],
        type="http",
        auth="user",
        website=True,
        csrf=False,
    )
    def individual_create_submit(self, **kw):
        try:
            # Normalize the Zan ID once so the duplicate check, the stored value
            # and the unique index all compare the same string.
            if kw.get("benf_zan_id"):
                kw["benf_zan_id"] = kw["benf_zan_id"].strip()

            # Validate phone numbers before processing
            phone_error = self._validate_tz_phone(kw.get("mobile"), strict_length=True, required=True)
            if phone_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Beneficiary Mobile: {phone_error}"},
                )
            nominee_phone_error = self._validate_tz_phone(kw.get("nominee_mobile"))
            if nominee_phone_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Nominee Mobile: {nominee_phone_error}"},
                )

            # Validate IDs before processing
            zan_id_error = self._validate_id_type("Zanzibar ID", kw.get("benf_zan_id"))
            if zan_id_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Beneficiary Zan ID: {zan_id_error}"},
                )
            nominee_zan_id_error = self._validate_id_type("Nominee Zanzibar ID", kw.get("nominee_zanid"))
            if nominee_zan_id_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Nominee Zan ID: {nominee_zan_id_error}"},
                )

            # Ensure Beneficiary Zan ID and Nominee Zan ID are not the same
            benf_zan_id = kw.get("benf_zan_id")
            nominee_zanid = kw.get("nominee_zanid")
            if benf_zan_id and nominee_zanid and benf_zan_id.strip() == nominee_zanid.strip():
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": "Beneficiary Zan ID and Nominee Zan ID cannot be the same."},
                )

            # Re-check duplicates at save time: the lookup only runs once, before the
            # form is filled, so repeated submits would otherwise create duplicates.
            duplicate_error = self._get_zan_id_duplicate_error(benf_zan_id)
            if duplicate_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": duplicate_error},
                )

            user = request.env.user
            # Name construction: First Name, Middle Name, Additional Name, Surname
            name_parts = [
                kw.get("given_name"),
                kw.get("middle_name"),
                kw.get("addl_name"),
                kw.get("family_name"),
            ]
            name = " ".join(p.strip() for p in name_parts if p and p.strip())
            
            if kw.get("birthdate") == "":
                birthdate = False
            else:
                birthdate = kw.get("birthdate")

            # Mirror data dict from main.py (lines 481-534)
            data = {
                "given_name": kw.get("given_name"),
                "middle_name": kw.get("middle_name"),
                "addl_name": kw.get("addl_name"),
                "family_name": kw.get("family_name"),
                "name": name.strip(),
                "birthdate": birthdate,
                "gender": kw.get("gender"),
                "email": kw.get("email"),
                "user_id": user.id,
                "is_registrant": True,
                "is_group": False,
                # Additional fields - street, street2 as address
                "address": ", ".join(filter(None, [kw.get("street"), kw.get("street2")])),
                "street": kw.get("street") or "",
                "street2": kw.get("street2") or "",
                "occupation": kw.get("occupation"),
                "income": float(kw.get("income", 0.0)) if kw.get("income") else 0.0,
                "education_level": kw.get("education_level"),
                "employment_status": kw.get("employment_status"),
                "marital_status": kw.get("marital_status"),
                # Nominee Info
                "nominee_first_name": kw.get("nominee_first_name"),
                "nominee_middle_name": kw.get("nominee_middle_name"),
                "nominee_last_name": kw.get("nominee_last_name"),
                "nominee_mobile": kw.get("nominee_mobile"),
                "nominee_gender": kw.get("nominee_gender"),
                "nominee_zanid": kw.get("nominee_zanid"),
                "nominee_rel_benf": kw.get("nominee_rel_benf"),
                "nominee_house_street": kw.get("nominee_house_street"),
                "nominee_shehia": kw.get("nominee_shehia"),
                "nominee_region": kw.get("nominee_region"),
                "nominee_district": kw.get("nominee_district"),
                "nominee_post_code": kw.get("nominee_post_code"),
                # Pension Info
                "other_pension": kw.get("other_pension"),
                "scheme_name": kw.get("scheme_name"),
                # Payment Info
                "payment_mode": kw.get("payment_mode"),
                "bank_name": kw.get("bank_name"),
                "account_num": kw.get("account_num"),
                "account_name": kw.get("account_name"),
                "mobile_wallet": kw.get("mobile_wallet"),
                # New Fields
                "street": kw.get("street"),
                "street2": kw.get("street2"),
                "region": int(kw.get("region")) if kw.get("region") else False,
                "district": int(kw.get("district")) if kw.get("district") else False,
                "benf_post_code": kw.get("benf_post_code"),
                # "benf_zan_id" removed (stored in reg_ids)
                "disability": kw.get("disability"),
                "type_of_disability": kw.get("type_of_disability"),
                "is_receiving_allowance": kw.get("is_receiving_allowance"),
                "has_health_insurance": kw.get("has_health_insurance"),
            }

            # Store phone numbers as plain strings only (ORM records created on publish)
            if kw.get("mobile"):
                data["phone"] = kw.get("mobile")
            if kw.get("nominee_mobile"):
                data["nominee_mobile"] = kw.get("nominee_mobile")

            # Store IDs as plain strings only (ORM records created on publish)
            if kw.get("benf_zan_id"):
                data["benf_zan_id"] = kw.get("benf_zan_id")
            if kw.get("nominee_zanid"):
                data["nominee_zanid"] = kw.get("nominee_zanid")

            # Handle images (Mirror from main.py)
            if kw.get("nominee_image"):
                data["nominee_image"] = base64.b64encode(kw.get("nominee_image").read()).decode('utf-8')
            elif kw.get("nominee_image_b64"):
                data["nominee_image"] = kw.get("nominee_image_b64")

            if kw.get("zan_image"):
                data["zan_image"] = base64.b64encode(kw.get("zan_image").read()).decode('utf-8')
            elif kw.get("zan_image_b64"):
                data["zan_image"] = kw.get("zan_image_b64")

            if kw.get("beneficiary_image"):
                image_data = base64.b64encode(kw.get("beneficiary_image").read()).decode('utf-8')
                data["image_1920"] = image_data
                data["beneficiary_image"] = image_data
            elif kw.get("beneficiary_image_b64"):
                image_data = kw.get("beneficiary_image_b64")
                data["image_1920"] = image_data
                data["beneficiary_image"] = image_data

            # Create the draft record
            vals = {
                'given_name': kw.get('given_name'),
                'middle_name': kw.get('middle_name'),
                'family_name': kw.get('family_name'),
                'addl_name': kw.get('addl_name'),
                'zan_id': kw.get('benf_zan_id'),
                'birthdate_date': birthdate,
                'registration_date': fields.Date.today(),
                'gender': kw.get('gender'),
                'phone': kw.get('mobile'),
                'nominee_mobile': kw.get('nominee_mobile'),
                'state': 'draft',
                'name': name.strip(),
                'partner_data': json.dumps(data),
            }
            try:
                # Savepoint so a unique-index violation from a concurrent submit
                # does not abort the whole request transaction.
                with request.env.cr.savepoint():
                    request.env['draft.record'].sudo().create(vals)
            except pg_errors.UniqueViolation:
                _logger.warning("Duplicate draft submit blocked for Zan ID %s", benf_zan_id)
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": "Beneficiary with this Zan ID already exists in Not Verified records."},
                )
            return request.redirect("/portal/registration/individual")
        except Exception as e:
            _logger.exception("Error while submitting individual registration: %s", str(e))
            return request.render(
                "g2p_registration_portal_base.error_template",
                {"error_message": f"Error while submitting individual registration: {str(e)}"},
            )

    @http.route(["/portal/registration/individual/update/<int:_id>"], type="http", auth="user", csrf=False)
    def indvidual_update(self, _id, **kw):
        self.check_roles("Agent")
        try:
            gender = request.env["gender.type"].sudo().search([])
            regions = request.env["g2p.region"].sudo().search([])
            districts = request.env["g2p.district"].sudo().search([])
            shehias = request.env["g2p.shehia"].sudo().search([("active", "=", True)])
            id_types = request.env["g2p.id.type"].sudo().search([])
            
            beneficiary = request.env["draft.record"].sudo().browse(_id).exists()
            if not beneficiary:
                return super().indvidual_update(_id, **kw)

            if beneficiary.state == "published":
                return request.redirect(f"/portal/registration/individual/view/{_id}")

            mock_partner = MockPartner(beneficiary, request.env)

            return request.render("g2p_registration_portal_base.individual_update_form_template", {
                "beneficiary": mock_partner,
                "gender": gender,
                "regions": regions,
                "districts": districts,
                "shehias": shehias,
                "id_types": id_types,
            })
        except Exception as e:
            _logger.exception("Error loading individual update view: %s", str(e))
            return request.render("g2p_registration_portal_base.error_template", {
                "error_message": "An error occurred while loading the view: " + str(e)
            })

    @http.route(
        "/portal/registration/individual/update/submit",
        type="http",
        auth="user",
        website=True,
        csrf=False,
    )
    def update_individual_submit(self, **kw):
        try:
            # The Zan ID cannot be changed on update: the field is read-only in the
            # form, and here we enforce it server-side by always using the stored value.
            existing_draft = False
            if kw.get("group_id"):
                existing_draft = request.env["draft.record"].sudo().browse(int(kw["group_id"])).exists()
            if existing_draft and existing_draft.zan_id:
                if (kw.get("benf_zan_id") or "").strip() != existing_draft.zan_id:
                    _logger.warning(
                        "Ignored Zan ID change on draft %s (%r -> %r)",
                        existing_draft.id, existing_draft.zan_id, kw.get("benf_zan_id"),
                    )
                kw["benf_zan_id"] = existing_draft.zan_id
            elif existing_draft and kw.get("benf_zan_id"):
                # Legacy record without a stored Zan ID: allow setting it once,
                # but only if it is not used by another record / registrant.
                kw["benf_zan_id"] = kw["benf_zan_id"].strip()
                duplicate_error = self._get_zan_id_duplicate_error(kw["benf_zan_id"])
                if duplicate_error:
                    return request.render(
                        "g2p_registration_portal_base.error_template",
                        {"error_message": duplicate_error},
                    )

            # Validate phone numbers before processing
            phone_error = self._validate_tz_phone(kw.get("mobile"), strict_length=True, required=True)
            if phone_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Beneficiary Mobile: {phone_error}"},
                )
            nominee_phone_error = self._validate_tz_phone(kw.get("nominee_mobile"))
            if nominee_phone_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Nominee Mobile: {nominee_phone_error}"},
                )

            # Validate IDs before processing
            zan_id_error = self._validate_id_type("Zanzibar ID", kw.get("benf_zan_id"))
            if zan_id_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Beneficiary Zan ID: {zan_id_error}"},
                )
            nominee_zan_id_error = self._validate_id_type("Nominee Zanzibar ID", kw.get("nominee_zanid"))
            if nominee_zan_id_error:
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": f"Nominee Zan ID: {nominee_zan_id_error}"},
                )

            # Ensure Beneficiary Zan ID and Nominee Zan ID are not the same
            benf_zan_id = kw.get("benf_zan_id")
            nominee_zanid = kw.get("nominee_zanid")
            if benf_zan_id and nominee_zanid and benf_zan_id.strip() == nominee_zanid.strip():
                return request.render(
                    "g2p_registration_portal_base.error_template",
                    {"error_message": "Beneficiary Zan ID and Nominee Zan ID cannot be the same."},
                )

            draft_id = kw.get("group_id")
            if not draft_id:
                # Fallback to base class if no draft_id (though in this module it should be draft_id)
                return super().update_individual_submit(**kw)

            draft = request.env["draft.record"].sudo().browse(int(draft_id)).exists()
            if not draft:
                return super().update_individual_submit(**kw)

            if draft.state == "published":
                return request.redirect(f"/portal/registration/individual/view/{draft.id}")

            try:
                current_data = json.loads(draft.partner_data or '{}')
            except:
                current_data = {}
            
            def normalize_space(text):
                if not isinstance(text, str):
                    return text
                return " ".join(text.split()).strip()

            # Mirror field_map from main.py (lines 582-617)
            field_map = {
                "given_name": "given_name",
                "middle_name": "middle_name",
                "addl_name": "addl_name",
                "family_name": "family_name",
                "gender": "gender",
                "email": "email",
                "occupation": "occupation",
                "education_level": "education_level",
                "employment_status": "employment_status",
                "marital_status": "marital_status",
                "nominee_first_name": "nominee_first_name",
                "nominee_middle_name": "nominee_middle_name",
                "nominee_last_name": "nominee_last_name",
                "nominee_mobile": "nominee_mobile",
                "nominee_gender": "nominee_gender",
                "nominee_zanid": "nominee_zanid",
                "nominee_rel_benf": "nominee_rel_benf",
                "nominee_house_street": "nominee_house_street",
                "nominee_shehia": "nominee_shehia",
                "nominee_region": "nominee_region",
                "nominee_district": "nominee_district",
                "nominee_post_code": "nominee_post_code",
                "other_pension": "other_pension",
                "scheme_name": "scheme_name",
                "payment_mode": "payment_mode",
                "bank_name": "bank_name",
                "account_num": "account_num",
                "account_name": "account_name",
                "mobile_wallet": "mobile_wallet",
                "street": "street",
                "street2": "street2",
                "benf_post_code": "benf_post_code",
                "disability": "disability",
                "type_of_disability": "type_of_disability",
                "is_receiving_allowance": "is_receiving_allowance",
                "has_health_insurance": "has_health_insurance",
            }

            vals = current_data.copy()
            for kw_key, val_key in field_map.items():
                if kw_key in kw:
                    vals[val_key] = normalize_space(kw.get(kw_key))

            # Special handling for birthdate
            if "birthdate" in kw:
                vals["birthdate"] = kw.get("birthdate") if kw.get("birthdate") != "" else False

            # Special handling for address: street, street2 as address
            street = kw.get("street") if "street" in kw else (current_data.get("street") or "")
            street2 = kw.get("street2") if "street2" in kw else (current_data.get("street2") or "")
            vals["street"] = street
            vals["street2"] = street2
            vals["address"] = ", ".join(filter(None, [street, street2]))

            # Numeric fields
            if "income" in kw:
                try: vals["income"] = float(kw.get("income", 0.0))
                except: pass

            # Mandatory relational fields
            if "region" in kw:
                try: 
                    reg_id = int(kw.get("region")) if kw.get("region") else False
                    vals["region"] = reg_id
                    vals["region_id"] = reg_id
                except: pass
            if "district" in kw:
                try: 
                    dist_id = int(kw.get("district")) if kw.get("district") else False
                    vals["district"] = dist_id
                    vals["district_id"] = dist_id
                except: pass

            # Extra specific fields
            if "disability" in kw: vals["disability"] = kw.get("disability")
            if "type_of_disability" in kw: vals["type_of_disability"] = kw.get("type_of_disability")
            if "is_receiving_allowance" in kw: vals["is_receiving_allowance"] = kw.get("is_receiving_allowance")
            if "has_health_insurance" in kw: vals["has_health_insurance"] = kw.get("has_health_insurance")
            if "benf_post_code" in kw: vals["benf_post_code"] = kw.get("benf_post_code")
            if "street" in kw: vals["street"] = kw.get("street")
            if "street2" in kw: vals["street2"] = kw.get("street2")
            
            # Address update: street, street2 as address
            if "street" in kw: vals["street"] = kw.get("street")
            if "street2" in kw: vals["street2"] = kw.get("street2")
            if "street" in kw or "street2" in kw:
                vals["address"] = ", ".join(filter(None, [vals.get("street"), vals.get("street2")]))

            # Name construction: First Name, Middle Name, Additional Name, Surname
            f_name = kw.get("family_name") if "family_name" in kw else (current_data.get("family_name") or "")
            g_name = kw.get("given_name") if "given_name" in kw else (current_data.get("given_name") or "")
            m_name = kw.get("middle_name") if "middle_name" in kw else (current_data.get("middle_name") or "")
            a_name = kw.get("addl_name") if "addl_name" in kw else (current_data.get("addl_name") or "")
            
            new_parts = []
            if g_name: new_parts.append(g_name)
            if m_name: new_parts.append(m_name)
            if a_name: new_parts.append(a_name)
            if f_name: new_parts.append(f_name)
            vals["name"] = " ".join(" ".join(new_parts).split()).strip()

            # Store phone numbers as plain strings only (ORM records created on publish)
            if kw.get("mobile"):
                vals["phone"] = normalize_space(kw.get("mobile"))
            if kw.get("nominee_mobile"):
                vals["nominee_mobile"] = normalize_space(kw.get("nominee_mobile"))

            # Store IDs as plain strings only (ORM records created on publish)
            if kw.get("benf_zan_id"):
                vals["benf_zan_id"] = kw.get("benf_zan_id")
            if kw.get("nominee_zanid"):
                vals["nominee_zanid"] = kw.get("nominee_zanid")

            # Image Handling (Mirror from main.py lines 765-774)
            if kw.get("nominee_image"):
                vals["nominee_image"] = base64.b64encode(kw.get("nominee_image").read()).decode('utf-8')
            elif kw.get("nominee_image_b64"):
                vals["nominee_image"] = kw.get("nominee_image_b64")

            if kw.get("zan_image"):
                vals["zan_image"] = base64.b64encode(kw.get("zan_image").read()).decode('utf-8')
            elif kw.get("zan_image_b64"):
                vals["zan_image"] = kw.get("zan_image_b64")

            if kw.get("beneficiary_image"):
                image_data = base64.b64encode(kw.get("beneficiary_image").read()).decode('utf-8')
                vals["image_1920"] = image_data
                vals["beneficiary_image"] = image_data
            elif kw.get("beneficiary_image_b64"):
                image_data = kw.get("beneficiary_image_b64")
                vals["image_1920"] = image_data
                vals["beneficiary_image"] = image_data

            # Mandatory flags
            vals.update({
                "is_registrant": True,
                "is_group": False,
                "db_import": "yes",
            })

            # Write back to draft - Simplified as all fields are now computed in the backend
            draft.write({
                'partner_data': json.dumps(vals),
            })
            return request.redirect("/portal/registration/individual")
        except Exception as e:
            _logger.exception("Error while updating individual registration: %s", str(e))
            return request.render(
                "g2p_registration_portal_base.error_template",
                {"error_message": f"An error occurred: {str(e)}"},
            )

    @http.route(
        ["/portal/registration/individual/view/<int:_id>"],
        type="http",
        auth="user",
        csrf=False,
    )
    def individual_view_details(self, _id, **kw):
        self.check_roles("Agent")
        try:
            gender = request.env["gender.type"].sudo().search([])
            regions = request.env["g2p.region"].sudo().search([])
            districts = request.env["g2p.district"].sudo().search([])
            id_types = request.env["g2p.id.type"].sudo().search([])

            beneficiary = request.env["draft.record"].sudo().browse(_id).exists()
            if not beneficiary:
                return super().individual_view_details(_id, **kw)

            mock_partner = MockPartner(beneficiary, request.env)

            return request.render("g2p_social_registry_model.individual_view_details_readonly", {
                "beneficiary": mock_partner,
                "gender": gender,
                "regions": regions,
                "districts": districts,
                "id_types": id_types,
            })
        except Exception as e:
            _logger.exception("Error loading individual details view: %s", str(e))
            return request.render(
                "g2p_registration_portal_base.error_template",
                {"error_message": f"An error occurred while loading the view: {str(e)}"},
            )
