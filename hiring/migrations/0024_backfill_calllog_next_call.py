"""Fill CallLog's new next-call fields from the history of the follow-up each call
opened: its state right after the call, then after any edit of the call that
touched it. Where that can't be known the fields stay empty."""

from datetime import timedelta

from django.db import migrations

SOON = timedelta(seconds=2)


def backfill(apps, schema_editor):
    CallLog = apps.get_model("hiring", "CallLog")
    CallHistory = apps.get_model("hiring", "HistoricalCallLog")
    FollowUpHistory = apps.get_model("hiring", "HistoricalFollowUp")
    filled = unknown = 0
    calls = CallLog.objects.filter(opened_followup__isnull=False, next_due=None)
    for call in calls.iterator():
        saves = list(
            CallHistory.objects.filter(id=call.pk, opened_followup_id__isnull=False)
            .order_by("history_date", "history_id")
            .values_list("history_date", flat=True)
        )
        rows = list(
            FollowUpHistory.objects.filter(id=call.opened_followup_id).order_by(
                "history_date", "history_id"
            )
        )
        state = None
        if saves and rows:
            opened_at = saves[0]
            before = [r for r in rows if r.history_date <= opened_at + SOON]
            # An older follow-up the call reused without writing to it: the date
            # typed on this call was never stored.
            reused = rows[0].history_date < call.called_at - SOON and not any(
                r.history_date >= call.called_at - SOON for r in before
            )
            if before and not reused:
                state = before[-1]
            for edited_at in saves[1:]:
                touched = [
                    r for r in rows if edited_at <= r.history_date <= edited_at + SOON
                ]
                if touched:
                    state = touched[-1]
        if state is None:
            unknown += 1
            continue
        if state.status == "cancelled":
            values = {"next_tbd": True}
        else:
            values = {
                "next_due": state.due,
                "next_intention": state.purpose,
                "next_intention_other": state.purpose_other
                if state.purpose == "other"
                else "",
            }
        CallLog.objects.filter(pk=call.pk).update(**values)
        filled += 1
    if filled or unknown:
        print(f" next call filled on {filled} calls, unknown on {unknown}", end="")


class Migration(migrations.Migration):
    dependencies = [("hiring", "0023_calllog_next_call")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
