from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters
from django.utils import timezone
from .models import Shift,Exchange,RotationActivity,SyncState,SharedActivity,Allocation,IncompleteActivity
from .services import propose_exchange, respond_exchange, negotiable_shifts
from .identity import resident_for_account,operational_residents, exchange_years, exchange_peers
@login_required
def dashboard(request,account_form=None):
    from datetime import date,datetime,time,timedelta
    from django.contrib.auth import get_user_model
    from django.db.models import Count,Min,Max
    from django.http import HttpResponseForbidden
    from .models import SheetSource,DriveFolder
    person=resident_for_account(request.user)
    now=timezone.now()
    today=timezone.localdate()
    tab='accounts' if account_form is not None else request.GET.get('tab','week')
    if tab=='exchanges':tab='requests'
    if tab not in ['week','requests','sources','accounts']: tab='week'
    if tab in ['sources','accounts'] and not request.user.is_superuser:
        return HttpResponseForbidden('Somente o administrador pode gerenciar fontes.')
    scope='all' if request.GET.get('scope')=='all' else 'mine'
    active=Shift.objects.filter(active=True).select_related('resident')
    future=active.filter(starts_at__gt=now)
    exchangeable=future.filter(requires_reconciliation=False)
    from .calendar_data import next_activity_day,allocation_choices
    default_day=next_activity_day(person,now) if tab=='week' and not request.GET.get('week') else today
    if default_day is None:
        upcoming=future.first()
        default_day=timezone.localdate(upcoming.starts_at) if upcoming else today
    try:
        selected=date.fromisoformat(request.GET.get('week',default_day.isoformat()))
        if selected.year in [1,9999]:selected=default_day
    except ValueError:
        selected=default_day
    week_start=selected-timedelta(days=selected.weekday())
    week_next=week_start+timedelta(days=7)
    window={'starts_at__gte':timezone.make_aware(datetime.combine(week_start,time.min)),
            'starts_at__lt':timezone.make_aware(datetime.combine(week_next,time.min))}
    shared=SharedActivity.objects.filter(active=True,allocated_to__isnull=True).prefetch_related('residents')
    days=[];own_week_count=0;own_shared_count=0
    if tab=='week':
        weekly=active.filter(**window)
        weekly_shared=shared.filter(**window)
        incomplete=IncompleteActivity.objects.filter(date__gte=week_start,date__lt=week_next).prefetch_related('residents')
        own_week_count=weekly.filter(resident=person).count()
        own_shared_count=weekly_shared.filter(residents=person).count()
        if scope=='mine':
            weekly=weekly.filter(resident=person)
            weekly_shared=weekly_shared.filter(residents=person)
            incomplete=incomplete.filter(residents=person)
        resident_id=request.GET.get('resident','')
        if resident_id.isdigit():
            weekly=weekly.filter(resident_id=int(resident_id))
            weekly_shared=weekly_shared.filter(residents__pk=int(resident_id))
            incomplete=incomplete.filter(residents__pk=int(resident_id))
        if request.GET.get('interest')=='1':
            weekly=weekly.filter(wants_exchange=True)
            weekly_shared=weekly_shared.none()
            incomplete=incomplete.none()
        grouped={};pending={};missing={}
        years = exchange_years(person)
        peer_ids = set(exchange_peers(person, years).values_list('pk', flat=True)) if scope == 'all' else set()
        for item in weekly:
            item.can_negotiate = (item.resident_id == person.pk or item.resident_id in peer_ids) and (
                item.category == 'regular' or item.resident_group in years)
            grouped.setdefault(timezone.localdate(item.starts_at), []).append(item)
        for item in weekly_shared: pending.setdefault(timezone.localtime(item.starts_at).date(),[]).append(item)
        for item in incomplete: missing.setdefault(item.date,[]).append(item)
        days=[]
        for offset in range(7):
            day=week_start+timedelta(days=offset)
            shifts=grouped.get(day,[]);unassigned=pending.get(day,[]);no_time=missing.get(day,[])
            days.append({'date':day,'shifts':shifts,'shared':unassigned,'incomplete':no_time,'today':day==today,'weekend':offset>4,'count':len(shifts)+len(unassigned)+len(no_time)})
    residents=operational_residents().filter(is_active=True).order_by('first_name','username') if tab=='week' or request.user.is_superuser else []
    exchanges=Exchange.objects.filter(Q(proposer=person)|Q(recipient=person)).select_related('offered','requested','proposer','recipient')
    allocations=Allocation.objects.filter(Q(proposer=person)|Q(recipient=person)).select_related('mine','theirs','proposer','recipient','mine_follow_up','theirs_follow_up').order_by('-created_at')
    from .models import BundleExchange
    bundles=BundleExchange.objects.filter(Q(proposer=person)|Q(recipient=person)).select_related('proposer','recipient')
    pending_bundles=bundles.filter(status='pending').exclude(items__shift__starts_at__lte=now).exclude(items__shift__active=False)
    pending_exchanges=exchanges.filter(Q(requested__isnull=True) | Q(requested__starts_at__gt=now),status='pending',offered__starts_at__gt=now)
    pending_allocations=allocations.filter(Q(parent__isnull=False) | Q(mine__starts_at__gt=now,theirs__starts_at__gt=now),status='pending')
    exchange_counts=pending_exchanges.aggregate(total=Count('pk'),received=Count('pk',filter=Q(recipient=person)),sent=Count('pk',filter=Q(proposer=person)))
    allocation_counts=pending_allocations.aggregate(total=Count('pk'),received=Count('pk',filter=Q(recipient=person)),sent=Count('pk',filter=Q(proposer=person)))
    bundle_counts=pending_bundles.aggregate(total=Count('pk'),received=Count('pk',filter=Q(recipient=person)),sent=Count('pk',filter=Q(proposer=person)))
    pending_count=exchange_counts['total']+allocation_counts['total']+bundle_counts['total']
    received_count=exchange_counts['received']+allocation_counts['received']+bundle_counts['received']
    allocation_options=allocation_choices(shared.filter(residents=person,starts_at__gt=now)) if tab in ['week','requests'] else []
    allocation_eligible_ids={option['activity'].pk for option in allocation_options}
    my_shared=[option['activity'] for option in allocation_options]
    source_cards=[]
    sheets_checks=[]
    if tab=='sources':
        from .models import SheetsSourceCheck
        sheets_checks=SheetsSourceCheck.objects.select_related('preview__source').order_by('-verified_at','-pk')[:10]
        states={state.source:state for state in SyncState.objects.all()}
        totals={item['source']:item['total'] for item in active.order_by().values('source').annotate(total=Count('pk'))}
        for source in SheetSource.objects.select_related('folder').all().order_by('name','pk'):
            source_cards.append({'source':source,'state':states.get(source.spreadsheet_id),'count':totals.get(source.spreadsheet_id,0)})
    has_future=future.exists() if tab in ['week','requests'] else False
    bounds=active.aggregate(first=Min('starts_at'),last=Max('ends_at')) if tab=='week' and not has_future else {}
    from .presentation import sector_rows
    box=request.GET.get('box','received')
    if box not in ['received','sent','history']:box='received'
    displayed_exchanges=exchanges;displayed_allocations=allocations;displayed_bundles=bundles
    if tab=='requests':
        if box=='history':
            displayed_bundles=bundles.exclude(pk__in=pending_bundles.values('pk'))
            displayed_exchanges=exchanges.exclude(pk__in=pending_exchanges.values('pk'));displayed_allocations=allocations.exclude(pk__in=pending_allocations.values('pk'))
        else:
            role='recipient' if box=='received' else 'proposer'
            displayed_bundles=pending_bundles.filter(**{role:person})
            displayed_exchanges=pending_exchanges.filter(**{role:person})
            displayed_allocations=pending_allocations.filter(**{role:person})
    displayed_allocations = list(displayed_allocations[:100])
    if tab == 'requests' and box == 'history':
        from .rotation_links import show_available_supplements
        show_available_supplements(displayed_allocations, person)
    access_accounts=[];direct_accounts=[]
    sync_health_status=None
    if tab=='sources':
        import os
        from .monitoring import sync_health
        try:interval=int(os.environ.get('SYNC_INTERVAL','86400'))
        except ValueError:interval=86400
        sync_health_status=sync_health(interval=interval)
    if tab=='accounts':
        from .forms import ResidentAccountForm
        from .models import ResidentAccess
        if account_form is None:account_form=ResidentAccountForm()
        access_accounts=ResidentAccess.objects.select_related('account','resident').order_by('resident__first_name')
        direct_accounts=operational_residents().filter(is_active=True).exclude(password__startswith='!').order_by('first_name','username')
    return render(request,'dashboard.html',{
        'sector_rows':sector_rows(days),'layout':'sector' if request.GET.get('layout')=='sector' else 'day','account_form':account_form,'access_accounts':access_accounts,'direct_accounts':direct_accounts,'box':box,'sent_count':exchange_counts['sent']+allocation_counts['sent']+bundle_counts['sent'],'incoming_preview':pending_exchanges.filter(recipient=person)[:4],'tab':tab,'scope':scope,'resident_user':person,'linked':person.pk!=request.user.pk,'resident_choices':residents,'residents':residents,
        'days':days,'week_start':week_start,'week_last':week_next-timedelta(days=1),'week_previous':week_start-timedelta(days=7),'week_next':week_next,'today':today,'now':now,
        'own_week_count':own_week_count,'own_shared_count':own_shared_count,'pending_count':pending_count,'received_count':received_count,
        'future_count':has_future,'has_offered':exchangeable.filter(resident=person).exists() if tab in ['week','requests'] else False,'has_requested':exchangeable.exclude(resident=person).exists() if tab in ['week','requests'] else False,
        'offered':[],'requested':[],'bounds':bounds,
        'exchanges':displayed_exchanges[:100],'recent_exchanges':exchanges[:4],'allocations':displayed_allocations[:100],'my_shared':my_shared,'allocation_options':allocation_options,'allocation_eligible_ids':allocation_eligible_ids,
        'bundles':displayed_bundles[:100] if tab=='requests' else [],'incoming_bundles':pending_bundles.filter(recipient=person)[:4],
        'latest_sync':SyncState.objects.filter(last_success__isnull=False).order_by('-last_success').first(),'source_cards':source_cards,'sheets_checks':sheets_checks,'drive_folders':DriveFolder.objects.all() if request.user.is_superuser else [],'sync_health':sync_health_status,
    })
@login_required
@require_POST
def propose(request):
    try:
        proposal = propose_exchange(resident_for_account(request.user),int(request.POST.get('offered','')),int(request.POST.get('requested','')))
        messages.success(request,'Solicitação enviada. Falta a confirmação do outro residente.')
        if warning := proposal.schedule_warning:
            messages.warning(request, warning)
    except (ValidationError,ValueError) as error:
        messages.error(request,'; '.join(error.messages) if isinstance(error,ValidationError) else 'Escolha dois plantões válidos.')
    return redirect('/?tab=requests&box=sent')
@login_required
@require_POST
def respond(request,pk,action):
    get_object_or_404(Exchange.objects.filter(Q(proposer=resident_for_account(request.user))|Q(recipient=resident_for_account(request.user))),pk=pk)
    try:
        respond_exchange(resident_for_account(request.user),pk,action)
        messages.success(request,'Solicitação atualizada.')
    except ValidationError as error:
        messages.error(request,'; '.join(error.messages))
    return redirect('/?tab=requests&box=sent' if action=='cancel' else '/?tab=requests&box=received')

@login_required
@require_POST
def toggle_interest(request, pk):
    person=resident_for_account(request.user)
    get_object_or_404(Shift,pk=pk,resident=person,active=True,starts_at__gt=timezone.now())
    from .services import set_exchange_interest
    try:
        desired = {'publish': True, 'withdraw': False}.get(request.POST.get('action'))
        topic=set_exchange_interest(person,pk,desired)
        if topic:
            messages.success(request,'Atividade publicada no fórum. Os colegas da sua turma de troca podem enviar propostas.')
            return redirect('forum_topic',pk=topic.pk)
        messages.success(request,'Interesse retirado do mural.')
    except ValidationError as error:
        messages.error(request,'; '.join(error.messages))
    return redirect('dashboard')

@login_required
@require_POST
def allocation_propose(request):
    from .services import propose_allocation
    try:
        propose_allocation(resident_for_account(request.user),int(request.POST.get('mine','')),int(request.POST.get('theirs','')),
            mine_follow_up_id=int(request.POST.get('mine_follow_up') or 0) or None,
            theirs_follow_up_id=int(request.POST.get('theirs_follow_up') or 0) or None)
        messages.success(request,'Divisão proposta. Aguarde o aceite do colega para atualizar o calendário.')
    except (ValidationError,ValueError) as error:
        messages.error(request,'; '.join(error.messages) if isinstance(error,ValidationError) else 'Escolha duas atividades válidas.')
    return redirect('/?tab=requests&box=sent')

@login_required
@require_POST
def allocation_supplement(request, pk):
    from .models import Allocation
    from .services import propose_supplement
    person = resident_for_account(request.user)
    get_object_or_404(Allocation.objects.filter(Q(proposer=person) | Q(recipient=person)), pk=pk)
    try:
        propose_supplement(person, pk, int(request.POST.get('mine_follow_up') or 0) or None,
                           int(request.POST.get('theirs_follow_up') or 0) or None)
    except (ValueError, ValidationError) as error:
        messages.error(request, '; '.join(error.messages) if isinstance(error, ValidationError) else 'Confira o setor da tarde.')
        return redirect('/?tab=requests&box=history')
    messages.success(request, 'Complemento enviado ao colega para aceite.')
    return redirect('/?tab=requests&box=sent')


@login_required
@require_POST
def allocation_respond(request,pk,action):
    from .models import Allocation
    from .services import respond_allocation
    get_object_or_404(Allocation.objects.filter(Q(proposer=resident_for_account(request.user))|Q(recipient=resident_for_account(request.user))),pk=pk)
    try:
        respond_allocation(resident_for_account(request.user),pk,action)
        messages.success(request,'Divisão atualizada. As definições aceitas já aparecem no calendário final.')
    except ValidationError as error: messages.error(request,'; '.join(error.messages))
    return redirect('/?tab=requests&box=sent' if action=='cancel' else '/?tab=requests&box=received')

@login_required
def calendar_view(request):
    import calendar
    from datetime import date,datetime,time,timedelta
    today=timezone.localdate()
    try:
        month=date.fromisoformat(request.GET.get('month',today.strftime('%Y-%m'))+'-01')
        if month.year in [1,9999]:month=today.replace(day=1)
    except ValueError: month=today.replace(day=1)
    next_month=(month+timedelta(days=32)).replace(day=1)
    shifts=Shift.objects.filter(active=True,starts_at__gte=timezone.make_aware(datetime.combine(month,time.min)),starts_at__lt=timezone.make_aware(datetime.combine(next_month,time.min))).select_related('resident')
    if request.GET.get('all')!='1': shifts=shifts.filter(resident=resident_for_account(request.user))
    days={}
    for shift in shifts:
        day=timezone.localtime(shift.starts_at).day
        days.setdefault(day,[]).append(shift)
    from .presentation import month_sector_groups
    weeks=[[(day,month_sector_groups(days.get(day,[]))) for day in week] for week in calendar.monthcalendar(month.year,month.month)]
    return render(request,'calendar.html',{'weeks':weeks,'month':month,'previous_month':(month-timedelta(days=1)).replace(day=1),'next_month':(month+timedelta(days=32)).replace(day=1),'today':today,'has_shifts':bool(days)})

@login_required
def calendar_ics(request):
    from django.http import HttpResponse
    from .calendar_feeds import serialize_calendar
    shifts=Shift.objects.filter(active=True,resident=resident_for_account(request.user))
    response=HttpResponse(serialize_calendar(shifts),content_type='text/calendar; charset=utf-8')
    response['Content-Disposition']='attachment; filename="minha-escala.ics"'
    response['Cache-Control']='private, no-store'
    return response

@login_required
@require_POST
def link_resident(request):
    from django.http import HttpResponseForbidden
    from django.contrib.auth import get_user_model
    from django.db import IntegrityError, transaction
    from .models import ResidentAccess
    if not request.user.is_superuser:
        return HttpResponseForbidden('Somente o administrador pode vincular uma conta.')
    try:
        pk=int(request.POST.get('resident',''))
    except ValueError:
        messages.error(request,'Selecione seu nome de residente.')
        return redirect('dashboard')
    target=get_object_or_404(operational_residents(),pk=pk)
    try:
        with transaction.atomic():
            if ResidentAccess.objects.filter(resident=target).exclude(account=request.user).exists():
                raise ValidationError('Este residente já está vinculado a outra conta.')
            if target.pk==request.user.pk:
                ResidentAccess.objects.filter(account=request.user).delete()
            else:
                ResidentAccess.objects.update_or_create(account=request.user,defaults={'resident':target})
        messages.success(request,'Sua conta foi vinculada ao residente selecionado.')
    except (ValidationError,IntegrityError):
        messages.error(request,'Este residente já está vinculado a outra conta.')
    return redirect('dashboard')

@login_required
@require_POST
def register_source(request):
    from django.http import HttpResponseForbidden
    from urllib.parse import urlparse
    import re
    from .models import SheetSource
    if not request.user.is_superuser:
        return HttpResponseForbidden('Somente o administrador pode adicionar planilhas.')
    value=request.POST.get('url','').strip()
    source_format=request.POST.get('format','weekly')
    if source_format not in ['weekly','cinderelas','plantoes']:
        messages.error(request,'Selecione um formato de planilha válido.')
        return redirect('/?tab=sources')
    parsed=urlparse(value)
    if parsed.scheme:
        match=re.fullmatch(r'/spreadsheets/d/([A-Za-z0-9_-]{20,100})(?:/.*)?',parsed.path)
        sheet_id=match.group(1) if parsed.scheme=='https' and parsed.hostname=='docs.google.com' and match else ''
    else: sheet_id=value if re.fullmatch(r'[A-Za-z0-9_-]{20,100}',value) else ''
    if not sheet_id:
        messages.error(request,'Cole um link válido de uma planilha Google Sheets.')
    else:
        source,created=SheetSource.objects.get_or_create(spreadsheet_id=sheet_id,defaults={'name':request.POST.get('name','').strip()[:200],'format':source_format})
        if source.format!=source_format:
            if SyncState.objects.filter(source=sheet_id,last_success__isnull=False).exists():
                messages.error(request,'Esta fonte já foi importada com outro formato. Revise o cadastro antes de alterar.')
                return redirect('/?tab=sources')
            source.format=source_format;source.save(update_fields=['format'])
        if not source.enabled:
            source.enabled=True;source.save(update_fields=['enabled'])
        messages.success(request,'Planilha cadastrada para a próxima leitura diária. Use Atualizar agora para antecipar.')
    return redirect('/?tab=sources')


def forum_exchange_context(person):
    future=Shift.objects.filter(active=True,starts_at__gt=timezone.now(),requires_reconciliation=False).select_related('resident')
    return {'resident_user':person,'tab':'forum','offered':[],'requested':[],'future_count':future.exists(),'has_offered':future.filter(resident=person).exists(),'has_requested':future.exclude(resident=person).exists()}

@login_required
def forum(request):
    from django.core.paginator import Paginator
    from django.db.models import F,Count
    from .models import ExchangeTopic
    person=resident_for_account(request.user)
    open_topics=ExchangeTopic.objects.filter(closed_at__isnull=True,shift__active=True,shift__wants_exchange=True,shift__starts_at__gt=timezone.now(),poster_id=F('shift__resident_id'))
    mine=request.GET.get('mine')=='1'
    topics=ExchangeTopic.objects.filter(poster=person) if mine else open_topics
    sector=request.GET.get('sector','')
    if sector: topics=topics.filter(shift__sector=sector)
    shift_id=request.GET.get('shift','')
    if shift_id.isdigit(): topics=topics.filter(shift_id=int(shift_id))
    context=forum_exchange_context(person)
    context.update({'topics':Paginator(topics.select_related('poster','shift__resident').annotate(comment_count=Count('comments')).order_by('-published_at','-pk'),12).get_page(request.GET.get('page')),'mine':mine,'open_count':open_topics.count(),'own_count':open_topics.filter(poster=person).count(),'sectors':open_topics.order_by('shift__sector').values_list('shift__sector',flat=True).distinct()})
    return render(request,'forum.html',context)

@login_required
def forum_topic(request,pk):
    from django.core.paginator import Paginator
    from .models import ExchangeTopic
    topic=get_object_or_404(ExchangeTopic.objects.select_related('poster','shift__resident'),pk=pk)
    person=resident_for_account(request.user)
    context=forum_exchange_context(person)
    context.update({'topic':topic,'topic_open':topic.is_open,
                    'can_negotiate':topic.is_open and negotiable_shifts(person, exchange_years(person)).filter(pk=topic.shift_id).exists(),'comments':Paginator(topic.comments.select_related('author'),30).get_page(request.GET.get('page'))})
    return render(request,'forum_topic.html',context)

@login_required
@require_POST
def forum_comment(request,pk):
    from .models import ExchangeTopic
    from .services import add_forum_comment
    get_object_or_404(ExchangeTopic,pk=pk)
    try:
        comment=add_forum_comment(resident_for_account(request.user),pk,request.POST.get('text',''))
        messages.success(request,'Comentário publicado.')
        from django.urls import reverse
        page=(comment.topic.comments.count()+29)//30
        return redirect(reverse('forum_topic',args=[pk])+f'?page={page}#comment-{comment.pk}')
    except ValidationError as error:
        messages.error(request,'; '.join(error.messages))
    return redirect('forum_topic',pk=pk)

@login_required
@require_POST
def forum_withdraw(request,pk):
    from .models import ExchangeTopic
    from .services import withdraw_forum_topic
    person=resident_for_account(request.user)
    get_object_or_404(ExchangeTopic,pk=pk,poster=person)
    try:
        withdraw_forum_topic(person,pk)
        messages.success(request,'Publicação encerrada. O histórico da conversa foi mantido.')
    except ValidationError as error:
        messages.error(request,'; '.join(error.messages))
    return redirect('forum_topic',pk=pk)

@login_required
def live_status(request):
    from django.http import JsonResponse
    from .live import data_revision
    response=JsonResponse({'revision':data_revision(resident_for_account(request.user))})
    response['Cache-Control']='private, no-store'
    return response

@login_required
@require_POST
@sensitive_post_parameters('password1','password2')
def create_resident_account(request):
    from django.http import HttpResponseForbidden
    from django.db import transaction,IntegrityError
    from django.contrib.auth import get_user_model
    from .models import ResidentAccess
    from .forms import ResidentAccountForm
    if not request.user.is_superuser:return HttpResponseForbidden('Somente o administrador pode criar contas.')
    form=ResidentAccountForm(request.POST)
    if form.is_valid():
        try:
            with transaction.atomic():
                resident=get_user_model().objects.select_for_update().get(pk=form.cleaned_data['resident'].pk)
                if resident.has_usable_password() or ResidentAccess.objects.filter(resident=resident).exists():
                    raise ValidationError('Este residente já possui acesso individual.')
                account=form.save(commit=False)
                account.first_name=resident.first_name;account.last_name=resident.last_name
                account.email=form.cleaned_data['username']
                account.save()
                ResidentAccess.objects.create(account=account,resident=resident)
            messages.success(request,'Conta individual criada. Entregue o usuário e a senha diretamente ao residente.')
            return redirect('/?tab=accounts')
        except (ValidationError,IntegrityError):form.add_error(None,'O usuário ou residente já possui uma conta. Atualize a página e confira os acessos.')
    return dashboard(request,account_form=form)

@login_required
@require_POST
@sensitive_post_parameters('contacts')
def import_resident_contacts(request):
    from django.http import HttpResponseForbidden
    from django.db import IntegrityError
    from .contacts import contact_preview,apply_contacts,restore_contact
    if not request.user.is_superuser:return HttpResponseForbidden('Somente o administrador pode importar contatos.')
    text=request.POST.get('contacts','')
    rows=[]
    try:
        if 'restore' in request.POST:
            index, resident_id, account_id = map(int, request.POST['restore'].split(':'))
            restore_contact(text, index, resident_id, account_id, request.user)
            messages.success(request,'Vínculo restaurado. O primeiro acesso já pode ser solicitado.')
            return redirect('/?tab=accounts')
        if request.POST.get('action')=='apply':
            selected={int(value) for value in request.POST.getlist('selected')}
            accounts=apply_contacts(text,selected)
            messages.success(request,f'{len(accounts)} acessos configurados por e-mail. Senhas existentes foram preservadas.')
            return redirect('/?tab=accounts')
        rows=contact_preview(text)
    except (ValidationError,ValueError,IntegrityError) as error:
        try:
            rows=contact_preview(text)
        except ValidationError:
            rows=[]
        message='; '.join(error.messages) if isinstance(error,ValidationError) else 'Não foi possível aplicar a tabela. Confira a prévia e os conflitos de contas.'
        messages.error(request,message)
    return render(request,'contacts_preview.html',{'tab':'accounts','contact_text':text,'contact_rows':rows})

@login_required
@require_POST
def account_activation_link(request,pk):
    from django.http import HttpResponseForbidden
    from django.contrib.auth import get_user_model
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.http import urlsafe_base64_encode
    from django.utils.encoding import force_bytes
    from django.urls import reverse
    if not request.user.is_superuser:return HttpResponseForbidden('Somente o administrador pode gerar links de primeiro acesso.')
    account=get_object_or_404(get_user_model(),pk=pk,is_active=True)
    from .identity import is_account_enabled
    if not is_account_enabled(account):
        messages.error(request,'Esta identidade não está habilitada para acesso individual. Confira o vínculo do residente.')
        return redirect('/?tab=accounts')
    if account.has_usable_password():
        messages.error(request,'Esta conta já tem senha. O login por e-mail mantém a senha existente.')
        return redirect('/?tab=accounts')
    link=request.build_absolute_uri(reverse('activate_account',kwargs={'uidb64':urlsafe_base64_encode(force_bytes(account.pk)),'token':default_token_generator.make_token(account)}))
    response=render(request,'activation_link.html',{'tab':'accounts','activation_url':link,'activation_account':account})
    response['Cache-Control']='private, no-store'
    response['Referrer-Policy']='same-origin'
    return response

from django.contrib.auth.views import PasswordResetConfirmView
class ActivateResidentAccount(PasswordResetConfirmView):
    template_name='registration/activate_account.html'
    def get_user(self,uidb64):
        user=super().get_user(uidb64)
        from .identity import is_account_enabled
        return user if user and is_account_enabled(user) and not user.has_usable_password() else None
