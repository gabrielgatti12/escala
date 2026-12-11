from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import Shift, Exchange
from .identity import exchange_peers, require_exchange_peer

ON_CALL_CATEGORIES=frozenset(['cinderela','night','weekend'])

def negotiable_shifts(person, years):
    peers = exchange_peers(person, years).values('pk')
    return Shift.objects.filter(Q(resident=person) | Q(resident_id__in=peers)).filter(
        Q(category='regular') | Q(category__in=ON_CALL_CATEGORIES, resident_group__in=years)
    )


def _require_active_resident_ids(*resident_ids):
    from django.contrib.auth import get_user_model
    expected=set(resident_ids)
    active=get_user_model().objects.filter(pk__in=expected,is_active=True).count()
    from .models import ResidentAccess
    suspended_login=ResidentAccess.objects.filter(resident_id__in=expected,account__is_active=False).exists()
    if None in expected or active!=len(expected) or suspended_login:
        raise ValidationError('O acesso de um dos residentes está desativado. Peça ao administrador para revisar os acessos antes de continuar.')

def exchange_group(shift):
    if shift.category not in ON_CALL_CATEGORIES:
        return shift.category
    group={'R1':'R1','R2':'R2/R3','R3':'R2/R3'}.get(shift.resident_group)
    if group is None:
        raise ValidationError('Ano do residente não definido para o plantão. Confira a planilha de origem antes de solicitar uma troca.')
    return group

def _shift_interval(shift):
    start = timezone.localtime(shift.starts_at)
    end = timezone.localtime(shift.ends_at)
    end_label = end.strftime('%H:%M' if start.date() == end.date() else '%d/%m/%Y %H:%M')
    return f'{shift.display_sector} ({start:%d/%m/%Y %H:%M}–{end_label})'


def _overlap_message(resident, incoming, *, excluded_ids=()):
    conflict = Shift.objects.filter(
        resident=resident, active=True, starts_at__lt=incoming.ends_at, ends_at__gt=incoming.starts_at,
    ).exclude(pk__in=excluded_ids).order_by('starts_at', 'pk').first()
    if conflict is not None:
        name = resident.get_full_name() or resident.username
        return f'{name} assumiria {_shift_interval(incoming)} e já está em {_shift_interval(conflict)} nesse horário.'


def validate_pair(offered, requested, proposer, recipient, now=None):
    _require_active_resident_ids(proposer.pk,recipient.pk)
    if not offered.active or not requested.active:
        raise ValidationError('Um dos plantões foi removido da planilha.')
    if offered.pk == requested.pk or proposer.pk == recipient.pk:
        raise ValidationError('Escolha um plantão de outro residente.')
    if offered.resident_id != proposer.pk or requested.resident_id != recipient.pk:
        raise ValidationError('A titularidade dos plantões mudou. Crie uma nova solicitação.')
    if offered.requires_reconciliation or requested.requires_reconciliation:
        raise ValidationError('Um dos plantões precisa de conciliação. Confira a planilha de origem e resolva a divergência antes de solicitar uma troca.')
    if (offered.category in ON_CALL_CATEGORIES) != (requested.category in ON_CALL_CATEGORIES):
        raise ValidationError('Escolha dois plantões ou dois estágios.')
    if offered.category in ON_CALL_CATEGORIES and exchange_group(offered)!=exchange_group(requested):
        raise ValidationError('Plantões de R1 só podem ser trocados entre R1. R2 e R3 podem trocar entre si.')
    if min(offered.starts_at, requested.starts_at) <= (now or timezone.now()):
        raise ValidationError('Só é possível trocar plantões futuros.')
    require_exchange_peer(proposer, recipient, slot_year=offered.resident_group if offered.category in ON_CALL_CATEGORIES else None)
    if offered.category in ON_CALL_CATEGORIES:
        return
    conflicts = []
    for resident, incoming in [(proposer, requested), (recipient, offered)]:
        message = _overlap_message(resident, incoming, excluded_ids=(offered.pk, requested.pk))
        if message:
            conflicts.append(message)
    if conflicts:
        raise ValidationError('A troca causaria conflito de horários. ' + ' '.join(conflicts))

@transaction.atomic
def propose_exchange(user, offered_id, requested_id):
    # Lock in deterministic order; SQLite serializes writes and PostgreSQL locks rows.
    shifts = {s.pk:s for s in Shift.objects.select_for_update().filter(pk__in=[offered_id,requested_id]).order_by('pk')}
    if offered_id not in shifts or requested_id not in shifts:
        raise ValidationError('Plantão não encontrado.')
    offered, requested = shifts[offered_id], shifts[requested_id]
    validate_pair(offered,requested,user,requested.resident)
    if Exchange.objects.filter(offered=offered,requested=requested,status='pending').exists():
        raise ValidationError('Já existe uma solicitação pendente para esta troca.')
    exchange=Exchange.objects.create(offered=offered,requested=requested,proposer=user,recipient=requested.resident)
    from .reminders import notify_request_created
    notify_request_created(exchange)
    return exchange

def transfer_candidates(shift):
    groups = ['R1'] if exchange_group(shift) == 'R1' else ['R2', 'R3']
    return exchange_peers(shift.resident).filter(roster_group__in=groups)



def validate_transfer(shift, giver, taker, now=None):
    _require_active_resident_ids(giver.pk, taker.pk)
    if shift.category not in ON_CALL_CATEGORIES or not shift.active or shift.requires_reconciliation:
        raise ValidationError('Escolha um plantão ativo de cinderela, noturno ou diurno, com a escala conferida.')
    if shift.starts_at <= (now or timezone.now()):
        raise ValidationError('Este plantão já começou.')
    if shift.resident_id != giver.pk or taker.pk == giver.pk:
        raise ValidationError('O titular do plantão mudou ou é o mesmo residente indicado para assumir.')
    if not transfer_candidates(shift).filter(pk=taker.pk).exists():
        raise ValidationError('Confira o ano de quem vai assumir. R1 pode passar para R1. R2 e R3 podem passar entre si.')



@transaction.atomic
def propose_transfer(user, shift_id, giver_id, taker_id):
    from django.contrib.auth import get_user_model
    from .reminders import notify_request_created
    shift = Shift.objects.select_for_update().filter(pk=shift_id).first()
    if not shift or shift.resident_id != giver_id or user.pk not in (giver_id, taker_id):
        raise ValidationError('Confira o titular do plantão. Só quem passa ou quem assume pode enviar o pedido.')
    taker = get_user_model().objects.filter(pk=taker_id).first()
    if taker is None:
        raise ValidationError('Selecione o residente que vai assumir.')
    validate_transfer(shift, shift.resident, taker)
    initiated_by_receiver = user.pk == taker.pk
    recipient = shift.resident if initiated_by_receiver else taker
    if Exchange.objects.filter(offered=shift, requested__isnull=True, status='pending',
                               proposer_id__in=[user.pk, recipient.pk], recipient_id__in=[user.pk, recipient.pk]).exists():
        raise ValidationError('Já existe um repasse pendente entre vocês para este plantão. Confira Solicitações.')
    proposal = Exchange.objects.create(offered=shift, proposer=user, recipient=recipient, initiated_by_receiver=initiated_by_receiver)
    notify_request_created(proposal)
    return proposal


@transaction.atomic
def respond_exchange(user, pk, action):
    exchange = Exchange.objects.select_for_update().get(pk=pk)
    _require_active_resident_ids(user.pk,exchange.proposer_id,exchange.recipient_id)
    if exchange.status != 'pending':
        raise ValidationError('Esta solicitação já foi encerrada.')
    if action == 'cancel' and exchange.proposer_id == user.pk:
        exchange.status = 'cancelled'
    elif action in ['accept','reject'] and exchange.recipient_id == user.pk:
        if action == 'accept':
            shifts = {s.pk:s for s in Shift.objects.select_for_update().filter(pk__in=[exchange.offered_id,exchange.requested_id]).order_by('pk')}
            # Concurrent approvals for distinct duties can affect the same resident's availability.
            from django.contrib.auth import get_user_model
            list(get_user_model().objects.select_for_update().filter(
                pk__in=[exchange.proposer_id, exchange.recipient_id]).order_by('pk').values_list('pk', flat=True))
            offered = shifts[exchange.offered_id]
            if exchange.is_transfer:
                validate_transfer(offered, exchange.giver, exchange.taker)
                offered.resident = exchange.taker
            else:
                requested = shifts[exchange.requested_id]
                validate_pair(offered, requested, exchange.proposer, exchange.recipient)
                offered.resident_id, requested.resident_id = exchange.recipient_id, exchange.proposer_id
                requested.wants_exchange = False
                requested.save(update_fields=['resident','wants_exchange'])
            offered.wants_exchange = False
            offered.save(update_fields=['resident','wants_exchange'])
            ExchangeTopic.objects.filter(shift_id__in=shifts,closed_at__isnull=True).update(closed_at=timezone.now())
            Exchange.objects.filter(status='pending').exclude(pk=pk).filter(Q(offered_id__in=shifts)|Q(requested_id__in=shifts)).update(status='cancelled',resolved_at=timezone.now())
            from .bundle_integrations import cancel_pending_bundles
            cancel_pending_bundles(shifts.keys())
        exchange.status = 'accepted' if action == 'accept' else 'rejected'
    else:
        raise ValidationError('Você não pode realizar esta ação.')
    exchange.resolved_at = timezone.now()
    exchange.save(update_fields=['status','resolved_at'])
    from .reminders import close_request_notifications
    close_request_notifications(exchange,now=exchange.resolved_at)
    return exchange

from .models import Allocation, SharedActivity

@transaction.atomic
def expire_pending_requests(now=None):
    now=now or timezone.now()
    exchanges=Exchange.objects.filter(status='pending').filter(Q(offered__starts_at__lte=now)|Q(requested__starts_at__lte=now))
    allocations=Allocation.objects.filter(status='pending',parent__isnull=True).filter(Q(mine__starts_at__lte=now)|Q(theirs__starts_at__lte=now))
    # Avoid acquiring a SQLite write lock on every cycle when nothing expired.
    from .bundle_integrations import expire_pending_bundles
    bundle_count=expire_pending_bundles(now=now)
    return {
        'bundles':bundle_count,
        'exchanges':exchanges.update(status='cancelled',resolved_at=now) if exchanges.exists() else 0,
        'allocations':allocations.update(status='cancelled',resolved_at=now) if allocations.exists() else 0,
    }

def validate_allocation(user,mine,theirs,now=None):
    _require_active_resident_ids(user.pk)
    if min(mine.starts_at,theirs.starts_at)<=(now or timezone.now()):
        raise ValidationError('Só é possível dividir atividades futuras.')
    if mine.pk==theirs.pk or timezone.localdate(mine.starts_at)!=timezone.localdate(theirs.starts_at):
        raise ValidationError('Escolha duas atividades distintas do mesmo dia.')
    if mine.starts_at>=theirs.ends_at or theirs.starts_at>=mine.ends_at:
        from .rotation_links import continuations, overlapping
        left, right = continuations(mine, theirs)
        if not overlapping([a for a in (mine, left) if a], [a for a in (theirs, right) if a]):
            raise ValidationError('Atividades em sequência devem ser cumpridas nos respectivos horários e não podem ser divididas entre os residentes.')
    participants=set(mine.residents.values_list('pk',flat=True))
    other_participants=set(theirs.residents.values_list('pk',flat=True))
    _require_active_resident_ids(user.pk,*participants,*other_participants)
    if len(participants)!=2 or user.pk not in participants or participants!=other_participants:
        raise ValidationError('As duas atividades devem pertencer à mesma dupla.')
    if any(not a.active or a.allocated_to_id for a in [mine,theirs]):
        raise ValidationError('Uma das atividades já foi definida ou removida.')
    recipient_id=next(pk for pk in participants if pk!=user.pk)
    for activity,owner_id in [(mine,user.pk),(theirs,recipient_id)]:
        if Shift.objects.filter(active=True,resident_id=owner_id,starts_at__lt=activity.ends_at,ends_at__gt=activity.starts_at).exists():
            raise ValidationError('A divisão causaria conflito com um plantão já confirmado.')
    return recipient_id

@transaction.atomic
def propose_allocation(user,mine_id,theirs_id, *, mine_follow_up_id=None, theirs_follow_up_id=None):
    activities={a.pk:a for a in SharedActivity.objects.select_for_update().filter(pk__in=[mine_id,theirs_id]).order_by('pk')}
    if mine_id not in activities or theirs_id not in activities:
        raise ValidationError('Atividade não encontrada.')
    mine,theirs=activities[mine_id],activities[theirs_id]
    recipient_id=validate_allocation(user,mine,theirs)
    if Allocation.objects.filter(mine=mine,theirs=theirs,proposer=user,status='pending').exists():
        raise ValidationError('Esta proposta já está pendente.')
    from .rotation_links import validate_continuation
    allocation=Allocation(mine=mine,theirs=theirs,proposer=user,recipient_id=recipient_id, mine_follow_up_id=mine_follow_up_id, theirs_follow_up_id=theirs_follow_up_id)
    validate_continuation(allocation)
    allocation.save()
    from .reminders import notify_request_created
    notify_request_created(allocation)
    return allocation

@transaction.atomic
def propose_supplement(user, pk, mine_follow_up_id, theirs_follow_up_id):
    from .rotation_links import validate_continuation
    from .reminders import notify_request_created
    parent = Allocation.objects.select_for_update().get(pk=pk)
    _require_active_resident_ids(user.pk, parent.proposer_id, parent.recipient_id)
    if (user.pk not in (parent.proposer_id, parent.recipient_id) or parent.status != 'accepted'
            or parent.extra_rows or parent.parent_id or not (mine_follow_up_id or theirs_follow_up_id)
            or parent.supplements.filter(status__in=['accepted', 'pending']).exists()):
        raise ValidationError('Esta divisão não está disponível para complementar.')
    mine, theirs, other = parent.mine, parent.theirs, parent.recipient
    if user.pk == parent.recipient_id:
        mine, theirs, other = theirs, mine, parent.proposer
        mine_follow_up_id, theirs_follow_up_id = theirs_follow_up_id, mine_follow_up_id
    proposal = Allocation(parent=parent, mine=mine, theirs=theirs, proposer=user, recipient=other, mine_follow_up_id=mine_follow_up_id, theirs_follow_up_id=theirs_follow_up_id)
    validate_continuation(proposal)
    proposal.save()
    notify_request_created(proposal)
    return proposal


@transaction.atomic
def respond_allocation(user,pk,action):
    allocation=Allocation.objects.select_for_update().get(pk=pk)
    _require_active_resident_ids(user.pk,allocation.proposer_id,allocation.recipient_id)
    if allocation.status!='pending': raise ValidationError('Proposta já encerrada.')
    if action=='cancel' and allocation.proposer_id==user.pk:
        allocation.status='cancelled'
    elif action in ['accept','reject'] and allocation.recipient_id==user.pk:
        if action=='accept':
            from .rotation_links import assignments, validate_continuation
            ids = [allocation.mine_id, allocation.theirs_id]
            ids.extend(a for a in (allocation.mine_follow_up_id, allocation.theirs_follow_up_id) if a)
            activities = SharedActivity.objects.select_for_update().in_bulk(ids)
            allocation.mine, allocation.theirs = activities[allocation.mine_id], activities[allocation.theirs_id]
            for field in ('mine_follow_up', 'theirs_follow_up'):
                activity_id = getattr(allocation, field + '_id')
                if activity_id:
                    setattr(allocation, field, activities[activity_id])
            if not allocation.parent_id:
                recipient_id = validate_allocation(allocation.proposer, allocation.mine, allocation.theirs)
                if recipient_id != allocation.recipient_id:
                    raise ValidationError('A dupla destas atividades mudou. Crie uma nova proposta de divisão.')
            validate_continuation(allocation)
            rows = assignments(allocation)
            for activity, owner in rows:
                owner_id = owner.pk
                if Shift.objects.filter(active=True,resident_id=owner_id,starts_at__lt=activity.ends_at,ends_at__gt=activity.starts_at).exists():
                    raise ValidationError('A divisão causaria conflito com um plantão já confirmado.')
                activity.allocated_to_id=owner_id
                activity.save(update_fields=['allocated_to'])
                Shift.objects.create(external_id=f'allocation:{allocation.pk}:{activity.pk}',resident_id=owner_id,starts_at=activity.starts_at,ends_at=activity.ends_at,sector=activity.sector,source_background=activity.source_background,source_foreground=activity.source_foreground,notes=activity.notes)
            assigned = [a.pk for a, _ in rows]
            Allocation.objects.filter(status='pending').exclude(pk=pk).filter(Q(mine_id__in=assigned)|Q(theirs_id__in=assigned)|Q(mine_follow_up_id__in=assigned)|Q(theirs_follow_up_id__in=assigned)).update(status='cancelled',resolved_at=timezone.now())
        allocation.status='accepted' if action=='accept' else 'rejected'
    else: raise ValidationError('Você não pode realizar esta ação.')
    allocation.resolved_at=timezone.now()
    allocation.save(update_fields=['status','resolved_at'])
    from .reminders import close_request_notifications
    close_request_notifications(allocation,now=allocation.resolved_at)
    return allocation

from .models import ExchangeTopic, ForumComment

@transaction.atomic
def set_exchange_interest(user,shift_id,desired=None):
    _require_active_resident_ids(user.pk)
    shift=Shift.objects.select_for_update().get(pk=shift_id)
    if shift.resident_id!=user.pk:
        raise ValidationError('Somente o titular pode publicar este plantão.')
    if not shift.active or shift.starts_at<=timezone.now():
        raise ValidationError('Somente plantões futuros e definidos podem ser publicados.')
    publish=not shift.wants_exchange if desired is None else desired
    topic=None
    if publish:
        ExchangeTopic.objects.filter(shift=shift,closed_at__isnull=True).exclude(poster=user).update(closed_at=timezone.now())
        topic,_=ExchangeTopic.objects.get_or_create(shift=shift,closed_at__isnull=True,defaults={'poster':user})
    else:
        ExchangeTopic.objects.filter(shift=shift,closed_at__isnull=True).update(closed_at=timezone.now())
    shift.wants_exchange=publish
    shift.save(update_fields=['wants_exchange'])
    return topic

@transaction.atomic
def add_forum_comment(user,topic_id,text):
    _require_active_resident_ids(user.pk)
    topic=ExchangeTopic.objects.get(pk=topic_id)
    shift=Shift.objects.select_for_update().get(pk=topic.shift_id)
    topic=ExchangeTopic.objects.select_for_update().get(pk=topic_id)
    topic.shift=shift
    if not topic.is_open:
        raise ValidationError('Esta publicação está encerrada ou o plantão não está mais disponível.')
    text=text.strip()
    if not text or len(text)>600:
        raise ValidationError('Escreva um comentário entre 1 e 600 caracteres.')
    return ForumComment.objects.create(topic=topic,author=user,text=text)

@transaction.atomic
def withdraw_forum_topic(user,topic_id):
    _require_active_resident_ids(user.pk)
    topic=ExchangeTopic.objects.get(pk=topic_id)
    shift=Shift.objects.select_for_update().get(pk=topic.shift_id)
    topic=ExchangeTopic.objects.select_for_update().get(pk=topic_id)
    if topic.poster_id!=user.pk:
        raise ValidationError('Somente o autor pode retirar esta publicação.')
    if topic.closed_at is not None: return topic
    if shift.resident_id==user.pk:
        shift.wants_exchange=False
        shift.save(update_fields=['wants_exchange'])
    topic.closed_at=timezone.now()
    topic.save(update_fields=['closed_at'])
    return topic
