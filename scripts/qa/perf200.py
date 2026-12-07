"""Performance check with 200 vehicles in a THROW-AWAY SQLite database (never a real one).

    python scripts/qa/perf200.py <path for the scratch database that does not exist yet>

Reports response time, SQL query count and payload size of the heavy screens. SQL query count is the figure that carries over to
PostgreSQL: every query costs a network round trip there.
"""
import json
import os
import sys
import time
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
target = Path(sys.argv[1]).resolve()
if target.exists():
    sys.exit('refusing: the target database already exists')
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(USE_SQLITE='1', SQLITE_PATH=str(target), DJANGO_DEBUG='1', NOTICE_DELIVERY='off', DJANGO_SETTINGS_MODULE='config.settings',
                  DJANGO_ALLOWED_HOSTS='testserver,localhost')
import django  # noqa: E402

django.setup()
from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection, reset_queries, transaction  # noqa: E402
from django.test import Client  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

call_command('migrate', verbosity=0)
from rentals.models import (AccountTransaction, Duty, MaintenanceRecord, Membership, Organization, Party, PartyDetail,  # noqa: E402
                            RentAccrual, Vehicle, VehicleDetail)

with transaction.atomic():
    org = Organization.objects.create(name='Perf')
    user = get_user_model().objects.create_user('perf', password='perf-only-local')
    Membership.objects.create(organization=org, user=user, role='admin', is_super_admin=True)
    owners = [Party.objects.create(organization=org, kind='owner', name=f'Owner {i}') for i in range(60)]
    drivers = [Party.objects.create(organization=org, kind='driver', name=f'Driver {i}') for i in range(200)]
    for p in owners + drivers:
        PartyDetail.objects.create(party=p)
    for i in range(200):
        v = Vehicle.objects.create(organization=org, registration=f'PERF-{i:04d}', model_name='m', owner=owners[i % 60])
        VehicleDetail.objects.create(vehicle=v, monthly_rent=D(30000), assigned_driver=drivers[i])
        for m in ('2026-10', '2026-11', '2026-12'):
            RentAccrual.objects.create(organization=org, owner=v.owner, vehicle=v, period=m, amount=D(30000))
        for k in range(15):
            Duty.objects.create(organization=org, duty_id=f'D{i}-{k}', date=date(2026, 10, 1) + timedelta(days=k * 5), vehicle=v, vehicle_reg=v.registration,
                                client_name='C', driver_name='D', total_amount=D(4000), status='Completed')
        for k in range(10):
            AccountTransaction.objects.create(organization=org, transaction_id=f'T{i}-{k}', date=date(2026, 10, 1) + timedelta(days=k * 7),
                                              transaction_type='Expense', category='Fuel', vehicle_reg=v.registration, amount=D(1500))
        for k in range(3):
            MaintenanceRecord.objects.create(organization=org, maintenance_id=f'M{i}-{k}', vehicle=v, vehicle_reg=v.registration, garage_name='G',
                                             date=date(2026, 10, 3) + timedelta(days=k * 20), total_cost=D(2000), problem_description='p')

c = Client()
c.force_login(user)
o = f'/api/v1/orgs/{org.pk}'
first = Vehicle.objects.filter(organization=org).first().pk
print(f'vehicles 200 | duties {Duty.objects.count()} | transactions {AccountTransaction.objects.count()}')
print(f'{"screen":45} {"status":>6} {"ms":>7} {"queries":>8} {"KB":>7}')
for path in ('/dashboard/kpis', '/tasin-vehicles', '/tasin-owners', '/tasin-drivers', '/tasin-duties', '/tasin-transactions',
             '/tasin-reports/vehicle-profitability', f'/tasin-vehicle-search/{first}/statement', '/tasin-vehicle-search?q=PERF'):
    reset_queries()
    with CaptureQueriesContext(connection) as q:
        started = time.perf_counter()
        r = c.get(o + path)
        took = (time.perf_counter() - started) * 1000
    print(f'{path.split("/")[-1] if "statement" not in path else "vehicle statement":45} {r.status_code:>6} {took:>7.0f} {len(q):>8} {len(r.content) / 1024:>7.0f}')
