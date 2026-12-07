"""Notification list + read-state endpoints."""
from django.db import connection
from rest_framework.decorators import api_view
from rest_framework.response import Response

from json_utils import as_json
from .notification_helpers import NOT_EXPIRED_SQL


@api_view(['GET'])
def list_notifications(request):
    only_unread = request.GET.get('unread') == 'true'
    where = ['"UserID" = %s', NOT_EXPIRED_SQL]
    params = [request.user.user_id]
    if only_unread:
        where.append('"IsRead" = FALSE')

    with connection.cursor() as cur:
        cur.execute(f'''
            SELECT "NotificationID", "Type", "Title", "Message",
                   "Metadata", "IsRead", "CreatedAt", "ReadAt"
            FROM "Notification"
            WHERE {" AND ".join(where)}
            ORDER BY "CreatedAt" DESC LIMIT 100
        ''', params)
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        for row in rows:
            # Metadata (which holds e.g. target_url for the deep link) --
            # same raw-cursor jsonb-as-str footgun as everywhere else, see
            # json_utils.as_json().
            row['Metadata'] = as_json(row['Metadata'], default={})
        cur.execute(
            f'SELECT COUNT(*) FROM "Notification" '
            f'WHERE "UserID" = %s AND "IsRead" = FALSE AND {NOT_EXPIRED_SQL}',
            [request.user.user_id],
        )
        unread_count = cur.fetchone()[0]
    return Response({'notifications': rows, 'unread_count': unread_count})


@api_view(['POST'])
def mark_notification_read(request, notif_id):
    with connection.cursor() as cur:
        cur.execute('''
            UPDATE "Notification" SET "IsRead" = TRUE, "ReadAt" = NOW()
            WHERE "NotificationID" = %s AND "UserID" = %s AND "IsRead" = FALSE
        ''', [notif_id, request.user.user_id])
    return Response({'message': 'OK'})


@api_view(['POST'])
def mark_all_read(request):
    with connection.cursor() as cur:
        cur.execute('''
            UPDATE "Notification" SET "IsRead" = TRUE, "ReadAt" = NOW()
            WHERE "UserID" = %s AND "IsRead" = FALSE
        ''', [request.user.user_id])
    return Response({'message': 'All marked read'})


@api_view(['DELETE'])
def delete_notification(request, notif_id):
    # Nothing references Notification as a foreign key, so a hard delete is
    # safe - there's no read-state worth preserving once the user dismisses it.
    with connection.cursor() as cur:
        cur.execute('''
            DELETE FROM "Notification"
             WHERE "NotificationID" = %s AND "UserID" = %s
            RETURNING "NotificationID"
        ''', [notif_id, request.user.user_id])
        if not cur.fetchone():
            return Response({'error': 'Notification not found'}, status=404)
    return Response(status=204)
