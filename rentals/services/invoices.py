"""Customer invoices. An invoice groups customer-side obligations; it posts nothing (receivables are already in the ledger).
Only issued/void is stored. paid / partially_paid / overdue are derived from the allocations on the invoiced obligations."""
from datetime import date, timedelta
from decimal import Decimal
from django.db import transaction
from django.db.models import Q
from ..i18n import word
from ..models import Allocation, Invoice, InvoiceLine, InvoiceSequence, Obligation, Period
from .audit import audit
from .helpers import ZERO, DomainError, replay, remember, total

def _billable(org,period):
    """Customer-side obligations of the period that are not already on a live invoice (carry_out lines are never invoiced)."""
    taken=InvoiceLine.objects.filter(invoice__state=Invoice.State.ISSUED).values('obligation_id')
    return Obligation.objects.filter(period=period,party__kind='customer').exclude(kind='carry_out').exclude(pk__in=taken).select_related('party').order_by('pk')

def preview_invoice(org,period_id):
    period=Period.objects.select_related('agreement__customer').get(pk=period_id,organization=org)
    if not period.agreement_id:raise DomainError('invoices_belong_to_a_vehicle_agreement')
    lines=[{'obligation_id':o.pk,'kind':o.kind,'description':word('kind',o.kind),'amount':o.amount} for o in _billable(org,period)]
    return {'period_id':period.pk,'party_id':period.agreement.customer_id,'lines':lines,'total':sum((l['amount'] for l in lines),ZERO)}

def invoice_summary(invoice,today=None):
    today=today or date.today()
    cents=Decimal('0.01')
    amount=total(invoice.lines,'amount').quantize(cents)
    paid=total(Allocation.objects.filter(obligation__in=invoice.lines.values('obligation_id'))).quantize(cents)
    outstanding=amount-paid
    if invoice.state==Invoice.State.VOID:status='void'
    elif outstanding<=0:status='paid'
    elif invoice.due_date<today:status='overdue'
    elif paid>0:status='partially_paid'
    else:status='issued'
    return {'amount':amount,'paid':paid,'outstanding':outstanding,'status':status,'bill_state':None if status=='void' else 'paid' if outstanding<=0 else 'owed_to_us'}  # unpaid customer invoice = money owed to the operator (M13b)

@transaction.atomic
def issue_invoice(org,user,data,key):
    """Issue one invoice for a period's customer obligations (all open ones, or the given obligation_ids). Idempotent per key."""
    existing=replay(org,'invoice',key,data,Invoice)
    if existing:return existing
    period=Period.objects.select_for_update(of=('self',)).select_related('agreement__customer').get(pk=data['period_id'],organization=org)
    if not period.agreement_id:raise DomainError('invoices_belong_to_a_vehicle_agreement')
    available={o.pk:o for o in _billable(org,period).select_for_update()}
    wanted=data.get('obligation_ids') or list(available)
    if not wanted:raise DomainError('nothing_to_invoice_for_this_period')
    if len(set(wanted))!=len(wanted) or any(i not in available for i in wanted):raise DomainError('an_obligation_is_unavailable_already_invoiced_or')
    amount=sum((available[i].amount for i in wanted),ZERO)
    if amount<=0:raise DomainError('invoice_total_must_be_positive')
    seq,_=InvoiceSequence.objects.select_for_update().get_or_create(organization=org)
    seq.last_number+=1;seq.save(update_fields=['last_number'])
    issue=data.get('issue_date') or date.today()
    invoice=Invoice.objects.create(organization=org,number=f'INV-{issue.year}-{seq.last_number:05d}',party=period.agreement.customer,agreement=period.agreement,period=period,issue_date=issue,due_date=data.get('due_date') or issue+timedelta(days=15),created_by=user)
    if invoice.due_date<invoice.issue_date:raise DomainError('due_date_precedes_issue_date')
    InvoiceLine.objects.bulk_create([InvoiceLine(invoice=invoice,obligation=available[i],description=available[i].get_kind_display(),amount=available[i].amount) for i in wanted])
    remember(org,'invoice',key,data,invoice)
    audit(org,user,'invoice.issue','invoice',invoice.pk,after={'number':invoice.number,'amount':amount,'period_id':period.pk,'obligation_ids':wanted})
    from .fin_events import posting
    posting(org, f'billing:{invoice.pk}', 'invoice_raised', 'billing', f'Invoice {invoice.number} issued',
            amount, user, invoice.party, on_date=issue)
    return invoice

@transaction.atomic
def void_invoice(org,user,invoice_id,reason):
    invoice=Invoice.objects.select_for_update().get(pk=invoice_id,organization=org)
    if not reason.strip():raise DomainError('a_reason_is_required')
    if invoice.state==Invoice.State.VOID:return invoice
    if invoice_summary(invoice)['paid']>0:raise DomainError('payments_are_allocated_to_this_invoice_reverse')
    invoice.state=Invoice.State.VOID;invoice.void_reason=reason.strip()[:240];invoice.save(update_fields=['state','void_reason'])
    audit(org,user,'invoice.void','invoice',invoice.pk,before={'state':'issued'},after={'state':'void'},reason=reason)
    from .fin_events import posting
    posting(org, f'billing-void:{invoice.pk}', 'reversal', 'billing', f'Invoice {invoice.number} cancelled',
            total(invoice.lines, 'amount'), user, invoice.party, original=f'billing:{invoice.pk}')
    return invoice
