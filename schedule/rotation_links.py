"""Resolve explicit arrows within one pair's weekly sheet, date and tab."""
import re
from collections import defaultdict

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.text import slugify

from .models import Allocation, SharedActivity, Shift


# Abbreviations used in the sector headers and the arrows of Espelho Semanal.
ALIASES = {
    'ambulatorio geral patologia': {'amb geral', 'patologia'},
    'ambulatorio estrabismo instituto': {'amb estrabismo sus'},
    'ambulatorio estrabismo belem': {'amb geral belem', 'amb estrabismo belem'},
    'cc leonardo pinheiro': {'cc leo pinheiro'},
    'usg instituto': {'usg'},
    'wet lab centro de estudos': {'wet lab'},
    'wet lab latinofarma': {'wet lab'},
    'cc glaucoma gisele': {'cc glaucoma'},
    'sala milena abdalla': {'sala milena'},
    'sala gisele pre e pos op': {'sala gisele'},
    'ambulatorio uveite instituto': {'amb uveite sus'},
    'ambulatorio uveite hospital': {'amb uveite belem'},
}
ARROW = re.compile(r'^\s*(<-+|←|-+>|→)\s*(.+?)\s*$')


def names(sector):
    name = slugify(sector.split('·')[-1]).replace('-', ' ')
    return {name, name.replace('ambulatorio ', 'amb ')} | ALIASES.get(name, set())


def linked_rows(group):
    """Map starting rows to their continuation. Unresolved arrows require review."""
    edges = set()
    blocked = set()
    labels = {a.pk: names(a.sector) for a in group}
    for row in group:
        arrow = ARROW.fullmatch(row.notes or '')
        if not arrow:
            continue
        forward = arrow[1].endswith(('>', '→'))
        target = slugify(arrow[2]).replace('-', ' ')
        matches = [other for other in group if other.pk != row.pk and target in labels[other.pk]
                   and (row.ends_at <= other.starts_at if forward else other.ends_at <= row.starts_at)]
        if len(matches) == 1:
            other = matches[0]
            edges.add((row.pk, other.pk) if forward else (other.pk, row.pk))
        else:
            blocked.add(row.pk)
            blocked.update(other.pk for other in matches)
    incoming, outgoing = defaultdict(set), defaultdict(set)
    for start, end in edges:
        outgoing[start].add(end)
        incoming[end].add(start)
    # Conflicting arrows and longer chains cannot be represented as two blocks.
    for start, end in edges:
        if len(outgoing[start]) > 1 or len(incoming[end]) > 1 or incoming[start] or outgoing[end]:
            blocked.update((start, end))
    for start, end in edges:
        if start in blocked or end in blocked:
            blocked.update((start, end))
    by_id = {a.pk: a for a in group}
    return {s: by_id[e] for s, e in edges if s not in blocked and e not in blocked}, blocked


def continuations(mine, theirs):
    if mine.source != theirs.source or mine.source_tab != theirs.source_tab:
        if ARROW.match(mine.notes or '') or ARROW.match(theirs.notes or ''):
            raise ValidationError('Confira a sequência na mesma planilha e aba.')
        return None, None
    pair = {r.pk for r in mine.residents.all()}
    if len(pair) != 2 or pair != {r.pk for r in theirs.residents.all()}:
        raise ValidationError('A dupla das atividades mudou.')
    candidates = SharedActivity.objects.filter(active=True, source=mine.source, source_tab=mine.source_tab,
        starts_at__date=timezone.localdate(mine.starts_at), residents__pk=min(pair)).prefetch_related('residents')
    group = [row for row in candidates if {r.pk for r in row.residents.all()} == pair]
    return selected_links(mine, theirs, group)


def selected_links(mine, theirs, group):
    links, blocked = linked_rows(group)
    if {mine.pk, theirs.pk} & (blocked | {a.pk for a in links.values()}):
        raise ValidationError('Confira as setas da planilha e selecione a primeira atividade de cada sequência.')
    return links.get(mine.pk), links.get(theirs.pk)


def show_available_supplements(decisions, resident):
    originals = [d for d in decisions if d.status == 'accepted' and not d.parent_id
                 and not d.mine_follow_up_id and not d.theirs_follow_up_id and d.mine.source == d.theirs.source
                 and d.mine.source_tab == d.theirs.source_tab]
    if not originals:
        return
    existing = set(Allocation.objects.filter(parent__in=originals, status__in=['pending', 'accepted'])
                   .values_list('parent_id', flat=True))
    groups = defaultdict(list)
    rows = SharedActivity.objects.filter(active=True, residents=resident,
        source__in={d.mine.source for d in originals},
        starts_at__date__in={timezone.localdate(d.mine.starts_at) for d in originals}).prefetch_related('residents')
    for row in rows:
        key = row.source, row.source_tab, timezone.localdate(row.starts_at), frozenset(r.pk for r in row.residents.all())
        groups[key].append(row)
    for decision in originals:
        if decision.pk in existing:
            continue
        key = (decision.mine.source, decision.mine.source_tab, timezone.localdate(decision.mine.starts_at),
               frozenset((decision.proposer_id, decision.recipient_id)))
        group = groups[key]
        if decision.mine not in group or decision.theirs not in group:
            continue
        try:
            left, right = selected_links(decision.mine, decision.theirs, group)
        except ValidationError:
            continue
        extra = [(a, owner) for a, owner in ((left, decision.proposer), (right, decision.recipient)) if a]
        if extra and all(a.allocated_to_id is None for a, _ in extra):
            decision.mine_next, decision.theirs_next = left, right
            decision.available_rows = extra


def overlapping(first, second):
    return any(a.starts_at < b.ends_at and b.starts_at < a.ends_at for a in first for b in second)


def assignments(decision):
    rows = [] if decision.parent_id else [(decision.mine, decision.proposer), (decision.theirs, decision.recipient)]
    return rows + decision.extra_rows


def validate_continuation(decision):
    expected = continuations(decision.mine, decision.theirs)
    if tuple(a.pk if a else None for a in expected) != (decision.mine_follow_up_id, decision.theirs_follow_up_id):
        raise ValidationError('As sequências da planilha mudaram. Confira as atividades e prepare outra proposta.')
    if decision.parent_id:
        if (decision.parent.status != 'accepted' or not any(expected)
                or decision.mine.allocated_to_id != decision.proposer_id
                or decision.theirs.allocated_to_id != decision.recipient_id):
            raise ValidationError('A divisão original mudou. Confira o acordo da dupla.')
        for row, owner in ((decision.mine, decision.proposer), (decision.theirs, decision.recipient)):
            if not row.active or not Shift.objects.filter(external_id=f'allocation:{decision.parent_id}:{row.pk}',
                    resident=owner, active=True, requires_reconciliation=False).exists():
                raise ValidationError('O responsável pela atividade inicial mudou. Confira a divisão original.')
    for activity, owner in decision.extra_rows:
        if activity.allocated_to_id or Shift.objects.filter(active=True, resident=owner,
                starts_at__lt=activity.ends_at, ends_at__gt=activity.starts_at).exists():
            raise ValidationError('Uma atividade da sequência já tem responsável ou conflita com a escala do residente.')
