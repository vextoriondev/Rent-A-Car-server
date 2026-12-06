from common import make_api
a = make_api()
print('me =', {k: v for k, v in a.me.items() if k not in ('permissions', 'modules')})
print('accounts:', [(x['name'], x['type'], x['currentBalance']) for x in a.get(a.o('/tasin-accounts'))[1]])
k = a.get(a.o('/dashboard/kpis'))[1]
print('vehicles', k['vehicles'], '| financials', {x: k['financials'][x] for x in ('totalRevenue','totalExpenses','customerReceivable','ownerPayable','cashBalance','bankBalance')})
print('parties: owners', len(a.get(a.o('/tasin-owners'))[1]), 'drivers', len(a.get(a.o('/tasin-drivers'))[1]), 'clients', len(a.get(a.o('/tasin-clients'))[1]))
