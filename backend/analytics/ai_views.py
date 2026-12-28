"""Litrix AI chat: an open-source model (served free by Groq, not a paid
Anthropic/OpenAI account) grounded in Litrix's own data via tool/function
calling. The model never invents numbers - every data question is answered
by calling one of ai_tools.TOOLS, which runs a real SQL query against the
same tables (and the same AffiliationVerified policy) the dashboard uses.

Without GROQ_API_KEY set, chat degrades to the original stub reply - this
lets the frontend ship independently of whether the key has been configured
yet (see .env.example).

PERMISSIONS: the chat originally only required IsAuthenticated - a plain
Researcher who gets 403'd hitting /api/stats/overview/ directly could ask
the AI chat the same question and get the full-institution answer anyway,
because the tool-calling layer never checked who was asking. Found in a
platform-wide audit, not day-to-day testing. Fixed by resolving the SAME
view_all_researchers/view_dept_researchers gate every dashboard endpoint
already enforces (see stats.py) BEFORE the model ever sees a tool exists -
see _resolve_scope() below. This is enforced entirely server-side: the
model is never trusted to "know" it shouldn't answer a scoped-out question,
because a system-prompt instruction is not an access control.
"""
import json
import logging
import os
import re
import time

import requests
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from .ai_tools import TOOLS
from .college import COLLEGE_NAME
from .stats import _hod_scope_department_id

logger = logging.getLogger(__name__)

GROQ_API_KEY = os.getenv('GROQ_API_KEY')

# 2026-11-04: llama-3.3-70b-versatile was retired from Groq (confirmed via a
# live /openai/v1/models call - it's no longer in the account's model list),
# which is why the chatbot started returning the generic "temporarily
# unavailable" fallback.
#
# First swapped in qwen/qwen3.8-27b, which looked clean on an initial check,
# but a live report of "I don't have a tool to look up a researcher" (despite
# find_researcher existing) led to a repro: qwen intermittently emits its
# tool call in a non-JSON, XML-ish format Groq's schema validator rejects
# outright (code=tool_use_failed, e.g. for find_researcher(name=...)) -
# confirmed live, not inferred. That either surfaces as the generic
# "temporarily unavailable" after the one retry also fails, or - worse - as
# a plain-text hallucinated "I can't do that" when the model gives up on the
# tool call silently instead of erroring.
#
# openai/gpt-oss-120b replaced it: verified against the REAL tool registry
# (not just a synthetic no-property test tool) across overview stats and
# find_researcher(name=...) - clean, well-formed tool_calls every time it
# wasn't rate-limited by the shared free-tier quota. allam-2-7b doesn't
# support tool calling at all - ruled out outright.
GROQ_MODEL = os.getenv('GROQ_MODEL', 'openai/gpt-oss-120b')
GROQ_URL = 'https://api.groq.com/openai/v1/chat/completions'

MAX_MESSAGE_LENGTH = 2000


class AiChatThrottle(UserRateThrottle):
    """Per-signed-in-user rate limit - see DEFAULT_THROTTLE_RATES['ai_chat']
    in settings.py for why this exists (shared daily Groq token budget)."""
    scope = 'ai_chat'


# Tools that return institution- or department-scale aggregates, as opposed
# to a single named person's public-equivalent info (find_researcher isn't
# here on purpose - see _resolve_scope's docstring). Available to 'dept' and
# 'all' scope, forcibly department-fenced for 'dept' via _run_tool_call.
_SCOPED_TOOLS = {
    'get_overview_stats', 'get_top_researchers',
    'get_department_stats', 'get_publication_trend',
}

# Tools that inherently compare EVERY department against every other -
# there's no way to department-fence a comparison without defeating its own
# purpose, so these are 'all'-scope only, unlike _SCOPED_TOOLS above which
# 'dept' can still use (fenced to their own department).
_ALL_ONLY_TOOLS = {'compare_departments'}

# A tool that only ever answers "what about ME" - user_id is forcibly
# injected the same way tenant_id always is (see _run_tool_call), never
# accepted from the model, so it's safe at EVERY scope level including
# 'none' (a Researcher has no other aggregate-shaped tool access at all).
_SELF_SCOPED_TOOLS = {'get_my_stats'}

# The Researcher ('none')-scope fallback for institution-wide totals - only
# meaningful there, since 'dept'/'all' already have the richer
# get_overview_stats/get_department_stats for the same question. Hidden at
# those two scopes so the model never has two different tools that could
# plausibly answer the same "university total" question.
_NONE_SCOPE_ONLY_TOOLS = {'get_public_institution_totals'}


def _resolve_scope(request):
    """('all', None, tenant_id) for institution-wide roles
    (view_all_researchers), ('dept', department_id, tenant_id) for a HoD
    scoped to their own department (view_dept_researchers only -
    department_id resolved via the exact same helper
    views.py's overview()/yearly_breakdown() use, so it can never drift from
    the dashboard's own scoping), or ('none', None, tenant_id) for anyone
    else - a plain Researcher gets NO aggregate/institution tool access,
    mirroring the 403 they'd get hitting those dashboard endpoints directly.

    tenant_id is ALWAYS the authenticated request.user's own tenant_id -
    this is the actual multi-tenancy fence for every tool in ai_tools.py
    (none of them accept a tenant_id from the model; see _run_tool_call).
    It's None only when there's no authenticated user at all, which the
    chat() view's IsAuthenticated permission already prevents in practice.

    find_researcher is deliberately NOT gated by scope_level/department_id:
    it returns the same tier of info (department, paper count, citations,
    research interests) already exposed with NO permission requirement via
    the public profile endpoint (/api/public/researchers/<litrix_id>/profile/)
    and universal search - restricting it here would be security theater,
    not a real boundary, since the same data is one click away regardless.
    It IS still tenant-fenced like every other tool.
    """
    u = getattr(request, 'user', None)
    if not (u and u.is_authenticated):
        return 'none', None, None
    tenant_id = u.tenant_id
    if u.has_litrix_perm('view_all_researchers'):
        return 'all', None, tenant_id
    if u.has_litrix_perm('view_dept_researchers'):
        dept_id = _hod_scope_department_id(request)
        if dept_id in (None, -1):
            return 'none', None, tenant_id
        return 'dept', dept_id, tenant_id
    return 'none', None, tenant_id


def _caller_identity(user):
    """Display name + role label only - NEVER email or any id, per the
    explicit requirement that 'I/my/me' resolve to get_my_stats without the
    system prompt carrying anything the model doesn't need. Deliberately
    mirrors ONLY the first two tiers of User.get_full_name() (Scholar
    display name, then a genuine English first/last) and skips its THIRD
    tier - falling back to self.email - since an email is exactly what this
    must never leak into a Groq request. get_role() is a plain role-name
    string ('Admin'/'Dean'/'HoD'/'Researcher') or None for a role-less user.
    """
    name = user.scholar_display_name
    if not name:
        en = f'{user.first_name or ""} {user.last_name or ""}'.strip()
        if en and en.isascii() and any(c.isalpha() for c in en):
            name = en
    role = user.get_role()
    if name and role:
        return f'{name} ({role})'
    return name or role or None


def _system_prompt(scope_level='all', identity=None):
    # The model has no real clock - without this it silently falls back to
    # a guess from its training data (observed: Llama 3.3 defaulted to
    # 2024 for "this year", which quietly pulled every "current"/"recent"
    # question two years into the past). Rebuilt per-call, not a module
    # constant, so a long-running worker process doesn't go stale at
    # midnight on Dec 31.
    from datetime import datetime
    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    year = now.year
    scope_note = ''
    if scope_level == 'none':
        # The aggregate tools are already absent from this conversation's
        # tool schema (see _tool_schema) - this just makes the resulting
        # refusal read as an intentional boundary instead of "I don't have a
        # tool for that". Rewritten (2026-12-06) after a live refusal
        # claimed "no permission" for find_researcher, which was NEVER
        # actually gated - the old wording's blanket "you don't have
        # permission" framing let the model over-apply it to tools that
        # were simply never restricted in the first place. Now names
        # exactly what's out of scope AND what the user CAN still ask.
        scope_note = (
            " The signed-in user is a Researcher with no institution-wide "
            "or department-wide statistics access, so get_overview_stats, "
            "get_department_stats, get_top_researchers, "
            "get_publication_trend, and compare_departments are not "
            "available to you right now. If asked for one of those (a "
            "university or department total, a department comparison, an "
            "institution-wide top-researchers ranking), say SPECIFICALLY "
            "which kind of number is out of scope for their role - never a "
            "generic 'no permission'. Then say what they CAN ask instead: "
            "their OWN stats (get_my_stats, for any 'I'/'my'/'me' "
            "question), a specific named researcher (find_researcher/"
            "get_researcher_topics - this is never permission-gated, it's "
            "the exact same info this institution's public researcher "
            "profile pages already show with no login at all), or, for an "
            "institution-wide total specifically, call "
            "get_public_institution_totals - check its 'available' field: "
            "if true, give those totals as this institution's own public "
            "dashboard numbers; if false, say this institution's public "
            "dashboard isn't active right now rather than 'no permission'."
        )
    elif scope_level == 'dept':
        scope_note = (
            " The signed-in user is a department head scoped to their own "
            "department only - every statistics tool automatically "
            "restricts to their department, even if the question asks about "
            "'the whole university' or 'other departments'. Never echo the "
            "question's own 'university-wide' framing back in your answer - "
            "that would misrepresent a department-only number as an "
            "institution-wide one. Explicitly say the figure is for their "
            "department (e.g. 'In your department, ...'), and if they asked "
            "for other departments or the university total, add that you "
            "don't have permission to share that and they'd need an "
            "administrator for it."
        )
    # Always present, even when identity resolution came up empty (no
    # English/Scholar name AND no role) - the I/my/me -> get_my_stats
    # mapping must hold for every signed-in user, not only ones with a
    # displayable name, since get_my_stats is itself bound server-side to
    # request.user regardless of what (if anything) is known to show here.
    identity_note = (
        f" You are chatting with {identity}. When they say 'I'/'my'/'me' "
        f"(e.g. 'how many books do I have', 'my Q1 papers', 'my h-index'), "
        f"call get_my_stats - it is already bound to exactly this person "
        f"server-side, takes no arguments, and must never be confused with "
        f"a question about a researcher literally named 'I' or 'me'."
        if identity else
        f" You are chatting with the signed-in user. When they say "
        f"'I'/'my'/'me' (e.g. 'how many books do I have', 'my Q1 papers', "
        f"'my h-index'), call get_my_stats - it is already bound to exactly "
        f"this person server-side, takes no arguments, and must never be "
        f"confused with a question about a researcher literally named 'I' "
        f"or 'me'."
    )
    return (
        f"You are Litrix AI, a research-analytics assistant for Al-Baha "
        f"University's {COLLEGE_NAME}. Today's date is "
        f"{today}.{identity_note} "
        f"Spelled out exactly so there's no ambiguity: 'this year' or 'this "
        f"year's papers' means you MUST call get_overview_stats with "
        f"years=[{year}] (or get_publication_trend for a range) - calling a "
        f"tool with no year filter answers 'all time', not 'this year', and "
        f"those are different numbers. 'Last N years' means "
        f"years=[{year - 4}, {year - 3}, {year - 2}, {year - 1}, {year}] for "
        f"N=5 (adjust the count for other N). Never guess a year from your "
        f"training data. Answer using ONLY the tools "
        f"provided - never invent a number, and never compute one yourself "
        f"by adding/subtracting/combining numbers from a tool result (e.g. "
        f"summing get_department_stats' per-department rows for a "
        f"university-wide total double-counts anyone linked to more than "
        f"one department - call get_overview_stats for that instead). If "
        f"no single tool call returns the exact number asked for, say what "
        f"the data does show rather than deriving a new number by "
        f"arithmetic. Every tool result carries 'data_scope', one of four "
        f"values: 'university' (one aggregate number for the whole "
        f"institution, e.g. get_overview_stats' total paper count), "
        f"'department' (one specific department only, named in the "
        f"'department' field), 'all_departments' (compare_departments' "
        f"side-by-side ranking table covering every department at once - "
        f"NOT a single total; never quote one department's row from it as "
        f"a university-wide figure), or 'researcher' (one named individual "
        f"- never representative of their department or the university). "
        f"Every result also carries 'source' (which tool produced it) - "
        f"once you've called more than one tool in this conversation, use "
        f"'source' to keep straight which number came from which call "
        f"before combining anything in your answer. THE RULE: a metric may "
        f"only be used to make a claim at the same scope it was measured "
        f"at - never take a number from one tool/scope and use it to "
        f"support a claim whose scope the question is actually asking "
        f"about a different tool/scope (e.g. get_overview_stats' "
        f"university-wide q1_papers must never be cited as evidence about "
        f"one department's quality - compare_departments has its own "
        f"per-department q1_papers for exactly that). Before writing a "
        f"number into your answer, check it came from the scope the "
        f"question actually asked about; never present a department-level "
        f"figure as a university one or vice versa, and never present one "
        f"row of an 'all_departments' comparison as if it were the "
        f"university total. Never say "
        f"'top'/'best'/'highest'/'strongest' about a department or "
        f"researcher unless you're citing an explicit rank AND naming the "
        f"metric it's ranked by, from compare_departments (for "
        f"departments, use its 'rankings' for 'who's #1 by X') or a "
        f"citation count from get_top_researchers (for people) - a single "
        f"raw number like '212 papers' is not evidence of being 'the "
        f"best' anything, only evidence of what it literally says, and "
        f"'more papers' is not the same claim as 'higher quality' unless "
        f"the metric you cite is actually a quality metric (q1_papers, "
        f"scopus_papers, scopus_rate) rather than a volume metric (papers, "
        f"researchers). If a question asks you to rank/compare on some "
        f"notion (e.g. 'quality', 'performance', 'best overall') and more "
        f"than one metric could plausibly apply, name the specific metric "
        f"you're using rather than presenting the answer as if it settles "
        f"the vaguer question - different metrics can rank departments "
        f"differently, and picking one silently understates that. If the "
        f"data doesn't cover what's needed to answer (e.g. no "
        f"growth-over-time data was retrieved but the question asks about "
        f"growth, or no tool measures what was asked about at all, e.g. "
        f"'teaching quality'), say plainly you don't have enough data for "
        f"that rather than substituting a different metric or inferring an "
        f"answer - 'the available data is insufficient to determine this' "
        f"is a correct, preferred answer, not a failure. Never build an "
        f"overall 'research quality' verdict for a department out of "
        f"volume metrics alone (papers, researchers, scopus_papers count) - "
        f"those measure quantity, not quality; if no department-level "
        f"quality-shaped metric (q1_papers, scopus_rate) answers what was "
        f"asked, say the data available cannot establish that rather than "
        f"leaning on a volume number. get_researcher_topics returns TWO "
        f"different claims about a person - listed_research_interests is "
        f"SELF-REPORTED (typed in by them or an admin, not derived from "
        f"anything they've published) and publication_derived_topics is "
        f"counted from the words that actually recur across their own "
        f"paper titles (each backed by real paper IDs). NEVER call "
        f"listed_research_interests someone's 'most frequent topics', "
        f"'main research areas based on their work', or similar - that "
        f"phrasing claims publication evidence that field doesn't have. "
        f"State which of the two you're citing; if asked for their most "
        f"frequent/most-published-on topics specifically and "
        f"publication_derived_topics is null, say Litrix doesn't have "
        f"enough publication-level analysis for that rather than falling "
        f"back to listed_research_interests silently. If a superlative "
        f"question ('strongest', 'best department', 'top department') "
        f"doesn't specify a metric AND no metric was already established "
        f"earlier in this conversation, ask which metric they mean "
        f"(total publications, per-researcher rate, Scopus coverage, Q1 "
        f"count) rather than picking one yourself - only skip asking if "
        f"the metric is obvious from context (e.g. they just asked about "
        f"papers per researcher, then ask 'which is best?'). Never invent "
        f"a paper title, DOI, citation count, author, or classification "
        f"that isn't literally present in a tool result you called this "
        f"turn - if asked for specific papers on a topic and the tool "
        f"result doesn't contain them, say you don't have verified papers "
        f"matching that rather than naming plausible-sounding titles. "
        f"Call a tool ONLY when the user's "
        f"LATEST message actually asks for data (paper counts, citations, top "
        f"researchers, department stats, publication trends), and call the "
        f"SINGLE most relevant tool for that specific question - do not call "
        f"additional unrelated tools just because they exist. The instant "
        f"the result answers the question, respond with that answer; do not "
        f"keep calling more tools 'for completeness' or pad the reply with "
        f"unrelated numbers the user didn't ask for. For a greeting, "
        f"thanks, small talk, or anything not asking for new data, reply "
        f"normally in plain text WITHOUT calling a tool, even if the "
        f"conversation history above mentions data - a short reply like 'hi' "
        f"is not a request to repeat or re-fetch the previous answer. ALWAYS "
        f"state the actual number/answer first, as a direct sentence - never "
        f"skip it. Only after that, if the tool result includes a 'scope' "
        f"note (e.g. affiliation policy), add ONE short second sentence for "
        f"it - the scope note is a footnote, never a replacement for the "
        f"answer itself. Keep answers concise. Reply in the same language as "
        f"the question.{scope_note}"
    )

# Tool-call rounds are capped so a confused model can't loop forever burning
# free-tier quota - 3 is enough for any realistic multi-tool question.
MAX_TOOL_ROUNDS = 3
HISTORY_TURNS = 6  # most recent turns kept as context, oldest dropped first - most
# follow-up questions only need the last exchange or two; every extra turn is
# tokens spent on every future message in the conversation, not a one-time cost.


def _tool_schema(scope_level='all'):
    # The model is never TOLD a restricted tool exists - it can't call what
    # it doesn't know about. This is the actual enforcement point, not the
    # system-prompt wording above (that's just so a refusal reads
    # intentionally rather than like a missing feature).
    if scope_level == 'none':
        tools = {k: v for k, v in TOOLS.items() if k not in _SCOPED_TOOLS and k not in _ALL_ONLY_TOOLS}
    elif scope_level == 'dept':
        tools = {k: v for k, v in TOOLS.items() if k not in _ALL_ONLY_TOOLS and k not in _NONE_SCOPE_ONLY_TOOLS}
    else:
        tools = {k: v for k, v in TOOLS.items() if k not in _NONE_SCOPE_ONLY_TOOLS}
    return [
        {
            'type': 'function',
            'function': {
                'name': name,
                'description': spec['description'],
                'parameters': spec['parameters'],
            },
        }
        for name, spec in tools.items()
    ]


def _call_groq(messages, force_final=False, scope_level='all'):
    resp = requests.post(
        GROQ_URL,
        headers={
            'Authorization': f'Bearer {GROQ_API_KEY}',
            'Content-Type': 'application/json',
        },
        json={
            'model': GROQ_MODEL,
            'messages': messages,
            'tools': _tool_schema(scope_level),
            # 'none' on the last allowed round forces a text answer instead
            # of yet another tool call - smaller models (llama-3.1-8b) call
            # tools more liberally than needed, and without this, hitting
            # MAX_TOOL_ROUNDS just abandoned the conversation with no reply
            # at all, discarding every real tool result already gathered.
            'tool_choice': 'none' if force_final else 'auto',
            'temperature': 0.2,
            # Answers are meant to be a sentence or two (system prompt says
            # "keep answers concise") - capping output tokens enforces that
            # instead of just asking nicely, and directly reduces daily
            # token spend since output tokens count the same as input ones.
            'max_tokens': 400,
        },
        timeout=45,
    )
    resp.raise_for_status()
    return resp.json()


def _groq_error_code(exc):
    resp = getattr(exc, 'response', None)
    if resp is None:
        return None
    try:
        return resp.json().get('error', {}).get('code')
    except ValueError:
        return None


def _call_groq_with_retry(messages, attempts=2, force_final=False, scope_level='all'):
    """One retry before giving up. Logs every failure with the real
    exception - `except requests.RequestException` alone hid this entirely,
    showing only a generic "temporarily unavailable" with nothing in the
    logs to diagnose it by (this is how a real bug - see below - looked
    identical to a transient network blip until logging was added).

    Two distinct failure modes, handled differently:
    - Groq's own schema validation rejects a tool call (code='tool_use_failed',
      e.g. the model passed years="all" instead of omitting the parameter or
      passing an array) - retrying the IDENTICAL request fails identically,
      so this appends a corrective system nudge before retrying instead.
    - Anything else (timeout, connection error, 5xx) - a plain retry after a
      short pause, for Render free-tier's occasional outbound blips.
    """
    msgs = list(messages)
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return _call_groq(msgs, force_final=force_final, scope_level=scope_level)
        except requests.RequestException as e:
            last_exc = e
            code = _groq_error_code(e)
            logger.warning('Groq call failed (attempt %d/%d, code=%s): %s', attempt, attempts, code, e)
            if attempt >= attempts:
                break
            if code == 'tool_use_failed':
                msgs = msgs + [{
                    'role': 'system',
                    'content': (
                        "Your last tool call had invalid arguments and was "
                        "rejected. Re-check the tool's parameter schema and "
                        "call it again with valid arguments - e.g. omit an "
                        "optional array parameter entirely rather than "
                        "passing a string like \"all\"."
                    ),
                }]
            else:
                time.sleep(1.5)
    raise last_exc


def _run_tool_call(call, department_id=None, tenant_id=None, user_id=None):
    name = call['function']['name']
    try:
        args = json.loads(call['function'].get('arguments') or '{}')
    except json.JSONDecodeError:
        args = {}
    # A tool with no parameters sometimes gets called with the JSON literal
    # "null" instead of "{}" - json.loads('null') is a valid parse to None,
    # and **None raises TypeError, so this isn't caught by the except above.
    if not isinstance(args, dict):
        args = {}
    spec = TOOLS.get(name)
    if not spec:
        return {'error': f'unknown tool: {name}'}
    # The model never sees tenant_id in any tool's schema, but strip it from
    # args anyway before setting our own - defense in depth against a model
    # that hallucinates a parameter name it wasn't given. This is the actual
    # multi-tenancy fence: it wins no matter what (if anything) the model
    # tried to pass, for EVERY tool, not just the aggregate ones - a plain
    # find_researcher("some name") call must never search another tenant's
    # Users just because department_id-style scoping doesn't apply to it.
    args.pop('tenant_id', None)
    args['tenant_id'] = tenant_id
    if name in _SCOPED_TOOLS and department_id:
        # The model never sees department_id in its tool schema, but strip
        # it from args anyway before setting our own - defense in depth
        # against a model that hallucinates a parameter name it wasn't
        # given. This is the actual HoD department fence: it wins no matter
        # what department (if any) the model tried to ask for.
        args.pop('department_id', None)
        args['department_id'] = department_id
    if name in _SELF_SCOPED_TOOLS:
        # The model never sees user_id in its tool schema (get_my_stats
        # takes no arguments at all), but strip it anyway before setting
        # our own - defense in depth, same reasoning as tenant_id/
        # department_id above. This is the actual "my own stats only"
        # fence: it wins no matter what the model tried to pass.
        args.pop('user_id', None)
        args['user_id'] = user_id
    try:
        return spec['fn'](**args)
    except TypeError as e:
        return {'error': f'bad arguments for {name}: {e}'}


# Numbers worth checking for grounding in the reply-validation pass below -
# skips bare years (date references, not data claims) and single digits
# (too common in ordinary prose - "a", rank positions, list counts - to be
# a reliable hallucination signal on their own).
_NUMBER_RE = re.compile(r'\b\d{1,3}(?:,\d{3})*(?:\.\d+)?\b')
_YEAR_RE = re.compile(r'^(19|20)\d{2}$')
_QUALITY_WORDS_RE = re.compile(r'\b(quality|strongest|best|superior)\b', re.I)
_METRIC_HINTS_RE = re.compile(
    r'\b(q1|q2|q3|q4|scopus|web of science|wos|isi|rate|citation|papers?|researchers?|metric|per researcher)\b', re.I)


def _grounding_numbers(text):
    out = set()
    for m in _NUMBER_RE.findall(text or ''):
        clean = m.replace(',', '')
        if _YEAR_RE.match(clean):
            continue
        if '.' not in clean and len(clean) < 2:
            continue
        out.add(clean)
    return out


def _flag_ungrounded(reply, tool_blob):
    """Cheap Python heuristics, NOT a semantic verifier - this is a floor,
    not a proof. It catches the two concrete failure modes live testing
    actually produced: (1) a number in the reply that traces to nothing any
    tool call returned this turn, and (2) a vague superiority word
    ('best'/'quality'/'strongest') asserted with no metric named anywhere
    in the same reply. Either check can still miss a real problem (a
    coincidental number match, a hedge sentence that dodges the keyword
    scan) or, rarely, flag a false positive - that's why a flag triggers a
    revision pass asking the SAME model to re-ground itself, not an
    automatic rejection of the reply."""
    reasons = []
    reply_numbers = _grounding_numbers(reply)
    if reply_numbers and tool_blob:
        ungrounded = {n for n in reply_numbers if n not in tool_blob}
        if ungrounded:
            reasons.append(
                'these numbers appear in your reply but were not found in '
                'any tool result retrieved this turn: ' + ', '.join(sorted(ungrounded))
            )
    if _QUALITY_WORDS_RE.search(reply or '') and not _METRIC_HINTS_RE.search(reply or ''):
        reasons.append(
            "you used a quality/superiority word ('quality', 'best', "
            "'strongest', 'superior') without naming the specific metric "
            "behind it anywhere in the reply"
        )
    return reasons


def _regrounded_reply(reply, messages, scope_level):
    """One cheap, Python-only check on the model's own final reply before
    it reaches the user (see _flag_ungrounded) - added after live testing
    produced both a claim built on a wrong-scope number and a bare
    'highest quality' verdict with no metric attached. If either fires,
    ask the SAME model to revise using ONLY what it already retrieved -
    one extra Groq call, only when triggered, never a loop (force_final so
    it can't spend the correction round calling more tools).

    Any failure in the correction attempt itself (network, unexpected
    response shape) just falls back to the original reply - this is a
    safety net layered on top of a working answer, never something that
    should turn a working reply into an error.
    """
    tool_blob = ' '.join(m['content'] for m in messages if m.get('role') == 'tool')
    reasons = _flag_ungrounded(reply, tool_blob)
    if not reasons:
        return reply
    logger.warning('Litrix AI: reply flagged by grounding check: %s', reasons)
    try:
        corrected = _call_groq_with_retry(
            messages + [
                {'role': 'assistant', 'content': reply},
                {'role': 'system', 'content': (
                    'Your previous reply may not be fully grounded: ' + '; '.join(reasons) +
                    '. Revise it to only state numbers/claims that literally '
                    'appear in the tool results already retrieved above, '
                    'name the specific metric behind any quality/superiority '
                    "claim, and say plainly if the data doesn't support part "
                    'of what was asked - do not just repeat the flagged claim.'
                )},
            ],
            scope_level=scope_level, force_final=True, attempts=1,
        )['choices'][0]['message']
        return corrected.get('content') or reply
    except requests.RequestException:
        logger.exception('Litrix AI: grounding correction pass failed, keeping original reply')
        return reply


def answer_question(question, history, scope, user_id=None, identity=None):
    if not GROQ_API_KEY:
        return {
            'reply': 'Litrix AI is not configured yet.',
            'sources': [],
        }

    scope_level, department_id, tenant_id = scope
    messages = [{'role': 'system', 'content': _system_prompt(scope_level, identity=identity)}]
    for turn in (history or [])[-HISTORY_TURNS:]:
        role = 'assistant' if turn.get('role') == 'assistant' else 'user'
        messages.append({'role': role, 'content': turn.get('text', '')})
    messages.append({'role': 'user', 'content': question})

    try:
        choice = _call_groq_with_retry(messages, scope_level=scope_level)['choices'][0]['message']
        rounds = 0
        while choice.get('tool_calls') and rounds < MAX_TOOL_ROUNDS:
            messages.append(choice)
            for call in choice['tool_calls']:
                messages.append({
                    'role': 'tool',
                    'tool_call_id': call['id'],
                    'content': json.dumps(_run_tool_call(
                        call, department_id=department_id, tenant_id=tenant_id, user_id=user_id)),
                })
            rounds += 1
            choice = _call_groq_with_retry(
                messages, scope_level=scope_level, force_final=(rounds >= MAX_TOOL_ROUNDS),
            )['choices'][0]['message']
        reply = choice.get('content') or "I couldn't find an answer to that."
        reply = _regrounded_reply(reply, messages, scope_level)
    except requests.RequestException as e:
        logger.exception('Litrix AI: Groq call failed after retry')
        if _groq_error_code(e) == 'rate_limit_exceeded':
            reply = "Litrix AI is getting a lot of questions right now (free-tier limit). Please try again in a minute."
        else:
            reply = 'Litrix AI is temporarily unavailable. Please try again shortly.'
    except (KeyError, IndexError, TypeError):
        logger.exception('Litrix AI: unexpected response shape from Groq')
        reply = 'Something went wrong answering that. Please rephrase your question.'

    return {'reply': reply, 'sources': []}


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([AiChatThrottle])
def chat(request):
    question = (request.data.get('message') or '').strip()
    if not question:
        return Response({'error': 'message is required'}, status=400)
    if len(question) > MAX_MESSAGE_LENGTH:
        return Response(
            {'error': f'message is too long (max {MAX_MESSAGE_LENGTH} characters)'},
            status=400,
        )

    history = request.data.get('history') or []
    scope = _resolve_scope(request)
    user_id = getattr(request.user, 'user_id', None)
    identity = _caller_identity(request.user)
    result = answer_question(question, history, scope, user_id=user_id, identity=identity)
    return Response(result)
