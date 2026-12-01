"""Calendar choices shared by the weekly view and its navigation."""
from collections import defaultdict
from django.utils import timezone
from .models import Shift, SharedActivity, IncompleteActivity


def next_activity_day(resident, now):
    today = timezone.localdate(now)
    dates = []
    for model, owner in [(Shift, 'resident'), (SharedActivity, 'residents')]:
        query = model.objects.filter(active=True, ends_at__gt=now, **{owner: resident})
        if model is SharedActivity:
            query = query.filter(allocated_to__isnull=True)
        starts_at = query.order_by('starts_at').values_list('starts_at', flat=True).first()
        if starts_at:
            dates.append(timezone.localdate(starts_at))
    missing_day = IncompleteActivity.objects.filter(residents=resident, date__gte=today).order_by('date').values_list('date', flat=True).first()
    if missing_day:
        dates.append(missing_day)
    return min(dates) if dates else None


def allocation_choices(activities):
    groups = defaultdict(list)
    for activity in activities:
        people = list(activity.residents.all())
        if len(people) != 2:
            continue
        pair = ','.join(str(pk) for pk in sorted(person.pk for person in people))
        day = timezone.localdate(activity.starts_at).isoformat()
        groups[pair, day, activity.source, activity.source_tab].append({
            'activity': activity, 'pair': pair, 'day': day,
            'start': activity.starts_at.isoformat(), 'end': activity.ends_at.isoformat(),
        })
    from .rotation_links import linked_rows, overlapping
    choices = []
    for group in groups.values():
        links, blocked = linked_rows([option['activity'] for option in group])
        reserved = blocked | {a.pk for a in links.values()}
        roots = [option for option in group if option['activity'].pk not in reserved]
        for option in roots:
            row = option['activity']
            option['follow_up'] = links.get(row.pk)
            lane = [row] + ([links[row.pk]] if row.pk in links else [])
            partners = []
            for other in roots:
                target = other['activity']
                if row.pk != target.pk and overlapping(lane, [target] + ([links[target.pk]] if target.pk in links else [])):
                    partners.append(str(target.pk))
            if partners:
                option['partners'] = partners
                choices.append(option)
    return sorted(choices, key=lambda option: (option['activity'].starts_at, option['activity'].pk))
