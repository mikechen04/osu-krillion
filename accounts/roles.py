"""Site roles: player · moderator · admin, plus one owner.

- Moderators: approve or deny questions, write questions and edit answer pools (/staff/).
- Admins: everything moderators can do.
- The owner ("soft kitten") is the only account that can add or remove moderators (Staff > Team).
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db.models import Q

ROLE_PLAYER = "player"
ROLE_MODERATOR = "moderator"
ROLE_ADMIN = "admin"

MODERATOR_GROUP = "Moderators"
ADMIN_GROUP = "Admins"

# Content mods can curate the question pool and the suggestion queue.
MODERATOR_PERM_CODES = (
    ("game", "view_question"),
    ("game", "add_question"),
    ("game", "change_question"),
    ("game", "delete_question"),
    ("game", "view_acceptedanswer"),
    ("game", "add_acceptedanswer"),
    ("game", "change_acceptedanswer"),
    ("game", "delete_acceptedanswer"),
    ("core", "view_suggestion"),
    ("core", "change_suggestion"),
)


def ensure_moderator_group() -> Group:
    group, _ = Group.objects.get_or_create(name=MODERATOR_GROUP)
    wanted = []
    for app_label, codename in MODERATOR_PERM_CODES:
        try:
            wanted.append(Permission.objects.get(content_type__app_label=app_label, codename=codename))
        except Permission.DoesNotExist:
            continue
    group.permissions.set(wanted)
    return group


def ensure_admin_group() -> Group:
    """Admins have no Django content perms — team management is the /staff/team/ UI."""
    group, _ = Group.objects.get_or_create(name=ADMIN_GROUP)
    group.permissions.clear()
    return group


def _norm_name(name: str) -> str:
    return " ".join((name or "").replace("_", " ").lower().split())


def is_owner(user) -> bool:
    """The one account allowed to manage moderators."""
    from django.conf import settings

    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    if getattr(user, "osu_id", None) and user.osu_id in settings.OWNER_OSU_IDS:
        return True
    return _norm_name(getattr(user, "osu_username", "")) in {_norm_name(n) for n in settings.OWNER_USERNAMES}


def is_admin(user) -> bool:
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    # Legacy is_superuser still counts; new admins use the Admins group.
    return bool(is_owner(user) or user.is_superuser or user.groups.filter(name=ADMIN_GROUP).exists())


def is_moderator(user) -> bool:
    """True for mods and admins (admins inherit question tools)."""
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    return is_admin(user) or user.groups.filter(name=MODERATOR_GROUP).exists()


def role_of(user) -> str:
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return ROLE_PLAYER
    if is_admin(user):
        return ROLE_ADMIN
    if user.groups.filter(name=MODERATOR_GROUP).exists() or user.is_staff:
        return ROLE_MODERATOR
    return ROLE_PLAYER


def set_role(user, role: str) -> None:
    """Assign player / moderator / admin. Admins also get moderator question tools."""
    role = (role or ROLE_PLAYER).lower()
    mods = ensure_moderator_group()
    admins = ensure_admin_group()
    if role == ROLE_ADMIN:
        user.is_staff = True
        user.is_superuser = False
        user.groups.add(admins)
        user.groups.add(mods)
    elif role == ROLE_MODERATOR:
        user.is_staff = True
        user.is_superuser = False
        user.groups.add(mods)
        user.groups.remove(admins)
    else:
        user.is_staff = False
        user.is_superuser = False
        user.groups.remove(mods)
        user.groups.remove(admins)
    user.save(update_fields=["is_staff", "is_superuser"])


def apply_bootstrap_admin(user) -> bool:
    """Promote users listed in ADMIN_OSU_IDS."""
    from django.conf import settings

    if (user.osu_id and user.osu_id in settings.ADMIN_OSU_IDS) or is_owner(user):
        set_role(user, ROLE_ADMIN)
        return True
    return False


def team_queryset():
    User = get_user_model()
    return (
        User.objects.filter(Q(is_staff=True) | Q(is_superuser=True) | Q(groups__name__in=[ADMIN_GROUP, MODERATOR_GROUP]))
        .distinct()
        .order_by("-is_superuser", "osu_username")
    )
