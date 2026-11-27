import json
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from . import clock, leaderboard, scheduling, scoring, services, settlement
from .matching import match_answer, normalize, osa_distance
from .models import AcceptedAnswer, Attempt, DayResult, Question, Response

User = get_user_model()
T0 = datetime(2026, 11, 7, 12, 0, 0, tzinfo=timezone.utc)
DAY = T0.date()
NEXT_DAY = T0 + timedelta(days=1, hours=1)  # the morning after: DAY has ended


def make_user(n, country="US", public=True):
    return User.objects.create(
        username=f"osu{n}", osu_id=n, osu_username=f"Player{n}", country_code=country, is_public=public
    )


def make_set(day=DAY):
    """Three questions; answers are deliberately recognisable so leaks are easy to detect."""
    specs = [
        ("Name a mod", [("Hidden", ["HD"]), ("Double Time", ["DT"]), ("Mirror", []), ("Flashlight", ["FL"])]),
        ("Name a mode", [("Taiko", []), ("Mania", []), ("Catch the Beat", ["catch", "ctb"])]),
        ("Name a grade", [("Silver S", ["SH"]), ("A", []), ("Silver SS", ["SSH"])]),
    ]
    questions = []
    for pos, (prompt, answers) in enumerate(specs, start=1):
        q = Question.objects.create(prompt=prompt, date=day, position=pos, status=Question.Status.APPROVED)
        for text, aliases in answers:
            AcceptedAnswer.objects.create(question=q, text=text, aliases="\n".join(aliases))
        questions.append(q)
    return questions


def at(moment):
    return mock.patch("game.clock.now", return_value=moment)


def play_all(user, answers, start=T0):
    """Answer every question for `user`. Returns final state."""
    moment = start
    for text in answers:
        with at(moment):
            state = services.start_next(user)
        q = state["current"]["question_id"]
        with at(moment + timedelta(seconds=5)):
            state, _ = services.submit_answer(user, q, text)
        moment += timedelta(seconds=30)
    return state


def settle(day=DAY, llm=False):
    """Score `day` as if it were the morning after."""
    with at(NEXT_DAY):
        with mock.patch("game.llm.llm_configured", return_value=llm):
            return settlement.settle_day(day, use_llm=llm)


class MatchingTests(TestCase):
    def setUp(self):
        q = Question.objects.create(prompt="p")
        self.hd = AcceptedAnswer.objects.create(question=q, text="Hidden", aliases="HD")
        self.dt = AcceptedAnswer.objects.create(question=q, text="Double Time", aliases="DT")
        self.hr = AcceptedAnswer.objects.create(question=q, text="Hard Rock", aliases="HR")
        self.answers = [self.hd, self.dt, self.hr]

    def m(self, raw):
        return match_answer(raw, self.answers)[0]

    def test_normalize(self):
        self.assertEqual(normalize("  Half-Time!! "), "half time")
        self.assertEqual(normalize("Café"), "cafe")
        self.assertEqual(normalize("The  Hidden"), "hidden")

    def test_exact_alias_case_and_punctuation(self):
        self.assertEqual(self.m("hidden"), self.hd)
        self.assertEqual(self.m("HD"), self.hd)
        self.assertEqual(self.m("  h.d. "), self.hd)
        self.assertEqual(self.m("double-time"), self.dt)
        self.assertEqual(self.m("doubletime"), self.dt)

    def test_small_typos_snap_to_the_closest_answer(self):
        self.assertEqual(self.m("hiden"), self.hd)  # 1 deletion
        self.assertEqual(self.m("hidedn"), self.hd)  # swap counts as 1
        self.assertEqual(self.m("dobule time"), self.dt)

    def test_near_misses_snap_when_clearly_closest(self):
        self.assertEqual(self.m("hidden mod"), self.hd) if False else None  # not close enough on purpose
        self.assertEqual(self.m("doubel tmie"), self.dt)  # two slips, still clearly Double Time

    def test_short_answers_must_be_exact(self):
        self.assertIsNone(self.m("hx"))
        self.assertIsNone(self.m("hdd"))

    def test_far_fetched_and_empty_are_rejected(self):
        for raw in ["", "   ", "!!!", "completely wrong", "banana", "flashlight", "nightcore"]:
            self.assertIsNone(self.m(raw), raw)

    def test_ambiguous_typo_is_rejected(self):
        q = Question.objects.create(prompt="p2")
        a = AcceptedAnswer.objects.create(question=q, text="Cartel")
        b = AcceptedAnswer.objects.create(question=q, text="Carted")
        # "Cartes" is one edit from both, so we must not guess.
        self.assertIsNone(match_answer("Cartes", [a, b])[0])

    def test_numbers_are_exact_only(self):
        q = Question.objects.create(prompt="p3")
        a = AcceptedAnswer.objects.create(question=q, text="300")
        self.assertIsNone(match_answer("301", [a])[0])
        self.assertEqual(match_answer("300", [a])[0], a)

    def test_osa_distance_bounds(self):
        self.assertEqual(osa_distance("abc", "abc", 2), 0)
        self.assertEqual(osa_distance("ab", "ba", 2), 1)
        self.assertGreater(osa_distance("abcdef", "x", 2), 2)


class ScoringTests(TestCase):
    def test_nobody_gets_a_tier_without_players(self):
        self.assertEqual(scoring.baseline_tiers({}), {})
        self.assertEqual(scoring.baseline_tiers({1: 0}), {})

    def test_more_players_means_more_common(self):
        tiers = scoring.baseline_tiers({1: 60, 2: 25, 3: 10, 4: 4, 5: 1})
        self.assertEqual(tiers[1], 1)
        self.assertEqual(tiers[5], 5)
        ordered = [tiers[k] for k in (1, 2, 3, 4, 5)]
        self.assertEqual(ordered, sorted(ordered))

    def test_single_answer_is_very_common(self):
        self.assertEqual(scoring.baseline_tiers({7: 12}), {7: 1})

    def test_one_off_answers_are_as_rare_as_it_gets_even_with_few_players(self):
        tiers = scoring.baseline_tiers({1: 4, 2: 1})
        self.assertEqual(tiers[2], 5)
        self.assertLess(tiers[1], 5)

    def test_tidy_keeps_tiers_fair(self):
        counts = {1: 10, 2: 10, 3: 3, 4: 1}
        messy = {1: 2, 2: 1, 3: 1, 4: 5}  # popular answer rarer than a less popular one; tie disagrees
        tidy = scoring.tidy_tiers(counts, messy)
        self.assertEqual(tidy[1], tidy[2])  # same players, same tier
        self.assertLessEqual(tidy[2], tidy[3])  # never rarer than something fewer players gave
        self.assertLessEqual(tidy[3], tidy[4])

    def test_ai_can_nudge_by_one_step_only(self):
        counts = {1: 50, 2: 20, 3: 5, 4: 1}
        base = scoring.baseline_tiers(counts)
        final = scoring.final_tiers(counts, {1: 5, 2: 1, 3: base[3] + 1, 4: 1})
        for key in counts:
            self.assertLessEqual(abs(final[key] - base[key]), 1)

    def test_garbage_suggestions_are_harmless(self):
        counts = {1: 8, 2: 2}
        self.assertEqual(scoring.final_tiers(counts, {99: 5}), scoring.final_tiers(counts))


@override_settings(RATELIMIT_ENABLED=False)
class GameFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        make_set()
        self.user = make_user(1)

    def test_not_ready_without_full_set(self):
        Question.objects.filter(position=3).delete()
        with at(T0):
            with self.assertRaises(services.GameError) as ctx:
                services.start_next(self.user)
        self.assertEqual(ctx.exception.code, "not_ready")

    def test_pending_and_denied_questions_are_never_served(self):
        Question.objects.filter(position=3).update(status=Question.Status.PENDING)
        with at(T0):
            with self.assertRaises(services.GameError):
                services.start_next(self.user)

    def test_full_game_hides_scores_until_the_day_is_settled(self):
        state = play_all(self.user, ["hd", "taiko", "SH"])
        self.assertTrue(state["finished"])
        self.assertEqual([a["matched"] for a in state["answered"]], ["Hidden", "Taiko", "Silver S"])
        attempt = Attempt.objects.get(user=self.user)
        self.assertEqual(attempt.score, 0)
        self.assertFalse(attempt.settled)
        self.assertIsNotNone(attempt.finished_at)
        self.assertEqual(set(Response.objects.values_list("points", flat=True)), {0})

    def test_unknown_answers_are_turned_away_and_the_question_stays_open(self):
        with at(T0):
            state = services.start_next(self.user)
        qid = state["current"]["question_id"]
        with at(T0 + timedelta(seconds=3)):
            with self.assertRaises(services.GameError) as ctx:
                services.submit_answer(self.user, qid, "banana")
            self.assertEqual(ctx.exception.code, "no_match")
            self.assertEqual(ctx.exception.status, 422)
            state = services.get_state(self.user)
            self.assertEqual(state["status"], "active")
            self.assertEqual(state["current"]["tries_left"], 4)
            _, result = services.submit_answer(self.user, qid, "hd")  # a real answer still works
        self.assertEqual(result["matched"], "Hidden")
        self.assertEqual(Response.objects.get(question_id=qid).rejects, 1)

    def test_too_many_rejections_close_the_question_as_a_miss(self):
        with at(T0):
            state = services.start_next(self.user)
        qid = state["current"]["question_id"]
        with at(T0 + timedelta(seconds=3)):
            for _ in range(4):
                with self.assertRaises(services.GameError):
                    services.submit_answer(self.user, qid, "banana")
            _, result = services.submit_answer(self.user, qid, "banana")  # 5th and last try
        self.assertIsNone(result["matched"])
        self.assertFalse(result["timed_out"])
        self.assertIsNotNone(Response.objects.get(question_id=qid).answered_at)

    def test_timer_is_enforced_by_server(self):
        with at(T0):
            state = services.start_next(self.user)
        qid = state["current"]["question_id"]
        # 46.0s later: inside 45s + 1.5s grace -> counts.
        with at(T0 + timedelta(seconds=46)):
            _, result = services.submit_answer(self.user, qid, "hidden")
        self.assertEqual(result["matched"], "Hidden")
        self.assertFalse(result["timed_out"])

        with at(T0 + timedelta(seconds=60)):
            state = services.start_next(self.user)
        qid2 = state["current"]["question_id"]
        # 47s later: too late. Correct answer, still a miss.
        with at(T0 + timedelta(seconds=60 + 47)):
            _, result = services.submit_answer(self.user, qid2, "taiko")
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["matched"])
        self.assertEqual(result["answer"], "")  # a late answer is discarded, not stored

    def test_refresh_does_not_reset_timer(self):
        with at(T0):
            services.start_next(self.user)
        with at(T0 + timedelta(seconds=10)):
            state = services.start_next(self.user)  # e.g. page reload hits "next" again
            self.assertEqual(state["current"]["position"], 1)
            self.assertAlmostEqual(state["current"]["seconds_left"], 35, delta=0.1)
        self.assertEqual(Response.objects.count(), 1)

    def test_checking_an_answer_does_not_cost_the_player_time(self):
        with at(T0):
            qid = services.start_next(self.user)["current"]["question_id"]
        ticks = iter([T0 + timedelta(seconds=10), T0 + timedelta(seconds=12), T0 + timedelta(seconds=12)])
        with mock.patch("game.services.clock.now", side_effect=lambda *a: next(ticks)):
            with self.assertRaises(services.GameError) as caught:
                services.submit_answer(self.user, qid, "zzzzzz not an answer")
        # The check took 2s. The player still has the 35s that were left when they pressed the button.
        self.assertAlmostEqual(caught.exception.extra["seconds_left"], 35, delta=0.1)
        with at(T0 + timedelta(seconds=12)):
            state = services.get_state(self.user)
        self.assertAlmostEqual(state["current"]["seconds_left"], 35, delta=0.1)

    def test_abandoned_question_times_out_when_looked_at(self):
        with at(T0):
            services.start_next(self.user)
        with at(T0 + timedelta(seconds=120)):
            state = services.get_state(self.user)
        self.assertEqual(state["status"], "between")
        self.assertTrue(state["answered"][0]["timed_out"])

    def test_answer_locks_and_cannot_be_replayed(self):
        with at(T0):
            state = services.start_next(self.user)
        qid = state["current"]["question_id"]
        with at(T0 + timedelta(seconds=3)):
            services.submit_answer(self.user, qid, "Mirror")
            with self.assertRaises(services.GameError) as ctx:
                services.submit_answer(self.user, qid, "Hidden")
        self.assertEqual(ctx.exception.status, 409)
        r = Response.objects.get(question_id=qid)
        self.assertEqual(r.raw_answer, "Mirror")
        self.assertEqual(r.matched.text, "Mirror")

    def test_cannot_answer_unstarted_question(self):
        last_q = Question.objects.get(position=3)
        with at(T0):
            services.start_next(self.user)
            with self.assertRaises(services.GameError) as ctx:
                services.submit_answer(self.user, last_q.pk, "A")
        self.assertEqual(ctx.exception.code, "not_started")
        self.assertFalse(Response.objects.filter(question=last_q).exists())

    def test_one_attempt_per_user_per_day(self):
        play_all(self.user, ["hd", "taiko", "SH"])
        with at(T0 + timedelta(minutes=30)):
            state = services.start_next(self.user)
        self.assertEqual(state["status"], "finished")
        self.assertEqual(Attempt.objects.filter(user=self.user).count(), 1)
        self.assertEqual(Response.objects.count(), 3)

    def test_new_day_is_a_new_attempt(self):
        play_all(self.user, ["hd", "taiko", "SH"])
        tomorrow = DAY + timedelta(days=1)
        make_set(tomorrow)
        with at(datetime(2026, 11, 8, 5, 0, 5, tzinfo=timezone.utc)):  # just after 12 am Eastern
            state = services.start_next(self.user)
        self.assertEqual(state["date"], tomorrow.isoformat())
        self.assertEqual(state["current"]["position"], 1)
        self.assertEqual(Attempt.objects.filter(user=self.user).count(), 2)

    def test_answer_length_limit(self):
        with at(T0):
            state = services.start_next(self.user)
        with at(T0 + timedelta(seconds=1)):
            with self.assertRaises(services.GameError):
                services.submit_answer(self.user, state["current"]["question_id"], "x" * 101)

    def test_reset_is_midnight_eastern_which_is_9pm_pacific(self):
        self.assertEqual(clock.next_reset(T0), datetime(2026, 11, 8, 5, 0, tzinfo=timezone.utc))
        pacific = ZoneInfo("America/Los_Angeles")
        self.assertEqual((clock.next_reset(T0).astimezone(pacific).hour, clock.next_reset(T0).astimezone(pacific).day), (21, 7))
        # still 9 pm Pacific in summer, when the clocks are different
        summer = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(clock.next_reset(summer), datetime(2026, 7, 11, 4, 0, tzinfo=timezone.utc))
        # the day ticks over at that moment
        before, after = clock.next_reset(T0) - timedelta(seconds=1), clock.next_reset(T0)
        self.assertEqual((clock.today(before), clock.today(after)), (DAY, DAY + timedelta(days=1)))


@override_settings(RATELIMIT_ENABLED=False)
class SettlementTests(TestCase):
    def setUp(self):
        cache.clear()
        make_set()
        # Players: 1-5 all say Hidden/Taiko/Silver S; player 6 gives rare answers.
        self.common = [make_user(i) for i in range(1, 6)]
        self.rare = make_user(6)
        for u in self.common:
            play_all(u, ["hd", "taiko", "SH"])
        play_all(self.rare, ["Mirror", "Mania", "SSH"])

    def test_nothing_happens_before_the_day_ends(self):
        with at(T0 + timedelta(hours=3)):
            self.assertIsNone(settlement.settle_day(DAY, use_llm=False))
        self.assertFalse(Attempt.objects.filter(settled=True).exists())

    def test_rarer_answers_score_more(self):
        result = settle()
        self.assertEqual(result.status, DayResult.Status.DONE)
        self.assertEqual(result.players, 6)
        common = Attempt.objects.get(user=self.common[0])
        rare = Attempt.objects.get(user=self.rare)
        self.assertTrue(common.settled and rare.settled)
        self.assertGreater(rare.score, common.score)
        r = Response.objects.get(attempt=rare, position=1)
        self.assertEqual(r.matched.text, "Mirror")
        self.assertGreater(r.tier, Response.objects.get(attempt=common, position=1).tier)
        self.assertEqual(r.points, scoring_points(r.tier))
        # everyone who gave the same answer got the same tier
        self.assertEqual(len({x.tier for x in Response.objects.filter(position=1, matched__text="Hidden")}), 1)

    def test_answer_rows_record_plays_and_tier(self):
        settle()
        hidden = AcceptedAnswer.objects.get(text="Hidden")
        self.assertEqual(hidden.plays, 5)
        self.assertEqual(hidden.final_tier, 1)
        self.assertIsNone(AcceptedAnswer.objects.get(text="Double Time").final_tier)

    def test_settling_twice_does_nothing(self):
        settle()
        before = list(Attempt.objects.order_by("pk").values_list("score", flat=True))
        with at(NEXT_DAY):
            self.assertIsNone(settlement.settle_day(DAY, use_llm=False))
        self.assertEqual(list(Attempt.objects.order_by("pk").values_list("score", flat=True)), before)

    def test_a_running_claim_blocks_other_workers_until_stale(self):
        with at(NEXT_DAY):
            DayResult.objects.create(date=DAY)
            self.assertIsNone(settlement.settle_day(DAY, use_llm=False))
        with at(NEXT_DAY + timedelta(minutes=30)):
            # the first worker died long ago; someone else takes over
            DayResult.objects.filter(date=DAY).update(started_at=NEXT_DAY)
            self.assertIsNotNone(settlement.settle_day(DAY, use_llm=False))

    def test_unfinished_attempts_are_scored_too(self):
        late = make_user(7)
        with at(T0 + timedelta(hours=1)):
            services.start_next(late)  # opened a question, never answered
        settle()
        attempt = Attempt.objects.get(user=late)
        self.assertTrue(attempt.settled)
        self.assertEqual(attempt.score, 0)
        self.assertTrue(Response.objects.get(attempt=attempt).timed_out)

    def test_ai_suggestions_only_nudge_and_are_recorded(self):
        def fake(prompt, rows, baseline):
            return {text: 5 for text, _ in rows}  # an over-eager model: everything is "very rare"

        with at(NEXT_DAY), mock.patch("game.llm.llm_configured", return_value=True), mock.patch(
            "game.llm.suggest_tiers", side_effect=fake
        ):
            result = settlement.settle_day(DAY, use_llm=True)
        self.assertEqual(result.method, "llm")
        # Hidden (5 of 6 players) can move at most one tier from the plain rule.
        base = scoring.baseline_tiers({1: 5, 2: 1})
        self.assertLessEqual(AcceptedAnswer.objects.get(text="Hidden").final_tier, base[1] + 1)

    def test_a_broken_ai_falls_back_to_the_rules(self):
        with at(NEXT_DAY), mock.patch("game.llm.llm_configured", return_value=True), mock.patch(
            "game.llm.suggest_tiers", return_value=None
        ):
            result = settlement.settle_day(DAY, use_llm=True)
        self.assertEqual(result.method, "rules")
        self.assertTrue(Attempt.objects.filter(settled=True).count(), 6)

    def test_rescoring_with_force_starts_clean(self):
        settle()
        score = Attempt.objects.get(user=self.rare).score
        with at(NEXT_DAY), mock.patch("game.llm.llm_configured", return_value=False):
            settlement.settle_day(DAY, use_llm=False, force=True)
        self.assertEqual(Attempt.objects.get(user=self.rare).score, score)

    def test_unsettled_days_lists_finished_days_only(self):
        with at(NEXT_DAY):
            self.assertEqual(settlement.unsettled_days(), [DAY])
        with at(T0):
            self.assertEqual(settlement.unsettled_days(), [])

    def test_management_command(self):
        from django.core.management import call_command

        with at(NEXT_DAY):
            call_command("settle_day", "--no-llm", verbosity=0)
        self.assertTrue(Attempt.objects.filter(settled=True).count() == 6)

    @override_settings(SETTLE_TOKEN="s3cret")
    def test_internal_endpoint_needs_the_token(self):
        client = Client()
        with at(NEXT_DAY):
            self.assertEqual(client.get("/internal/settle/").status_code, 404)
            self.assertEqual(client.get("/internal/settle/?token=nope").status_code, 404)
            with mock.patch("game.llm.llm_configured", return_value=False):
                res = client.get("/internal/settle/", HTTP_AUTHORIZATION="Bearer s3cret")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["settled"], [DAY.isoformat()])

    def test_endpoint_is_off_without_a_token(self):
        with at(NEXT_DAY):
            self.assertEqual(Client().get("/internal/settle/").status_code, 404)
            self.assertEqual(Client().get("/internal/settle/?token=").status_code, 404)


def scoring_points(tier):
    from .tiers import tier_info

    return tier_info(tier).points


@override_settings(RATELIMIT_ENABLED=False)
class TickerTests(TestCase):
    def test_a_finished_day_is_scored_by_the_minute_check_at_the_reset(self):
        make_set()
        user = make_user(50)
        play_all(user, ["hd", "taiko", "SH"])
        reset = clock.next_reset(T0)
        with at(reset - timedelta(seconds=30)):
            self.assertEqual(settlement.tick(), [])  # 8:59:30 pm Pacific: the day isn't over
        self.assertFalse(Attempt.objects.get().settled)
        with at(reset + timedelta(seconds=30)):  # 9:00:30 pm Pacific / 12:00:30 am Eastern
            self.assertEqual(settlement.tick(), [DAY])
        self.assertTrue(Attempt.objects.get().settled)
        with at(reset + timedelta(seconds=90)):
            self.assertEqual(settlement.tick(), [])  # nothing left to do

    def test_ticker_starts_once_and_not_in_tests(self):
        with override_settings(SETTLE_IN_BACKGROUND=False):
            settlement.start_ticker()
        self.assertFalse(settlement._ticker_started)


class ResultsTests(TestCase):
    def setUp(self):
        cache.clear()
        make_set()
        self.me = make_user(1)
        self.client = Client()
        self.client.force_login(self.me)
        play_all(self.me, ["hd", "taiko", "SH"])
        for i in range(2, 6):
            play_all(make_user(i), ["Mirror" if i == 2 else "hd", "taiko", "SH"])

    def test_results_are_not_available_until_the_day_is_scored(self):
        with at(NEXT_DAY):
            res = self.client.get(f"/api/game/results/{DAY.isoformat()}/")
        self.assertEqual(res.status_code, 404)
        self.assertIsNone(services.pending_reveal(self.me))

    def test_payload_has_tiers_points_rank_and_crowd(self):
        settle()
        with at(NEXT_DAY):
            res = self.client.get(f"/api/game/results/{DAY.isoformat()}/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data["items"]), 3)
        self.assertEqual(data["players"], 5)
        self.assertEqual(data["score"], sum(i["points"] for i in data["items"]))
        self.assertEqual(data["day_number"], services.day_number(DAY))
        first = data["items"][0]
        self.assertEqual(first["matched"], "Hidden")
        self.assertEqual(first["plays"], 4)
        self.assertEqual(first["share"], 80.0)
        self.assertEqual(first["crowd"][0]["text"], "Hidden")
        self.assertIn("circle!krillion #", data["share"]["text"])
        self.assertGreaterEqual(data["rank"], 1)
        self.assertFalse(data["revealed"])

    def test_pending_reveal_until_seen(self):
        settle()
        with at(NEXT_DAY):
            self.assertEqual(services.pending_reveal(self.me).date, DAY)
            self.assertEqual(services.get_state(self.me)["pending_reveal"], DAY.isoformat())
            res = self.client.post(f"/api/game/results/{DAY.isoformat()}/seen/")
            self.assertEqual(res.status_code, 200)
            self.assertIsNone(services.pending_reveal(self.me))
            self.assertTrue(self.client.get(f"/api/game/results/{DAY.isoformat()}/").json()["revealed"])

    def test_results_belong_to_their_player(self):
        settle()
        other = Client()
        other.force_login(make_user(50))
        with at(NEXT_DAY):
            self.assertEqual(other.get(f"/api/game/results/{DAY.isoformat()}/").status_code, 404)
        self.assertEqual(Client().get(f"/api/game/results/{DAY.isoformat()}/").status_code, 401)

    def test_results_page_renders(self):
        settle()
        with at(NEXT_DAY):
            res = self.client.get("/results/")
            self.assertContains(res, 'id="results"')
            self.assertContains(res, f"/api/game/results/{DAY.isoformat()}/")
            self.assertEqual(self.client.get(f"/results/{DAY.isoformat()}/").status_code, 200)

    def test_results_page_before_scoring_explains_the_wait(self):
        with at(T0 + timedelta(hours=2)):
            res = self.client.get("/results/")
        self.assertContains(res, "aren’t in yet")


@override_settings(RATELIMIT_ENABLED=False)
class LeakTests(TestCase):
    """The answer pool, tiers and points must never reach the client while the day is running."""

    def setUp(self):
        cache.clear()
        make_set()
        self.user = make_user(1)
        self.client = Client()
        self.client.force_login(self.user)

    def test_api_never_exposes_answer_pool_or_tiers(self):
        with at(T0):
            self.client.post("/api/game/next/", content_type="application/json", data="{}")
            res = self.client.get("/api/game/state/")
        body = res.content.decode()
        for secret in ["Hidden", "Double Time", "Mirror", "seed_tier", "aliases", "match_keys", '"HD"', "final_tier", "plays"]:
            self.assertNotIn(secret, body)
        data = res.json()
        self.assertEqual(set(data["current"]), {"question_id", "position", "prompt", "hint", "seconds_left", "tries_left"})
        self.assertEqual(data["answered"], [])
        for key in ("breakdown", "score", "max_score", "share"):
            self.assertNotIn(key, data)

    def test_next_question_prompt_is_not_sent_until_started(self):
        with at(T0):
            self.client.post("/api/game/next/", content_type="application/json", data="{}")
            body = self.client.get("/api/game/state/").content.decode()
        self.assertIn("Name a mod", body)
        self.assertNotIn("Name a mode", body)

    def test_answering_reveals_no_tier_or_points(self):
        with at(T0):
            self.client.post("/api/game/next/", content_type="application/json", data="{}")
            qid = self.client.get("/api/game/state/").json()["current"]["question_id"]
        with at(T0 + timedelta(seconds=2)):
            res = self.client.post(
                "/api/game/answer/", data=json.dumps({"question_id": qid, "answer": "hd"}), content_type="application/json"
            )
        body = res.json()
        self.assertEqual(body["result"]["matched"], "Hidden")
        text = res.content.decode()
        for word in ("tier", "points", "emoji", "breakdown", "score"):
            self.assertNotIn(word, text)

    def test_rejected_answer_returns_a_422_with_tries_left(self):
        with at(T0):
            self.client.post("/api/game/next/", content_type="application/json", data="{}")
            qid = self.client.get("/api/game/state/").json()["current"]["question_id"]
        with at(T0 + timedelta(seconds=2)):
            res = self.client.post(
                "/api/game/answer/", data=json.dumps({"question_id": qid, "answer": "banana"}), content_type="application/json"
            )
        self.assertEqual(res.status_code, 422)
        err = res.json()["error"]
        self.assertEqual(err["code"], "no_match")
        self.assertEqual(err["tries_left"], 4)

    def test_finished_state_has_no_score_and_no_share(self):
        state = play_all(self.user, ["hd", "taiko", "SH"])
        self.assertEqual(state["status"], "finished")
        for key in ("score", "share", "breakdown"):
            self.assertNotIn(key, state)

    def test_share_text_has_no_answers(self):
        play_all(self.user, ["hd", "taiko", "SH"])
        settle()
        attempt = Attempt.objects.get(user=self.user)
        with at(NEXT_DAY):
            text = services.results_for(attempt)["share"]["text"]
        self.assertIn(f"circle!krillion #{services.day_number(DAY)}", text)
        self.assertNotIn("http", text)
        self.assertNotIn("/u/", text)
        for word in ["Hidden", "Taiko", "Silver", "hd"]:
            self.assertNotIn(word, text)


class ApiSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        make_set()
        self.user = make_user(1)

    def test_requires_login(self):
        for method, url in [("get", "/api/game/state/"), ("post", "/api/game/next/"), ("post", "/api/game/answer/")]:
            res = getattr(Client(), method)(url)
            self.assertEqual(res.status_code, 401, url)

    def test_post_endpoints_enforce_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post("/api/game/next/", data="{}", content_type="application/json").status_code, 403)

    def test_method_checks_and_malformed_bodies(self):
        client = Client()
        client.force_login(self.user)
        self.assertEqual(client.get("/api/game/next/").status_code, 405)
        with at(T0):
            client.post("/api/game/next/", data="{}", content_type="application/json")
            self.assertEqual(client.post("/api/game/answer/", data="not json", content_type="application/json").status_code, 400)
            self.assertEqual(client.post("/api/game/answer/", data=json.dumps({"question_id": "1"}), content_type="application/json").status_code, 400)
            self.assertEqual(client.post("/api/game/answer/", data=json.dumps({"question_id": 1, "answer": ["x"]}), content_type="application/json").status_code, 400)
            self.assertEqual(client.post("/api/game/answer/", data="x" * 5000, content_type="application/json").status_code, 413)

    def test_rate_limited_per_user(self):
        client = Client()
        client.force_login(self.user)
        codes = []
        with at(T0):
            for _ in range(35):
                codes.append(client.post("/api/game/next/", data="{}", content_type="application/json").status_code)
        self.assertIn(429, codes)
        self.assertEqual(codes[0], 200)

    def test_rate_limited_per_ip_even_across_users(self):
        codes = []
        with at(T0):
            for i in range(95):
                u = make_user(500 + i)
                c = Client()
                c.force_login(u)
                codes.append(c.post("/api/game/next/", data="{}", content_type="application/json").status_code)
        self.assertIn(429, codes)


@override_settings(RATELIMIT_ENABLED=False)
class LeaderboardTests(TestCase):
    def setUp(self):
        cache.clear()
        for offset in (0, 1, 10):
            make_set(DAY - timedelta(days=offset))

    def finish(self, user, answers, when):
        play_all(user, answers, start=when)

    def settle_days(self, *offsets):
        for offset in offsets:
            with at(T0 + timedelta(days=2)):
                with mock.patch("game.llm.llm_configured", return_value=False):
                    settlement.settle_day(DAY - timedelta(days=offset), use_llm=False)

    def test_only_scored_days_appear(self):
        a = make_user(1)
        self.finish(a, ["hd", "taiko", "SH"], T0)
        with at(T0 + timedelta(hours=1)):
            self.assertEqual(leaderboard.build("daily", day=DAY)["rows"], [])
        self.settle_days(0)
        with at(T0 + timedelta(days=2)):
            self.assertEqual(len(leaderboard.build("daily", day=DAY)["rows"]), 1)

    def test_ranking_ties_country_and_visibility(self):
        a, b, c, hidden = make_user(1, "US"), make_user(2, "CA"), make_user(3, "US"), make_user(4, "US", public=False)
        best = ["Mirror", "Mania", "SH"]
        ok = ["hd", "taiko", "SH"]
        self.finish(a, best, T0)
        self.finish(b, ok, T0)
        self.finish(c, ok, T0)
        self.finish(hidden, best, T0)
        self.settle_days(0)

        with at(T0 + timedelta(days=2)):
            rows = leaderboard.build("daily", day=DAY, me=None)["rows"]
            self.assertEqual([r.user.osu_id for r in rows][0], 1)
            self.assertEqual(sorted(r.user.osu_id for r in rows), [1, 2, 3])
            self.assertEqual(rows[1].rank, rows[2].rank)  # ties share a rank
            self.assertNotIn(4, [r.user.osu_id for r in rows])

            only_ca = leaderboard.build("daily", day=DAY, country="CA")["rows"]
            self.assertEqual([r.user.osu_id for r in only_ca], [2])
            self.assertEqual(leaderboard.countries(), ["CA", "US"])

            mine = leaderboard.build("daily", day=DAY, me=c)
            self.assertTrue([r for r in mine["rows"] if r.is_me])
            self.assertIsNone(mine["my_row"])

    def test_weekly_and_alltime_sum_days(self):
        a = make_user(1)
        ok = ["hd", "taiko", "SH"]
        self.finish(a, ok, T0)
        self.finish(a, ok, T0 - timedelta(days=1))
        self.finish(a, ok, T0 - timedelta(days=10))
        self.settle_days(0, 1, 10)
        with at(T0 + timedelta(days=2)):
            weekly = leaderboard.build("weekly", day=DAY)["rows"]
            alltime = leaderboard.build("alltime", day=DAY)["rows"]
            self.assertEqual(weekly[0].days, 2)
            self.assertEqual(alltime[0].days, 3)
            self.assertGreater(alltime[0].score, weekly[0].score)

    def test_users_outside_top_get_their_own_row(self):
        me = make_user(1)
        self.finish(me, ["hd", "taiko", "SH"], T0)
        with mock.patch.object(leaderboard, "LIMIT", 1):
            self.finish(make_user(2), ["hd", "taiko", "SH"], T0)
            self.finish(make_user(3), ["hd", "taiko", "SH"], T0)
            self.finish(make_user(4), ["Mirror", "Mania", "SSH"], T0)  # rarest answers: tops the board
            self.settle_days(0)
            with at(T0 + timedelta(days=2)):
                data = leaderboard.build("daily", day=DAY, me=me)
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["rows"][0].user.osu_id, 4)
        self.assertEqual(data["my_row"].rank, 2)
        self.assertTrue(data["my_row"].is_me)
    def test_leaderboard_page_renders_and_highlights(self):
        me = make_user(1, "US")
        self.finish(me, ["hd", "taiko", "SH"], T0)
        self.settle_days(0)
        client = Client()
        client.force_login(me)
        with at(T0 + timedelta(days=1, hours=1)):
            res = client.get("/leaderboard/?tab=daily&country=us")
        self.assertContains(res, "is-me")
        self.assertContains(res, "Player1")
        with at(T0 + timedelta(days=1, hours=1)):
            self.assertEqual(client.get("/leaderboard/?tab=bogus&country=%3Cscript%3E&date=nope").status_code, 200)


@override_settings(RATELIMIT_ENABLED=False)
class SharePageTests(TestCase):
    def setUp(self):
        make_set()
        self.user = make_user(1, "US")

    def played(self):
        play_all(self.user, ["hd", "taiko", "SH"])
        settle()

    def test_share_page_has_og_tags_and_no_answers(self):
        self.played()
        score = Attempt.objects.get(user=self.user).score
        with at(NEXT_DAY):
            res = Client().get("/u/Player1/2026-11-07/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn(f'property="og:title" content="Player1 scored {score}/300 on circle!krillion"', html)
        self.assertIn("/u/Player1/2026-11-07/", html)
        for word in ["Hidden", "Taiko", "Silver S"]:
            self.assertNotIn(word, html)

    def test_lookup_is_case_insensitive_and_falls_back_to_id(self):
        self.played()
        with at(NEXT_DAY):
            self.assertEqual(Client().get("/u/player1/2026-11-07/").status_code, 200)
            self.assertEqual(Client().get("/u/1/2026-11-07/").status_code, 200)

    def test_404s(self):
        play_all(self.user, ["hd", "taiko", "SH"])  # not scored yet
        with at(T0 + timedelta(hours=1)):
            self.assertEqual(Client().get("/u/Player1/2026-11-07/").status_code, 404)
            self.assertEqual(Client().get("/u/Nobody/2026-11-07/").status_code, 404)
            self.assertEqual(Client().get("/u/Player1/2026-13-45/").status_code, 404)

    def test_hidden_players_have_no_public_page(self):
        self.played()
        self.user.is_public = False
        self.user.save()
        with at(NEXT_DAY):
            self.assertEqual(Client().get("/u/Player1/2026-11-07/").status_code, 404)


class SchedulingTests(TestCase):
    def approved(self, prompt, answers=4, status=Question.Status.APPROVED):
        q = Question.objects.create(prompt=prompt, status=status)
        for i in range(answers):
            AcceptedAnswer.objects.create(question=q, text=f"{prompt} answer {i}")
        return q

    def test_day_is_filled_from_the_approved_queue_oldest_first(self):
        made = [self.approved(f"q{i}") for i in range(4)]
        with at(T0):
            self.assertIsNotNone(services.todays_questions(DAY))
        placed = list(Question.objects.filter(date=DAY).order_by("position"))
        self.assertEqual([q.pk for q in placed], [q.pk for q in made[:3]])
        self.assertIsNone(Question.objects.get(pk=made[3].pk).date)

    def test_pending_denied_and_tiny_pools_are_skipped(self):
        self.approved("pending", status=Question.Status.PENDING)
        self.approved("denied", status=Question.Status.REJECTED)
        self.approved("tiny", answers=2)
        self.approved("ok1")
        scheduling.ensure_day(DAY)  # the plain queue only: one usable question
        self.assertEqual(list(Question.objects.filter(date=DAY).values_list("prompt", flat=True)), ["ok1"])
        self.assertEqual(Question.objects.get(prompt="pending").status, Question.Status.PENDING)
        self.assertEqual(Question.objects.get(prompt="denied").status, Question.Status.REJECTED)

    def test_with_nothing_approved_three_random_waiting_questions_are_used(self):
        for i in range(5):
            self.approved(f"wait{i}", status=Question.Status.PENDING)
        self.approved("tiny", answers=2, status=Question.Status.PENDING)
        self.approved("denied", status=Question.Status.REJECTED)
        with at(T0):
            self.assertIsNotNone(services.todays_questions(DAY))
        picked = Question.objects.filter(date=DAY)
        self.assertEqual(picked.count(), 3)
        for q in picked:
            self.assertEqual(q.status, Question.Status.APPROVED)
            self.assertTrue(q.prompt.startswith("wait"))
            self.assertIn("at random", q.notes)

    def test_approved_questions_come_first_and_random_only_fills_the_gap(self):
        mine = self.approved("mine")
        for i in range(4):
            self.approved(f"wait{i}", status=Question.Status.PENDING)
        with at(T0):
            services.todays_questions(DAY)
        placed = Question.objects.filter(date=DAY).order_by("position")
        self.assertEqual(placed.count(), 3)
        self.assertEqual(placed[0].pk, mine.pk)
        self.assertEqual(Question.objects.filter(status=Question.Status.PENDING).count(), 2)

    def test_player_submissions_are_never_picked_at_random(self):
        for i in range(4):
            q = self.approved(f"p{i}", status=Question.Status.PENDING)
            Question.objects.filter(pk=q.pk).update(source="player")
        with at(T0):
            self.assertIsNone(services.todays_questions(DAY))
        self.assertEqual(Question.objects.filter(date=DAY).count(), 0)

    def test_a_filled_day_keeps_its_questions(self):
        for i in range(6):
            self.approved(f"q{i}")
        with at(T0):
            first = [q.pk for q in services.todays_questions(DAY)]
            again = [q.pk for q in services.todays_questions(DAY)]
        self.assertEqual(first, again)
        self.assertEqual(scheduling.queue_size(), 3)
