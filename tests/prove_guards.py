# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "boto3==1.44.10",
#     "dont-break-the-chain==1.0.0",
#     "tzdata==2026.6",
#     "pytest==9.2.0",
#     "moto[cloudwatch,ec2,iam,rds,scheduler,sns,sts]==5.2.6",
# ]
# ///
"""Remove each guard in a copy, and check that the test for it fails. A test that still passes proves nothing.

uv run tests/prove_guards.py           remove every guard, one at a time
uv run tests/prove_guards.py --check   only check that every guard's text is still in the source

Left out on purpose, because no test can tell the copy without them from the original:
  - the empty-name check in ResourceType.get: checked_name refuses an empty name first.
  - "<API> returned X for Y" in cmd_expire: get() keeps only rows with the name asked for.
  - the self-test's deadline: without it the loop never ends, and a hung test is not a failure.
  - allow_abbrev=False on the top-level parser: it has no option but --help.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path("tests") / "test_expire_once.py"
MODULE = ROOT / "terraform"

NEVER = "if False:"

# The guard, its text in the CLI, the text without it, and the test that must fail.
CLI = [
    # What may be scheduled.
    ("only manual snapshots", 'if resource.kind != "manual":', NEVER, "refuses_a_snapshot_that_is_not_manual"),
    (
        "only available snapshots",
        "if resource.status != self.ready:",
        NEVER,
        "refuses_a_snapshot_that_is_not_available",
    ),
    (
        "a creation time to compare",
        "if resource.created is None:\n            reasons.append",
        "if False:\n            reasons.append",
        "refuses_a_snapshot_with_no_creation_time",
    ),
    ("no shared snapshots", 'if [value for value in shared_with if value != "all"]:', NEVER, "refuses_a_shared"),
    ("no public snapshots", 'if "all" in shared_with:', NEVER, "refuses_a_public"),
    (
        "only the row with the name",
        "if self.canonical(self._name(row)) == name]",
        "if True]",
        "refuses_a_row_with_another_name",
    ),
    (
        "no empty name",
        '    if not name:\n        raise Refused("the name is empty")',
        '    if False:\n        raise Refused("the name is empty")',
        "refuses_an_empty_name",
    ),
    ("no colon in a name", 'if ":" in name:', NEVER, "refuses_a_name_with_a_colon"),
    ("reserved names", "if kind.reserved(name) and not reserved_ok:", NEVER, "refuses_a_reserved_name"),
    ("reserved EBS IDs", "if kind.reserved(name) and not reserved_ok:", NEVER, "refuses_a_reserved_ebs_id"),
    (
        "the whole name is checked",
        "if not kind.name_pattern.fullmatch(name):",
        "if not kind.name_pattern.match(name):",
        "refuses_an_ebs_id_it_cannot_use",
    ),
    (
        "only real EBS IDs",
        'r"snap-(?:[0-9a-f]{8}|[0-9a-f]{17})"',
        'r"snap-[0-9a-f]+"',
        "refuses_an_ebs_id_it_cannot_use",
    ),
    (
        "the ARN is checked",
        "if kind.elsewhere(resource, ctx.region, ctx.account):",
        NEVER,
        "refuses_an_arn_from_elsewhere",
    ),
    (
        "the ARN is here",
        'return resource.arn.split(":")[3:5] != [region, account]\n\n    def untag_hint',
        "return False\n\n    def untag_hint",
        "refuses_an_arn_from_elsewhere",
    ),
    (
        "the EBS ARN is here",
        'return resource.arn.split(":")[3:5] != [region, ""] or resource.owner != account',
        "return resource.owner != account",
        "refuses_an_ebs_snapshot_from_elsewhere",
    ),
    (
        "this account owns the EBS snapshot",
        'return resource.arn.split(":")[3:5] != [region, ""] or resource.owner != account',
        'return resource.arn.split(":")[3:5] != [region, ""]',
        "refuses_an_ebs_snapshot_from_elsewhere",
    ),
    (
        "only snapshots this account owns",
        'client.describe_snapshots(SnapshotIds=[name], OwnerIds=["self"])',
        "client.describe_snapshots(SnapshotIds=[name])",
        "ebs_reads_only_its_own_snapshots",
    ),
    (
        "verify lists only its own snapshots",
        'pages.paginate(OwnerIds=["self"], PaginationConfig={"PageSize": 1000})',
        'pages.paginate(PaginationConfig={"PageSize": 1000})',
        "ebs_reads_only_its_own_snapshots",
    ),
    (
        "the EBS ARN has the partition",
        'arn=f"arn:{client.meta.partition}:ec2:',
        'arn=f"arn:aws:ec2:',
        "ebs_arns_carry_the_partition",
    ),
    (
        "the EBS ARN has the Region",
        ":ec2:{client.meta.region_name}::snapshot/",
        ":ec2:us-east-1::snapshot/",
        "ebs_arns_carry_the_partition",
    ),
    (
        "no EBS snapshot a service made",
        'kind=made_by[0] if made_by else "manual"',
        'kind="manual"',
        "refuses_an_ebs_snapshot_that_a_service_made",
    ),
    (
        "no shared EBS snapshots",
        'for row in found.get("CreateVolumePermissions", [])]',
        "for row in []]",
        "refuses_a_shared_ebs_snapshot",
    ),
    (
        "no EBS snapshot behind an image",
        "if images else []",
        "if False else []",
        "refuses_an_ebs_snapshot_behind_an_image",
    ),
    (
        "the image check reads only this snapshot",
        'Filters=[{"Name": "block-device-mapping.snapshot-id", "Values": [resource.name]}],',
        "Filters=[],",
        "the_image_check_sees_disabled_and_deprecated_images",
    ),
    (
        "disabled images count",
        "            IncludeDisabled=True,\n",
        "",
        "the_image_check_sees_disabled_and_deprecated_images",
    ),
    (
        "deprecated images count",
        "            IncludeDeprecated=True,\n",
        "",
        "the_image_check_sees_disabled_and_deprecated_images",
    ),
    (
        "no second schedule",
        "if get_schedule(ctx, title) is not None:\n        reasons.append",
        "if False:\n        reasons.append",
        "refuses_a_resource_with_a_schedule",
    ),
    (
        "no second tag",
        "if resource.expiry is not None:\n        reasons.append",
        "if False:\n        reasons.append",
        "refuses_a_resource_with_a_tag",
    ),
    ("every spelling of the key", "if key.lower() == TAG_KEY)", "if key == TAG_KEY)", "refuses_a_tag_under_another"),
    (
        "refusals stop the run",
        "    if reasons:\n        raise Refused(*reasons)\n    if not args.yes:",
        "    if not args.yes:",
        "refuses_a_public",
    ),
    (
        "schedule only with --yes",
        'if not args.yes:\n        say("nothing", "was changed. A delete',
        'if False:\n        say("nothing", "was changed. A delete',
        "without_yes_it_only_prints",
    ),
    # Times.
    ("only the two date forms", "WHEN_PATTERN.fullmatch(text)", "WHEN_PATTERN.match(text)", "refuses_a_date_it_cannot"),
    ("noon for a bare date", "clock(12)", "clock(0)", "times"),
    ("out of range", "    except OverflowError:\n", "    except ZeroDivisionError:\n", "refuses_a_date_out_of_range"),
    ("no past time", "if when <= now:", NEVER, "refuses_a_past_time"),
    ("no time too near", "if when - now < MIN_LEAD:", NEVER, "refuses_a_too_near_time"),
    ("no time too far", "if when - now > MAX_AHEAD:", NEVER, "refuses_a_time_too_far_away"),
    ("the lead cannot overflow", "if when - now < MIN_LEAD:", "if when < now + MIN_LEAD:", "the_lead_check_cannot"),
    (
        "the limit cannot overflow",
        "if when - now > MAX_AHEAD:",
        "if when > now + MAX_AHEAD:",
        "the_limit_check_cannot_overflow",
    ),
    (
        "no skipped local time",
        "if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != when:",
        NEVER,
        "refuses_a_time_the_clocks_skip",
    ),
    ("no doubled local time", "if first != second:", NEVER, "refuses_a_time_that_happens_twice"),
    # The account, the Region and the group.
    ("the right account", "if account != self.account:", NEVER, "refuses_the_wrong_account"),
    ("the right Region", "if slash and want_region != self.region:", NEVER, "refuses_the_wrong_region"),
    (
        "an account ID to check",
        'if not re.fullmatch(r"[0-9]{12}", account, re.ASCII):',
        NEVER,
        "refuses_an_account_that_checks_nothing",
    ),
    ("a Region after the slash", "if slash and not want_region:", NEVER, "refuses_an_account_that_checks_nothing"),
    ("an empty --account checks", "if expect is not None:", "if expect:", "refuses_an_account_that_checks_nothing"),
    ("no abbreviated flags", "help=text, allow_abbrev=False)", "help=text)", "refuses_an_abbreviated_flag"),
    (
        "AWS_REGION is read",
        "chain.session(profile=profile, region=region)",
        "boto3.Session(profile_name=profile, region_name=region)",
        "reads_aws_region",
    ),
    (
        "--region wins",
        "chain.session(profile=profile, region=region)",
        "chain.session(profile=profile)",
        "the_region_flag_wins",
    ),
    ("no empty --region", 'if region == "":', NEVER, "refuses_an_empty_region_flag"),
    ("a Region at all", "if not region:", NEVER, "refuses_without_a_region"),
    (
        "a group the module can have",
        'if not GROUP_PATTERN.fullmatch(group) or group == "default":',
        NEVER,
        "refuses_a_group_the_module_cannot_have",
    ),
    # The module is there and whole.
    (
        "the group exists",
        'return f"schedule group {ctx.group} does not exist"',
        "return None",
        "refuses_when_the_group_is_missing",
    ),
    (
        "the group is active",
        'return None if state == "ACTIVE" else',
        "return None if True else",
        "refuses_when_the_group_is_being_deleted",
    ),
    (
        "the role exists",
        'missing.append(f"role {ctx.role_name} does not exist")',
        "pass",
        "refuses_when_the_role_is_missing",
    ),
    (
        "the role carries the Region",
        'return f"{self.group}-delete-{self.region}"',
        'return f"{self.group}-delete-us-east-1"',
        "the_role_carries_the_region",
    ),
    ("the alarms exist", 'missing.append(f"alarm {name} does not exist")', "pass", "refuses_when_an_alarm_is_missing"),
    (
        "the alarm watches the right thing",
        "        if alarm.get(key) != value\n",
        "        if False\n",
        "refuses_an_alarm_that_watches_the_wrong_thing",
    ),
    (
        "the alarm watches this group",
        '"Dimensions": [{"Name": "ScheduleGroup", "Value": ctx.group}]}',
        '"Dimensions": alarm.get("Dimensions")}',
        "refuses_an_alarm_that_watches_the_wrong_thing",
    ),
    (
        "the alarm has no unit",
        'for key in ("Unit", "ExtendedStatistic", "Metrics")',
        "for key in ()",
        "refuses_an_alarm_that_watches_the_wrong_thing",
    ),
    ("actions turned off", 'if not alarm.get("ActionsEnabled"):', NEVER, "warns_when_an_alarm_notifies_nobody"),
    ("no action", "    if not actions:\n", "    if False:\n", "warns_when_an_alarm_notifies_nobody"),
    (
        "a confirmed subscription",
        'if any(row.get("SubscriptionArn", "").startswith("arn:") for row in rows):',
        "if rows:",
        "warns_when_the_subscription_is_not_confirmed",
    ),
    (
        "a missing topic",
        'if code_of(error) in ("NotFound", "NotFoundException"):',
        NEVER,
        "warns_when_an_alarm_notifies_nobody",
    ),
    (
        "a topic that cannot be read is an error",
        '        raise\n    if any(row.get("SubscriptionArn"',
        '        return None\n    if any(row.get("SubscriptionArn"',
        "verify_does_not_read_an_error_as_a_finding",
    ),
    # The schedule and the tag.
    ("one shot", '"ActionAfterCompletion": "DELETE"', '"ActionAfterCompletion": "NONE"', "schedules_and_reads_back"),
    (
        "the partition",
        'f"arn:{ctx.partition}:scheduler:::aws-sdk:{kind.target}"',
        'f"arn:aws:scheduler:::aws-sdk:{kind.target}"',
        "govcloud_partition_reaches_the_target",
    ),
    ("identifiers in lower case", "return name.lower()", "return name", "identifier_case_does_not_matter"),
    (
        "the schedule records the snapshot",
        "record = expiry_record(kind, resource, run) if resource.created else",
        'record = "" if resource.created else',
        "the_schedule_records_which_snapshot",
    ),
    (
        "the schedule first",
        'ctx.client("scheduler").create_schedule(**request)\n        tag_tried = True\n'
        "        kind.tag(client, resource.arn, value)",
        "tag_tried = True\n        kind.tag(client, resource.arn, value)\n"
        '        ctx.client("scheduler").create_schedule(**request)',
        "schedules_and_reads_back",
    ),
    # Rollback.
    (
        "Ctrl-C is rolled back",
        '    except BaseException as error:\n        try:\n            warn("failed"',
        '    except Exception as error:\n        try:\n            warn("failed"',
        "rolls_back_on_ctrl_c",
    ),
    (
        "a lost schedule is rolled back",
        'steps = [("schedule", schedule_step)] + ',
        "steps = [] + ",
        "rolls_back_a_schedule_whose_reply_was_lost",
    ),
    ("a tried tag is rolled back", "tag_tried = True", "tag_tried = False", "a_tag_whose_reply_was_lost"),
    (
        "the tag is removed",
        "        kind.untag(client, resource.arn, [TAG_KEY])\n",
        "        pass\n",
        "a_tag_whose_reply_was_lost",
    ),
    (
        "only this run's schedule",
        'if found.get("Description") != request["Description"]:',
        NEVER,
        "a_racing_run_keeps_the_first_runs_expiry",
    ),
    (
        "only this run's tag",
        "        if found != value:\n",
        "        if False:\n",
        "rollback_keeps_a_tag_this_run_did_not_write",
    ),
    (
        "a lost reply says to look again",
        "            if lost_reply:\n",
        "            if False:\n",
        "a_lost_reply_with_no_schedule_yet",
    ),
    (
        "rollback says what is left",
        'warn("LEFT", f"the {what} may remain: {type(problem).__name__}: {problem}. Run: {again}")',
        "pass",
        "rollback_that_fails_says_what_is_left",
    ),
    (
        "rollback tries every step",
        "except BaseException as problem:",
        "except Exception as problem:",
        "rollback_tries_every_step_after_ctrl_c",
    ),
    ("a second Ctrl-C waits", "    with interrupts_held():\n", "    if True:\n", "a_second_ctrl_c_waits"),
    (
        "a closed stdout",
        "    except BrokenPipeError:\n",
        "    except ZeroDivisionError:\n",
        "a_closed_stdout_is_pointed_at_devnull",
    ),
    # Read back.
    (
        "the tag is read back",
        "wrong += [] if tag == value else [",
        "wrong += [] if True else [",
        "read_back_that_disagrees",
    ),
    (
        "the schedule is read back",
        'else [f"schedule {title} is not there"]',
        "else []",
        "read_back_finds_no_schedule",
    ),
    (
        "the schedule is compared",
        "wrong += differences(request, schedule) if schedule else",
        "wrong += [] if schedule else",
        "read_back_finds_another_schedule",
    ),
    (
        "the description is compared",
        'if schedule and schedule.get("Description") != request["Description"]:',
        NEVER,
        "read_back_finds_another_schedule",
    ),
    (
        "a failed read back",
        'wrong.append(f"the tag and schedule were made but could not be read back: {error}")',
        "pass",
        "read_back_that_fails_is_an_error",
    ),
    (
        "the undo names where",
        'where = ["--type", kind.key, "--group", group, "--region", ctx.region, "--account", ctx.account]',
        'where = ["--type", kind.key]',
        "schedules_and_reads_back",
    ),
    ("two dates", "if args.when is not None and args.on is not None:", NEVER, "refuses_two_dates"),
    ("the undo names the profile", "if ctx.profile:", NEVER, "the_undo_names_the_profile"),
    ("an empty --profile", 'if profile == "":', NEVER, "refuses_an_empty_profile_flag"),
    (
        "the profile gives the credentials and the Region",
        "chain.session(profile=profile, region=region)",
        "chain.session(region=region)",
        "the_profile_flag_gives_the_credentials_and_the_region",
    ),
    (
        "the undo names AWS_PROFILE",
        "profile = profile or profile_used(session)",
        "profile = profile",
        "the_undo_names_the_profile_from_the_environment",
    ),
    (
        "the undo names no profile that was not used",
        'if os.environ.get("AWS_ACCESS_KEY_ID") or os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE"):',
        NEVER,
        "the_undo_does_not_name_a_profile_that_was_not_used",
    ),
    (
        "the self-test warns before it runs",
        'say("warning", "this makes a real delete call',
        'str("this makes a real delete call',
        "self_test_without_yes_only_prints",
    ),
    ("the next command names the group", "group = group or ctx.group", "group = ctx.group", "cancel_refuses_another"),
    # Cancel.
    (
        "cancel only with --yes",
        'if not args.yes:\n        say("nothing", "was changed. Add --yes to cancel.")',
        'if False:\n        say("nothing", "was changed. Add --yes to cancel.")',
        "cancel_without_yes_only_prints",
    ),
    (
        "cancel checks the group",
        "    if problem := group_problem(ctx):\n        raise Refused(",
        "    if False:\n        raise Refused(",
        "cancel_refuses_when_the_group_is_missing",
    ),
    (
        "cancel only this group's tag",
        "if tag is not None and tag.group != ctx.group:",
        NEVER,
        "cancel_refuses_another_groups_tag",
    ),
    (
        "too late to cancel",
        'if resource is not None and resource.status == "deleting":',
        NEVER,
        "cancel_refuses_a_snapshot_being_deleted",
    ),
    ("nothing to cancel", "return NOTHING", "return DONE", "cancel_removes_both"),
    (
        "cancel takes the schedule first",
        "    for step in steps:\n",
        "    for step in reversed(steps):\n",
        "cancel_removes_both",
    ),
    (
        "cancel removes every spelling",
        "kind.untag(client, resource.arn, resource.tag_keys)",
        "kind.untag(client, resource.arn, [TAG_KEY])",
        "cancel_removes_every_spelling_of_the_key",
    ),
    (
        "cancel reports an error",
        "if kind.not_found(error):\n                continue",
        "if True:\n                continue",
        "cancel_tries_both_when_one_fails",
    ),
    (
        "a missing EBS snapshot is not an error",
        'return code_of(error) == "InvalidSnapshot.NotFound"',
        "return False",
        "ebs_cancel_when_the_snapshot_is_gone",
    ),
    (
        "the EBS tag is written",
        'client.create_tags(Resources=[self._id(arn)], Tags=[{"Key": TAG_KEY, "Value": value}])',
        "pass",
        "ebs_schedules_and_reads_back",
    ),
    (
        "the EBS tag is removed",
        'client.delete_tags(Resources=[self._id(arn)], Tags=[{"Key": key} for key in keys])',
        "pass",
        "ebs_cancel_removes_both",
    ),
    (
        "cancel reads the schedule again",
        "if get_schedule(ctx, title) is not None:\n        problems.append",
        "if False:\n        problems.append",
        "cancel_tries_both_when_one_fails",
    ),
    (
        "the delete won the race",
        "if resource is not None and after is None:",
        NEVER,
        "cancel_when_the_delete_wins_the_race",
    ),
    (
        "the tag stays",
        "if after is not None and after.expiry is not None:",
        NEVER,
        "cancel_reports_a_tag_that_stays",
    ),
    (
        "the delete started",
        'if after is not None and after.status == "deleting":',
        NEVER,
        "cancel_reports_a_delete_that_started",
    ),
    (
        "no schedule is not no expiry",
        '    elif schedule is None:\n        say("removed"',
        '    elif False:\n        say("removed"',
        "cancel_when_the_schedule_is_gone",
    ),
    (
        "look again after the fire time",
        "if fires is not None and fires <= ctx.now:",
        NEVER,
        "cancel_after_the_fire_time_says_to_look_again",
    ),
    # Verify.
    (
        "verify finds an overdue resource",
        "    if tag.when <= ctx.now:\n",
        "    if False:\n",
        "verify_reports_an_overdue",
    ),
    (
        "verify allows the call a few minutes",
        "return when is not None and when <= now < when + GRACE",
        "return when is not None and when <= now",
        "verify_allows_the_call_a_few_minutes",
    ),
    (
        "verify finds a missing schedule",
        '    if schedule is None:\n        return Finding(f"NO SCHEDULE',
        '    if False:\n        return Finding(f"NO SCHEDULE',
        "verify_reports_a_tag_with_no_schedule",
    ),
    (
        "verify finds a missing tag",
        '    if resource.expiry is None:\n        return Finding("NO TAG',
        '    if False:\n        return Finding("NO TAG',
        "verify_reports_a_schedule_with_no_tag",
    ),
    (
        "verify finds a missing snapshot",
        'return Finding("GONE:',
        'return None\n        return Finding("GONE:',
        "verify_reports_a_schedule_for_a_snapshot_that_is_gone",
    ),
    ("verify finds a replaced snapshot", "if made_for != now_is:", NEVER, "verify_reports_a_replaced_snapshot"),
    (
        "verify compares the schedule",
        "wrong = differences(want, schedule)",
        "wrong = []",
        "verify_reports_a_schedule_that_disagrees",
    ),
    (
        "verify wants the record",
        'wrong.append("its description does not record what it was made for")',
        "pass",
        "verify_reports_a_schedule_that_disagrees",
    ),
    (
        "every part of the target",
        'for key, value in want["Target"].items():',
        "for key, value in []:",
        "verify_compares_every_part_of_the_target",
    ),
    (
        "every other field",
        'for key in want.keys() - {"Name", "GroupName", "Description", "Target"}:',
        "for key in []:",
        "verify_compares_the_time_zone",
    ),
    (
        "the schedule's own zone",
        'zone = ZoneInfo(schedule.get("ScheduleExpressionTimezone") or "UTC")',
        "zone = UTC",
        "verify_reads_the_time_in_the_schedules_zone",
    ),
    ("one spelling of the key", "if resource.tag_keys != [TAG_KEY]:", NEVER, "verify_reports_a_tag_key_in_another"),
    (
        "a tag that is not a time",
        "    if tag is None:\n        if role_allows",
        "    if False:\n        if role_allows",
        "verify_reports_a_tag_that_is_not_a_time",
    ),
    (
        "whether the role allows it",
        "if role_allows(resource.expiry, ctx.group):",
        NEVER,
        "verify_reports_a_tag_that_is_not_a_time",
    ),
    (
        "the whole tag is a time",
        'TAG_PATTERN.fullmatch(value or "")',
        'TAG_PATTERN.match(value or "")',
        "verify_reports_a_tag_that_is_not_a_time",
    ),
    (
        "another group's tag",
        '        if schedule is not None:\n            return Finding(f"WRONG GROUP',
        '        if False:\n            return Finding(f"WRONG GROUP',
        "verify_reports_a_tag_for_another_group",
    ),
    ("an orphan tag", "if not groups[tag.group]:", NEVER, "verify_reports_a_tag_whose_group_is_gone"),
    ("another group is not a problem", "problem=False)", "problem=True)", "verify_points_at_another_group"),
    (
        "reserved names are found",
        "    for kind, resource in reserved:\n",
        "    for kind, resource in []:\n",
        "verify_reports_a_reserved_name",
    ),
    (
        "a stuck self-test",
        "None if ctx.now < fires + GRACE else",
        "None if True else",
        "verify_reports_a_stuck_self_test",
    ),
    (
        "only the self-test's own schedule",
        "return not differences(want, pair.schedule)",
        "return True",
        "verify_reports_a_schedule_that_differs_from_the_self_test",
    ),
    (
        "a schedule this tool did not make",
        "if pair.kind is None or title != schedule_name(pair.kind, pair.name):",
        NEVER,
        "verify_reports_a_strange_schedule",
    ),
    ("verify exits non-zero", "return FOUND if bad or missing else DONE", "return DONE", "verify_reports_an_overdue"),
    (
        "verify checks the module",
        "return FOUND if bad or missing else DONE",
        "return FOUND if bad else DONE",
        "verify_reports_missing_setup",
    ),
    (
        "every RDS page",
        'yield from (self._resource(client, raw) for raw in page[f"{self.noun}s"])',
        'yield from (self._resource(client, raw) for raw in page[f"{self.noun}s"])\n            break',
        "verify_reads_every_rds_page",
    ),
    (
        "every EBS page",
        'yield from (self._resource(client, raw) for raw in page["Snapshots"])',
        'yield from (self._resource(client, raw) for raw in page["Snapshots"])\n            break',
        "verify_reads_every_ebs_page",
    ),
    (
        "old records still read",
        "(?:dbi|source)=",
        "source=",
        "verify_reads_a_record_made_before_ebs",
    ),
    (
        "every schedule page",
        'return [row["Name"] for page in pages.paginate(GroupName=ctx.group) for row in page["Schedules"]]',
        'return [row["Name"] for row in ctx.client("scheduler").list_schedules(GroupName=ctx.group)["Schedules"]]',
        "verify_reads_every_schedule_page",
    ),
    # The self-test.
    (
        "self-test only with --yes",
        'if not args.yes:\n        say("nothing", "was changed. Add --yes to run it.")',
        'if False:\n        say("nothing", "was changed. Add --yes to run it.")',
        "self_test_without_yes_only_prints",
    ),
    (
        "the self-test checks the module",
        "    if reasons:\n        raise Refused(*reasons)\n    if alarm_state",
        "    if alarm_state",
        "self_test_refuses_a_broken_setup",
    ),
    (
        "the alarm can still change",
        'if alarm_state(ctx) == "ALARM":\n        raise Refused',
        "if False:\n        raise Refused",
        "self_test_refuses_when_the_alarm_is_already_red",
    ),
    (
        "the self-test finds a real name",
        "if self.get(client, name) is not None:",
        NEVER,
        "self_test_refuses_a_name_that_exists",
    ),
    (
        "the self-test reads CloudTrail first",
        "    self_test_call(ctx, kind, name, start)\n",
        "",
        "self_test_finds_a_missing_permission_before_it_starts",
    ),
    (
        "the self-test has no retries",
        "NO_RETRIES, title, self_test_record(",
        "RETRIES, title, self_test_record(",
        "self_test_passes_on_not_found",
    ),
    (
        "the self-test is three minutes out",
        "timedelta(minutes=3)",
        "timedelta(minutes=30)",
        "self_test_passes_on_not_found",
    ),
    (
        "the self-test needs not found",
        'passed = not missing and seen["call"].removeprefix("Client.").startswith(kind.self_test_error)',
        "passed = not missing",
        "self_test_fails_on_access_denied",
    ),
    (
        "the EBS self-test needs not found",
        'passed = not missing and seen["call"].removeprefix("Client.").startswith(kind.self_test_error)',
        "passed = not missing",
        "ebs_self_test_fails_when_ec2_refuses_the_role",
    ),
    (
        "an EC2 code with Client. in front",
        'seen["call"].removeprefix("Client.").startswith(kind.self_test_error)',
        'seen["call"].startswith(kind.self_test_error)',
        "ebs_self_test_passes_on_not_found",
    ),
    (
        "the self-test skips an ID EC2 rejects",
        "                if self.malformed(error):\n                    continue\n",
        "",
        "the_self_test_uses_an_id_ec2_accepts",
    ),
    (
        "only a malformed snapshot ID is skipped",
        'return code_of(error) == "InvalidSnapshotID.Malformed"',
        "return True",
        "other_ec2_errors_are_not_taken_for_a_missing_id",
    ),
    (
        "only a malformed volume ID is skipped",
        'return code_of(error) == "InvalidParameterValue" and "vol-" in str(error)',
        "return True",
        "other_ec2_errors_are_not_taken_for_a_missing_id",
    ),
    (
        "a malformed ID does not exist",
        "if self.not_found(error) or self.malformed(error):",
        "if self.not_found(error):",
        "an_id_ec2_calls_malformed_does_not_exist",
    ),
    # Volumes.
    (
        "only a detached volume",
        'ready: ClassVar[str] = "available"\n    in_use',
        'ready: ClassVar[str] = "in-use"\n    in_use',
        "refuses_a_volume_in_use",
    ),
    ("only real volume IDs", 'r"vol-(?:[0-9a-f]{8}|[0-9a-f]{17})"', 'r".*"', "refuses_a_volume_id_it_cannot_use"),
    (
        "no volume a service manages",
        'if operator.get("Managed") else "manual"',
        'if False else "manual"',
        "refuses_a_volume_a_service_manages",
    ),
    (
        "the volume is here",
        'return resource.arn.split(":")[3:5] != [region, account]\n\n    def _describe',
        "return False\n\n    def _describe",
        "refuses_a_volume_from_elsewhere",
    ),
    ("the plan warns about a volume", "warnings += kind.warnings(client, resource)", "pass", "warns_that_no_snapshot"),
    (
        "a pending snapshot is no backup",
        'row["State"] == "completed" for',
        "True for",
        "a_snapshot_that_is_not_completed_is_no_backup",
    ),
    (
        "a claim's volume",
        'if claim := resource.tags.get("kubernetes.io/created-for/pvc/name"):',
        "if claim := None:",
        "warns_about_a_volume_a_kubernetes_claim_made",
    ),
    (
        "a volume back in use",
        "if resource.status == pair.kind.in_use:",
        NEVER,
        "verify_reports_a_volume_that_came_back_into_use",
    ),
    (
        "every volume page",
        'for page in pages.paginate(PaginationConfig={"PageSize": 1000}):',
        'for page in list(pages.paginate(PaginationConfig={"PageSize": 1000}))[:1]:',
        "verify_reads_every_volume_page",
    ),
    (
        "the EBS self-test's prefix",
        'EBS_SELF_TEST_PREFIX = "snap-000000000000"',
        'EBS_SELF_TEST_PREFIX = "snap-00000000000"',
        "ebs_self_test_ids_are_reserved_and_real",
    ),
    (
        "the EBS self-test's IDs are full length",
        "self_test_digits: ClassVar[int] = 5",
        "self_test_digits: ClassVar[int] = 4",
        "ebs_self_test_ids_are_reserved_and_real",
    ),
    (
        "the module has no untagged EBS allow",
        "untagged_allow: ClassVar[bool] = False",
        "untagged_allow: ClassVar[bool] = True",
        "cli_and_module_agree",
    ),
    (
        "verify reports only what the role may delete untagged",
        "if kind.untagged_allow and kind.reserved(resource.name):",
        "if kind.reserved(resource.name):",
        "verify_does_not_report_an_ebs_id_in_the_self_test_range",
    ),
    (
        "the EBS plan says what the self-test does not prove",
        "    if kind.self_test_limit:\n",
        "    if False:\n",
        "ebs_self_test_passes_on_not_found",
    ),
    (
        "the EBS self-test says what it does not prove",
        "if passed and kind.self_test_limit:",
        "if False:",
        "ebs_self_test_passes_on_not_found",
    ),
    (
        "the self-test needs the alarm",
        'SELF_TEST_SIGNS = ("schedule", "alarm", "call")',
        'SELF_TEST_SIGNS = ("schedule", "call")',
        "self_test_needs_the_alarm",
    ),
    (
        "the self-test needs its own event",
        'if name in row["CloudTrailEvent"]:',
        "if True:",
        "self_test_needs_its_own_event",
    ),
    (
        "every CloudTrail page",
        '    for page in pages:\n        for row in page["Events"]:',
        '    for page in list(pages)[:1]:\n        for row in page["Events"]:',
        "self_test_reads_every_cloudtrail_page",
    ),
    ("the self-test sees it before gone", 'elif "created" in seen:', "else:", "self_test_does_not_take_an_unreadable"),
    (
        "the self-test cleans up",
        '            delete_schedule(ctx, title)\n            say("removed"',
        '            say("removed"',
        "self_test_removes_a_schedule_that_never_fired",
    ),
    # Names and exit codes.
    ("names stay unique", 'return f"{slug}-{digest}"', "return slug", "schedule_names_are_unique"),
    ("the type is in the digest", 'f"{kind.key}\\n{name}"', 'f"{name}"', "schedule_names_are_unique"),
    ("names stay short", "[: 64 - 17]", "", "schedule_names_are_legal"),
    (
        "an unexpected error is exit 2",
        "    except Exception as error:  # noqa: BLE001",
        "    except ZeroDivisionError as error:  # noqa: BLE001",
        "an_unexpected_error_is_not_exit_1",
    ),
    ("expired credentials", 'expired = "expired" in code_of(error).lower()', "expired = False", "refuses_expired"),
]

# The same for the module. The test named must be among the runs that fail.
TERRAFORM = [
    (
        "the role needs the tag",
        """        Resource = "${type.arn}*"
        Condition = {
          StringLike = { "aws:ResourceTag/${local.tag_key}" = local.tag_pattern }
        }
""",
        """        Resource = "${type.arn}*"
""",
        "real_deletes_need_the_tag",
    ),
    ("the tag is a time", '"${var.name}@????-??-??T??:??:??Z"', '"${var.name}@*"', "real_deletes_need_the_tag"),
    ("the tag names the group", '"${var.name}@????', '"expire-once@????', "each_group_needs_its_own_tag"),
    (
        "the self-test name is narrow",
        "${type.arn}${type.selftest}",
        "${type.arn}*",
        "the_only_untagged_allow_is_the_self_test_name",
    ),
    (
        "the RDS self-test range",
        'selftest = "${local.selftest_prefix}*"',
        'selftest = "*"',
        "the_only_untagged_allow_is_the_self_test_name",
    ),
    (
        "no untagged EBS allow",
        'arn    = "arn:${local.partition}:ec2:${local.region}::snapshot/"',
        'arn    = "arn:${local.partition}:ec2:${local.region}::snapshot/"\n      selftest = "snap-000000000000?????"',
        "the_only_untagged_allow_is_the_self_test_name",
    ),
    ("system snapshots are denied", 'Effect   = "Deny"', 'Effect   = "Allow"', "system_snapshots_are_denied"),
    (
        "every system snapshot",
        'System = { name = "*:*" }',
        'System = { name = "rds:*" }',
        "system_snapshots_are_denied",
    ),
    (
        "DLM snapshots are denied",
        'tag = "aws:dlm:lifecycle-policy-id"',
        'tag = "aws:dlm:other"',
        "dlm_and_backup_snapshots_are_denied",
    ),
    (
        "Backup snapshots are denied",
        'tag = "aws:backup:source-resource"',
        'tag = "aws:backup:other"',
        "dlm_and_backup_snapshots_are_denied",
    ),
    (
        "a deny rule keeps its tag",
        'compact([try(rule.tag, "")])',
        "compact([])",
        "dlm_and_backup_snapshots_are_denied",
    ),
    (
        "the deny needs the tag there",
        '"aws:ResourceTag/${key}" = "false"',
        '"aws:ResourceTag/${key}" = "true"',
        "dlm_and_backup_snapshots_are_denied",
    ),
    (
        "one action",
        '        Sid      = "DeleteTagged${type.sid}"\n        Effect   = "Allow"\n        Action   = type.action',
        '        Sid      = "DeleteTagged${type.sid}"\n        Effect   = "Allow"\n        Action   = "rds:*"',
        "the_role_has_one_action",
    ),
    (
        "no other IAM resource",
        'resource "aws_iam_role_policy" "delete" {',
        'resource "aws_iam_role_policy_attachment" "extra" {\n  role       = aws_iam_role.delete.name\n'
        '  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"\n}\n\n'
        'resource "aws_iam_role_policy" "delete" {',
        "the_role_has_one_action",
    ),
    ("the policy is on the role", "role   = aws_iam_role.delete.id", 'role   = "other"', "the_policy_is_on_the_role"),
    (
        "trust names the group",
        '          "aws:SourceArn"     = "arn:${local.partition}:scheduler',
        '          "aws:Other"         = "arn:${local.partition}:scheduler',
        "only_the_group_can_use_the_role",
    ),
    (
        "trust names the account",
        '          "aws:SourceAccount" = local.account\n',
        "",
        "only_the_group_can_use_the_role",
    ),
    (
        "dropped calls alarm",
        '    InvocationDroppedCount    = "EventBridge',
        '    Other                     = "EventBridge',
        "an_alarm_on_each_way_to_fail",
    ),
    (
        "no data clears the alarm",
        'treat_missing_data = "notBreaching"',
        'treat_missing_data = "ignore"',
        "an_alarm_on_each_way_to_fail",
    ),
    ("five-minute periods", "period             = 300", "period             = 60", "an_alarm_on_each_way_to_fail"),
    (
        "the alarm watches the group",
        "dimensions          = { ScheduleGroup = var.name }",
        'dimensions          = { ScheduleGroup = "other" }',
        "an_alarm_on_each_way_to_fail",
    ),
    (
        "the alarm's actions are on",
        "  alarm_actions = local.topic_arns\n  tags",
        "  alarm_actions = local.topic_arns\n  actions_enabled = false\n  tags",
        "an_alarm_on_each_way_to_fail",
    ),
    (
        "no OK notification",
        "  alarm_actions = local.topic_arns\n",
        "  alarm_actions = local.topic_arns\n  ok_actions    = local.topic_arns\n",
        "an_alarm_on_each_way_to_fail",
    ),
    ("the alarms notify", "alarm_actions = local.topic_arns", "alarm_actions = []", "the_created_topic"),
    (
        "only these alarms publish",
        '"aws:SourceArn" = "arn:${local.partition}:cloudwatch:',
        '"aws:Other" = "arn:${local.partition}:cloudwatch:',
        "the_created_topic",
    ),
    (
        "an unknown topic plans",
        "count = var.create_alarm_topic ? 1 : 0\n\n  name",
        'count = contains(var.alarm_topic_arns, "other") ? 0 : 1\n\n  name',
        "your_own_topic_made_in_the_same_apply",
    ),
    (
        "partition-aware",
        'arn:${local.partition}:rds:${local.region}:${local.account}:snapshot:"\n\n',
        'arn:aws:rds:${local.region}:${local.account}:snapshot:"\n\n',
        "govcloud_arns",
    ),
    (
        "partition-aware for EBS",
        'arn:${local.partition}:ec2:${local.region}::snapshot/"\n\n',
        'arn:aws:ec2:${local.region}::snapshot/"\n\n',
        "govcloud_arns",
    ),
    (
        "partition-aware for volumes",
        'arn:${local.partition}:ec2:${local.region}:${local.account}:volume/"\n',
        'arn:aws:ec2:${local.region}:${local.account}:volume/"\n',
        "govcloud_arns",
    ),
    (
        "the operator tags only snapshots and volumes",
        '          "arn:${local.partition}:ec2:${local.region}:${local.account}:volume/*",\n',
        '          "*",\n',
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    (
        "PassRole is for Scheduler",
        '        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }\n',
        "",
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    (
        "the operator has one tag",
        '    "ForAllValues:StringEqualsIgnoreCase" = { "aws:TagKeys" = [local.tag_key] }\n',
        "",
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    (
        "the operator names a tag",
        '    Null                                  = { "aws:TagKeys" = "false" }\n',
        "",
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    (
        "in any spelling",
        '"ForAllValues:StringEqualsIgnoreCase"',
        '"ForAllValues:StringEquals"',
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    (
        "the operator reads the topics",
        'Action   = "sns:ListSubscriptionsByTopic"',
        'Action   = "sns:*"',
        "the_operator_cannot_do_more_than_the_cli_does",
    ),
    ("no topic, no topic read", "length(local.topic_arns) == 0 ? [] : [{", "false ? [] : [{", "no_topic"),
    (
        "not the default group",
        'condition     = var.name != "default"',
        "condition     = var.name != null",
        "rejects_the_default_group",
    ),
]


def mutate(text: str, name: str, old: str, new: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"{name}: the guard's text is in the source {count} times, not once, so this proof is stale")
    return text.replace(old, new)


def run(command: list[str], **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, env=os.environ | env, cwd=ROOT, check=False)


def outcome(done: subprocess.CompletedProcess, failed: bool) -> str:
    if failed:
        return "caught"
    # Anything but a clean pass means the test did not run, which proves nothing either way.
    return "SURVIVED" if done.returncode == 0 else f"DID NOT RUN\n{done.stdout}{done.stderr}"


def try_cli(work: Path, number: int, name: str, old: str, new: str, test: str) -> str:
    script = work / f"cli-{number}"
    script.write_text(mutate((ROOT / "expire-once").read_text(), name, old, new))
    command = [sys.executable, "-m", "pytest", str(TESTS), "-q", "-p", "no:cacheprovider", "--rootdir", str(ROOT)]
    done = run([*command, "-k", f"test_{test}"], EXPIRE_ONCE_SCRIPT=str(script))
    return outcome(done, done.returncode == 1 and f"FAILED {TESTS}::test_{test}" in done.stdout)


def module_files(name: str, old: str) -> list[Path]:
    found = [path for path in MODULE.glob("*.tf") if old in path.read_text()]
    if len(found) != 1:
        raise SystemExit(f"{name}: the guard's text is in {len(found)} module files, not one, so this proof is stale")
    return found


def try_terraform(work: Path, number: int, name: str, old: str, new: str, test: str) -> str:
    copy = work / f"terraform-{number}"
    shutil.copytree(MODULE, copy, ignore=shutil.ignore_patterns(".terraform"))
    for path in module_files(name, old):
        target = copy / path.name
        target.write_text(mutate(target.read_text(), name, old, new))
    terraform = shutil.which("terraform") or sys.exit("terraform is not on the PATH")
    done = run([terraform, f"-chdir={copy}", "test", "-no-color"], TF_DATA_DIR=str(MODULE / ".terraform"))
    return outcome(done, done.returncode == 1 and f'run "{test}"... fail' in done.stdout)


def check() -> int:
    source, stale = (ROOT / "expire-once").read_text(), []
    for name, old, new, _ in CLI:
        try:
            mutate(source, name, old, new)
        except SystemExit as problem:
            stale.append(str(problem))
    for name, old, new, _ in TERRAFORM:
        try:
            for path in module_files(name, old):
                mutate(path.read_text(), name, old, new)
        except SystemExit as problem:
            stale.append(f"terraform: {problem}")
    if stale:
        raise SystemExit("\n".join(stale))
    print(f"{len(CLI)} CLI guards and {len(TERRAFORM)} module guards are each in the source once")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--check"]:
        return check()
    check()
    (ROOT / "build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "build") as made, ThreadPoolExecutor(6) as pool:
        work = Path(made)
        jobs = [(row, try_cli, number) for number, row in enumerate(CLI)]
        jobs += [(row, try_terraform, number) for number, row in enumerate(TERRAFORM)]
        results = [(row, pool.submit(job, work, number, *row)) for row, job, number in jobs]
        bad = 0
        for (name, _, _, test), result in results:
            found = result.result()
            bad += found != "caught"
            first, _, rest = found.partition("\n")
            print(f"{first:<12} {name}: {test}", *rest.splitlines(), sep="\n    ", flush=True)
    print(f"{len(jobs)} guards removed one at a time, {len(jobs) - bad} caught, {bad} not")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
