"""Web of Science import page (/admin/wos-import). The work is in wos_service/upload.py.

    GET   /api/wos-import/           earlier imports and the upload limits
    POST  /api/wos-import/preview/   files -> every record in its group. Writes nothing
    POST  /api/wos-import/export/    files -> the same preview as an Excel file
    POST  /api/wos-import/import/    files + selection -> import

Permission: trigger_sync, like "Add Paper" and "Sync Control", the other two pages that
bring papers in. The files are read in memory and never saved; the browser sends them
again for the import.
"""
import json
from datetime import datetime

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.db import IntegrityError, connection, transaction
from rest_framework.decorators import api_view, parser_classes
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from accounts.common import audit
from wos_service import upload


class _InMemory(FileUploadHandler):
    """Django writes large uploads to a temporary file. These files hold emails and
    abstracts, so they stay in memory, and reading stops at the size limit."""

    def __init__(self, request=None):
        super().__init__(request)
        self.total = 0

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        self.parts = []

    def receive_data_chunk(self, raw_data, start):
        self.total += len(raw_data)
        if self.total > upload.MAX_FILES * upload.MAX_FILE_BYTES:
            raise StopUpload(connection_reset=True)
        self.parts.append(raw_data)

    def file_complete(self, file_size):
        return SimpleUploadedFile(self.file_name, b''.join(self.parts), self.content_type)


def _denied(request):
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated and user.has_litrix_perm('trigger_sync')):
        return Response({'error': 'Forbidden'}, status=403)
    return None


def _records(request):
    request._request.upload_handlers = [_InMemory(request._request)]    # before the body is read
    return upload.read_files([(f.name, f.read()) for f in request.FILES.getlist('files')])


def _preview(request, records):
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute('SET TRANSACTION READ ONLY')
        return upload.Preview(connection, request.user.tenant_id, records)


@api_view(['GET'])
def overview(request):
    denied = _denied(request)
    if denied:
        return denied
    with connection.cursor() as cur:
        return Response({
            'imports': upload.history(cur, request.user.tenant_id),
            'limits': {'files': upload.MAX_FILES, 'megabytes': upload.MAX_FILE_BYTES // 1024 // 1024,
                       'records': upload.MAX_RECORDS}})


@api_view(['POST'])
@parser_classes([MultiPartParser])
def preview(request):
    denied = _denied(request)
    if denied:
        return denied
    try:
        records, files, problems = _records(request)
    except upload.UploadError as e:
        return Response({'error': str(e)}, status=400)
    found = _preview(request, records)
    return Response({'files': files, 'problems': problems, 'counts': found.counts(), 'items': found.items})


@api_view(['POST'])
@parser_classes([MultiPartParser])
def export_excel(request):
    denied = _denied(request)
    if denied:
        return denied
    try:
        records, files, _ = _records(request)
    except upload.UploadError as e:
        return Response({'error': str(e)}, status=400)
    from .exports import _excel_response
    from .wos_import_excel import build_workbook
    workbook = build_workbook(_preview(request, records).items, files, datetime.now())
    resp = _excel_response('web_of_science_preview.xlsx')
    workbook.save(resp)
    return resp


@api_view(['POST'])
@parser_classes([MultiPartParser])
def run(request):
    denied = _denied(request)
    if denied:
        return denied
    try:
        records, files, _ = _records(request)
        selection = json.loads(request.data.get('selection') or '{}')
    except upload.UploadError as e:
        return Response({'error': str(e)}, status=400)
    except ValueError:
        selection = None
    if not isinstance(selection, dict) or not all(isinstance(v, str) for v in selection.values()):
        return Response({'error': 'The selection could not be read.'}, status=400)
    if not selection:
        return Response({'error': 'Select at least one record.'}, status=400)
    user = request.user
    try:
        with transaction.atomic():
            result = upload.run_import(connection, user.tenant_id, records, files, selection, user.user_id)
            audit(user.user_id, user.tenant_id, 'wos_import.completed', target_type='ImportRun',
                  target_id=result['importRunId'], metadata={'files': files, 'counts': result['counts']}, request=request)
    except upload.ImportBusy:
        return Response({'error': 'busy', 'message': 'Another Web of Science import is running. Try again in a minute.'},
                        status=409)
    except upload.PreviewChanged as e:
        return _changed(e.titles)
    except IntegrityError:              # someone stored one of these papers a moment ago
        return _changed([])
    return Response(result, status=201)


def _changed(titles):
    return Response({'error': 'preview_changed', 'titles': titles[:10], 'changed': len(titles),
                     'message': 'Litrix changed since this preview. Nothing was imported. Create a new preview.'},
                    status=409)
