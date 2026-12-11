from datetime import date

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .identity import exchange_years, resident_for_account
from .services import negotiable_shifts, transfer_candidates


@login_required
@require_GET
def menu(request, pk=None):
    person = resident_for_account(request.user)
    years = exchange_years(person)
    upcoming = negotiable_shifts(person, years).filter(
        active=True, resident__is_active=True, starts_at__gt=timezone.now(), requires_reconciliation=False,
    ).select_related('resident')
    context = {'tab': 'requests', 'resident_user': person, 'person': person, 'years': years}
    if pk is None:
        try:
            day = date.fromisoformat(request.GET.get('dia', ''))
        except ValueError:
            first = upcoming.filter(resident=person).order_by('starts_at').values_list('starts_at', flat=True).first()
            day = timezone.localdate(first)
        shifts = upcoming.filter(starts_at__date=day).order_by('starts_at', 'resident__first_name', 'pk')
        context.update(day=day, shifts=shifts)
    else:
        shift = get_object_or_404(upcoming, pk=pk)
        own = shift.resident_id == person.pk
        context.update(shift=shift, own=own, future_count=True, has_offered=upcoming.filter(resident=person).exists(),
                       has_requested=upcoming.exclude(resident=person).exists())
        if own and shift.category != 'regular':
            context['candidates'] = transfer_candidates(shift).order_by('first_name', 'username')
    return render(request, 'exchange_menu.html', context)
