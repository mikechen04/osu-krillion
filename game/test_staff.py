import json
import re
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase, override_settings

from accounts import roles
from core.models import Suggestion

from . import llm, pool, scheduling, submissions
from .models import AcceptedAnswer, AnswerSuggestion, Attempt, DayResult, Question, Response
from .question_bank import QUESTIONS
from .tests import DAY, T0, at, make_set, make_user


def question(prompt="Name a mod you can turn on", status=Question.Status.PENDING, answers=("Hidden | HD", "Hard Rock | HR", "Mirror"), **kw):
    q = Question.objects.create(prompt=prompt, status=status, **kw)
    rows, _ = pool.parse_pool("\n".join(answers))
    pool.save_pool(q, rows)
    return q


@override_settings(RATELIMIT_ENABLED=False)
class StaffTests(TestCase):
    def setUp(self):
        self.staff = make_user(9)
        roles.set_role(self.staff, roles.ROLE_MODERATOR)
        self.client = Client()
        self.client.force_login(self.staff)

    def test_non_staff_redirected(self):
        c = Client()
        c.force_login(make_user(2))
        res = c.get("/staff/")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login/", res["Location"])

    def test_old_pages_are_gone(self):
        for url in ["/staff/guide/", f"/staff/day/{DAY.isoformat()}/", "/staff/schedule-tomorrow/"]:
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_review_lists_pending_questions_with_their_pools(self):
        question("Pending idea about skins")
        question("Already approved one", status=Question.Status.APPROVED)
        html = self.client.get("/staff/").content.decode()
        self.assertIn("Pending idea about skins", html)
        self.assertNotIn("Already approved one", html)
        self.assertIn("Hard Rock", html)
        self.assertIn("Approve", html)
        approved = self.client.get("/staff/?show=approved").content.decode()
        self.assertIn("Already approved one", approved)
        self.assertEqual(self.client.get("/staff/?show=bogus").status_code, 200)

    def test_nothing_about_rarity_is_editable(self):
        q = question()
        html = self.client.get(f"/staff/questions/{q.pk}/").content.decode().lower()
        for word in ("seed", "rarity", "tier"):
            self.assertNotIn(word, re.sub(r"you never set rarity[^<]*", "", html), word)

    def test_staff_pages_have_no_inline_script_or_style(self):
        q = question()
        for url in ["/staff/", "/staff/questions/new/", f"/staff/questions/{q.pk}/"]:
            html = self.client.get(url).content.decode()
            self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>")
            self.assertNotIn("<style", html)
            self.assertNotRegex(html, r"\sstyle=")

    def test_approve_and_deny_from_the_list(self):
        a, b = question("First question here"), question("Second question here")
        res = self.client.post(f"/staff/questions/{a.pk}/decide/", {"action": "approve", "show": "pending"})
        self.assertEqual(res.status_code, 302)
        self.client.post(f"/staff/questions/{b.pk}/decide/", {"action": "deny"})
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.status, b.status), ("approved", "rejected"))
        self.assertIn("Second question here", self.client.get("/staff/?show=denied").content.decode())
        self.client.post(f"/staff/questions/{b.pk}/decide/", {"action": "reopen"})
        b.refresh_from_db()
        self.assertEqual(b.status, "pending")

    def test_cannot_approve_a_tiny_pool(self):
        q = question(answers=("Only one",))
        res = self.client.post(f"/staff/questions/{q.pk}/decide/", {"action": "approve"}, follow=True)
        q.refresh_from_db()
        self.assertEqual(q.status, "pending")
        self.assertContains(res, "at least 3 answers")

    def test_decide_is_post_only(self):
        q = question()
        self.assertEqual(self.client.get(f"/staff/questions/{q.pk}/decide/").status_code, 405)

    def test_approving_mirrors_to_the_players_suggestion(self):
        suggestion = Suggestion.objects.create(user=make_user(3), text="Name a skin element please", examples="cursor\nhitcircle\nsliderball")
        q = submissions.question_from_suggestion(suggestion)
        self.client.post(f"/staff/questions/{q.pk}/decide/", {"action": "approve"})
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "approved")
        self.assertIsNotNone(suggestion.reviewed_at)

    def test_legacy_pending_suggestions_appear_in_review(self):
        Suggestion.objects.create(user=make_user(3), text="Old suggestion from before the merge", examples="a\nb\nc")
        html = self.client.get("/staff/").content.decode()
        self.assertIn("Old suggestion from before the merge", html)
        self.assertEqual(Question.objects.filter(source="player").count(), 1)
        self.client.get("/staff/")  # no duplicates on the next visit
        self.assertEqual(Question.objects.filter(source="player").count(), 1)

    def test_denying_a_future_question_unschedules_it(self):
        future = question(status=Question.Status.APPROVED)
        with at(T0):
            scheduling.ensure_day(DAY + timedelta(days=3))
        future.refresh_from_db()
        self.assertIsNotNone(future.date)
        with at(T0):
            self.client.post(f"/staff/questions/{future.pk}/decide/", {"action": "deny"})
        future.refresh_from_db()
        self.assertEqual((future.status, future.date, future.position), ("rejected", None, None))

    def test_cannot_deny_a_question_that_is_live_or_played(self):
        make_set()
        live = Question.objects.get(date=DAY, position=1)
        with at(T0):
            self.client.post(f"/staff/questions/{live.pk}/decide/", {"action": "deny"})
        live.refresh_from_db()
        self.assertEqual(live.status, "approved")

    def test_live_today_questions_are_highlighted_in_approved(self):
        make_set()
        queued = question("Waiting in the queue forever", status=Question.Status.APPROVED)
        with at(T0):
            html = self.client.get("/staff/?show=approved").content.decode()
        live = Question.objects.get(date=DAY, position=1)
        self.assertIn("suggest-item--live", html)
        self.assertIn("Live today", html)
        self.assertIn(live.prompt, html)
        # Queued (no date) still listed, but without the live highlight on that card alone is hard to assert;
        # at least the queued prompt is present and live badge count matches today's set size.
        self.assertIn(queued.prompt, html)
        self.assertEqual(html.count("Live today"), Question.objects.filter(date=DAY).count())

    def test_add_question_saves_for_review(self):
        res = self.client.post(
            "/staff/questions/new/",
            {"prompt": "Name a hitsound sample set", "hint": "think normal", "pool": "Normal\nSoft | soft sample\nDrum", "action": "save"},
        )
        self.assertEqual(res.status_code, 302)
        q = Question.objects.get()
        self.assertEqual((q.status, q.source, q.submitted_by), ("pending", "staff", self.staff))
        self.assertEqual(sorted(a.text for a in q.answers.all()), ["Drum", "Normal", "Soft"])
        self.assertEqual(q.answers.get(text="Soft").alias_list(), ["soft sample"])

    def test_add_and_approve_in_one_go(self):
        self.client.post(
            "/staff/questions/new/",
            {"prompt": "Name a hitsound sample set", "pool": "Normal\nSoft\nDrum", "action": "approve"},
        )
        self.assertEqual(Question.objects.get().status, "approved")

    def test_add_and_approve_with_a_tiny_pool_is_refused_and_saves_nothing(self):
        res = self.client.post("/staff/questions/new/", {"prompt": "Name a hitsound sample set", "pool": "Normal", "action": "approve"})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "at least 3 answers")
        self.assertFalse(Question.objects.exists())

    def test_add_question_validation(self):
        res = self.client.post("/staff/questions/new/", {"prompt": "short", "pool": "", "action": "save"})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Question.objects.exists())

    def test_edit_question_and_pool_keeps_answer_identity(self):
        q = question()
        hidden = q.answers.get(text="Hidden")
        res = self.client.post(
            f"/staff/questions/{q.pk}/",
            {"prompt": "Name a mod (reworded)", "hint": "", "pool": "Hidden | HD, hid\nHard Rock | HR\nFlashlight | FL", "action": "save"},
        )
        self.assertEqual(res.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.prompt, "Name a mod (reworded)")
        self.assertEqual(sorted(a.text for a in q.answers.all()), ["Flashlight", "Hard Rock", "Hidden"])  # Mirror removed
        self.assertEqual(q.answers.get(text="Hidden").pk, hidden.pk)
        self.assertEqual(q.answers.get(text="Hidden").alias_list(), ["HD", "hid"])

    def test_answers_players_already_gave_are_never_deleted(self):
        make_set()
        q = Question.objects.get(date=DAY, position=1)
        player = make_user(30)
        attempt = Attempt.objects.create(user=player, date=DAY)
        Response.objects.create(attempt=attempt, question=q, position=1, served_at=T0, answered_at=T0, matched=q.answers.get(text="Hidden"))
        self.client.post(
            f"/staff/questions/{q.pk}/",
            {"prompt": q.prompt, "pool": "Mirror\nFlashlight\nSomething new", "action": "save"},
        )
        self.assertTrue(q.answers.filter(text="Hidden").exists())  # kept so the player's match survives
        self.assertFalse(q.answers.filter(text="Double Time").exists())
        self.assertIsNotNone(Response.objects.get().matched)

    def test_edit_page_shows_how_it_played(self):
        make_set()
        q = Question.objects.get(date=DAY, position=1)
        AcceptedAnswer.objects.filter(question=q, text="Hidden").update(plays=7, final_tier=1)
        self.assertContains(self.client.get(f"/staff/questions/{q.pk}/"), "Hidden: 7 players")

    def test_edit_can_approve_and_deny(self):
        q = question()
        self.client.post(f"/staff/questions/{q.pk}/", {"prompt": q.prompt, "pool": "A\nB\nC", "action": "approve"})
        q.refresh_from_db()
        self.assertEqual(q.status, "approved")
        other = question("Another pending idea")
        self.client.post(f"/staff/questions/{other.pk}/", {"prompt": other.prompt, "pool": "A\nB\nC", "action": "deny"})
        other.refresh_from_db()
        self.assertEqual(other.status, "rejected")

    def test_ai_expand_merges_without_losing_or_duplicating_answers(self):
        extra = [{"text": "Flashlight", "aliases": ["FL"]}, {"text": "hidden", "aliases": ["hd mod"]}, {"text": "Mirror", "aliases": []}]
        with mock.patch("game.llm.llm_configured", return_value=True), mock.patch("game.llm.expand_pool_result", return_value=(extra, "test.host", "")):
            res = self.client.post(
                "/staff/ai-answers/",
                data=json.dumps({"prompt": "Name a mod you can turn on", "pool": "Hidden | HD\nMirror"}),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["added"], 1)
        lines = data["pool"].splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("Hidden | HD, hd mod", lines)
        self.assertIn("Flashlight | FL", lines)

    def test_ai_expand_errors_are_friendly(self):
        body = json.dumps({"prompt": "Name a mod you can turn on", "pool": "Hidden"})
        with mock.patch("game.llm.llm_configured", return_value=False):
            self.assertEqual(self.client.post("/staff/ai-answers/", data=body, content_type="application/json").status_code, 503)
        with mock.patch("game.llm.llm_configured", return_value=True), mock.patch("game.llm.expand_pool_result", return_value=(None, "", "")):
            self.assertEqual(self.client.post("/staff/ai-answers/", data=body, content_type="application/json").status_code, 502)
        self.assertEqual(self.client.post("/staff/ai-answers/", data="nope", content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post("/staff/ai-answers/", data=json.dumps({"prompt": "hi"}), content_type="application/json").status_code, 400)
        self.assertEqual(self.client.get("/staff/ai-answers/").status_code, 405)


@override_settings(RATELIMIT_ENABLED=False)
class ScoreButtonTests(TestCase):
    def setUp(self):
        from .tests import play_all

        make_set()
        self.player = make_user(40)
        with at(T0):
            play_all(self.player, ["hd", "taiko", "SH"])
        self.admin = make_user(41)
        roles.set_role(self.admin, roles.ROLE_ADMIN)
        self.client = Client()
        self.client.force_login(self.admin)

    def post(self, mode="ai", day=None, client=None):
        with at(T0 + timedelta(hours=1)):  # the day is still being played
            return (client or self.client).post("/staff/settle/", {"day": (day or DAY).isoformat(), "mode": mode})

    def test_button_scores_a_day_even_before_it_has_ended(self):
        self.assertFalse(Attempt.objects.get().settled)
        res = self.post("rules")
        self.assertEqual(res.status_code, 302)
        attempt = Attempt.objects.get()
        self.assertTrue(attempt.settled)
        self.assertGreater(attempt.score, 0)

    def test_button_is_listed_for_admins(self):
        with at(T0 + timedelta(hours=1)):
            html = self.client.get("/staff/admin/").content.decode()
        self.assertIn("Calculate with AI", html)
        self.assertIn("Calculate without AI", html)
        with at(T0 + timedelta(hours=1)):
            self.assertNotIn("Calculate with AI", self.client.get("/staff/").content.decode())

    def test_moderators_cannot_see_the_admin_page_or_its_tab(self):
        mod = make_user(42)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        client = Client()
        client.force_login(mod)
        self.assertNotEqual(client.get("/staff/admin/").status_code, 200)
        self.assertNotIn("/staff/admin/", client.get("/staff/").content.decode())
        self.assertNotIn("Calculate with AI", client.get("/staff/").content.decode())

    def test_no_ai_never_calls_the_model(self):
        with mock.patch("game.llm.suggest_tiers") as suggest:
            self.post("rules")
        suggest.assert_not_called()

    def test_one_distinct_answer_says_there_was_nothing_to_compare(self):
        with mock.patch("game.llm.llm_configured", return_value=True), mock.patch("game.llm.suggest_tiers") as suggest:
            res = self.client.post("/staff/settle/", {"day": DAY.isoformat(), "mode": "ai"}, follow=True)
        suggest.assert_not_called()  # a lone answer has nothing to be compared with
        self.assertContains(res, "nothing to compare")
        self.assertNotContains(res, "didn&#x27;t answer")
        self.assertEqual(DayResult.objects.get().note, "nothing_to_compare")

    def _second_player(self):
        from .tests import play_all

        other = make_user(43)
        with at(T0):
            play_all(other, ["DT", "Mania", "A"])

    def test_ai_failure_falls_back_to_the_rules_and_says_so(self):
        self._second_player()
        with mock.patch("game.llm.llm_configured", return_value=True), mock.patch("game.llm.suggest_tiers", return_value=None):
            res = self.client.post("/staff/settle/", {"day": DAY.isoformat(), "mode": "ai"}, follow=True)
        self.assertEqual(Attempt.objects.filter(settled=True).count(), 2)
        self.assertContains(res, "didn&#x27;t answer")
        self.assertEqual(DayResult.objects.get().note, "ai_failed")

    def test_ai_success_is_reported(self):
        self._second_player()
        said = {"Hidden": 2, "Double Time": 3}
        with mock.patch("game.llm.llm_configured", return_value=True), mock.patch("game.llm.suggest_tiers", return_value=said):
            res = self.client.post("/staff/settle/", {"day": DAY.isoformat(), "mode": "ai"}, follow=True)
        self.assertContains(res, "with the AI")
        self.assertEqual(DayResult.objects.get().method, "llm")

    def test_missing_key_is_reported(self):
        self._second_player()
        with mock.patch("game.llm.llm_configured", return_value=False):
            res = self.client.post("/staff/settle/", {"day": DAY.isoformat(), "mode": "ai"}, follow=True)
        self.assertContains(res, "no AI key")

    def test_can_score_again(self):
        self.post("rules")
        before = Attempt.objects.get().score
        self.post("rules")
        self.assertEqual(Attempt.objects.get().score, before)

    def test_moderators_and_players_cannot_use_it(self):
        mod = make_user(42)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        for user in (mod, self.player):
            c = Client()
            c.force_login(user)
            self.post("rules", client=c)
        self.assertFalse(Attempt.objects.get().settled)
        c = Client()
        c.force_login(mod)
        self.assertNotContains(c.get("/staff/"), "Calculate with AI")

    def test_bad_input(self):
        self.assertEqual(self.client.post("/staff/settle/", {"day": "nope"}).status_code, 302)
        self.assertEqual(self.client.get("/staff/settle/").status_code, 405)
        self.client.post("/staff/settle/", {"day": "2020-01-01", "mode": "rules"})
        self.assertFalse(Attempt.objects.get().settled)


class PoolTests(TestCase):
    def test_parse_pool_basics(self):
        rows, warnings = pool.parse_pool("Hidden | HD, hid\n\n  Hard   Rock  |HR\nFlashlight\n")
        self.assertEqual(rows, [
            {"text": "Hidden", "aliases": ["HD", "hid"]},
            {"text": "Hard Rock", "aliases": ["HR"]},
            {"text": "Flashlight", "aliases": []},
        ])
        self.assertEqual(warnings, [])

    def test_duplicates_merge_and_ambiguous_aliases_are_dropped(self):
        rows, warnings = pool.parse_pool("Hidden | HD\nhidden | hid\nHard Rock | HD, HR")
        self.assertEqual([r["text"] for r in rows], ["Hidden", "Hard Rock"])
        self.assertEqual(rows[0]["aliases"], ["HD", "hid"])
        self.assertEqual(rows[1]["aliases"], ["HR"])  # HD already belongs to Hidden
        self.assertEqual(len(warnings), 1)

    def test_round_trip(self):
        text = "Hidden | HD, hid\nHard Rock | HR\nFlashlight"
        rows, _ = pool.parse_pool(text)
        self.assertEqual(pool.rows_to_text(rows), text)

    def test_merge_rows_only_adds(self):
        merged, added = pool.merge_rows(
            [{"text": "Hidden", "aliases": ["HD"]}],
            [{"text": "HD", "aliases": []}, {"text": "Mirror", "aliases": ["mir"]}, {"text": "mirror", "aliases": []}],
        )
        self.assertEqual(added, 1)
        self.assertEqual([r["text"] for r in merged], ["Hidden", "Mirror"])


class LlmHelperTests(TestCase):
    def test_extract_json_tolerates_fences_and_chatter(self):
        self.assertEqual(llm._extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(llm._extract_json('Sure! Here you go: {"a": 1} hope that helps'), {"a": 1})
        self.assertIsNone(llm._extract_json("nothing here"))

    @override_settings(LLM_API_KEY="")
    def test_no_key_means_no_call(self):
        with mock.patch("game.llm.requests.post") as post:
            self.assertIsNone(llm._chat_json("s", "u"))
            self.assertIsNone(llm.expand_pool("Name a thing", []))
        post.assert_not_called()

    @override_settings(LLM_API_KEY="k")
    def test_retries_without_json_mode_after_a_400(self):
        bad = mock.Mock(status_code=400)
        good = mock.Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '{"tiers": {"Hidden": 2}}'}}]}
        with mock.patch("game.llm.requests.post", side_effect=[bad, good]) as post:
            data = llm._chat_json("s", "u")
        self.assertEqual(data, {"tiers": {"Hidden": 2}})
        self.assertIn("response_format", post.call_args_list[0].kwargs["json"])
        self.assertNotIn("response_format", post.call_args_list[1].kwargs["json"])

    @override_settings(LLM_API_KEY="k")
    def test_suggest_tiers_ignores_unknown_answers_and_bad_values(self):
        reply = {"tiers": {"hidden": 2, "Invented": 4, "Mirror": "x", "Taiko": 9}}
        with mock.patch("game.llm._chat_json", return_value=reply):
            out = llm.suggest_tiers("q", [("Hidden", 5), ("Mirror", 1), ("Taiko", 2)], {})
        self.assertEqual(out, {"Hidden": 2})

    @override_settings(LLM_API_KEY="primary-key", LLM_BASE_URL="https://a.example/v1", LLM_MODEL="a-model")
    def test_ui_key_is_tried_before_server_primary(self):
        good = mock.Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '{"answers": []}'}}]}
        extra = {"api_key": "extra-key", "base_url": "https://b.example/v1", "model": "b-model"}
        with mock.patch("game.llm.requests.post", side_effect=[good]) as post:
            data, via, err = llm._chat_with_via("s", "u", attempts=1, extra=extra)
        self.assertEqual(data, {"answers": []})
        self.assertEqual(via, "b.example")
        self.assertEqual(err, "")
        self.assertIn("b.example", post.call_args.kwargs.get("url") or post.call_args.args[0])
        self.assertEqual(llm.providers(extra=extra)[0]["api_key"], "extra-key")

    @override_settings(LLM_API_KEY="primary-key", LLM_BASE_URL="https://a.example/v1", LLM_MODEL="a-model")
    def test_falls_through_to_server_when_ui_key_fails(self):
        bad = mock.Mock(status_code=429)
        good = mock.Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '{"answers": []}'}}]}
        extra = {"api_key": "extra-key", "base_url": "https://b.example/v1", "model": "b-model"}
        with mock.patch("game.llm.time.sleep"), mock.patch("game.llm.requests.post", side_effect=[bad, bad, bad, good]) as post:
            data = llm._chat_json("s", "u", attempts=3, extra=extra)
        self.assertEqual(data, {"answers": []})
        urls = [c.kwargs.get("url") or c.args[0] for c in post.call_args_list]
        self.assertTrue(any("b.example" in u for u in urls[:3]))
        self.assertTrue(any("a.example" in u for u in urls))

    def test_parse_extra_provider_accepts_presets_and_custom(self):
        self.assertIsNone(llm.parse_extra_provider({}))
        parsed = llm.parse_extra_provider({"provider": "openai", "api_key": " sk-x "})
        self.assertEqual(parsed["api_key"], "sk-x")
        self.assertEqual(parsed["base_url"], "https://api.openai.com/v1")
        self.assertEqual(parsed["model"], "gpt-4o-mini")
        gemini = llm.parse_extra_provider(
            {"provider": "gemini", "api_key": "AIza", "model": "gemini-2.5-flash-lite"}
        )
        # Named presets ignore stale model/url from the browser and use concrete known-good values.
        self.assertEqual(gemini["base_url"], "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(gemini["model"], "gemini-3.5-flash-lite")
        stale = llm.parse_extra_provider(
            {
                "provider": "custom",
                "api_key": "AIza",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "model": "gemini-2.5-flash-lite",
            }
        )
        self.assertEqual(stale["model"], "gemini-3.5-flash-lite")
        custom = llm.parse_extra_provider(
            {"provider": "custom", "api_key": "k", "base_url": "https://x.test/v1/", "model": "m"}
        )
        self.assertEqual(custom, {"api_key": "k", "base_url": "https://x.test/v1", "model": "m"})

    @override_settings(LLM_API_KEY="", LLM_FALLBACK_API_KEY="fb")
    def test_env_fallback_counts_as_configured(self):
        self.assertTrue(llm.llm_configured())
        self.assertEqual(llm.providers()[0]["api_key"], "fb")


class QuestionBankTests(TestCase):
    def test_bank_questions_all_have_big_pools(self):
        prompts = [p for p, _, _ in QUESTIONS]
        self.assertEqual(len(set(prompts)), len(prompts))
        for prompt, _, text in QUESTIONS:
            rows, warnings = pool.parse_pool(text)
            self.assertGreaterEqual(len(rows), 15, prompt)
            self.assertEqual(warnings, [], prompt)

    def test_seed_command_adds_them_pending_and_is_idempotent(self):
        call_command("seed_questions", verbosity=0)
        self.assertEqual(Question.objects.filter(status="pending", source="generated").count(), len(QUESTIONS))
        self.assertFalse(Question.objects.exclude(date=None).exists())
        call_command("seed_questions", verbosity=0)
        self.assertEqual(Question.objects.count(), len(QUESTIONS))
        for q in Question.objects.all():
            self.assertGreaterEqual(q.answers.count(), scheduling.MIN_POOL)


@override_settings(RATELIMIT_ENABLED=False, LLM_API_KEY="k")
class AiFillTests(TestCase):
    def setUp(self):
        from . import aifill

        self.aifill = aifill
        self.admin = make_user(60)
        roles.set_role(self.admin, roles.ROLE_ADMIN)
        self.client = Client()
        self.client.force_login(self.admin)
        self.q = Question.objects.create(prompt="Name a mapper", status=Question.Status.APPROVED)
        for i in range(3):
            AcceptedAnswer.objects.create(question=self.q, text=f"seed {i}")

    def step(self, **payload):
        return self.client.post("/staff/ai-fill/", json.dumps(payload), content_type="application/json")

    def test_a_batch_adds_new_answers_and_never_removes(self):
        extra = [{"text": f"new {i}", "aliases": []} for i in range(20)] + [{"text": "seed 0", "aliases": ["zero"]}]
        with mock.patch("game.llm.expand_pool_result", return_value=(extra, "test.host", "")):
            data = self.step(target=100).json()
        self.assertEqual(data["state"], "working")
        self.assertEqual(data["added"], 20)
        self.assertEqual(self.q.answers.count(), 23)
        self.assertIn("zero", self.q.answers.get(text="seed 0").aliases)
        self.assertEqual(Question.objects.get(pk=self.q.pk).ai_stalls, 0)

    def test_new_answers_are_matchable(self):
        with mock.patch("game.llm.expand_pool_result", return_value=([{"text": "Cookiezi Fan", "aliases": []}], "test.host", "")):
            self.step(target=100)
        self.assertIn("cookiezifan", self.q.answers.get(text="Cookiezi Fan").match_keys)

    def test_a_dry_topic_is_skipped_only_after_three_weak_batches_in_a_row(self):
        weak = [{"text": "one more", "aliases": []}]
        with mock.patch("game.llm.expand_pool_result", return_value=(weak, "test.host", "")):
            first = self.step(target=100).json()
            self.assertFalse(first["used_up"])  # one weak batch is not enough to give up
            self.assertEqual(self.aifill.overview(100)["todo"], 1)
            self.step(target=100)
            third = self.step(target=100).json()
        self.assertTrue(third["used_up"])
        self.assertEqual(Question.objects.get(pk=self.q.pk).ai_stalls, 3)
        overview = self.aifill.overview(100)
        self.assertEqual((overview["below"], overview["stuck"], overview["todo"]), (1, 1, 0))
        with mock.patch("game.llm.expand_pool_result") as ask:
            self.assertEqual(self.step(target=100).json()["state"], "done")
            ask.assert_not_called()
        with mock.patch("game.llm.expand_pool_result", return_value=([], "test.host", "")) as ask:
            self.step(target=100, retry_full=True)
            ask.assert_called_once()

    def test_a_good_batch_resets_the_stall_count(self):
        Question.objects.filter(pk=self.q.pk).update(ai_stalls=2)
        good = [{"text": f"good {i}", "aliases": []} for i in range(10)]
        with mock.patch("game.llm.expand_pool_result", return_value=(good, "test.host", "")):
            self.step(target=100)
        self.assertEqual(Question.objects.get(pk=self.q.pk).ai_stalls, 0)

    def test_no_answer_from_the_ai_asks_the_page_to_wait(self):
        with mock.patch("game.llm.expand_pool_result", return_value=(None, "", "")):
            data = self.step(target=100).json()
        self.assertEqual(data["state"], "retry")
        self.assertEqual(self.q.answers.count(), 3)

    def test_only_unplayed_approved_questions_are_filled(self):
        from .tests import DAY

        Question.objects.create(prompt="pending", status=Question.Status.PENDING)
        Question.objects.filter(pk=self.q.pk).update(date=DAY)  # played long ago (today is 2026)
        with mock.patch("game.llm.expand_pool_result") as ask:
            self.assertEqual(self.step(target=100).json()["state"], "done")
            ask.assert_not_called()

    def test_a_question_at_the_target_is_done(self):
        AcceptedAnswer.objects.bulk_create(
            AcceptedAnswer(question=self.q, text=f"bulk {i}", match_keys=[f"bulk{i}"]) for i in range(100)
        )
        self.assertEqual(self.aifill.overview(100)["todo"], 0)
        self.assertEqual(self.aifill.overview(300)["todo"], 1)

    def test_bad_target_falls_back_to_100(self):
        self.assertEqual(self.aifill.clean_target("5"), 100)
        self.assertEqual(self.aifill.clean_target("1000"), 1000)
        self.assertEqual(self.aifill.clean_target(None), 100)

    def test_only_admins_can_use_it(self):
        mod = make_user(61)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        client = Client()
        client.force_login(mod)
        self.assertNotEqual(client.post("/staff/ai-fill/", "{}", content_type="application/json").status_code, 200)
        self.assertNotEqual(Client().post("/staff/ai-fill/", "{}", content_type="application/json").status_code, 200)

    def test_button_is_on_the_staff_page(self):
        html = self.client.get("/staff/?show=approved").content.decode()
        self.assertIn("Add answers with AI", html)
        self.assertIn("Use another AI provider too", html)
        self.assertNotIn("Add answers with AI", self.client.get("/staff/").content.decode())
        self.assertNotIn("Add answers with AI", self.client.get("/staff/admin/").content.decode())
        mod = make_user(62)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        c = Client()
        c.force_login(mod)
        self.assertNotIn("Add answers with AI", c.get("/staff/?show=approved").content.decode())

    @override_settings(LLM_API_KEY="")
    def test_extra_provider_key_alone_can_run_a_batch(self):
        extra = [{"text": "only from extra", "aliases": []}]
        with mock.patch("game.llm.expand_pool_result", return_value=(extra, "api.openai.com", "")) as ask:
            data = self.step(
                target=100,
                provider="openai",
                api_key="sk-from-ui",
                base_url="https://api.openai.com/v1",
                model="gpt-4o-mini",
            ).json()
        self.assertEqual(data["state"], "working")
        self.assertEqual(data["added"], 1)
        self.assertEqual(data["via"], "api.openai.com")
        self.assertEqual(ask.call_args.kwargs["extra"]["api_key"], "sk-from-ui")

    def test_exclude_skips_listed_questions(self):
        other = Question.objects.create(prompt="Name a skin", status=Question.Status.APPROVED)
        AcceptedAnswer.objects.create(question=other, text="default")
        with mock.patch("game.llm.expand_pool_result", return_value=([{"text": "new one", "aliases": []}], "test.host", "")) as ask:
            data = self.step(target=100, exclude=[self.q.pk]).json()
        self.assertEqual(data["state"], "working")
        self.assertEqual(data["question"], "Name a skin")
        self.assertEqual(data["excluded"], 1)
        self.assertEqual(ask.call_args.kwargs["extra"], None)
        # Excluding everything finishes immediately.
        with mock.patch("game.llm.expand_pool_result") as ask_all:
            done = self.step(target=100, exclude=[self.q.pk, other.pk]).json()
        self.assertEqual(done["state"], "done")
        ask_all.assert_not_called()

    def test_get_lists_questions_for_the_exclude_picker(self):
        data = self.client.get("/staff/ai-fill/?target=300").json()
        self.assertEqual((data["total"], data["below"], data["todo"], data["target"]), (1, 1, 1, 300))
        self.assertEqual(data["questions"][0]["id"], self.q.pk)
        self.assertIn("prompt", data["questions"][0])

    @override_settings(LLM_API_KEY="k")
    def test_gemini_calls_use_minimal_thinking_on_3x(self):
        good = mock.Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '{"answers": []}'}}]}
        extra = {
            "api_key": "AIza",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "model": "gemini-3.5-flash-lite",
        }
        with mock.patch("game.llm.requests.post", return_value=good) as post:
            data, via, err = llm._chat_with_via("s", "u", attempts=1, extra=extra)
        self.assertEqual((data, via, err), ({"answers": []}, "generativelanguage.googleapis.com", ""))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], "gemini-3.5-flash-lite")
        self.assertEqual(body["reasoning_effort"], "minimal")
        self.assertNotIn("response_format", body)
        self.assertLessEqual(body["max_tokens"], 2048)

    @override_settings(LLM_API_KEY="")
    def test_gemini_404_retries_with_default_model(self):
        missing = mock.Mock(status_code=404)
        missing.json.return_value = {"error": {"message": "no longer available to new users", "status": "NOT_FOUND"}}
        missing.text = ""
        good = mock.Mock(status_code=200)
        good.json.return_value = {"choices": [{"message": {"content": '{"answers": []}'}}]}
        # Bypass alias rewrite so we exercise the 404 retry path.
        extra = {
            "api_key": "AIza",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "model": "gemini-legacy-test",
        }
        with mock.patch("game.llm.requests.post", side_effect=[missing, good]) as post:
            data, via, err = llm._chat_with_via("s", "u", attempts=2, extra=extra)
        self.assertEqual((data, via, err), ({"answers": []}, "generativelanguage.googleapis.com", ""))
        self.assertEqual(post.call_args_list[0].kwargs["json"]["model"], "gemini-legacy-test")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["model"], "gemini-3.5-flash-lite")

    def test_get_gives_the_count_for_a_target(self):
        data = self.client.get("/staff/ai-fill/?target=300").json()
        self.assertEqual((data["total"], data["below"], data["todo"], data["target"]), (1, 1, 1, 300))


@override_settings(RATELIMIT_ENABLED=False)
class AnswerSuggestionTests(TestCase):
    def setUp(self):
        from .tests import play_all

        make_set()
        self.player = make_user(70)
        with at(T0):
            play_all(self.player, ["hd", "taiko", "SH"])
        self.q = Response.objects.filter(attempt__user=self.player).order_by("position").first().question
        self.client = Client()
        self.client.force_login(self.player)

    def send(self, text, question=None, client=None):
        with at(T0 + timedelta(minutes=5)):
            return (client or self.client).post(
                "/api/game/suggest-answer/",
                json.dumps({"question_id": (question or self.q).pk, "text": text}),
                content_type="application/json",
            )

    def test_a_suggestion_goes_straight_into_the_pool(self):
        res = self.send("Totally New Answer")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["added"])
        s = AnswerSuggestion.objects.get()
        self.assertEqual((s.user, s.question, s.status), (self.player, self.q, "added"))
        self.assertTrue(self.q.answers.filter(text="Totally New Answer").exists())

    def test_the_new_answer_works_for_someone_still_playing(self):
        from . import services

        self.send("Totally New Answer")
        late = make_user(75)
        with at(T0 + timedelta(minutes=6)):
            state = services.start_next(late)
        qid = state["current"]["question_id"]
        self.assertEqual(qid, self.q.pk)  # everyone starts on question 1
        with at(T0 + timedelta(minutes=6, seconds=5)):
            _, result = services.submit_answer(late, qid, "totally new answer")
        self.assertEqual(result["matched"], "Totally New Answer")

    def test_answers_already_accepted_or_a_typo_of_one_are_turned_down(self):
        existing = self.q.answers.first().text
        before = self.q.answers.count()
        for attempt in (existing, existing.upper()):
            self.assertEqual(self.send(attempt).status_code, 409)
        self.assertEqual(AnswerSuggestion.objects.count(), 0)
        self.assertEqual(self.q.answers.count(), before)

    def test_same_suggestion_twice_counts_once(self):
        self.send("Brand New")
        self.assertTrue(self.send("brand  new").json()["repeat"])
        self.assertEqual(AnswerSuggestion.objects.count(), 1)

    def test_five_per_question(self):
        for word in ("zebra", "quartz", "mango", "violin", "jupiter"):
            self.assertEqual(self.send(f"{word} {word[::-1]}").status_code, 200)
        self.assertEqual(self.send("yet another unrelated thing").status_code, 429)

    def test_past_the_cap_suggestions_wait_for_staff(self):
        from . import services

        with mock.patch.object(services, "PLAYER_ADDED_CAP", 0):
            res = self.send("Waiting Answer")
        self.assertFalse(res.json()["added"])
        self.assertEqual(AnswerSuggestion.objects.get().status, "pending")
        self.assertFalse(self.q.answers.filter(text="Waiting Answer").exists())

    def test_empty_and_overlong_are_rejected(self):
        self.assertEqual(self.send("   ").status_code, 400)
        self.assertEqual(self.send("x" * 101).status_code, 400)

    def test_must_have_played_that_question(self):
        other = Question.objects.create(prompt="Never played", status=Question.Status.APPROVED)
        self.assertEqual(self.send("anything", question=other).status_code, 403)

    def test_must_have_finished_the_whole_set(self):
        from .tests import play_all

        stranger = make_user(71)
        with at(T0):
            services_start = __import__("game.services", fromlist=["x"]).start_next(stranger)
        client = Client()
        client.force_login(stranger)
        self.assertEqual(self.send("anything", client=client).status_code, 403)

    def test_must_be_signed_in(self):
        self.assertEqual(self.send("anything", client=Client()).status_code, 401)

    def mod_client(self, n):
        mod = make_user(n)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        c = Client()
        c.force_login(mod)
        return c

    def waiting(self, text="Brand New"):
        return AnswerSuggestion.objects.create(question=self.q, user=self.player, text=text)

    def test_staff_can_add_a_waiting_suggestion_to_the_pool(self):
        s = self.waiting()
        c = self.mod_client(72)
        page = c.get(f"/staff/questions/{self.q.pk}/").content.decode()
        self.assertIn("Answers players suggested", page)
        self.assertIn("Brand New", page)
        before = self.q.answers.count()
        c.post(f"/staff/questions/{self.q.pk}/suggestions/", {"key": s.key, "action": "add"})
        self.assertEqual(self.q.answers.count(), before + 1)
        s.refresh_from_db()
        self.assertEqual(s.status, "added")

    def test_staff_can_remove_a_player_added_answer(self):
        self.send("Junk Entry")
        c = self.mod_client(74)
        self.assertIn("Answers players added", c.get(f"/staff/questions/{self.q.pk}/").content.decode())
        key = AnswerSuggestion.objects.get().key
        c.post(f"/staff/questions/{self.q.pk}/suggestions/", {"key": key, "action": "remove"})
        self.assertFalse(self.q.answers.filter(text="Junk Entry").exists())
        self.assertEqual(AnswerSuggestion.objects.get().status, "dismissed")

    def test_staff_can_dismiss_and_players_cannot_review(self):
        s = self.waiting("Meh")
        self.assertNotEqual(self.client.post(f"/staff/questions/{self.q.pk}/suggestions/", {"key": s.key, "action": "add"}).status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.status, "pending")
        c = self.mod_client(73)
        before = self.q.answers.count()
        c.post(f"/staff/questions/{self.q.pk}/suggestions/", {"key": s.key, "action": "dismiss"})
        s.refresh_from_db()
        self.assertEqual(s.status, "dismissed")
        self.assertEqual(self.q.answers.count(), before)


@override_settings(RATELIMIT_ENABLED=False)
class ResetDayTests(TestCase):
    def setUp(self):
        from .tests import play_all

        make_set()
        self.player = make_user(80)
        User = type(self.player)
        User.objects.filter(pk=self.player.pk).update(osu_username="soft kitten")
        with at(T0):
            play_all(self.player, ["hd", "taiko", "SH"])
        self.other = make_user(81)
        with at(T0):
            play_all(self.other, ["hd", "taiko", "SH"])
        self.admin = make_user(82)
        roles.set_role(self.admin, roles.ROLE_ADMIN)
        self.client = Client()
        self.client.force_login(self.admin)

    def reset(self, name="Soft Kitten", client=None):
        with at(T0 + timedelta(hours=1)):
            return (client or self.client).post("/staff/reset-day/", {"player": name, "day": DAY.isoformat()})

    def test_clears_only_that_players_day_and_lets_them_play_again(self):
        self.assertEqual(self.reset().status_code, 302)
        self.assertFalse(Attempt.objects.filter(user=self.player, date=DAY).exists())
        self.assertTrue(Attempt.objects.filter(user=self.other, date=DAY).exists())
        self.assertEqual(Response.objects.filter(attempt__user=self.player).count(), 0)
        from .tests import play_all

        with at(T0 + timedelta(hours=2)):
            play_all(self.player, ["hd", "taiko", "SH"], start=T0 + timedelta(hours=2))
        self.assertTrue(Attempt.objects.filter(user=self.player, date=DAY).exists())

    def test_unknown_player_changes_nothing(self):
        self.reset("nobody at all")
        self.assertEqual(Attempt.objects.count(), 2)

    def test_only_admins(self):
        mod = make_user(83)
        roles.set_role(mod, roles.ROLE_MODERATOR)
        c = Client()
        c.force_login(mod)
        self.reset(client=c)
        self.assertEqual(Attempt.objects.count(), 2)

    def test_card_is_on_the_admin_page_only(self):
        self.assertIn("Reset a player", self.client.get("/staff/admin/").content.decode())
        self.assertNotIn("Reset a player", self.client.get("/staff/").content.decode())
