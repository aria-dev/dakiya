from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.utils import timezone

from workspaces.models import WorkspacePresence
from workspaces.test_api import ApiTestBase, as_user

from . import rollup
from .models import HourlyUsage, RollupState, UsageEvent
from .views import IsAnalyticsAdmin


def admin(username="owner"):
    return as_user(username, groups="dakiya-admins")


class UsageTestBase(ApiTestBase):
    def send(self, user, collection=None, workspace=None, method="GET", status=200):
        body = {"method": method, "status": status}
        if collection is not None:
            body["collection"] = collection.id
        if workspace is not None:
            body["workspace"] = workspace.id
        return self.post("/api/usage/send/", user, body)

    def event(self, user, minutes_ago=0, **kw):
        defaults = dict(kind="send", workspace=self.workspace, collection=self.collection, method="GET", status_class=2)
        defaults.update(kw)
        return UsageEvent.objects.create(user=user, created_at=timezone.now() - timedelta(minutes=minutes_ago), **defaults)


class RecordSendTests(UsageTestBase):
    def test_member_send_is_recorded_with_ids_only(self):
        res = self.send(self.editor, collection=self.collection, method="POST", status=201)
        self.assertEqual(res.status_code, 204)
        e = UsageEvent.objects.get()
        self.assertEqual((e.user, e.workspace, e.collection, e.method, e.status_class, e.kind), (self.editor, self.workspace, self.collection, "POST", 2, "send"))

    def test_status_zero_means_no_response(self):
        self.send(self.editor, workspace=self.workspace, status=0)
        self.assertEqual(UsageEvent.objects.get().status_class, 0)

    def test_collection_guest_counts_for_the_collection_only(self):
        self.assertEqual(self.send(self.guest, collection=self.collection).status_code, 204)
        self.assertEqual(self.send(self.guest, collection=self.other_collection).status_code, 404)
        self.assertEqual(self.send(self.guest, workspace=self.workspace).status_code, 404)
        self.assertEqual(UsageEvent.objects.count(), 1)

    def test_outsider_and_bad_input_are_refused(self):
        self.assertEqual(self.send(self.outsider, workspace=self.workspace).status_code, 404)
        self.assertEqual(self.send(self.editor).status_code, 400)
        self.assertEqual(self.post("/api/usage/send/", self.editor, {"workspace": self.workspace.id, "method": "TRACE", "status": 200}).status_code, 400)
        self.assertEqual(self.post("/api/usage/send/", self.editor, {"workspace": self.workspace.id, "method": "GET", "status": 999}).status_code, 400)
        self.assertEqual(self.client.post("/api/usage/send/", {}, format="json").status_code in (401, 403), True)
        self.assertEqual(UsageEvent.objects.count(), 0)

    def test_extra_fields_such_as_url_are_ignored_not_stored(self):
        self.post("/api/usage/send/", self.editor, {"workspace": self.workspace.id, "method": "GET", "status": 200, "url": "https://secret.test/x?token=1"})
        self.assertFalse(any("secret" in str(v) for v in UsageEvent.objects.values().get().values()))

    def test_zero_ids_are_permission_checked_not_treated_as_missing(self):
        res_col = self.post(
            "/api/usage/send/",
            self.editor,
            {"collection": 0, "workspace": self.workspace.id, "method": "GET", "status": 200},
        )
        res_ws = self.post(
            "/api/usage/send/",
            self.editor,
            {"workspace": 0, "method": "GET", "status": 200},
        )
        self.assertEqual(res_col.status_code, 404)
        self.assertEqual(res_ws.status_code, 404)
        self.assertEqual(UsageEvent.objects.count(), 0)


class PresenceEventTests(UsageTestBase):
    def setUp(self):
        super().setUp()
        self.url = f"/api/workspaces/{self.workspace.id}/presence/"

    def active(self):
        return UsageEvent.objects.filter(kind="active", user=self.editor).count()

    def test_arrival_is_one_event_not_one_per_heartbeat(self):
        for _ in range(4):
            self.post(self.url, self.editor, {})
        self.assertEqual(self.active(), 1)

    def test_coming_back_after_a_gap_and_a_new_hour_each_add_one(self):
        self.post(self.url, self.editor, {})
        WorkspacePresence.objects.filter(user=self.editor).update(seen_at=timezone.now() - timedelta(minutes=10))
        self.post(self.url, self.editor, {})
        self.assertEqual(self.active(), 2)
        WorkspacePresence.objects.filter(user=self.editor).update(seen_at=timezone.now() - timedelta(minutes=70, seconds=-5))
        self.post(self.url, self.editor, {})
        self.assertEqual(self.active(), 3)


class RollupTests(UsageTestBase):
    def test_events_become_hourly_rows_and_totals(self):
        self.event(self.editor, 5)
        self.event(self.editor, 4, status_class=5)
        self.event(self.editor, 3, method="POST", status_class=0)
        self.event(self.viewer, 2, kind="active", collection=None, method="", status_class=0)
        result = rollup.run()
        self.assertGreaterEqual(result["rows"], 3)
        gets = HourlyUsage.objects.get(user=self.editor, method="GET")
        self.assertEqual((gets.requests, gets.errors), (2, 1))
        post = HourlyUsage.objects.get(user=self.editor, method="POST")
        self.assertEqual((post.requests, post.errors), (1, 1))
        presence_row = HourlyUsage.objects.get(user=self.viewer)
        self.assertEqual((presence_row.requests, presence_row.collection), (0, None))
        state = RollupState.objects.get()
        self.assertEqual((state.total_workspaces, state.total_collections), (1, 2))
        self.assertGreaterEqual(state.total_users, 5)

    def test_running_twice_gives_the_same_rows(self):
        self.event(self.editor, 5)
        rollup.run()
        first = sorted(HourlyUsage.objects.values_list("hour", "user_id", "requests"))
        rollup.run()
        rollup.run()
        self.assertEqual(sorted(HourlyUsage.objects.values_list("hour", "user_id", "requests")), first)

    def test_a_late_event_in_an_earlier_hour_is_picked_up_until_the_hour_is_final(self):
        rollup.run()
        self.event(self.editor, 1)
        rollup.run()
        self.assertEqual(HourlyUsage.objects.get().requests, 1)

    def test_overlap_window_picks_up_late_boundary_event_and_stays_idempotent(self):
        t0 = datetime(2026, 1, 1, 10, 0, tzinfo=dt_timezone.utc)
        UsageEvent.objects.create(
            kind="send", user=self.editor, workspace=self.workspace, collection=self.collection, method="GET", status_class=2, created_at=t0 + timedelta(minutes=15)
        )
        rollup.run(now=t0 + timedelta(hours=1, minutes=2))
        self.assertEqual(RollupState.objects.get(pk=1).done_until, t0 + timedelta(hours=1))
        self.assertEqual(HourlyUsage.objects.get(hour=t0).requests, 1)

        # Event committed late inside the previous boundary hour (before done_until).
        UsageEvent.objects.create(
            kind="send", user=self.editor, workspace=self.workspace, collection=self.collection, method="GET", status_class=2, created_at=t0 + timedelta(minutes=45)
        )
        rollup.run(now=t0 + timedelta(hours=1, minutes=10))
        rollup.run(now=t0 + timedelta(hours=1, minutes=20))
        rows = HourlyUsage.objects.filter(hour=t0)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().requests, 2)

        # Backdated run does not move done_until backwards.
        rollup.run(now=t0 + timedelta(minutes=30))
        self.assertEqual(RollupState.objects.get(pk=1).done_until, t0 + timedelta(hours=1))

    def test_catches_up_after_a_long_gap(self):
        t0 = datetime(2026, 1, 1, 10, 20, tzinfo=dt_timezone.utc)
        UsageEvent.objects.create(kind="send", user=self.editor, workspace=self.workspace, method="GET", status_class=2, created_at=t0)
        UsageEvent.objects.create(kind="send", user=self.editor, workspace=self.workspace, method="GET", status_class=2, created_at=t0 + timedelta(hours=30))
        rollup.run(now=t0 + timedelta(hours=40))
        hours = sorted(HourlyUsage.objects.values_list("hour", flat=True))
        self.assertEqual(hours, [t0.replace(minute=0), (t0 + timedelta(hours=30)).replace(minute=0)])

    def test_hours_are_whole_utc_hours(self):
        self.event(self.editor, 0)
        rollup.run()
        self.assertEqual((HourlyUsage.objects.get().hour.minute, HourlyUsage.objects.get().hour.second), (0, 0))

    def test_old_raw_events_are_pruned_but_summaries_stay(self):
        old = datetime(2026, 1, 1, 10, tzinfo=dt_timezone.utc)
        UsageEvent.objects.create(kind="send", user=self.editor, workspace=self.workspace, method="GET", status_class=2, created_at=old)
        result = rollup.run(now=old + timedelta(days=rollup.RAW_KEEP_DAYS + 1))
        self.assertEqual(result["pruned"], 1)
        self.assertEqual(UsageEvent.objects.count(), 0)
        self.assertEqual(HourlyUsage.objects.count(), 1)

    def test_deleting_a_user_keeps_the_counts(self):
        self.event(self.guest, 5)
        rollup.run()
        self.guest.delete()
        self.assertEqual(HourlyUsage.objects.get().user, None)


# Midday IST keeps the dashboard tests out of the 00:00-00:30 IST window, where the
# current UTC hour belongs to the previous local day and "today" would miss the events.
DASHBOARD_NOW = datetime(2027, 1, 15, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(dt_timezone.utc)


class DashboardTests(UsageTestBase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=DASHBOARD_NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def get_dashboard(self, who=None, query=""):
        return self.client.get(f"/api/analytics/{query}", headers=who or admin())

    def test_admins_only(self):
        self.assertEqual(self.get_dashboard(as_user("editor", groups="dakiya-editors")).status_code, 403)
        self.assertEqual(self.get_dashboard(as_user("beta_admin", groups="dakiya-admins,dakiya-beta-testers")).status_code, 403)
        self.assertIn(self.client.get("/api/analytics/").status_code, (401, 403))
        beta_admin = SimpleNamespace(directory_groups=["dakiya-admins", "dakiya-beta-testers"])
        self.assertFalse(IsAnalyticsAdmin().has_permission(SimpleNamespace(user=beta_admin), None))

    def test_not_ready_before_the_first_run(self):
        self.assertEqual(self.get_dashboard().json(), {"ready": False, "range_days": 30})

    def test_numbers_come_from_the_summary_tables_not_the_raw_events(self):
        self.event(self.editor, 10)
        rollup.run()
        UsageEvent.objects.all().delete()  # the dashboard must not need them
        data = self.get_dashboard().json()
        self.assertTrue(data["ready"])
        self.assertEqual(data["requests"], 1)
        self.assertEqual(data["active_users"], {"today": 1, "week": 1, "month": 1})
        self.assertEqual(data["methods"], {"GET": 1})
        self.assertEqual(len(data["daily"]), 30)
        self.assertEqual(sum(d["requests"] for d in data["daily"]), 1)
        self.assertEqual(data["totals"]["workspaces"], 1)

    def test_rankings_and_error_counts(self):
        for _ in range(3):
            self.event(self.editor, 20)
        self.event(self.viewer, 15, collection=self.other_collection, status_class=4)
        self.event(self.owner, 10, kind="active", collection=None, method="", status_class=0)
        rollup.run()
        data = self.get_dashboard().json()
        self.assertEqual((data["requests"], data["errors"]), (4, 1))
        self.assertEqual(data["active_users"]["today"], 3)  # sending and just having it open both count
        ws = data["workspaces"][0]
        self.assertEqual((ws["name"], ws["requests"], ws["active_users"]), ("Payments", 4, 3))
        self.assertEqual([c["name"] for c in data["collections"]], ["Gateway", "Ledger"])
        self.assertEqual(data["collections"][0]["collection__workspace__name"], "Payments")
        self.assertEqual([(u["username"], u["requests"]) for u in data["users"][:2]], [("editor", 3), ("viewer", 1)])

    def test_range_is_limited_and_old_hours_are_left_out(self):
        old = timezone.now() - timedelta(days=45)
        UsageEvent.objects.create(kind="send", user=self.editor, workspace=self.workspace, method="GET", status_class=2, created_at=old)
        self.event(self.editor, 5)
        rollup.run()
        self.assertEqual(self.get_dashboard(query="?days=30").json()["requests"], 1)
        self.assertEqual(self.get_dashboard(query="?days=90").json()["requests"], 2)
        self.assertEqual(len(self.get_dashboard(query="?days=9999").json()["daily"]), 90)
        self.assertEqual(len(self.get_dashboard(query="?days=abc").json()["daily"]), 30)

    def test_active_users_month_uses_full_30_day_window_when_days_is_short(self):
        now = timezone.now()
        UsageEvent.objects.create(kind="send", user=self.viewer, workspace=self.workspace, method="GET", status_class=2, created_at=now - timedelta(days=20))
        UsageEvent.objects.create(kind="send", user=self.editor, workspace=self.workspace, method="GET", status_class=2, created_at=now - timedelta(days=3))
        UsageEvent.objects.create(kind="send", user=self.owner, workspace=self.workspace, method="GET", status_class=2, created_at=now - timedelta(minutes=5))
        rollup.run(now=now)
        week = self.get_dashboard(query="?days=7").json()
        self.assertEqual(len(week["daily"]), 7)
        self.assertEqual(week["requests"], 2)
        self.assertEqual(week["active_users"], {"today": 1, "week": 2, "month": 3})
        today = self.get_dashboard(query="?days=1").json()
        self.assertEqual(len(today["daily"]), 1)
        self.assertEqual(today["requests"], 1)
        self.assertEqual(today["active_users"], {"today": 1, "week": 2, "month": 3})
