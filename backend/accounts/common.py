"""Shared helpers for the accounts views."""
import ipaddress
import json

from django.db import connection


def client_ip(request):
    """Address of the person behind a request, or None.

    The API runs behind Cloudflare and Render's load balancer, so REMOTE_ADDR
    is the proxy. Cloudflare sets CF-Connecting-IP on every public request and
    refuses one that already carries it. X-Forwarded-For is not used: a caller
    can send their own, and the proxies only append to it.
    """
    if request is None:
        return None
    value = request.META.get('HTTP_CF_CONNECTING_IP', '').strip()
    try:
        if '%' not in value:        # a zone ("fe80::1%eth0") is free text
            return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    return request.META.get('REMOTE_ADDR') or None


def audit(user_id, tenant_id, action, target_type=None, target_id=None, metadata=None, request=None):
    with connection.cursor() as cur:
        cur.execute('''
            INSERT INTO "AuditLog"
            ("TenantID", "UserID", "Action", "TargetType", "TargetID",
             "Metadata", "IpAddress", "UserAgent")
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
        ''', [
            tenant_id, user_id, action, target_type, target_id,
            json.dumps(metadata or {}),
            client_ip(request),
            request.META.get('HTTP_USER_AGENT', '')[:500] if request else None,
        ])
