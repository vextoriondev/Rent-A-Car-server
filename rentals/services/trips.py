"""Validation shared by duty entry, editing, dispatch and mileage."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.db.models import Q
from ..models import Party, Vehicle, Duty
from .finance import FinanceError

DHAKA = ZoneInfo('Asia/Dhaka')


def fail(message, status=422):
    raise FinanceError('invalid_trip', message, status=status)


def local(value):
    if value is None:
        return None
    return value.astimezone(DHAKA) if value.tzinfo else value.replace(tzinfo=DHAKA)


def stamp(value):
    return local(value).isoformat(timespec='minutes') if value else ''


def interval(start, end, day=None):
    start, end = local(start), local(end)
    if start and day and day != start.date():
        fail('Start date must match the record date in Dhaka.')
    if end and (not start or end < start):
        fail('End must be on or after the start.')
    return start, end


def day_time(day, clock):
    try:
        return datetime.combine(day, time.fromisoformat(clock), DHAKA)
    except ValueError:
        fail('Enter a valid time.')


def linked(org, kind, key):
    if not key:
        return None
    if not str(key).isdigit():
        fail('Invalid selection.')
    qs = Vehicle.objects if kind == 'vehicle' else Party.objects.filter(kind=kind)
    obj = qs.filter(organization=org, pk=int(key)).first()
    if not obj:
        fail('Selected record is unavailable.', 404)
    return obj


def check_conflicts(d):
    if d.status not in ('Scheduled', 'Running'):
        return
    resources = Q(vehicle_reg__iexact=d.vehicle_reg)
    if d.driver_id:
        resources |= Q(driver_id=d.driver_id)
    elif d.driver_phone:
        resources |= Q(driver_phone=d.driver_phone)
    if d.vehicle_id:
        resources |= Q(vehicle_id=d.vehicle_id)
    start = local(d.started_at) or datetime.combine(d.date, time.min, DHAKA)
    end = local(d.ended_at) or datetime.combine(d.date + timedelta(days=1), time.min, DHAKA)
    others = Duty.objects.filter(resources, organization=d.organization, status__in=['Scheduled', 'Running']).exclude(pk=d.pk)
    for other in others.filter(date__lte=end.date()).filter(Q(date__gte=start.date()) | Q(ended_at__gt=start)):
        a = local(other.started_at) or datetime.combine(other.date, time.min, DHAKA)
        b = local(other.ended_at) or datetime.combine(other.date + timedelta(days=1), time.min, DHAKA)
        if a < end and b > start:
            fail(f'Booking overlaps duty {other.duty_id}.', 409)


def assign(d, p):
    org = d.organization
    def identity():
        return (d.client_id, d.vehicle_id, d.driver_id, d.owner_id, d.vehicle_reg, d.driver_name, d.driver_phone)

    old = identity()
    legacy_end = d.end_time if d.pk and not d.ended_at else ''
    # Legacy requests can omit a link. An explicit empty ID switches to an external participant.
    for key in ('client_id', 'vehicle_id', 'driver_id', 'owner_id', 'owner_name', 'owner_phone',
                'driver_phone', 'customer_address', 'customer_contact'):
        if d.pk and key not in p.model_fields_set:
            setattr(p, key, getattr(d, key) or '')
    client = linked(org, 'customer', p.client_id)
    vehicle = linked(org, 'vehicle', p.vehicle_id)
    driver = linked(org, 'driver', p.driver_id)
    owner = (d.owner if d.pk and d.vehicle_id == vehicle.pk else vehicle.owner) if vehicle else linked(org, 'owner', p.owner_id)
    if vehicle and p.owner_id and str(p.owner_id) != str(owner.pk if owner else ''):
        fail('The owner must match the registered vehicle.')
    if not client or d.client_id != client.pk:
        d.client_name = client.name if client else p.client_name.strip()
        d.customer_type = getattr(getattr(client, 'detail', None), 'client_type', 'Company') if client else 'Walk-in'
    if not vehicle or d.vehicle_id != vehicle.pk:
        d.vehicle_reg = vehicle.registration if vehicle else p.vehicle_reg.strip()
    if not driver or d.driver_id != driver.pk:
        d.driver_name = driver.name if driver else p.driver_name.strip()
        d.driver_phone = driver.phone if driver else p.driver_phone.strip()
    if not owner or d.owner_id != owner.pk:
        d.owner_name = owner.name if owner else p.owner_name.strip()
        d.owner_phone = owner.phone if owner else p.owner_phone.strip()
    d.client, d.vehicle, d.driver, d.owner = client, vehicle, driver, owner
    d.customer_address = p.customer_address.strip()
    d.customer_contact = p.customer_contact.strip() or (client.phone if client else '')
    if not all((d.client_name, d.vehicle_reg, d.driver_name, p.destination.strip(), p.pickup_location.strip())):
        fail('Customer, registration, driver, pickup and destination are required.')
    if p.started_at and not d.customer_contact:
        fail('Enter a customer contact number.')
    if d.pk and d.mileage.exists() and old != identity():
        fail('This duty already has mileage. Its participants are locked.', 409)
    start = p.started_at or day_time(p.date, p.start_time)
    end = p.ended_at or (day_time(p.date, p.end_time) if p.end_time else None)
    d.started_at, d.ended_at = interval(start, end, p.date)
    if d.pk and d.mileage.filter(Q(started_at__lt=d.started_at) | (Q(ended_at__gt=d.ended_at) if d.ended_at else Q())).exists():
        fail('The dates must include all recorded trips.')
    d.date = p.date
    d.start_time = d.started_at.strftime('%H:%M')
    d.end_time = d.ended_at.strftime('%H:%M') if d.ended_at else legacy_end
    d.duty_type = p.duty_type
    d.pickup_location, d.destination, d.description = p.pickup_location.strip(), p.destination.strip(), p.description.strip()
    for key in ('agreed_rent','fuel_cost','overtime_charge','driver_allowance','additional_charge','discount'):
        amount = getattr(p, key)
        if amount < 0:
            fail('Amounts cannot be negative.')
        setattr(d, key, amount)
    d.total_amount = d.agreed_rent + d.fuel_cost + d.overtime_charge + d.driver_allowance + d.additional_charge - d.discount
    if d.total_amount < 0:
        fail('Discount exceeds the duty total.')
    check_conflicts(d)
    d.save()
