from django.conf import settings
from django.db import models
from django.utils import timezone
from urllib.parse import quote
import re
import unicodedata

def is_rest_sector(value):
    value=unicodedata.normalize("NFKD",value).encode("ascii","ignore").decode().lower()
    return "pos plantao" in re.sub(r"[^a-z0-9]+"," ",value)

class Shift(models.Model):
    category = models.CharField(max_length=20, choices=[('regular','Atividade'),('cinderela','Cinderela'),('night','Noturno / 24h'),('weekend','Diurno / fim de semana')], default='regular')
    resident_group = models.CharField(max_length=20, blank=True)
    source_tab = models.CharField(max_length=100, default='Espelho Semanal')
    source_snapshot = models.JSONField(default=dict)
    requires_reconciliation = models.BooleanField(default=False)
    external_id = models.CharField(max_length=120, unique=True)
    wants_exchange = models.BooleanField(default=False)
    source = models.CharField(max_length=100,blank=True)
    source_cell = models.CharField(max_length=30,blank=True)
    active = models.BooleanField(default=True)
    resident = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    sector = models.CharField(max_length=120)
    source_background = models.CharField(max_length=7, blank=True, default='')
    source_foreground = models.CharField(max_length=7, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    class Meta:
        ordering = ['starts_at']
        indexes = [
            models.Index(fields=['starts_at'], condition=models.Q(active=True), name='shift_active_start'),
            models.Index(fields=['resident', 'starts_at'], condition=models.Q(active=True), name='shift_resident_active_start'),
            models.Index(fields=['source', 'active'], name='shift_source_active'),
        ]
        constraints = [models.CheckConstraint(condition=models.Q(ends_at__gt=models.F('starts_at')),name='positive_shift_duration')]
    @property
    def source_url(self):
        return f"https://docs.google.com/spreadsheets/d/{self.source}/edit?range="+quote("'"+self.source_tab.replace("'","''")+"'!"+self.source_cell) if self.source and self.source_cell else ''
    @property
    def display_sector(self):
        from .presentation import sector_label
        return sector_label(self.sector)

    def __str__(self):
        return f'{self.resident.get_full_name() or self.resident.username} · {timezone.localtime(self.starts_at):%d/%m %H:%M} · {self.display_sector}'
class Exchange(models.Model):
    offered = models.ForeignKey(Shift,on_delete=models.PROTECT,related_name='offers')
    requested = models.ForeignKey(Shift,on_delete=models.PROTECT,related_name='requests', null=True, blank=True)
    initiated_by_receiver = models.BooleanField(default=False)
    proposer = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='proposals')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='received_proposals')
    status = models.CharField(max_length=12,choices=[('pending','Aguardando confirmação'),('accepted','Aceita'),('rejected','Recusada'),('cancelled','Cancelada'),('reverted','Desfeita na planilha')],default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True,blank=True)
    source_reverted_at = models.DateTimeField(null=True,blank=True)
    @property
    def is_transfer(self):
        return self.requested_id is None

    @property
    def schedule_warning(self):
        from .services import ON_CALL_CATEGORIES, _overlap_message
        if self.status != 'pending' or self.offered.category not in ON_CALL_CATEGORIES:
            return ''
        incoming = [(self.taker, self.offered)] if self.is_transfer else [
            (self.proposer, self.requested), (self.recipient, self.offered)]
        return ' '.join(filter(None, (
            _overlap_message(person, shift, excluded_ids=(self.offered_id, self.requested_id))
            for person, shift in incoming
        )))

    @property
    def giver(self):
        return self.recipient if self.initiated_by_receiver else self.proposer

    @property
    def taker(self):
        return self.proposer if self.initiated_by_receiver else self.recipient

    @property
    def is_expired(self):
        if self.status != 'pending':
            return False
        first_start = self.offered.starts_at if self.is_transfer else min(self.offered.starts_at, self.requested.starts_at)
        return first_start <= timezone.now()

    class Meta:
        ordering = ['-created_at']
        constraints = [models.CheckConstraint(condition=models.Q(initiated_by_receiver=False) | models.Q(requested__isnull=True),
                                              name='only_transfer_initiated_by_receiver')]

class RotationActivity(models.Model):
    external_id = models.CharField(max_length=120,unique=True)
    source = models.CharField(max_length=100)
    resident = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    date = models.DateField()
    period = models.CharField(max_length=30)
    activity = models.CharField(max_length=250)
    group = models.CharField(max_length=30)
    class Meta:
        ordering = ['date','period','resident__username']

class SyncState(models.Model):
    @property
    def reconciliation_count(self):
        match = re.search(r'(\d+) exigem conciliação', self.summary)
        return int(match.group(1)) if match else 0
    source = models.CharField(max_length=100,unique=True)
    last_success = models.DateTimeField(null=True,blank=True)
    summary = models.CharField(max_length=250,blank=True)

class SharedActivity(models.Model):
    source_tab = models.CharField(max_length=100, default='Espelho Semanal')
    source_cell = models.CharField(max_length=30,blank=True)
    active = models.BooleanField(default=True)
    allocated_to = models.ForeignKey(settings.AUTH_USER_MODEL,null=True,blank=True,on_delete=models.PROTECT,related_name='allocated_activities')
    external_id = models.CharField(max_length=120,unique=True)
    source = models.CharField(max_length=100)
    residents = models.ManyToManyField(settings.AUTH_USER_MODEL)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    sector = models.CharField(max_length=120)
    source_background = models.CharField(max_length=7, blank=True, default='')
    source_foreground = models.CharField(max_length=7, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    @property
    def source_url(self):
        return f"https://docs.google.com/spreadsheets/d/{self.source}/edit?range="+quote("'"+self.source_tab.replace("'","''")+"'!"+self.source_cell) if self.source and self.source_cell else ''
    @property
    def display_sector(self):
        from .presentation import sector_label
        return sector_label(self.sector)

    def __str__(self):
        return f'{timezone.localtime(self.starts_at):%d/%m %H:%M} · {self.display_sector}'
    class Meta:
        ordering = ['starts_at','sector']
        indexes = [
            models.Index(fields=['starts_at'], condition=models.Q(active=True), name='shared_active_start'),
            models.Index(fields=['source', 'active'], name='shared_source_active'),
        ]

class Allocation(models.Model):
    proposer = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='allocation_proposals')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='allocation_inbox')
    mine = models.ForeignKey(SharedActivity,on_delete=models.PROTECT,related_name='mine_proposals')
    theirs = models.ForeignKey(SharedActivity,on_delete=models.PROTECT,related_name='their_proposals')
    mine_follow_up = models.ForeignKey(SharedActivity, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    theirs_follow_up = models.ForeignKey(SharedActivity, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='supplements')

    @property
    def extra_rows(self):
        rows = []
        if self.mine_follow_up_id:
            rows.append((self.mine_follow_up, self.proposer))
        if self.theirs_follow_up_id:
            rows.append((self.theirs_follow_up, self.recipient))
        return rows

    class Meta:
        constraints = [models.UniqueConstraint(fields=['parent'], condition=models.Q(status__in=['pending', 'accepted']),
                                              name='one_open_allocation_supplement')]

    status = models.CharField(max_length=12,choices=[choice for choice in Exchange._meta.get_field('status').choices if choice[0]!='reverted'],default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True,blank=True)
    @property
    def is_expired(self):
        return not self.parent_id and self.status=='pending' and min(self.mine.starts_at,self.theirs.starts_at)<=timezone.now()

class ResidentAccess(models.Model):
    account = models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name='resident_access')
    resident = models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='access_account')
    def __str__(self):
        return f'{self.account} → {self.resident.get_full_name() or self.resident.username}'

class IncompleteActivity(models.Model):
    source_tab = models.CharField(max_length=100, default='Espelho Semanal')
    @property
    def is_rest(self): return is_rest_sector(self.sector)
    external_id = models.CharField(max_length=120,unique=True)
    source = models.CharField(max_length=100)
    source_cell = models.CharField(max_length=30)
    date = models.DateField()
    residents = models.ManyToManyField(settings.AUTH_USER_MODEL)
    sector = models.CharField(max_length=120)
    source_background = models.CharField(max_length=7, blank=True, default='')
    source_foreground = models.CharField(max_length=7, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    raw_time = models.CharField(max_length=100,blank=True)
    class Meta:
        ordering=['date','sector']
    @property
    def source_url(self):
        return f"https://docs.google.com/spreadsheets/d/{self.source}/edit?range="+quote("'"+self.source_tab.replace("'","''")+"'!"+self.source_cell)

class DriveFolder(models.Model):
    folder_id = models.CharField(max_length=100,unique=True)
    name = models.CharField(max_length=200,blank=True)
    enabled = models.BooleanField(default=True)
    last_success = models.DateTimeField(null=True,blank=True)
    error = models.CharField(max_length=250,blank=True)
    def __str__(self): return self.name or self.folder_id

class SheetSource(models.Model):
    format = models.CharField(max_length=20, choices=[('weekly','Escala semanal'),('cinderelas','Cinderelas 18–24'),('plantoes','Plantões completos')], default='weekly')
    warnings = models.TextField(blank=True)
    spreadsheet_id = models.CharField(max_length=100,unique=True)
    name = models.CharField(max_length=200,blank=True)
    folder = models.ForeignKey(DriveFolder,null=True,blank=True,on_delete=models.SET_NULL)
    enabled = models.BooleanField(default=True)
    error = models.CharField(max_length=250,blank=True)
    def __str__(self): return self.name or self.spreadsheet_id

class ExchangeTopic(models.Model):
    shift = models.ForeignKey(Shift,on_delete=models.PROTECT,related_name='exchange_topics')
    poster = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='forum_topics')
    published_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=['-published_at','-pk']
        constraints=[models.UniqueConstraint(fields=['shift'],condition=models.Q(closed_at__isnull=True),name='one_open_exchange_topic_per_shift')]
    @property
    def is_open(self):
        return self.closed_at is None and self.shift.active and self.shift.wants_exchange and self.shift.resident_id==self.poster_id and self.shift.starts_at>timezone.now()

class ForumComment(models.Model):
    topic = models.ForeignKey(ExchangeTopic,on_delete=models.CASCADE,related_name='comments')
    author = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='forum_comments')
    text = models.CharField(max_length=600)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=['created_at','pk']


class CalendarSubscription(models.Model):
    resident = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='calendar_subscription')
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name='calendar_subscriptions')
    token_digest = models.CharField(max_length=64, unique=True)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(auto_now=True)


class Notification(models.Model):
    resident = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='schedule_notifications')
    kind = models.CharField(max_length=20, choices=[('schedule', 'Alteração de escala'), ('request', 'Solicitação recebida'), ('reminder', 'Lembrete')])
    title = models.CharField(max_length=160)
    message = models.TextField()
    payload = models.JSONField(default=dict)
    link = models.CharField(max_length=500, blank=True)
    dedup_key = models.CharField(max_length=160, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    @property
    def display_message(self):
        changes=self.payload.get('changes') if isinstance(self.payload,dict) else None
        if self.kind=='schedule' and isinstance(changes,list) and changes and all(
            isinstance(item,dict) and item.get('action') in ['added','removed','updated'] and all(
                isinstance(item.get(side),dict) and all(field in item[side] for field in ['date','sector','status'])
                for side in (['before','after'] if item['action']=='updated' else ['after'] if item['action']=='added' else ['before'])) for item in changes):
            from .changes import _message
            return _message(changes)
        return self.message

    @property
    def display_at(self):
        from django.utils.dateparse import parse_datetime
        value = self.payload.get('last_reminded_at') if isinstance(self.payload, dict) else None
        try:
            latest = parse_datetime(value) if isinstance(value, str) else None
        except ValueError:
            latest = None
        return latest if latest and timezone.is_aware(latest) else self.created_at

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['resident', 'read_at'], name='notification_resident_unread')]


class SyncHeartbeat(models.Model):
    key = models.CharField(max_length=30, primary_key=True, default='sheets')
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True)
    running = models.BooleanField(default=False)
    total_sources = models.PositiveIntegerField(default=0)
    processed_sources = models.PositiveIntegerField(default=0)
    failed_sources = models.PositiveIntegerField(default=0)
    discovery_failed = models.BooleanField(default=False)
    refresh_requested_at = models.DateTimeField(null=True, blank=True)


class LoginAttempt(models.Model):
    # Keyed HMACs only: no login names, passwords, or IP addresses are stored.
    key = models.CharField(max_length=64, primary_key=True)
    window_started = models.DateTimeField()
    failures = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=['window_started'], name='login_attempt_expiry')]


class SheetsEditorConnection(models.Model):
    key = models.CharField(max_length=20, primary_key=True, default='pilot')
    email = models.EmailField()
    encrypted_refresh_token = models.TextField()
    connected_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    connected_at = models.DateTimeField(auto_now=True)


class SheetsWritePilot(models.Model):
    key = models.CharField(max_length=20, primary_key=True, default='pilot')
    source = models.ForeignKey(SheetSource, on_delete=models.PROTECT)
    enabled = models.BooleanField(default=False)
    configured_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class SheetsWritePreview(models.Model):
    exchange = models.ForeignKey(Exchange, on_delete=models.PROTECT, null=True, blank=True)
    bundle = models.ForeignKey('BundleExchange', on_delete=models.PROTECT, null=True, blank=True)
    allocation = models.ForeignKey(Allocation, on_delete=models.PROTECT, null=True, blank=True)
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    source = models.ForeignKey(SheetSource, on_delete=models.PROTECT)
    plan = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=20, default='preview', choices=[('preview','Aguardando conferência'),('writing','Enviando'),('done','Gravada'),('reverted','Desfeita na planilha'),('conflict','Conferir divergência'),('unknown','Resultado a conferir')])
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=250, blank=True)

    @property
    def decision_label(self):
        if self.exchange_id and self.plan.get('decision_type') == 'transfer':
            return f'Repasse #{self.exchange_id}'
        if self.allocation_id:
            return f'Divisão da dupla #{self.allocation_id}'
        return f'Troca de conjunto #{self.bundle_id}' if self.bundle_id else f'Troca #{self.exchange_id}'

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(exchange__isnull=False, bundle__isnull=True, allocation__isnull=True)
                       | models.Q(exchange__isnull=True, bundle__isnull=False, allocation__isnull=True)
                       | models.Q(exchange__isnull=True, bundle__isnull=True, allocation__isnull=False)),
            name='sheets_preview_one_decision',
        )]


class BundleExchange(models.Model):
    """A reviewed exchange of one or more regular activities on each side."""
    proposer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='bundle_proposals')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='bundle_inbox')
    mode = models.CharField(max_length=12, choices=[('day','Dia inteiro de estágios'),('selected','Atividades escolhidas')])
    status = models.CharField(max_length=12, choices=Exchange._meta.get_field('status').choices, default='pending')
    snapshot = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    source_reverted_at = models.DateTimeField(null=True, blank=True)
    proposer_acknowledged_at = models.DateTimeField()
    recipient_acknowledged_at = models.DateTimeField(null=True, blank=True)
    shifts = models.ManyToManyField(Shift, through='BundleExchangeItem', related_name='bundle_exchanges')

    @property
    def is_expired(self):
        from django.utils.dateparse import parse_datetime
        value = self.snapshot.get('earliest_start')
        try:
            starts_at = parse_datetime(value) if isinstance(value,str) else None
        except ValueError:
            starts_at = None
        return self.status=='pending' and (starts_at is None or starts_at <= timezone.now())

    class Meta:
        ordering = ['-created_at','-pk']
        indexes = [models.Index(fields=['status','recipient'],name='bundle_status_recipient')]


class BundleExchangeItem(models.Model):
    exchange = models.ForeignKey(BundleExchange, on_delete=models.CASCADE, related_name='items')
    shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name='bundle_items')
    side = models.CharField(max_length=10, choices=[('offered','Oferecida'),('requested','Solicitada')])
    original_owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='bundle_original_items')

    class Meta:
        ordering = ['side','shift__starts_at','pk']
        constraints = [models.UniqueConstraint(fields=['exchange','shift'],name='bundle_unique_shift')]


class SheetsSourceCheck(models.Model):
    """Audit of an authenticated, read-only check of a previously confirmed write."""
    preview = models.ForeignKey(SheetsWritePreview, on_delete=models.PROTECT, related_name='source_checks')
    account = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, choices=[('current','Troca mantida na planilha'),('reverted','Desfeita na planilha'),('conflict','Conferir divergência'),('unavailable','Não foi possível conferir')])
    message = models.CharField(max_length=250)
    restored_shift_ids = models.JSONField(default=list)
    source_digest = models.CharField(max_length=64, blank=True)
    verified_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-verified_at', '-pk']


class AccessRequest(models.Model):
    email = models.EmailField()
    account = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='access_requests')
    password_hash = models.CharField(max_length=128)
    status = models.CharField(max_length=12, default='pending', choices=[('pending','Aguardando aprovação'),('approved','Aprovado'),('rejected','Recusado')])
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='reviewed_access_requests')
    class Meta:
        ordering=['-created_at','-pk']
        constraints=[models.UniqueConstraint(fields=['email'],condition=models.Q(status='pending'),name='one_pending_access_email')]


class SupportEvent(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    action = models.CharField(max_length=60)
    object_type = models.CharField(max_length=30)
    object_id = models.PositiveIntegerField()
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)
    @property
    def object_label(self):
        return {'accessrequest':'Solicitação de acesso','user':'Conta','exchange':'Troca individual',
                'bundleexchange':'Troca de estágios','allocation':'Divisão da dupla','sheetsource':'Fonte'}.get(self.object_type,'Registro')
    class Meta:
        ordering=['-created_at','-pk']
