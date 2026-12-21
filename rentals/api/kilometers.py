"""Kilometer log shared by management and linked driver accounts."""
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from ninja import Router, Schema, Field
from ..models import Membership, Organization, MileageLog, PartyUser, Party, Vehicle, Duty
from ..policies import is_actor
from ..rbac import has_module_action, is_super_admin
from ..services.trips import fail, interval, stamp
from ..services.audit import audit

router = Router()


class Entry(Schema):
    driver_id: int | None = None
    vehicle_id: int | None = None
    duty_id: int | None = None
    started_at: datetime
    ended_at: datetime
    start_km: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    end_km: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    notes: str = Field('', max_length=2000)
    reset_reason: str = Field('', max_length=250)
    rate: Decimal | None = Field(None, ge=0, max_digits=10, decimal_places=2)


class Bill(Schema):
    rate: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class Access:
    def __init__(self, request, org_id, write=False):
        self.user = request.user
        orgs = Organization.objects.select_for_update() if write else Organization.objects
        org = self.org = orgs.filter(pk=org_id).first()
        member = Membership.objects.filter(organization=org, user=self.user).first()
        if not org or not self.user.is_active or not (member or is_super_admin(self.user, org)):
            fail('Workspace unavailable.', 403)
        self.mine = bool(member and member.role == 'driver')
        self.admin = not self.mine and (is_super_admin(self.user, org) or member.role == 'admin')
        if member and is_actor(member.role) and not self.mine:
            fail('Mileage access required.', 403)
        self.drivers = Party.objects.filter(organization=org, kind='driver')
        self.vehicles = Vehicle.objects.filter(organization=org)
        self.duties = Duty.objects.filter(organization=org).exclude(status='Cancelled')
        self.rows = MileageLog.objects.filter(organization=org)
        if self.mine:
            links = PartyUser.objects.filter(organization=org, user=self.user, active=True).values('party_id')
            self.drivers = self.drivers.filter(pk__in=links)
            if not self.drivers.exists():
                fail('Ask an administrator to link your driver profile.', 403)
            self.duties = self.duties.filter(driver__in=self.drivers)
            self.rows = self.rows.filter(driver__in=self.drivers)
            self.vehicles = self.vehicles.filter(Q(pk__in=self.duties.values('vehicle_id')) |
                Q(detail__assigned_driver__in=self.drivers) | Q(assigned_driver_parties__party__in=self.drivers)).distinct()
        else:
            if not self.can('view'):
                fail('Mileage access required.', 403)
            if member and member.branch_id and not self.admin:
                self.vehicles = self.vehicles.filter(branch_id=member.branch_id)
                self.duties = self.duties.filter(vehicle__in=self.vehicles)
                self.rows = self.rows.filter(vehicle__in=self.vehicles)
                self.drivers = self.drivers.filter(pk__in=self.duties.values('driver_id'))
        self.review = self.admin and self.can('approve')
        self.bill = self.review and has_module_action(self.user, org, 'accounts', 'create')

    def can(self, action):
        return not self.mine and has_module_action(self.user, self.org, 'drivers', action)

    def get(self, pk):
        row = self.rows.select_for_update().filter(pk=pk).first()
        if not row:
            fail('Trip not found.', 404)
        if row.billed_at:
            fail('This trip has already been billed.', 409)
        return row


def serialize(r, money=True):
    return dict(id=r.pk, driver=r.driver_name, driverId=r.driver_id, vehicle=r.vehicle_reg,
                vehicleId=r.vehicle_id, dutyId=r.duty_id, start=stamp(r.started_at), end=stamp(r.ended_at),
                fromKm=str(r.start_km), toKm=str(r.end_km), distance=str(r.distance), notes=r.notes,
                reset=r.reset_reason, approved=stamp(r.approved_at), billed=stamp(r.billed_at),
                rate=str(r.rate) if money and r.rate is not None else '',
                amount=str(r.billed_amount) if money and r.billed_amount is not None else '')


@router.get('/orgs/{org_id}/kilometers')
def history(request, org_id: int, start: date, end: date):
    access = Access(request, org_id)
    if start > end:
        fail('Check the report dates.')
    rows = access.rows.filter(started_at__date__range=(start, end)).order_by('started_at', 'id')
    return dict(rows=[serialize(r, not access.mine) for r in rows],
                drivers=list(access.drivers.values('id','name')),
                vehicles=list(access.vehicles.values('id','registration')),
                duties=[dict(id=d.pk, code=d.duty_id, vehicle=d.vehicle_reg, driver=d.driver_name,
                             vehicleId=d.vehicle_id, driverId=d.driver_id, start=stamp(d.started_at), end=stamp(d.ended_at))
                        for d in access.duties],
                create=access.mine or access.can('create'), edit=access.admin and access.can('edit'),
                approve=access.review, bill=access.bill, own=access.mine, export=access.mine or access.can('export'))


def record(access, data, row):
    d = access.duties.filter(pk=data.duty_id).first() if data.duty_id else None
    if data.duty_id is not None and not d:
        fail('Choose a valid duty.')
    if d and ((data.driver_id and data.driver_id != d.driver_id) or (data.vehicle_id and data.vehicle_id != d.vehicle_id)):
        fail('Participants must match the duty.')
    driver = d.driver if d else access.drivers.filter(pk=data.driver_id).first()
    vehicle = d.vehicle if d else access.vehicles.filter(pk=data.vehicle_id).first()
    if not d and (not driver or not vehicle):
        fail('Select an available driver and vehicle.')
    if any(obj and obj.organization_id != access.org.pk for obj in (driver, vehicle)):
        fail('Invalid workspace.', 403)
    start, end = interval(data.started_at, data.ended_at)
    if end <= start or data.end_km < data.start_km:
        fail('Check the trip times and odometer readings.')
    if d and (start.date() < d.date or (d.started_at and start < d.started_at) or (d.ended_at and end > d.ended_at)):
        fail('The trip must fall within the duty.')
    reg = d.vehicle_reg if d else vehicle.registration
    name = d.driver_name if d else driver.name
    other = MileageLog.objects.filter(organization=access.org).exclude(pk=row.pk)
    same = Q(vehicle_reg__iexact=reg)
    if vehicle:
        same |= Q(vehicle=vehicle)
    who = Q(driver=driver) if driver else Q(driver__isnull=True, driver_name__iexact=name)
    if other.filter(same | who, started_at__lt=end, ended_at__gt=start).exists():
        fail('The driver or vehicle already has a trip during this time.', 409)
    prev = other.filter(same, ended_at__lte=start).order_by('-ended_at').first()
    following = other.filter(same, started_at__gte=end).order_by('started_at').first()
    reset = data.reset_reason.strip()
    if reset and not access.review:
        fail('Only an authorized administrator can record an odometer reset.', 403)
    if prev and prev.end_km > data.start_km and not reset:
        fail('The last reading was higher. An administrator must document a reset.')
    if following and data.end_km > following.start_km and not following.reset_reason:
        fail('The ending reading exceeds the next trip start.')
    if access.mine and data.rate is not None:
        fail('Drivers cannot set billing rates.', 403)
    row.driver, row.vehicle, row.duty = driver, vehicle, d
    row.driver_name, row.vehicle_reg = name, reg
    row.started_at, row.ended_at = start, end
    row.start_km, row.end_km = data.start_km, data.end_km
    row.notes, row.reset_reason, row.rate = data.notes.strip(), reset, data.rate
    row.approved_at = row.approved_by = None
    row.save()
    return serialize(row)


@router.post('/orgs/{org_id}/kilometers')
@transaction.atomic
def submit(request, org_id: int, payload: Entry):
    access = Access(request, org_id, True)
    if not access.mine and not access.can('create'):
        fail('Mileage entry permission required.', 403)
    return record(access, payload, MileageLog(organization=access.org, submitted_by=request.user))


@router.put('/orgs/{org_id}/kilometers/{pk}')
@transaction.atomic
def correct(request, org_id: int, pk: int, payload: Entry):
    access = Access(request, org_id, True)
    if not access.admin or not access.can('edit'):
        fail('Administrator permission required.', 403)
    row = access.get(pk)
    before = serialize(row)
    result = record(access, payload, row)
    audit(access.org, request.user, 'mileage.correct', 'mileage', pk, before=before, after=result)
    return result


@router.post('/orgs/{org_id}/kilometers/{pk}/approve')
@transaction.atomic
def approve(request, org_id: int, pk: int):
    access = Access(request, org_id, True)
    if not access.review:
        fail('Approval permission required.', 403)
    row = access.get(pk)
    if row.approved_at:
        fail('Already approved.', 409)
    row.approved_at, row.approved_by = timezone.now(), request.user
    row.save()
    return serialize(row)


@router.post('/orgs/{org_id}/kilometers/{pk}/bill')
@transaction.atomic
def bill(request, org_id: int, pk: int, payload: Bill):
    """Freeze an authorized trip bill once. No implicit payroll or ledger entries."""
    access = Access(request, org_id, True)
    if not access.bill:
        fail('Billing permission required.', 403)
    row = access.get(pk)
    if not row.approved_at or row.distance <= 0:
        fail('Only approved positive distances are billable.')
    if row.rate is not None and row.rate != payload.rate:
        fail('Correct the rate and approve the trip again before billing.')
    row.rate = payload.rate
    row.billed_amount = (row.distance * row.rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    row.billed_at, row.billed_by = timezone.now(), request.user
    row.save()
    from ..services import fin_events
    fin_events.posting(access.org, f'km:{row.pk}', 'mileage_bill', 'drivers', 'Mileage bill',
                       row.billed_amount, request.user, row.driver, vehicle=row.vehicle_reg)
    return serialize(row)
