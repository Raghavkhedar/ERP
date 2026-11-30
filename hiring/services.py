from collections import Counter
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    When,
)
from django.db.models.functions import Cast, Coalesce, Substr, TruncDate
from django.urls import reverse
from django.utils import timezone
from simple_history.utils import bulk_update_with_history

from core.dates import skip_sunday
from notifications.services import notify
from people.models import Person, phone_key
from tasks.services import can_assign

from . import interview_form, whereabouts
from .models import (
    LEGACY_REQUISITION,
    CallLog,
    FollowUp,
    HRAssessment,
    Interview,
    Offer,
    OfferRound,
    Requisition,
    SourcedNumber,
    day_start,
)


class StaleRequisition(Exception):
    """Someone saved the requisition after this form was opened."""


def visible_requisitions(companies, status=""):
    reqs = Requisition.objects.filter(
        company__in=companies, archived_at__isnull=True
    ).annotate(
        sourced_count=Count("sourced"),
        duplicate_count=Count("sourced", filter=Q(sourced__is_duplicate=True)),
    )
    # Open first, then fire fighting before urgent before the rest.
    reqs = reqs.annotate(
        rank=Case(
            When(urgency="fire_fighting", then=0),
            When(urgency="urgent", then=1),
            default=2,
        )
    ).order_by("status", "rank", "needed_by", "-created_at")
    return reqs.filter(status=status) if status else reqs


def duplicate_breakdown(requisition):
    """The candidates whose number came again for this requisition, counted once
    each: how many had a call completed, where they stand now, and their
    preference. `numbers` counts the sourced rows, as the list does."""
    people = list(
        Person.objects.filter(
            sourced__requisition=requisition, sourced__is_duplicate=True
        ).distinct()
    )
    ids = [p.pk for p in people]
    followed = set(
        FollowUp.objects.filter(
            requisition=requisition,
            person__in=ids,
            status=FollowUp.Status.COMPLETED,
        ).values_list("person", flat=True)
    )
    offers, joined = {}, set()
    for o in Offer.objects.filter(requisition=requisition, person__in=ids).order_by(
        "id"
    ):
        offers[o.person_id] = o  # the latest offer decides, unless they joined
        if o.joined_on:
            joined.add(o.person_id)
    interviews = {}
    for i in Interview.objects.filter(requisition=requisition, person__in=ids).order_by(
        "scheduled_at", "id"
    ):
        # The latest decided interview wins; a booked one still pending doesn't
        # hide an earlier result.
        if i.result != Interview.Result.PENDING or i.person_id not in interviews:
            interviews[i.person_id] = i.result
    results = {
        "hold_cftl": "CFTL",
        "rejected": "Rejected",
        "selected": "Selected",
        "hold": "Hold",
        "hold_ff": "Hold",
        "pending": "Waiting for HR",
    }
    outcome, preference = Counter(), Counter()
    for p in people:
        offer = offers.get(p.pk)
        if p.pk in joined:
            outcome["Joined"] += 1
        elif offer and offer.state == Offer.State.ACCEPTED:
            outcome["Accepted, not joined"] += 1
        elif offer and offer.state == Offer.State.OFFERED:
            outcome["Offered"] += 1
        elif offer:
            outcome["Declined"] += 1
        else:
            outcome[results.get(interviews.get(p.pk), "No result yet")] += 1
        preference[p.get_priority_display() or "Not set"] += 1
    order = [
        "Joined",
        "Accepted, not joined",
        "Offered",
        "Declined",
        "CFTL",
        "Selected",
        "Hold",
        "Rejected",
        "Waiting for HR",
        "No result yet",
    ]
    prefs = [*(label for _, label in Person.Priority.choices), "Not set"]
    return {
        "total": len(people),
        "numbers": SourcedNumber.objects.filter(
            requisition=requisition, is_duplicate=True
        ).count(),
        "followed": len(followed),
        "not_followed": len(people) - len(followed),
        "outcome": [(k, outcome[k]) for k in order],
        "preference": [(k, preference[k]) for k in prefs],
    }


def save_requisition(form, version=None):
    """Save from a valid form. For an existing requisition, `version` must be the
    one the form was opened at; otherwise nothing is saved."""
    with transaction.atomic():
        if form.instance.pk:
            current = Requisition.objects.select_for_update().get(pk=form.instance.pk)
            if version != current.version:
                raise StaleRequisition
            form.instance.version = current.version + 1
        return form.save()


def close(requisition):
    # Requisitions are closed, never deleted: sourced numbers will point at them.
    requisition.status = Requisition.Status.CLOSED
    requisition.version += 1
    requisition.save(update_fields=["status", "version"])


def reopen(requisition):
    requisition.status = Requisition.Status.OPEN
    requisition.version += 1
    requisition.save(update_fields=["status", "version"])


def requisition_timeline(r):
    """Everything that has happened around a requisition, newest first, as
    (when, who, text). Built from the records and their history, not stored."""
    events = [(r.created_at, r.opened_by, "Requisition released")]

    for rec in r.history.filter(history_type="~"):
        prev = rec.prev_record
        if not prev:
            continue
        fields = []
        for c in rec.diff_against(prev).changes:
            if c.field == "version":
                continue
            if c.field == "status":
                text = "Closed" if rec.status == "closed" else "Reopened"
                events.append((rec.history_date, rec.history_user, text))
            elif c.field == "urgency":
                text = f"Urgency changed to {rec.get_urgency_display().lower()}"
                events.append((rec.history_date, rec.history_user, text))
            else:
                fields.append(c.field.replace("_", " "))
        if fields:
            events.append(
                (rec.history_date, rec.history_user, "Edited " + ", ".join(fields))
            )

    for p in r.posts.select_related("author"):
        if p.is_job_post:
            events.append((p.created_at, p.author, f"Job post added on {p.portal}"))
            for rec in p.history.filter(history_type="~"):
                prev = rec.prev_record
                if prev and rec.post_status != prev.post_status:
                    status = rec.get_post_status_display().lower()
                    text = f"Job post on {rec.portal}: {status}"
                    events.append((rec.history_date, rec.history_user, text))
                elif prev:
                    events.append(
                        (
                            rec.history_date,
                            rec.history_user,
                            f"Job post on {rec.portal} edited",
                        )
                    )
        else:
            note = p.body if len(p.body) <= 80 else p.body[:77] + "..."
            events.append((p.created_at, p.author, f"Comment: {note}"))

    # One line per day, so a big sourcing day is one event, not a hundred.
    per_day = (
        r.sourced.annotate(day=TruncDate("created_at"))
        .order_by()
        .values("day")
        .annotate(n=Count("id"), first=Min("created_at"))
    )
    for row in per_day:
        n = row["n"]
        events.append(
            (row["first"], None, f"{n} number{'s' if n != 1 else ''} received")
        )

    return sorted(events, key=lambda e: e[0], reverse=True)


def today():
    return day_start(timezone.localdate())


def next_day():
    """Tomorrow: when a sourced candidate is first called."""
    return day_start(skip_sunday(timezone.localdate() + timedelta(days=1)))


def lock_numbers(company_id, keys):
    """Hold the sourcing lock of these numbers until the transaction ends. Always
    taken in sorted order, so two imports sharing numbers can't deadlock."""
    with connection.cursor() as cursor:
        for key in sorted(set(keys)):
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", [f"{company_id}:{key}"]
            )


def lock_candidate_ids():
    """Hold the candidate-id lock until the transaction ends. Taken by everything
    that hands out WJ numbers in bulk, so two writers can't pick the same one."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('candidate_id'))")


def next_candidate_id():
    """The next WJ number after the highest one in use (old cards keep theirs)."""
    lock_candidate_ids()
    # At most 9 digits, so the cast can't overflow on an odd legacy id.
    top = Person.objects.filter(candidate_id__regex=r"^WJ[0-9]{1,9}$").aggregate(
        top=Max(Cast(Substr("candidate_id", 3), IntegerField()))
    )["top"]
    return f"WJ{(top or 0) + 1}"


def _not_to_call(cards):
    """Cards that must not get a recruiter call: asked not to be called, closed,
    or holding an open or accepted offer (so also anyone already working)."""
    return (
        cards.exclude(contact_status=Person.ContactStatus.ACTIVE).exists()
        or Offer.objects.filter(
            person__in=cards, state__in=[Offer.State.OFFERED, Offer.State.ACCEPTED]
        ).exists()
    )


def source_number(
    requisition,
    name,
    phone,
    user,
    source="",
    email="",
    address="",
    gender="",
    payment="",
    experience_months=None,
    expected_salary=None,
):
    """Log a number received for a requisition. A new number makes a card; a
    number already on a card (last 10 digits, same company) links to the card used
    last instead."""
    key = phone_key(phone)
    if len(key) < 10:
        raise ValueError("Enter a phone number with at least 10 digits.")
    with transaction.atomic():
        # One sourcing of a number at a time, so a double submit can't make two cards.
        lock_numbers(requisition.company_id, [key])
        cards = Person.objects.filter(company=requisition.company, phone_key=key)
        # The card used last time. An archived card is hidden from every list, so
        # a number with only archived cards gets a fresh card instead.
        person = cards.filter(archived_at__isnull=True).order_by("-pk").first()
        duplicate = person is not None
        if not duplicate:
            person = Person.objects.create(
                company=requisition.company,
                candidate_id=next_candidate_id(),
                name=name,
                phone=phone,
                email=email,
                address=address,
                gender=gender,
                department=requisition.department,
                sub_department=requisition.sub_department,
                source_reference=source,
                payment=payment,
                experience_years=(
                    round(experience_months / 12, 1)
                    if experience_months is not None
                    else None
                ),
                expected_salary=expected_salary,
                # Only a new card: a repeat keeps the day the lead first arrived.
                lead_received_on=timezone.localdate(),
            )
        elif payment:
            # A repeat number tells us more: the latest answer wins, on every card
            # with the number (they are one person to the call logic below).
            for card in cards.exclude(payment=payment):
                card.payment = payment
                card.version += 1
                card.save(update_fields=["payment", "version"])
        # Every sourced number, new or repeat, is called tomorrow as a normal
        # follow-up, unless the candidate already has a call waiting (an interview
        # or an offer is never pushed around by a repeat). Any card with this
        # number counts, not only the one chosen above. Nobody is called who asked
        # not to be, or who has an offer or a job with us.
        if not _not_to_call(cards):
            # Only live cards: a call waiting on an archived card must not stop the
            # fresh card (made above when every card was archived) being called.
            waiting = FollowUp.objects.filter(
                status=FollowUp.Status.PENDING,
                person__in=cards.filter(archived_at__isnull=True),
            )
            if not waiting.exists():
                FollowUp.objects.create(
                    person=person,
                    requisition=requisition,
                    due=next_day(),
                    owner=None,  # unassigned until a supervisor gives it out
                )
            else:
                # A call still waiting follows the latest requisition it was
                # sourced for; an interview or offer keeps its own.
                for f in waiting.filter(purpose=FollowUp.Purpose.CALL).exclude(
                    requisition=requisition
                ):
                    f.requisition = requisition
                    f.version += 1
                    f.save(update_fields=["requisition", "version"])
        return SourcedNumber.objects.create(
            requisition=requisition,
            person=person,
            source=source,
            is_duplicate=duplicate,
            sourced_by=user,
        )


def visible_sourced(companies, requisition=None, duplicates=False):
    rows = SourcedNumber.objects.filter(
        requisition__company__in=companies
    ).select_related("requisition", "person", "sourced_by")
    if requisition:
        rows = rows.filter(requisition=requisition)
    return rows.filter(is_duplicate=True) if duplicates else rows


def sources_in_use(companies):
    return list(
        SourcedNumber.objects.filter(requisition__company__in=companies)
        .exclude(source="")
        .values_list("source", flat=True)
        .distinct()
        .order_by("source")
    )


class FollowUpError(Exception):
    """The follow-up can't change that way; the message says why."""


class NoSupervisor(FollowUpError):
    """The call needs sending to a supervisor and the caller has none."""


def visible_followups(user, companies):
    """Pending follow-ups: your own, or everyone's for supervisors and admins."""
    rows = FollowUp.objects.filter(
        status=FollowUp.Status.PENDING, person__company__in=companies
    ).select_related("person", "requisition", "owner")
    # dept/sub filter by the same rule as models.department_of.
    card = Q(requisition__profile=LEGACY_REQUISITION) & ~Q(person__department="")
    rows = rows.annotate(
        dept=Case(
            When(card, then=F("person__department")),
            default=F("requisition__department"),
        ),
        sub=Case(
            When(card, then=F("person__sub_department")),
            default=F("requisition__sub_department"),
        ),
    )
    if user.is_superuser or can_assign(user):
        return rows
    return rows.filter(owner=user)


def _pending(followup):
    # Re-read under a lock so a double submit can't act on it twice.
    current = FollowUp.objects.select_for_update().get(pk=followup.pk)
    if current.status != FollowUp.Status.PENDING:
        raise FollowUpError("That follow-up is already closed.")
    return current


def _open(after, purpose, due, other=""):
    """The next follow-up for the same person, unless one is already pending."""
    return FollowUp.objects.get_or_create(
        person=after.person,
        purpose=purpose,
        status=FollowUp.Status.PENDING,
        defaults=dict(
            requisition=after.requisition,
            due=skip_sunday(due),
            owner=_owner_for_new_call(after.person, after.owner),
            purpose_other=other,
        ),
    )[0]


def _take_typed(followup, user, due, other):
    """What the caller just typed wins over a follow-up that was already waiting."""
    current = _pending(followup)
    if current.purpose != FollowUp.Purpose.OTHER:
        other = current.purpose_other
    moved = current.due != due
    if not moved and current.purpose_other == other:
        return
    if moved:
        current.original_due = current.original_due or current.due
        current.due, current.snoozed_until = due, None
        current.reschedule_count += 1
        current.reschedule_reason = ""
    current.purpose_other = other
    current.version += 1
    current.save()
    if current.owner_id and current.owner_id != user.pk:
        notify(
            current.owner,
            f"{user.display_name} changed your next call: {current.person.name}",
            reverse("hiring:screening"),
        )


def _next_record(due, intention, other, tbd):
    """The next-call fields a CallLog keeps."""
    if tbd or not due:
        return dict(
            next_due=None, next_intention="", next_intention_other="", next_tbd=tbd
        )
    return dict(
        next_due=skip_sunday(due),
        next_intention=intention,
        next_intention_other=other if intention == FollowUp.Purpose.OTHER else "",
        next_tbd=False,
    )


def next_call_is_live(log):
    """Whether changing the next call on `log` may still change what the candidate
    has waiting. A closed follow-up, or one a later call took over, may not."""
    later = CallLog.objects.filter(person_id=log.person_id, called_at__gt=log.called_at)
    opened = log.opened_followup
    if opened and opened.status == FollowUp.Status.PENDING:
        return not later.filter(opened_followup=opened).exists()
    if opened and not (opened.status == FollowUp.Status.CANCELLED and log.next_tbd):
        return False
    return not later.filter(not_a_call=False).exists()


def log_call(
    followup,
    outcome,
    user,
    notes="",
    next_due=None,
    intention=FollowUp.Purpose.CALL,
    intention_other="",
    call_type=CallLog.Kind.OUTBOUND,
    rescheduled=False,
    reschedule_reason="",
    department_changed=False,
    discuss=False,
    mini_whereabout=None,
    major_whereabout=None,
    person=None,
):
    """Record a call: complete the follow-up and open the next one for `intention`.
    With no follow-up (a call that came in) it is logged for `person` alone.
    A department change, a discuss request or a whereabout form sends the card
    to the caller's supervisor."""
    mini_whereabout, major_whereabout = mini_whereabout or {}, major_whereabout or {}
    send = discuss or department_changed or mini_whereabout or major_whereabout
    boss = user.supervisor if send else None
    if send and not boss:
        raise NoSupervisor("You have no supervisor set to send this to.")
    with transaction.atomic():
        current = _pending(followup) if followup else None
        person = current.person if current else person
        call = CallLog.objects.create(
            person=person,
            followup=current,
            caller=user,
            outcome=outcome,
            notes=notes,
            call_type=call_type,
            rescheduled=rescheduled,
            reschedule_reason=reschedule_reason,
            department_changed=department_changed,
            discussed=discuss,
            mini_whereabout=mini_whereabout,
            major_whereabout=major_whereabout,
            **_next_record(next_due, intention, intention_other, tbd=not next_due),
        )
        if current:
            current.status = FollowUp.Status.COMPLETED
            current.version += 1
            current.save(update_fields=["status", "version"])
        if next_due:
            # shortcut: an incoming call's next follow-up is filed under the
            # candidate's latest requisition.
            sourced = (
                person.sourced.select_related("requisition")
                .order_by("-created_at")
                .first()
            )
            after = current or SimpleNamespace(
                person=person,
                requisition=sourced.requisition if sourced else None,
                owner=user,
            )
            nxt = _open(after, intention, next_due, intention_other)
            _take_typed(nxt, user, skip_sunday(next_due), intention_other)
            call.opened_followup = nxt
            call.save(update_fields=["opened_followup"])
        if boss:
            why = (
                "a department change"
                if department_changed
                else "a discussion"
                if discuss
                else "a look at a whereabout form"
            )
            notify(
                boss,
                f"{user.display_name} needs {why} with you: {person.name}",
                reverse("people:detail", args=[person.pk]),
            )
        return call


class StaleCall(FollowUpError):
    """Someone saved the call after this form was opened."""


def _change_next(call, user, due, purpose, other):
    """Move the follow-up this call opened, which is still waiting."""
    nxt = FollowUp.objects.select_for_update().get(pk=call.opened_followup_id)
    if due is None:  # TBD: no date yet, so no follow-up waits
        nxt.status = FollowUp.Status.CANCELLED
    elif (nxt.due, nxt.purpose, nxt.purpose_other) == (due, purpose, other):
        return
    else:
        nxt.due, nxt.purpose, nxt.purpose_other = due, purpose, other
    nxt.version += 1
    try:
        with transaction.atomic():
            nxt.save()
    except IntegrityError:
        raise FollowUpError(
            "That candidate already has a pending follow-up with that intention."
        ) from None
    if nxt.owner_id and nxt.owner_id != user.pk:
        notify(
            nxt.owner,
            f"{user.display_name} {'cancelled' if due is None else 'changed'} "
            f"your next call: {nxt.person.name}",
            reverse("hiring:screening"),
        )


def _apply_next(call, user, date_changed):
    """Carry a changed next call over to the candidate's follow-up."""
    opened = (
        FollowUp.objects.select_for_update().get(pk=call.opened_followup_id)
        if call.opened_followup_id
        else None
    )
    pending = opened and opened.status == FollowUp.Status.PENDING
    if call.next_tbd:
        if pending:
            _change_next(call, user, None, "", "")
        return
    # An untouched date leaves a follow-up that was rescheduled where it is.
    due = call.next_due if date_changed or not pending else opened.due
    if date_changed or not pending:
        if timezone.localtime(due).date() < timezone.localdate():
            raise FollowUpError("The next follow-up can't be before today.")
    if pending:
        _change_next(call, user, due, call.next_intention, call.next_intention_other)
        return
    # a TBD call that now has a date
    after = call.followup or SimpleNamespace(
        person=call.person, requisition=None, owner=call.caller
    )
    if FollowUp.objects.filter(
        person=call.person,
        purpose=call.next_intention,
        status=FollowUp.Status.PENDING,
    ).exists():
        raise FollowUpError(
            "That candidate already has a pending follow-up with that intention."
        )
    call.opened_followup = _open(
        after, call.next_intention, due, call.next_intention_other
    )
    call.save(update_fields=["opened_followup"])


def edit_call_log(
    log, user, version, next_due=None, intention=None, tbd=False, **fields
):
    """Correct a logged call. A changed next call is saved on the record, and moves
    the candidate's follow-up only while that is still this call's to change.
    Newly sending it on (discuss, department change, a whereabout) tells the
    caller's supervisor, as logging it would."""
    mini, major = fields["mini_whereabout"], fields["major_whereabout"]
    with transaction.atomic():
        current = CallLog.objects.select_for_update().get(pk=log.pk)
        if version != current.version:
            raise StaleCall("Someone changed this call while you were editing it.")
        new = (
            (fields["discuss"] and not current.discussed)
            or (fields["department_changed"] and not current.department_changed)
            or (mini and mini != current.mini_whereabout)
            or (major and major != current.major_whereabout)
        )
        boss = current.caller.supervisor if new else None
        if new and not boss:
            raise NoSupervisor("The caller has no supervisor set to send this to.")
        current.outcome = fields["outcome"]
        current.notes = fields["notes"]
        current.call_type = fields["call_type"]
        current.rescheduled = fields["rescheduled"]
        current.reschedule_reason = fields["reschedule_reason"]
        current.department_changed = fields["department_changed"]
        current.discussed = fields["discuss"]
        current.mini_whereabout, current.major_whereabout = mini, major
        changed = date_changed = False
        if tbd or next_due:
            record = _next_record(
                next_due, intention, fields.get("intention_other", ""), tbd
            )
            changed = any(getattr(current, k) != v for k, v in record.items())
            date_changed = record["next_due"] != current.next_due
        # Judged against the record as it was: a TBD one may still open a follow-up.
        live = changed and next_call_is_live(current)
        if changed:
            for key, value in record.items():
                setattr(current, key, value)
        current.version += 1
        current.save()
        current.record_only = changed and not live
        if live:
            _apply_next(current, user, date_changed)
        if boss:
            notify(
                boss,
                f"{user.display_name} sent a call for a look: {current.person.name}",
                reverse("people:detail", args=[current.person_id]),
            )
        return current


def reschedule(followup, due, reason):
    with transaction.atomic():
        current = _pending(followup)
        current.original_due = current.original_due or current.due
        current.snoozed_until = None
        current.due = skip_sunday(due)
        current.reschedule_reason = reason
        current.reschedule_count += 1
        current.version += 1
        current.save()
        return current


def cancel(followup):
    with transaction.atomic():
        current = _pending(followup)
        current.status = FollowUp.Status.CANCELLED
        current.version += 1
        current.save(update_fields=["status", "version"])


def bulk_reassign(followups, owner, by):
    """Give many pending follow-ups to `owner` at once; they get one notice."""
    with transaction.atomic():
        rows = list(
            followups.select_related(None)
            .exclude(owner=owner)
            .select_for_update(of=("self",))
        )
        for f in rows:
            f.reassigned_from_id = f.owner_id
            f.owner = owner
            f.version += 1
        bulk_update_with_history(
            rows,
            FollowUp,
            ["owner", "reassigned_from", "version"],
            batch_size=1000,
            default_user=by,
        )
        if rows:
            notify(
                owner,
                f"{by.display_name} gave you {len(rows)} follow-ups",
                reverse("hiring:calling"),
            )
    return len(rows)


def bulk_move(followups, day, reason, by=None):
    """Move many pending calls, interviews and offers to `day`, keeping each one's
    first date and counting the move. Joinings are the candidate's own date and
    never move in bulk. One bulk write, not one save per follow-up."""
    with transaction.atomic():
        rows = list(
            followups.filter(purpose__in=MOVABLE)
            .select_related(None)
            .select_for_update(of=("self",))
        )
        for f in rows:
            f.original_due = f.original_due or f.due
            f.snoozed_until = None
            f.due = day_start(skip_sunday(day))
            f.reschedule_reason = reason
            f.reschedule_count += 1
            f.version += 1
        bulk_update_with_history(
            rows,
            FollowUp,
            [
                "original_due",
                "snoozed_until",
                "due",
                "reschedule_reason",
                "reschedule_count",
                "version",
            ],
            batch_size=1000,
            default_user=by,
        )
    return len(rows)


def reassign(followup, owner, by):
    with transaction.atomic():
        current = _pending(followup)
        if owner != current.owner:
            current.reassigned_from = current.owner
            current.owner = owner
            current.version += 1
            current.save()
            notify(
                owner,
                f"{by} gave you a call: {current.person.name}",
                reverse("hiring:screening"),
            )
        return current


def extra_phones(text):
    """The second, third and fourth numbers a candidate gave."""
    return (
        Q(person__alternate_phone__icontains=text)
        | Q(person__phone_3__icontains=text)
        | Q(person__phone_4__icontains=text)
    )


def narrow(items, get):
    """Filter any list of rows that has a person and a requisition: ?q= matches
    the name or number, ?requisition= one opening."""
    if q := get.get("q", "").strip():
        items = items.filter(
            Q(person__name__icontains=q)
            | Q(person__phone__icontains=q)
            | extra_phones(q)
        )
    # isascii: str.isdigit() also accepts digits like "²", which crash the query.
    if (r := get.get("requisition", "")).isascii() and r.isdigit():
        items = items.filter(requisition_id=get["requisition"])
    return items


def filter_query(get):
    """The filters narrow() reads, as a query string for an Export link."""
    return urlencode({k: get[k] for k in ("q", "requisition") if get.get(k)})


def open_requisitions(companies):
    """The openings the filter bar offers."""
    return Requisition.objects.filter(company__in=companies, archived_at__isnull=True)


def interviews_waiting(user, companies):
    return visible_followups(user, companies).filter(purpose=FollowUp.Purpose.INTERVIEW)


def record_interview(
    followup,
    result,
    user,
    questions="",
    notes="",
    next_due=None,
    profile="",
    answers=None,
):
    """Record how an interview went. It completes the booking, and what happens
    next follows the result: hold opens a call if a date is given, selected and
    rejected end it. The HR assessment opens no call; an offer call opens only
    when a supervisor makes the offer."""
    with transaction.atomic():
        current = _pending(followup)
        interview = Interview.objects.create(
            person=current.person,
            requisition=current.requisition,
            followup=current,
            scheduled_at=current.due,
            result=result,
            questions=questions,
            notes=notes,
            profile=profile,
            answers=answers or {},
            interviewer=user,
        )
        apply_to_person(interview)
        for boss in get_user_model().objects.filter(is_superuser=True, is_active=True):
            notify(
                boss,
                f"Interview form filed: {current.person.name}",
                reverse("hiring:interview_review", args=[interview.pk]),
            )
        current.status = FollowUp.Status.COMPLETED
        current.version += 1
        current.save(update_fields=["status", "version"])
        nxt = {
            Interview.Result.HOLD: (FollowUp.Purpose.CALL, next_due),
        }.get(result)
        if nxt and nxt[1]:
            _open(current, *nxt)
        return interview


def visible_interviews(companies):
    return Interview.objects.filter(person__company__in=companies).select_related(
        "person", "requisition", "hr", "interviewer"
    )


def apply_to_person(interview, preference=None, before=None):
    """Write what the interview form learned onto the candidate's card. The form
    filled last wins, but when an interview is edited only the answers that changed
    are written, so a later correction on the card isn't undone. Name and phone are
    never changed from here."""
    a = interview.answers
    if before is not None:
        a = {k: v for k, v in a.items() if before.get(k) != v}
    changes = {
        "email": a.get("email"),
        "address": a.get("temporary_address"),
        "permanent_address": a.get("permanent_address"),
        "highest_education": a.get("highest_education"),
        "expected_salary": a.get("expected_salary"),
        "joining_period": a.get("joining_days") and f"{a['joining_days']} days",
        "place_of_birth": a.get("place_of_birth"),
        "alternate_phone": a.get("alternate_phone"),
        "date_of_birth": whereabouts.parse_day(a.get("date_of_birth")),
        "time_of_birth": whereabouts.parse_clock(a.get("time_of_birth")),
        "priority": preference,
    }
    if a.get("experience_months") is not None:
        changes["experience_years"] = round(a["experience_months"] / 12, 1)
    changes = {k: v for k, v in changes.items() if v not in (None, "")}
    if not changes:
        return
    person = Person.objects.select_for_update().get(pk=interview.person_id)
    for k, v in changes.items():
        setattr(person, k, v)
    person.version += 1
    person.save()


def _live_offer(person):
    """An offer that is open or accepted: no new offer task may start beside it."""
    return person.offers.filter(
        state__in=[Offer.State.OFFERED, Offer.State.ACCEPTED]
    ).exists()


def _owner_for_new_call(person, default):
    """Once an offer is made, every later call on the candidate stays with whoever
    holds the offer call (the caller's supervisor)."""
    if not person.offers.exists():
        return default
    held = (
        person.followups.filter(purpose=FollowUp.Purpose.OFFER)
        .exclude(owner=None)
        .order_by("-created_at", "-id")
        .first()
    )
    return held.owner if held else default


def _follow_up_after_assessment(interview, decision, answers):
    """The next follow up date from the HR form becomes the date of the candidate's
    pending call. It never opens an offer call: only a supervisor's Make offer does."""
    person = interview.person
    day = whereabouts.parse_day(answers.get("next_follow_up"))
    due = day_start(day) if day else None
    # Interview and joining reminders are other people's work; leave them be.
    current = (
        person.followups.filter(status=FollowUp.Status.PENDING)
        .exclude(purpose__in=[FollowUp.Purpose.INTERVIEW, FollowUp.Purpose.JOINING])
        .order_by("-created_at", "-id")
        .first()
    )
    if decision in interview_form.NO_DATE:
        # Waiting on the candidate or the company: no call should come due.
        for call in person.followups.filter(
            status=FollowUp.Status.PENDING, purpose=FollowUp.Purpose.CALL
        ):
            call.status = FollowUp.Status.CANCELLED
            call.version += 1
            call.save(update_fields=["status", "version"])
        return
    # No call is opened after an assessment, for now: only a pending one moves.
    if not due or current is None:
        return
    current.original_due = current.original_due or current.due
    current.due, current.snoozed_until = due, None
    current.version += 1
    current.save()


def _set_preference(person_id, preference):
    """HR's preference is the one thing an assessment writes on the card; the
    interview's own answers are applied when the interview is saved, not again
    here, or they would overwrite what was corrected on the card since."""
    if not preference:
        return
    person = Person.objects.select_for_update().get(pk=person_id)
    person.priority = preference
    person.version += 1
    person.save()


def _hold_ff_status(person_id, decision, was):
    """Hold-FF puts the card on "Hold - FF", so recruiters are not given it to
    call; moving off Hold-FF frees the card again.
    shortcut: a card already on Hold - FF from the legacy import is freed too when
    HR later leaves Hold-FF; nothing records who parked it. Fine unless HR
    keeps legacy parks apart."""
    on, was_on = decision == Interview.Result.HOLD_FF, was == Interview.Result.HOLD_FF
    if on == was_on:
        return
    status = Person.ContactStatus
    person = Person.objects.select_for_update().get(pk=person_id)
    if on and person.contact_status == status.ACTIVE:
        person.contact_status = status.HOLD_FF
    elif was_on and person.contact_status == status.HOLD_FF:
        person.contact_status = status.ACTIVE
    else:
        return
    person.version += 1
    person.save()


def save_assessment(
    interview, decision, level, user, hold_tenure="", comments="", answers=None
):
    """HR's side. The decision becomes the interview's result: selected opens the
    offer. A follow-up date only moves a call already pending."""
    answers = answers or {}
    with transaction.atomic():
        was = (
            HRAssessment.objects.filter(interview=interview)
            .values_list("decision", flat=True)
            .first()
        )
        hr = HRAssessment.objects.update_or_create(
            interview=interview,
            defaults=dict(
                decision=decision,
                level=level,
                hold_tenure=hold_tenure,
                comments=comments,
                answers=answers,
                assessor=user,
            ),
        )[0]
        _set_preference(interview.person_id, answers.get("preference"))
        _hold_ff_status(interview.person_id, decision, was)
        if interview.result != decision:
            edit_interview(interview, decision, interview.questions, interview.notes)
        _follow_up_after_assessment(interview, decision, answers)
        return hr


class OfferError(FollowUpError):
    """The offer can't change that way; the message says why."""


def offers_waiting(user, companies):
    """Candidates whose latest interview says selected and who have no offer made
    since (an open or accepted one counts too). The list a supervisor offers from."""
    newest = Interview.objects.filter(person=OuterRef("person")).order_by(
        "-created_at", "-id"
    )
    made = Offer.objects.filter(person=OuterRef("person")).filter(
        Q(created_at__gte=OuterRef("created_at"))
        | Q(state__in=[Offer.State.OFFERED, Offer.State.ACCEPTED])
    )
    return (
        visible_interviews(companies)
        .filter(result=Interview.Result.SELECTED)
        .annotate(newest_id=Subquery(newest.values("id")[:1]))
        .filter(pk=F("newest_id"))
        .exclude(Exists(made))
        .order_by("created_at")
    )


def visible_offers(companies):
    return (
        Offer.objects.filter(person__company__in=companies)
        .select_related("person", "requisition")
        .prefetch_related("rounds")
    )


def start_offer(interview, amount, user, follow_up, note=""):
    """Make the first offer for a selected candidate and draft the offer call for
    `follow_up`, owned by the caller's supervisor. Only supervisors and above."""
    if not can_assign(user):
        raise PermissionDenied("Only a supervisor or above can make an offer.")
    with transaction.atomic():
        person = Person.objects.select_for_update().get(pk=interview.person_id)
        if _live_offer(person):
            raise OfferError("This candidate already has an open or accepted offer.")
        # The same rule as the To offer list, so a stale form can't offer someone
        # who was since rejected or already offered.
        if not offers_waiting(user, [person.company]).filter(pk=interview.pk).exists():
            raise OfferError("This candidate is no longer waiting for an offer.")
        offer = Offer.objects.create(
            person=person, requisition=interview.requisition, made_by=user
        )
        OfferRound.objects.create(offer=offer, amount=amount, note=note, by=user)
        # The caller's supervisor: the owner of the latest call, not of an interview
        # or joining reminder.
        last = (
            person.followups.filter(purpose=FollowUp.Purpose.CALL)
            .exclude(owner=None)
            .select_related("owner")
            .order_by("-created_at", "-id")
            .first()
        )
        due = skip_sunday(follow_up)
        owner = (last and last.owner.supervisor) or user
        # Retire any offer call left from before, so there is exactly one.
        _close_offer_call(person)
        FollowUp.objects.create(
            person=person,
            requisition=interview.requisition,
            purpose=FollowUp.Purpose.OFFER,
            due=due,
            owner=owner,
        )
        return offer


def _open_offer(offer):
    current = Offer.objects.select_for_update().get(pk=offer.pk)
    if current.state != Offer.State.OFFERED:
        raise OfferError("That offer is already closed.")
    return current


def add_round(offer, amount, user, counter=None, note=""):
    with transaction.atomic():
        current = _open_offer(offer)
        return OfferRound.objects.create(
            offer=current, amount=amount, counter=counter, note=note, by=user
        )


def accept(offer, joining_date, user):
    """The candidate said yes: close the offer and book the joining."""
    with transaction.atomic():
        current = _open_offer(offer)
        current.state = Offer.State.ACCEPTED
        current.joining_date = joining_date
        current.decided_at = timezone.now()
        current.save()
        FollowUp.objects.get_or_create(
            person=current.person,
            purpose=FollowUp.Purpose.JOINING,
            status=FollowUp.Status.PENDING,
            defaults=dict(
                requisition=current.requisition,
                due=day_start(joining_date),
                owner=_owner_for_new_call(current.person, user),
            ),
        )
        _close_offer_call(current.person)
        return current


def _close_offer_call(person):
    """The offer is decided, so its drafted call has nothing left to do."""
    for f in person.followups.filter(
        status=FollowUp.Status.PENDING, purpose=FollowUp.Purpose.OFFER
    ):
        f.status = FollowUp.Status.CANCELLED
        f.version += 1
        f.save(update_fields=["status", "version"])


def decline(offer, reason=""):
    with transaction.atomic():
        current = _open_offer(offer)
        current.state = Offer.State.DECLINED
        current.decline_reason = reason
        current.decided_at = timezone.now()
        current.save()
        _close_offer_call(current.person)
        return current


def onboarding(companies):
    """Accepted offers: (still to join, joined)."""
    accepted = visible_offers(companies).filter(state=Offer.State.ACCEPTED)
    return (
        accepted.filter(joined_on__isnull=True).order_by("joining_date"),
        accepted.filter(joined_on__isnull=False).order_by("-joined_on"),
    )


def mark_joined(offer, on, resources="", sim="", notes=""):
    """They turned up. Records the day, what they were given and whether they got
    a SIM, and closes the joining follow-up."""
    with transaction.atomic():
        current = Offer.objects.select_for_update().get(pk=offer.pk)
        if current.state != Offer.State.ACCEPTED or current.joined_on:
            raise OfferError("That candidate is not waiting to join.")
        current.joined_on = on
        current.resources, current.sim_allotted = resources, sim
        current.onboarding_notes = notes
        current.save(
            update_fields=["joined_on", "resources", "sim_allotted", "onboarding_notes"]
        )
        _close_joining(current.person, FollowUp.Status.COMPLETED)
        return current


def _close_joining(person, status):
    for f in FollowUp.objects.filter(
        person=person, purpose=FollowUp.Purpose.JOINING, status=FollowUp.Status.PENDING
    ):
        f.status = status
        f.version += 1
        f.save(update_fields=["status", "version"])


def did_not_join(offer, reason=""):
    """They accepted but never turned up: the offer ends as declined, with the
    reason, and the joining reminder is cancelled."""
    with transaction.atomic():
        current = Offer.objects.select_for_update().get(pk=offer.pk)
        if current.state != Offer.State.ACCEPTED or current.joined_on:
            raise OfferError("That candidate is not waiting to join.")
        current.state = Offer.State.DECLINED
        current.decline_reason = f"Did not join. {reason}".strip()
        current.decided_at = timezone.now()
        current.save()
        _close_joining(current.person, FollowUp.Status.CANCELLED)
        _close_offer_call(current.person)
        return current


def funnel(companies, status=""):
    """Requisitions with how many people reached each step. People are counted
    once per step, so a candidate called five times is still one call."""

    def reached(model, group="requisition", person="person", **kw):
        # A count of its own per step: joining every step at once multiplies the
        # rows and takes minutes at ten thousand candidates.
        rows = (
            model.objects.filter(**{group: OuterRef("pk")}, **kw)
            .order_by()
            .values(group)
            .annotate(n=Count(person, distinct=True))
            .values("n")
        )
        return Coalesce(Subquery(rows, output_field=IntegerField()), 0)

    return (
        open_requisitions(companies)
        .filter(**({"status": status} if status else {}))
        .annotate(
            sourced_n=reached(SourcedNumber, person="pk"),
            duplicate_n=reached(SourcedNumber, person="pk", is_duplicate=True),
            called_n=reached(CallLog, group="followup__requisition"),
            interviewed_n=reached(Interview),
            selected_n=reached(Interview, result="selected"),
            offered_n=reached(Offer),
            accepted_n=reached(Offer, state="accepted"),
            joined_n=reached(Offer, joined_on__isnull=False),
        )
        .order_by("status", "needed_by", "-created_at")
    )


def _at(when):
    return f"{timezone.localtime(when):%d/%m/%Y}"


class Event(str):
    """Timeline text; `short` is the one-line headline shown before hovering."""

    short = ""

    @property
    def expandable(self):
        return bool(self.short) and self.short != str(self)


def _event(text, short):
    e = Event(text)
    e.short = short
    return e


def timeline(person, with_hr=False, brief=False):
    """Everything that has happened around a card, newest first, as
    (when, who, text). Built from the records and their history, not stored."""
    events = [(person.created_at, None, "Card created")]

    # Person edits: the "~" history rows, naming the fields that changed.
    for rec in person.history.filter(history_type="~"):
        prev = rec.prev_record
        if not prev:
            continue
        fields = [
            c.field.replace("_", " ")
            for c in rec.diff_against(prev).changes
            if c.field != "version"
        ]
        if fields:
            events.append(
                (rec.history_date, rec.history_user, "Edited " + ", ".join(fields))
            )

    for s in person.sourced.select_related("requisition", "sourced_by"):
        text = f"Number received for {s.requisition.profile}"
        if s.source:
            text += f" via {s.source}"
        if s.is_duplicate:
            text += " (already on this card)"
        events.append((s.created_at, s.sourced_by, text))

    for f in person.followups.all():
        label = f.get_purpose_display().lower()
        events.append(
            (
                f.created_at,
                None,
                f"{label.capitalize()} booked for {_at(f.due)}",
            )
        )
        for rec in f.history.filter(history_type="~"):
            prev = rec.prev_record
            if not prev:
                continue
            if rec.due != prev.due:
                text = (
                    f"{label.capitalize()} moved from {_at(prev.due)} to {_at(rec.due)}"
                )
                if rec.reschedule_reason:
                    text += f" ({rec.get_reschedule_reason_display().lower()})"
                events.append((rec.history_date, rec.history_user, text))
            if rec.owner_id != prev.owner_id:
                events.append(
                    (
                        rec.history_date,
                        rec.history_user,
                        f"{label.capitalize()} given to {rec.owner or 'nobody'}",
                    )
                )
            if rec.status != prev.status and rec.status in ("cancelled", "not_done"):
                events.append(
                    (
                        rec.history_date,
                        rec.history_user,
                        f"{label.capitalize()} {rec.get_status_display().lower()}",
                    )
                )

    for c in person.calls.select_related("caller"):
        text = short = f"Call: {c.get_outcome_display()}"
        if c.notes:
            text += f". {c.notes}"
        for name, answers in (
            ("Mini whereabout", c.mini_whereabout),
            ("Major whereabout", c.major_whereabout),
        ):
            if answers:
                text += f" {name}: {whereabouts.summary(answers)}."
        events.append((c.called_at, c.caller, _event(text, short)))

    # brief (the call page): callers see the call history, not interviews or offers.
    for i in () if brief else person.interviews.select_related("interviewer"):
        text = f"Interview: {i.get_result_display().lower()}"
        if i.profile or i.answers.get("department"):
            text += f" ({interview_form.label(i)})"
        full = f"{text}. {i.notes}" if i.notes else text
        events.append((i.scheduled_at, i.interviewer, _event(full, text)))
        if with_hr and hasattr(i, "hr"):
            h = i.hr
            events.append(
                (
                    h.created_at,
                    h.assessor,
                    f"HR assessment: {h.get_decision_display().lower()}, "
                    f"{h.get_level_display().lower()}",
                )
            )

    for o in () if brief else person.offers.select_related("made_by"):
        events.append((o.created_at, o.made_by, "Offer made"))
        for r in o.rounds.select_related("by"):
            text = f"Offer round: {r.amount}"
            if r.counter is not None:
                text += f", candidate asked {r.counter}"
            events.append((r.created_at, r.by, text))
        if o.decided_at:
            text = (
                "Offer accepted, joining " + f"{o.joining_date:%d/%m/%Y}"
                if o.state == "accepted"
                else "Offer declined"
            )
            events.append((o.decided_at, None, text))
        if o.joined_on:
            events.append(
                (
                    timezone.make_aware(datetime.combine(o.joined_on, time(9))),
                    None,
                    "Joined",
                )
            )

    # One shape for every entry, so a new event type never loses the hover card.
    events = [(w, u, t if isinstance(t, Event) else Event(t)) for w, u, t in events]
    return sorted(events, key=lambda e: e[0], reverse=True)


def stage(person):
    """Where a candidate is now, worked out from what exists, never stored."""
    offers = list(person.offers.all())
    if any(o.joined_on for o in offers):
        return "Working"
    if any(o.state == Offer.State.ACCEPTED for o in offers):
        return "On-Boarding"
    pending = set(
        person.followups.filter(status=FollowUp.Status.PENDING).values_list(
            "purpose", flat=True
        )
    )
    if any(o.state == Offer.State.OFFERED for o in offers) or "offer" in pending:
        return "Hiring"
    if "interview" in pending:
        return "Selecting"
    last = person.interviews.order_by("-created_at", "-id").first()
    latest_offer = max(offers, key=lambda o: o.pk, default=None)
    # An interview held after the offer was declined is the newer story.
    if latest_offer and not (last and last.created_at > latest_offer.created_at):
        return "Offer declined"
    if last:
        return "Not selected" if last.result == "rejected" else "Selecting"
    if person.calls.exists() or pending:
        return "Screening"
    return "Sourcing"


def schedule_call(person, due, user):
    """Book a call for a card that has none pending (a new number books its own)."""
    with transaction.atomic():
        existing = person.followups.filter(
            status=FollowUp.Status.PENDING, purpose=FollowUp.Purpose.CALL
        ).first()
        if existing:
            raise FollowUpError(
                f"A call is already booked for {_at(existing.due)}. "
                "Move that one instead."
            )
        last = person.sourced.first()
        return FollowUp.objects.create(
            person=person,
            requisition=last.requisition if last else None,
            purpose=FollowUp.Purpose.CALL,
            due=skip_sunday(due),
            owner=_owner_for_new_call(person, user),
        )


RINGING = (FollowUp.Purpose.CALL, FollowUp.Purpose.INTERVIEW)
MOVABLE = (FollowUp.Purpose.CALL, FollowUp.Purpose.INTERVIEW, FollowUp.Purpose.OFFER)


def _alarmed(user):
    return FollowUp.objects.filter(
        owner=user, status=FollowUp.Status.PENDING, purpose__in=RINGING
    ).select_related("person")


def due_call_alarms(user):
    """Calls and interviews of the user's whose time has come, until they're done."""
    now = timezone.now()
    return (
        _alarmed(user)
        .filter(due__lte=now)
        .filter(Q(snoozed_until__isnull=True) | Q(snoozed_until__lte=now))
        .order_by("due")
    )


def quiet_call_alarms(user):
    """Silence every ringing call and interview alarm of the user's for an hour."""
    due_call_alarms(user).update(snoozed_until=timezone.now() + timedelta(hours=1))


def next_call_alarm_in(user):
    """Seconds until the user's next call alarm, or None."""
    now = timezone.now()
    soonest = (
        _alarmed(user)
        .filter(Q(due__gt=now) | Q(snoozed_until__gt=now))
        .annotate(
            rings=Case(
                When(snoozed_until__gt=now, then=F("snoozed_until")), default=F("due")
            )
        )
        .aggregate(at=Min("rings"))["at"]
    )
    return max((soonest - now).total_seconds(), 0) if soonest else None


def snooze_call(followup, user, length):
    """Quiet the alarm for a while; the follow-up itself stays due."""
    from tasks.services import SNOOZES

    with transaction.atomic():
        current = _pending(followup)
        if current.owner_id != user.pk:
            raise FollowUpError("Only the person it belongs to can snooze it.")
        now = timezone.now()
        if length == "tomorrow":
            morning = timezone.localtime(now).replace(hour=9, minute=0, second=0)
            current.snoozed_until = skip_sunday(morning + timedelta(days=1))
        elif length in SNOOZES:
            current.snoozed_until = now + SNOOZES[length]
        else:
            raise FollowUpError("Choose how long to snooze.")
        current.save(update_fields=["snoozed_until"])
        return current


def edit_interview(interview, result, questions, notes, profile=None, answers=None):
    """Correct a saved interview. A move away from selected cancels the offer
    follow-up if no offer has been made yet; editing never opens one."""
    with transaction.atomic():
        was = interview.result
        interview.result = result
        interview.questions = questions
        interview.notes = notes
        before = interview.answers
        if answers is not None:
            interview.profile = profile or ""
            interview.answers = answers
        interview.save()
        if answers is not None:
            hr = getattr(interview, "hr", None)
            apply_to_person(interview, hr and hr.answers.get("preference"), before)
        person = interview.person
        if (
            was == Interview.Result.SELECTED
            and result != was
            and not _live_offer(person)
        ):
            # No longer selected, and no offer made yet: the offer task goes too.
            for f in person.followups.filter(
                status=FollowUp.Status.PENDING, purpose=FollowUp.Purpose.OFFER
            ):
                f.status = FollowUp.Status.CANCELLED
                f.version += 1
                f.save(update_fields=["status", "version"])
        return interview


def by_source(rows):
    """Per source: (source, numbers received, duplicates, duplicate rate)."""
    return [
        (r["source"] or "(none)", r["total"], r["dups"], r["dups"] / r["total"])
        for r in rows.order_by()
        .values("source")
        .annotate(total=Count("id"), dups=Count("id", filter=Q(is_duplicate=True)))
        .order_by("source")
    ]


def by_employee(rows):
    """Per employee and source: (employee, source, numbers received, duplicates)."""
    return [
        (
            # Username kept in the label so two people with one name stay apart.
            f"{r['sourced_by__first_name']} {r['sourced_by__last_name']}".strip()
            + f" ({r['sourced_by__username']})",
            r["source"] or "(none)",
            r["total"],
            r["dups"],
        )
        for r in rows.order_by()
        .values(
            "sourced_by__first_name",
            "sourced_by__last_name",
            "sourced_by__username",
            "source",
        )
        .annotate(total=Count("id"), dups=Count("id", filter=Q(is_duplicate=True)))
        .order_by("sourced_by__first_name", "sourced_by__username", "source")
    ]
