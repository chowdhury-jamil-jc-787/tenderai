"""VendorPanel public marketplace lists shared by collection, mobile and routing."""
from sqlalchemy import func, or_, select
from app.normalization import effective_status

LISTS = ('Electronic Components & Supplies', 'Engineer, Research, Tech services')
POLICY = 'vp_lists_1558_1559_v1'


def enabled(cfg, source_id='vendorpanel'):
    return source_id == 'vendorpanel' and getattr(cfg, 'vendorpanel_marketplace', False)


def matches(categories):
    # RSS gives a separate <category> for each complete list name, including commas.
    return any(name in (categories or ()) for name in LISTS)


def select_open(records, at):
    listed = {k: r for k, r in records.items() if matches(r['categories'])}
    opened = {k: r for k, r in listed.items() if effective_status(r, at) == 'open'}
    return opened, {
        'vendorpanel_policy': POLICY,
        'marketplace_counts': {name: sum(name in r['categories'] for r in opened.values())
                               for name in LISTS},
        'outside_marketplace': len(records) - len(listed),
        'marketplace_not_open': len(listed) - len(opened),
    }


def catalogue(session, model):
    """Exact JSON membership for old and new rows. Keep other providers unchanged."""
    if session.get_bind().dialect.name in ('mysql', 'mariadb'):
        listed = or_(*(func.json_contains(model.categories, func.json_quote(name)) == 1
                       for name in LISTS))
    else:
        cat = func.json_each(model.categories).table_valued('key', 'value').alias('vp_list')
        listed = select(1).select_from(cat).where(cat.c.value.in_(LISTS)).exists()
    return or_(model.source_id != 'vendorpanel', listed)
