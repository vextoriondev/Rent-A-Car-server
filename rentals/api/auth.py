import ipaddress
import logging
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from ninja import Router
from ninja.errors import HttpError
from .errors import ApiError
from ninja.utils import check_csrf
from .. import policies, services
from ..models import AuditEvent, Organization, Membership, PartyUser, UserPreference
from ._shared import LoginIn, RegisterIn, PreferencesIn

router = Router()
logger = logging.getLogger(__name__)

def require_csrf(request:HttpRequest):
    forbidden=check_csrf(request)
    if forbidden:raise ApiError(403, 'session_security_check_failed_reload_the_page')

@router.get('/me')
def me(request):
    links={}
    for link in PartyUser.objects.filter(user=request.user,active=True).select_related('party'):links.setdefault(link.organization_id,[]).append({'id':link.party_id,'kind':link.party.kind,'name':link.party.name})
    pref=UserPreference.objects.filter(user=request.user).first()
    return {'user_id':request.user.pk,'username':request.user.get_username(),'language':pref.language if pref else 'en','organizations':[{'id':m.organization_id,'name':m.organization.name,'role':m.role,'branch':{'id':m.branch_id,'name':m.branch.name} if m.branch_id else None,'parties':links.get(m.organization_id,[]),'actor':policies.is_actor(m.role)} for m in Membership.objects.filter(user=request.user).select_related('organization','branch')]}

@router.patch('/me/preferences')
def update_preferences(request,payload:PreferencesIn):
    """The language the signed-in person wants for their screens, exports and messages (M17)."""
    pref,_=UserPreference.objects.update_or_create(user=request.user,defaults={'language':payload.language})
    return {'language':pref.language}

@router.get('/csrf',auth=None)
@ensure_csrf_cookie
@csrf_exempt
def csrf_cookie(request):
    return HttpResponse(status=204)

def _record_login(request, user, action):
    """Login history: one append-only audit row in every organization the account belongs to. Never blocks signing in."""
    if not user:
        return
    forwarded = (request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0] or request.META.get('REMOTE_ADDR', '')).strip()
    try:
        ipaddress.ip_address(forwarded)
    except ValueError:
        forwarded = None
    try:
        with transaction.atomic():
            for org_id in Membership.objects.filter(user=user).values_list('organization_id', flat=True):
                AuditEvent.objects.create(organization_id=org_id, actor=user, action=action, target_type='user', target_id=str(user.pk), ip=forwarded,
                                          after={'username': user.get_username(), 'device': request.META.get('HTTP_USER_AGENT', '')[:200]})
    except Exception:
        logger.exception('login history could not be written')

@router.post('/auth/login',auth=None)
def login_view(request,payload:LoginIn):
    from ..services import throttle
    username=payload.username.strip()
    throttle.check_not_locked(request,username)
    user=authenticate(request,username=username,password=payload.password)
    if not user:
        throttle.record_failure(request,username)
        _record_login(request, get_user_model().objects.filter(username=username).first(), 'auth.login_failed')
        raise ApiError(401, 'incorrect_username_or_password')
    throttle.record_success(request,username)
    auth_login(request,user)
    _record_login(request, user, 'auth.login')
    return {'user_id':user.pk,'username':user.get_username()}

@router.post('/auth/logout',auth=None)
def logout_view(request):
    require_csrf(request)
    auth_logout(request)
    return HttpResponse(status=204)

@router.post('/auth/register',auth=None)
def register_view(request,payload:RegisterIn):
    require_csrf(request)
    if not settings.ALLOW_PUBLIC_REGISTRATION:raise ApiError(403, 'Self-registration is closed. Ask your administrator for an account.')
    org_name=payload.organization_name.strip()
    username=payload.username.strip()
    if not org_name:raise ApiError(422, 'company_or_workspace_name_is_required')
    if not username:raise ApiError(422, 'username_is_required')
    if len(payload.password)<8:raise ApiError(422, 'password_must_be_at_least_8_characters')
    User=get_user_model()
    from ..rbac import RESERVED_SUPER_ADMIN_USERNAMES
    if username.lower() in RESERVED_SUPER_ADMIN_USERNAMES:raise ApiError(409, 'that_username_is_already_taken')  # these names carry Super Admin rights in rbac.is_super_admin
    if User.objects.filter(username__iexact=username).exists():raise ApiError(409, 'that_username_is_already_taken')
    try:validate_password(payload.password,User(username=username,email=payload.email.strip()))
    except ValidationError as e:raise ApiError(422,' '.join(e.messages))
    with transaction.atomic():
        user=User.objects.create_user(username=username,email=payload.email.strip(),password=payload.password)
        org=Organization.objects.create(name=org_name)
        Membership.objects.create(organization=org,user=user,role=Membership.Role.ADMIN,branch=services.default_branch(org))
    auth_login(request,user)
    return {'user_id':user.pk,'username':user.get_username(),'organization':{'id':org.pk,'name':org.name}}
