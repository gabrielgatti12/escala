"""Local index of accepted exchanges awaiting an administrator's Sheets review."""
from django.core.paginator import Paginator
from django.db.models import Count, F, Min, OuterRef, Q, Subquery, Value
from django.utils import timezone

from .models import Allocation, BundleExchange, Exchange, SheetSource, SheetsWritePreview
from .sheets_write import PREVIEW_LIFETIME


def pending_writes(now):
    sources = SheetSource.objects.filter(enabled=True)
    weekly = sources.filter(format='weekly').values('spreadsheet_id')
    supported = sources.filter(format__in=['weekly', 'cinderelas', 'plantoes']).values('spreadsheet_id')
    singles = Exchange.objects.filter(
        Q(requested__source=F('offered__source'), requested__active=True, requested__starts_at__gt=now)
        | Q(requested__isnull=True, offered__source__in=sources.filter(format__in=['plantoes','cinderelas']).values('spreadsheet_id')),
        status='accepted', offered__source__in=supported, offered__active=True, offered__starts_at__gt=now,
    )
    bundles = BundleExchange.objects.filter(status='accepted').annotate(
        source_count=Count('shifts__source', distinct=True), source_id=Min('shifts__source'),
        first_start=Min('shifts__starts_at'),
    ).filter(source_count=1, source_id__in=weekly, first_start__gt=now).exclude(shifts__active=False)

    allocations = Allocation.objects.filter(status='accepted', mine__source__in=weekly,
                                             theirs__source=F('mine__source'))

    def decisions(query, kind):
        return (query.exclude(sheetswritepreview__state__in=['done', 'reverted'])
                .order_by().annotate(kind=Value(kind)).values('pk', 'resolved_at', 'kind'))

    return decisions(singles, 'exchange').union(decisions(bundles, 'bundle'), decisions(allocations, 'allocation'), all=True).order_by('resolved_at', 'kind', 'pk')


def review_page(account, page_number):
    now = timezone.now()
    page = Paginator(pending_writes(now), 20).get_page(page_number)
    rows = list(page.object_list)
    preview_ids = set()
    for kind, model in [('exchange', Exchange), ('bundle', BundleExchange), ('allocation', Allocation)]:
        ids = [row['pk'] for row in rows if row['kind'] == kind]
        latest = SheetsWritePreview.objects.filter(**{kind: OuterRef('pk')}).order_by('-pk')
        decisions = model.objects.select_related('proposer', 'recipient').annotate(last_preview=Subquery(latest.values('pk')[:1]))
        if kind == 'exchange':
            decisions = decisions.select_related('offered', 'requested')
        elif kind == 'allocation':
            decisions = decisions.select_related('mine', 'theirs', 'mine_follow_up', 'theirs_follow_up')
        else:
            decisions = decisions.prefetch_related('items__shift')
        items = decisions.in_bulk(ids)
        for row in rows:
            if row['kind'] == kind:
                row['decision'] = items[row['pk']]
                preview_ids.add(row['decision'].last_preview)
    previews = SheetsWritePreview.objects.defer('plan').in_bulk(preview_ids - {None})
    for row in rows:
        preview = previews.get(row['decision'].last_preview)
        row['preview'] = preview
        row['open_preview'] = (preview and preview.account_id == account.pk and preview.state == 'preview'
                               and preview.created_at >= now - PREVIEW_LIFETIME)
        row['sending'] = (preview and preview.state == 'writing'
                          and (preview.started_at or preview.created_at) >= now - PREVIEW_LIFETIME)
    page.object_list = rows
    return page
