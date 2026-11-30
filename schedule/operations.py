"""Administrator support console, with bounded lists and auditable actions."""
from datetime import timedelta
from functools import wraps
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, OuterRef, Subquery, Count
from django.db.models.functions import Coalesce
from django.http import HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET,require_POST
from django.contrib.auth.decorators import login_required
from .models import (AccessRequest,SupportEvent,Shift,Exchange,BundleExchange,Allocation,
                     SheetSource,SheetsWritePreview,SheetsSourceCheck,ResidentAccess)
from .identity import operational_residents,is_account_enabled


def admin_only(view):
    @wraps(view)
    @login_required
    def wrapped(request,*args,**kwargs):
        if not request.user.is_superuser:return HttpResponseForbidden('Somente o administrador pode abrir este painel.')
        response=view(request,*args,**kwargs)
        response['Cache-Control']='private, no-store'
        return response
    return wrapped


def roster_groups():
    now=timezone.now()
    slots=Shift.objects.filter(active=True,resident_id=OuterRef('pk')).exclude(resident_group='')
    return operational_residents().annotate(roster_group=Coalesce(
        Subquery(slots.filter(starts_at__lte=now).order_by('-starts_at','-pk').values('resident_group')[:1]),
        Subquery(slots.filter(starts_at__gt=now).order_by('starts_at','pk').values('resident_group')[:1])))


@admin_only
@require_GET
def overview(request):
    from .write_queue import review_page
    from .monitoring import sync_health
    import os
    try:interval=int(os.environ.get('SYNC_INTERVAL','86400'))
    except ValueError:interval=86400
    now=timezone.now();group=request.GET.get('group','R1')
    if group not in ['R1','R2','R3','all']:group='R1'
    people=roster_groups().order_by('first_name','pk')
    if group!='all':people=people.filter(roster_group=group)
    ids=people.values('pk')
    accounts={row.resident_id:row.account for row in ResidentAccess.objects.filter(resident_id__in=ids).select_related('account')}
    people_rows=[]
    for person in people[:250]:
        account=accounts.get(person.pk,person)
        people_rows.append({'resident':person,'account':account,'ready':is_account_enabled(account) and account.has_usable_password(),
                            'registered':bool(account.email),'blocked':not is_account_enabled(account)})
    role=Q(proposer_id__in=ids)|Q(recipient_id__in=ids)
    singles=Exchange.objects.filter(role)
    bundles=BundleExchange.objects.filter(role)
    allocations=Allocation.objects.filter(role)
    pending=[]
    recent=[]
    for model,kind,label in [(singles,'exchange','Troca individual'),(bundles,'bundle','Troca de estágios'),(allocations,'allocation','Divisão da dupla')]:
        query=model.filter(status='pending').select_related('proposer','recipient')
        if kind=='exchange':query=query.select_related('offered','requested')
        elif kind=='allocation':query=query.select_related('mine','theirs')
        else:query=query.prefetch_related('items__shift')
        for proposal in query.order_by('created_at')[:50]:
            pending.append({'item':proposal,'kind':kind,'label':label,'late':proposal.created_at<now-timedelta(hours=24)})
        for proposal in model.exclude(status='pending').select_related('proposer','recipient').order_by('-resolved_at')[:20]:
            recent.append({'item':proposal,'label':label})
    recent.sort(key=lambda row:row['item'].resolved_at or row['item'].created_at,reverse=True)
    pending.sort(key=lambda row:row['item'].created_at)
    source_filter=request.GET.get('source','')
    issues=Shift.objects.filter(active=True,requires_reconciliation=True,resident_id__in=ids).select_related('resident')
    if source_filter:issues=issues.filter(source=source_filter)
    pending_accounts=AccessRequest.objects.filter(status='pending').select_related('account')
    if group!='all':
        account_ids=ResidentAccess.objects.filter(resident_id__in=ids).values('account_id')
        pending_accounts=pending_accounts.filter(Q(account_id__in=ids)|Q(account_id__in=account_ids))
    failed=SheetSource.objects.exclude(error='')
    unknown=SheetsWritePreview.objects.filter(state__in=['unknown','conflict','writing']).select_related('source')
    writes = review_page(request.user, request.GET.get('previas'))
    return render(request,'operations.html',{
        'write_queue': writes, 'pending_write_count': writes.paginator.count,
        'tab':'operations','group':group,'people':people_rows,'pending_access':pending_accounts[:100],
        'recent_decisions':recent[:30],'pending':pending[:100],'sync_health':sync_health(interval=interval),'sources':SheetSource.objects.all(),
        'source_filter':source_filter,'source_errors':failed[:30],'write_issues':unknown.order_by('-pk')[:30],
        'checks':SheetsSourceCheck.objects.select_related('preview__source').order_by('-pk')[:20],
        'issues':issues[:50],'events':SupportEvent.objects.select_related('actor')[:30],
        'counts':{'residents':people.count(),'ready':sum(row['ready'] for row in people_rows),
                  'access':pending_accounts.count(),'pending':singles.filter(status='pending').count()+bundles.filter(status='pending').count()+allocations.filter(status='pending').count(),
                  'reconciliation':issues.count(),'failed_sources':failed.count(),'write_issues':unknown.count()},
        'exchange_totals':list(singles.values('status').annotate(total=Count('pk'))),
        'bundle_totals':list(bundles.values('status').annotate(total=Count('pk'))),
    })


def record(request,action,obj,reason):
    SupportEvent.objects.create(actor=request.user,action=action,object_type=obj._meta.model_name,object_id=obj.pk,reason=reason[:500])


@admin_only
@require_POST
@transaction.atomic
def review_access(request,pk,action):
    item=get_object_or_404(AccessRequest.objects.select_for_update(),pk=pk,status='pending')
    if action not in ['approve','reject']:return HttpResponseForbidden()
    reason=request.POST.get('reason','').strip()
    if not reason or (action=='approve' and request.POST.get('identity_confirmed')!='yes'):
        messages.error(request,'Informe o motivo e confirme a identidade do residente antes de aprovar.')
        return redirect('operations')
    if action=='approve':
        account=get_user_model().objects.select_for_update().get(pk=item.account_id)
        from .onboarding import matching_account
        current=matching_account(item.email)
        if not current or current.pk!=account.pk or item.created_at<timezone.now()-timedelta(hours=72):
            messages.error(request,'O cadastro mudou ou a solicitação venceu (72 horas). Recuse este pedido e peça uma nova solicitação.')
            return redirect('operations')
        account.password=item.password_hash
        account.save(update_fields=['password'])
    item.status='approved' if action=='approve' else 'rejected'
    item.resolved_at=timezone.now();item.reviewed_by=request.user;item.password_hash=''
    item.save(update_fields=['status','resolved_at','reviewed_by','password_hash'])
    record(request,'Acesso aprovado' if action=='approve' else 'Acesso recusado',item,reason)
    messages.success(request,'Acesso liberado. O residente já pode entrar com a senha escolhida.' if action=='approve' else 'Pedido recusado. O residente pode solicitar novamente.')
    return redirect('operations')


@admin_only
@require_POST
@transaction.atomic
def support_action(request,kind,pk):
    reason=request.POST.get('reason','').strip()
    if not reason:
        messages.error(request,'Informe o motivo para registrar a ação no histórico.')
        return redirect('operations')
    if kind=='account':
        account=get_object_or_404(get_user_model().objects.select_for_update(),pk=pk,is_superuser=False,is_staff=False)
        if not ResidentAccess.objects.filter(account=account).exists():
            return HttpResponseForbidden('Use Contas e acessos para revisar uma identidade sem vínculo individual.')
        action=request.POST.get('action')
        if action not in ['suspend','resume','reset_access']:return HttpResponseForbidden()
        if action=='reset_access':
            if request.POST.get('identity_confirmed')!='yes' or not is_account_enabled(account):
                messages.error(request,'Confirme a identidade e mantenha a conta ativa para reabrir o primeiro acesso.')
                return redirect('operations')
            account.set_unusable_password();account.save(update_fields=['password'])
            AccessRequest.objects.filter(account=account,status='pending').update(status='rejected',password_hash='',reviewed_by=request.user,resolved_at=timezone.now())
            from .models import CalendarSubscription
            CalendarSubscription.objects.filter(account=account).update(enabled=False)
            record(request,'Primeiro acesso reaberto',account,reason)
        else:
            account.is_active=action=='resume';account.save(update_fields=['is_active'])
            record(request,'Acesso reativado' if account.is_active else 'Acesso suspenso',account,reason)
    else:
        model={'exchange':Exchange,'bundle':BundleExchange,'allocation':Allocation}.get(kind)
        if model is None:return HttpResponseForbidden()
        proposal=get_object_or_404(model.objects.select_for_update(),pk=pk)
        if proposal.status!='pending':
            messages.error(request,'A solicitação já foi encerrada; nenhuma decisão aceita foi alterada.')
            return redirect('operations')
        proposal.status='cancelled';proposal.resolved_at=timezone.now();proposal.save(update_fields=['status','resolved_at'])
        from .reminders import close_request_notifications
        close_request_notifications(proposal)
        record(request,'Solicitação pendente cancelada',proposal,reason)
    messages.success(request,'Ação registrada no histórico administrativo.')
    return redirect('operations')
