"""Private in-app notices for requests; no email or external delivery."""
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Allocation, Exchange, Notification, Shift


REMINDER_INTERVAL = timedelta(hours=24)
REQUEST_LINK = '/?tab=requests&box=received'


def _request_type(proposal):
    if proposal._meta.model_name=='bundleexchange':return 'bundle'
    return 'exchange' if isinstance(proposal, Exchange) else 'allocation'


def _keys(proposal):
    suffix = f'{_request_type(proposal)}:{proposal.pk}'
    return f'request:{suffix}', f'reminder:{suffix}'


def _is_pending_valid(proposal, now):
    if (proposal.status != 'pending' or proposal.proposer_id == proposal.recipient_id
            or not proposal.proposer.is_active or not proposal.recipient.is_active):
        return False
    # Reuse the same ownership, timing and overlap rules as confirmation.
    from .services import validate_allocation, validate_pair, validate_transfer
    try:
        if _request_type(proposal)=='bundle':
            from .bundle_exchanges import review_pending_bundle
            review_pending_bundle(proposal,now=now)
        elif isinstance(proposal, Exchange) and proposal.is_transfer:
            validate_transfer(proposal.offered, proposal.giver, proposal.taker, now=now)
        elif isinstance(proposal, Exchange):
            validate_pair(proposal.offered, proposal.requested, proposal.proposer, proposal.recipient, now=now)
        else:
            from .rotation_links import validate_continuation
            validate_continuation(proposal)
            if not proposal.parent_id:
                recipient_id = validate_allocation(proposal.proposer, proposal.mine, proposal.theirs, now=now)
                if recipient_id != proposal.recipient_id:
                    return False
    except ValidationError:
        return False
    return True


def _payload(proposal, now):
    return {
        'request_type': _request_type(proposal),
        'request_id': proposal.pk,
        'status': 'pending',
        'notified_at': now.isoformat(),
    }


def _message(proposal):
    proposer = proposal.proposer.get_full_name() or proposal.proposer.username
    if _request_type(proposal)=='bundle':
        snapshot=proposal.snapshot
        return (f'{proposer} propôs uma troca direta de atividades: '
                f'{len(snapshot.get("offered",[]))} atividade(s) por {len(snapshot.get("requested",[]))} atividade(s). '
                'Confira as atividades, os horários e a carga horária das duas pessoas antes de aceitar ou recusar.')
    if isinstance(proposal, Exchange) and proposal.is_transfer:
        return (f'{proposer} propôs o repasse do plantão de {timezone.localtime(proposal.offered.starts_at):%d/%m às %H:%M}. '
                f'Quem passa: {proposal.giver.get_full_name() or proposal.giver.username}. '
                f'Quem assume: {proposal.taker.get_full_name() or proposal.taker.username}.')
    if isinstance(proposal, Exchange):
        offered = proposal.offered
        requested = proposal.requested
        return (
            f'{proposer} propôs uma troca: '
            f'{timezone.localtime(offered.starts_at):%d/%m/%Y %H:%M} · {offered.sector} '
            f'por {timezone.localtime(requested.starts_at):%d/%m/%Y %H:%M} · {requested.sector}. '
            'Confira a proposta para aceitar ou recusar.'
        )
    if proposal.extra_rows:
        extra = ', '.join(f'{owner.get_full_name() or owner.username} em {row.display_sector}' for row, owner in proposal.extra_rows)
        return (f'{proposer} enviou uma proposta para {timezone.localdate(proposal.mine.starts_at):%d/%m}. '
                f'Continuação das atividades: {extra}. Confira os horários antes de aceitar.')
    return (
        f'{proposer} propôs dividir as atividades de '
        f'{timezone.localtime(proposal.mine.starts_at):%d/%m/%Y}: '
        f'{proposal.mine.sector} e {proposal.theirs.sector}. '
        'Confira a proposta para aceitar ou recusar.'
    )


@transaction.atomic
def notify_request_created(proposal, now=None):
    """Return (notice, created), always addressed to the resident identity."""
    now = now or timezone.now()
    if not _is_pending_valid(proposal, now):
        return None, False
    return _request_notice(proposal, now)


def _request_link(proposal):
    if _request_type(proposal)=='bundle':
        return f'/trocas/combinadas/{proposal.pk}/'
    return REQUEST_LINK


def _request_notice(proposal, now):
    key, _ = _keys(proposal)
    return Notification.objects.get_or_create(
        dedup_key=key,
        defaults={
            'resident_id': proposal.recipient_id,
            'kind': 'request',
            'title': 'Nova proposta direta de troca' if _request_type(proposal)=='bundle' else 'Novo repasse de plantão' if isinstance(proposal, Exchange) and proposal.is_transfer else 'Nova solicitação de troca' if isinstance(proposal, Exchange) else 'Nova proposta de divisão',
            'message': _message(proposal),
            'payload': _payload(proposal, now),
            'link': _request_link(proposal),
        },
    )


@transaction.atomic
def close_request_notifications(proposal, now=None):
    """Retain request history while removing obsolete unread prompts."""
    now = now or timezone.now()
    count = 0
    for notice in Notification.objects.select_for_update().filter(dedup_key__in=_keys(proposal)):
        payload = dict(notice.payload)
        payload['status'] = proposal.status if proposal.status != 'pending' else 'closed'
        fields = ['payload']
        notice.payload = payload
        if notice.read_at is None:
            notice.read_at = now
            fields.append('read_at')
            count += 1
        notice.save(update_fields=fields)
    return count


def _timestamp(value, fallback):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if timezone.is_aware(parsed) else fallback
    except (TypeError, ValueError):
        return fallback


@transaction.atomic
def refresh_request_notifications(now=None):
    """Create missing notices and reuse one daily reminder per pending request.

    Each request has at most two rows: the original notice and its latest
    reminder. An older request first receives only its original notice; its
    reminder starts 24 hours after that notice, avoiding a double alert.
    """
    now = now or timezone.now()
    counts = {'requests': 0, 'reminders': 0, 'closed': 0}
    valid_keys = set()
    exchanges = Exchange.objects.filter(Q(requested__isnull=True) | Q(requested__starts_at__gt=now), status='pending', offered__starts_at__gt=now).select_related('proposer', 'recipient', 'offered', 'requested')
    allocations = Allocation.objects.filter(Q(parent__isnull=False) | Q(mine__starts_at__gt=now, theirs__starts_at__gt=now), status='pending').select_related('proposer', 'recipient', 'mine', 'theirs').prefetch_related('mine__residents', 'theirs__residents')
    from .models import BundleExchange
    bundles=BundleExchange.objects.filter(status='pending').select_related('proposer','recipient').prefetch_related('items__shift')
    for proposals in [exchanges, allocations, bundles]:
        for proposal in proposals:
            if not _is_pending_valid(proposal, now):
                if _request_type(proposal)=='bundle':
                    proposal.status='cancelled';proposal.resolved_at=now
                    proposal.save(update_fields=['status','resolved_at'])
                    counts['closed']+=close_request_notifications(proposal,now=now)
                continue
            initial_key, reminder_key = _keys(proposal)
            valid_keys.update([initial_key, reminder_key])
            notice, created = _request_notice(proposal, now)
            if created:
                counts['requests'] += 1
                continue
            if notice is None:
                continue
            first_notice_at = _timestamp(notice.payload.get('notified_at'), notice.created_at)
            if now < max(proposal.created_at, first_notice_at) + REMINDER_INTERVAL:
                continue
            reminder = Notification.objects.select_for_update().filter(dedup_key=reminder_key).first()
            if reminder:
                last_reminded = _timestamp(reminder.payload.get('last_reminded_at'), reminder.created_at)
                if now < last_reminded + REMINDER_INTERVAL:
                    continue
                reminder.message = _message(proposal)
                reminder.payload = {**_payload(proposal, now), 'last_reminded_at': now.isoformat()}
                reminder.read_at = None
                reminder.save(update_fields=['message', 'payload', 'read_at'])
            else:
                _, reminder_created = Notification.objects.get_or_create(
                    dedup_key=reminder_key,
                    defaults={
                        'resident_id': proposal.recipient_id,
                        'kind': 'reminder',
                        'title': 'Solicitação aguardando sua resposta',
                        'message': _message(proposal),
                        'payload': {**_payload(proposal, now), 'last_reminded_at': now.isoformat()},
                        'link': _request_link(proposal),
                    },
                )
                if not reminder_created:
                    continue
            counts['reminders'] += 1
    # Requests closed, expired or invalidated by a source update must stop
    # appearing as unread prompts even if no response view was used.
    stale = Notification.objects.filter(kind__in=['request', 'reminder']).exclude(dedup_key__in=valid_keys).exclude(payload__status__in=['closed', 'accepted', 'rejected', 'cancelled'])
    for notice in stale:
        if not notice.dedup_key or not notice.dedup_key.startswith(('request:exchange:', 'request:allocation:', 'reminder:exchange:', 'reminder:allocation:', 'request:bundle:', 'reminder:bundle:')):
            continue
        notice.payload = {**notice.payload, 'status': 'closed'}
        fields = ['payload']
        if notice.read_at is None:
            notice.read_at = now
            fields.append('read_at')
            counts['closed'] += 1
        notice.save(update_fields=fields)
    return counts
