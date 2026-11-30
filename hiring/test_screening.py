from datetime import timedelta
from importlib import import_module
from io import BytesIO

import pytest
from django.apps import apps
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from core.access import MODULES
from core.dates import skip_sunday
from core.models import AccessGrant, Company
from notifications.models import Notification
from people.models import Person

from .models import LEGACY_REQUISITION, CallLog, FollowUp, Requisition
from .services import FollowUpError, log_call, reschedule, source_number

pytestmark = pytest.mark.django_db


@pytest.fixture
def senken():
    return Company.objects.get(slug="senken")


def member(django_user_model, senken, name):
    user = django_user_model.objects.create_user(username=name, password="pw")
    senken.memberships.create(user=user)
    for tab in MODULES["recruitment"].sections:
        AccessGrant.objects.create(
            user=user, company=senken, module="recruitment", section=tab
        )
    return user


@pytest.fixture
def caller(client, django_user_model, senken):
    user = member(django_user_model, senken, "S9")
    client.force_login(user)
    return user


@pytest.fixture
def todo(senken, caller):
    req = Requisition.objects.create(
        company=senken, opened_by=caller, department="bo", profile="Fitter", headcount=3
    )
    source_number(req, "Asha", "9876543210", caller)
    # Sourced numbers are called tomorrow; these tests start from a call due now.
    FollowUp.objects.update(due=timezone.now(), owner=caller)
    return FollowUp.objects.get()


CALL = {
    "outcome": "reg_touch",
    "call_type": "inbound",
    "intention": "call",
    "notes": "ok",
}


def tomorrow():
    return timezone.now() + timedelta(days=1)


def test_new_number_opens_a_call_for_the_sourcer_but_a_duplicate_does_not(todo, caller):
    assert (todo.owner, todo.purpose, todo.status) == (caller, "call", "pending")
    source_number(todo.requisition, "Asha", "9876543210", caller)
    assert FollowUp.objects.count() == 1


def test_logging_closes_the_call_and_opens_the_next_with_its_intention(todo, caller):
    log_call(
        todo, "reg_not_attended", caller, next_due=tomorrow(), intention="interview"
    )
    todo.refresh_from_db()
    assert todo.status == "completed"
    assert FollowUp.objects.get(status="pending").purpose == "interview"
    assert CallLog.objects.get().outcome == "reg_not_attended"


def test_closed_follow_up_cannot_be_logged_twice(todo, caller):
    log_call(todo, "reg_touch", caller)
    with pytest.raises(FollowUpError):
        log_call(todo, "reg_touch", caller)
    assert CallLog.objects.count() == 1


def test_log_through_the_page(client, todo):
    r = client.post(
        reverse("hiring:followup_call", args=[todo.pk]),
        {
            **CALL,
            "next_due": "2030-01-02",
            "intention": "other",
            "intention_other": "Bring ID",
        },
    )
    assert r.status_code == 302
    nxt = FollowUp.objects.get(status="pending", due__year=2030)
    assert nxt.intention == "Bring ID"
    assert CallLog.objects.get().call_type == "inbound"


def test_reschedule_keeps_the_original_date(client, todo):
    first = todo.due
    client.post(
        reverse("hiring:followup_reschedule", args=[todo.pk]),
        {"due": "2030-01-02", "reason": "holiday"},
    )
    todo.refresh_from_db()
    assert (todo.original_due, todo.reschedule_count) == (first, 1)


def test_cancel(client, todo):
    client.post(reverse("hiring:followup_cancel", args=[todo.pk]))
    todo.refresh_from_db()
    assert todo.status == "cancelled"


def test_caller_sees_only_their_own_and_cannot_reassign(
    client, todo, django_user_model, senken
):
    other = member(django_user_model, senken, "S8")
    client.force_login(other)
    assert b"Asha" not in client.get(reverse("hiring:screening")).content
    assert client.get(reverse("hiring:followup", args=[todo.pk])).status_code == 404


def test_supervisor_reassigns_and_owner_is_told(
    client, todo, django_user_model, senken
):
    boss = member(django_user_model, senken, "S1")
    todo.owner.supervisor = boss
    todo.owner.save()
    client.force_login(boss)
    r = client.post(
        reverse("hiring:followup_reassign", args=[todo.pk]), {"owner": boss.pk}
    )
    assert r.status_code == 302
    todo.refresh_from_db()
    assert todo.owner == boss and todo.reassigned_from.username == "S9"
    assert Notification.objects.filter(user=boss).exists()


def test_export(client, todo, caller):
    log_call(todo, "reg_not_attended", caller, next_due=tomorrow())
    book = load_workbook(
        BytesIO(client.get(reverse("hiring:screening_export")).content)
    )
    assert len(list(book["Follow-ups"].values)) == 2
    assert list(book["Call log"].values)[1][3] == "Reg Call Not Attended"


def test_sheet_shows_summary_and_filters_by_column(client, todo):
    url = reverse("hiring:screening")
    page = client.get(url)
    assert page.context["summary"]["today"] == 1
    assert [f.stage for f in page.context["rows"]] == ["screening"]
    assert [f.tag_label for f in page.context["rows"]] == ["Not called yet"]
    assert [f.last_status for f in page.context["rows"]] == [None]
    assert len(client.get(url, {"q": "zzz"}).context["rows"]) == 0
    assert (
        len(
            client.get(url, {"q": "ash", "purpose": "call", "tag": "none"}).context[
                "rows"
            ]
        )
        == 1
    )
    assert len(client.get(url, {"tag": "interested"}).context["rows"]) == 0
    assert len(client.get(url, {"stage": "offered"}).context["rows"]) == 0
    assert len(client.get(url, {"due_from": "2999-01-01"}).context["rows"]) == 0


def post_call(client, todo, **extra):
    data = {**CALL, "next_due": "2030-01-02", **extra}
    return client.post(reverse("hiring:followup_call", args=[todo.pk]), data)


def test_next_date_cannot_be_before_today(client, todo):
    r = post_call(client, todo, next_due="2020-01-01")
    assert r.status_code == 200 and not CallLog.objects.exists()


def test_a_reschedule_needs_the_candidates_reason(client, todo):
    assert post_call(client, todo, rescheduled="on").status_code == 200
    assert not CallLog.objects.exists()
    post_call(client, todo, rescheduled="on", reschedule_reason="Has a wedding")
    call = CallLog.objects.get()
    assert (call.rescheduled, call.reschedule_reason) == (True, "Has a wedding")


def test_other_intention_needs_its_text(client, todo):
    assert post_call(client, todo, intention="other").status_code == 200
    assert not CallLog.objects.exists()


def test_discuss_and_department_change_notify_the_supervisor(
    client, todo, caller, django_user_model
):
    boss = django_user_model.objects.create_user(username="BOSS", password="pw")
    post_call(client, todo, discuss="on")  # no supervisor yet: refused with a message
    assert not CallLog.objects.exists()
    caller.supervisor = boss
    caller.save()
    post_call(client, todo, department_changed="on")
    assert CallLog.objects.get().department_changed
    assert Notification.objects.get(user=boss).text.endswith("Asha")


def test_calling_tab_lists_only_my_calls_and_screening_has_no_log_button(
    client, todo, django_user_model, senken
):
    other = member(django_user_model, senken, "S8")
    source_number(todo.requisition, "Ben", "9123456780", other)
    assert [
        f.person.name for f in client.get(reverse("hiring:calling")).context["rows"]
    ] == ["Asha"]
    assert (
        reverse("hiring:followup", args=[todo.pk])
        not in client.get(reverse("hiring:screening")).content.decode()
    )


def test_incoming_call_is_logged_for_a_picked_candidate(client, todo, caller):
    other = Person.objects.create(
        company=todo.person.company, name="Ravi", phone="9123456780"
    )
    found = client.get(reverse("hiring:calling_people"), {"q": "rav"}).json()["people"]
    assert [p["name"] for p in found] == ["Ravi"]
    by_id = client.get(reverse("hiring:calling_people"), {"q": str(other.pk)}).json()
    # the id can also substring-match another person's phone, so check membership
    assert other.pk in [p["id"] for p in by_id["people"]]
    r = client.post(
        reverse("hiring:call_new"),
        {**CALL, "person": other.pk, "next_due": "2030-01-02", "call_type": "inbound"},
    )
    assert r.status_code == 302
    call = CallLog.objects.get(person=other)
    assert (call.followup, call.call_type, call.caller) == (None, "inbound", caller)
    assert FollowUp.objects.get(person=other, status="pending").owner == caller


def test_incoming_call_needs_a_candidate(client, todo):
    r = client.post(reverse("hiring:call_new"), {**CALL, "next_due": "2030-01-02"})
    assert r.status_code == 200 and not CallLog.objects.exists()


def test_incoming_call_form_defaults_to_inbound(client, todo):
    form = client.get(reverse("hiring:call_new")).context["call_form"]
    assert form["call_type"].value() == "inbound"


def test_sheet_filters_by_department_and_sub_department(client, todo):
    url = reverse("hiring:screening")
    req = todo.requisition
    req.sub_department = "Billing"
    req.save()
    assert len(client.get(url, {"department": "bo"}).context["rows"]) == 1
    assert len(client.get(url, {"department": ["sales", "bo"]}).context["rows"]) == 1
    assert len(client.get(url, {"department": "sales"}).context["rows"]) == 0
    assert len(client.get(url, {"sub": "Billing"}).context["rows"]) == 1
    assert len(client.get(url, {"sub": "Other"}).context["rows"]) == 0
    groups = {
        g["value"]: g["subs"] for g in client.get(url).context["dept_data"]["groups"]
    }
    assert "Telecaller" in groups["sales"] and "Billing" in groups["bo"]
    assert groups["others"] == []


def test_sheet_filters_by_date_range_and_assignee(client, todo, caller):
    url = reverse("hiring:screening")
    day = timezone.localdate(todo.due).isoformat()
    assert len(client.get(url, {"due_from": day, "due_to": day}).context["rows"]) == 1
    assert len(client.get(url, {"due_to": "2000-01-01"}).context["rows"]) == 0
    assert len(client.get(url, {"owner": caller.pk}).context["rows"]) == 1
    assert len(client.get(url, {"owner": caller.pk + 999}).context["rows"]) == 0
    assert len(client.get(url, {"purpose": "interview"}).context["rows"]) == 0
    assert (
        len(client.get(url, {"stage": ["screening", "offered"]}).context["rows"]) == 1
    )
    assert (
        len(client.get(url, {"q": "", "due_from": "not a date"}).context["rows"]) == 1
    )
    # looks like a date, isn't one: ignored, not a 500
    assert len(client.get(url, {"due_to": "2031-02-30"}).context["rows"]) == 1


def test_sheet_and_calling_are_paged_and_keep_filters(client, todo, caller):
    for i in range(54):
        source_number(todo.requisition, f"Person {i}", f"90000{i:05d}", caller)
    FollowUp.objects.update(owner=caller)
    url = reverse("hiring:screening")
    first = client.get(url, {"purpose": "call"})
    assert (len(first.context["rows"]), first.context["page"].paginator.count) == (
        50,
        55,
    )
    second = client.get(url, {"purpose": "call", "page": 2})
    assert len(second.context["rows"]) == 5
    assert "purpose=call&page=1" in second.content.decode()
    FollowUp.objects.update(due=timezone.now())  # Calling lists only today's
    assert len(client.get(reverse("hiring:calling"), {"page": 2}).context["rows"]) == 5


@pytest.fixture
def boss(django_user_model, senken, todo):
    boss = member(django_user_model, senken, "S1")
    todo.owner.supervisor = boss
    todo.owner.save()
    return boss


def many(todo, caller, n=4):
    for i in range(n):
        source_number(todo.requisition, f"Bulk {i}", f"91111{i:05d}", caller)
    return FollowUp.objects.filter(status="pending")


def test_supervisor_assigns_the_ticked_follow_ups(client, todo, caller, boss):
    rows = many(todo, caller)
    client.force_login(boss)
    ticked = list(rows.values_list("pk", flat=True))[:2]
    r = client.post(
        reverse("hiring:bulk"),
        {"scope": "ticked", "do": "assign", "owner": boss.pk, "ids": ticked},
    )
    assert r.status_code == 302
    assert set(rows.filter(owner=boss).values_list("pk", flat=True)) == set(ticked)
    moved = FollowUp.objects.get(pk=ticked[0])
    assert moved.reassigned_from == caller and moved.history.count() == 2
    assert Notification.objects.get(user=boss).text.endswith("2 follow-ups")


def test_assign_everything_a_filter_matches_across_pages(client, todo, caller, boss):
    many(todo, caller, 54)  # 55 in all: more than one page
    client.force_login(boss)
    client.post(
        reverse("hiring:bulk"),
        {"scope": "all", "do": "assign", "owner": boss.pk, "filters": "purpose=call"},
    )
    assert FollowUp.objects.filter(owner=boss).count() == 55
    assert FollowUp.objects.exclude(owner=boss).count() == 0


def test_filter_limits_what_all_matching_touches(client, todo, caller, boss):
    many(todo, caller)
    client.force_login(boss)
    client.post(
        reverse("hiring:bulk"),
        {"scope": "all", "do": "assign", "owner": boss.pk, "filters": "q=Bulk 1"},
    )
    assert list(
        FollowUp.objects.filter(owner=boss).values_list("person__name", flat=True)
    ) == ["Bulk 1"]


def test_bulk_move_sets_the_day_and_keeps_the_first_date(client, todo, caller, boss):
    due = todo.due
    client.force_login(boss)
    client.post(
        reverse("hiring:bulk"),
        {
            "scope": "ticked",
            "do": "move",
            "ids": [todo.pk],
            "day": "2031-05-01",
            "reason": "holiday",
        },
    )
    todo.refresh_from_db()
    assert timezone.localtime(todo.due).date().isoformat() == "2031-05-01"
    assert not timezone.localtime(todo.due).time().hour  # a date, no time
    assert (todo.original_due, todo.reschedule_count) == (due, 1)


def test_bulk_needs_what_the_action_needs_and_a_supervisor(client, todo, caller, boss):
    client.force_login(boss)
    base = {"scope": "ticked", "ids": [todo.pk]}
    client.post(reverse("hiring:bulk"), {**base, "do": "assign"})
    client.post(
        reverse("hiring:bulk"),
        {**base, "do": "move", "day": "2001-01-01", "reason": "holiday"},
    )
    assert (
        FollowUp.objects.get().owner == caller
        and FollowUp.objects.get().reschedule_count == 0
    )
    client.force_login(caller)  # an ordinary caller may not
    r = client.post(
        reverse("hiring:bulk"), {**base, "do": "assign", "owner": caller.pk}
    )
    assert r.status_code == 403
    # ...but may move their own calls, and sees no "Give to" box
    page = client.get(reverse("hiring:screening")).content
    assert b"bulk-form" in page and b"Give to" not in page
    client.post(
        reverse("hiring:bulk"),
        {**base, "do": "move", "day": "2099-01-05", "reason": "holiday"},
    )
    assert FollowUp.objects.get().reschedule_count == 1
    client.force_login(boss)
    assert b"Give to" in client.get(reverse("hiring:screening")).content


def test_whereabouts_are_saved_with_the_call_and_sent_to_the_supervisor(
    client, todo, caller, django_user_model
):
    boss = django_user_model.objects.create_user(username="BOSS2", password="pw")
    form = {
        "mini_on": "on",
        "mini-current_company": "Acme",
        "mini-total_experience_months": "18",
        "major_on": "on",
        "major-department": "hhe",
        "major-designation": "Fitter",
        "hhe-multimeter": "Yes",
        "bo-graduation": "No",  # another department's block is ignored
    }
    post_call(client, todo, **form)
    assert not CallLog.objects.exists()  # no supervisor yet
    caller.supervisor = boss
    caller.save()
    post_call(client, todo, **form)
    call = CallLog.objects.get()
    assert call.mini_whereabout == {
        "current_company": "Acme",
        "total_experience_months": 18,
    }
    assert call.major_whereabout == {
        "department": "hhe",
        "designation": "Fitter",
        "multimeter": "Yes",
    }
    assert Notification.objects.filter(user=boss).exists()


def test_a_major_whereabout_needs_its_department(client, todo):
    r = post_call(client, todo, major_on="on")
    assert r.status_code == 200 and not CallLog.objects.exists()
    assert "Pick the department." in r.content.decode()


def _imported(todo, dept="bo", sub="Data Analyst"):
    todo.requisition.department = "others"
    todo.requisition.profile = LEGACY_REQUISITION
    todo.requisition.save()
    todo.person.department, todo.person.sub_department = dept, sub
    todo.person.save()


def _subs(client, **get):
    return len(client.get(reverse("hiring:screening"), get).context["rows"])


def test_imported_call_shows_the_candidates_department(client, todo):
    _imported(todo)
    assert _subs(client, sub="Data Analyst") == 1
    assert _subs(client, department="bo") == 1
    assert _subs(client, department="others") == 0
    page = client.get(reverse("hiring:followup", args=[todo.pk]))
    assert b"Data Analyst" in page.content


def test_imported_call_without_a_card_department_keeps_the_requisition(client, todo):
    _imported(todo, dept="", sub="")
    assert _subs(client, department="others") == 1


def test_a_normal_others_requisition_is_not_overridden(client, todo):
    todo.requisition.department = "others"
    todo.requisition.save()
    todo.person.department = "bo"
    todo.person.save()
    assert _subs(client, department="others") == 1
    assert _subs(client, department="bo") == 0


def test_sheet_and_calling_show_the_last_calls_status(client, todo, caller):
    log_call(
        todo,
        "reg_touch",
        caller,
        notes="Wants Pune, calls back Monday",
        next_due=timezone.now(),
    )
    # Called today they are off the calling list; tomorrow they are back.
    CallLog.objects.update(called_at=timezone.now() - timedelta(days=1))
    for name in ("hiring:screening", "hiring:calling"):
        assert b"Wants Pune" in client.get(reverse(name)).content


def test_status_keeps_the_last_written_one_after_a_call_without_notes(
    client, todo, caller
):
    log_call(todo, "reg_touch", caller, notes="Wants Pune", next_due=tomorrow())
    log_call(
        FollowUp.objects.get(status="pending"),
        "reg_not_attended",
        caller,
        next_due=tomorrow(),
    )
    rows = client.get(reverse("hiring:screening")).context["rows"]
    assert [f.last_status for f in rows] == ["Wants Pune"]


def test_tbd_logs_the_call_without_opening_a_next_one(client, todo):
    r = client.post(
        reverse("hiring:followup_call", args=[todo.pk]), {**CALL, "tbd": "on"}
    )
    assert r.status_code == 302
    assert CallLog.objects.count() == 1
    assert not FollowUp.objects.filter(status="pending").exists()


def test_a_date_is_required_unless_tbd(client, todo):
    r = client.post(reverse("hiring:followup_call", args=[todo.pk]), CALL)
    assert r.status_code == 200 and not CallLog.objects.exists()


def test_a_logged_call_leaves_my_calling_list_until_its_next_day(client, todo):
    client.post(
        reverse("hiring:followup_call", args=[todo.pk]),
        {
            **CALL,
            "next_due": skip_sunday(
                timezone.localdate() + timedelta(days=1)
            ).isoformat(),
            "intention": "call",
        },
    )
    assert client.get(reverse("hiring:calling")).context["rows"] == []


def test_tbd_ignores_a_stale_date(client, todo):
    r = client.post(
        reverse("hiring:followup_call", args=[todo.pk]),
        {**CALL, "tbd": "on", "next_due": "2001-01-01"},
    )
    assert r.status_code == 302 and CallLog.objects.count() == 1


def test_call_logs_list_all_calls_newest_first_for_supervisors(
    client, django_user_model, senken, todo, caller
):
    log_call(todo, user=caller, **{"outcome": "reg_touch", "notes": "spoke"})
    boss = member(django_user_model, senken, "Boss")
    caller.supervisor = boss
    caller.save()
    old = CallLog.objects.get()
    CallLog.objects.create(
        person=old.person, caller=caller, outcome="reg_touch", notes="old call"
    )
    CallLog.objects.filter(notes="old call").update(
        called_at=timezone.now() - timedelta(days=3)
    )
    url = reverse("hiring:call_logs")

    # The caller made both calls, so they see them; so does the button.
    assert client.get(url).status_code == 200
    assert "Call logs" in client.get(reverse("hiring:calling")).content.decode()

    client.force_login(boss)
    body = client.get(url).content.decode()
    assert "spoke" in body and "old call" in body
    assert body.index("spoke") < body.index("old call")  # newest first
    assert "Call logs" in client.get(reverse("hiring:calling")).content.decode()
    past = (timezone.localdate() - timedelta(days=3)).isoformat()
    narrowed = client.get(url, {"from": past, "to": past}).content.decode()
    assert "old call" in narrowed and "spoke" not in narrowed
    only = client.get(url, {"q": "nobody"}).content.decode()
    assert "spoke" not in only and "old call" not in only
    assert (
        "spoke"
        in client.get(url, {"caller": caller.pk, "tag": "reg_touch"}).content.decode()
    )
    assert "spoke" not in client.get(url, {"tag": "reg_ff"}).content.decode()
    export = client.get(reverse("hiring:call_logs_export"))
    assert export.status_code == 200
    rows = list(load_workbook(BytesIO(export.content)).active.values)
    assert [r[2] for r in rows[1:]] == ["Asha", "Asha"]


def test_call_logs_skip_other_companies_and_non_calls(
    client, django_user_model, senken, todo, caller
):
    boss = member(django_user_model, senken, "Boss")
    caller.supervisor = boss
    caller.save()
    other = Company.objects.create(name="Other Co", slug="other-co")
    stranger = Person.objects.create(company=other, name="Zed", phone="9000000001")
    CallLog.objects.create(
        person=stranger, caller=caller, outcome="reg_touch", notes="elsewhere"
    )
    CallLog.objects.create(
        person=todo.person,
        caller=caller,
        outcome="reg_touch",
        notes="bulk move",
        not_a_call=True,
    )
    CallLog.objects.create(
        person=todo.person, caller=caller, outcome="reg_touch", notes="real call"
    )
    client.force_login(boss)

    body = client.get(reverse("hiring:call_logs")).content.decode()
    assert "real call" in body
    assert "elsewhere" not in body and "bulk move" not in body

    export = client.get(reverse("hiring:call_logs_export"))
    assert "call-logs" in export["Content-Disposition"]


def test_call_log_filters_flags_search_and_bad_input(
    client, django_user_model, senken, todo, caller
):
    boss = member(django_user_model, senken, "Boss")
    caller.supervisor = boss
    caller.save()
    person = todo.person
    person.phone = "+91 98765 43210"
    person.save()
    mk = lambda notes, **kw: CallLog.objects.create(  # noqa: E731
        person=person, caller=caller, outcome="reg_touch", notes=notes, **kw
    )
    mk("nt-plain")
    mk("nt-moved", rescheduled=True)
    mk("nt-dept", department_changed=True)
    mk("nt-talk", discussed=True)
    mk("nt-form", mini_whereabout={"a": "b"}, call_type="inbound")
    client.force_login(boss)
    url = reverse("hiring:call_logs")

    def notes(**params):
        body = client.get(url, params).content.decode()
        return {
            n
            for n in ("nt-plain", "nt-moved", "nt-dept", "nt-talk", "nt-form")
            if n in body
        }

    assert notes(detail="rescheduled") == {"nt-moved"}
    assert notes(detail="department_changed") == {"nt-dept"}
    assert notes(detail="discussed") == {"nt-talk"}
    assert notes(detail="whereabout") == {"nt-form"}
    assert notes(detail=["rescheduled", "discussed"]) == {"nt-moved", "nt-talk"}
    assert notes(rescheduled="1") == {"nt-moved"}  # old bookmarked links still work
    assert len(notes(detail=["bogus"])) == 5  # unknown details are ignored
    assert notes(type="inbound") == {"nt-form"}
    assert len(notes(type=["inbound", "outbound"])) == 5  # several values at once
    assert len(notes(tag=["x", "y"])) == 5  # unknown tags are ignored
    assert len(notes(caller=["abc", str(caller.pk)])) == 5  # junk mixed with a real id
    assert notes(caller=["abc", "999999"]) == set()  # a real but absent id filters
    assert len(notes(q="9876543210")) == 5  # phone matches across spellings
    assert notes(q="nobody") == set()
    # bad values are ignored, never a 500; an inverted range is swapped
    for bad in ("²", "9" * 30, "x"):
        assert client.get(url, {"caller": bad}).status_code == 200
    today = timezone.localdate()
    swapped = {"from": today.isoformat(), "to": (today - timedelta(days=5)).isoformat()}
    assert len(notes(**swapped)) == 5
    # the export honours the filters and names the range
    export = client.get(
        reverse("hiring:call_logs_export"), {"detail": "rescheduled", **swapped}
    )
    rows = list(load_workbook(BytesIO(export.content)).active.values)
    assert len(rows) == 2 and rows[1][6] == "nt-moved"
    assert f"call-logs-{today.isoformat()}" in export["Content-Disposition"]


def test_calling_is_today_only_interviews_and_offers_first_and_filters(
    client, todo, caller
):
    FollowUp.objects.update(due=timezone.now())
    todo.refresh_from_db()
    source_number(todo.requisition, "Later Lee", "9222200001", caller)
    FollowUp.objects.filter(person__name="Later Lee").update(due=tomorrow())
    p = todo.person
    p.lead_received_on = timezone.localdate()
    p.save()
    FollowUp.objects.create(
        person=p,
        purpose="interview",
        owner=todo.owner,
        due=timezone.now(),
        requisition=todo.requisition,
    )
    url = reverse("hiring:calling")
    rows = client.get(url).context["rows"]
    assert [f.purpose for f in rows] == ["interview", "call"]
    assert client.get(url, {"phone": "no-match"}).context["rows"] == []
    day = timezone.localdate().isoformat()
    assert len(client.get(url, {"lead_from": day, "lead_to": day}).context["rows"]) == 2


def test_calling_leaves_missed_calls_off_and_phone_filter_ignores_spacing(
    client, todo, caller
):
    FollowUp.objects.update(due=timezone.now() - timedelta(days=1))
    url = reverse("hiring:calling")
    assert client.get(url).context["rows"] == []
    FollowUp.objects.update(due=timezone.now())
    todo.person.phone = "+91 99999 11111"
    todo.person.save()
    assert len(client.get(url, {"phone": "9999911111"}).context["rows"]) == 1


def test_export_survives_an_unknown_last_tag(client, todo, caller):
    log_call(todo, "reg_touch", caller, notes="x", next_due=tomorrow())
    CallLog.objects.update(outcome="retired_tag")
    assert client.get(reverse("hiring:calling_export")).status_code == 200
    assert client.get(reverse("hiring:screening_export")).status_code == 200


def test_sheet_filters_by_contact_status(client, todo):
    url = reverse("hiring:screening")
    Person.objects.update(contact_status="hold_ff")
    assert len(client.get(url, {"contact": "hold_ff"}).context["rows"]) == 1
    assert len(client.get(url, {"contact": ["active", "closed"]}).context["rows"]) == 0


def test_preference_filter_combines_levels_and_statuses(client, todo):
    url = reverse("hiring:screening")

    def count(**q):
        return len(client.get(url, q).context["rows"])

    person = Person.objects.get()
    person.contact_status, person.priority = "active", ""
    person.save()
    assert count(contact="active") == 1  # Open: active, no level
    assert count(priority="preferred") == 0
    assert count(priority="preferred", contact="active") == 1  # ORed
    person.priority = "preferred"
    person.save()
    assert count(contact="active") == 0  # a level is not "Open"
    assert count(priority="preferred", contact="hold_ff") == 1


def test_a_caller_sees_own_calls_and_calls_on_candidates_they_hold(
    client, django_user_model, senken, todo, caller
):
    other = member(django_user_model, senken, "Other")
    CallLog.objects.create(
        person=todo.person, caller=other, outcome="reg_touch", notes="on mine"
    )
    stranger = Person.objects.create(company=senken, name="Zed", phone="9000000002")
    CallLog.objects.create(
        person=stranger, caller=other, outcome="reg_touch", notes="not mine"
    )
    CallLog.objects.create(
        person=stranger, caller=caller, outcome="reg_touch", notes="my own"
    )
    body = client.get(reverse("hiring:call_logs")).content.decode()
    assert "on mine" in body and "my own" in body and "not mine" not in body


def test_call_log_filters_are_remembered_until_cleared(client, caller, todo):
    url = reverse("hiring:call_logs")
    client.get(url, {"q": "Asha"})
    back = client.get(url)
    assert back.status_code == 302 and "q=Asha" in back["Location"]
    paged = client.get(url, {"page": 2})
    assert paged.status_code == 302 and "q=Asha" in paged["Location"]
    assert client.get(url, {"clear": 1}).status_code == 302
    assert client.get(url).status_code == 200


def test_a_logged_call_can_be_edited_by_its_caller_and_supervisors(
    client, django_user_model, senken, todo, caller
):
    log_call(todo, user=caller, outcome="reg_touch", notes="first")
    log = CallLog.objects.get()
    pending = FollowUp.objects.filter(status="pending").count()
    url = reverse("hiring:call_log_edit", args=[log.pk])
    assert client.get(url).status_code == 200
    data = {
        "outcome": "reg_not_touch",
        "notes": "fixed",
        "call_type": "outbound",
        "version": log.version,
        "tbd": "on",
    }
    assert client.post(url, data).status_code == 302
    log.refresh_from_db()
    assert (log.outcome, log.notes, log.version) == ("reg_not_touch", "fixed", 2)
    assert log.history.count() == 2
    assert FollowUp.objects.filter(status="pending").count() == pending
    # the form was opened at version 1: now stale
    assert client.post(url, data).status_code == 302
    log.refresh_from_db()
    assert log.version == 2
    # someone else cannot edit it, a supervisor can
    boss = member(django_user_model, senken, "Boss")
    other = member(django_user_model, senken, "Other")
    other.supervisor = None
    CallLog.objects.filter(pk=log.pk).update(caller=caller)
    client.force_login(other)
    assert client.get(url).status_code == 404  # outside what they may see
    caller.supervisor = boss
    caller.save()
    client.force_login(boss)
    assert client.get(url).status_code == 200


def test_unassigned_filter_and_summary_do_not_count_it_as_a_person(
    client, django_user_model, senken, todo, caller
):
    boss = member(django_user_model, senken, "Boss")
    caller.supervisor = boss
    caller.save()
    FollowUp.objects.filter(pk=todo.pk).update(owner=None)
    client.force_login(boss)
    page = client.get(reverse("hiring:screening"))
    assert (
        page.context["summary"]["people"] == 0 and page.context["summary"]["today"] == 1
    )
    assert (
        len(client.get(reverse("hiring:screening"), {"owner": "none"}).context["rows"])
        == 1
    )
    assert (
        len(
            client.get(reverse("hiring:screening"), {"owner": caller.pk}).context[
                "rows"
            ]
        )
        == 0
    )


def _logged(caller, followup, days, intention="call"):
    due = timezone.now() + timedelta(days=days)
    return log_call(
        followup,
        user=caller,
        outcome="reg_touch",
        next_due=due,
        intention=intention,
    )


def _edit(client, log, **data):
    log.refresh_from_db()
    base = {"outcome": "reg_touch", "call_type": "outbound", "version": log.version}
    url = reverse("hiring:call_log_edit", args=[log.pk])
    return client.post(url, {**base, **data}, follow=True)


def _day(value):
    return timezone.localtime(value).date().isoformat()


def _future(days):
    return skip_sunday(timezone.localdate() + timedelta(days=days)).isoformat()


def test_editing_a_call_moves_the_next_follow_up_it_opened_while_pending(
    client, senken, todo, caller
):
    log = _logged(caller, todo, 1)
    nxt = log.opened_followup
    day = _future(9)
    _edit(client, log, next_due=day, intention="update")
    nxt.refresh_from_db(), log.refresh_from_db()
    assert (nxt.purpose, _day(nxt.due)) == ("update", day)
    assert (log.next_intention, _day(log.next_due)) == ("update", day)


def test_a_call_keeps_what_was_typed_after_later_calls(client, senken, todo, caller):
    first = _logged(caller, todo, 7)
    typed = _day(first.next_due)
    second = _logged(caller, first.opened_followup, 20)
    url = reverse("hiring:call_log_edit", args=[first.pk])
    page = client.get(url).content.decode()
    assert f'value="{typed}"' in page and "corrects this record only" in page
    # saving without touching the date changes no follow-up
    waiting = list(FollowUp.objects.values_list("pk", "due", "status", "purpose"))
    _edit(client, first, notes="x", next_due=typed, intention="call")
    # correcting it changes the record alone
    day = _future(30)
    done = _edit(client, first, next_due=day, intention="update")
    assert "follow-ups were not changed" in done.content.decode()
    first.refresh_from_db()
    assert (_day(first.next_due), first.next_intention) == (day, "update")
    assert list(FollowUp.objects.values_list("pk", "due", "status", "purpose")) == (
        waiting
    )
    assert second.next_due


def test_an_older_call_does_not_move_a_follow_up_a_later_call_took_over(
    client, senken, todo, caller
):
    first = _logged(caller, todo, 7)
    # an incoming call reuses the same pending follow-up with its own date
    second = log_call(
        None,
        user=caller,
        person=first.person,
        outcome="reg_touch",
        next_due=timezone.now() + timedelta(days=14),
        intention="call",
    )
    assert second.opened_followup == first.opened_followup
    first.refresh_from_db()
    assert _day(first.next_due) != _day(second.next_due)
    due = FollowUp.objects.get(pk=second.opened_followup_id).due
    _edit(client, first, next_due=_future(30), intention="call")
    assert FollowUp.objects.get(pk=second.opened_followup_id).due == due


def test_editing_a_call_keeps_an_overdue_next_follow_up_date(
    client, senken, todo, caller
):
    log = _logged(caller, todo, 1)
    old = timezone.now() - timedelta(days=10)
    CallLog.objects.filter(pk=log.pk).update(
        next_due=old, called_at=old - timedelta(days=1)
    )
    FollowUp.objects.filter(pk=log.opened_followup_id).update(due=old)
    day = _day(old)
    url = reverse("hiring:call_log_edit", args=[log.pk])
    # the picker blanks a value below `min`, so `min` must reach back to it
    assert f'value="{day}" min="{day}"' in client.get(url).content.decode()
    # a different past date would move the live follow-up into the past
    earlier = (timezone.localtime(old).date() - timedelta(days=1)).isoformat()
    refused = _edit(client, log, next_due=earlier, intention="call")
    assert "be before" in refused.content.decode()
    _edit(client, log, notes="note only", next_due=day, intention="call")
    log.refresh_from_db()
    assert (log.notes, log.next_due) == ("note only", old)
    assert log.opened_followup.due == old


def test_a_call_with_nothing_recorded_can_still_be_edited(client, senken, todo, caller):
    log = _logged(caller, todo, 1)
    CallLog.objects.filter(pk=log.pk).update(
        next_due=None, next_intention="", opened_followup=None
    )
    _edit(client, log, notes="old one")
    log.refresh_from_db()
    assert (log.notes, log.next_due, log.next_tbd) == ("old one", None, False)


def test_backfill_recovers_the_date_typed_before_a_reschedule(senken, todo, caller):
    log = _logged(caller, todo, 7)
    typed = log.next_due
    reschedule(log.opened_followup, timezone.now() + timedelta(days=40), "other")
    nxt = FollowUp.objects.get(pk=log.opened_followup_id)
    # history written seconds apart in real life
    nxt.history.filter(history_id=nxt.history.latest().history_id).update(
        history_date=timezone.now() + timedelta(hours=1)
    )
    CallLog.objects.update(next_due=None, next_intention="")
    migration = import_module("hiring.migrations.0024_backfill_calllog_next_call")
    migration.backfill(apps, None)
    log.refresh_from_db()
    assert (log.next_due, log.next_intention) == (typed, "call")


def test_editing_a_call_to_tbd_cancels_the_next_follow_up_it_opened(
    client, senken, todo, caller
):
    log_call(
        todo, user=caller, outcome="reg_touch", next_due=tomorrow(), intention="call"
    )
    log = CallLog.objects.get()
    data = {
        "outcome": "reg_touch",
        "call_type": "outbound",
        "version": log.version,
        "tbd": "on",
    }
    url = reverse("hiring:call_log_edit", args=[log.pk])
    assert b'name="tbd"' in client.get(url).content
    assert client.post(url, data).status_code == 302
    log.opened_followup.refresh_from_db()
    assert log.opened_followup.status == "cancelled"


def test_edit_with_a_follow_up_closed_meanwhile_shows_an_error_not_a_500(
    client, senken, todo, caller, monkeypatch
):
    log_call(
        todo, user=caller, outcome="reg_touch", next_due=tomorrow(), intention="call"
    )
    log = CallLog.objects.get()

    def closed(*args, **kwargs):  # the follow-up closes after the view loaded it
        raise FollowUpError(
            "The next follow-up was already closed, so it can't change."
        )

    monkeypatch.setattr("hiring.screening_views.edit_call_log", closed)
    data = {
        "outcome": "reg_touch",
        "call_type": "outbound",
        "version": log.version,
        "tbd": "on",
    }
    response = client.post(reverse("hiring:call_log_edit", args=[log.pk]), data)
    assert response.status_code == 200
    assert b"already closed" in response.content


def test_calling_and_call_log_search_find_the_extra_numbers(client, todo, caller):
    todo.person.alternate_phone = "8285424619"
    todo.person.phone_4 = "7000000004"
    todo.person.save()
    FollowUp.objects.update(due=timezone.now())
    for n in ("8285424619", "7000000004"):
        assert len(client.get(reverse("hiring:calling"), {"phone": n}).context["rows"])
    log_call(todo, "reg_touch", caller)
    # the call log's ?q= is the other search that reads the extra numbers
    page = client.get(reverse("hiring:call_logs"), {"q": "8285424619"})
    assert todo.person.name in page.content.decode()


def test_call_picker_reaches_an_archived_card(client, todo):
    todo.person.archived_at = timezone.now()
    todo.person.save()
    found = client.get(reverse("hiring:calling_people"), {"q": "Asha"}).json()
    assert [p["name"] for p in found["people"]] == ["Asha"]


def test_a_major_whereabout_keeps_several_earlier_jobs(
    client, todo, caller, django_user_model
):
    caller.supervisor = django_user_model.objects.create_user(
        username="BOSS3", password="pw"
    )
    caller.save()
    bad = post_call(
        client,
        todo,
        major_on="on",
        **{
            "major-department": "hhe",
            "job-company_name": ["A", "B", "C"],
            "job-time_period_months": ["1", "x", "3"],
        },
    )
    assert bad.status_code == 200
    page = bad.content.decode()
    assert page.count("whole months") == 1 and "Check the major" not in page
    assert bad.context["call_form"].earlier[2] == {
        "company_name": "C",
        "time_period_months": "3",
    }
    odd = post_call(
        client,
        todo,
        major_on="on",
        **{"major-department": "hhe", "job-time_period_months": ["\u00b2"]},
    )
    assert odd.status_code == 200  # an error, not a crash
    post_call(
        client,
        todo,
        major_on="on",
        **{
            "major-department": "hhe",
            "job-company_name": ["Acme", "", "Zed"],
            "job-time_period_months": ["12", "", "6"],
            "job-designation": ["Fitter", "", ""],
            "job-rfl": ["", "", "Better pay"],
        },
    )
    from .whereabouts import summary

    answers = CallLog.objects.get().major_whereabout
    assert (
        "Company name: Acme, Time period (months): 12, Designation: Fitter"
        in summary(answers)
    )
    jobs = answers["earlier_jobs"]
    assert jobs == [
        {"company_name": "Acme", "time_period_months": "12", "designation": "Fitter"},
        {"company_name": "Zed", "time_period_months": "6", "rfl": "Better pay"},
    ]


def test_a_tbd_call_can_be_given_a_next_follow_up_date_when_edited(
    client, senken, todo, caller
):
    log_call(todo, user=caller, outcome="reg_touch")
    log = CallLog.objects.get()
    assert log.opened_followup is None
    url = reverse("hiring:call_log_edit", args=[log.pk])
    page = client.get(url).content
    assert b'name="next_due"' in page and b'name="tbd"' in page
    day = skip_sunday(timezone.localdate() + timedelta(days=5)).isoformat()
    data = {
        "outcome": "reg_touch",
        "call_type": "outbound",
        "version": log.version,
        "next_due": day,
        "intention": "call",
    }
    assert client.post(url, data).status_code == 302
    log.refresh_from_db()
    assert log.opened_followup.status == "pending"
    # back to TBD cancels it, and a date can be set again
    data = {**data, "version": log.version, "tbd": "on"}
    client.post(url, data)
    log.opened_followup.refresh_from_db()
    assert log.opened_followup.status == "cancelled"
    assert b'name="next_due"' in client.get(url).content


def test_a_tbd_call_cannot_adopt_a_follow_up_that_already_waits(
    client, senken, todo, caller
):
    log_call(todo, user=caller, outcome="reg_touch")
    log = CallLog.objects.get()
    FollowUp.objects.create(
        person=log.person, purpose="call", due=timezone.now(), owner=caller
    )
    day = skip_sunday(timezone.localdate() + timedelta(days=5)).isoformat()
    data = {
        "outcome": "reg_touch",
        "call_type": "outbound",
        "version": log.version,
        "next_due": day,
        "intention": "call",
    }
    page = client.post(reverse("hiring:call_log_edit", args=[log.pk]), data)
    assert page.status_code == 200 and b"already has a pending" in page.content
    log.refresh_from_db()
    assert log.opened_followup is None and log.version == 1


def test_next_follow_up_date_wins_over_an_already_pending_one(
    todo, caller, django_user_model
):
    boss = member(django_user_model, todo.person.company, "S134")
    first = skip_sunday(tomorrow())
    other = FollowUp.objects.create(
        person=todo.person,
        purpose="other",
        purpose_other="collect documents",
        due=first,
        owner=boss,
        snoozed_until=tomorrow(),
        reschedule_reason="holiday",
    )
    later = skip_sunday(first + timedelta(days=1))
    log_call(
        todo,
        "reg_touch",
        caller,
        next_due=later,
        intention="other",
        intention_other="confirm salary",
    )
    other.refresh_from_db()
    assert (other.due, other.purpose_other) == (later, "confirm salary")
    assert (other.original_due, other.reschedule_count) == (first, 1)
    assert other.snoozed_until is None and other.reschedule_reason == ""
    assert boss.notifications.get().text.endswith(todo.person.name)
