"""Office personnel, supplier directory and statements backed by the existing ledgers."""

from collections import Counter
from datetime import date as Date, datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone
from ninja import Field, Router, Schema, Header

from ..models import (
    Organization,
    OfficeProfile,
    EmploymentChange,
    OfficeAttendance,
    LeaveType,
    LeaveRequest,
    Party,
    Garage,
    MaintenanceRecord,
    Attachment,
    FinancialAccount,
    AccountTransaction,
)
from ..rbac import has_module_action
from ..services import counterparties as book, finance as fin, finnotify
from ..services.audit import audit
from ..services.files import attachments
from ..services.counterparties import require, MODULE, PAIRS
from .tasin_auth import authorize_org, tasin_auth
from typing import Literal

router = Router(auth=tasin_auth)
BASE = '/orgs/{org_id}/office'
Kind = Literal['employee', 'supplier', 'owner', 'driver', 'client', 'garage']
Side = Literal['payable', 'receivable', 'other_payable', 'other_receivable']


class Opening(Schema):
    side: Side
    date: Date
    amount: Decimal
    purpose: str = Field(max_length=160)
    reference: str = Field(max_length=120)
    notes: str = Field('', max_length=1000)


class Entry(Opening):
    action: Literal[
        'opening',
        'increase',
        'decrease',
        'salary',
        'advance',
        'recover',
        'bonus',
        'allowance',
        'overtime',
        'deduction',
        'pay',
        'collect',
        'custom_payment',
        'custom_receipt',
        'refund_sent',
        'refund_received',
    ]
    period: str = ''
    recovery: Decimal = Decimal(0)
    account_id: int | None = None
    vehicle_id: int | None = None
    method: Literal['Cash', 'Bank Transfer', 'Mobile Banking'] = 'Cash'


class Profile(Schema):
    name: str = Field(max_length=180)
    phone: str = Field(max_length=32)
    email: str = Field('', max_length=254)
    address: str = Field('', max_length=1000)
    designation: str = Field('', max_length=100)
    department: str = Field('', max_length=100)
    joining_date: Date | None = None
    active: bool = True
    monthly_salary: Decimal | None = None
    emergency_contact: str = Field('', max_length=160)
    openings: list[Opening] = Field(default_factory=list, max_length=50)


class Attendance(Schema):
    date: Date
    status: Literal['Present', 'Absent', 'Late', 'Half-day', 'Leave', 'Holiday']
    check_in: datetime | None = None
    check_out: datetime | None = None


class AttendanceBatch(Attendance):
    employees: list[int] = Field(min_length=1)


class Policy(Schema):
    name: str = Field(max_length=80)
    entitlement: int | None = Field(None, ge=0, le=100000)
    start: Date | None = None
    end: Date | None = None


class Application(Schema):
    category_id: int
    dates: list[Date] = Field(min_length=1, max_length=366)
    reason: str = Field(max_length=500)


class Reason(Schema):
    reason: str = Field(max_length=500)


class Decision(Reason):
    status: Literal['Approved', 'Rejected']


def access(request, org_id, kind, action='view'):
    org = Organization.objects.get(pk=org_id)
    authorize_org(request.user, org, MODULE[kind], 'view')
    if action != 'view':
        authorize_org(request.user, org, MODULE[kind], action)
    return org


def rights(user, org, kind):
    return {
        k: has_module_action(user, org, MODULE[kind], k)
        for k in ('create', 'edit', 'approve', 'export', 'delete')
    }


def openings(org, user, kind, obj, lines):
    if lines:
        authorize_org(user, org, MODULE[kind], 'approve')
    return [
        book.post(
            org,
            kind,
            obj.pk,
            user,
            Entry(**line.model_dump(), action='opening'),
            f'initial:{kind}:{obj.pk}:{i}',
        )['entryId']
        for i, line in enumerate(lines)
    ]


def record(profile, payroll):
    party = profile.party
    data = dict(
        id=party.pk,
        code=profile.code,
        name=party.name,
        phone=party.phone,
        email=party.email,
        address=profile.address,
        active=profile.active,
        department=profile.department,
        designation=profile.designation,
        joining_date=profile.joining_date.isoformat() if profile.joining_date else None,
        emergency_contact=profile.emergency_contact,
    )
    if payroll:
        data['monthly_salary'] = fin.S(profile.monthly_salary)
    return data


def staff(org, pk, lock=False):
    qs = OfficeProfile.objects.select_related('party').filter(
        organization=org, party__organization=org, party__kind='employee'
    )
    if lock:
        qs = qs.select_for_update()
    result = qs.filter(party_id=pk).first()
    require(result, 'Employee not found.', 404)
    return result


def save_profile(org, user, kind, data, profile=None):
    name, phone, email = data.name.strip(), data.phone.strip(), data.email.strip()
    require(name and phone, 'Name and phone are required.')
    require(not email or finnotify.valid_email(email), 'Enter a valid email.')
    if kind == 'employee':
        require(data.joining_date, 'Enter a joining date.')
        if data.monthly_salary is not None:
            authorize_org(user, org, 'employees', 'approve')
            require(data.monthly_salary < 10**10, 'Salary too large.')
    party_kind = 'vendor' if kind == 'supplier' else 'employee'
    others = Party.directory.filter(organization=org, kind=party_kind).exclude(
        pk=profile.party_id if profile else None
    )
    require(
        not others.filter(name__iexact=name, phone=phone).exists(), 'This person is already registered.', 409
    )
    party = profile.party if profile else Party(organization=org, kind=party_kind, created_by=user)
    party.name, party.email, party.phone = name, email, phone
    party.save()
    if not profile:
        prefix = 'EMP' if kind == 'employee' else 'SUP'
        profile = OfficeProfile(organization=org, party=party, code=f'{prefix}-{party.pk:04d}')
    for field in ('address', 'designation', 'department', 'emergency_contact'):
        setattr(profile, field, getattr(data, field).strip())
    profile.joining_date, profile.active = data.joining_date, data.active
    if kind == 'employee' and data.monthly_salary is not None:
        profile.monthly_salary = fin.money(data.monthly_salary, allow_zero=True)
    profile.save()
    EmploymentChange.objects.create(profile=profile, actor=user, snapshot=record(profile, True))
    audit(org, user, 'directory.save', kind, party.pk)
    return party


@router.post(BASE + '/directory/{kind}')
@transaction.atomic
def register(request, org_id: int, kind: Literal['employee', 'supplier'], payload: Profile):
    org = access(request, org_id, kind, 'create')
    Organization.objects.select_for_update().get(pk=org.pk)
    obj = save_profile(org, request.user, kind, payload)
    return {'id': obj.pk, 'entryIds': openings(org, request.user, kind, obj, payload.openings)}


@router.put(BASE + '/directory/{kind}/{pk}')
@transaction.atomic
def edit(request, org_id: int, kind: Literal['employee', 'supplier'], pk: int, payload: Profile):
    org = access(request, org_id, kind, 'edit')
    Organization.objects.select_for_update().get(pk=org.pk)
    obj = book.target(org, kind, pk, True)
    require(not payload.openings, 'Use the financial history to add further balances.')
    save_profile(org, request.user, kind, payload, obj.office)
    return {'id': pk}


def local_time(value):
    return timezone.localtime(value).isoformat() if value else None


def day_row(row):
    return dict(
        id=row.pk,
        date=row.date.isoformat(),
        status=row.status,
        check_in=local_time(row.check_in),
        check_out=local_time(row.check_out),
        employee=row.profile.party_id,
    )


def leave_row(row):
    return dict(
        id=row.pk,
        employee=row.profile.party_id,
        category=row.category.name,
        category_id=row.category_id,
        dates=row.dates,
        reason=row.reason,
        status=row.status,
        decision=row.decision,
        created=local_time(row.created_at),
        decided=local_time(row.decided_at),
    )


@router.get(BASE + '/directory/{kind}')
def directory(
    request, org_id: int, kind: Literal['employee', 'supplier'], month: str = '', day: Date | None = None
):
    org = access(request, org_id, kind)
    perm = rights(request.user, org, kind)
    payroll = kind != 'employee' or perm['approve']
    today = timezone.localdate()
    day = day or today
    period = fin.month_key(month or today)
    first, last = fin.month_bounds(period)
    qs = (
        OfficeProfile.objects.filter(
            organization=org,
            party__kind='employee' if kind == 'employee' else 'vendor',
            party__organization=org,
        )
        .select_related('party')
        .order_by('party__name')
    )
    photos = attachments.profile_map(org, 'party')
    items, register, leaves, types = [], [], [], []
    if kind == 'employee':
        rows = (
            OfficeAttendance.objects.filter(profile__in=qs)
            .filter(Q(date__range=(first, last)) | Q(date=day))
            .select_related('profile')
        )
        register = [day_row(r) for r in rows.order_by('-date')]
        leaves = [
            leave_row(r)
            for r in LeaveRequest.objects.filter(profile__in=qs)
            .select_related('category', 'profile')
            .order_by('-id')
        ]
        types = list(
            LeaveType.objects.filter(organization=org).values('id', 'name', 'start', 'end', 'entitlement')
        )
    totals = {}
    if payroll:
        for r in (
            fin.E.objects.filter(organization=org, party_id__in=qs.values('party_id'))
            .values('party_id', 'account')
            .annotate(
                total=Sum('delta'),
                posted=Sum('delta', filter=Q(period=period, entry_type='accrual', reversed_by__isnull=True)),
                paid=Sum(
                    'transaction__amount',
                    filter=Q(
                        period=period,
                        source_type='office_pay',
                        entry_type='payment',
                        reversed_by__isnull=True,
                    ),
                ),
            )
        ):
            totals[(r['party_id'], r['account'])] = r
    statuses = {d['employee']: d['status'] for d in register if d['date'] == day.isoformat()}
    for p in qs:
        data = record(p, payroll)
        data.update(photos.get(p.party_id, {}))
        data['attendance'] = statuses.get(p.party_id, 'Unmarked')
        if payroll:
            pay, owing = [totals.get((p.party_id, a), {}) for a in PAIRS[kind]]
            data.update(
                payable=fin.S(pay.get('total') or 0),
                receivable=fin.S(owing.get('total') or 0),
                posted=fin.S(pay.get('posted') or 0),
                paid=fin.S(pay.get('paid') or 0),
            )
        items.append(data)
    return dict(items=items, rights=perm, attendance=register, leaves=leaves, types=types, month=period)


@router.put(BASE + '/attendance/{pk}')
@transaction.atomic
def attendance(request, org_id: int, pk: int, payload: Attendance):
    org = access(request, org_id, 'employee', 'edit')
    return save_attendance(request, org, pk, payload)


@router.put(BASE + '/attendance-batch')
@transaction.atomic
def bulk_attendance(request, org_id: int, payload: AttendanceBatch):
    org = access(request, org_id, 'employee', 'edit')
    ids = sorted(set(payload.employees))
    require(len(ids) == len(payload.employees), 'Select each employee only once.')
    return [save_attendance(request, org, pk, payload, new_only=True) for pk in ids]


def save_attendance(request, org, pk, payload, new_only=False):
    p = staff(org, pk, True)
    if new_only:
        require(p.active, 'Choose active employees for bulk attendance.')
        require(
            not OfficeAttendance.objects.filter(profile=p, date=payload.date).exists(),
            'Attendance already recorded. Refresh and edit that day individually.',
            409,
        )
    require(payload.date >= p.joining_date, 'Attendance cannot precede joining.')
    require(not payload.check_out or payload.check_in, 'Enter check-in first.')

    def localized(value):
        return timezone.make_aware(value) if value and timezone.is_naive(value) else value

    start, end = localized(payload.check_in), localized(payload.check_out)
    if start:
        require(
            timezone.localtime(start).date() == payload.date and (not end or end >= start),
            'Check the shift dates and times.',
        )
        require(
            payload.status in ('Present', 'Late', 'Half-day'),
            'This attendance status cannot have shift times.',
        )
    if payload.status != 'Leave':
        require(
            not any(
                payload.date.isoformat() in r.dates
                for r in p.leaves.filter(status='Approved', start__lte=payload.date, end__gte=payload.date)
            ),
            'Approved leave exists for this day.',
            409,
        )
    day, _ = OfficeAttendance.objects.update_or_create(
        profile=p,
        date=payload.date,
        defaults=dict(status=payload.status, check_in=start, check_out=end, actor=request.user),
    )
    audit(org, request.user, 'employee.attendance', 'employee', pk, after=day_row(day))
    return day_row(day)


@router.post(BASE + '/leave-types')
@transaction.atomic
def configure(request, org_id: int, payload: Policy):
    org = access(request, org_id, 'employee', 'approve')
    Organization.objects.select_for_update().get(pk=org.pk)
    name = payload.name.strip()
    require(name, 'Enter a leave type.')
    if payload.entitlement is not None or payload.start or payload.end:
        require(
            payload.start and payload.end and payload.start <= payload.end, 'Enter the entitlement period.'
        )
    rule = LeaveType.objects.filter(organization=org, name__iexact=name).first()
    if rule:
        for req in rule.leaverequest_set.exclude(status='Rejected'):
            require(
                not payload.start or payload.start <= req.start <= req.end <= payload.end,
                'Use a new type for a new entitlement period.',
            )
        if payload.entitlement is not None:
            used = Counter()
            for req in rule.leaverequest_set.filter(status='Approved'):
                used[req.profile_id] += len(req.dates)
            require(
                max(used.values(), default=0) <= payload.entitlement,
                'Approved leave exceeds the proposed entitlement.',
            )
    else:
        rule = LeaveType(organization=org, name=name)
    rule.start, rule.end, rule.entitlement = payload.start, payload.end, payload.entitlement
    rule.save()
    audit(org, request.user, 'leave.configure', 'leave_type', rule.pk)
    return {'id': rule.pk}


@router.post(BASE + '/leave/{pk}')
@transaction.atomic
def apply_leave(request, org_id: int, pk: int, payload: Application):
    org = access(request, org_id, 'employee', 'create')
    p = staff(org, pk, True)
    rule = LeaveType.objects.select_for_update().filter(organization=org, pk=payload.category_id).first()
    require(rule and payload.reason.strip(), 'Select a leave type and enter a reason.')
    days = sorted(set(payload.dates))
    require(
        days[0] >= p.joining_date and (not rule.start or rule.start <= days[0] <= days[-1] <= rule.end),
        'Check the selected dates.',
    )
    dates = [day.isoformat() for day in days]
    require(
        not any(set(r.dates).intersection(dates) for r in p.leaves.exclude(status='Rejected')),
        'A request already covers one of these dates.',
        409,
    )
    r = LeaveRequest.objects.create(
        profile=p,
        category=rule,
        start=days[0],
        end=days[-1],
        dates=dates,
        reason=payload.reason.strip(),
        requested_by=request.user,
    )
    return leave_row(r)


@router.post(BASE + '/leave/{pk}/decision')
@transaction.atomic
def decide(request, org_id: int, pk: int, payload: Decision):
    org = access(request, org_id, 'employee', 'approve')
    row = (
        LeaveRequest.objects.select_for_update()
        .filter(pk=pk, profile__organization=org, category__organization=org)
        .first()
    )
    require(row, 'Leave request not found.', 404)
    require(row.status == 'Pending', 'Request already decided.', 409)
    p = staff(org, row.profile.party_id, True)
    rule = LeaveType.objects.select_for_update().get(pk=row.category_id)
    if payload.status == 'Approved':
        used = sum(len(r.dates) for r in p.leaves.filter(category=rule, status='Approved'))
        require(
            rule.entitlement is None or used + len(row.dates) <= rule.entitlement,
            'Leave entitlement exceeded.',
            409,
        )
        require(
            not p.attendance.filter(date__in=row.dates).exclude(status='Leave').exists(),
            'Review the conflicting attendance record before approval.',
            409,
        )
        for day in row.dates:
            OfficeAttendance.objects.get_or_create(
                profile=p, date=day, defaults=dict(status='Leave', actor=request.user)
            )
    row.status, row.decision, row.decided_by, row.decided_at = (
        payload.status,
        payload.reason.strip(),
        request.user,
        timezone.now(),
    )
    row.save()
    audit(org, request.user, 'leave.decide', 'leave_request', pk, after={'status': row.status})
    return leave_row(row)


@router.post(BASE + '/{kind}/{pk}/entries')
def post_entry(
    request,
    org_id: int,
    kind: Kind,
    pk: int,
    payload: Entry,
    idem: str = Header(..., alias='Idempotency-Key'),
):
    org = access(request, org_id, kind, 'approve')
    return book.post(org, kind, pk, request.user, payload, idem)


@router.post(BASE + '/{kind}/{pk}/entries/{entry_id}/reverse')
def reverse_entry(request, org_id: int, kind: Kind, pk: int, entry_id: int, payload: Reason):
    org = access(request, org_id, kind, 'approve')
    return {'id': book.reverse(org, kind, pk, request.user, entry_id, payload.reason)}


@router.get(BASE + '/{kind}/{pk}/statement')
def statement(request, org_id: int, kind: Kind, pk: int):
    org = access(request, org_id, kind)
    obj = book.target(org, kind, pk)
    perm = rights(request.user, org, kind)
    garage = kind == 'garage'
    payroll = kind != 'employee' or perm['approve']
    history, jobs, changes = [], [], []
    running = {}
    if payroll:
        rows = (
            obj.ledger_entries.filter(organization=org)
            .order_by('date', 'id')
            .select_related('vehicle', 'transaction', 'reversed_by')
            .prefetch_related('evidence')
        )
        # Older garage payments only have the existing transaction key.
        old_keys = {
            f'gpay-txn:{r.pk}' for r in rows if garage and r.entry_type == 'payment' and not r.transaction_id
        }
        old_cash = {
            t.idempotency_key: t
            for t in AccountTransaction.objects.filter(organization=org, idempotency_key__in=old_keys)
        }
        for r in rows:
            acct = r.side if garage else r.account
            running[acct] = running.get(acct, 0) + r.delta
            key = r.unique_key or ''
            reverse = (
                (key.startswith('book:') and key.count(':') == 1)
                or key.startswith('opening:')
                or (garage and key.startswith('gpay:') and r.entry_type == 'payment')
            )
            cash = r.transaction or old_cash.get(f'gpay-txn:{r.pk}')
            history.append(
                dict(
                    id=r.pk,
                    date=r.date,
                    account=acct,
                    delta=fin.S(r.delta),
                    balance=fin.S(running[acct]),
                    type=r.entry_type,
                    description=r.description,
                    reference=r.reference,
                    method=r.payment_method,
                    period=getattr(r, 'period', ''),
                    source=getattr(r, 'source_type', ''),
                    vehicle=r.vehicle.registration if r.vehicle else '',
                    amount=fin.S(cash.amount) if cash else None,
                    transaction=cash.transaction_id if cash else '',
                    evidence=[str(a.pk) for a in r.evidence.all() if a.organization_id == org.pk],
                    job=getattr(r, 'maintenance_id', None),
                    reversed=hasattr(r, 'reversed_by'),
                    canReverse=perm['approve'] and reverse and not hasattr(r, 'reversed_by'),
                )
            )
    if garage:
        info = dict(
            id=obj.pk,
            code=obj.garage_id,
            name=obj.name,
            phone=obj.mobile,
            email=obj.email,
            address=obj.address,
            mechanic=obj.mechanic,
            contact_person=obj.contact_person,
            active=obj.status == 'Active',
        )
        work = (
            MaintenanceRecord.objects.filter(organization=org, garage=obj)
            .prefetch_related('consumptions__spare_part')
            .order_by('-date', '-pk')
        )
        for job in work:
            jobs.append(
                dict(
                    id=job.pk,
                    number=job.maintenance_id,
                    date=job.date,
                    vehicle=job.vehicle_reg,
                    vehicleId=job.vehicle_id,
                    mechanic=job.mechanic,
                    service=job.custom_purpose or job.service_type,
                    description=job.problem_description,
                    parts=job.parts_details,
                    items=[
                        *job.items,
                        *[
                            dict(
                                name=c.spare_part.name,
                                kind='Stock',
                                quantity=str(c.quantity),
                                rate=fin.S(c.unit_cost),
                            )
                            for c in job.consumptions.all()
                            if c.spare_part.organization_id == org.pk
                        ],
                    ],
                    status=job.status,
                    cost=fin.S(job.total_cost),
                    labour=fin.S(job.labour_cost),
                    partsCost=fin.S(job.parts_cost),
                )
            )
    elif kind in ('employee', 'supplier'):
        info = record(obj.office, payroll)
        info.update(attachments.profile_map(org, 'party').get(obj.pk, {}))
        for c in obj.office.changes.select_related('actor').order_by('-pk'):
            snap = dict(c.snapshot)
            if not payroll:
                snap.pop('monthly_salary', None)
            changes.append(
                dict(
                    at=local_time(c.recorded_at), actor=c.actor.get_username() if c.actor else '', values=snap
                )
            )
    else:
        info = dict(id=obj.pk, name=obj.name, email=obj.email, phone=obj.phone, code=kind.title())
    docs = attachments.list_for(org, kind, pk, include_sensitive=perm['edit'])
    if garage:
        files = Attachment.objects.filter(organization=org, maintenance__in=work).select_related(
            'uploaded_by'
        )
        if not perm['edit']:
            files = files.exclude(category__in=attachments.SENSITIVE_CATEGORIES)
        docs.extend(dict(attachments.to_dict(a), job=a.maintenance_id) for a in files)
    accounts = (
        list(
            FinancialAccount.objects.filter(organization=org, is_active=True).values(
                'id', 'name', 'account_type'
            )
        )
        if perm['approve']
        else []
    )
    return dict(
        info=info,
        history=history,
        changes=changes,
        documents=docs,
        jobs=jobs,
        rights=perm,
        accounts=accounts,
        balances={acct: fin.S(v) for acct, v in running.items()},
        payable=fin.S(running.get(PAIRS[kind][0], 0)) if payroll else None,
        receivable=fin.S(running.get(PAIRS[kind][1], 0)) if payroll else None,
    )
