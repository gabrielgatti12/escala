from .models import ResidentAccess

def is_account_enabled(account):
    """Require an active login and resident, and keep source identities read-only."""
    if not account.is_active:
        return False
    resident_active = ResidentAccess.objects.filter(account=account).values_list('resident__is_active', flat=True).first()
    if resident_active is False:
        return False
    return not ResidentAccess.objects.filter(resident=account).exclude(account=account).exists()

def resident_for_account(account):
    if not hasattr(account, '_schedule_resident'):
        mapping = ResidentAccess.objects.select_related('resident').filter(account=account).first()
        account._schedule_resident = mapping.resident if mapping else account
    return account._schedule_resident

def operational_residents():
    from django.contrib.auth import get_user_model
    from django.db.models import Exists,OuterRef,Q
    from .models import Shift,SharedActivity,IncompleteActivity
    return get_user_model().objects.annotate(
        has_shift=Exists(Shift.objects.filter(resident_id=OuterRef('pk'),active=True)),
        has_shared=Exists(SharedActivity.objects.filter(residents=OuterRef('pk'),active=True)),
        has_incomplete=Exists(IncompleteActivity.objects.filter(residents=OuterRef('pk'))),
    ).filter(Q(has_shift=True)|Q(has_shared=True)|Q(has_incomplete=True))


def roster_groups(at=None):
    from django.db.models import OuterRef, Subquery
    from django.db.models.functions import Coalesce
    from django.utils import timezone
    from .models import Shift
    now = at or timezone.now()
    slots=Shift.objects.filter(active=True,resident_id=OuterRef('pk')).exclude(resident_group='')
    return operational_residents().annotate(roster_group=Coalesce(
        Subquery(slots.filter(starts_at__lte=now).order_by('-starts_at','-pk').values('resident_group')[:1]),
        Subquery(slots.filter(starts_at__gt=now).order_by('starts_at','pk').values('resident_group')[:1])))


def exchange_years(person):
    year = roster_groups().filter(pk=person.pk).values_list('roster_group', flat=True).first()
    if year == 'R1':
        return ('R1',)
    if year in ('R2', 'R3'):
        return ('R2', 'R3')
    return ()


def exchange_peers(person, years=None):
    years = exchange_years(person) if years is None else years
    return roster_groups().filter(is_active=True, roster_group__in=years).exclude(
        access_account__account__is_active=False).exclude(pk=person.pk)


def require_exchange_peer(person, colleague, *, slot_year=None):
    from django.core.exceptions import ValidationError
    years = exchange_years(person)
    if (slot_year is not None and slot_year not in years) or not exchange_peers(person, years).filter(pk=colleague.pk).exists():
        raise ValidationError('Confira a turma dos dois residentes. R1 troca com R1. R2 e R3 podem trocar entre si.')
