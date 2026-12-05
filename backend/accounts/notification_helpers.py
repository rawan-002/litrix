"""Two shared predicates used on both sides of "Notification":

NOT_EXPIRED_SQL -- the "not expired" filter. Used by both SELECTs in
notification_views.list_notifications() (the list itself and the unread
count) so the two can never drift apart. See accounts/notifications.py for
the write side.

can_receive_where() / can_receive_notifications() -- "can this user
actually receive a notification". Deliberately modeled on
accounts.views.login()'s own gates -- IsActive + EmailVerified -- and
NOT on "AccountStatus". Confirmed by reading login() directly: it never
reads AccountStatus at all. AccountStatus is a profile/workflow marker
(e.g. "Pending" while someone hasn't finished onboarding, "PendingProfile"),
not a login gate -- production has real, already-log-in-capable accounts
sitting at AccountStatus values other than 'Active' for months (confirmed:
TenantID 1 alone has Pending=102, Active=4, PendingProfile=1, all with
IsActive=TRUE). Gating notification eligibility on AccountStatus would
silently exclude most of a tenant's real, reachable users. Used by both
send_due_notifications.py's _resolve_audience() (via can_receive_where(),
a SQL WHERE fragment, since that module builds raw queries) and
accounts/notifications.py's create_notification() (via
can_receive_notifications(), a per-user guard -- defense in depth, so a
notification is never written for an ineligible recipient even if a
caller forgot to filter upstream)."""

NOT_EXPIRED_SQL = '("ExpiresAt" IS NULL OR "ExpiresAt" > NOW())'


def can_receive_where(alias=''):
    """SQL WHERE fragment, e.g. can_receive_where('u.') for a query that
    joins "Users" as u, or can_receive_where() with no alias at all."""
    return f'{alias}"IsActive" = TRUE AND {alias}"EmailVerified" = TRUE'


def can_receive_notifications(cur, user_id):
    """Python-side equivalent of can_receive_where(), for one user."""
    cur.execute('SELECT "IsActive", "EmailVerified" FROM "Users" WHERE "UserID" = %s', (user_id,))
    row = cur.fetchone()
    return bool(row and row[0] and row[1])
