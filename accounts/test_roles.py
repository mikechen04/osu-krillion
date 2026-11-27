from django.test import Client, TestCase, override_settings

from accounts import roles
from game.models import AcceptedAnswer, Question
from game.tests import make_user

OWNER_ID = 9632648  # settings.DEFAULT_ADMIN_OSU_IDS / OWNER_OSU_IDS ("soft kitten")


def make_owner():
    user = make_user(OWNER_ID)
    user.osu_username = "soft kitten"
    user.save()
    roles.apply_bootstrap_admin(user)
    user.refresh_from_db()
    return user


@override_settings(RATELIMIT_ENABLED=False)
class RoleTests(TestCase):
    def test_set_role_mod_and_admin(self):
        mod = make_user(10)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        mod.refresh_from_db()
        self.assertTrue(mod.is_staff and not mod.is_superuser)
        self.assertEqual(mod.role, "moderator")
        self.assertTrue(mod.is_moderator)
        self.assertFalse(mod.is_site_admin)

        admin = make_user(11)
        roles.set_role(admin, roles.ROLE_ADMIN)
        admin.refresh_from_db()
        self.assertTrue(admin.is_site_admin)
        self.assertTrue(admin.is_moderator)  # admins inherit question tools
        self.assertTrue(admin.is_staff and not admin.is_superuser)

    def test_owner_is_soft_kitten_only(self):
        owner = make_owner()
        self.assertTrue(roles.is_owner(owner))
        self.assertTrue(owner.is_staff and owner.is_moderator)
        other = make_user(12)
        roles.set_role(other, roles.ROLE_ADMIN)
        self.assertFalse(roles.is_owner(other))
        # matched by name too, ignoring case and underscores
        namesake = make_user(13)
        namesake.osu_username = "Soft_Kitten"
        namesake.save()
        self.assertTrue(roles.is_owner(namesake))

    def test_mod_can_use_staff_but_not_team(self):
        mod = make_user(12)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        c = Client()
        c.force_login(mod)
        self.assertEqual(c.get("/staff/").status_code, 200)
        res = c.get("/staff/team/")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], "/staff/")
        self.assertNotContains(c.get("/staff/"), "/staff/team/")

    def test_admins_other_than_the_owner_cannot_manage_the_team(self):
        admin = make_user(17)
        roles.set_role(admin, roles.ROLE_ADMIN)
        player = make_user(14)
        c = Client()
        c.force_login(admin)
        self.assertEqual(c.get("/staff/").status_code, 200)
        self.assertEqual(c.get("/staff/team/").status_code, 302)
        c.post("/staff/team/role/", {"who": str(player.osu_id), "role": "moderator"})
        player.refresh_from_db()
        self.assertEqual(player.role, "player")

    def test_owner_sees_team_and_can_add_and_remove_moderators(self):
        owner = make_owner()
        player = make_user(14)
        c = Client()
        c.force_login(owner)
        self.assertEqual(c.get("/staff/team/").status_code, 200)
        self.assertContains(c.get("/staff/"), "/staff/team/")

        res = c.post("/staff/team/role/", {"who": "Player14", "role": "moderator"})
        self.assertEqual(res.status_code, 302)
        player.refresh_from_db()
        self.assertEqual(player.role, "moderator")

        # the new moderator can approve a question
        q = Question.objects.create(prompt="Name a fruit in catch?", status=Question.Status.PENDING)
        for text in ("apple", "banana", "grapes"):
            AcceptedAnswer.objects.create(question=q, text=text)
        c2 = Client()
        c2.force_login(player)
        res = c2.post(f"/staff/questions/{q.pk}/decide/", {"action": "approve"})
        self.assertEqual(res.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.status, "approved")

        res = c.post("/staff/team/role/", {"who": str(player.osu_id), "role": "player"})
        self.assertEqual(res.status_code, 302)
        player.refresh_from_db()
        self.assertEqual(player.role, "player")
        self.assertEqual(c2.get("/staff/").status_code, 302)

    def test_owner_cannot_promote_admins_or_change_admins(self):
        owner = make_owner()
        player = make_user(19)
        admin = make_user(20)
        roles.set_role(admin, roles.ROLE_ADMIN)
        c = Client()
        c.force_login(owner)
        c.post("/staff/team/role/", {"who": str(player.osu_id), "role": "admin"})
        player.refresh_from_db()
        self.assertEqual(player.role, "player")
        c.post("/staff/team/role/", {"who": str(admin.osu_id), "role": "player"})
        admin.refresh_from_db()
        self.assertTrue(admin.is_site_admin)

    def test_unknown_player_is_reported(self):
        owner = make_owner()
        c = Client()
        c.force_login(owner)
        res = c.post("/staff/team/role/", {"who": "nobody here", "role": "moderator"}, follow=True)
        self.assertContains(res, "No such player")
