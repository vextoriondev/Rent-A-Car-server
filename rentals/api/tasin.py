import hashlib
import re
from decimal import Decimal
from datetime import date, datetime
from typing import Literal, Optional, List, Dict, Any
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum, Q, ProtectedError, F
from django.http import HttpRequest
from ninja import Router, Schema, Header, Field
from ninja.errors import HttpError
from django.utils import timezone
from .errors import ApiError
from .office import Opening, openings
from ..rbac import MODULE_REGISTRY
from ..models import (
    Organization, Membership, Party, Vehicle, IdempotencyRecord,
    VehicleDetail, PartyDetail, Duty, Garage, MaintenanceRecord,
    VehiclePaper, FinancialAccount, AccountTransaction, SystemAlert, CompanyProfile,
    TasinInvoice, TasinInvoiceItem, TasinInvoicePayment,
    DriverAttendance, SparePart, PartConsumption, DueFollowUp,
    CustomReminder, TripDispatch, PrivateDocument, Agreement, TasinAgreement,
    UserProfile, UserModulePermission, AccessRequest, AuditEvent
)
from ..services import tasin_invoices as tasin_inv
from ..services.tasin import (
    get_dashboard_kpis, get_or_create_company_profile,
    generate_invoice_number, calculate_vehicle_profitability,
    get_document_expiries_report, get_account_ledger_report,
    calculate_previous_month_comparison, auto_increment_mobil_count,
    get_driver_attendance_register, dispatch_duty_trip_sheet,
    check_duplicate_expense, renew_agreement_service,
    reconcile_bank_statement, build_custom_report,
)
from ..services import trips
from ..services import finance as fin
from ..services import sms_alpha, sms_usage, finnotify, fin_events
from ..services.audit import audit
from ..models import SmsLog
from ..services.files.attachments import profile_map, NO_PHOTO
from .tasin_auth import tasin_auth
from ..services import garage as garage_svc
from ..rbac import (
    get_user_permissions_payload, get_user_role, check_permission, has_module_action,
    is_super_admin, is_main_admin, can_admin_grant_permission, normalize_role, ASSIGNABLE_ROLES, PERMISSION_ACTIONS,
    can_admin_manage_target_user, get_user_module_permissions_map,
    MODULE_REGISTRY, ALL_MODULE_KEYS, DEFAULT_ROLE_MODULE_ACTIONS
)

Date = date  # schema fields named `date` shadow the type inside class bodies
router = Router(auth=tasin_auth)
D = Decimal

def _get_org(request: HttpRequest, org_id: int | None = None) -> Organization:
    """The organization named in the URL. Membership/RBAC were already enforced by `tasin_auth`; there is no fallback
    to "some other organization" and nothing is created here."""
    if org_id is not None:
        org = Organization.objects.filter(pk=org_id).first()
        if not org:
            raise fin.FinanceError('not_found', 'Organization not found', status=404)
        return org
    membership = Membership.objects.filter(user=request.user).select_related('organization').first()
    if membership:
        return membership.organization
    if is_super_admin(request.user):
        org = Organization.objects.first()
        if org:
            return org
    raise fin.FinanceError('forbidden', 'You do not belong to an organization', status=403)

def _resolve_actor(request: HttpRequest, org: Organization):
    """The signed-in user. Never taken from headers, query strings or payloads, and never defaulted to an admin."""
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        raise fin.FinanceError('unauthorized', 'Authentication required', status=401)
    return user

# ─── SCHEMAS ─────────────────────────────────────────────────────────────────

class DutyIn(Schema):
    date: Date
    client_id: Optional[str] = ''
    client_name: str = Field(max_length=180)
    vehicle_id: Optional[str] = ''
    vehicle_reg: str = Field(max_length=64)
    driver_id: Optional[str] = ''
    driver_name: str = Field(max_length=180)
    pickup_location: str = Field(max_length=220)
    destination: str = Field(max_length=220)
    start_time: str = ''
    started_at: datetime | None = None
    ended_at: datetime | None = None
    customer_address: str = Field('', max_length=300)
    owner_id: str = ''
    owner_name: str = Field('', max_length=180)
    driver_phone: str = Field('', max_length=40)
    owner_phone: str = Field('', max_length=40)
    end_time: str = ''
    duty_type: Literal['Monthly', 'Daily', 'Trip', 'Outstation'] = 'Daily'
    customer_contact: str = Field('', max_length=40)
    description: str = ''
    agreed_rent: Decimal = D(0)
    fuel_cost: Decimal = D(0)
    overtime_charge: Decimal = D(0)
    driver_allowance: Decimal = D(0)
    additional_charge: Decimal = D(0)
    discount: Decimal = D(0)
    status: Literal['Scheduled', 'Running', 'Completed', 'Cancelled'] = 'Scheduled'

class DutyStatusIn(Schema):
    status: Literal['Scheduled', 'Running', 'Completed', 'Cancelled']

class OwnerIn(Schema):
    openings: list[Opening] = Field(default_factory=list, max_length=50)
    name: str
    phone: str
    alt_mobile: str = ''
    email: str = ''
    nid: str = ''
    present_address: str = ''
    permanent_address: str = ''
    bank_name: str = ''
    account_name: str = ''
    account_number: str = ''
    branch_name: str = ''
    account_type: str = 'Savings'
    joining_date: Optional[Date] = None
    status: str = 'Active'
    opening_balance: Decimal = D(0)
    opening_balance_type: str = 'payable'  # payable | receivable | other
    opening_balance_direction: Optional[str] = None
    opening_balance_date: Optional[Date] = None
    opening_balance_description: str = ''
    opening_balance_reference: str = ''

class VehicleInCustom(Schema):
    registration: Optional[str] = ''
    reg_no: Optional[str] = ''
    brand: str = 'Toyota'
    model: str = ''
    year: int = 2021
    category: str = 'Sedan'
    color: str = 'White'
    chassis_no: str = ''
    engine_no: str = ''
    registration_date: Optional[Date] = None
    agreement_start: Optional[Date] = None
    agreement_end: Optional[Date] = None
    owner_id: Optional[int] = None
    driver_id: Optional[int] = None
    monthly_rent: Decimal = D(0)
    status: Literal['Available', 'On Duty', 'In Garage', 'Inactive'] = 'Available'

class VehiclePaperIn(Schema):
    paper_type: Literal['registration', 'fitness', 'tax_token', 'insurance', 'route_permit', 'custom']
    paper_number: str = ''
    issue_date: Optional[Date] = None
    expiry_date: Optional[Date] = None
    status: str = 'Valid'
    document_url: str = ''

class DriverIn(Schema):
    openings: list[Opening] = Field(default_factory=list, max_length=50)
    email: str = ''
    name: str
    phone: str
    alt_mobile: str = ''
    nid: str = ''
    present_address: str = ''
    dob: Optional[date] = None
    joining_date: Optional[Date] = None
    license_no: str = ''
    license_type: str = 'Professional'
    license_expiry: Optional[date] = None
    emergency_contact: str = ''
    assigned_vehicle_id: Optional[int] = None
    monthly_salary: Decimal = D(18000)
    daily_allowance: Decimal = D(300)
    advance: Decimal = D(0)
    status: str = 'Active'
    previous_salary_due: Decimal = D(0)
    previous_fuel_gas_due: Decimal = D(0)
    opening_balance_date: Optional[Date] = None

class ClientIn(Schema):
    openings: list[Opening] = Field(default_factory=list, max_length=50)
    name: str
    contact_person: str
    phone: str
    email: str = ''
    address: str = ''
    billing_address: str = ''
    trade_license: str = ''
    client_type: Literal['Individual', 'Company', 'Government'] = 'Company'
    joining_date: Optional[Date] = None
    status: str = 'Active'
    opening_balance: Decimal = D(0)
    opening_balance_type: str = 'receivable'  # receivable | payable | other
    opening_balance_direction: Optional[str] = None
    opening_balance_date: Optional[Date] = None
    opening_balance_description: str = ''
    opening_balance_reference: str = ''

class PaymentActionIn(Schema):
    amount: Decimal
    payment_method: str = 'Cash'
    reference: str = ''
    note: str = ''
    date: Optional[Date] = None

class GarageIn(Schema):
    openings: list[Opening] = Field(default_factory=list, max_length=50)
    name: str
    contact_person: str = ''
    mobile: str
    email: str = ''
    address: str = ''
    garage_type: Literal['General', 'AC Specialist', 'Body Works', 'Engine', 'Electrical'] = 'General'
    mechanic: str = Field('', max_length=120)
    status: Literal['Active','Inactive'] = 'Active'

class RepairItem(Schema):
    kind: Literal['Part','Labour']
    name: str = Field(max_length=160)
    quantity: int = Field(gt=0, le=100000)
    rate: Decimal = Field(ge=0, max_digits=12, decimal_places=2)


class MaintenanceIn(Schema):
    mechanic: str = Field('',max_length=120)
    items: list[RepairItem] = Field(default_factory=list,max_length=150)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    vehicle_reg: str
    garage_name: str
    date: Date
    problem_description: str
    service_type: Literal['Engine', 'Gearbox', 'Suspension', 'Brake', 'Electrical', 'AC', 'Tyre', 'Battery', 'Oil Change', 'General Service', 'Other', 'Custom'] = 'General Service'
    custom_purpose: str = ''
    parts_details: str = ''
    labour_cost: Decimal = D(0)
    parts_cost: Decimal = D(0)
    expected_delivery: Optional[date] = None
    actual_delivery: Optional[date] = None
    status: Literal['Pending', 'In Progress', 'Completed', 'Delivered'] = 'Pending'

class ExpenseInCustom(Schema):
    recipient_phone: str = Field('', max_length=32)
    recipient_email: str = Field('', max_length=254)
    date: Date
    category: str
    title: str
    amount: Decimal
    payment_method: str = 'Cash'
    account_name: str = 'Main Cash Account'
    paid_to: str = ''
    reference: str = ''
    note: str = ''
    vehicle_reg: str = ''

class FinancialAccountIn(Schema):
    name: str
    account_number: str = ''
    account_type: Literal['Cash', 'Bank', 'Mobile Banking'] = 'Bank'
    bank_name: str = ''
    branch_name: str = ''
    opening_balance: Decimal = D(0)

class TransferIn(Schema):
    from_account_id: int
    to_account_id: int
    amount: Decimal
    reference: str = ''
    description: str = ''
    date: Optional[Date] = None

class AlertIn(Schema):
    alert_type: Literal['payment', 'agreement', 'document', 'maintenance', 'custom'] = 'custom'
    severity: Literal['info', 'warning', 'danger'] = 'info'
    title: str
    detail: str = ''
    due_date: Optional[Date] = None
    related_id: str = ''

class CompanyProfileIn(Schema):
    company_name: str
    address: str
    phone: str
    email: str
    website: str = ''
    bin: str = ''
    tin: str = ''
    details: str = ''
    currency: str = 'BDT'
    timezone: str = 'Asia/Dhaka'

class ModuleActionItemIn(Schema):
    can_view: bool = False
    can_create: bool = False
    can_edit: bool = False
    can_delete: bool = False
    can_export: bool = False
    can_approve: bool = False

class UserCreateIn(Schema):
    username: str
    password: str
    email: str = ''
    role: str = 'staff'
    name: Optional[str] = ''
    phone: Optional[str] = ''
    designation: Optional[str] = 'Operations Staff'
    department: Optional[str] = 'Operations'
    employee_id: Optional[str] = ''
    status: Optional[str] = 'Active'
    is_main_admin: Optional[bool] = False
    initial_modules: Optional[List[str]] = None
    module_permissions: Optional[Dict[str, ModuleActionItemIn]] = None

class UserProfileUpdateIn(Schema):
    name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = None
    phone: Optional[str] = None
    designation: Optional[str] = None
    department: Optional[str] = None
    employee_id: Optional[str] = None
    status: Optional[str] = None
    is_main_admin: Optional[bool] = None
    module_permissions: Optional[Dict[str, ModuleActionItemIn]] = None

class UserPasswordResetIn(Schema):
    new_password: str

class UserPermissionsUpdateIn(Schema):
    modules: Dict[str, ModuleActionItemIn]

class AccessRequestCreateIn(Schema):
    module: str
    can_view: bool = True
    can_create: bool = False
    can_edit: bool = False
    can_delete: bool = False
    can_export: bool = False
    can_approve: bool = False
    reason: str
    user_id: Optional[int] = None
    username: Optional[str] = None

class AccessRequestApproveIn(Schema):
    can_view: Optional[bool] = None
    can_create: Optional[bool] = None
    can_edit: Optional[bool] = None
    can_delete: Optional[bool] = None
    can_export: Optional[bool] = None
    can_approve: Optional[bool] = None
    notes: Optional[str] = ''
    reviewer_username: Optional[str] = None
    reviewer_id: Optional[int] = None

class AccessRequestRejectIn(Schema):
    rejection_reason: str = ''
    reviewer_username: Optional[str] = None
    reviewer_id: Optional[int] = None

class InvoiceItemIn(Schema):
    description: str
    quantity: Decimal = D(1)
    unit_price: Decimal
    duty_id: Optional[int] = None

class InvoiceCreateIn(Schema):
    client_id: int
    issue_date: Date
    due_date: Date
    discount: Decimal = D(0)
    tax: Decimal = D(0)
    notes: Optional[str] = ''
    duty_ids: list[int] = []
    custom_items: list[InvoiceItemIn] = []

class InvoicePaymentIn(Schema):
    date: Date
    amount: Decimal
    payment_method: str = 'Cash'
    account_id: Optional[int] = None
    reference: Optional[str] = ''
    notes: Optional[str] = ''

class AttendanceIn(Schema):
    started_at: datetime | None = None
    ended_at: datetime | None = None
    driver_id: int
    date: Date
    status: Literal['Present', 'Absent', 'On Duty', 'Leave'] = 'Present'
    duty_id: Optional[int] = None
    notes: Optional[str] = ''

class DispatchIn(Schema):
    channel: str = 'SMS'            # 'SMS' or 'WhatsApp', any capitalisation
    notes: str = ''

class SparePartIn(Schema):
    part_code: str = Field(max_length=40)
    name: str = Field(max_length=180)
    category: str = Field('Mobil/Oil', max_length=80)
    unit: str = Field('Litre', max_length=30)
    quantity: Decimal = D(0)
    cost_per_unit: Decimal = D(0)
    supplier: Optional[str] = Field('', max_length=180)
    low_stock_threshold: Decimal = D(5)
    notes: Optional[str] = ''
    expected_quantity: Decimal | None = None

class PartConsumeIn(Schema):
    maintenance_id: int
    quantity: Decimal = D(1)
    date: Optional[Date] = None

class DueFollowUpIn(Schema):
    party_id: int
    party_type: str = 'Customer'
    follow_up_date: Date
    contact_method: Literal['Phone Call', 'WhatsApp', 'In Person', 'Email'] = 'Phone Call'
    notes: str
    next_follow_up_date: Optional[Date] = None
    responsible_staff: Optional[str] = ''
    status: Literal['Pending', 'Completed', 'Overdue'] = 'Pending'

class CustomReminderIn(Schema):
    title: str
    reminder_date: Date
    reminder_time: str = '09:00 AM'
    description: Optional[str] = ''
    related_entity_type: str = 'General'
    related_entity_id: Optional[str] = ''
    assigned_staff: Optional[str] = ''
    status: Literal['Pending', 'Completed', 'Overdue'] = 'Pending'

class CustomReportIn(Schema):
    module: str
    fields: list[str] = []
    start_date: Optional[Date] = None
    end_date: Optional[Date] = None
    status_filter: Optional[str] = None

class BankReconRowIn(Schema):
    date: str
    amount: Decimal
    type: Literal['Credit', 'Debit'] = 'Credit'
    description: Optional[str] = ''
    reference: Optional[str] = ''

class BankReconIn(Schema):
    account_id: int
    rows: list[BankReconRowIn]

class DocumentUploadIn(Schema):
    entity_type: str
    entity_id: str
    document_type: str
    file_name: str
    file_base64: str
    mime_type: str = 'application/pdf'

class RenewAgreementIn(Schema):
    new_start_date: Date
    new_end_date: Date
    new_monthly_rent: Decimal

# ─── 0. SYSTEM HEALTH & CONNECTION CHECK (auth=None) ──────────────────────────

@router.get('/health', auth=None)
def health_check(request):
    """Universal healthcheck for server and proxy validation."""
    return {'status': 'ok', 'message': 'TASIN ENTERPRISE Backend is connected and running', 'version': '1.0.0', 'time': datetime.now().isoformat()}

@router.get('/connection/status')
def connection_status(request):
    """UI Connection verification endpoint."""
    org = _get_org(request)
    profile = get_or_create_company_profile(org)
    return {
        'connected': True,
        'system': 'TASIN ENTERPRISE – Rent a Car Management Software',
        'organization_id': org.pk,
        'organization_name': org.name,
        'company_profile': {
            'name': profile.company_name,
            'phone': profile.phone,
            'email': profile.email,
            'address': profile.address,
            'currency': profile.currency,
            'timezone': profile.timezone
        },
        'total_modules': len(MODULE_REGISTRY),
        'modules': [
            {'id': 1, 'name': 'Dashboard (ড্যাশবোর্ড)'},
            {'id': 2, 'name': 'Owners Management (গাড়ির মালিক ব্যবস্থাপনা)'},
            {'id': 3, 'name': 'Vehicle Management (গাড়ি ব্যবস্থাপনা)'},
            {'id': 4, 'name': 'Drivers Management (ড্রাইভার ব্যবস্থাপনা)'},
            {'id': 5, 'name': 'Clients & Companies Management (ক্লায়েন্ট ও কোম্পানি ব্যবস্থাপনা)'},
            {'id': 6, 'name': 'Daily Operations / Duty Management (দৈনিক ডিউটি ব্যবস্থাপনা)'},
            {'id': 7, 'name': 'Daily Expenses Management (দৈনিক খরচ ব্যবস্থাপনা)'},
            {'id': 8, 'name': 'Maintenance & Garage Management (গাড়ি মেরামত ও গ্যারেজ ব্যবস্থাপনা)'},
            {'id': 9, 'name': 'Agreements & Documents Management (চুক্তি ও কাগজপত্র ব্যবস্থাপনা)'},
            {'id': 10, 'name': 'Accounts & Transactions (হিসাব ও লেনদেন ব্যবস্থাপনা)'},
            {'id': 11, 'name': 'Due & Collection Management (বকেয়া ও টাকা আদায় ব্যবস্থাপনা)'},
            {'id': 12, 'name': 'Global Vehicle Search & Statement (গাড়ি সার্চ ও পূর্ণাঙ্গ হিসাব)'},
            {'id': 13, 'name': 'Reports & Analytics (রিপোর্ট ও বিশ্লেষণ)'},
            {'id': 14, 'name': 'Notifications & Alerts (নোটিফিকেশন ও সতর্কবার্তা)'},
            {'id': 15, 'name': 'System Settings & User Management (সিস্টেম সেটিংস ও ব্যবহারকারী ব্যবস্থাপনা)'},
        ]
    }

@router.get('/tasin/overview')
def tasin_overview(request):
    """One-stop live snapshot feeding the entire frontend UI."""
    org = _get_org(request)
    kpis = get_dashboard_kpis(org)
    return {'org_id': org.pk, 'org_name': org.name, **kpis}

# ─── MODULE 01: DASHBOARD ────────────────────────────────────────────────────

@router.get('/orgs/{org_id}/dashboard/kpis')
def dashboard_kpis(request, org_id: int, date_filter: str | None = None, period: str | None = None):
    org = _get_org(request, org_id)
    target = date.today()
    period_mode = period or 'Monthly'
    if date_filter:
        if date_filter in ('Daily', 'Weekly', 'Monthly', 'Yearly'):
            period_mode = date_filter
        else:
            try:
                target = date.fromisoformat(date_filter)
            except (ValueError, TypeError):
                target = date.today()
    kpis = get_dashboard_kpis(org, target, period=period_mode)
    kpis['prev_month_comparison'] = calculate_previous_month_comparison(org)
    return kpis

# ─── MODULE 02: OWNERS MANAGEMENT ────────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-owners')
def list_owners(request, org_id: int):
    org = _get_org(request, org_id)
    owners = Party.objects.filter(organization=org, kind=Party.Kind.OWNER).select_related('detail').prefetch_related('vehicles')
    _ph = profile_map(org, 'party')
    out = []
    for o in owners:
        det = getattr(o, 'detail', None)
        v_count = o.vehicles.count()
        total_rent = sum((getattr(v, 'detail', None) and v.detail.monthly_rent) or D(0) for v in o.vehicles.all())
        payable = det.total_payable_owner if det else total_rent
        paid = det.total_paid_owner if det else D(0)
        out.append({
            **_ph.get(o.pk, NO_PHOTO),
            'id': str(o.pk),
            'ownerId': f'OWN-{o.pk:03d}',
            'name': o.name,
            'mobile': o.phone,
            'altMobile': det.alt_mobile if det else '',
            'email': o.email,
            'nid': det.nid if det else (o.nid_number or ''),
            'presentAddress': det.present_address if det else '',
            'permanentAddress': det.permanent_address if det else '',
            'bankName': det.bank_name if det else '',
            'accountName': det.account_name if det else '',
            'accountNumber': det.account_number if det else '',
            'branchName': det.branch_name if det else '',
            'accountType': det.account_type if det else 'Savings',
            'joiningDate': det.joining_date.isoformat() if det and det.joining_date else '',
            'status': det.status if det else 'Active',
            'totalVehicles': v_count,
            'totalRent': float(total_rent),
            'totalPayable': float(payable),
            'totalPaid': float(paid),
            'due': float(payable - paid),
            'vehicles': [{
                'id': str(v.pk),
                'registration': v.registration,
                'model': v.model_name,
                'status': getattr(v, 'detail', None) and v.detail.status or 'Available'
            } for v in o.vehicles.all()]
        })
    return out

@router.post('/orgs/{org_id}/tasin-owners')
def create_owner(request, org_id: int, payload: OwnerIn):
    org = _get_org(request, org_id)
    with transaction.atomic():
        p = Party.objects.create(
            organization=org,
            kind=Party.Kind.OWNER,
            name=payload.name.strip(),
            phone=payload.phone.strip(),
            email=payload.email.strip(),
            nid_number=payload.nid.strip()
        )
        PartyDetail.objects.create(
            party=p,
            alt_mobile=payload.alt_mobile.strip(),
            nid=payload.nid.strip(),
            present_address=payload.present_address.strip(),
            permanent_address=payload.permanent_address.strip(),
            bank_name=payload.bank_name.strip(),
            account_name=payload.account_name.strip(),
            account_number=payload.account_number.strip(),
            branch_name=payload.branch_name.strip(),
            account_type=payload.account_type.strip(),
            joining_date=payload.joining_date or date.today(),
            status=payload.status
        )
        if payload.opening_balance and payload.opening_balance > 0:
            fin.set_opening_balance(org, p, _resolve_actor(request, org), payload.opening_balance_type, payload.opening_balance,
                                    payload.opening_balance_date, payload.opening_balance_direction,
                                    payload.opening_balance_description, payload.opening_balance_reference)
        entry_ids = openings(org,request.user,'owner',p,payload.openings)
    return {'id': str(p.pk), 'ownerId': f'OWN-{p.pk:03d}', 'name': p.name, 'success': True, 'entryIds':entry_ids}

@router.put('/orgs/{org_id}/tasin-owners/{owner_id}')
def update_owner(request, org_id: int, owner_id: int, payload: OwnerIn):
    org = _get_org(request, org_id)
    p = Party.objects.filter(pk=owner_id, organization=org, kind=Party.Kind.OWNER).first()
    if not p: raise ApiError(404, 'Owner not found')
    p.name = payload.name.strip()
    p.phone = payload.phone.strip()
    p.email = payload.email.strip()
    p.nid_number = payload.nid.strip()
    p.save()
    det, _ = PartyDetail.objects.get_or_create(party=p)
    det.alt_mobile = payload.alt_mobile.strip()
    det.nid = payload.nid.strip()
    det.present_address = payload.present_address.strip()
    det.permanent_address = payload.permanent_address.strip()
    det.bank_name = payload.bank_name.strip()
    det.account_name = payload.account_name.strip()
    det.account_number = payload.account_number.strip()
    det.branch_name = payload.branch_name.strip()
    det.account_type = payload.account_type.strip()
    det.status = payload.status
    det.save()
    return {'id': str(p.pk), 'success': True}

@router.post('/orgs/{org_id}/tasin-owners/{owner_id}/payments')
def pay_owner(request, org_id: int, owner_id: int, payload: PaymentActionIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    p = Party.objects.filter(pk=owner_id, organization=org, kind=Party.Kind.OWNER).first()
    if not p: raise ApiError(404, 'Owner not found')
    entry, remaining, _ = fin.party_payment(org, owner_id, 'owner', _resolve_actor(request, org), payload.amount, payload.date or date.today(),
                                            payload.payment_method, payload.reference, payload.note, key=(idem or '')[:80] or None)
    return {'success': True, 'owner': p.name, 'amountPaid': float(payload.amount), 'remainingDue': float(remaining)}

@router.delete('/orgs/{org_id}/tasin-owners/{owner_id}')
def delete_owner(request, org_id: int, owner_id: int):
    org = _get_org(request, org_id)
    p = Party.objects.filter(pk=owner_id, organization=org, kind=Party.Kind.OWNER).first()
    if not p: raise ApiError(404, 'Owner not found')
    det, _ = PartyDetail.objects.get_or_create(party=p)
    det.status = 'Inactive'
    det.save()
    return {'id': str(p.pk), 'status': 'Inactive', 'success': True}

# ─── MODULE 03: VEHICLE MANAGEMENT ───────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-vehicles')
def list_vehicles(request, org_id: int):
    org = _get_org(request, org_id)
    vehicles = Vehicle.objects.filter(organization=org).select_related('owner', 'detail', 'detail__assigned_driver')
    _ph = profile_map(org, 'vehicle')
    out = []
    for v in vehicles:
        det = getattr(v, 'detail', None)
        driver_name = ''
        if det and det.assigned_driver:
            driver_name = det.assigned_driver.name
        out.append({
            **_ph.get(v.pk, NO_PHOTO),
            'id': str(v.pk),
            'vehicleId': f'VEH-{v.pk:03d}',
            'registration': v.registration,
            'regNo': v.registration,
            'brand': det.brand if det else 'Toyota',
            'model': det.model if det else v.model_name,
            'year': det.year if det else 2021,
            'category': det.category if det else 'Sedan',
            'color': det.color if det else 'White',
            'chassisNo': det.chassis_no if det else '',
            'engineNo': det.engine_no if det else '',
            'registrationDate': det.registration_date.isoformat() if det and det.registration_date else '',
            'status': det.status if det else 'Available',
            'ownerId': str(v.owner_id),
            'owner': v.owner.name,
            'driverId': str(det.assigned_driver_id) if det and det.assigned_driver_id else '',
            'driver': driver_name,
            'monthlyRent': float(det.monthly_rent if det else 0),
            'mobilCount': det.mobil_count if det else 0,
            'lastMobilDate': det.last_mobil_date.isoformat() if det and det.last_mobil_date else '',
            'agreementStart': det.agreement_start.isoformat() if det and det.agreement_start else '',
            'agreementEnd': det.agreement_end.isoformat() if det and det.agreement_end else ''
        })
    return out

def _link_driver_vehicle(vehicle, driver):
    """Keep both sides of a driver <-> vehicle assignment in step. A vehicle has one driver and a driver one vehicle:
    any earlier link of either one is released, so the Vehicles and Drivers screens always agree."""
    vdet, _ = VehicleDetail.objects.get_or_create(vehicle=vehicle)
    ddet, _ = PartyDetail.objects.get_or_create(party=driver)
    VehicleDetail.objects.filter(assigned_driver=driver).exclude(vehicle=vehicle).update(assigned_driver=None)
    PartyDetail.objects.filter(assigned_vehicle=vehicle).exclude(party=driver).update(assigned_vehicle=None)
    vdet.assigned_driver = driver
    vdet.save(update_fields=['assigned_driver'])
    ddet.assigned_vehicle = vehicle
    ddet.save(update_fields=['assigned_vehicle'])


def _org_party(org, pk, kind, label):
    """A party of this organization and kind, or a clear 422. Ids from a request are never trusted."""
    p = Party.objects.filter(pk=pk, organization=org, kind=kind).first()
    if not p:
        raise fin.FinanceError(f'{label}_not_found', f'The chosen {label} was not found', status=422)
    return p


def _check_agreement_dates(start, end):
    if start and end and end < start:
        raise fin.FinanceError('invalid_agreement_dates', 'The agreement end date cannot be before its start date', status=422)

@router.post('/orgs/{org_id}/tasin-vehicles')
def create_vehicle(request, org_id: int, payload: VehicleInCustom):
    org = _get_org(request, org_id)
    # A vehicle belongs to a real owner chosen by the user: never the "first owner" or an invented one.
    owner = Party.objects.filter(pk=payload.owner_id, organization=org, kind=Party.Kind.OWNER).first() if payload.owner_id else None
    if not owner:
        raise fin.FinanceError('owner_required', 'Choose the vehicle owner', status=422)
    driver = _org_party(org, payload.driver_id, Party.Kind.DRIVER, 'driver') if payload.driver_id else None

    reg = (payload.registration or payload.reg_no or '').strip()
    if not reg:
        raise fin.FinanceError('registration_required', 'Enter the registration number', status=422)
    if Vehicle.objects.filter(organization=org, registration__iexact=reg).exists():
        raise fin.FinanceError('duplicate_registration', f'A vehicle with registration {reg} already exists', status=409)
    _check_agreement_dates(payload.agreement_start, payload.agreement_end)
    with transaction.atomic():
        v = Vehicle.objects.create(
            organization=org,
            registration=reg,
            model_name=payload.model.strip(),
            owner=owner
        )
        VehicleDetail.objects.create(
            vehicle=v,
            brand=payload.brand.strip(),
            model=payload.model.strip(),
            year=payload.year,
            category=payload.category,
            color=payload.color,
            chassis_no=payload.chassis_no,
            engine_no=payload.engine_no,
            registration_date=payload.registration_date or date.today(),
            status=payload.status,
            monthly_rent=payload.monthly_rent,
            agreement_start=payload.agreement_start or date.today(),
            agreement_end=payload.agreement_end,
            assigned_driver=driver
        )
        if driver:
            _link_driver_vehicle(v, driver)
    return {'id': str(v.pk), 'vehicleId': f'VEH-{v.pk:03d}', 'registration': v.registration, 'success': True}

@router.put('/orgs/{org_id}/tasin-vehicles/{vehicle_id}')
def update_vehicle(request, org_id: int, vehicle_id: int, payload: VehicleInCustom):
    org = _get_org(request, org_id)
    v = Vehicle.objects.filter(pk=vehicle_id, organization=org).first()
    if not v: raise ApiError(404, 'Vehicle not found')
    new_reg = (payload.registration or payload.reg_no or '').strip()
    if new_reg and new_reg.lower() != v.registration.lower() and Vehicle.objects.filter(organization=org, registration__iexact=new_reg).exclude(pk=v.pk).exists():
        raise fin.FinanceError('duplicate_registration', f'A vehicle with registration {new_reg} already exists', status=409)
    if new_reg:
        v.registration = new_reg
    v.model_name = payload.model.strip() or v.model_name
    if payload.owner_id:
        v.owner = _org_party(org, payload.owner_id, Party.Kind.OWNER, 'owner')
    driver = _org_party(org, payload.driver_id, Party.Kind.DRIVER, 'driver') if payload.driver_id else None
    v.save()
    det, _ = VehicleDetail.objects.get_or_create(vehicle=v)
    sent = payload.model_fields_set   # only fields the client actually sent are changed; an edit form must not reset the rest to defaults
    if 'brand' in sent and payload.brand.strip(): det.brand = payload.brand.strip()
    if payload.model.strip(): det.model = payload.model.strip()
    if 'year' in sent and payload.year: det.year = payload.year
    if 'category' in sent: det.category = payload.category
    if 'color' in sent: det.color = payload.color
    if 'chassis_no' in sent: det.chassis_no = payload.chassis_no.strip()
    if 'engine_no' in sent: det.engine_no = payload.engine_no.strip()
    if 'registration_date' in sent and payload.registration_date: det.registration_date = payload.registration_date
    if 'status' in sent: det.status = payload.status
    if 'monthly_rent' in sent: det.monthly_rent = payload.monthly_rent
    if 'agreement_start' in sent or 'agreement_end' in sent:
        start = payload.agreement_start if 'agreement_start' in sent else det.agreement_start
        end = payload.agreement_end if 'agreement_end' in sent else det.agreement_end
        _check_agreement_dates(start, end)
        if 'agreement_start' in sent and payload.agreement_start: det.agreement_start = payload.agreement_start
        if 'agreement_end' in sent: det.agreement_end = payload.agreement_end
    det.save()
    if driver:
        _link_driver_vehicle(v, driver)
    return {'id': str(v.pk), 'success': True}

@router.delete('/orgs/{org_id}/tasin-vehicles/{vehicle_id}')
def delete_vehicle(request, org_id: int, vehicle_id: int):
    org = _get_org(request, org_id)
    v = Vehicle.objects.filter(pk=vehicle_id, organization=org).first()
    if not v: raise ApiError(404, 'Vehicle not found')
    det, _ = VehicleDetail.objects.get_or_create(vehicle=v)
    det.status = 'Inactive'
    det.save()
    return {'id': str(v.pk), 'status': 'Inactive', 'success': True}

@router.get('/orgs/{org_id}/tasin-vehicles/{vehicle_id}/papers')
def get_vehicle_papers(request, org_id: int, vehicle_id: int):
    org = _get_org(request, org_id)
    papers = VehiclePaper.objects.filter(vehicle_id=vehicle_id, organization=org)
    return [{
        'id': p.pk,
        'paperType': p.paper_type,
        'paperNumber': p.paper_number,
        'issueDate': p.issue_date.isoformat() if p.issue_date else '',
        'expiryDate': p.expiry_date.isoformat() if p.expiry_date else '',
        'status': p.status,
        'documentUrl': p.document_url
    } for p in papers]

@router.post('/orgs/{org_id}/tasin-vehicles/{vehicle_id}/papers')
def add_vehicle_paper(request, org_id: int, vehicle_id: int, payload: VehiclePaperIn):
    org = _get_org(request, org_id)
    v = Vehicle.objects.filter(pk=vehicle_id, organization=org).first()
    if not v: raise ApiError(404, 'Vehicle not found')
    p = VehiclePaper.objects.create(
        organization=org,
        vehicle=v,
        paper_type=payload.paper_type,
        paper_number=payload.paper_number,
        issue_date=payload.issue_date,
        expiry_date=payload.expiry_date,
        status=payload.status,
        document_url=payload.document_url
    )
    return {'id': p.pk, 'success': True}

# ─── MODULE 04: DRIVERS MANAGEMENT ───────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-drivers')
def list_drivers(request, org_id: int):
    org = _get_org(request, org_id)
    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail', 'detail__assigned_vehicle')
    _ph = profile_map(org, 'party')
    out = []
    for d in drivers:
        det = getattr(d, 'detail', None)
        v_reg = det.assigned_vehicle.registration if det and det.assigned_vehicle else ''
        salary = det.monthly_salary if det else D(0)
        paid = det.total_paid_driver if det else D(0)
        adv = fin.balance(d, fin.A.DRIVER_ADVANCE)
        fuel_gas = fin.balance(d, fin.A.DRIVER_FUEL_GAS)
        due = fin.driver_payable_for_dues(d)
        out.append({
            **_ph.get(d.pk, NO_PHOTO),
            'id': str(d.pk),
            'driverId': f'DRV-{d.pk:03d}',
            'name': d.name,
            'mobile': d.phone,
            'email': d.email,
            'altMobile': det.alt_mobile if det else '',
            'nid': det.nid if det else (d.nid_number or ''),
            'presentAddress': det.present_address if det else '',
            'dob': det.dob.isoformat() if det and det.dob else '',
            'joiningDate': det.joining_date.isoformat() if det and det.joining_date else '',
            'licenseNo': det.license_no if det else (d.driving_licence_number or ''),
            'licenseType': det.license_type if det else 'Professional',
            'licenseExpiry': det.license_expiry.isoformat() if det and det.license_expiry else '',
            'emergencyContact': det.emergency_contact if det else '',
            'status': det.status if det else 'Active',
            'assignedVehicleId': str(det.assigned_vehicle_id) if det and det.assigned_vehicle_id else '',
            'vehicleReg': v_reg,
            'monthlySalary': float(salary),
            'dailyAllowance': float(det.daily_allowance if det else 300),
            'advance': float(adv),
            'advanceDue': float(adv),
            'fuelGasDue': float(fuel_gas),
            'totalPaid': float(paid),
            'remainingDue': float(due)
        })
    return out

@router.post('/orgs/{org_id}/tasin-drivers')
def create_driver(request, org_id: int, payload: DriverIn):
    _check_email(payload.email)
    org = _get_org(request, org_id)
    veh = Vehicle.objects.filter(pk=payload.assigned_vehicle_id, organization=org).first() if payload.assigned_vehicle_id else None
    if payload.assigned_vehicle_id and not veh:
        raise fin.FinanceError('vehicle_not_found', 'The chosen vehicle was not found', status=422)
    with transaction.atomic():
        d = Party.objects.create(
            organization=org,
            kind=Party.Kind.DRIVER,
            name=payload.name.strip(),
            phone=payload.phone.strip(),
            email=payload.email.strip(),
            nid_number=payload.nid.strip(),
            driving_licence_number=payload.license_no.strip()
        )
        PartyDetail.objects.create(
            party=d,
            alt_mobile=payload.alt_mobile.strip(),
            nid=payload.nid.strip(),
            present_address=payload.present_address.strip(),
            dob=payload.dob,
            joining_date=payload.joining_date or date.today(),
            license_no=payload.license_no.strip(),
            license_type=payload.license_type,
            license_expiry=payload.license_expiry,
            emergency_contact=payload.emergency_contact.strip(),
            monthly_salary=payload.monthly_salary,
            daily_allowance=payload.daily_allowance,
            advance=payload.advance,
            status=payload.status,
            assigned_vehicle=veh
        )
        if veh:
            _link_driver_vehicle(veh, d)
        actor = _resolve_actor(request, org)
        od = payload.opening_balance_date
        if payload.advance and payload.advance > 0:
            fin.set_opening_balance(org, d, actor, 'advance', payload.advance, od, description='Opening advance')
        if payload.previous_salary_due and payload.previous_salary_due > 0:
            fin.set_opening_balance(org, d, actor, 'salary_due', payload.previous_salary_due, od, description='Previous salary due')
        if payload.previous_fuel_gas_due and payload.previous_fuel_gas_due > 0:
            fin.set_opening_balance(org, d, actor, 'fuel_gas', payload.previous_fuel_gas_due, od, description='Previous fuel/gas due')
        entry_ids = openings(org,request.user,'driver',d,payload.openings)
    return {'id': str(d.pk), 'driverId': f'DRV-{d.pk:03d}', 'name': d.name, 'success': True, 'entryIds':entry_ids}

@router.put('/orgs/{org_id}/tasin-drivers/{driver_id}')
def update_driver(request, org_id: int, driver_id: int, payload: DriverIn):
    org = _get_org(request, org_id)
    d = Party.objects.filter(pk=driver_id, organization=org, kind=Party.Kind.DRIVER).first()
    if not d: raise ApiError(404, 'Driver not found')
    if payload.monthly_salary < 0 or payload.daily_allowance < 0:
        raise fin.FinanceError('invalid_amount', 'Salary and allowance cannot be negative')
    sent = payload.model_fields_set   # only fields the client sent are changed; unsent fields keep their saved values
    d.name = payload.name.strip()
    d.phone = payload.phone.strip()
    if 'email' in sent:
        _check_email(payload.email)
        d.email = payload.email.strip()
    if 'nid' in sent: d.nid_number = payload.nid.strip()
    if 'license_no' in sent: d.driving_licence_number = payload.license_no.strip()
    d.save()
    det, _ = PartyDetail.objects.get_or_create(party=d)
    if 'alt_mobile' in sent: det.alt_mobile = payload.alt_mobile.strip()
    if 'present_address' in sent: det.present_address = payload.present_address.strip()
    if 'license_type' in sent: det.license_type = payload.license_type
    if 'license_expiry' in sent: det.license_expiry = payload.license_expiry
    if 'emergency_contact' in sent: det.emergency_contact = payload.emergency_contact.strip()
    if 'monthly_salary' in sent: det.monthly_salary = payload.monthly_salary
    if 'daily_allowance' in sent: det.daily_allowance = payload.daily_allowance
    if 'status' in sent: det.status = payload.status
    veh = None
    if payload.assigned_vehicle_id:
        veh = Vehicle.objects.filter(pk=payload.assigned_vehicle_id, organization=org).first()
        if not veh:
            raise fin.FinanceError('vehicle_not_found', 'The chosen vehicle was not found', status=422)
    det.save()
    if veh:
        _link_driver_vehicle(veh, d)
    return {'id': str(d.pk), 'success': True}

@router.post('/orgs/{org_id}/tasin-drivers/{driver_id}/payments')
def pay_driver(request, org_id: int, driver_id: int, payload: PaymentActionIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    """Ad-hoc salary payout. Posts through the party ledger (capped at the salary due); use the salary-payments
    workflow for month settlement with advance / fuel-gas adjustment."""
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    amount = fin.money(payload.amount)
    on_date = payload.date or date.today()
    d, remaining = fin.salary_payout(org, driver_id, actor, amount, on_date, payload.payment_method, payload.reference, payload.note,
                                     unique_key=f'driverpay:{idem[:80]}' if idem else None)
    return {'success': True, 'driver': d.name, 'amountPaid': float(amount), 'remainingDue': float(remaining)}

@router.delete('/orgs/{org_id}/tasin-drivers/{driver_id}')
def delete_driver(request, org_id: int, driver_id: int):
    org = _get_org(request, org_id)
    d = Party.objects.filter(pk=driver_id, organization=org, kind=Party.Kind.DRIVER).first()
    if not d: raise ApiError(404, 'Driver not found')
    det, _ = PartyDetail.objects.get_or_create(party=d)
    det.status = 'Inactive'
    det.save()
    return {'id': str(d.pk), 'status': 'Inactive', 'success': True}

# ─── MODULE 05: CLIENTS & COMPANIES MANAGEMENT ───────────────────────────────

@router.get('/orgs/{org_id}/tasin-clients')
def list_clients(request, org_id: int):
    org = _get_org(request, org_id)
    clients = Party.objects.filter(organization=org, kind=Party.Kind.CUSTOMER).select_related('detail')
    _ph = profile_map(org, 'party')
    out = []
    for c in clients:
        det = getattr(c, 'detail', None)
        rec = det.total_receivable_client if det else D(0)
        col = det.total_collected_client if det else D(0)
        out.append({
            **_ph.get(c.pk, NO_PHOTO),
            'id': str(c.pk),
            'clientId': f'CLT-{c.pk:03d}',
            'name': c.name,
            'contactPerson': det.contact_person if det else '',
            'mobile': c.phone,
            'email': c.email,
            'address': det.present_address if det else '',
            'billingAddress': det.billing_address if det else '',
            'tradeLicense': det.trade_license if det else '',
            'clientType': det.client_type if det else 'Company',
            'joiningDate': det.joining_date.isoformat() if det and det.joining_date else '',
            'status': det.status if det else 'Active',
            'totalReceivable': float(rec),
            'totalCollected': float(col),
            'due': float(max(D(0), rec - col))
        })
    return out

@router.get('/orgs/{org_id}/tasin-clients/{client_id}/profile')
def get_client_profile(request, org_id: int, client_id: int):
    org = _get_org(request, org_id)
    c = Party.objects.filter(pk=client_id, organization=org, kind=Party.Kind.CUSTOMER).first()
    if not c: raise ApiError(404, 'Client not found')
    det = getattr(c, 'detail', None)

    # Associated duties
    duties = Duty.objects.filter(organization=org, client=c).order_by('-date')
    duties_data = [{
        'id': str(d.pk),
        'dutyId': d.duty_id,
        'date': d.date.isoformat(),
        'vehicleReg': d.vehicle_reg,
        'driverName': d.driver_name,
        'pickup': d.pickup_location,
        'destination': d.destination,
        'dutyType': d.duty_type,
        'totalAmount': float(d.total_amount),
        'status': d.status,
        'isInvoiced': d.is_invoiced,
        'invoiceNumber': d.invoice.invoice_number if d.invoice else ''
    } for d in duties]

    # Associated invoices
    invoices = TasinInvoice.objects.filter(organization=org, client=c).order_by('-issue_date')
    invoices_data = [{
        'id': str(inv.pk),
        'invoiceNumber': inv.invoice_number,
        'issueDate': inv.issue_date.isoformat(),
        'dueDate': inv.due_date.isoformat(),
        'subtotal': float(inv.subtotal),
        'discount': float(inv.discount),
        'tax': float(inv.tax),
        'totalAmount': float(inv.total_amount),
        'paidAmount': float(inv.paid_amount),
        'remainingDue': float(inv.remaining_due),
        'status': inv.status
    } for inv in invoices]

    # Payment history
    payments = AccountTransaction.objects.filter(
        organization=org,
        related_person=c.name,
        transaction_type='Income'
    ).order_by('-date')
    payments_data = [{
        'id': str(p.pk),
        'transactionId': p.transaction_id,
        'date': p.date.isoformat(),
        'amount': float(p.amount),
        'method': p.payment_method,
        'reference': p.reference,
        'description': p.description
    } for p in payments]

    rec = det.total_receivable_client if det else D(0)
    col = det.total_collected_client if det else D(0)

    return {
        'id': str(c.pk),
        'clientId': f'CLT-{c.pk:03d}',
        'name': c.name,
        'contactPerson': det.contact_person if det else '',
        'mobile': c.phone,
        'email': c.email,
        'address': det.present_address if det else '',
        'billingAddress': det.billing_address if det else '',
        'tradeLicense': det.trade_license if det else '',
        'clientType': det.client_type if det else 'Company',
        'joiningDate': det.joining_date.isoformat() if det and det.joining_date else '',
        'status': det.status if det else 'Active',
        'totalReceivable': float(rec),
        'totalCollected': float(col),
        'due': float(max(D(0), rec - col)),
        'duties': duties_data,
        'invoices': invoices_data,
        'payments': payments_data
    }

@router.post('/orgs/{org_id}/tasin-clients')
def create_client(request, org_id: int, payload: ClientIn):
    org = _get_org(request, org_id)
    with transaction.atomic():
        c = Party.objects.create(
            organization=org,
            kind=Party.Kind.CUSTOMER,
            name=payload.name.strip(),
            phone=payload.phone.strip(),
            email=payload.email.strip()
        )
        PartyDetail.objects.create(
            party=c,
            contact_person=payload.contact_person.strip(),
            present_address=payload.address.strip(),
            billing_address=payload.billing_address.strip() or payload.address.strip(),
            trade_license=payload.trade_license.strip(),
            client_type=payload.client_type,
            joining_date=payload.joining_date or date.today(),
            status=payload.status
        )
        if payload.opening_balance and payload.opening_balance > 0:
            fin.set_opening_balance(org, c, _resolve_actor(request, org), payload.opening_balance_type, payload.opening_balance,
                                    payload.opening_balance_date, payload.opening_balance_direction,
                                    payload.opening_balance_description, payload.opening_balance_reference)
        entry_ids = openings(org,request.user,'client',c,payload.openings)
    return {'id': str(c.pk), 'clientId': f'CLT-{c.pk:03d}', 'name': c.name, 'success': True, 'entryIds':entry_ids}

@router.post('/orgs/{org_id}/tasin-clients/{client_id}/collections')
def collect_client_payment(request, org_id: int, client_id: int, payload: PaymentActionIn,
                           idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    c = Party.objects.filter(pk=client_id, organization=org, kind=Party.Kind.CUSTOMER).first()
    if not c: raise ApiError(404, 'Client not found')
    entry, remaining, _ = fin.party_payment(org, client_id, 'customer', _resolve_actor(request, org), payload.amount, payload.date or date.today(),
                                            payload.payment_method, payload.reference, payload.note, key=(idem or '')[:80] or None)
    return {'success': True, 'client': c.name, 'amountCollected': float(payload.amount), 'remainingDue': float(remaining)}

@router.put('/orgs/{org_id}/tasin-clients/{client_id}')
def update_client(request, org_id: int, client_id: int, payload: ClientIn):
    org = _get_org(request, org_id)
    c = Party.objects.filter(pk=client_id, organization=org, kind=Party.Kind.CUSTOMER).first()
    if not c: raise ApiError(404, 'Client not found')
    c.name = payload.name.strip()
    c.phone = payload.phone.strip()
    c.email = payload.email.strip()
    c.save()
    det, _ = PartyDetail.objects.get_or_create(party=c)
    det.contact_person = payload.contact_person.strip()
    det.present_address = payload.address.strip()
    det.billing_address = payload.billing_address.strip() or det.billing_address or payload.address.strip()
    det.trade_license = payload.trade_license.strip()
    det.client_type = payload.client_type
    det.status = payload.status
    det.save()
    return {'id': str(c.pk), 'clientId': f'CLT-{c.pk:03d}', 'name': c.name, 'success': True}

@router.delete('/orgs/{org_id}/tasin-clients/{client_id}')
def delete_client(request, org_id: int, client_id: int):
    org = _get_org(request, org_id)
    c = Party.objects.filter(pk=client_id, organization=org, kind=Party.Kind.CUSTOMER).first()
    if not c: raise ApiError(404, 'Client not found')
    try:
        with transaction.atomic():
            c.delete()
    except ProtectedError:
        raise fin.FinanceError('client_in_use', 'This client has invoices, collections or ledger history and cannot be deleted. Set the client to Inactive instead.', status=409)
    return {'success': True, 'id': str(client_id)}

# ─── INVOICE ENGINE ENDPOINTS (Module 05 & 06) ────────────────────────────────

@router.get('/orgs/{org_id}/tasin-invoices')
def list_invoices(request, org_id: int, client_id: Optional[int] = None, status: Optional[str] = None):
    org = _get_org(request, org_id)
    qs = TasinInvoice.objects.filter(organization=org).select_related('client').prefetch_related('items', 'payments')
    if client_id:
        qs = qs.filter(client_id=client_id)
    if status and status != 'All':
        qs = qs.filter(status=status)

    return [{
        'id': str(inv.pk),
        'invoiceNumber': inv.invoice_number,
        'clientId': str(inv.client_id),
        'clientName': inv.client_name,
        'issueDate': inv.issue_date.isoformat(),
        'dueDate': inv.due_date.isoformat(),
        'subtotal': float(inv.subtotal),
        'discount': float(inv.discount),
        'tax': float(inv.tax),
        'totalAmount': float(inv.total_amount),
        'paidAmount': float(inv.paid_amount),
        'remainingDue': float(inv.remaining_due),
        'status': inv.status,
        'notes': inv.notes,
        'itemsCount': inv.items.count(),
        'items': [{
            'id': str(it.pk),
            'description': it.description,
            'quantity': float(it.quantity),
            'unitPrice': float(it.unit_price),
            'totalPrice': float(it.total_price),
            'dutyId': str(it.duty_id) if it.duty_id else ''
        } for it in inv.items.all()]
    } for inv in qs]

@router.post('/orgs/{org_id}/tasin-invoices')
def create_invoice(request, org_id: int, payload: InvoiceCreateIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    client = Party.objects.filter(pk=payload.client_id, organization=org, kind=Party.Kind.CUSTOMER).first()
    if not client: raise ApiError(404, 'Client not found')
    inv, replayed = tasin_inv.create(org, client, _resolve_actor(request, org), payload, generate_invoice_number, key=(idem or '')[:80])
    return {'id': str(inv.pk), 'invoiceNumber': inv.invoice_number, 'totalAmount': float(inv.total_amount), 'status': inv.status,
            'replayed': replayed, 'success': True}


class ReasonOnlyIn(Schema):
    reason: str


def _invoice_state(inv, **extra):
    return {'success': True, 'invoiceNumber': inv.invoice_number, 'paidAmount': float(inv.paid_amount),
            'remainingDue': 0.0 if inv.status == 'Cancelled' else float(inv.remaining_due), 'status': inv.status, **extra}


@router.post('/orgs/{org_id}/tasin-invoices/{invoice_id}/void')
def void_tasin_invoice(request, org_id: int, invoice_id: int, payload: ReasonOnlyIn):
    org = _get_org(request, org_id)
    return _invoice_state(tasin_inv.void(org, invoice_id, _resolve_actor(request, org), payload.reason))


@router.post('/orgs/{org_id}/tasin-invoices/{invoice_id}/payments/{payment_id}/reverse')
def reverse_invoice_payment(request, org_id: int, invoice_id: int, payment_id: int, payload: ReasonOnlyIn):
    org = _get_org(request, org_id)
    return _invoice_state(tasin_inv.reverse_payment(org, invoice_id, payment_id, _resolve_actor(request, org), payload.reason))


@router.get('/orgs/{org_id}/tasin-invoices/{invoice_id}')
def get_invoice(request, org_id: int, invoice_id: int):
    org = _get_org(request, org_id)
    inv = TasinInvoice.objects.filter(pk=invoice_id, organization=org).select_related('client').prefetch_related('items', 'payments').first()
    if not inv: raise ApiError(404, 'Invoice not found')

    return {
        'id': str(inv.pk),
        'invoiceNumber': inv.invoice_number,
        'clientId': str(inv.client_id),
        'clientName': inv.client_name,
        'issueDate': inv.issue_date.isoformat(),
        'dueDate': inv.due_date.isoformat(),
        'subtotal': float(inv.subtotal),
        'discount': float(inv.discount),
        'tax': float(inv.tax),
        'totalAmount': float(inv.total_amount),
        'paidAmount': float(inv.paid_amount),
        'remainingDue': float(inv.remaining_due),
        'status': inv.status,
        'notes': inv.notes,
        'items': [{
            'id': str(it.pk),
            'description': it.description,
            'quantity': float(it.quantity),
            'unitPrice': float(it.unit_price),
            'totalPrice': float(it.total_price),
            'dutyId': str(it.duty_id) if it.duty_id else ''
        } for it in inv.items.all()],
        'payments': [{
            'id': str(p.pk),
            'paymentId': p.payment_id,
            'date': p.date.isoformat(),
            'amount': float(p.amount),
            'method': p.payment_method,
            'reference': p.reference,
            'notes': p.notes
        } for p in inv.payments.all()]
    }

@router.post('/orgs/{org_id}/tasin-invoices/{invoice_id}/payments')
def record_invoice_payment(request, org_id: int, invoice_id: int, payload: InvoicePaymentIn,
                           idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    inv, replayed = tasin_inv.pay(org, invoice_id, _resolve_actor(request, org), payload.amount, payload.date, payload.payment_method,
                                  payload.account_id, payload.reference or '', payload.notes or '', key=(idem or '')[:80])
    return _invoice_state(inv, amountPaid=float(payload.amount), replayed=replayed)

# ─── MODULE 06: DAILY OPERATIONS / DUTY MANAGEMENT ───────────────────────────

@router.get('/orgs/{org_id}/tasin-duties')
def list_duties(request, org_id: int, date_val: str | None = None, status: str | None = None):
    org = _get_org(request, org_id)
    qs = Duty.objects.filter(organization=org)
    if date_val:
        qs = qs.filter(date__lte=date_val).filter(Q(date=date_val) | Q(ended_at__date__gte=date_val))
    if status and status != 'All':
        qs = qs.filter(status=status)
    out = []
    for d in qs:
        out.append({
            'id': str(d.pk),
            'customerType': d.customer_type or ('Company' if d.client_id else 'Walk-in'),
            'customerAddress': d.customer_address,
            'ownerId': str(d.owner_id or ''),
            'ownerName': d.owner_name,
            'ownerPhone': d.owner_phone,
            'driverPhone': d.driver_phone,
            'startedAt': trips.stamp(d.started_at),
            'endedAt': trips.stamp(d.ended_at),
            'invoiceNumber': f'WI-{d.pk}' if d.walkin_invoice_at else '',
            'invoicedAt': trips.stamp(d.walkin_invoice_at),
            'dutyId': d.duty_id,
            'date': d.date.isoformat(),
            'clientId': str(d.client_id) if d.client_id else '',
            'clientName': d.client_name,
            'vehicleId': str(d.vehicle_id) if d.vehicle_id else '',
            'vehicleReg': d.vehicle_reg,
            'driverId': str(d.driver_id) if d.driver_id else '',
            'driverName': d.driver_name,
            'pickupLocation': d.pickup_location,
            'destination': d.destination,
            'startTime': d.start_time,
            'endTime': d.end_time,
            'dutyType': d.duty_type,
            'customerContact': d.customer_contact,
            'description': d.description,
            'agreedRent': float(d.agreed_rent),
            'fuelCost': float(d.fuel_cost),
            'overtimeCharge': float(d.overtime_charge),
            'driverAllowance': float(d.driver_allowance),
            'additionalCharge': float(d.additional_charge),
            'discount': float(d.discount),
            'totalAmount': float(d.total_amount),
            'status': d.status
        })
    return out

@router.post('/orgs/{org_id}/tasin-duties')
@transaction.atomic
def create_duty(request, org_id: int, payload: DutyIn):
    org = Organization.objects.select_for_update().get(pk=org_id)
    number = Duty.objects.filter(organization=org).count() + 1
    while Duty.objects.filter(organization=org, duty_id=f'DTY-{number:03d}').exists():
        number += 1
    d = Duty(organization=org, duty_id=f'DTY-{number:03d}', status=payload.status)
    trips.assign(d, payload)
    if d.status == 'Running':
        _sync_duty_status(d.vehicle)
    return {'id': str(d.pk), 'dutyId': d.duty_id, 'totalAmount': float(d.total_amount), 'success': True}


@router.put('/orgs/{org_id}/tasin-duties/{duty_id}')
@transaction.atomic
def update_duty(request, org_id: int, duty_id: int, payload: DutyIn):
    org = Organization.objects.select_for_update().get(pk=org_id)
    d = Duty.objects.select_for_update().filter(pk=duty_id, organization=org).first()
    if not d:
        trips.fail('Duty not found.', 404)
    if d.is_invoiced:
        raise fin.FinanceError('duty_invoiced', 'An invoiced duty cannot be edited.', status=409)
    previous = d.vehicle
    trips.assign(d, payload)
    if d.status == 'Running':
        _sync_duty_status(previous)
        _sync_duty_status(d.vehicle)
    return {'id': str(d.pk), 'dutyId': d.duty_id, 'totalAmount': float(d.total_amount), 'success': True}


@router.post('/orgs/{org_id}/tasin-duties/{duty_id}/walkin-invoice')
@transaction.atomic
def issue_walkin_invoice(request, org_id: int, duty_id: int):
    """A numbered one-off document without posting a receivable to a fictitious account."""
    from ..rbac import has_module_action
    org = _get_org(request, org_id)
    if not has_module_action(request.user, org, 'duties', 'create'):
        trips.fail('Duty permission required.', 403)
    d = Duty.objects.select_for_update().filter(organization=org, pk=duty_id).first()
    if not d or d.client_id or d.customer_type != 'Walk-in' or d.status != 'Completed' or d.is_invoiced:
        trips.fail('Select an uninvoiced completed walk-in duty.', 409)
    d.is_invoiced = True
    d.walkin_invoice_at = timezone.now()
    d.walkin_invoice_by = request.user
    d.save()
    fin_events.posting(org, f'walkin:{d.pk}', 'walkin_invoice', 'clients', f'Invoice WI-{d.pk} issued',
                       d.total_amount, request.user, name=d.client_name, contact=(d.customer_contact, ''), role='client')
    return {'invoice': f'WI-{d.pk}', 'amount': str(d.total_amount)}



def _sync_duty_status(vehicle):
    """'On Duty' follows the vehicle's Running duties; a vehicle in the garage or inactive is not touched."""
    if not vehicle:
        return
    det, _ = VehicleDetail.objects.get_or_create(vehicle=vehicle)
    running = Duty.objects.filter(vehicle=vehicle, status='Running').exists()
    if running and det.status == 'Available':
        det.status = 'On Duty'
        det.save(update_fields=['status'])
    elif not running and det.status == 'On Duty':
        det.status = 'Available'
        det.save(update_fields=['status'])


@router.post('/orgs/{org_id}/tasin-duties/{duty_id}/status')
def set_duty_status(request, org_id: int, duty_id: int, payload: DutyStatusIn):
    org = _get_org(request, org_id)
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=org.pk)
        d = Duty.objects.select_for_update().filter(pk=duty_id, organization=org).first()
        if not d: raise ApiError(404, 'Duty not found')
        if d.is_invoiced and payload.status == 'Cancelled':
            raise fin.FinanceError('duty_invoiced', 'This duty is on an invoice. Cancel the invoice first, then cancel the duty.', status=409)
        d.status = payload.status
        if d.walkin_invoice_at and payload.status != 'Completed':
            trips.fail('An invoiced trip must remain completed.', 409)
        trips.check_conflicts(d)
        d.save()
    _sync_duty_status(d.vehicle)
    return {'id': str(d.pk), 'status': d.status, 'success': True}

# ─── MODULE 07: DAILY EXPENSES MANAGEMENT ─────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-expenses')
def list_daily_expenses(request, org_id: int, date_val: str | None = None, category: str | None = None):
    org = _get_org(request, org_id)
    qs = AccountTransaction.objects.filter(organization=org, transaction_type='Expense')
    if date_val:
        qs = qs.filter(date=date_val)
    if category and category != 'All':
        qs = qs.filter(category=category)
    qs = qs.exclude(category__startswith='Reversal').select_related('from_account')
    undone = set(AccountTransaction.objects.filter(organization=org, idempotency_key__startswith='expense-rev:').values_list('idempotency_key', flat=True))
    return [{
        'id': str(t.pk),
        'reversed': f'expense-rev:{t.pk}' in undone,
        'reversible': t.transaction_id.startswith('EXP-'),
        'expenseId': t.transaction_id,
        'date': t.date.isoformat(),
        'category': t.category,
        'title': t.description or t.category,
        'amount': float(t.amount),
        'paymentMethod': t.payment_method,
        'account': t.from_account.name if t.from_account_id else '',
        'paidTo': t.related_person,
        'reference': t.reference,
        'vehicleReg': t.vehicle_reg
    } for t in qs]

@router.post('/orgs/{org_id}/tasin-expenses')
def record_daily_expense(request, org_id: int, payload: ExpenseInCustom, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    key = f'expense:{idem[:80]}' if idem else None
    prior = AccountTransaction.objects.filter(organization=org, idempotency_key=key).first() if key else None
    if prior:
        return {'id': str(prior.pk), 'expenseId': prior.transaction_id, 'amount': float(prior.amount), 'success': True, 'replayed': True}
    fin.money(payload.amount, field='Expense amount')
    if not payload.category.strip():
        raise fin.FinanceError('category_required', 'Expense category is required')
    if payload.vehicle_reg and not Vehicle.objects.filter(organization=org, registration=payload.vehicle_reg.strip()).exists():
        raise fin.FinanceError('vehicle_not_found', 'Related vehicle was not found')
    if payload.reference and payload.reference.strip():
        dup = AccountTransaction.objects.filter(organization=org, reference=payload.reference.strip()).first()
        if dup:
            raise ApiError(409, f"Transaction with reference '{payload.reference}' already exists ({dup.transaction_id})")
    with transaction.atomic():
      # the expense is paid from a real account: the one named in the form, else the first account of the payment method's kind
      acct = (FinancialAccount.objects.select_for_update().filter(organization=org, name=payload.account_name, is_active=True).first()
              or fin.resolve_account(org, payload.payment_method))
      t = AccountTransaction.objects.create(
        organization=org,
        transaction_id=fin.new_txn_id('EXP'),
        idempotency_key=key,
        date=payload.date,
        transaction_type='Expense',
        category=payload.category,
        related_person=payload.paid_to,
        vehicle_reg=payload.vehicle_reg,
        amount=payload.amount,
        payment_method=payload.payment_method,
        reference=payload.reference,
        description=f'{payload.title}: {payload.note}',
        from_account=acct
    )
      if acct is not None:
          fin.move_balance(acct, -payload.amount)
      fin_events.daily_expense(org, t, payload.title, _resolve_actor(request, org), contact=(payload.recipient_phone, payload.recipient_email))
    return {'id': str(t.pk), 'expenseId': t.transaction_id, 'amount': float(t.amount), 'success': True}

@router.post('/orgs/{org_id}/tasin-expenses/{expense_id}/reverse')
def reverse_daily_expense(request, org_id: int, expense_id: int, payload: ReasonOnlyIn):
    """Undo a wrongly recorded expense: the money returns to the account it came from and both entries stay in the books."""
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    reason = payload.reason.strip()
    if not reason:
        raise fin.FinanceError('reason_required', 'A reason is required')
    with transaction.atomic():
        t = AccountTransaction.objects.select_for_update().filter(pk=expense_id, organization=org, transaction_type='Expense').first()
        if not t or not t.transaction_id.startswith('EXP-'):
            raise ApiError(404, 'Expense not found. Salary, owner and garage payments are reversed from their own screens.')
        key = f'expense-rev:{t.pk}'
        if AccountTransaction.objects.filter(organization=org, idempotency_key=key).exists():
            raise fin.FinanceError('already_reversed', 'Already reversed', status=409)
        rev = fin._post_account_txn(org, actor, date.today(), 'Income', f'Reversal: {t.category}', t.related_person, t.amount, t.payment_method, t.reference,
                              f'Reversal of {t.transaction_id}: {reason}', t.vehicle_reg, 'expense_reversal', key, account=t.from_account)
        fin_events.expense_reversed(org, t, rev, actor)
        audit(org, actor, 'expense.reverse', 'transaction', t.pk, reason=reason)
    return {'id': str(t.pk), 'success': True}

class ExpenseAdjustIn(ExpenseInCustom):
    reason: str


@router.post('/orgs/{org_id}/tasin-expenses/{expense_id}/adjust')
def adjust_daily_expense(request, org_id: int, expense_id: int, payload: ExpenseAdjustIn):
    """Correct a posted daily expense without rewriting history: the original is reversed (money returns to its account) and the corrected
    expense is posted as a new entry, both inside one transaction. The original is therefore never counted twice."""
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    reason = payload.reason.strip()
    if not reason:
        raise fin.FinanceError('reason_required', 'A reason is required')
    fin.money(payload.amount, field='Expense amount')
    if not payload.category.strip():
        raise fin.FinanceError('category_required', 'Expense category is required')
    if payload.vehicle_reg and not Vehicle.objects.filter(organization=org, registration=payload.vehicle_reg.strip()).exists():
        raise fin.FinanceError('vehicle_not_found', 'Related vehicle was not found')
    with transaction.atomic():
        t = AccountTransaction.objects.select_for_update().filter(pk=expense_id, organization=org, transaction_type='Expense').first()
        if not t or not t.transaction_id.startswith('EXP-'):
            raise ApiError(404, 'Expense not found. Salary, owner and garage payments are corrected from their own screens.')
        rev_key = f'expense-rev:{t.pk}'
        if AccountTransaction.objects.filter(organization=org, idempotency_key=rev_key).exists():
            raise fin.FinanceError('already_reversed', 'This expense was already reversed or corrected', status=409)
        if payload.reference and payload.reference.strip() and payload.reference.strip() != t.reference:
            dup = AccountTransaction.objects.filter(organization=org, reference=payload.reference.strip()).first()
            if dup:
                raise ApiError(409, f"Transaction with reference '{payload.reference}' already exists ({dup.transaction_id})")
        rev = fin._post_account_txn(org, actor, date.today(), 'Income', f'Reversal: {t.category}', t.related_person, t.amount, t.payment_method, t.reference,
                              f'Reversal of {t.transaction_id}: corrected - {reason}', t.vehicle_reg, 'expense_reversal', rev_key, account=t.from_account)
        fin_events.expense_reversed(org, t, rev, actor)
        acct = (FinancialAccount.objects.select_for_update().filter(organization=org, name=payload.account_name, is_active=True).first()
                or t.from_account or fin.resolve_account(org, payload.payment_method))
        new = AccountTransaction.objects.create(
            organization=org, transaction_id=fin.new_txn_id('EXP'), idempotency_key=f'expense-adj:{t.pk}', date=payload.date, transaction_type='Expense',
            category=payload.category, related_person=payload.paid_to, vehicle_reg=payload.vehicle_reg, amount=payload.amount, payment_method=payload.payment_method,
            reference=payload.reference, description=f'{payload.title}: {payload.note}', from_account=acct, created_by=actor if getattr(actor, 'pk', None) else None)
        if acct is not None:
            fin.move_balance(acct, -payload.amount)
        fin_events.daily_expense(org, new, payload.title, actor, contact=(payload.recipient_phone, payload.recipient_email))
        audit(org, actor, 'expense.adjust', 'transaction', t.pk, before={'amount': t.amount, 'category': t.category, 'date': str(t.date)},
              after={'amount': payload.amount, 'category': payload.category, 'date': str(payload.date), 'replacement': new.transaction_id}, reason=reason)
    return {'id': str(new.pk), 'expenseId': new.transaction_id, 'replaces': t.transaction_id, 'amount': float(new.amount), 'success': True}

# ─── MODULE 08: MAINTENANCE & GARAGE MANAGEMENT ───────────────────────────────

@router.get('/orgs/{org_id}/tasin-garages')
def list_garages(request, org_id: int):
    org = _get_org(request, org_id)
    garages = garage_svc.partners(org)
    return [{
        'id': str(g.pk),
        'garageId': g.garage_id,
        'name': g.name,
        'contactPerson': g.contact_person,
        'mobile': g.mobile,
        'mechanic': g.mechanic,
        'receivable': float(g.owes or 0),
        'email': g.email,
        'address': g.address,
        'garageType': g.garage_type,
        'status': g.status,
        'totalBill': float(g.billed_amount),
        'totalPaid': float(g.paid_amount),
        'due': float(g.balance_due)
    } for g in garages]

@router.post('/orgs/{org_id}/tasin-garages')
@transaction.atomic
def create_garage(request, org_id: int, payload: GarageIn):
    org = _get_org(request, org_id)
    _check_email(payload.email)
    Organization.objects.select_for_update().get(pk=org.pk)
    if not payload.name.strip() or not payload.mobile.strip() or len(payload.name.strip()) > 180 or len(payload.mobile.strip()) > 40:
        raise ApiError(422, 'Enter a garage name and mobile number.')
    if Garage.objects.filter(organization=org,name__iexact=payload.name.strip()).exists():
        raise ApiError(409, 'Garage already exists. Select the registered garage.')
    count = Garage.objects.filter(organization=org).count() + 1
    g = Garage.objects.create(
        organization=org,
        garage_id=f'GRG-{count:03d}',
        name=payload.name.strip(),
        mechanic=payload.mechanic.strip(),
        contact_person=payload.contact_person.strip(),
        mobile=payload.mobile.strip(),
        email=payload.email.strip(),
        address=payload.address.strip(),
        garage_type=payload.garage_type,
        status=payload.status
    )
    entry_ids = openings(org,request.user,'garage',g,payload.openings)
    return {'id': str(g.pk), 'garageId': g.garage_id, 'name': g.name, 'entryIds':entry_ids, 'success': True}

@router.post('/orgs/{org_id}/tasin-garages/{garage_id}/payments')
def record_garage_payment(request, org_id: int, garage_id: int, payload: PaymentActionIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    entry, outstanding, _ = garage_svc.pay_garage(org, garage_id, _resolve_actor(request, org), payload.amount, payload.date or date.today(),
                                                   payload.payment_method, payload.reference, payload.note, key=(idem or '')[:80] or None)
    g = Garage.objects.get(pk=garage_id)
    return {'success': True, 'garage': g.name, 'entryId': entry.pk, 'amountPaid': float(payload.amount), 'remainingDue': float(outstanding)}

class GarageContactIn(Schema):
    mechanic: str | None = Field(None,max_length=120)
    address: str | None = None
    contact_person: str | None = Field(None,max_length=180)
    mobile: str
    email: str = ''


def _check_email(value):
    if value.strip() and not finnotify.valid_email(value.strip()):
        raise HttpError(422, 'Enter a valid email address or leave it empty.')


@router.put('/orgs/{org_id}/tasin-garages/{garage_id}/contact')
def update_garage_contact(request, org_id: int, garage_id: int, payload: GarageContactIn):
    org = _get_org(request, org_id)
    g = Garage.objects.filter(pk=garage_id, organization=org).first()
    if not g: raise ApiError(404, 'Garage not found')
    _check_email(payload.email)
    g.mobile, g.email = payload.mobile.strip(), payload.email.strip()
    fields = ['mobile','email']
    for field in ('mechanic','address','contact_person'):
        if getattr(payload,field) is not None:
            setattr(g,field,getattr(payload,field).strip())
            fields.append(field)
    g.save(update_fields=fields)
    return {'id': str(g.pk), 'mobile': g.mobile, 'email': g.email, 'success': True}


@router.delete('/orgs/{org_id}/tasin-garages/{garage_id}')
def delete_garage(request, org_id: int, garage_id: int):
    org = _get_org(request, org_id)
    g = Garage.objects.filter(pk=garage_id, organization=org).first()
    if not g: raise ApiError(404, 'Garage not found')
    g.status = 'Inactive'
    g.save()
    return {'id': str(g.pk), 'status': 'Inactive', 'success': True}

def _check_costs(payload):
    if payload.items:
        if any(not item.name.strip() for item in payload.items):
            raise ApiError(422, 'Enter a name for every repair item.')
        payload.parts_cost = sum((i.quantity*i.rate for i in payload.items if i.kind=='Part'),D(0))
        payload.labour_cost = sum((i.quantity*i.rate for i in payload.items if i.kind=='Labour'),D(0))
    if payload.parts_cost + payload.labour_cost >= 10**10:
        raise ApiError(422, 'Repair total is too large.')
    if payload.labour_cost < 0 or payload.parts_cost < 0:
        raise fin.FinanceError('invalid_amount', 'Costs cannot be negative')

def _clean_purpose(payload):
    '''Custom purpose: required (and trimmed) when service_type is 'Custom'; ignored otherwise.'''
    if payload.service_type != 'Custom':
        return ''
    purpose = ' '.join((payload.custom_purpose or '').split())
    if not purpose:
        raise fin.FinanceError('purpose_required', 'Enter the custom maintenance purpose')
    if len(purpose) > 120:
        raise fin.FinanceError('purpose_too_long', 'Custom purpose must be 120 characters or fewer')
    return purpose

@router.get('/orgs/{org_id}/tasin-maintenance')
def list_maintenance(request, org_id: int):
    org = _get_org(request, org_id)
    qs = MaintenanceRecord.objects.filter(organization=org)
    return [{
        'id': str(m.pk),
        'maintenanceId': m.maintenance_id,
        'vehicleReg': m.vehicle_reg,
        'garageName': m.garage_name,
        'garageId': m.garage_id, 'items':m.items, 'mechanic':m.mechanic,
        'date': m.date.isoformat(),
        'startedAt': trips.stamp(m.started_at), 'endedAt': trips.stamp(m.ended_at),
        'problemDescription': m.problem_description,
        'serviceType': m.service_type,
        'customPurpose': m.custom_purpose,
        'purpose': m.custom_purpose if m.service_type == 'Custom' and m.custom_purpose else m.service_type,
        'partsDetails': m.parts_details,
        'labourCost': float(m.labour_cost),
        'partsCost': float(m.parts_cost),
        'totalCost': float(m.total_cost),
        'expectedDelivery': m.expected_delivery.isoformat() if m.expected_delivery else '',
        'actualDelivery': m.actual_delivery.isoformat() if m.actual_delivery else '',
        'status': m.status
    } for m in qs]

def _stock_parts_cost(m):
    """Parts issued from the company's own stock are part of the job cost but are not owed to the garage."""
    return m.consumptions.aggregate(s=Sum('total_cost'))['s'] or D(0)


def _require_not_paid(org, garage, reduction):
    """Taking `reduction` off a garage account must not turn money already paid into a negative balance."""
    garage_svc.lock_garage(org, garage.pk)
    if reduction > 0 and garage_svc.garage_balance(garage) < reduction:
        raise fin.FinanceError('maintenance_settled', f'{garage.name} has already been paid for this job. Reverse the garage payment first.', status=409)


@router.post('/orgs/{org_id}/tasin-maintenance')
@transaction.atomic
def create_maintenance(request, org_id: int, payload: MaintenanceIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    custom_purpose = _clean_purpose(payload)
    _check_costs(payload)
    total = payload.labour_cost + payload.parts_cost
    Organization.objects.select_for_update().get(pk=org.pk)
    submission = None
    if idem:
        if len(idem) > 100:
            raise ApiError(422, 'Invalid submission key.')
        digest = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
        submission, created = IdempotencyRecord.objects.get_or_create(
            organization=org, action='maintenance.create', key=idem,
            defaults={'payload_hash':digest, 'object_id':0})
        if not created:
            previous = MaintenanceRecord.objects.filter(organization=org, pk=submission.object_id).first()
            if submission.payload_hash != digest or not previous:
                raise ApiError(409, 'This submission was already processed. Check the job history.')
            return {'id':str(previous.pk), 'maintenanceId':previous.maintenance_id,
                    'totalCost':float(previous.total_cost), 'success':True}
    records = MaintenanceRecord.objects.filter(organization=org)
    count = records.count() + 1
    while records.filter(maintenance_id=f'MNT-{count:03d}').exists():
        count += 1
    start, end = trips.interval(payload.started_at, payload.ended_at, payload.date)
    m = MaintenanceRecord.objects.create(
        organization=org,
        maintenance_id=f'MNT-{count:03d}',
        vehicle=Vehicle.objects.filter(organization=org, registration=payload.vehicle_reg.strip()).first(),
        vehicle_reg=payload.vehicle_reg.strip(),
        garage_name=payload.garage_name.strip(),
        date=payload.date,
        started_at=start, ended_at=end,
        problem_description=payload.problem_description.strip(),
        service_type=payload.service_type,
        custom_purpose=custom_purpose,
        parts_details=payload.parts_details.strip(),
        labour_cost=payload.labour_cost,
        mechanic=payload.mechanic.strip(), items=[i.model_dump(mode='json') for i in payload.items],
        parts_cost=payload.parts_cost,
        total_cost=total,
        expected_delivery=payload.expected_delivery,
        actual_delivery=payload.actual_delivery,
        status=payload.status
    )
    # Garage payable: an auditable ledger bill (the Garage.total_bill counter is rewritten from the ledger)
    g = Garage.objects.filter(organization=org, name=payload.garage_name.strip()).first()
    if g:
        m.garage = g
        m.save(update_fields=['garage'])
        if m.total_cost > 0:
            with transaction.atomic():
                garage_svc.lock_garage(org, g.pk)
                garage_svc.bill_for_maintenance(org, g, m, _resolve_actor(request, org))
    # Update vehicle status and mobil count if applicable
    v = Vehicle.objects.filter(organization=org, registration=payload.vehicle_reg.strip()).first()
    if v:
        det, _ = VehicleDetail.objects.get_or_create(vehicle=v)
        if payload.status in ('Pending', 'In Progress'):
            det.status = 'In Garage'
        elif payload.status in ('Completed', 'Delivered') and det.status == 'In Garage':
            det.status = 'Available'
        if payload.service_type == 'Oil Change':
            det.mobil_count += 1
            det.last_mobil_date = payload.date
        det.save()
    if submission:
        submission.object_id = m.pk
        submission.save(update_fields=['object_id'])
    return {'id': str(m.pk), 'maintenanceId': m.maintenance_id, 'totalCost': float(m.total_cost), 'success': True}

@router.put('/orgs/{org_id}/tasin-maintenance/{mnt_id}')
def update_maintenance(request, org_id: int, mnt_id: int, payload: MaintenanceIn):
    org = _get_org(request, org_id)
    custom_purpose = _clean_purpose(payload)
    _check_costs(payload)
    actor = _resolve_actor(request, org)
    with transaction.atomic():
        m = MaintenanceRecord.objects.select_for_update().filter(pk=mnt_id, organization=org).first()
        if not m: raise ApiError(404, 'Maintenance record not found')
        stock = _stock_parts_cost(m)
        if 'mechanic' in payload.model_fields_set:
            m.mechanic = payload.mechanic.strip()
        if 'items' in payload.model_fields_set:
            m.items = [i.model_dump(mode='json') for i in payload.items]
        if m.items:
            if 'items' not in payload.model_fields_set and (payload.parts_cost != m.parts_cost or payload.labour_cost != m.labour_cost):
                raise ApiError(409,'Edit itemized charges to change the bill.')
            if 'items' in payload.model_fields_set:
                payload.parts_cost += stock
        if payload.parts_cost < stock:
            raise fin.FinanceError('parts_below_issued', f'Parts cost cannot be lower than the ৳{stock} already issued from stock')
        old_total = m.total_cost
        old_g = m.garage or Garage.objects.filter(organization=org, name=m.garage_name).first()
        g = Garage.objects.filter(organization=org, name=payload.garage_name.strip()).first()

        m.vehicle_reg = payload.vehicle_reg.strip()
        m.vehicle = Vehicle.objects.filter(organization=org, registration=m.vehicle_reg).first()
        m.garage, m.garage_name = g, payload.garage_name.strip()
        m.date = payload.date
        if 'started_at' in payload.model_fields_set:
            m.started_at, m.ended_at = trips.interval(payload.started_at, payload.ended_at, payload.date)
        m.problem_description = payload.problem_description.strip()
        m.service_type = payload.service_type
        m.custom_purpose = custom_purpose
        m.parts_details = payload.parts_details.strip()
        m.labour_cost = payload.labour_cost
        m.parts_cost = payload.parts_cost
        m.total_cost = payload.labour_cost + payload.parts_cost
        m.expected_delivery = payload.expected_delivery
        m.actual_delivery = payload.actual_delivery
        m.status = payload.status
        m.save()

        # The garage ledger follows the job: what the garage is owed = job cost less parts from our own stock
        old_billable, new_billable = old_total - stock, m.total_cost - stock
        if old_g and (not g or g.pk != old_g.pk):
            _require_not_paid(org, old_g, old_billable)
            if old_billable:
                m.total_cost = old_billable
                garage_svc.cancel_maintenance_bill(org, old_g, m, actor)
        if g and (not old_g or g.pk != old_g.pk):       # newly assigned (including a corrected garage name) or moved
            if new_billable > 0:
                garage_svc.lock_garage(org, g.pk)
                m.total_cost = new_billable
                garage_svc.bill_for_maintenance(org, g, m, actor)
        elif g and new_billable != old_billable:
            _require_not_paid(org, g, old_billable - new_billable)
            m.total_cost = new_billable
            garage_svc.adjust_for_maintenance(org, g, m, old_billable, actor)
        m.total_cost = payload.labour_cost + payload.parts_cost

    # Update vehicle status and mobil count if applicable
    v = Vehicle.objects.filter(organization=org, registration=payload.vehicle_reg.strip()).first()
    if v:
        det, _ = VehicleDetail.objects.get_or_create(vehicle=v)
        if payload.status in ('Pending', 'In Progress'):
            det.status = 'In Garage'
        elif payload.status in ('Completed', 'Delivered') and det.status == 'In Garage':
            det.status = 'Available'
        if payload.service_type == 'Oil Change':
            det.last_mobil_date = payload.date
        det.save()

    return {'id': str(m.pk), 'maintenanceId': m.maintenance_id, 'totalCost': float(m.total_cost), 'success': True}

@router.delete('/orgs/{org_id}/tasin-maintenance/{mnt_id}')
def delete_maintenance(request, org_id: int, mnt_id: int):
    """Remove a job that has not been paid for. Its garage bill is reversed in the ledger and issued parts go back to stock."""
    org = _get_org(request, org_id)
    with transaction.atomic():
        m = MaintenanceRecord.objects.select_for_update().filter(pk=mnt_id, organization=org).first()
        if not m: raise ApiError(404, 'Maintenance record not found')
        g = m.garage or Garage.objects.filter(organization=org, name=m.garage_name).first()
        stock = _stock_parts_cost(m)
        if g and m.total_cost - stock > 0:
            _require_not_paid(org, g, m.total_cost - stock)
            m.total_cost -= stock
            garage_svc.cancel_maintenance_bill(org, g, m, _resolve_actor(request, org))
        for used in m.consumptions.select_related('spare_part'):
            SparePart.objects.filter(pk=used.spare_part_id).update(quantity=F('quantity') + used.quantity)
        v = Vehicle.objects.filter(organization=org, registration=m.vehicle_reg).first()
        det = getattr(v, 'detail', None) if v else None
        if det and det.status == 'In Garage':
            det.status = 'Available'
            det.save()
        from ..services.audit import audit as _audit
        _audit(org, _resolve_actor(request, org), 'maintenance.delete', 'maintenance', m.pk, before={'id': m.maintenance_id, 'total': m.total_cost, 'garage': m.garage_name})
        m.delete()
    return {'id': str(mnt_id), 'success': True}

# ─── MODULE 10: ACCOUNTS & TRANSACTIONS ───────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-accounts')
def list_accounts(request, org_id: int):
    org = _get_org(request, org_id)
    accounts = FinancialAccount.objects.filter(organization=org, is_active=True)
    return [{
        'id': str(a.pk),
        'accountId': a.account_id,
        'name': a.name,
        'accountNumber': a.account_number,
        'type': a.account_type,
        'bankName': a.bank_name,
        'openingBalance': float(a.opening_balance),
        'currentBalance': float(a.current_balance)
    } for a in accounts]

@router.post('/orgs/{org_id}/tasin-accounts')
def create_account(request, org_id: int, payload: FinancialAccountIn):
    org = _get_org(request, org_id)
    name = payload.name.strip()
    if not name:
        raise fin.FinanceError('name_required', 'Enter the account name')
    if payload.opening_balance < 0:
        raise fin.FinanceError('invalid_amount', 'The opening balance cannot be negative')
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=org.pk)     # one account number at a time
        existing = FinancialAccount.objects.filter(organization=org)
        if existing.filter(name__iexact=name, account_number=payload.account_number.strip()).exists():
            raise fin.FinanceError('duplicate_account', f'The account {name} already exists', status=409)
        number = existing.count() + 1
        while existing.filter(account_id=f'ACC-{number:03d}').exists():
            number += 1
        a = FinancialAccount.objects.create(
            organization=org,
            account_id=f'ACC-{number:03d}',
            name=name,
        account_number=payload.account_number.strip(),
        account_type=payload.account_type,
        bank_name=payload.bank_name.strip(),
        branch_name=payload.branch_name.strip(),
        opening_balance=payload.opening_balance,
        current_balance=payload.opening_balance
    )
    return {'id': str(a.pk), 'accountId': a.account_id, 'name': a.name, 'success': True}

@router.get('/orgs/{org_id}/tasin-transactions')
def list_transactions(request, org_id: int, limit: int = 0, offset: int = 0):
    """The whole history by default: the Accounts screen totals, searches and exports it. `limit`/`offset` page it."""
    org = _get_org(request, org_id)
    txns = AccountTransaction.objects.filter(organization=org).order_by('-date', '-id')
    offset = max(0, offset)
    txns = txns[offset:offset + limit] if limit > 0 else txns[offset:]
    return [{
        'id': str(t.pk),
        'transactionId': t.transaction_id,
        'date': t.date.isoformat(),
        'type': t.transaction_type,
        'category': t.category,
        'relatedPerson': t.related_person,
        'vehicleReg': t.vehicle_reg,
        'amount': float(t.amount),
        'paymentMethod': t.payment_method,
        'reference': t.reference,
        'description': t.description
    } for t in txns]

@router.post('/orgs/{org_id}/tasin-accounts/transfer')
def transfer_money(request, org_id: int, payload: TransferIn, idem: Optional[str] = Header(None, alias='Idempotency-Key')):
    org = _get_org(request, org_id)
    if payload.from_account_id == payload.to_account_id: raise ApiError(422, 'Choose two different accounts for a transfer')
    fin.money(payload.amount, field='Transfer amount')
    with transaction.atomic():
        # lock both rows (always in the same order) so two simultaneous transfers cannot both pass the balance check
        locked = {x.pk: x for x in FinancialAccount.objects.select_for_update().filter(pk__in=[payload.from_account_id, payload.to_account_id], organization=org).order_by('pk')}
        from_acc, to_acc = locked.get(payload.from_account_id), locked.get(payload.to_account_id)
        if not from_acc or not to_acc: raise ApiError(404, 'Account not found')
        key = f'transfer:{idem[:80]}' if idem else None
        if key and AccountTransaction.objects.filter(organization=org, idempotency_key=key).exists():
            return {'success': True, 'from': from_acc.name, 'to': to_acc.name, 'amount': float(payload.amount), 'replayed': True}
        if from_acc.current_balance < payload.amount: raise ApiError(422, 'Insufficient funds')
        fin.move_balance(from_acc, -payload.amount)
        fin.move_balance(to_acc, payload.amount)

        moved = AccountTransaction.objects.create(
            organization=org,
            transaction_id=fin.new_txn_id('TXN'),
            idempotency_key=key,
            date=payload.date or date.today(),
            transaction_type='Transfer',
            category='Money Transfer',
            amount=payload.amount,
            payment_method='Bank Transfer',
            reference=payload.reference,
            description=f'Transfer from {from_acc.name} to {to_acc.name}: {payload.description}',
            from_account=from_acc,
            to_account=to_acc
        )
        fin_events.account_transfer(org, moved, from_acc.name, to_acc.name, _resolve_actor(request, org))
    return {'success': True, 'from': from_acc.name, 'to': to_acc.name, 'amount': float(payload.amount)}

# ─── MODULE 11: DUE & COLLECTION MANAGEMENT ──────────────────────────────────

@router.get('/orgs/{org_id}/tasin-due-collection')
def due_collection_summary(request, org_id: int):
    from ..services.tasin import client_aging
    org = _get_org(request, org_id)
    # 1. Clients
    clients = Party.objects.filter(organization=org, kind=Party.Kind.CUSTOMER).select_related('detail')
    client_dues = []
    clients = list(clients)
    owed = {c.pk: c.detail.total_receivable_client - c.detail.total_collected_client for c in clients if getattr(c, 'detail', None)}
    aging = client_aging(org, {pk: amount for pk, amount in owed.items() if amount > 0})
    for c in clients:
        det = getattr(c, 'detail', None)
        rec = det.total_receivable_client if det else D(0)
        col = det.total_collected_client if det else D(0)
        rem = max(D(0), rec - col)
        client_dues.append({
            'id': str(c.pk),
            'name': c.name,
            'contactPerson': det.contact_person if det else '',
            'mobile': c.phone,
            'totalInvoice': float(rec),
            'paid': float(col),
            'remaining': float(rem),
            'overdueDays': aging[c.pk][0] if rem > 0 else 0,
            'aging': {k: float(v) for k, v in aging[c.pk][1].items()} if rem > 0 else {},
            'status': ('overdue' if aging[c.pk][0] > 0 else 'partial') if rem > 0 else 'paid'
        })

    # 2. Owners
    owners = Party.objects.filter(organization=org, kind=Party.Kind.OWNER).select_related('detail')
    owner_dues = []
    for o in owners:
        det = getattr(o, 'detail', None)
        pay = det.total_payable_owner if det else D(0)
        paid = det.total_paid_owner if det else D(0)
        rem = max(D(0), pay - paid)
        owner_dues.append({
            'id': str(o.pk),
            'name': o.name,
            'mobile': o.phone,
            'vehicleCount': o.vehicles.count(),
            'totalPayable': float(pay),
            'paid': float(paid),
            'remaining': float(rem)
        })

    # 3. Drivers
    drivers = Party.objects.filter(organization=org, kind=Party.Kind.DRIVER).select_related('detail', 'detail__assigned_vehicle')
    driver_dues = []
    for d in drivers:
        det = getattr(d, 'detail', None)
        sal = det.monthly_salary if det else D(0)
        allow = det.daily_allowance if det else D(0)
        adv = fin.balance(d, fin.A.DRIVER_ADVANCE)
        fuel_gas = fin.balance(d, fin.A.DRIVER_FUEL_GAS)
        paid = det.total_paid_driver if det else D(0)
        rem = max(D(0), fin.driver_payable_for_dues(d))
        driver_dues.append({
            'id': str(d.pk),
            'name': d.name,
            'mobile': d.phone,
            'vehicleReg': det.assigned_vehicle.registration if det and det.assigned_vehicle else '',
            'salary': float(sal),
            'allowance': float(allow),
            'advance': float(adv),
            'advanceDue': float(adv),
            'fuelGasDue': float(fuel_gas),
            'totalPaid': float(paid),
            'remaining': float(rem)
        })

    # 4. Garages
    garages = garage_svc.partners(org)
    garage_dues = []
    for g in garages:
        rem = max(D(0), g.balance_due)
        garage_dues.append({
            'id': str(g.pk),
            'name': g.name,
            'contactPerson': g.contact_person,
            'mobile': g.mobile,
            'garageType': g.garage_type,
            'totalBill': float(g.billed_amount),
            'receivable': float(g.owes or 0),
            'paid': float(g.paid_amount),
            'remaining': float(rem)
        })

    total_rec = sum(x['remaining'] for x in client_dues)
    total_own = sum(x['remaining'] for x in owner_dues)
    total_drv = sum(x['remaining'] for x in driver_dues)
    total_grg = sum(x['remaining'] for x in garage_dues)
    garage_rec = sum(x['receivable'] for x in garage_dues)
    employees = None
    if all(has_module_action(request.user, org, 'employees', action) for action in ('view', 'approve')):
        employees = [
            {'id': str(row['party_id']), 'name': row['party__name'],
             'payable': float(row['payable'] or 0), 'receivable': float(row['receivable'] or 0)}
            for row in fin.E.objects.filter(
                organization=org, party__organization=org, party__kind='employee',
                account__in=['employee_salary', 'employee_advance'],
            ).values('party_id', 'party__name').annotate(
                payable=Sum('delta', filter=Q(account='employee_salary')),
                receivable=Sum('delta', filter=Q(account='employee_advance')),
            ).order_by('party__name', 'party_id')
        ]
    employee_pay = sum(x['payable'] for x in employees or [])
    employee_rec = sum(x['receivable'] for x in employees or [])

    return {
        'clients': client_dues,
        'owners': owner_dues,
        'drivers': driver_dues,
        'garages': garage_dues,
        'employees': employees,
        'totals': {
            'customerReceivable': total_rec,
            'ownerPayable': total_own,
            'driverPayable': total_drv,
            'garagePayable': total_grg,
            'garageReceivable': garage_rec,
            'employeePayable': employee_pay if employees is not None else None,
            'employeeReceivable': employee_rec if employees is not None else None,
            'totalDue': total_rec + total_own + total_drv + total_grg + garage_rec + employee_pay + employee_rec
        }
    }

# ─── MODULE 12: GLOBAL VEHICLE SEARCH & STATEMENT ─────────────────────────────

@router.get('/orgs/{org_id}/tasin-vehicle-search')
def search_vehicles_global(request, org_id: int, q: str = ''):
    org = _get_org(request, org_id)
    qs = Vehicle.objects.filter(organization=org).select_related('owner', 'detail', 'detail__assigned_driver')
    if q:
        qs = qs.filter(
            Q(registration__icontains=q) |
            Q(model_name__icontains=q) |
            Q(owner__name__icontains=q) |
            Q(detail__assigned_driver__name__icontains=q)
        )
    return [{
        'id': str(v.pk),
        'registration': v.registration,
        'brand': getattr(v, 'detail', None) and v.detail.brand or 'Toyota',
        'model': v.model_name,
        'owner': v.owner.name,
        'driver': getattr(v, 'detail', None) and v.detail.assigned_driver and v.detail.assigned_driver.name or 'Unassigned',
        'status': getattr(v, 'detail', None) and v.detail.status or 'Available',
        'monthlyRent': float((getattr(v, 'detail', None) and v.detail.monthly_rent) or 0)
    } for v in qs]

@router.get('/orgs/{org_id}/tasin-vehicle-search/{vehicle_id}/statement')
def vehicle_full_statement(request, org_id: int, vehicle_id: int, date_from: Optional[Date] = None, date_to: Optional[Date] = None):
    org = _get_org(request, org_id)
    v = Vehicle.objects.filter(pk=vehicle_id, organization=org).select_related('owner', 'detail', 'detail__assigned_driver').first()
    if not v: raise ApiError(404, 'Vehicle not found')
    if date_from and date_to and date_to < date_from: raise ApiError(422, 'The end date is before the start date')
    det = getattr(v, 'detail', None)

    duties = Duty.objects.filter(vehicle=v)
    maintenances = MaintenanceRecord.objects.filter(vehicle=v)
    papers = VehiclePaper.objects.filter(vehicle=v)
    if date_from:
        duties, maintenances = duties.filter(date__gte=date_from), maintenances.filter(date__gte=date_from)
    if date_to:
        duties, maintenances = duties.filter(date__lte=date_to), maintenances.filter(date__lte=date_to)
    pnl = calculate_vehicle_profitability(org, date_from, date_to, vehicle=v)['vehicles'][0]     # the same figures as the profitability report

    return {
        'vehicle': {
            'id': str(v.pk),
            'registration': v.registration,
            'brand': det.brand if det else 'Toyota',
            'model': v.model_name,
            'category': det.category if det else 'Sedan',
            'year': det.year if det else 2021,
            'color': det.color if det else 'White',
            'status': det.status if det else 'Available',
            'owner': v.owner.name,
            'driver': det.assigned_driver.name if det and det.assigned_driver else 'Unassigned'
        },
        'financials': {
            'dateFrom': date_from.isoformat() if date_from else '',
            'dateTo': date_to.isoformat() if date_to else '',
            'totalIncome': pnl['dutyIncome'],
            'ownerRent': pnl['ownerRent'],
            'rentMonths': pnl['rentMonths'],
            'monthlyRent': pnl['monthlyRent'],
            'maintenanceCost': pnl['maintenanceCost'],
            'fuelCost': pnl['fuelCost'],
            'driverAllowance': pnl['driverExpense'],
            'otherExpense': pnl['otherExpense'],
            'directExpenses': round(pnl['fuelCost'] + pnl['otherExpense'], 2),
            'totalExpense': pnl['totalExpense'],
            'netProfit': pnl['netProfit']
        },
        'papers': [{
            'id': p.pk,
            'type': p.paper_type,
            'title': p.title,
            'number': p.paper_number,
            'expiry': p.expiry_date.isoformat() if p.expiry_date else '',
            'status': p.status
        } for p in papers],
        'dutyHistory': [{
            'id': d.duty_id,
            'date': d.date.isoformat(),
            'client': d.client_name,
            'driver': d.driver_name,
            'amount': float(d.total_amount),
            'status': d.status
        } for d in duties[:10]],
        'maintenanceHistory': [{
            'id': m.maintenance_id,
            'date': m.date.isoformat(),
            'garage': m.garage_name,
            'service': m.custom_purpose if m.service_type == 'Custom' and m.custom_purpose else m.service_type,
            'cost': float(m.total_cost),
            'status': m.status
        } for m in maintenances[:10]]
    }

# ─── MODULE 14: NOTIFICATIONS & ALERTS ────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-alerts')
def list_system_alerts(request, org_id: int):
    org = _get_org(request, org_id)
    alerts = SystemAlert.objects.filter(organization=org)
    return [{
        'id': str(a.pk),
        'alertId': a.alert_id,
        'type': a.alert_type,
        'severity': a.severity,
        'title': a.title,
        'detail': a.detail,
        'date': a.date.isoformat(),
        'dueDate': a.due_date.isoformat() if a.due_date else '',
        'relatedId': a.related_id,
        'isRead': a.is_read
    } for a in alerts]

@router.post('/orgs/{org_id}/tasin-alerts')
def create_system_alert(request, org_id: int, payload: AlertIn):
    org = _get_org(request, org_id)
    count = SystemAlert.objects.filter(organization=org).count() + 1
    a = SystemAlert.objects.create(
        organization=org,
        alert_id=f'ALT-{count:03d}',
        alert_type=payload.alert_type,
        severity=payload.severity,
        title=payload.title.strip(),
        detail=payload.detail.strip(),
        date=date.today(),
        due_date=payload.due_date,
        related_id=payload.related_id
    )
    return {'id': str(a.pk), 'alertId': a.alert_id, 'success': True}

@router.post('/orgs/{org_id}/tasin-alerts/{alert_id}/read')
def mark_alert_read(request, org_id: int, alert_id: int):
    org = _get_org(request, org_id)
    a = SystemAlert.objects.filter(pk=alert_id, organization=org).first()
    if not a: raise ApiError(404, 'Alert not found')
    a.is_read = True
    a.save()
    return {'id': str(a.pk), 'isRead': True, 'success': True}

# ─── MODULE 15: SETTINGS & USER MANAGEMENT ───────────────────────────────────

@router.get('/orgs/{org_id}/tasin-settings/company')
def get_company_settings(request, org_id: int):
    org = _get_org(request, org_id)
    profile = get_or_create_company_profile(org)
    return {
        'companyName': profile.company_name,
        'address': profile.address,
        'phone': profile.phone,
        'email': profile.email,
        'website': profile.website,
        'bin': profile.bin,
        'tin': profile.tin,
        'details': profile.details,
        'currency': profile.currency,
        'timezone': profile.timezone
    }

@router.put('/orgs/{org_id}/tasin-settings/company')
def update_company_settings(request, org_id: int, payload: CompanyProfileIn):
    org = _get_org(request, org_id)
    profile = get_or_create_company_profile(org)
    profile.company_name = payload.company_name.strip()
    profile.address = payload.address.strip()
    profile.phone = payload.phone.strip()
    profile.email = payload.email.strip()
    profile.website = payload.website.strip()
    profile.bin = payload.bin.strip()
    profile.tin = payload.tin.strip()
    profile.details = payload.details.strip()
    profile.currency = payload.currency.strip()
    profile.timezone = payload.timezone.strip()
    profile.save()
    return {'success': True, 'companyName': profile.company_name}

# ─── SMS provider settings (Alpha SMS) ──────────────────────────────────────

class SmsConfigIn(Schema):
    api_key: str = ''
    sender_id: Optional[str] = None
    test_recipient: Optional[str] = None
    test_routing: Optional[Literal['redirect', 'approved']] = None
    approved_numbers: Optional[list[str]] = None
    enabled: Optional[bool] = None
    mode: Optional[Literal['disabled', 'test', 'live']] = None
    confirm_live: str = ''


@router.get('/orgs/{org_id}/tasin-settings/sms')
def get_sms_config(request, org_id: int):
    return sms_alpha.view(sms_alpha.get_config(_get_org(request, org_id)))


@router.get('/orgs/{org_id}/tasin-settings/sms/usage')
def get_sms_usage(request, org_id: int, refresh: bool = False):
    return sms_usage.statistics(_get_org(request, org_id), refresh)


@router.put('/orgs/{org_id}/tasin-settings/sms')
def save_sms_config(request, org_id: int, payload: SmsConfigIn):
    org = _get_org(request, org_id)
    cfg = sms_alpha.get_config(org)
    before = {'mode': cfg.mode, 'enabled': cfg.enabled, 'sender_id': cfg.sender_id, 'test_recipient_set': bool(cfg.test_recipient),
              'test_routing': cfg.test_routing, 'approved_count': len(cfg.approved_numbers or [])}
    routing, approved = cfg.test_routing, list(cfg.approved_numbers or [])
    if payload.test_routing is not None:
        routing = payload.test_routing
    if payload.approved_numbers is not None:
        approved = []
        for raw in payload.approved_numbers:
            if not raw.strip():
                continue
            number = sms_alpha.normalize_number(raw)
            if not number:
                raise HttpError(422, f'"{raw.strip()[:20]}" is not a valid Bangladesh mobile number.')
            if number not in approved:
                approved.append(number)
        if len(approved) > 10:
            raise HttpError(422, 'You can approve at most 10 test numbers.')
    if (routing, approved) != (cfg.test_routing, list(cfg.approved_numbers or [])):
        if not is_super_admin(request.user, org):   # this decides which real phones can receive a test SMS
            raise HttpError(403, 'Only a Super Admin can change who may receive test SMS.')
        cfg.test_routing, cfg.approved_numbers = routing, approved
    if payload.test_recipient is not None:
        number = ''
        if payload.test_recipient.strip():
            number = sms_alpha.normalize_number(payload.test_recipient)
            if not number:
                raise HttpError(422, 'Enter a valid Bangladesh mobile number, for example 01712345678.')
        cfg.test_recipient = number
    if payload.sender_id is not None:
        sid = payload.sender_id.strip()
        if sid and not re.fullmatch(r'[A-Za-z0-9._ -]{1,20}', sid):
            raise HttpError(422, 'Sender ID may contain only letters, digits, space, dot, dash and underscore (max 20).')
        if sid != cfg.sender_id:   # a changed Sender ID needs its approval to be confirmed again
            ns = finnotify.get_settings(org)
            ns.sender_id_approved = False
            ns.save(update_fields=['sender_id_approved'])
        cfg.sender_id = sid
    if payload.enabled is not None:
        cfg.enabled = payload.enabled
    went_live = False
    if payload.mode is not None and payload.mode != cfg.mode:
        if payload.mode == 'live':
            # live sending to real parties: locked by the server unless SMS_LIVE_ALLOWED=1, and never without an explicit admin confirmation
            if not sms_alpha.live_allowed():
                raise HttpError(403, 'Live Recipient Mode is locked on this server (SMS_LIVE_ALLOWED is not set).')
            if not is_super_admin(request.user, org):
                raise HttpError(403, 'Only a Super Admin can activate Live Recipient Mode.')
            if payload.confirm_live.strip() != sms_alpha.LIVE_PHRASE:
                raise HttpError(422, f'Type "{sms_alpha.LIVE_PHRASE}" to confirm that real parties will receive messages.')
            if not sms_alpha.get_api_key(cfg)[0]:
                raise HttpError(422, 'Configure the Alpha SMS API key before activating Live mode.')
            cfg.live_confirmed_by, cfg.live_confirmed_at = request.user, timezone.now()
            went_live = True
        else:
            cfg.live_confirmed_by, cfg.live_confirmed_at = None, None
        cfg.mode = payload.mode
    if payload.api_key.strip():
        cfg.api_key_enc = sms_alpha.encrypt_key(payload.api_key.strip())   # stored encrypted; never returned
    cfg.updated_by = request.user
    cfg.save()
    after = {'mode': cfg.mode, 'enabled': cfg.enabled, 'sender_id': cfg.sender_id, 'test_recipient_set': bool(cfg.test_recipient), 'api_key_changed': bool(payload.api_key.strip()),
             'test_routing': cfg.test_routing, 'approved_count': len(cfg.approved_numbers or [])}
    audit(org, request.user, 'notify.live.activate' if went_live else 'notify.sms.settings', 'sms_config', cfg.pk, before=before, after=after)
    return sms_alpha.view(cfg)


@router.post('/orgs/{org_id}/tasin-settings/sms/check')
def check_sms_connection(request, org_id: int):
    try:
        return sms_alpha.check_connection(_get_org(request, org_id), request.user)
    except sms_alpha.SmsBlocked as b:
        raise HttpError(422, b.message)


@router.post('/orgs/{org_id}/tasin-settings/sms/test')
def send_test_sms(request, org_id: int):
    org = _get_org(request, org_id)
    try:
        row = sms_alpha.send_test(org, request.user)
    except sms_alpha.SmsBlocked as b:
        raise HttpError(422, b.message)
    return {'config': sms_alpha.view(sms_alpha.get_config(org)), 'sms': sms_alpha.row_dict(row)}


@router.get('/orgs/{org_id}/tasin-settings/sms/history')
def sms_history(request, org_id: int, booking: str = '', q: str = ''):
    """Read-only log of the earlier test-phase SMS (test messages and the removed booking notifications)."""
    return sms_alpha.history(_get_org(request, org_id), booking=booking, q=q)


@router.post('/orgs/{org_id}/tasin-settings/sms/history/{log_id}/refresh')
def refresh_sms_status(request, org_id: int, log_id: int):
    org = _get_org(request, org_id)
    row = SmsLog.objects.filter(pk=log_id, organization=org).first()
    if not row:
        raise HttpError(404, 'SMS record not found')
    try:
        sms_alpha.refresh_delivery(row)
    except sms_alpha.SmsBlocked as b:
        raise HttpError(422, b.message)
    return sms_alpha.row_dict(row)


# ─── MODULE 15: RBAC & USER MANAGEMENT ────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-settings/users')
def list_system_users(request, org_id: int):
    org = _get_org(request, org_id)
    User = get_user_model()
    memberships = Membership.objects.filter(organization=org).select_related('user')
    users_list = []
    seen_ids = set()

    for m in memberships:
        u = m.user
        seen_ids.add(u.pk)
        profile, _ = UserProfile.objects.get_or_create(
            user=u,
            defaults={
                'organization': org,
                'designation': 'Administrator' if is_super_admin(u, org) else 'Operations Staff',
                'department': 'Executive' if is_super_admin(u, org) else 'Operations',
                'status': 'Active' if u.is_active else 'Inactive',
                'is_main_admin': (m.role == 'admin' and not is_super_admin(u, org))
            }
        )
        mod_count = len(ALL_MODULE_KEYS) if is_super_admin(u, org) else UserModulePermission.objects.filter(organization=org, user=u, can_view=True).count()

        users_list.append({
            'id': str(u.pk),
            'username': u.username,
            'name': u.get_full_name() or u.username,
            'email': u.email,
            'role': m.role,
            'isSuperAdmin': bool(is_super_admin(u, org)),
            'isMainAdmin': bool(profile.is_main_admin),
            'isActive': u.is_active,
            'phone': profile.phone,
            'designation': profile.designation,
            'department': profile.department,
            'employeeId': profile.employee_id,
            'status': profile.status,
            'canManageUsers': bool(profile.can_manage_users or is_super_admin(u, org) or profile.is_main_admin),
            'canApproveRequests': bool(profile.can_approve_requests or is_super_admin(u, org) or profile.is_main_admin),
            'modulesCount': mod_count,
            'dateJoined': u.date_joined.isoformat() if hasattr(u, 'date_joined') and u.date_joined else ''
        })

    # Only members of THIS organization are listed: users of other tenants must never appear here (their ids would 404 on the permissions endpoint anyway)
    return users_list

def _checked_role(raw, actor, org):
    role = normalize_role(raw)
    if role not in ASSIGNABLE_ROLES:
        raise ApiError(422, f"Unknown role '{raw}'")
    if role == 'super_admin' and not is_super_admin(actor, org):
        raise ApiError(403, 'Only Super Admin can grant Super Admin role')
    return role


def _require_delegable(actor, org, matrix):
    """Nobody hands out an action they do not hold. `matrix` is {module: {action: bool}}. Super Admin holds everything."""
    if is_super_admin(actor, org):
        return
    for module, actions in matrix.items():
        for action, wanted in actions.items():
            if wanted and not can_admin_grant_permission(actor, org, module, action):
                raise ApiError(403, f"Delegation restriction: cannot grant '{action}' on '{module}' as you do not possess this authority")


def _matrix_from(items):
    """Request payload ({module: ModuleActionItemIn}) -> full matrix over every module."""
    return {mod: {a: bool(getattr(items.get(mod), f'can_{a}', False)) for a in PERMISSION_ACTIONS} for mod in ALL_MODULE_KEYS}


def _store_matrix(org, user, matrix):
    for mod, actions in matrix.items():
        UserModulePermission.objects.update_or_create(organization=org, user=user, module=mod,
                                                      defaults={f'can_{a}': bool(actions.get(a)) for a in PERMISSION_ACTIONS})


def _check_password(password, user=None):
    try:
        validate_password(password, user)
    except ValidationError as e:
        raise ApiError(422, ' '.join(e.messages))


@router.post('/orgs/{org_id}/tasin-settings/users')
def create_system_user(request, org_id: int, payload: UserCreateIn):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)

    # Authority check: Super Admin or Main Admin only
    if not is_super_admin(actor, org) and not is_main_admin(actor, org):
        raise ApiError(403, 'Permission denied: only Super Admin or Main Admin can add users')

    role = _checked_role(payload.role, actor, org)
    User = get_user_model()
    if User.objects.filter(username=payload.username.strip()).exists():
        raise ApiError(409, f"User with username '{payload.username}' already exists")
    _check_password(payload.password, User(username=payload.username.strip(), email=payload.email.strip()))

    # The permissions this account will really get, whichever way they were described
    base = DEFAULT_ROLE_MODULE_ACTIONS.get(role, DEFAULT_ROLE_MODULE_ACTIONS['staff'])
    writer = role in ['super_admin', 'admin', 'accountant', 'operations_manager']
    senior = role in ['super_admin', 'admin']
    if payload.module_permissions:
        matrix = _matrix_from(payload.module_permissions)
    elif payload.initial_modules is not None:
        matrix = {mod: {'view': True, 'create': writer, 'edit': writer, 'delete': senior, 'export': True, 'approve': senior}
                  for mod in payload.initial_modules if mod in ALL_MODULE_KEYS}
    else:
        matrix = {mod: acts for mod, acts in base.items() if acts.get('view')}
    if role != 'super_admin':
        _require_delegable(actor, org, matrix)

    with transaction.atomic():
        user = User.objects.create_user(
            username=payload.username.strip(),
            email=payload.email.strip(),
            password=payload.password
        )
        if payload.name:
            parts = payload.name.strip().split(' ', 1)
            user.first_name = parts[0]
            if len(parts) > 1:
                user.last_name = parts[1]
            user.save()

        Membership.objects.create(
            organization=org,
            user=user,
            role='admin' if role == 'super_admin' else role,
            is_super_admin=(role == 'super_admin')
        )
        if role == 'super_admin':
            from ..services.audit import audit as _audit
            _audit(org, actor, 'privilege.assign', 'user', user.pk, after={'role': 'super_admin', 'username': user.username})

        profile, _ = UserProfile.objects.get_or_create(
            user=user,
            defaults={
                'organization': org,
                'phone': payload.phone or '',
                'designation': payload.designation or 'Operations Staff',
                'department': payload.department or 'Operations',
                'employee_id': payload.employee_id or f"EMP-{user.pk:04d}",
                'status': payload.status or 'Active',
                'is_main_admin': bool(payload.is_main_admin or role == 'admin'),
                'can_manage_users': bool(payload.is_main_admin or senior),
                'can_approve_requests': bool(payload.is_main_admin or senior),
            }
        )

        _store_matrix(org, user, matrix)

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='USER_CREATED',
            target_type='User',
            target_id=str(user.pk),
            after={'username': user.username, 'role': role, 'employee_id': profile.employee_id},
            reason=f'User {user.username} created by {actor.username if actor else "system"}'
        )

    return {
        'id': str(user.pk),
        'username': user.username,
        'name': user.get_full_name() or user.username,
        'role': role,
        'success': True
    }

@router.put('/orgs/{org_id}/tasin-settings/users/{user_id}/profile')
def update_user_profile(request, org_id: int, user_id: int, payload: UserProfileUpdateIn):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id, rentflow_memberships__organization=org).first()      # only members of THIS organization: ids of other tenants' users are 404
    if not target_user:
        raise ApiError(404, 'User not found')

    if not can_admin_manage_target_user(actor, target_user, org):
        raise ApiError(403, 'Permission denied: you cannot modify this user account')

    role = _checked_role(payload.role, actor, org) if payload.role is not None else None
    matrix = _matrix_from(payload.module_permissions) if payload.module_permissions is not None else None
    if matrix is not None:
        _require_delegable(actor, org, matrix)
    elif role is not None and role != normalize_role(get_user_role(target_user, org)):
        if not UserModulePermission.objects.filter(organization=org, user=target_user).exists():
            _require_delegable(actor, org, DEFAULT_ROLE_MODULE_ACTIONS.get(role, DEFAULT_ROLE_MODULE_ACTIONS['staff']))

    with transaction.atomic():
        if payload.name is not None:
            parts = payload.name.strip().split(' ', 1)
            target_user.first_name = parts[0]
            target_user.last_name = parts[1] if len(parts) > 1 else ''
        if payload.email is not None:
            target_user.email = payload.email.strip()
        if payload.role is not None:
            from ..services.audit import audit as _audit
            m = Membership.objects.filter(organization=org, user=target_user).first()
            was_super = bool(m and (m.is_super_admin or (m.role or '').lower() in ('super_admin', 'superadmin')))
            want_super = role == 'super_admin'
            if was_super and not want_super:
                others = Membership.objects.filter(organization=org).filter(Q(is_super_admin=True) | Q(role__in=['super_admin', 'superadmin'])).exclude(user=target_user).count()
                if others == 0 and not get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(pk=target_user.pk).exists():
                    raise fin.FinanceError('last_super_admin', 'Cannot remove the last Super Admin', status=409)
            new_role = 'admin' if want_super else role
            if m:
                m.role, m.is_super_admin = new_role, want_super
                m.save()
            else:
                Membership.objects.create(organization=org, user=target_user, role=new_role, is_super_admin=want_super)
            if want_super and not was_super:
                _audit(org, actor, 'privilege.assign', 'user', target_user.pk, after={'role': 'super_admin', 'username': target_user.username})
            elif was_super and not want_super:
                _audit(org, actor, 'privilege.remove', 'user', target_user.pk, before={'role': 'super_admin'}, after={'role': role})
        target_user.save()

        profile, _ = UserProfile.objects.get_or_create(user=target_user, defaults={'organization': org})
        if payload.phone is not None:
            profile.phone = payload.phone.strip()
        if payload.designation is not None:
            profile.designation = payload.designation.strip()
        if payload.department is not None:
            profile.department = payload.department.strip()
        if payload.employee_id is not None:
            profile.employee_id = payload.employee_id.strip()
        if payload.status is not None:
            profile.status = payload.status
            target_user.is_active = (payload.status == 'Active')
            target_user.save()
        if payload.is_main_admin is not None:
            if is_super_admin(actor, org):
                profile.is_main_admin = payload.is_main_admin
        profile.save()

        if matrix is not None:
            _store_matrix(org, target_user, matrix)

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='USER_PROFILE_UPDATED',
            target_type='User',
            target_id=str(target_user.pk),
            after={'username': target_user.username, 'status': profile.status, 'designation': profile.designation},
            reason=f'Profile updated by {actor.username if actor else "system"}'
        )

    return {'success': True, 'id': str(target_user.pk), 'username': target_user.username}

@router.post('/orgs/{org_id}/tasin-settings/users/{user_id}/reset-password')
def reset_user_password(request, org_id: int, user_id: int, payload: UserPasswordResetIn):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id, rentflow_memberships__organization=org).first()      # only members of THIS organization: ids of other tenants' users are 404
    if not target_user:
        raise ApiError(404, 'User not found')

    if not can_admin_manage_target_user(actor, target_user, org):
        raise ApiError(403, 'Permission denied: cannot reset password for this user')

    _check_password(payload.new_password, target_user)
    target_user.set_password(payload.new_password)
    target_user.save()

    AuditEvent.objects.create(
        organization=org,
        actor=actor if actor and actor.is_authenticated else None,
        action='USER_PASSWORD_RESET',
        target_type='User',
        target_id=str(target_user.pk),
        reason=f'Password reset by {actor.username if actor else "system"}'
    )

    return {'success': True, 'id': str(target_user.pk), 'message': f'Password reset successfully for {target_user.username}'}

@router.delete('/orgs/{org_id}/tasin-settings/users/{user_id}')
def delete_system_user(request, org_id: int, user_id: int):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id, rentflow_memberships__organization=org).first()      # only members of THIS organization: ids of other tenants' users are 404
    if not target_user:
        raise ApiError(404, 'User not found')

    if not can_admin_manage_target_user(actor, target_user, org):
        raise ApiError(403, 'Permission denied: cannot deactivate this user')
    if actor and target_user.pk == actor.pk:
        raise ApiError(422, 'You cannot deactivate your own account')

    with transaction.atomic():
        Membership.objects.filter(organization=org, user=target_user).delete()
        # the account itself is switched off only when no other organization still uses it
        orphaned = not Membership.objects.filter(user=target_user).exists()
        if orphaned:
            target_user.is_active = False
            target_user.save()

        profile = getattr(target_user, 'tasin_profile', None)
        if profile and orphaned:
            profile.status = 'Inactive'
            profile.save()

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='USER_DEACTIVATED',
            target_type='User',
            target_id=str(target_user.pk),
            reason=f'User deactivated by {actor.username if actor else "system"}'
        )

    return {'id': str(user_id), 'success': True}

# ─── DYNAMIC RBAC MATRIX PERMISSIONS ─────────────────────────────────────────

@router.get('/orgs/{org_id}/tasin-settings/users/{user_id}/permissions')
def get_user_permissions_matrix(request, org_id: int, user_id: int):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id, rentflow_memberships__organization=org).first()      # only members of THIS organization: ids of other tenants' users are 404
    if not target_user:
        raise ApiError(404, 'User not found')
    if target_user.pk != actor.pk and not (is_super_admin(actor, org) or is_main_admin(actor, org)):
        raise fin.FinanceError('forbidden', 'You can only view your own permissions', status=403)

    modules_map = get_user_module_permissions_map(target_user, org)
    role = get_user_role(target_user, org)
    is_super = is_super_admin(target_user, org)
    can_edit = is_super_admin(actor, org) or (is_main_admin(actor, org) and not is_super)

    return {
        'userId': str(target_user.pk),
        'username': target_user.username,
        'name': target_user.get_full_name() or target_user.username,
        'role': role,
        'isSuperAdmin': is_super,
        'canEdit': can_edit,
        'modules': modules_map,
        'allModulesMeta': MODULE_REGISTRY
    }

@router.put('/orgs/{org_id}/tasin-settings/users/{user_id}/permissions')
def update_user_permissions_matrix(request, org_id: int, user_id: int, payload: UserPermissionsUpdateIn):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id, rentflow_memberships__organization=org).first()      # only members of THIS organization: ids of other tenants' users are 404
    if not target_user:
        raise ApiError(404, 'User not found')

    if not can_admin_manage_target_user(actor, target_user, org):
        raise ApiError(403, 'Permission denied: cannot modify permissions of this user')

    if is_super_admin(target_user, org):
        raise ApiError(400, 'Super Admin retains full system authority; module permissions cannot be restricted')

    with transaction.atomic():
        for mod_key, acts in payload.modules.items():
            if mod_key not in ALL_MODULE_KEYS:
                continue

            # Delegation check: Main Admin can only grant what they have
            if is_main_admin(actor, org) and not is_super_admin(actor, org):
                for act_name, is_set in [
                    ('view', acts.can_view),
                    ('create', acts.can_create),
                    ('edit', acts.can_edit),
                    ('delete', acts.can_delete),
                    ('export', acts.can_export),
                    ('approve', acts.can_approve)
                ]:
                    if is_set and not can_admin_grant_permission(actor, org, mod_key, act_name):
                        raise ApiError(403, f"Main Admin delegation restriction: cannot grant '{act_name}' on '{mod_key}' as you do not possess this authority")

            UserModulePermission.objects.update_or_create(
                organization=org,
                user=target_user,
                module=mod_key,
                defaults={
                    'can_view': acts.can_view,
                    'can_create': acts.can_create,
                    'can_edit': acts.can_edit,
                    'can_delete': acts.can_delete,
                    'can_export': acts.can_export,
                    'can_approve': acts.can_approve,
                }
            )

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='PERMISSIONS_UPDATED',
            target_type='User',
            target_id=str(target_user.pk),
            reason=f'Module permissions updated by {actor.username if actor else "system"}'
        )

    updated_map = get_user_module_permissions_map(target_user, org)
    return {'success': True, 'userId': str(target_user.pk), 'modules': updated_map}

# ─── WORKSPACE / MODULE ACCESS REQUEST SYSTEM ─────────────────────────────────

@router.get('/orgs/{org_id}/access-requests')
def list_access_requests(request, org_id: int, status: Optional[str] = None, my_only: bool = False, user_id: Optional[int] = None):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)

    qs = AccessRequest.objects.filter(organization=org).select_related('user', 'reviewed_by').order_by('-created_at')

    # Non-admins can only see their own requests; admins see all organization requests
    if my_only or (not is_super_admin(actor, org) and not is_main_admin(actor, org)):
        if not (is_super_admin(actor, org) or is_main_admin(actor, org)):
            user_id = None  # non-admins can only ever see their own requests
        target_u = None
        if user_id:
            target_u = get_user_model().objects.filter(pk=user_id).first()
        qs = qs.filter(user=target_u or actor)

    if status and status != 'All':
        qs = qs.filter(status=status)

    out = []
    for r in qs[:200]:
        profile = getattr(r.user, 'tasin_profile', None)
        out.append({
            'id': r.id,
            'userId': str(r.user.pk),
            'user_id': r.user.pk,
            'username': r.user.username,
            'userName': r.user.get_full_name() or r.user.username,
            'user_name': r.user.get_full_name() or r.user.username,
            'user_email': r.user.email or '',
            'department': profile.department if profile else 'Operations',
            'designation': profile.designation if profile else 'Staff',
            'employeeId': profile.employee_id if profile else '',
            'employee_id': profile.employee_id if profile else '',
            'requestedModule': r.requested_module,
            'requested_module': r.requested_module,
            'module': r.requested_module,
            'canView': r.can_view,
            'can_view': r.can_view,
            'canCreate': r.can_create,
            'can_create': r.can_create,
            'canEdit': r.can_edit,
            'can_edit': r.can_edit,
            'canDelete': r.can_delete,
            'can_delete': r.can_delete,
            'canExport': r.can_export,
            'can_export': r.can_export,
            'canApprove': r.can_approve,
            'can_approve': r.can_approve,
            'reason': r.reason or '',
            'status': r.status,
            'reviewedBy': r.reviewed_by.get_full_name() or r.reviewed_by.username if r.reviewed_by else None,
            'reviewed_by': r.reviewed_by.get_full_name() or r.reviewed_by.username if r.reviewed_by else None,
            'reviewedAt': r.reviewed_at.isoformat() if r.reviewed_at else None,
            'reviewed_at': r.reviewed_at.isoformat() if r.reviewed_at else None,
            'rejectionReason': r.rejection_reason or '',
            'rejection_reason': r.rejection_reason or '',
            'createdAt': r.created_at.isoformat() if r.created_at else '',
            'created_at': r.created_at.isoformat() if r.created_at else ''
        })
    return out

@router.get('/orgs/{org_id}/access-requests/summary')
def get_access_requests_summary(request, org_id: int):
    org = _get_org(request, org_id)
    qs = AccessRequest.objects.filter(organization=org)
    return {
        'total': qs.count(),
        'pending': qs.filter(status='Pending').count(),
        'approved': qs.filter(status='Approved').count(),
        'rejected': qs.filter(status='Rejected').count(),
    }

@router.get('/orgs/{org_id}/access-requests/{request_id}/review')
def get_access_request_review_details(request, org_id: int, request_id: int):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    is_sa = is_super_admin(actor, org)
    is_ma = is_main_admin(actor, org)
    if not is_sa and not is_ma:
        raise ApiError(403, 'Permission denied: only administrators can review access requests')

    req = AccessRequest.objects.filter(organization=org, pk=request_id).select_related('user', 'reviewed_by').first()
    if not req:
        raise ApiError(404, 'Access request not found')

    user = req.user
    profile = getattr(user, 'tasin_profile', None)

    # Current module permission for the requested module
    curr_mod_perm = UserModulePermission.objects.filter(organization=org, user=user, module=req.requested_module).first()
    curr_mod_dict = {
        'can_view': curr_mod_perm.can_view if curr_mod_perm else False,
        'can_create': curr_mod_perm.can_create if curr_mod_perm else False,
        'can_edit': curr_mod_perm.can_edit if curr_mod_perm else False,
        'can_delete': curr_mod_perm.can_delete if curr_mod_perm else False,
        'can_export': curr_mod_perm.can_export if curr_mod_perm else False,
        'can_approve': curr_mod_perm.can_approve if curr_mod_perm else False,
    }

    # All granted modules for this user
    granted_modules = list(UserModulePermission.objects.filter(
        organization=org, user=user, can_view=True
    ).values_list('module', flat=True))

    # Past requests history for this user
    past_requests = []
    for pr in AccessRequest.objects.filter(organization=org, user=user).exclude(pk=req.pk).order_by('-created_at')[:5]:
        past_requests.append({
            'id': pr.id,
            'module': pr.requested_module,
            'status': pr.status,
            'reason': pr.reason,
            'createdAt': pr.created_at.isoformat() if pr.created_at else '',
            'reviewedBy': pr.reviewed_by.username if pr.reviewed_by else None,
            'rejectionReason': pr.rejection_reason
        })

    return {
        'id': req.id,
        'userId': str(user.pk),
        'user_id': user.pk,
        'username': user.username,
        'name': user.get_full_name() or user.username,
        'user_name': user.get_full_name() or user.username,
        'email': user.email,
        'user_email': user.email,
        'phone': profile.phone if profile else '',
        'designation': profile.designation if profile else 'Staff',
        'department': profile.department if profile else 'Operations',
        'employeeId': profile.employee_id if profile else '',
        'employee_id': profile.employee_id if profile else '',
        'requestedModule': req.requested_module,
        'requested_module': req.requested_module,
        'module': req.requested_module,
        'canView': req.can_view,
        'can_view': req.can_view,
        'canCreate': req.can_create,
        'can_create': req.can_create,
        'canEdit': req.can_edit,
        'can_edit': req.can_edit,
        'canDelete': req.can_delete,
        'can_delete': req.can_delete,
        'canExport': req.can_export,
        'can_export': req.can_export,
        'canApprove': req.can_approve,
        'can_approve': req.can_approve,
        'reason': req.reason,
        'status': req.status,
        'createdAt': req.created_at.isoformat() if req.created_at else '',
        'created_at': req.created_at.isoformat() if req.created_at else '',
        'reviewedBy': req.reviewed_by.get_full_name() or req.reviewed_by.username if req.reviewed_by else None,
        'reviewed_by': req.reviewed_by.get_full_name() or req.reviewed_by.username if req.reviewed_by else None,
        'reviewedAt': req.reviewed_at.isoformat() if req.reviewed_at else None,
        'reviewed_at': req.reviewed_at.isoformat() if req.reviewed_at else None,
        'rejectionReason': req.rejection_reason or '',
        'rejection_reason': req.rejection_reason or '',
        'currentModulePermissions': curr_mod_dict,
        'current_module_permissions': curr_mod_dict,
        'currentGrantedModules': granted_modules,
        'current_granted_modules': granted_modules,
        'pastRequests': past_requests,
        'past_requests': past_requests
    }

@router.post('/orgs/{org_id}/access-requests')
def create_access_request(request, org_id: int, payload: AccessRequestCreateIn):
    org = _get_org(request, org_id)
    User = get_user_model()
    target_user = None

    target_user = _resolve_actor(request, org)  # a request is always made by (and for) the signed-in user

    if not target_user:
        raise ApiError(401, 'Authentication required to submit access request')

    if payload.module not in ALL_MODULE_KEYS:
        raise ApiError(400, f"Invalid module '{payload.module}'. Must be one of the 15 system modules")

    existing = AccessRequest.objects.filter(
        organization=org,
        user=target_user,
        requested_module=payload.module,
        status='Pending'
    ).first()
    if existing:
        raise ApiError(400, f"You already have a pending access request for '{payload.module}' submitted on {existing.created_at.strftime('%Y-%m-%d')}")

    req = AccessRequest.objects.create(
        organization=org,
        user=target_user,
        requested_module=payload.module,
        can_view=payload.can_view,
        can_create=payload.can_create,
        can_edit=payload.can_edit,
        can_delete=payload.can_delete,
        can_export=payload.can_export,
        can_approve=payload.can_approve,
        reason=payload.reason.strip()
    )

    SystemAlert.objects.create(
        organization=org,
        alert_id=f"ALT-REQ-{req.id}",
        alert_type='custom',
        severity='info',
        title=f"Access Request: {target_user.username} -> {payload.module}",
        detail=f"User {target_user.get_full_name() or target_user.username} requested access to {payload.module}. Reason: {payload.reason}",
        date=date.today()
    )

    AuditEvent.objects.create(
        organization=org,
        actor=target_user if target_user.is_authenticated else None,
        action='ACCESS_REQUEST_SUBMITTED',
        target_type='AccessRequest',
        target_id=str(req.id),
        after={'module': payload.module, 'reason': payload.reason},
        reason=f'Submitted access request for {payload.module}'
    )

    return {
        'id': req.id,
        'status': 'Pending',
        'module': payload.module,
        'message': f"Access request for '{payload.module}' submitted successfully and queued for administrator review.",
        'success': True
    }

@router.post('/orgs/{org_id}/access-requests/{request_id}/approve')
def approve_access_request(request, org_id: int, request_id: int, payload: Optional[AccessRequestApproveIn] = None):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)

    is_sa = is_super_admin(actor, org)
    is_ma = is_main_admin(actor, org)

    if not is_sa and not is_ma:
        raise ApiError(403, 'Permission denied: only Super Admin or Main Admin can approve requests')

    with transaction.atomic():
        # Row lock for concurrency safety across multiple administrators
        req = AccessRequest.objects.select_for_update().filter(organization=org, pk=request_id).first()
        if not req:
            raise ApiError(404, 'Access request not found')

        if req.status != 'Pending':
            reviewer_name = req.reviewed_by.username if req.reviewed_by else 'another administrator'
            raise ApiError(400, f'Cannot approve request: request has already been processed with status {req.status} by {reviewer_name}')

        v = payload.can_view if payload and payload.can_view is not None else req.can_view
        c = payload.can_create if payload and payload.can_create is not None else req.can_create
        e = payload.can_edit if payload and payload.can_edit is not None else req.can_edit
        d = payload.can_delete if payload and payload.can_delete is not None else req.can_delete
        exp = payload.can_export if payload and payload.can_export is not None else req.can_export
        appr = payload.can_approve if payload and payload.can_approve is not None else req.can_approve

        _require_delegable(actor, org, {req.requested_module: {'view': v, 'create': c, 'edit': e, 'delete': d, 'export': exp, 'approve': appr}})
        if not is_sa and req.user_id == actor.pk:
            raise ApiError(403, 'You cannot approve your own access request')

        UserModulePermission.objects.update_or_create(
            organization=org,
            user=req.user,
            module=req.requested_module,
            defaults={
                'can_view': v,
                'can_create': c,
                'can_edit': e,
                'can_delete': d,
                'can_export': exp,
                'can_approve': appr,
            }
        )

        req.status = 'Approved'
        req.can_view = v
        req.can_create = c
        req.can_edit = e
        req.can_delete = d
        req.can_export = exp
        req.can_approve = appr
        req.reviewed_by = actor if actor and actor.is_authenticated else None
        req.reviewed_at = timezone.now()
        req.save()

        SystemAlert.objects.create(
            organization=org,
            alert_id=f"ALT-APP-{req.id}",
            alert_type='custom',
            severity='info',
            title=f"Access Request Approved: {req.requested_module}",
            detail=f"Your request for access to {req.requested_module} was approved by {actor.username if actor else 'Administrator'}.",
            date=date.today()
        )

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='ACCESS_REQUEST_APPROVED',
            target_type='AccessRequest',
            target_id=str(req.id),
            after={'status': 'Approved', 'module': req.requested_module, 'view': v, 'create': c, 'edit': e, 'delete': d, 'export': exp, 'approve': appr},
            reason=f'Approved access to {req.requested_module} for {req.user.username}'
        )

    return {
        'id': req.id,
        'status': 'Approved',
        'module': req.requested_module,
        'user': req.user.username,
        'success': True
    }

@router.post('/orgs/{org_id}/access-requests/{request_id}/reject')
def reject_access_request(request, org_id: int, request_id: int, payload: AccessRequestRejectIn):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)

    is_sa = is_super_admin(actor, org)
    is_ma = is_main_admin(actor, org)

    if not is_sa and not is_ma:
        raise ApiError(403, 'Permission denied: only Super Admin or Main Admin can reject requests')

    with transaction.atomic():
        # Row lock for concurrency safety across multiple administrators
        req = AccessRequest.objects.select_for_update().filter(organization=org, pk=request_id).first()
        if not req:
            raise ApiError(404, 'Access request not found')

        if req.status != 'Pending':
            reviewer_name = req.reviewed_by.username if req.reviewed_by else 'another administrator'
            raise ApiError(400, f'Cannot reject request: request has already been processed with status {req.status} by {reviewer_name}')

        req.status = 'Rejected'
        req.rejection_reason = payload.rejection_reason.strip() or 'Request declined by administrator'
        req.reviewed_by = actor if actor and actor.is_authenticated else None
        req.reviewed_at = timezone.now()
        req.save()

        SystemAlert.objects.create(
            organization=org,
            alert_id=f"ALT-REJ-{req.id}",
            alert_type='custom',
            severity='warning',
            title=f"Access Request Declined: {req.requested_module}",
            detail=f"Your request for {req.requested_module} was declined: {req.rejection_reason}",
            date=date.today()
        )

        AuditEvent.objects.create(
            organization=org,
            actor=actor if actor and actor.is_authenticated else None,
            action='ACCESS_REQUEST_REJECTED',
            target_type='AccessRequest',
            target_id=str(req.id),
            after={'status': 'Rejected', 'reason': req.rejection_reason},
            reason=f'Rejected access to {req.requested_module} for {req.user.username}'
        )

    return {
        'id': req.id,
        'status': 'Rejected',
        'module': req.requested_module,
        'user': req.user.username,
        'success': True
    }

# ─── MODULE 14: ADVANCED REPORTING ENDPOINTS ──────────────────────────────────

@router.get('/orgs/{org_id}/tasin-reports/vehicle-profitability')
def report_vehicle_profitability(request, org_id: int, start_date: Optional[str] = None, end_date: Optional[str] = None):
    org = _get_org(request, org_id)
    sd = datetime.strptime(start_date, '%Y-%m-%d').date() if start_date else None
    ed = datetime.strptime(end_date, '%Y-%m-%d').date() if end_date else None
    return calculate_vehicle_profitability(org, sd, ed)

@router.get('/orgs/{org_id}/tasin-reports/document-expiries')
def report_document_expiries(request, org_id: int, filter: Optional[str] = None):
    org = _get_org(request, org_id)
    return get_document_expiries_report(org, filter)

@router.get('/orgs/{org_id}/tasin-reports/account-ledger')
def report_account_ledger(request, org_id: int, account_id: Optional[int] = None, start_date: Optional[str] = None, end_date: Optional[str] = None):
    org = _get_org(request, org_id)
    sd = datetime.strptime(start_date, '%Y-%m-%d').date() if start_date else None
    ed = datetime.strptime(end_date, '%Y-%m-%d').date() if end_date else None
    return get_account_ledger_report(org, account_id, sd, ed)

# ─── RBAC: PERMISSION VERIFICATION ENDPOINT ───────────────────────────────────

@router.get('/orgs/{org_id}/rbac/permissions')
def get_my_permissions(request, org_id: int, user_id: Optional[int] = None):
    org = _get_org(request, org_id)
    actor = _resolve_actor(request, org)
    target_user = None
    if user_id and user_id != actor.pk:
        if not (is_super_admin(actor, org) or is_main_admin(actor, org)):
            raise fin.FinanceError('forbidden', 'You can only view your own permissions', status=403)
        target_user = get_user_model().objects.filter(pk=user_id, rentflow_memberships__organization=org).first()
        if not target_user:
            raise ApiError(404, 'User not found')
    return get_user_permissions_payload(target_user or actor, org)

# ─── MODULE 04: DRIVER ATTENDANCE REGISTER ────────────────────────────────────

@router.get('/orgs/{org_id}/driver-attendance')
def list_driver_attendance(request, org_id: int, year: Optional[int] = None, month: Optional[int] = None):
    org = _get_org(request, org_id)
    today = date.today()
    y = year or today.year
    m = month or today.month
    return get_driver_attendance_register(org, y, m)

@router.post('/orgs/{org_id}/driver-attendance')
def record_attendance(request, org_id: int, payload: AttendanceIn):
    org = _get_org(request, org_id)
    driver = Party.objects.filter(pk=payload.driver_id, organization=org, kind=Party.Kind.DRIVER).first()
    if not driver:
        raise ApiError(404, 'Driver not found')
    if payload.duty_id and not Duty.objects.filter(pk=payload.duty_id, organization=org).exists():
        raise ApiError(404, 'Duty not found')
    start, end = trips.interval(payload.started_at, payload.ended_at, payload.date)
    att, created = DriverAttendance.objects.update_or_create(
        organization=org,
        driver=driver,
        date=payload.date,
        defaults={
            **({'started_at': start, 'ended_at': end} if 'started_at' in payload.model_fields_set else {}),
            'status': payload.status,
            **({'duty_id': payload.duty_id} if 'duty_id' in payload.model_fields_set else {}),
            'notes': payload.notes or ''
        }
    )
    return {'id': str(att.pk), 'driver': driver.name, 'date': att.date.isoformat(), 'status': att.status, 'success': True}

# ─── MODULE 06: TRIP DISPATCH VIA SMS / WHATSAPP ─────────────────────────────

@router.post('/orgs/{org_id}/duties/{duty_id}/dispatch')
def dispatch_duty(request, org_id: int, duty_id: int, payload: DispatchIn):
    org = _get_org(request, org_id)
    duty = Duty.objects.filter(pk=duty_id, organization=org).first()
    if not duty:
        raise ApiError(404, 'Duty not found')
    channel = {'sms': 'SMS', 'whatsapp': 'WhatsApp'}.get(payload.channel.strip().lower())
    if not channel:
        raise ApiError(422, 'Channel must be SMS or WhatsApp')
    return dispatch_duty_trip_sheet(duty, channel, payload.notes)

@router.get('/orgs/{org_id}/duties/{duty_id}/dispatches')
def get_duty_dispatches(request, org_id: int, duty_id: int):
    org = _get_org(request, org_id)
    if not Duty.objects.filter(pk=duty_id, organization=org).exists():
        raise ApiError(404, 'Duty not found')
    qs = TripDispatch.objects.filter(duty_id=duty_id, duty__organization=org).order_by('-sent_at')
    return [{
        'id': str(d.pk),
        'channel': d.channel,
        'driverPhone': d.driver_phone,
        'status': d.status,
        'sentAt': d.sent_at.isoformat(),
        'providerId': d.provider_id,
        'payload': d.dispatch_payload
    } for d in qs]

# ─── MODULE 08: SPARE PARTS INVENTORY ─────────────────────────────────────────

@router.get('/orgs/{org_id}/spare-parts')
def list_spare_parts(request, org_id: int):
    org = _get_org(request, org_id)
    qs = SparePart.objects.filter(organization=org).order_by('name')
    return [{
        'id': str(p.pk),
        'partCode': p.part_code,
        'name': p.name,
        'category': p.category,
        'unit': p.unit,
        'quantity': float(p.quantity),
        'costPerUnit': float(p.cost_per_unit),
        'supplier': p.supplier,
        'lowStockThreshold': float(p.low_stock_threshold),
        'isLowStock': p.quantity <= p.low_stock_threshold,
        'notes': p.notes
    } for p in qs]

@router.post('/orgs/{org_id}/spare-parts')
@transaction.atomic
def create_or_update_spare_part(request, org_id: int, payload: SparePartIn):
    from ..rbac import has_module_action
    org = Organization.objects.select_for_update().get(pk=org_id)
    if not payload.name.strip() or not payload.part_code.strip():
        raise fin.FinanceError('invalid_item', 'Part code and name are required')
    if payload.quantity < 0 or payload.cost_per_unit < 0 or payload.low_stock_threshold < 0:
        raise fin.FinanceError('invalid_amount', 'Stock, price and reorder level cannot be negative')
    code = payload.part_code.strip()
    existing = SparePart.objects.select_for_update().filter(organization=org, part_code__iexact=code).first()
    if existing:
        if 'expected_quantity' in payload.model_fields_set and payload.expected_quantity is None:
            trips.fail('This part number is already in use.', 409)
        if not has_module_action(request.user, org, 'maintenance', 'edit'):
            trips.fail('Inventory edit permission required.', 403)
        if payload.expected_quantity is not None and existing.quantity != payload.expected_quantity:
            trips.fail('Stock changed. Refresh the inventory before editing.', 409)
        code = existing.part_code
    elif payload.expected_quantity is not None:
        trips.fail('The inventory item no longer exists.', 404)
    p, created = SparePart.objects.update_or_create(
        organization=org,
        part_code=code,
        defaults={
            'name': payload.name.strip(),
            'category': payload.category,
            'unit': payload.unit,
            'quantity': payload.quantity,
            'cost_per_unit': payload.cost_per_unit,
            'supplier': payload.supplier or '',
            'low_stock_threshold': payload.low_stock_threshold,
            **({'notes': payload.notes or ''} if 'notes' in payload.model_fields_set else {}),
        }
    )
    return {'id': str(p.pk), 'partCode': p.part_code, 'name': p.name, 'quantity': float(p.quantity), 'success': True}

@router.post('/orgs/{org_id}/spare-parts/{part_id}/consume')
def consume_spare_part(request, org_id: int, part_id: int, payload: PartConsumeIn):
    org = _get_org(request, org_id)
    if payload.quantity <= 0:
        raise fin.FinanceError('invalid_amount', 'Quantity must be more than zero')
    with transaction.atomic():
        part = SparePart.objects.select_for_update().filter(pk=part_id, organization=org).first()
        if not part:
            raise ApiError(404, 'Spare part not found')
        mnt = MaintenanceRecord.objects.select_for_update().filter(pk=payload.maintenance_id, organization=org).first()
        if not mnt:
            raise ApiError(404, 'Maintenance record not found')
        if payload.quantity > part.quantity:
            raise fin.FinanceError('not_enough_stock', f'Only {part.quantity} {part.unit} of {part.name} in stock')
        part.quantity -= payload.quantity
        part.save()
        total_c = fin.money(payload.quantity * part.cost_per_unit) if part.cost_per_unit else D(0)
        c = PartConsumption.objects.create(maintenance_record=mnt, spare_part=part, quantity=payload.quantity, unit_cost=part.cost_per_unit,
                                           total_cost=total_c, date=payload.date or date.today())
        mnt.parts_cost += total_c
        mnt.total_cost += total_c
        mnt.save()
    return {'id': str(c.pk), 'remainingStock': float(part.quantity), 'costAdded': float(total_c), 'success': True}

# ─── MODULE 11: DEBTOR FOLLOW-UP MANAGEMENT ───────────────────────────────────

@router.get('/orgs/{org_id}/due-followups')
def list_due_followups(request, org_id: int, party_id: Optional[int] = None, status: Optional[str] = None):
    org = _get_org(request, org_id)
    qs = DueFollowUp.objects.filter(organization=org).select_related('party')
    if party_id:
        qs = qs.filter(party_id=party_id)
    if status and status != 'all':
        qs = qs.filter(status=status)
    return [{
        'id': str(f.pk),
        'partyId': str(f.party_id),
        'partyName': f.party.name,
        'partyType': f.party_type,
        'followUpDate': f.follow_up_date.isoformat(),
        'contactMethod': f.contact_method,
        'notes': f.notes,
        'nextFollowUpDate': f.next_follow_up_date.isoformat() if f.next_follow_up_date else None,
        'status': f.status,
        'responsibleStaff': f.responsible_staff
    } for f in qs]

@router.post('/orgs/{org_id}/due-followups')
def create_due_followup(request, org_id: int, payload: DueFollowUpIn):
    org = _get_org(request, org_id)
    party = Party.objects.filter(pk=payload.party_id, organization=org).first()
    if not party:
        raise ApiError(404, 'Party not found')
    f = DueFollowUp.objects.create(
        organization=org,
        party=party,
        party_type=payload.party_type,
        follow_up_date=payload.follow_up_date,
        contact_method=payload.contact_method,
        notes=payload.notes,
        next_follow_up_date=payload.next_follow_up_date,
        responsible_staff=payload.responsible_staff or '',
        status=payload.status
    )
    return {'id': str(f.pk), 'success': True}

@router.patch('/orgs/{org_id}/due-followups/{followup_id}')
def update_due_followup_status(request, org_id: int, followup_id: int, status: str):
    org = _get_org(request, org_id)
    f = DueFollowUp.objects.filter(pk=followup_id, organization=org).first()
    if not f:
        raise ApiError(404, 'Follow-up not found')
    if status not in ('Pending', 'Completed', 'Overdue'):
        raise ApiError(422, 'Status must be Pending, Completed or Overdue')
    f.status = status
    f.save()
    return {'id': str(f.pk), 'status': f.status, 'success': True}

# ─── MODULE 14: CUSTOM REMINDERS & TO-DOS ────────────────────────────────────

@router.get('/orgs/{org_id}/custom-reminders')
def list_custom_reminders(request, org_id: int):
    org = _get_org(request, org_id)
    qs = CustomReminder.objects.filter(organization=org).order_by('reminder_date')
    return [{
        'id': str(r.pk),
        'title': r.title,
        'reminderDate': r.reminder_date.isoformat(),
        'reminderTime': r.reminder_time,
        'description': r.description,
        'relatedEntityType': r.related_entity_type,
        'relatedEntityId': r.related_entity_id,
        'assignedStaff': r.assigned_staff,
        'status': r.status
    } for r in qs]

@router.post('/orgs/{org_id}/custom-reminders')
def create_custom_reminder(request, org_id: int, payload: CustomReminderIn):
    org = _get_org(request, org_id)
    r = CustomReminder.objects.create(
        organization=org,
        title=payload.title,
        reminder_date=payload.reminder_date,
        reminder_time=payload.reminder_time,
        description=payload.description or '',
        related_entity_type=payload.related_entity_type,
        related_entity_id=payload.related_entity_id or '',
        assigned_staff=payload.assigned_staff or '',
        status=payload.status
    )
    return {'id': str(r.pk), 'title': r.title, 'success': True}

@router.patch('/orgs/{org_id}/custom-reminders/{reminder_id}')
def update_custom_reminder(request, org_id: int, reminder_id: int, status: str):
    org = _get_org(request, org_id)
    r = CustomReminder.objects.filter(pk=reminder_id, organization=org).first()
    if not r: raise ApiError(404, 'Reminder not found')
    r.status = status
    r.save()
    return {'id': str(r.pk), 'status': r.status, 'success': True}

@router.delete('/orgs/{org_id}/custom-reminders/{reminder_id}')
def delete_custom_reminder(request, org_id: int, reminder_id: int):
    org = _get_org(request, org_id)
    CustomReminder.objects.filter(pk=reminder_id, organization=org).delete()
    return {'success': True}

# ─── MODULE 09: AGREEMENT RENEWAL WORKFLOW ───────────────────────────────────

@router.post('/orgs/{org_id}/agreements/{agreement_id}/renew')
def renew_agreement_endpoint(request, org_id: int, agreement_id: int, payload: RenewAgreementIn):
    org = _get_org(request, org_id)
    agreement = TasinAgreement.objects.filter(pk=agreement_id, organization=org).first()
    if not agreement:
        raise ApiError(404, 'Agreement not found')
    return renew_agreement_service(agreement, payload.new_start_date, payload.new_end_date, payload.new_monthly_rent, _resolve_actor(request, org))

# ─── MODULE 10: BANK RECONCILIATION ──────────────────────────────────────────

@router.post('/orgs/{org_id}/bank-reconciliation/match')
def match_bank_statement(request, org_id: int, payload: BankReconIn):
    org = _get_org(request, org_id)
    rows_data = [r.dict() for r in payload.rows]
    return reconcile_bank_statement(org, payload.account_id, rows_data)

# ─── MODULE 13: AD-HOC CUSTOM REPORT BUILDER ─────────────────────────────────

@router.post('/orgs/{org_id}/custom-report-builder')
def custom_report_builder_endpoint(request, org_id: int, payload: CustomReportIn):
    org = _get_org(request, org_id)
    return build_custom_report(org, payload.module, payload.fields, payload.start_date, payload.end_date, payload.status_filter)

# ─── MODULE 15: SECURE DATABASE BACKUP GENERATION ────────────────────────────

@router.get('/orgs/{org_id}/backup/download')
def download_database_backup(request, org_id: int):
    import json
    org = _get_org(request, org_id)
    from ..services.backup import export_organization
    # a full copy of the business data: Super Admin only
    if not is_super_admin(_resolve_actor(request, org), org):
        raise fin.FinanceError('forbidden', 'Only a Super Admin may download a backup', status=403)
    data = export_organization(org)
    audit(org, _resolve_actor(request, org), 'backup.download', 'organization', org.pk, after={'records': data['recordCount']})
    backup_json = json.dumps(data)
    from django.http import HttpResponse
    resp = HttpResponse(backup_json, content_type='application/json')
    filename = f"tasin_backup_{org.pk}_{date.today().isoformat()}.json"
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp

# ─── DOCUMENT UPLOADS & FILE STORAGE ─────────────────────────────────────────

PRIVATE_ENTITY_TYPES = {'owner', 'driver', 'vehicle', 'client', 'maintenance', 'expense', 'transaction', 'agreement', 'company'}
ALLOWED_UPLOADS = {  # mime -> (extension, leading magic bytes)
    'application/pdf': ('pdf', (b'%PDF',)),
    'image/png': ('png', (b'\x89PNG',)),
    'image/jpeg': ('jpg', (b'\xff\xd8\xff',)),
}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


@router.post('/orgs/{org_id}/private-documents/upload')
def upload_private_document(request, org_id: int, payload: DocumentUploadIn):
    """Secure private upload: entity type allow-list, size cap, mime + magic-byte check, server-generated file name (no client path)."""
    import base64
    import os
    import uuid
    from django.conf import settings
    org = _get_org(request, org_id)
    entity_type = payload.entity_type.strip().lower()
    if entity_type not in PRIVATE_ENTITY_TYPES:
        raise fin.FinanceError('invalid_entity', 'Unsupported document target')
    if payload.mime_type not in ALLOWED_UPLOADS:
        raise fin.FinanceError('invalid_file_type', 'Only PDF, PNG and JPG files are allowed')
    if len(payload.file_base64) > int(MAX_UPLOAD_BYTES * 1.4):
        raise fin.FinanceError('file_too_large', 'File is larger than 5 MB', status=413)
    try:
        file_bytes = base64.b64decode(payload.file_base64, validate=True)
    except Exception:
        raise fin.FinanceError('invalid_file', 'Invalid file content')
    ext, magics = ALLOWED_UPLOADS[payload.mime_type]
    if not file_bytes or len(file_bytes) > MAX_UPLOAD_BYTES or not any(file_bytes.startswith(m) for m in magics):
        raise fin.FinanceError('invalid_file', 'File content does not match its type, or is empty / too large')
    media_root = getattr(settings, 'PRIVATE_MEDIA_ROOT', os.path.join(settings.BASE_DIR, 'private_media'))
    org_dir = os.path.join(media_root, f'org_{org.pk}', entity_type)
    os.makedirs(org_dir, exist_ok=True)
    stored = f'{uuid.uuid4().hex}.{ext}'
    file_path = os.path.join(org_dir, stored)
    with open(file_path, 'wb') as f:
        f.write(file_bytes)
    display_name = os.path.basename(payload.file_name.replace('\\', '/'))[:200] or stored
    doc = PrivateDocument.objects.create(
        organization=org, entity_type=entity_type, entity_id=str(payload.entity_id)[:64], document_type=payload.document_type[:60],
        file_name=display_name, file_path=os.path.relpath(file_path, settings.BASE_DIR), file_size=len(file_bytes), mime_type=payload.mime_type,
        uploaded_by=_resolve_actor(request, org).get_username())
    return {'id': str(doc.pk), 'fileName': doc.file_name, 'documentType': doc.document_type, 'fileSize': doc.file_size,
            'uploadedAt': doc.uploaded_at.isoformat(), 'success': True}


@router.get('/orgs/{org_id}/private-documents')
def list_private_documents(request, org_id: int, entity_type: str, entity_id: str):
    org = _get_org(request, org_id)
    qs = PrivateDocument.objects.filter(organization=org, entity_type=entity_type.lower(), entity_id=entity_id)
    return [{
        'id': str(d.pk),
        'fileName': d.file_name,
        'documentType': d.document_type,
        'fileSize': d.file_size,
        'mimeType': d.mime_type,
        'uploadedAt': d.uploaded_at.isoformat()
    } for d in qs]


@router.get('/orgs/{org_id}/private-documents/{doc_id}/download')
def download_private_document(request, org_id: int, doc_id: int):
    """Authenticated, organization-scoped download; the stored path never leaves the server."""
    import os
    from django.conf import settings
    from django.http import FileResponse
    org = _get_org(request, org_id)
    d = PrivateDocument.objects.filter(pk=doc_id, organization=org).first()
    if not d:
        raise fin.FinanceError('not_found', 'Document not found', status=404)
    root = os.path.realpath(getattr(settings, 'PRIVATE_MEDIA_ROOT', os.path.join(settings.BASE_DIR, 'private_media')))
    full = os.path.realpath(os.path.join(settings.BASE_DIR, d.file_path))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        raise fin.FinanceError('not_found', 'File not found', status=404)
    resp = FileResponse(open(full, 'rb'), content_type=d.mime_type)
    resp['Content-Disposition'] = 'attachment; filename="' + d.file_name.replace('"', '') + '"'
    resp['X-Content-Type-Options'] = 'nosniff'
    return resp
