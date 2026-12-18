"""GET retains numeric cursors. POST uses date plus identity keyset cursors."""
from app.services.paged_tender_queries import mobile_page

MAX_CURSOR = 9007199254740991


def list_all_tenders(db, cfg, args, *, user_id=None):
    return mobile_page(db, cfg, dict(args), user_id=user_id, legacy=True)
