"""Preview and apply a private contact table; never guess a person's identity."""
import csv
import re
import unicodedata
from collections import Counter,defaultdict
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .identity import operational_residents
from .models import (AccessRequest, CalendarSubscription, ResidentAccess, SupportEvent,
                     Shift, RotationActivity, SharedActivity, IncompleteActivity)

def name_key(name):
    name=unicodedata.normalize('NFKD',name).encode('ascii','ignore').decode().casefold()
    return ''.join(ch for ch in name if ch.isalnum())

def read_contacts(text):
    if len(text)>250000:raise ValidationError('A tabela excede o limite de 250 mil caracteres.')
    rows=[]
    for line in text.splitlines():
        line=line.strip()
        if not line:continue
        if '|' in line:cells=[c.strip().strip('*').strip() for c in line.strip('|').split('|')]
        elif '\t' in line:cells=[c.strip() for c in line.split('\t')]
        else:cells=next(csv.reader([line],delimiter=';' if ';' in line else ','))
        for index in range(1,min(len(cells),6),2):
            name=cells[index-1].strip();email=cells[index].strip()
            if not name and not email:continue
            if not name.strip(': -') and not email.strip(': -'):continue
            if name.casefold() in ['nome','residente'] and email.casefold() in ['email','e-mail']:continue
            rows.append({'name':name,'email':email.casefold()})
    if not rows:raise ValidationError('Nenhum par nome/e-mail encontrado. Cole a tabela ou um CSV com nome e e-mail.')
    if len(rows)>500:raise ValidationError('Importe até 500 contatos por vez.')
    return rows

def can_restore_link(account, resident, email):
    """Recognize a detached individual login, never a second schedule identity."""
    if (not account.is_active or account.is_staff or account.is_superuser
            or account.username.casefold() != email
            or account.email.casefold() != email
            or not account.get_full_name()
            or account.get_full_name().casefold().split() != resident.get_full_name().casefold().split()
            or account.groups.exists() or account.user_permissions.exists()):
        return False
    related_records = (
        ResidentAccess.objects.filter(Q(account=account) | Q(resident=account) |
                                      Q(account=resident) | Q(resident=resident)),
        Shift.objects.filter(resident=account),
        RotationActivity.objects.filter(resident=account),
        SharedActivity.objects.filter(Q(residents=account) | Q(allocated_to=account)),
        IncompleteActivity.objects.filter(residents=account),
    )
    return not any(records.exists() for records in related_records)


def contact_preview(text):
    rows=read_contacts(text);counts=Counter(row['email'] for row in rows)
    exact=defaultdict(list);normalized=defaultdict(list)
    for resident in operational_residents():
        full=resident.get_full_name() or resident.username
        exact[' '.join(full.split()).casefold()].append(resident)
        normalized[name_key(full)].append(resident)
    for index,row in enumerate(rows):
        row.update(index=index,ready=False)
        try:
            validate_email(row['email'])
            if len(row['email'])>150:raise ValidationError('E-mail longo demais para o login.')
        except ValidationError:
            row['status']='E-mail inválido: confira o endereço original.';continue
        if not row['name'] or counts[row['email']]!=1:
            row['status']='Nome ausente ou e-mail repetido na tabela.';continue
        matches=exact.get(' '.join(row['name'].split()).casefold()) or normalized.get(name_key(row['name']),[])
        if len(matches)!=1:
            row['status']='Nome não encontrado na escala.' if not matches else 'Mais de um residente corresponde ao nome; revisão necessária.'
            continue
        resident=matches[0]
        row['resident']=resident
        if not resident.is_active:
            row['status']='Residente desativado; revisão administrativa necessária.';continue
        mapping=ResidentAccess.objects.select_related('account').filter(resident=resident).first()
        account=mapping.account if mapping else (resident if resident.username.casefold()==row['email'] else None)
        if account and not account.is_active:
            row['status']='Conta de acesso desativada; revisão administrativa necessária.';continue
        if resident.is_staff or resident.is_superuser:
            row['status']='Conta administrativa direta: revise o vínculo antes de importar.';continue
        allowed = [resident.pk, account.pk] if account else [resident.pk]
        conflicts = list(get_user_model().objects.filter(
            Q(username__iexact=row['email']) | Q(email__iexact=row['email'])
        ).exclude(pk__in=allowed).order_by('pk'))
        if conflicts:
            row['conflicts'] = conflicts
            if (not mapping and account is None and len(conflicts) == 1
                    and can_restore_link(conflicts[0], resident, row['email'])):
                row['recovery_account'] = conflicts[0]
                row['status'] = 'O login individual continua cadastrado, mas o vínculo com a escala foi excluído ou ainda não foi criado.'
            else:
                row['status'] = 'O endereço consta no login ou no campo de e-mail da conta indicada. Confira o cadastro antes de aplicar.'
            continue
        row.update(ready=True,account=account,status='Atualizar login, preservando a senha.' if account or resident.has_usable_password() else 'Criar acesso por e-mail; residente define a própria senha.')
    # Different spellings in one table must not assign two emails to one resident.
    residents=Counter(row['resident'].pk for row in rows if row.get('ready') or row.get('recovery_account'))
    for row in rows:
        if row.get('resident') and residents[row['resident'].pk]>1:
            row.pop('recovery_account', None)
            row.update(ready=False,status='Residente repetido na tabela com mais de um e-mail.')
    return rows

@transaction.atomic
def apply_contacts(text,selected):
    rows=contact_preview(text);chosen=[row for row in rows if row['index'] in selected]
    if not chosen:raise ValidationError('Selecione pelo menos um contato válido.')
    if any(not row['ready'] for row in chosen):raise ValidationError('Uma associação mudou ou precisa de revisão. Confira a prévia novamente.')
    users=get_user_model();results=[]
    for row in chosen:
        resident=users.objects.select_for_update().get(pk=row['resident'].pk)
        mapping=ResidentAccess.objects.select_for_update().select_related('account').filter(resident=resident).first()
        account=mapping.account if mapping else (resident if resident.username.casefold()==row['email'] else None)
        if account is None:
            account=users(username=row['email'],email=row['email'],first_name=resident.first_name,last_name=resident.last_name,is_active=resident.is_active)
            if resident.has_usable_password():account.password=resident.password
            else:account.set_unusable_password()
            account.save()
            ResidentAccess.objects.create(account=account,resident=resident)
        else:
            account.username=row['email'];account.email=row['email']
            account.save(update_fields=['username','email'])
        # The imported identity remains the owner of schedule records, but its
        # former credentials must stop working after access moves to an alias.
        if account.pk!=resident.pk and resident.has_usable_password():
            resident.set_unusable_password()
            resident.save(update_fields=['password'])
        results.append(account)
    return results


@transaction.atomic
def restore_contact(text, index, resident_id, account_id, actor):
    users = get_user_model().objects.select_for_update().in_bulk([resident_id, account_id])
    rows = contact_preview(text)
    row = next((item for item in rows if item['index'] == index), None)
    if (len(users) != 2 or not row or not row.get('recovery_account')
            or row['recovery_account'].pk != account_id or row['resident'].pk != resident_id):
        raise ValidationError('O cadastro mudou. Confira novamente o nome, a conta e o vínculo.')
    account, resident = users[account_id], users[resident_id]
    ResidentAccess.objects.create(account=account, resident=resident)
    # A restored link must not give old sessions or invitations access to the roster.
    account.set_unusable_password()
    account.save(update_fields=['password'])
    if resident.has_usable_password():
        resident.set_unusable_password()
        resident.save(update_fields=['password'])
    CalendarSubscription.objects.filter(Q(account__in=[account, resident]) | Q(resident=resident)).update(enabled=False)
    AccessRequest.objects.filter(account__in=[account, resident], status='pending').update(
        status='rejected', password_hash='', reviewed_by=actor, resolved_at=timezone.now())
    SupportEvent.objects.create(actor=actor, action='Vínculo de acesso restaurado',
                                object_type='user', object_id=account_id,
                                reason=f'Identidade conferida na importação de contatos. Residente #{resident_id}.')
