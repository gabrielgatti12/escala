from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .identity import resident_for_account, exchange_years
from .models import Shift
from .services import ON_CALL_CATEGORIES, propose_transfer, transfer_candidates, negotiable_shifts


@login_required
@require_GET
def duties(request):
    now = timezone.now()
    person = resident_for_account(request.user)
    years = exchange_years(person)
    active = negotiable_shifts(person, years).filter(category__in=ON_CALL_CATEGORIES, active=True)
    try:
        day = date.fromisoformat(request.GET.get('dia', ''))
    except ValueError:
        first = active.filter(requires_reconciliation=False, starts_at__gt=now).order_by('starts_at').values_list('starts_at', flat=True).first()
        day = timezone.localdate(first)
    shifts = active.filter(starts_at__date=day).select_related('resident').order_by('starts_at', 'sector', 'pk')
    return render(request, 'transfer_duties.html', {'day': day, 'shifts': shifts, 'tab': 'requests', 'now': now,
                                                   'person': resident_for_account(request.user)})


@login_required
@require_http_methods(['GET', 'POST'])
def propose(request, pk):
    person = resident_for_account(request.user)
    shift = get_object_or_404(Shift.objects.select_related('resident'), pk=pk, category__in=ON_CALL_CATEGORIES)
    if request.method == 'POST':
        try:
            proposal = propose_transfer(person, shift.pk, int(request.POST.get('giver', '')), int(request.POST.get('taker', '')))
        except ValueError:
            messages.error(request, 'Selecione o residente que vai assumir.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, 'Pedido de repasse enviado. A outra pessoa precisa confirmar.')
            if warning := proposal.schedule_warning:
                messages.warning(request, warning)
            return redirect('/?tab=requests&box=sent')
    available = shift.active and not shift.requires_reconciliation and shift.starts_at > timezone.now()
    candidates = []
    if available:
        try:
            candidates = transfer_candidates(shift).order_by('first_name', 'username')
            if person.pk != shift.resident_id:
                available = candidates.filter(pk=person.pk).exists()
        except ValidationError:
            available = False
    return render(request, 'transfer_propose.html', {'shift': shift, 'person': person, 'available': available,
                                                    'candidates': candidates, 'selected_taker': request.GET.get('colega'),
                                                    'tab': 'requests'})
