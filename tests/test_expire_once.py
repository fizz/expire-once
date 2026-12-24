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
"""Offline tests: moto stands in for AWS, and any real connection is an error.

uv run tests/test_expire_once.py
"""

import contextlib
import dataclasses
import importlib.util
import json
import os
import re
import signal
import socket
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from importlib.machinery import SourceFileLoader
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError, UnauthorizedSSOTokenError
from botocore.stub import ANY, Stubber
from moto import mock_aws
from moto.backends import get_backend
from moto.ec2.models import amis as moto_amis

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(os.environ.get("EXPIRE_ONCE_SCRIPT", ROOT / "expire-once"))

ACCOUNT = "123456789012"  # moto's account
REGION = "us-east-1"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
WHEN = "2026-04-01T18:00"
FIRES = datetime(2026, 4, 1, 18, 0, tzinfo=UTC)
EXPIRY = "expire-once@2026-04-01T18:00:00Z"
SNAP = "app-db-final"
READS = ("Describe", "Get", "List", "Lookup")
UNDO = f"expire-once cancel {SNAP} --type rds-snapshot --group expire-once --region {REGION} --account {ACCOUNT} --yes"


def load_cli():
    loader = SourceFileLoader("expire_once", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("expire_once", loader))
    sys.modules["expire_once"] = module
    loader.exec_module(module)
    return module


cli = load_cli()


class World:
    """A moto account with the module applied, and a record of every call the CLI makes."""

    def __init__(self):
        self.calls, self.before, self.after, self.stubs, self.hooks = [], {}, {}, {}, {}
        self.params, self.volume, self.volume_fields = [], None, {}
        self.rds = boto3.client("rds", REGION)
        self.ec2 = boto3.client("ec2", REGION)
        self.scheduler = boto3.client("scheduler", REGION)
        self.cloudwatch = boto3.client("cloudwatch", REGION)
        self.iam = boto3.client("iam", REGION)
        self.sns = boto3.client("sns", REGION)
        self.topic = self.sns.create_topic(Name="expire-once-alarms")["TopicArn"]
        self.sns.subscribe(TopicArn=self.topic, Protocol="email", Endpoint="oncall@example.com")  # moto confirms it
        self.module("expire-once")
        self.instance(self.rds)
        self.snapshot(SNAP)

    def module(self, group, region=REGION):
        boto3.client("scheduler", region).create_schedule_group(Name=group)
        boto3.client("iam", region).create_role(RoleName=f"{group}-delete-{region}", AssumeRolePolicyDocument="{}")
        for metric in cli.ALARM_METRICS:
            self.alarm(metric, group=group, region=region)

    def alarm(self, metric, group="expire-once", region=REGION, **changes):
        """The alarm as the module makes it, with `changes` on top."""
        fields = {
            "AlarmName": f"{group}-{metric}",
            "Namespace": "AWS/Scheduler",
            "MetricName": metric,
            "Dimensions": [{"Name": "ScheduleGroup", "Value": group}],
            "Statistic": "Sum",
            "Period": 300,
            "EvaluationPeriods": 1,
            "Threshold": 0,
            "ComparisonOperator": "GreaterThanThreshold",
            "TreatMissingData": "notBreaching",
            "ActionsEnabled": True,
            "AlarmActions": [self.topic],
        }
        boto3.client("cloudwatch", region).put_metric_alarm(**(fields | changes))

    @staticmethod
    def instance(client):
        client.create_db_instance(
            DBInstanceIdentifier="app-db",
            DBInstanceClass="db.t4g.micro",
            Engine="postgres",
            AllocatedStorage=20,
            MasterUsername="owner",
            MasterUserPassword="not-a-secret",
        )

    def snapshot(self, name, tags=None, client=None):
        rows = [{"Key": key, "Value": value} for key, value in (tags or {}).items()]
        (client or self.rds).create_db_snapshot(DBSnapshotIdentifier=name, DBInstanceIdentifier="app-db", Tags=rows)

    def raw(self, name=SNAP):
        return get_backend("rds")[ACCOUNT][REGION].database_snapshots[name]

    def described(self, name=SNAP):
        return self.rds.describe_db_snapshots(DBSnapshotIdentifier=name)["DBSnapshots"][0]

    def tags(self, name=SNAP):
        return {row["Key"]: row["Value"] for row in self.described(name)["TagList"]}

    def tag(self, name=SNAP):
        return self.tags(name).get("expire-once")

    def set_tag(self, value, name=SNAP, key="expire-once"):
        self.rds.add_tags_to_resource(ResourceName=self.raw(name).db_snapshot_arn, Tags=[{"Key": key, "Value": value}])

    def drop_tag(self, name=SNAP):
        self.rds.remove_tags_from_resource(ResourceName=self.raw(name).db_snapshot_arn, TagKeys=["expire-once"])

    def ebs_snapshot(self, tags=None):
        """A completed EBS snapshot of one 8 GiB volume, which every EBS snapshot here shares."""
        if self.volume is None:
            self.volume = self.ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=8)["VolumeId"]
        rows = [{"Key": key, "Value": value} for key, value in (tags or {}).items()]
        spec = [{"ResourceType": "snapshot", "Tags": rows}] if rows else []
        return self.ec2.create_snapshot(VolumeId=self.volume, TagSpecifications=spec)["SnapshotId"]

    @staticmethod
    def ebs_raw(snap):
        return get_backend("ec2")[ACCOUNT][REGION].snapshots[snap]

    def ebs_rename(self, snap, new):
        """Give a snapshot an ID EC2 would pick only by chance. Only for a snapshot with no tags."""
        snapshots = get_backend("ec2")[ACCOUNT][REGION].snapshots
        snapshots[new] = snapshots.pop(snap)
        snapshots[new].id = new
        return new

    def ebs_tags(self, snap):
        (row,) = self.ec2.describe_snapshots(SnapshotIds=[snap])["Snapshots"]
        return {tag["Key"]: tag["Value"] for tag in row.get("Tags", [])}

    def ebs_volume(self, tags=None):
        rows = [{"Key": key, "Value": value} for key, value in (tags or {}).items()]
        spec = [{"ResourceType": "volume", "Tags": rows}] if rows else []
        return self.ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=8, TagSpecifications=spec)["VolumeId"]

    def real_volume(self, row):
        """EC2 returns these three for every volume, and moto 5.2.6 returns none of them."""
        row["VolumeArn"] = f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/{row['VolumeId']}"
        row["OwnerId"] = ACCOUNT
        row["Operator"] = {"Managed": False}
        row.update(self.volume_fields)

    def volume_tags(self, volume):
        (row,) = self.ec2.describe_volumes(VolumeIds=[volume])["Volumes"]
        return {tag["Key"]: tag["Value"] for tag in row.get("Tags", [])}

    def attach(self, volume):
        image = self.ec2.register_image(Name="app", RootDeviceName="/dev/xvda")["ImageId"]
        zone = {"AvailabilityZone": f"{REGION}a"}
        made = self.ec2.run_instances(ImageId=image, MinCount=1, MaxCount=1, Placement=zone)
        instance = made["Instances"][0]["InstanceId"]
        self.ec2.attach_volume(VolumeId=volume, InstanceId=instance, Device="/dev/xvdf")

    def schedules(self, group="expire-once"):
        pages = self.scheduler.get_paginator("list_schedules").paginate(GroupName=group)
        names = [row["Name"] for page in pages for row in page["Schedules"]]
        return [self.scheduler.get_schedule(Name=name, GroupName=group) for name in names]

    def replace_schedule(self, made, **changes):
        self.scheduler.delete_schedule(Name=made["Name"], GroupName=made["GroupName"])
        keep = ("Name", "GroupName", "Description", "ScheduleExpression", "ScheduleExpressionTimezone")
        keep += ("FlexibleTimeWindow", "ActionAfterCompletion", "State", "Target")
        self.scheduler.create_schedule(**({key: made[key] for key in keep if key in made} | changes))

    def writes(self):
        return [call for call in self.calls if not call.startswith(READS)]

    def watch(self, client):
        def record(model, params, **_):
            self.calls.append(model.name)
            self.params.append((model.name, dict(params)))
            if hook := self.hooks.pop(model.name, None):
                hook()
            if model.name in self.before:
                raise self.before[model.name]

        def finish(model, parsed, **_):
            if model.name in self.after:
                raise self.after[model.name]
            if model.name == "DescribeVolumes":
                for row in parsed.get("Volumes", []):
                    self.real_volume(row)

        client.meta.events.register("provide-client-params.*.*", record)
        client.meta.events.register("after-call.*.*", finish)
        return client

    def run(self, *argv, now=NOW):
        return cli.main(list(argv), now=now)

    def expire(self, *extra, name=SNAP, on=WHEN, now=NOW, kind="rds-snapshot"):
        return self.run(kind, name, on, *extra, now=now)


def aws_error(code, operation="Op"):
    return ClientError({"Error": {"Code": code, "Message": f"{code} from the test"}}, operation)


def lost_reply():
    return ReadTimeoutError(endpoint_url="https://service.test")


@pytest.fixture
def world(monkeypatch):
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("MOTO_EC2_LOAD_DEFAULT_AMIS", "false")
    real_filter = moto_amis.Ami.get_filter_value

    def image_filter(self, filter_name, method_name=None):
        """EC2 has this filter and moto 5.2.6 does not."""
        if filter_name == "block-device-mapping.snapshot-id":
            return [row["Ebs"]["SnapshotId"] for row in self.block_device_mappings if "Ebs" in row]
        return real_filter(self, filter_name, method_name)

    monkeypatch.setattr(moto_amis.Ami, "get_filter_value", image_filter)

    def no_network(*args):
        raise AssertionError(f"a test tried to connect to {args[1:]}")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    with mock_aws():
        made = World()
        real = cli.Context.client

        def client(self, service):
            if service in made.stubs:
                return made.stubs[service]
            fresh = service not in self._clients
            found = real(self, service)
            return made.watch(found) if fresh else found

        monkeypatch.setattr(cli.Context, "client", client)
        yield made


@pytest.fixture
def refused(world, capsys):
    """Run, and check that it refused for this reason and changed nothing."""

    def check(reason, *extra, **kwargs):
        before = len(world.schedules()) if "expire-once" in group_names(world) else 0
        assert world.expire("--yes", *extra, **kwargs) == cli.REFUSED
        shown = capsys.readouterr().err
        assert re.search(rf"^refused: .*{reason}", shown, re.M), shown
        assert world.writes() == []
        assert (len(world.schedules()) if "expire-once" in group_names(world) else 0) == before

    return check


def group_names(world):
    return [row["Name"] for row in world.scheduler.list_schedule_groups()["ScheduleGroups"]]


# ------------------------------------------------------------------ scheduling


def test_schedules_and_reads_back(world, capsys):
    assert world.expire("--yes") == cli.DONE
    assert world.tag() == EXPIRY
    (made,) = world.schedules()
    assert made["ScheduleExpression"] == "at(2026-04-01T18:00:00)"
    assert made["ScheduleExpressionTimezone"] == "UTC"
    assert made["ActionAfterCompletion"] == "DELETE"
    assert made["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert made["State"] == "ENABLED"
    assert made["Target"] == {
        "Arn": "arn:aws:scheduler:::aws-sdk:rds:deleteDBSnapshot",
        "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}",
        "Input": json.dumps({"DbSnapshotIdentifier": SNAP}),
        "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
    }
    # The schedule first: its name is the lock a second run stops at.
    assert world.writes() == ["CreateSchedule", "AddTagsToResource"]
    shown = capsys.readouterr().out
    assert f"read back tag expire-once={EXPIRY}" in shown
    assert "read back schedule" in shown
    assert f"undo      {UNDO}" in shown


def test_the_schedule_records_which_snapshot(world):
    world.expire("--yes")
    (made,) = world.schedules()
    record = cli.EXPIRY_RECORD.fullmatch(made["Description"])
    assert record[1] == "rds-snapshot"
    assert record[2] == cli.stamp(world.described()["SnapshotCreateTime"])
    assert record[3] == world.described()["DbiResourceId"]
    assert f" source={record[3]} " in made["Description"]


def test_verify_reads_a_record_made_before_ebs(world):
    """Schedules made before EBS was a type say dbi= where new ones say source=."""
    world.expire("--yes")
    made = world.schedules()[0]
    world.replace_schedule(made, Description=made["Description"].replace(" source=", " dbi="))
    assert world.run("verify") == cli.DONE
    world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
    world.snapshot(SNAP, {"expire-once": EXPIRY})
    assert world.run("verify") == cli.FOUND  # REPLACED still reads the old record


def test_without_yes_it_only_prints(world, capsys):
    assert world.expire("--tz", "America/Chicago", on="2026-04-01T13:00") == cli.PLAN_ONLY
    shown = capsys.readouterr().out
    for part in (ACCOUNT, REGION, SNAP, "20 GiB", "days", "2026-04-01 13:00 America/Chicago", "2026-04-01 18:00 UTC"):
        assert part in shown
    assert "retries   3 within 60 minutes" in shown
    assert world.writes() == []
    assert world.tag() is None and world.schedules() == []


def test_identifier_case_does_not_matter(world):
    assert world.expire("--yes", name=SNAP.upper()) == cli.DONE
    assert json.loads(world.schedules()[0]["Target"]["Input"]) == {"DbSnapshotIdentifier": SNAP}
    assert world.run("cancel", SNAP.title(), "--yes") == cli.DONE
    assert world.schedules() == []


def test_govcloud_partition_reaches_the_target(world, monkeypatch):
    real = cli.Context.build.__func__

    def build(cls, *args):
        ctx = real(cls, *args)
        ctx.partition = "aws-us-gov"
        return ctx

    monkeypatch.setattr(cli.Context, "build", classmethod(build))
    assert world.expire("--yes") == cli.DONE
    assert world.schedules()[0]["Target"]["Arn"] == "arn:aws-us-gov:scheduler:::aws-sdk:rds:deleteDBSnapshot"


def test_the_role_carries_the_region(world):
    west = boto3.client("rds", "us-west-2")
    world.module("expire-once", region="us-west-2")
    world.instance(west)
    world.snapshot(SNAP, client=west)
    assert world.expire("--yes", "--region", "us-west-2") == cli.DONE
    (made,) = boto3.client("scheduler", "us-west-2").list_schedules(GroupName="expire-once")["Schedules"]
    found = boto3.client("scheduler", "us-west-2").get_schedule(Name=made["Name"], GroupName="expire-once")
    assert found["Target"]["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-us-west-2"
    assert world.tag() is None and world.schedules() == []


# -------------------------------------------------------------------- refusals


@pytest.mark.parametrize("kind", ["automated", "awsbackup", "shared", "public", "new-kind"])
def test_refuses_a_snapshot_that_is_not_manual(refused, monkeypatch, kind):
    patch_raw(monkeypatch, SnapshotType=kind)
    refused(f"it is {kind}, not manual")


def patch_raw(monkeypatch, of=cli.RdsSnapshotType, **changes):
    """Change what the describe call says, which moto cannot always be told to say."""
    real = of._resource
    monkeypatch.setattr(of, "_resource", lambda self, client, raw: real(self, client, raw | changes))


def patch_resource(monkeypatch, of, **fields):
    """Change what the CLI makes of the describe call, for a field the call does not have."""
    real = of._resource
    monkeypatch.setattr(
        of, "_resource", lambda self, client, raw: dataclasses.replace(real(self, client, raw), **fields)
    )


@pytest.mark.parametrize("status", ["creating", "deleting", "failed"])
def test_refuses_a_snapshot_that_is_not_available(world, refused, status):
    world.raw().status = status
    refused(f"its status is {status}")


def test_refuses_a_snapshot_with_no_creation_time(refused, monkeypatch):
    patch_raw(monkeypatch, SnapshotCreateTime=None)
    refused("no creation time")


def test_refuses_a_shared_snapshot(world, refused):
    share(world, "444455556666")
    refused("it is shared with another account")


def test_refuses_a_public_snapshot(world, refused):
    share(world, "all")
    refused("it is public")


def share(world, value):
    world.rds.modify_db_snapshot_attribute(DBSnapshotIdentifier=SNAP, AttributeName="restore", ValuesToAdd=[value])


def test_refuses_a_past_time(refused):
    refused("is in the past", on="2026-03-02T11:59")


def test_refuses_a_too_near_time(world, refused):
    refused("less than 15 minutes away", on="2026-03-02T12:14")
    assert world.expire(on="2026-03-02T12:15") == cli.PLAN_ONLY


def test_refuses_a_time_too_far_away(world, refused):
    refused("more than 400 days away", on="2207-01-15")
    refused("more than 400 days away", on="2027-04-06T12:01Z")
    assert world.expire(on="2027-04-06T11:59Z") == cli.PLAN_ONLY


@pytest.mark.parametrize(
    "text",
    [
        "soon",
        "2026-13-01",
        "2026-04-31",
        "2026-04-01T18:00:30",  # seconds
        "2026-04-01 18:00",  # a space
        "20270115",
        "2027-W02-5",
        "2027W025",
        "2027-01-15-06:00",  # an offset with no time
        "2027-01-15+06:00",
        "2027-01-15x18:00",
        "2026-04-01T18",
        "2026-04-01T18:00+0600",
        "２０２６-04-01",
    ],
)
def test_refuses_a_date_it_cannot_read(refused, text):
    refused("cannot read", on=text)


def test_refuses_a_date_out_of_range(refused):
    refused("out of range", "--tz", "America/Chicago", on="9999-12-31T23:00")


def test_the_lead_check_cannot_overflow(refused):
    """now + 15 minutes can pass the last date Python holds; the gap between two dates cannot."""
    refused("less than 15 minutes away", on="9999-12-31T23:55Z", now=datetime(9999, 12, 31, 23, 50, tzinfo=UTC))


def test_the_limit_check_cannot_overflow(world, capsys):
    """The same for now + 400 days, which passes it for any now in the last 400 days Python holds."""
    assert world.expire(on="9999-12-31T23:55Z", now=datetime(9999, 6, 1, tzinfo=UTC)) == cli.PLAN_ONLY
    assert "unexpected" not in capsys.readouterr().err


@pytest.mark.parametrize("zone", ["Mars/Olympus", "../etc/passwd", "America", ""])
def test_refuses_an_unknown_zone(refused, zone):
    refused("unknown time zone", "--tz", zone)


def test_refuses_a_time_the_clocks_skip(refused):
    refused("the clocks skip it", "--tz", "America/Chicago", on="2026-03-08T02:30")


def test_refuses_a_time_that_happens_twice_and_names_both(world, refused):
    refused(
        "happens twice in America/Chicago: give 2026-11-01T01:30-05:00 for the first or 2026-11-01T01:30-06:00",
        "--tz",
        "America/Chicago",
        on="2026-11-01T01:30",
    )
    first = cli.parse_when("2026-11-01T01:30-05:00", "America/Chicago", NOW)
    second = cli.parse_when("2026-11-01T01:30-06:00", "America/Chicago", NOW)
    assert second - first == timedelta(hours=1)
    assert f"{first:%H:%M}" == "06:30"


def test_refuses_a_resource_with_a_schedule(world, refused):
    assert world.expire("--yes") == cli.DONE
    world.drop_tag()
    world.calls.clear()
    refused("already exists")


def test_refuses_a_resource_with_a_tag(world, refused):
    world.snapshot("tagged", {"expire-once": EXPIRY})
    refused("already has the tag", name="tagged")
    assert world.tag("tagged") == EXPIRY


def test_refuses_a_tag_under_another_spelling(world, refused):
    world.snapshot("tagged", {"Expire-Once": EXPIRY})
    refused(f"already has the tag Expire-Once={EXPIRY}", name="tagged")


def test_refuses_the_wrong_account(refused):
    refused(f"for account {ACCOUNT}, not 999988887777", "--account", "999988887777")


def test_refuses_the_wrong_region(refused):
    refused("the Region is us-east-1, not us-gov-east-1", "--account", f"{ACCOUNT}/us-gov-east-1")


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("", "does not start with a 12-digit account ID"),
        (" ", "does not start with a 12-digit account ID"),
        ("/us-east-1", "does not start with a 12-digit account ID"),
        ("12345678901", "does not start with a 12-digit account ID"),
        (f"{ACCOUNT}/", "has a slash and no Region after it"),
    ],
)
def test_refuses_an_account_that_checks_nothing(refused, value, reason):
    refused(reason, "--account", value)


def test_accepts_the_right_account_and_region(world):
    assert world.expire("--account", f"{ACCOUNT}/{REGION}") == cli.PLAN_ONLY


@pytest.fixture
def profiles(world, monkeypatch, tmp_path):
    """Two profiles with their own keys and Regions, next to the credentials in the environment."""
    config = tmp_path / "config"
    config.write_text(
        "[profile east]\nregion = us-east-1\naws_access_key_id = key-east\naws_secret_access_key = testing\n"
        "[profile west]\nregion = us-west-2\naws_access_key_id = key-west\naws_secret_access_key = testing\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    return world


def test_the_profile_flag_gives_the_credentials_and_the_region(profiles, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "east")
    ctx = cli.Context.build("expire-once", None, None, NOW, "west")
    assert ctx.region == "us-west-2"
    assert ctx.session.get_credentials().access_key == "key-west"


def test_the_region_flag_wins_over_the_profile(profiles):
    ctx = cli.Context.build("expire-once", "us-east-1", None, NOW, "west")
    assert ctx.region == "us-east-1"
    assert ctx.session.get_credentials().access_key == "key-west"


def test_aws_region_wins_over_the_profile_and_says_so(profiles, monkeypatch, caplog):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    ctx = cli.Context.build("expire-once", None, None, NOW, "west")
    assert ctx.region == "us-east-1"
    assert ctx.session.get_credentials().access_key == "key-west"
    assert "profile west is set to us-west-2, but AWS_REGION=us-east-1 wins" in caplog.text


def test_aws_profile_gives_the_credentials_and_the_region(profiles, monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.setenv("AWS_PROFILE", "west")
    monkeypatch.setenv("AWS_DEFAULT_PROFILE", "east")
    ctx = cli.Context.build("expire-once", None, None, NOW)
    assert ctx.region == "us-west-2"
    assert ctx.session.get_credentials().access_key == "key-west"


def test_the_undo_names_the_profile_from_the_environment(profiles, monkeypatch, capsys):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.setenv("AWS_PROFILE", "east")
    assert profiles.expire("--yes") == cli.DONE
    assert UNDO.replace(" --yes", " --profile east --yes") in capsys.readouterr().out


@pytest.mark.parametrize("name", ["AWS_ACCESS_KEY_ID", "AWS_WEB_IDENTITY_TOKEN_FILE"])
def test_the_undo_does_not_name_a_profile_that_was_not_used(profiles, monkeypatch, name):
    """Credentials in the environment win over AWS_PROFILE, so the profile can be another account."""
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.setenv(name, "set")
    monkeypatch.setenv("AWS_PROFILE", "east")
    assert cli.profile_used(cli.chain.session()) is None


def test_the_undo_names_the_profile(profiles, capsys):
    assert profiles.expire("--yes", "--profile", "east") == cli.DONE
    assert UNDO.replace(" --yes", " --profile east --yes") in capsys.readouterr().out


def test_the_undo_works_as_printed(profiles, capsys):
    assert profiles.expire("--yes", "--profile", "east") == cli.DONE
    undo = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("undo"))
    assert profiles.run(*undo.split()[2:]) == cli.DONE
    assert profiles.tag() is None and profiles.schedules() == []


def test_refuses_an_empty_profile_flag(refused):
    refused("--profile is empty", "--profile", "")


def test_a_profile_that_does_not_exist_stops_the_run(world, capsys):
    assert world.expire("--yes", "--profile", "nobody") == cli.REFUSED
    assert "nobody" in capsys.readouterr().err
    assert world.writes() == [] and world.schedules() == []


@pytest.mark.parametrize("command", [*cli.TYPES, "list", "cancel", "verify", "self-test"])
def test_every_command_takes_a_profile(command):
    extra = dict.fromkeys(cli.TYPES, [SNAP, WHEN]) | {"cancel": [SNAP]}
    argv = [command, *extra.get(command, []), "--profile", "west"]
    assert cli.build_parser().parse_args(argv).profile == "west"


@pytest.mark.parametrize(
    "words",
    [
        [SNAP, WHEN, "--yes"],
        [SNAP, "--yes", WHEN],
        ["--yes", SNAP, WHEN],
        [SNAP, "--on", WHEN, "--yes"],
        ["--on", WHEN, "--yes", SNAP],
        [SNAP, "--yes", f"--on={WHEN}"],
    ],
)
def test_the_date_follows_the_name_or_the_on_flag(world, words):
    assert world.run("rds-snapshot", *words) == cli.DONE
    (made,) = world.schedules()
    assert made["ScheduleExpression"] == f"at({WHEN}:00)"


def test_an_offset_in_the_date_is_shown_in_utc(world, capsys):
    assert world.run("rds-snapshot", SNAP, "2026-04-01T12:00-06:00") == cli.PLAN_ONLY
    assert "deletes   2026-04-01 18:00 UTC\n" in capsys.readouterr().out


@pytest.mark.parametrize("words", [[SNAP, WHEN, "--on", WHEN], ["--on", WHEN, SNAP, WHEN]])
def test_refuses_two_dates(world, words, capsys):
    assert world.run("rds-snapshot", *words, "--yes") == cli.REFUSED
    assert "two dates" in capsys.readouterr().err
    assert world.writes() == [] and world.schedules() == []


@pytest.mark.parametrize("words", [[SNAP], [WHEN], ["--on", WHEN]])
def test_refuses_a_missing_name_or_date(world, words):
    with pytest.raises(SystemExit) as stop:
        world.run("rds-snapshot", *words, "--yes")
    assert stop.value.code == 2
    assert world.writes() == [] and world.schedules() == []


@pytest.mark.parametrize("words", [[WHEN, SNAP], [SNAP, ""], [SNAP, "--on", ""]])
def test_refuses_a_swapped_or_empty_date(world, words, capsys):
    assert world.run("rds-snapshot", *words, "--yes") == cli.REFUSED
    assert "cannot read" in capsys.readouterr().err
    assert world.writes() == [] and world.schedules() == []


@pytest.mark.parametrize("flag", ["--y", "--ye", "--acc", "--o"])
def test_refuses_an_abbreviated_flag(world, flag):
    argv = ["rds-snapshot", SNAP, WHEN, flag] + ([] if flag in ("--y", "--ye") else [ACCOUNT])
    with pytest.raises(SystemExit) as stop:
        world.run(*argv)
    assert stop.value.code == 2
    assert world.writes() == [] and world.schedules() == []


def test_refuses_expired_credentials(world, monkeypatch, capsys):
    def expired(*_):
        raise aws_error("ExpiredToken")

    monkeypatch.setattr(cli.Context, "build", expired)
    assert world.expire("--yes", "--account", ACCOUNT) == cli.REFUSED
    assert "refused: the credentials have expired" in capsys.readouterr().err


def test_an_expired_sign_in_stops_the_run(world, monkeypatch, capsys):
    def expired(*_):
        raise UnauthorizedSSOTokenError

    monkeypatch.setattr(cli.Context, "build", expired)
    assert world.expire("--yes") == cli.REFUSED
    assert "SSO session" in capsys.readouterr().err


def test_refuses_without_a_region(world, monkeypatch, capsys):
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    assert world.expire("--yes") == cli.REFUSED
    assert "refused: no Region" in capsys.readouterr().err


def test_reads_aws_region(world, monkeypatch):
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert cli.Context.build("expire-once", None, None, NOW).region == "us-west-2"


def test_aws_region_wins_over_aws_default_region(world, monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert cli.Context.build("expire-once", None, None, NOW).region == "us-west-2"


def test_the_region_flag_wins(world, monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert world.expire("--region", REGION) == cli.PLAN_ONLY


def test_refuses_an_empty_region_flag(refused):
    refused("--region is empty", "--region", "")


def test_refuses_when_the_group_is_missing(world, refused):
    world.scheduler.delete_schedule_group(Name="expire-once")
    refused("schedule group expire-once does not exist")


def test_refuses_when_the_group_is_being_deleted(world, refused, monkeypatch):
    group = get_backend("scheduler")[ACCOUNT][REGION].schedule_groups["expire-once"]
    real = group.to_dict
    monkeypatch.setattr(group, "to_dict", lambda: real() | {"State": "DELETING"})
    refused("schedule group expire-once is DELETING")


@pytest.mark.parametrize("group", ["default", "", "a/b", "x" * 41])
def test_refuses_a_group_the_module_cannot_have(refused, group):
    refused("--group", "--group", group)


def test_refuses_when_the_role_is_missing(world, refused):
    world.iam.delete_role(RoleName=f"expire-once-delete-{REGION}")
    refused("role expire-once-delete-us-east-1 does not exist")


@pytest.mark.parametrize("metric", cli.ALARM_METRICS)
def test_refuses_when_an_alarm_is_missing(world, refused, metric):
    world.cloudwatch.delete_alarms(AlarmNames=[f"expire-once-{metric}"])
    refused(f"alarm expire-once-{metric} does not exist")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"Namespace": "AWS/Other"}, "Namespace is 'AWS/Other'"),
        ({"MetricName": "InvocationAttemptCount"}, "MetricName is 'InvocationAttemptCount'"),
        ({"Dimensions": [{"Name": "ScheduleGroup", "Value": "other"}]}, "Dimensions is"),
        ({"Dimensions": []}, "Dimensions is"),
        ({"Threshold": 1000000}, "Threshold is 1000000"),
        ({"Statistic": "Average"}, "Statistic is 'Average'"),
        ({"Period": 86400}, "Period is 86400"),
        ({"EvaluationPeriods": 3}, "EvaluationPeriods is 3"),
        ({"ComparisonOperator": "LessThanThreshold"}, "ComparisonOperator is 'LessThanThreshold'"),
        ({"TreatMissingData": "breaching"}, "TreatMissingData is 'breaching'"),
        ({"Unit": "Seconds"}, "Unit is set to 'Seconds'"),
    ],
)
def test_refuses_an_alarm_that_watches_the_wrong_thing(world, refused, changes, reason):
    world.alarm("TargetErrorCount", **changes)
    refused(f"alarm expire-once-TargetErrorCount: {re.escape(reason)}")


def nobody(world, case):
    if case == "no action":
        world.alarm("TargetErrorCount", AlarmActions=[])
        return "has no action: it notifies nobody"
    if case == "actions off":
        world.alarm("TargetErrorCount", ActionsEnabled=False)
        return "has its actions turned off: it notifies nobody"
    if case == "no subscription":
        empty = world.sns.create_topic(Name="empty")["TopicArn"]
        world.alarm("TargetErrorCount", AlarmActions=[empty])
        return f"notifies nobody: topic {empty} has no confirmed subscription"
    gone = f"arn:aws:sns:{REGION}:{ACCOUNT}:gone"
    world.alarm("TargetErrorCount", AlarmActions=[gone])
    return f"notifies nobody: topic {gone} does not exist"


@pytest.mark.parametrize("case", ["no action", "actions off", "no subscription", "no topic"])
def test_warns_when_an_alarm_notifies_nobody(world, capsys, case):
    text = nobody(world, case)
    assert world.expire() == cli.PLAN_ONLY
    assert f"warning   alarm expire-once-TargetErrorCount {text}" in capsys.readouterr().out


def test_warns_when_the_subscription_is_not_confirmed(world, capsys):
    client = boto3.client("sns", REGION)
    stub = Stubber(client)
    pending = {"SubscriptionArn": "PendingConfirmation", "Protocol": "email", "TopicArn": world.topic}
    stub.add_response("list_subscriptions_by_topic", {"Subscriptions": [pending]}, {"TopicArn": world.topic})
    stub.activate()
    world.stubs["sns"] = client
    assert world.expire() == cli.PLAN_ONLY
    assert "has no confirmed subscription" in capsys.readouterr().out


def test_no_warning_when_someone_is_subscribed(world, capsys):
    assert world.expire() == cli.PLAN_ONLY
    assert "warning" not in capsys.readouterr().out


def test_refuses_a_missing_resource(refused):
    refused("does not exist in", name="no-such-snapshot")


def test_refuses_an_empty_name(refused):
    refused("the name is empty", name="")


def test_refuses_a_row_with_another_name(world, refused, monkeypatch):
    """Whatever RDS returns, only a row with the name asked for counts."""
    world.snapshot("other-snapshot")
    real = cli.RdsSnapshotType._call
    monkeypatch.setattr(
        cli.RdsSnapshotType,
        "_call",
        lambda self, client, verb, suffix, **params: real(
            self,
            client,
            verb,
            suffix,
            **(params | ({"DBSnapshotIdentifier": "other-snapshot"} if suffix == "s" else {})),
        ),
    )
    refused(f"rds-snapshot {SNAP} does not exist")
    assert world.tag("other-snapshot") is None


def test_refuses_a_reserved_name(world, refused):
    world.snapshot("expire-once-self-test-mine")
    refused("reserved for the self-test", name="expire-once-self-test-mine")


@pytest.mark.parametrize(
    "name", ["rds:app-db-2026-03-01-06-00", "awsbackup:job-1", "arn:aws:rds:us-east-1:444455556666:snapshot:theirs"]
)
def test_refuses_a_name_with_a_colon(world, refused, name):
    world.snapshot("app-db-2026-03-01-06-00")
    refused("a name with a colon", name=name)


def test_refuses_an_arn_from_elsewhere(refused, monkeypatch):
    patch_raw(monkeypatch, DBSnapshotArn=f"arn:aws:rds:{REGION}:444455556666:snapshot:{SNAP}")
    refused("is not in 123456789012 us-east-1")


def test_shows_every_reason_at_once(world, capsys):
    world.raw().status = "creating"
    share(world, "all")
    world.iam.delete_role(RoleName=f"expire-once-delete-{REGION}")
    assert world.expire("--yes") == cli.REFUSED
    assert capsys.readouterr().err.count("refused: ") == 3


# -------------------------------------------------------------------- rollback


def test_a_failed_schedule_writes_no_tag(world, capsys):
    world.before["CreateSchedule"] = aws_error("ServiceQuotaExceededException", "CreateSchedule")
    assert world.expire("--yes") == cli.REFUSED
    assert world.tag() is None and world.schedules() == []
    assert world.writes() == ["CreateSchedule"]
    shown = capsys.readouterr()
    assert "ServiceQuotaExceededException" in shown.err
    assert "undone    no schedule from this run exists" in shown.out


def test_rolls_back_a_schedule_whose_reply_was_lost(world):
    world.after["CreateSchedule"] = lost_reply()
    assert world.expire("--yes") == cli.REFUSED
    assert world.tag() is None and world.schedules() == []
    assert "AddTagsToResource" not in world.writes()


def test_a_lost_reply_with_no_schedule_yet_says_to_look_again(world, capsys):
    world.before["CreateSchedule"] = lost_reply()
    assert world.expire("--yes") == cli.REFUSED
    shown = capsys.readouterr()
    assert "unknown   the reply was lost and schedule" in shown.err and UNDO in shown.err
    assert "undone" not in shown.out


def test_rolls_back_on_ctrl_c(world):
    world.after["CreateSchedule"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        world.expire("--yes")
    assert world.tag() is None and world.schedules() == []


def test_a_failed_tag_removes_the_schedule(world):
    world.before["AddTagsToResource"] = aws_error("AccessDenied", "AddTagsToResource")
    assert world.expire("--yes") == cli.REFUSED
    assert world.schedules() == [] and world.tag() is None
    assert world.writes() == ["CreateSchedule", "AddTagsToResource", "DeleteSchedule"]


def test_a_tag_whose_reply_was_lost_is_rolled_back(world):
    world.after["AddTagsToResource"] = lost_reply()
    assert world.expire("--yes") == cli.REFUSED
    assert world.schedules() == [] and world.tag() is None


def test_a_racing_run_keeps_the_first_runs_expiry(world, capsys):
    """Another operator schedules the same snapshot between this run's checks and its create."""
    world.hooks["CreateSchedule"] = lambda: world.expire("--yes", on="2026-09-01T18:00")
    assert world.expire("--yes") == cli.REFUSED
    assert world.tag() == "expire-once@2026-09-01T18:00:00Z"
    (kept,) = world.schedules()
    assert kept["ScheduleExpression"] == "at(2026-09-01T18:00:00)"
    assert "kept      schedule" in capsys.readouterr().out


def test_a_refused_create_keeps_the_first_runs_expiry(world):
    def other_operator():
        world.expire("--yes", on="2026-09-01T18:00")
        world.before["CreateSchedule"] = aws_error("ThrottlingException", "CreateSchedule")

    world.hooks["CreateSchedule"] = other_operator
    assert world.expire("--yes") == cli.REFUSED
    assert world.tag() == "expire-once@2026-09-01T18:00:00Z"
    assert len(world.schedules()) == 1


def test_rollback_keeps_a_tag_this_run_did_not_write(world, capsys):
    other = "expire-once@2026-09-01T18:00:00Z"
    world.hooks["AddTagsToResource"] = lambda: world.set_tag(other)
    world.before["AddTagsToResource"] = aws_error("AccessDenied", "AddTagsToResource")
    assert world.expire("--yes") == cli.REFUSED
    assert world.tag() == other and world.schedules() == []
    assert f"kept      the tag is expire-once={other}, which this run did not write" in capsys.readouterr().out


def test_rollback_that_fails_says_what_is_left(world, capsys):
    world.before["AddTagsToResource"] = aws_error("AccessDenied", "AddTagsToResource")
    world.before["DeleteSchedule"] = aws_error("AccessDeniedException", "DeleteSchedule")
    assert world.expire("--yes") == cli.REFUSED
    shown = capsys.readouterr().err
    assert "LEFT      the schedule may remain" in shown and UNDO in shown


def test_rollback_tries_every_step_after_ctrl_c(world, capsys):
    world.before["AddTagsToResource"] = aws_error("AccessDenied", "AddTagsToResource")
    world.before["DeleteSchedule"] = KeyboardInterrupt()
    try:
        code = world.expire("--yes")
    except KeyboardInterrupt:
        pytest.fail("the Ctrl-C in the first step stopped the rollback")
    assert code == cli.REFUSED
    assert "LEFT      the schedule may remain: KeyboardInterrupt" in capsys.readouterr().err
    assert world.calls[world.calls.index("DeleteSchedule") :].count("ListTagsForResource") == 1


def test_a_second_ctrl_c_waits_for_the_rollback(world, capsys):
    world.before["AddTagsToResource"] = aws_error("AccessDenied", "AddTagsToResource")
    world.hooks["DeleteSchedule"] = lambda: os.kill(os.getpid(), signal.SIGINT)
    assert world.expire("--yes") == cli.REFUSED
    assert world.schedules() == []
    assert "rolling back; Ctrl-C is held until it is done" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


class Closed:
    """stdout after the reader has gone, as with | head."""

    def write(self, _):
        raise BrokenPipeError

    def flush(self):
        raise BrokenPipeError


def test_rollback_runs_when_stdout_is_closed(world, monkeypatch, capsys):
    world.after["CreateSchedule"] = lost_reply()
    monkeypatch.setattr(sys, "stdout", Closed())
    assert world.expire("--yes") == cli.REFUSED
    assert world.schedules() == [] and world.tag() is None
    assert "failed" in capsys.readouterr().err


def test_a_closed_stdout_is_pointed_at_devnull(world, monkeypatch):
    """Python flushes stdout once more at exit. With the reader gone that flush fails, unless write() moved it."""
    reader, writer = os.pipe()
    os.close(reader)
    stream = os.fdopen(writer, "w")
    monkeypatch.setattr(sys, "stdout", stream)
    world.after["CreateSchedule"] = lost_reply()
    try:
        assert world.expire("--yes") == cli.REFUSED
        stream.write("the flush at exit\n")
        stream.flush()
    finally:
        monkeypatch.undo()
        with contextlib.suppress(OSError):
            stream.close()


def test_read_back_that_disagrees_is_an_error(world, monkeypatch, capsys):
    monkeypatch.setattr(cli.RdsSnapshotType, "read_tag", lambda *_: None)
    assert world.expire("--yes") == cli.REFUSED
    assert "the tag reads None" in capsys.readouterr().err


def test_read_back_that_fails_is_an_error(world, capsys):
    world.module("dbteam")
    world.before["ListTagsForResource"] = aws_error("AccessDenied", "ListTagsForResource")
    assert world.expire("--yes", "--group", "dbteam", "--region", REGION) == cli.REFUSED
    shown = capsys.readouterr().err
    assert "could not be read back" in shown
    assert UNDO.replace("--group expire-once", "--group dbteam") in shown


def test_read_back_finds_no_schedule(world, capsys):
    def gone():
        for made in world.schedules():
            world.scheduler.delete_schedule(Name=made["Name"], GroupName="expire-once")

    world.hooks["ListTagsForResource"] = gone
    assert world.expire("--yes") == cli.REFUSED
    assert "is not there" in capsys.readouterr().err


def test_read_back_finds_another_schedule(world, capsys):
    world.hooks["ListTagsForResource"] = lambda: world.replace_schedule(
        world.schedules()[0], ScheduleExpression="at(2026-05-01T18:00:00)", Description="someone else"
    )
    assert world.expire("--yes") == cli.REFUSED
    shown = capsys.readouterr().err
    assert "ScheduleExpression is at(2026-05-01T18:00:00)" in shown
    assert "not this run's" in shown


# ---------------------------------------------------------------------- cancel


def test_cancel_removes_both(world):
    world.expire("--yes")
    world.calls.clear()
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.tag() is None and world.schedules() == []
    # The schedule first: without it nothing calls the delete.
    assert world.writes() == ["DeleteSchedule", "RemoveTagsFromResource"]
    assert world.run("cancel", SNAP, "--yes") == cli.NOTHING


def test_cancel_without_yes_only_prints(world):
    world.expire("--yes")
    world.calls.clear()
    assert world.run("cancel", SNAP) == cli.PLAN_ONLY
    assert world.writes() == []
    assert world.tag() == EXPIRY and len(world.schedules()) == 1


def test_cancel_when_the_schedule_is_gone(world, capsys):
    world.expire("--yes")
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    capsys.readouterr()
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.tag() is None
    shown = capsys.readouterr().out
    assert "has no expiry" not in shown and "group expire-once had no schedule for it" in shown


def test_cancel_when_the_tag_is_gone(world):
    world.expire("--yes")
    world.drop_tag()
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.schedules() == []


def test_cancel_when_the_resource_is_gone(world):
    world.expire("--yes")
    world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.schedules() == []


def test_cancel_when_the_schedule_goes_between_read_and_delete(world, monkeypatch):
    world.expire("--yes")
    real = cli.delete_schedule

    def gone_first(ctx, title):
        world.scheduler.delete_schedule(Name=title, GroupName="expire-once")
        real(ctx, title)

    monkeypatch.setattr(cli, "delete_schedule", gone_first)
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.tag() is None


def test_cancel_when_the_delete_wins_the_race(world, monkeypatch, capsys):
    world.expire("--yes")
    real = cli.delete_schedule

    def fired_first(ctx, title):
        world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
        world.scheduler.delete_schedule(Name=title, GroupName="expire-once")
        real(ctx, title)

    monkeypatch.setattr(cli, "delete_schedule", fired_first)
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert "is gone: the delete ran before cancel finished" in capsys.readouterr().err


def test_cancel_refuses_a_snapshot_being_deleted(world, capsys):
    world.expire("--yes")
    world.raw().status = "deleting"
    world.calls.clear()
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert "too late to cancel" in capsys.readouterr().err
    assert world.writes() == []


def test_cancel_works_without_the_role_and_alarms(world):
    world.expire("--yes")
    world.iam.delete_role(RoleName=f"expire-once-delete-{REGION}")
    world.cloudwatch.delete_alarms(AlarmNames=[f"expire-once-{metric}" for metric in cli.ALARM_METRICS])
    assert world.run("cancel", SNAP, "--yes") == cli.DONE
    assert world.schedules() == []


def test_cancel_tries_both_when_one_fails(world, capsys):
    world.expire("--yes")
    world.before["DeleteSchedule"] = aws_error("AccessDeniedException", "DeleteSchedule")
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert world.tag() is None
    shown = capsys.readouterr().err
    assert "is still there" in shown and "AccessDeniedException" in shown


def test_cancel_reports_a_tag_that_stays(world, monkeypatch, capsys):
    world.expire("--yes")
    monkeypatch.setattr(cli.RdsSnapshotType, "untag", lambda *_: None)
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert f"the tag is still expire-once={EXPIRY}" in capsys.readouterr().err


def test_cancel_reports_a_delete_that_started(world, monkeypatch, capsys):
    world.expire("--yes")
    real = cli.delete_schedule

    def fired_first(ctx, title):
        world.raw().status = "deleting"
        real(ctx, title)

    monkeypatch.setattr(cli, "delete_schedule", fired_first)
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert "is being deleted: the delete ran before cancel finished" in capsys.readouterr().err


def test_cancel_removes_every_spelling_of_the_key(world):
    world.snapshot("tagged", {"Expire-Once": EXPIRY, "EXPIRE-ONCE": EXPIRY, "Name": "keep"})
    assert world.run("cancel", "tagged", "--yes") == cli.DONE
    assert world.tags("tagged") == {"Name": "keep"}


@pytest.mark.parametrize(
    ("operation", "code"), [("DescribeDBSnapshots", "AccessDenied"), ("GetSchedule", "AccessDeniedException")]
)
def test_cancel_does_not_read_an_error_as_nothing(world, capsys, operation, code):
    world.expire("--yes")
    world.calls.clear()
    world.before[operation] = aws_error(code, operation)
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    assert world.writes() == []
    assert code in capsys.readouterr().err


def test_cancel_refuses_when_the_group_is_missing(world, capsys):
    world.snapshot("tagged", {"expire-once": EXPIRY})
    world.scheduler.delete_schedule_group(Name="expire-once")
    assert world.run("cancel", "tagged", "--yes") == cli.REFUSED
    assert "schedule group expire-once does not exist" in capsys.readouterr().err
    assert world.writes() == [] and world.tag("tagged") == EXPIRY


def test_cancel_refuses_another_groups_tag(world, capsys):
    """One module, named dbteam: cancel without --group must not report success and leave the schedule."""
    world.module("dbteam")
    assert world.expire("--yes", "--group", "dbteam") == cli.DONE
    world.calls.clear()
    assert world.run("cancel", SNAP, "--yes") == cli.REFUSED
    shown = capsys.readouterr().err
    assert "belongs to group dbteam, not expire-once" in shown
    assert UNDO.replace("--group expire-once", "--group dbteam") in shown
    assert world.writes() == []
    assert world.tag() == f"dbteam@{EXPIRY.split('@')[1]}" and len(world.schedules("dbteam")) == 1
    assert world.run("cancel", SNAP, "--group", "dbteam", "--yes") == cli.DONE
    assert world.tag() is None and world.schedules("dbteam") == []


def test_cancel_after_the_fire_time_says_to_look_again(world, capsys):
    world.expire("--yes")
    capsys.readouterr()
    assert world.run("cancel", SNAP, "--yes", now=FIRES + timedelta(minutes=10)) == cli.DONE
    assert "look at it again after 2026-04-01 19:00 UTC" in capsys.readouterr().out


# ---------------------------------------------------------------------- verify


def test_verify_is_clean_before_the_date(world):
    world.expire("--yes")
    assert world.run("verify") == cli.DONE


def test_verify_is_clean_after_a_delete(world):
    world.expire("--yes")
    world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    assert world.run("verify", now=NOW + timedelta(days=60)) == cli.DONE


def test_verify_reports_an_overdue_resource(world, capsys):
    world.expire("--yes")
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    assert world.run("verify", now=NOW + timedelta(days=60)) == cli.FOUND
    assert f"{SNAP}: OVERDUE" in capsys.readouterr().out


def test_verify_allows_the_call_a_few_minutes(world):
    world.expire("--yes")
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    assert world.run("verify", now=FIRES + timedelta(minutes=4)) == cli.DONE
    assert world.run("verify", now=FIRES + timedelta(minutes=5)) == cli.FOUND


def test_overdue_says_whether_a_retry_is_left(world, capsys):
    world.expire("--yes")
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    capsys.readouterr()
    assert world.run("verify", now=FIRES + timedelta(minutes=59)) == cli.FOUND
    assert "a retry can still delete it" in capsys.readouterr().out
    assert world.run("verify", now=FIRES + timedelta(minutes=60)) == cli.FOUND
    assert "nothing will retry the delete" in capsys.readouterr().out


def test_verify_reports_a_tag_with_no_schedule(world, capsys):
    world.expire("--yes")
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    assert world.run("verify") == cli.FOUND
    assert f"{SNAP}: NO SCHEDULE" in capsys.readouterr().out


def test_verify_reports_a_schedule_with_no_tag(world, capsys):
    world.expire("--yes")
    world.drop_tag()
    assert world.run("verify") == cli.FOUND
    assert f"{SNAP}: NO TAG" in capsys.readouterr().out


def test_verify_reports_a_schedule_for_a_snapshot_that_is_gone(world, capsys):
    world.expire("--yes")
    world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
    assert world.run("verify") == cli.FOUND
    assert f"{SNAP}: GONE" in capsys.readouterr().out


def test_verify_reports_a_replaced_snapshot(world, capsys):
    """The same name, carrying the tag: the old schedule would delete the new snapshot."""
    world.expire("--yes")
    world.rds.delete_db_snapshot(DBSnapshotIdentifier=SNAP)
    world.snapshot(SNAP, {"expire-once": EXPIRY})
    assert world.run("verify") == cli.FOUND
    assert f"{SNAP}: REPLACED" in capsys.readouterr().out


def test_verify_reports_a_schedule_that_disagrees(world, capsys):
    world.expire("--yes")
    made = world.schedules()[0]
    world.scheduler.delete_schedule(Name=made["Name"], GroupName="expire-once")
    world.scheduler.create_schedule(
        Name=made["Name"],
        GroupName="expire-once",
        Target=made["Target"] | {"Input": json.dumps({"DbSnapshotIdentifier": SNAP, "Other": 1})},
        FlexibleTimeWindow={"Mode": "FLEXIBLE", "MaximumWindowInMinutes": 60},
        ScheduleExpression="at(2027-01-01T00:00:00)",
        ScheduleExpressionTimezone="UTC",
        State="DISABLED",
    )
    assert world.run("verify") == cli.FOUND
    shown = capsys.readouterr().out
    assert "WRONG SCHEDULE" in shown
    for part in ("State is DISABLED", "at(2027-01-01", "FLEXIBLE", "Target.Input", "ActionAfterCompletion"):
        assert part in shown
    assert "does not record what it was made for" in shown


@pytest.mark.parametrize(
    ("change", "shown"),
    [
        ({"RoleArn": f"arn:aws:iam::{ACCOUNT}:role/other"}, "Target.RoleArn is"),
        ({"RetryPolicy": {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60}}, "Target.RetryPolicy is"),
        ({"Arn": "arn:aws-cn:scheduler:::aws-sdk:rds:deleteDBSnapshot"}, "Target.Arn is"),
    ],
)
def test_verify_compares_every_part_of_the_target(world, capsys, change, shown):
    world.expire("--yes")
    made = world.schedules()[0]
    world.replace_schedule(made, Target=made["Target"] | change)
    assert world.run("verify") == cli.FOUND
    assert shown in capsys.readouterr().out


def test_verify_compares_the_time_zone(world, capsys):
    world.expire("--yes")
    world.replace_schedule(world.schedules()[0], ScheduleExpressionTimezone="America/Chicago")
    assert world.run("verify") == cli.FOUND
    assert "ScheduleExpressionTimezone is America/Chicago" in capsys.readouterr().out


def test_verify_reads_the_time_in_the_schedules_zone(world, capsys):
    """11:58 in Los Angeles is 19:58 UTC: not due at 12:00 UTC, so a missing snapshot is a problem."""
    kind = cli.TYPES["rds-snapshot"]
    title = cli.schedule_name(kind, "gone-one")
    world.scheduler.create_schedule(
        Name=title,
        GroupName="expire-once",
        ScheduleExpression="at(2026-03-02T11:58:00)",
        ScheduleExpressionTimezone="America/Los_Angeles",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={
            "Arn": "arn:aws:scheduler:::aws-sdk:rds:deleteDBSnapshot",
            "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}",
            "Input": json.dumps({"DbSnapshotIdentifier": "gone-one"}),
        },
    )
    assert world.run("verify") == cli.FOUND
    assert "gone-one: GONE" in capsys.readouterr().out
    assert cli.fire_time(world.schedules()[0]) == datetime(2026, 3, 2, 19, 58, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("next week", "the role will refuse it"),
        ("2026-04-01T18:00:00Z", "the role will refuse it"),
        ("expire-once@2026-4-1T18:00:00Z", "the role will refuse it"),
        ("expire-once@2026-04-01T18:00:00+00:00", "the role will refuse it"),
        ("expire-once@2026-04-01T18:00:00Zjunk", "the role will refuse it"),
        ("expire-once@0000-00-00T00:00:00Z", "the role allows a delete with it"),
        ("expire-once@9999-99-99T99:99:99Z", "the role allows a delete with it"),
    ],
)
def test_verify_reports_a_tag_that_is_not_a_time(world, capsys, value, shown):
    world.snapshot("odd", {"expire-once": value})
    assert world.run("verify") == cli.FOUND
    out = capsys.readouterr().out
    assert "odd: BAD TAG" in out and shown in out


def test_verify_reports_a_tag_key_in_another_case(world, capsys):
    world.snapshot("odd", {"Expire-Once": EXPIRY})
    assert world.run("verify") == cli.FOUND
    assert "odd: BAD TAG KEY" in capsys.readouterr().out


def test_verify_reports_a_tag_for_another_group(world, capsys):
    world.expire("--yes")
    world.set_tag("dbteam@2026-04-01T18:00:00Z")
    assert world.run("verify") == cli.FOUND
    assert f"{SNAP}: WRONG GROUP" in capsys.readouterr().out


def test_verify_reports_a_tag_whose_group_is_gone(world, capsys):
    world.snapshot("left-behind", {"expire-once": "retired@2026-04-01T18:00:00Z"})
    assert world.run("verify") == cli.FOUND
    assert "left-behind: ORPHAN TAG" in capsys.readouterr().out


def test_verify_points_at_another_group(world, capsys):
    world.module("dbteam")
    world.expire("--yes", "--group", "dbteam")
    capsys.readouterr()
    assert world.run("verify") == cli.DONE
    shown = capsys.readouterr().out
    assert "in group dbteam: run expire-once verify --group dbteam" in shown
    assert world.run("verify", "--group", "dbteam") == cli.DONE


def test_verify_reports_a_reserved_name(world, capsys):
    world.snapshot("expire-once-self-test-real")
    assert world.run("verify") == cli.FOUND
    assert "expire-once-self-test-real: RESERVED NAME" in capsys.readouterr().out


def test_verify_reports_a_schedule_that_only_looks_like_a_self_test(world, capsys):
    world.scheduler.create_schedule(
        Name="expire-once-self-test-lambda",
        GroupName="expire-once",
        ScheduleExpression="rate(1 day)",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={"Arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:f", "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/r"},
    )
    assert world.run("verify") == cli.FOUND
    assert "UNKNOWN" in capsys.readouterr().out


def test_verify_reports_a_schedule_that_differs_from_the_self_test(world, capsys):
    """A reserved name and a self-test description, but with retries: not what self-test makes, so it is checked."""
    kind, name = cli.TYPES["rds-snapshot"], "expire-once-self-test-000000000000"
    ctx = cli.Context.build("expire-once", None, None, NOW)
    role = f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}"
    title, record = cli.schedule_name(kind, name), cli.self_test_record(kind, "0" * 8)
    world.scheduler.create_schedule(
        **cli.schedule_request(ctx, kind, name, NOW + timedelta(hours=1), role, cli.RETRIES, title, record)
    )
    assert world.run("verify") == cli.FOUND
    assert f"{name}: GONE" in capsys.readouterr().out


def test_verify_reports_a_strange_schedule(world, capsys):
    world.scheduler.create_schedule(
        Name="hand-made",
        GroupName="expire-once",
        ScheduleExpression="at(2026-04-01T18:00:00)",
        FlexibleTimeWindow={"Mode": "OFF"},
        Target={"Arn": "arn:aws:sqs:us-east-1:123456789012:queue", "RoleArn": "arn:aws:iam::123456789012:role/other"},
    )
    assert world.run("verify") == cli.FOUND
    assert "UNKNOWN" in capsys.readouterr().out


def test_verify_reports_missing_setup(world, capsys):
    world.cloudwatch.delete_alarms(AlarmNames=["expire-once-InvocationDroppedCount"])
    assert world.run("verify") == cli.FOUND
    assert "SETUP: alarm expire-once-InvocationDroppedCount does not exist" in capsys.readouterr().out
    world.scheduler.delete_schedule_group(Name="expire-once")
    assert world.run("verify") == cli.FOUND


def test_verify_reports_an_alarm_that_watches_the_wrong_thing(world, capsys):
    world.alarm("TargetErrorCount", Namespace="AWS/Other")
    assert world.run("verify") == cli.FOUND
    assert "SETUP: alarm expire-once-TargetErrorCount: Namespace is 'AWS/Other'" in capsys.readouterr().out


def test_verify_warns_when_nobody_is_notified(world, capsys):
    nobody(world, "actions off")
    assert world.run("verify") == cli.DONE
    assert "WARNING: alarm expire-once-TargetErrorCount has its actions turned off" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("operation", "code"),
    [
        ("GetScheduleGroup", "AccessDeniedException"),
        ("ListSchedules", "AccessDeniedException"),
        ("GetRole", "AccessDenied"),
        ("ListSubscriptionsByTopic", "InternalError"),
    ],
)
def test_verify_does_not_read_an_error_as_a_finding(world, capsys, operation, code):
    world.expire("--yes")
    world.before[operation] = aws_error(code, operation)
    assert world.run("verify") == cli.REFUSED
    assert code in capsys.readouterr().err


def test_verify_reads_every_rds_page(world, capsys):
    client = boto3.client("rds", REGION)
    stub = Stubber(client)

    def row(name, tags):
        return {
            "DBSnapshotIdentifier": name,
            "DBSnapshotArn": f"arn:aws:rds:{REGION}:{ACCOUNT}:snapshot:{name}",
            "SnapshotType": "manual",
            "Status": "available",
            "SnapshotCreateTime": NOW,
            "TagList": [{"Key": key, "Value": value} for key, value in tags.items()],
        }

    asked = {"SnapshotType": "manual", "MaxRecords": 100}
    stub.add_response("describe_db_snapshots", {"DBSnapshots": [row("page-one", {})], "Marker": "m"}, asked)
    page_two = {"DBSnapshots": [row("page-two", {"expire-once": EXPIRY})]}
    stub.add_response("describe_db_snapshots", page_two, asked | {"Marker": "m"})
    stub.activate()
    world.stubs["rds"] = client
    assert world.run("verify") == cli.FOUND
    assert "page-two: NO SCHEDULE" in capsys.readouterr().out
    stub.assert_no_pending_responses()


def test_verify_reads_every_schedule_page(world, capsys):
    kind = cli.TYPES["rds-snapshot"]
    role = f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}"
    ctx = cli.Context.build("expire-once", None, None, NOW)
    for number in range(120):
        name = f"gone-{number:03}"
        title = cli.schedule_name(kind, name)
        world.scheduler.create_schedule(**cli.schedule_request(ctx, kind, name, FIRES, role, cli.RETRIES, title, ""))
    assert len(world.scheduler.list_schedules(GroupName="expire-once")["Schedules"]) < 120  # moto does page these
    assert world.run("verify") == cli.FOUND
    shown = capsys.readouterr().out
    assert shown.count(": GONE") == 120 and "120 with a problem" in shown


def test_verify_and_list_change_nothing(world, capsys):
    world.expire("--yes")
    world.calls.clear()
    world.run("verify")
    assert world.run("list", "--tz", "America/Chicago") == cli.DONE
    assert world.writes() == []
    shown = capsys.readouterr().out
    assert SNAP in shown and "2026-04-01 13:00 America/Chicago = 2026-04-01 18:00 UTC" in shown


def test_list_shows_a_schedule_with_no_tag(world, capsys):
    world.expire("--yes")
    world.drop_tag()
    capsys.readouterr()
    assert world.run("list") == cli.DONE
    shown = capsys.readouterr().out
    assert f"rds-snapshot {SNAP}" in shown and "tag     none" in shown and "total     1" in shown


# --------------------------------------------------------------------- self-test


class Trail:
    """CloudTrail, which moto does not have. Every reply is checked against the API by Stubber.

    Each reply is one event or None for one LookupEvents call, or a list of pages for one paginated read."""

    def __init__(self, world, *replies, name="DeleteDBSnapshot"):
        self.client = boto3.client("cloudtrail", REGION)
        self.stub = Stubber(self.client)
        wanted = {"LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": name}]}
        for found in replies:
            pages = found if isinstance(found, list) else [[found] if found else []]
            for number, events in enumerate(pages):
                reply = {"Events": [{"EventName": name, "CloudTrailEvent": json.dumps(e)} for e in events]}
                asked = wanted | {"StartTime": ANY}
                if number + 1 < len(pages):
                    reply["NextToken"] = f"page-{number + 1}"
                if number:
                    asked["NextToken"] = f"page-{number}"
                self.stub.add_response("lookup_events", reply, asked)
        self.stub.activate()
        world.stubs["cloudtrail"] = self.client


@pytest.fixture
def made_up_name(monkeypatch):
    monkeypatch.setattr(cli.secrets, "token_hex", lambda size: "ab" * size)
    return "expire-once-self-test-" + "ab" * 6


def fire(world, monkeypatch, alarm=True, during=None):
    """Sleeping stands for ten minutes in which the schedule fires and, unless told not to, the alarm goes off."""
    clock = [0.0]

    def sleep(_):
        if during:
            during()
        for made in world.schedules():
            world.scheduler.delete_schedule(Name=made["Name"], GroupName="expire-once")
        if alarm:
            world.cloudwatch.set_alarm_state(
                AlarmName="expire-once-TargetErrorCount", StateValue="ALARM", StateReason="t"
            )
        clock[0] += 600

    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])


def event(name, code, message="from the test"):
    return {"errorCode": code, "errorMessage": f"{message} {name}", "requestParameters": None}


def test_self_test_passes_on_not_found(world, monkeypatch, made_up_name, capsys):
    seen = []

    def during():
        (made,) = world.schedules()
        seen.append((made["ScheduleExpression"], made["Target"]["RetryPolicy"], world.run("verify")))

    Trail(world, None, None, event(made_up_name, "DBSnapshotNotFoundFault"))
    fire(world, monkeypatch, during=during)
    assert world.run("self-test", "--yes") == cli.DONE
    assert world.writes() == ["CreateSchedule"]
    assert "passed" in capsys.readouterr().out
    # Three minutes out, no retries, and verify does not report it while it runs.
    assert seen == [("at(2026-03-02T12:03:00)", cli.NO_RETRIES, cli.DONE)]


def test_verify_reports_a_stuck_self_test(world, monkeypatch, made_up_name, capsys):
    seen = []
    Trail(world, None, None)
    monkeypatch.setattr(cli.time, "sleep", lambda _: seen.append(world.run("verify", now=NOW + timedelta(minutes=9))))
    monkeypatch.setattr(cli.time, "monotonic", iter([0, 0, 10_000]).__next__)
    world.run("self-test", "--yes", "--wait", "1")
    assert seen == [cli.FOUND]
    assert f"{made_up_name}: STUCK SELF-TEST" in capsys.readouterr().out


def test_self_test_fails_on_access_denied(world, monkeypatch, made_up_name, capsys):
    Trail(world, None, None, event(made_up_name, "AccessDenied", "not authorized to perform rds:DeleteDBSnapshot on"))
    fire(world, monkeypatch)
    assert world.run("self-test", "--yes") == cli.FOUND
    shown = capsys.readouterr().out
    assert "FAILED" in shown and "AccessDenied" in shown


def test_self_test_needs_the_alarm(world, monkeypatch, made_up_name, capsys):
    Trail(world, None, None, event(made_up_name, "DBSnapshotNotFoundFault"), None)
    fire(world, monkeypatch, alarm=False)
    assert world.run("self-test", "--yes", "--wait", "15") == cli.FOUND
    assert "alarm     not seen" in capsys.readouterr().out


def test_self_test_needs_its_own_event(world, monkeypatch, made_up_name, capsys):
    other = event("expire-once-self-test-000000000000", "DBSnapshotNotFoundFault")
    Trail(world, None, other, other, other)
    fire(world, monkeypatch)
    assert world.run("self-test", "--yes", "--wait", "15") == cli.FOUND
    assert "call      not seen" in capsys.readouterr().out


def test_self_test_reads_every_cloudtrail_page(world, monkeypatch, made_up_name):
    other = event("expire-once-self-test-000000000000", "DBSnapshotNotFoundFault")
    Trail(world, None, None, [[other], [event(made_up_name, "DBSnapshotNotFoundFault")]])
    fire(world, monkeypatch)
    assert world.run("self-test", "--yes", "--wait", "15") == cli.DONE


def test_self_test_refuses_a_broken_setup(world, made_up_name, capsys):
    Trail(world, None, None, event(made_up_name, "DBSnapshotNotFoundFault"))
    world.iam.delete_role(RoleName=f"expire-once-delete-{REGION}")
    assert world.run("self-test", "--yes", "--wait", "0") == cli.REFUSED
    assert "role expire-once-delete-us-east-1 does not exist" in capsys.readouterr().err
    assert world.writes() == []


def test_self_test_does_not_take_an_unreadable_schedule_for_a_fired_one(world, monkeypatch, made_up_name, capsys):
    Trail(world, None, event(made_up_name, "DBSnapshotNotFound"))
    world.cloudwatch.set_alarm_state(AlarmName="expire-once-TargetErrorCount", StateValue="OK", StateReason="t")
    monkeypatch.setattr(cli, "get_schedule", lambda *_: None)
    assert world.run("self-test", "--yes", "--wait", "0") == cli.FOUND
    assert "schedule  not seen" in capsys.readouterr().out


def test_self_test_cleans_up_when_the_create_reply_is_lost(world, made_up_name):
    Trail(world, None)
    world.after["CreateSchedule"] = lost_reply()
    assert world.run("self-test", "--yes") == cli.REFUSED
    assert world.schedules() == []


def test_self_test_removes_a_schedule_that_never_fired(world, monkeypatch, made_up_name, capsys):
    Trail(world, None, None)
    assert world.run("self-test", "--yes", "--wait", "0") == cli.FOUND
    assert world.schedules() == []
    assert "which had not fired" in capsys.readouterr().out


def test_self_test_removes_its_schedule_on_ctrl_c(world, monkeypatch, made_up_name):
    Trail(world, None, None)

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        world.run("self-test", "--yes")
    assert world.schedules() == []


def test_self_test_without_yes_only_prints(world, made_up_name, capsys):
    assert world.run("self-test") == cli.PLAN_ONLY
    assert world.writes() == []
    out = capsys.readouterr().out
    assert made_up_name in out
    assert "a real delete call that fails, and CloudTrail records the failed delete" in out
    assert "two alarms go off" in out


def test_self_test_refuses_a_name_that_exists(world, made_up_name, capsys):
    Trail(world, None, None, event(made_up_name, "DBSnapshotNotFound"))
    world.snapshot(made_up_name)
    assert world.run("self-test", "--yes", "--wait", "0") == cli.REFUSED
    assert "the self-test would delete it" in capsys.readouterr().err
    assert world.writes() == []


def test_self_test_refuses_when_the_alarm_is_already_red(world, capsys):
    world.cloudwatch.set_alarm_state(AlarmName="expire-once-TargetErrorCount", StateValue="ALARM", StateReason="t")
    assert world.run("self-test", "--yes") == cli.REFUSED
    assert "already in ALARM" in capsys.readouterr().err
    assert world.writes() == []


def test_self_test_finds_a_missing_permission_before_it_starts(world, made_up_name):
    trail = Trail(world)
    trail.stub.add_client_error("lookup_events", "AccessDeniedException")
    assert world.run("self-test", "--yes") == cli.REFUSED
    assert world.writes() == []


# --------------------------------------------------------------- names and times


@pytest.mark.parametrize("name", ["a", "a" * 255, "x/y:z w", "Ünï-cödé", "-" * 80])
def test_schedule_names_are_legal(name):
    made = cli.schedule_name(cli.TYPES["rds-snapshot"], name)
    assert re.fullmatch(r"[0-9a-zA-Z_.-]{1,64}", made)


def test_schedule_names_are_unique():
    kind = cli.TYPES["rds-snapshot"]
    names = ["a" * 100 + "1", "a" * 100 + "2", "a/b", "a-b", "a:b", "a_b"]
    assert len({cli.schedule_name(kind, name) for name in names}) == len(names)
    # Two types whose keys differ only past the part of the name that is kept.
    first = dataclasses.replace(kind, key="k" * 50 + "1")
    second = dataclasses.replace(kind, key="k" * 50 + "2")
    assert cli.schedule_name(first, "a") != cli.schedule_name(second, "a")


def test_long_names_go_through(world):
    name = "a" * 255
    world.snapshot(name)
    assert world.expire("--yes", name=name) == cli.DONE
    assert json.loads(world.schedules()[0]["Target"]["Input"]) == {"DbSnapshotIdentifier": name}
    assert world.run("verify") == cli.DONE
    assert world.run("cancel", name, "--yes") == cli.DONE


@pytest.mark.parametrize(
    ("text", "zone", "expected"),
    [
        ("2026-04-01", "UTC", "2026-04-01T12:00:00Z"),
        ("2026-04-01", "America/Chicago", "2026-04-01T17:00:00Z"),
        ("2026-12-01", "America/Chicago", "2026-12-01T18:00:00Z"),
        ("2026-04-01T18:00Z", "America/Chicago", "2026-04-01T18:00:00Z"),
        ("2026-04-01T18:00+00:00", "America/Chicago", "2026-04-01T18:00:00Z"),
        ("2026-11-01T01:30-06:00", "America/Chicago", "2026-11-01T07:30:00Z"),
        ("2026-04-01T18:00", "Asia/Kolkata", "2026-04-01T12:30:00Z"),
    ],
)
def test_times(text, zone, expected):
    assert f"{cli.parse_when(text, zone, NOW):{cli.TIME_FORMAT}}" == expected


def test_the_tag_names_the_group():
    value = cli.tag_value("dbteam", FIRES)
    assert value == "dbteam@2026-04-01T18:00:00Z"
    assert cli.parse_tag(value) == cli.Tag("dbteam", FIRES)
    assert cli.role_allows(value, "dbteam") and not cli.role_allows(value, "expire-once")


# ------------------------------------------------------------- exit codes


def test_exit_codes_are_distinct():
    codes = (cli.DONE, cli.REFUSED, cli.FOUND, cli.NOTHING, cli.PLAN_ONLY)
    assert len(set(codes)) == len(codes) and 1 not in codes


def test_an_unexpected_error_is_not_exit_1(world, monkeypatch, capsys):
    def broken(*_):
        raise RuntimeError("from the test")

    monkeypatch.setattr(cli, "cmd_verify", broken)
    assert world.run("verify") == cli.REFUSED
    assert "unexpected RuntimeError" in capsys.readouterr().err


# ---------------------------------------------------------------- EBS snapshots

EBS = "ebs-snapshot"


@pytest.fixture
def ebs(world):
    return world.ebs_snapshot()


def test_ebs_schedules_and_reads_back(world, ebs, capsys):
    assert world.expire("--yes", kind=EBS, name=ebs) == cli.DONE
    assert world.ebs_tags(ebs) == {"expire-once": EXPIRY}
    (made,) = world.schedules()
    assert made["ScheduleExpression"] == "at(2026-04-01T18:00:00)"
    assert made["ActionAfterCompletion"] == "DELETE"
    assert made["Target"] == {
        "Arn": "arn:aws:scheduler:::aws-sdk:ec2:deleteSnapshot",
        "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}",
        "Input": json.dumps({"SnapshotId": ebs}),
        "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
    }
    record = cli.EXPIRY_RECORD.fullmatch(made["Description"])
    assert (record[1], record[3]) == (EBS, world.volume)
    assert world.writes() == ["CreateSchedule", "CreateTags"]
    shown = capsys.readouterr().out
    assert f"arn:aws:ec2:{REGION}::snapshot/{ebs}" in shown and "8 GiB volume" in shown
    assert f"undo      expire-once cancel {ebs} --type ebs-snapshot --group expire-once" in shown
    assert world.run("verify") == cli.DONE
    assert world.run("list") == cli.DONE
    assert f"ebs-snapshot {ebs}" in capsys.readouterr().out


def test_ebs_without_yes_only_prints(world, ebs):
    assert world.expire(kind=EBS, name=ebs) == cli.PLAN_ONLY
    assert world.writes() == []
    assert world.ebs_tags(ebs) == {} and world.schedules() == []


def test_ebs_arns_carry_the_partition():
    kind = cli.TYPES[EBS]
    made = kind._resource(boto3.client("ec2", "us-gov-west-1"), {"SnapshotId": "snap-0123abcd"})
    assert made.arn == "arn:aws-us-gov:ec2:us-gov-west-1::snapshot/snap-0123abcd"


@pytest.mark.parametrize(
    "name",
    [
        "snap-0123456",  # seven digits
        "snap-0123456789",
        "snap-0123456789abcdef",  # sixteen
        "snap-0123456789abcdef01",  # eighteen
        "SNAP-0123456789abcdef0",
        "snap-0123456789ABCDEF0",
        "snap-0123456789abcdeg0",
        "vol-0123456789abcdef0",
        "0123456789abcdef0",
        " snap-0123456789abcdef0",
        "snap-0123456789abcdef0\n",
        "snap-*",
    ],
)
def test_refuses_an_ebs_id_it_cannot_use(refused, name):
    refused("is not a name for ebs-snapshot: snap- and 8 or 17 hex digits", kind=EBS, name=name)


def test_refuses_an_ebs_arn(refused):
    refused("a name with a colon is an ARN: give the snapshot ID", kind=EBS, name=f"arn:aws:ec2:{REGION}::snapshot/x")


def test_accepts_both_lengths_of_ebs_id():
    kind = cli.TYPES[EBS]
    for name in ("snap-0123abcd", "snap-0123456789abcdef0"):
        assert cli.checked_name(kind, name) == name


def test_refuses_a_missing_ebs_snapshot(refused):
    refused(
        f"ebs-snapshot snap-0123456789abcdef0 does not exist in {ACCOUNT} {REGION}",
        kind=EBS,
        name="snap-0123456789abcdef0",
    )


@pytest.mark.parametrize("where", ["another Region", "an account in the ARN", "another owner"])
def test_refuses_an_ebs_snapshot_from_elsewhere(world, ebs, refused, monkeypatch, where):
    if where == "another owner":
        world.ebs_raw(ebs).owner_id = "444455556666"
        reason = f"owned by 444455556666, is not in {ACCOUNT} {REGION}"
    else:
        arn = f"arn:aws:ec2:{'us-west-2' if where == 'another Region' else REGION}:"
        arn += f"{'444455556666' if where == 'an account in the ARN' else ''}:snapshot/{ebs}"
        patch_resource(monkeypatch, cli.EbsSnapshotType, arn=arn)
        reason = f"{re.escape(arn)}, owned by {ACCOUNT}, is not in {ACCOUNT} {REGION}"
    refused(reason, kind=EBS, name=ebs)


@pytest.mark.parametrize("state", ["pending", "error", "recoverable"])
def test_refuses_an_ebs_snapshot_that_is_not_completed(world, ebs, refused, state):
    world.ebs_raw(ebs).status = state
    refused(f"its status is {state}, not completed", kind=EBS, name=ebs)


@pytest.mark.parametrize(
    ("key", "maker"),
    [("aws:dlm:lifecycle-policy-id", "Data Lifecycle Manager"), ("aws:backup:source-resource", "AWS Backup")],
)
def test_refuses_an_ebs_snapshot_that_a_service_made(world, refused, key, maker):
    snap = world.ebs_snapshot({key: "from-the-test"})
    refused(f"it is made by {maker}, not manual", kind=EBS, name=snap)


@pytest.mark.parametrize(
    ("share", "reason"),
    [({"UserIds": ["444455556666"]}, "it is shared with another account"), ({"GroupNames": ["all"]}, "it is public")],
)
def test_refuses_a_shared_ebs_snapshot(world, ebs, refused, share, reason):
    world.ec2.modify_snapshot_attribute(
        SnapshotId=ebs, Attribute="createVolumePermission", OperationType="add", **share
    )
    refused(reason, kind=EBS, name=ebs)


def test_refuses_an_ebs_snapshot_behind_an_image(world, refused):
    mapping = [{"DeviceName": "/dev/xvda", "Ebs": {"SnapshotId": world.ebs_snapshot()}}]
    image = world.ec2.register_image(Name="app", RootDeviceName="/dev/xvda", BlockDeviceMappings=mapping)["ImageId"]
    # moto ignores the mapping it is given, and makes a snapshot of its own for the image.
    backing = get_backend("ec2")[ACCOUNT][REGION].amis[image].ebs_snapshot.id
    refused(f"it backs {image}, and EC2 does not delete it while an image uses it", kind=EBS, name=backing)


def test_the_image_check_sees_disabled_and_deprecated_images(world, ebs):
    """Without these two, EC2 leaves out images that still hold the snapshot."""
    assert world.expire(kind=EBS, name=ebs) == cli.PLAN_ONLY
    (asked,) = [params for name, params in world.params if name == "DescribeImages"]
    assert asked == {
        "Owners": ["self"],
        "Filters": [{"Name": "block-device-mapping.snapshot-id", "Values": [ebs]}],
        "IncludeDeprecated": True,
        "IncludeDisabled": True,
    }


def test_ebs_reads_only_its_own_snapshots(world, ebs):
    """Without OwnerIds, DescribeSnapshots also returns public snapshots and snapshots shared with this account."""
    assert world.expire("--yes", kind=EBS, name=ebs) == cli.DONE
    assert world.run("verify") == cli.DONE
    assert world.run("cancel", ebs, "--type", EBS, "--yes") == cli.DONE
    asked = [params for name, params in world.params if name == "DescribeSnapshots"]
    assert len(asked) >= 3 and all(params.get("OwnerIds") == ["self"] for params in asked)


def test_refuses_an_ebs_snapshot_with_a_tag_in_any_spelling(world, refused):
    snap = world.ebs_snapshot({"Expire-Once": EXPIRY})
    refused(f"already has the tag Expire-Once={EXPIRY}", kind=EBS, name=snap)


def test_refuses_a_reserved_ebs_id(world, ebs, refused):
    snap = world.ebs_rename(ebs, "snap-000000000000fffff")
    refused("names that start with snap-000000000000 are reserved for the self-test", kind=EBS, name=snap)


def test_an_ebs_tag_that_fails_removes_the_schedule(world, ebs):
    world.before["CreateTags"] = aws_error("UnauthorizedOperation", "CreateTags")
    assert world.expire("--yes", kind=EBS, name=ebs) == cli.REFUSED
    assert world.schedules() == [] and world.ebs_tags(ebs) == {}
    assert world.writes() == ["CreateSchedule", "CreateTags", "DeleteSchedule"]


def test_an_ebs_tag_whose_reply_was_lost_is_rolled_back(world, ebs):
    world.after["CreateTags"] = lost_reply()
    assert world.expire("--yes", kind=EBS, name=ebs) == cli.REFUSED
    assert world.schedules() == [] and world.ebs_tags(ebs) == {}
    assert world.writes() == ["CreateSchedule", "CreateTags", "DeleteSchedule", "DeleteTags"]


def test_ebs_cancel_removes_both(world, ebs):
    world.expire("--yes", kind=EBS, name=ebs)
    world.calls.clear()
    assert world.run("cancel", ebs, "--type", EBS, "--yes") == cli.DONE
    assert world.ebs_tags(ebs) == {} and world.schedules() == []
    assert world.writes() == ["DeleteSchedule", "DeleteTags"]
    assert world.run("cancel", ebs, "--type", EBS, "--yes") == cli.NOTHING


def test_ebs_cancel_removes_every_spelling_of_the_key(world):
    """EC2 keeps tag keys with their case, so one snapshot can carry several spellings."""
    snap = world.ebs_snapshot({"Expire-Once": EXPIRY, "expire-once": EXPIRY, "EXPIRE-ONCE": EXPIRY, "Name": "keep"})
    assert world.run("cancel", snap, "--type", EBS, "--yes") == cli.DONE
    assert world.ebs_tags(snap) == {"Name": "keep"}


def test_ebs_cancel_when_the_snapshot_is_gone(world, ebs):
    world.expire("--yes", kind=EBS, name=ebs)
    world.ec2.delete_snapshot(SnapshotId=ebs)
    assert world.run("cancel", ebs, "--type", EBS, "--yes") == cli.DONE
    assert world.schedules() == []


def test_ebs_cancel_with_no_group_names_the_ec2_command(world, capsys):
    snap = world.ebs_snapshot({"expire-once": EXPIRY})
    world.scheduler.delete_schedule_group(Name="expire-once")
    assert world.run("cancel", snap, "--type", EBS, "--yes") == cli.REFUSED
    assert f"aws ec2 delete-tags --resources {snap} --tags Key=expire-once" in capsys.readouterr().err
    assert world.writes() == []


def test_verify_is_clean_after_an_ebs_delete(world, ebs):
    world.expire("--yes", kind=EBS, name=ebs)
    world.ec2.delete_snapshot(SnapshotId=ebs)
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    assert world.run("verify", now=NOW + timedelta(days=60)) == cli.DONE


def test_verify_reports_an_overdue_ebs_snapshot(world, ebs, capsys):
    world.expire("--yes", kind=EBS, name=ebs)
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    capsys.readouterr()
    assert world.run("verify", now=NOW + timedelta(days=60)) == cli.FOUND
    assert f"ebs-snapshot {ebs}: OVERDUE" in capsys.readouterr().out


def test_verify_reports_a_schedule_for_an_ebs_snapshot_that_is_gone(world, ebs, capsys):
    world.expire("--yes", kind=EBS, name=ebs)
    world.ec2.delete_snapshot(SnapshotId=ebs)
    capsys.readouterr()
    assert world.run("verify") == cli.FOUND
    assert f"ebs-snapshot {ebs}: GONE" in capsys.readouterr().out


def test_verify_does_not_report_an_ebs_id_in_the_self_test_range(world, ebs, capsys):
    """The role has no allow for it without the tag, so it is as safe as any other snapshot."""
    world.ebs_rename(ebs, "snap-000000000000fffff")
    assert world.run("verify") == cli.DONE
    assert "RESERVED NAME" not in capsys.readouterr().out


def test_verify_reads_every_ebs_page(world, capsys):
    client = boto3.client("ec2", REGION)
    stub = Stubber(client)

    def row(snap, tags):
        return {
            "SnapshotId": snap,
            "OwnerId": ACCOUNT,
            "State": "completed",
            "StartTime": NOW,
            "VolumeId": "vol-0123456789abcdef0",
            "VolumeSize": 8,
            "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
        }

    asked = {"OwnerIds": ["self"], "MaxResults": 1000}
    stub.add_response("describe_snapshots", {"Snapshots": [row("snap-00000001", {})], "NextToken": "t"}, asked)
    page_two = {"Snapshots": [row("snap-00000002", {"expire-once": EXPIRY})]}
    stub.add_response("describe_snapshots", page_two, asked | {"NextToken": "t"})
    stub.add_response("describe_volumes", {"Volumes": []}, {"MaxResults": 1000})
    stub.activate()
    world.stubs["ec2"] = client
    assert world.run("verify") == cli.FOUND
    assert "ebs-snapshot snap-00000002: NO SCHEDULE" in capsys.readouterr().out
    stub.assert_no_pending_responses()


@pytest.fixture
def ebs_made_up_name(monkeypatch):
    monkeypatch.setattr(cli.secrets, "token_hex", lambda size: "ab" * size)
    return "snap-000000000000ababa"


def test_ebs_self_test_ids_are_reserved_and_real():
    kind = cli.TYPES[EBS]
    names = {kind.self_test_name() for _ in range(40)}
    assert len(names) > 1
    for name in names:
        assert kind.reserved(name) and kind.name_pattern.fullmatch(name) and len(name) == len("snap-") + 17


@pytest.mark.parametrize("code", ["InvalidSnapshot.NotFound", "Client.InvalidSnapshot.NotFound"])
def test_ebs_self_test_passes_on_not_found(world, monkeypatch, ebs_made_up_name, capsys, code):
    seen = []

    def during():
        (made,) = world.schedules()
        seen.append((made["Target"]["Arn"], made["Target"]["Input"], world.run("verify")))

    Trail(world, None, None, event(ebs_made_up_name, code), name="DeleteSnapshot")
    fire(world, monkeypatch, during=during)
    assert world.run("self-test", "--type", EBS, "--yes") == cli.DONE
    shown = capsys.readouterr().out
    plan, _, result = shown.partition("passed")
    assert "does not prove that the role may delete" in plan
    assert "does not prove that the role may delete" in result
    target = ("arn:aws:scheduler:::aws-sdk:ec2:deleteSnapshot", json.dumps({"SnapshotId": ebs_made_up_name}))
    assert seen == [(*target, cli.DONE)]


def test_ebs_self_test_fails_when_ec2_refuses_the_role(world, monkeypatch, ebs_made_up_name, capsys):
    Trail(world, None, None, event(ebs_made_up_name, "Client.UnauthorizedOperation"), name="DeleteSnapshot")
    fire(world, monkeypatch)
    assert world.run("self-test", "--type", EBS, "--yes") == cli.FOUND
    assert "FAILED" in capsys.readouterr().out


def test_ebs_self_test_refuses_an_id_that_exists(world, ebs, ebs_made_up_name, capsys):
    Trail(world, name="DeleteSnapshot")
    world.ebs_rename(ebs, ebs_made_up_name)
    assert world.run("self-test", "--type", EBS, "--yes", "--wait", "0") == cli.REFUSED
    assert "the self-test would delete it" in capsys.readouterr().err
    assert world.writes() == []


MALFORMED = {"ebs-snapshot": "InvalidSnapshotID.Malformed", "ebs-volume": "InvalidParameterValue"}


def reject_ids(monkeypatch, kind, rejected):
    """EC2 calls about half of all made-up 17-digit IDs malformed. moto accepts every one."""
    real = type(kind)._describe

    def describe(self, client, name):
        if rejected(name):
            raise ClientError({"Error": {"Code": MALFORMED[kind.key], "Message": f"Value ({name}) is invalid"}}, "Op")
        return real(self, client, name)

    monkeypatch.setattr(type(kind), "_describe", describe)


@pytest.mark.parametrize("key", list(MALFORMED))
def test_the_self_test_uses_an_id_ec2_accepts(world, monkeypatch, capsys, key):
    kind, tries = cli.TYPES[key], iter(["aaaaaa", "bbbbbb", "cccccc", "dddddd"])
    monkeypatch.setattr(cli.secrets, "token_hex", lambda size: next(tries) if size == 3 else "ab" * size)
    reject_ids(monkeypatch, kind, lambda name: not name.endswith("ccccc"))
    assert world.run("self-test", "--type", key) == cli.PLAN_ONLY
    assert f"on {kind.reserved_prefix}ccccc, which does not exist" in capsys.readouterr().out


@pytest.mark.parametrize("key", list(MALFORMED))
def test_the_self_test_gives_up_when_ec2_accepts_no_id(world, monkeypatch, capsys, key):
    reject_ids(monkeypatch, cli.TYPES[key], lambda name: True)
    assert world.run("self-test", "--type", key, "--yes") == cli.REFUSED
    assert "refused: EC2 accepted none of" in capsys.readouterr().err
    assert world.writes() == []


@pytest.mark.parametrize("key", list(MALFORMED))
def test_an_id_ec2_calls_malformed_does_not_exist(monkeypatch, refused, key):
    kind = cli.TYPES[key]
    name = kind.reserved_prefix.split("-")[0] + "-0123456789abcdef0"
    reject_ids(monkeypatch, kind, lambda asked: True)
    refused(f"{key} {name} does not exist in {ACCOUNT} {REGION}", kind=key, name=name)


@pytest.mark.parametrize("key", list(MALFORMED))
def test_other_ec2_errors_are_not_taken_for_a_missing_id(world, monkeypatch, capsys, key):
    monkeypatch.setitem(MALFORMED, key, "RequestLimitExceeded")
    name = cli.TYPES[key].reserved_prefix.split("-")[0] + "-0123456789abcdef0"
    reject_ids(monkeypatch, cli.TYPES[key], lambda asked: True)
    assert world.expire("--yes", kind=key, name=name) == cli.REFUSED
    assert "RequestLimitExceeded" in capsys.readouterr().err


# ----------------------------------------------------------------- EBS volumes

VOLUME = "ebs-volume"


@pytest.fixture
def disk(world):
    volume = world.ebs_volume()
    world.ec2.create_snapshot(VolumeId=volume)
    return volume


def test_volume_schedules_and_reads_back(world, disk, capsys):
    assert world.expire("--yes", kind=VOLUME, name=disk) == cli.DONE
    assert world.volume_tags(disk) == {"expire-once": EXPIRY}
    (made,) = world.schedules()
    assert made["ScheduleExpression"] == "at(2026-04-01T18:00:00)"
    assert made["ActionAfterCompletion"] == "DELETE"
    assert made["Target"] == {
        "Arn": "arn:aws:scheduler:::aws-sdk:ec2:deleteVolume",
        "RoleArn": f"arn:aws:iam::{ACCOUNT}:role/expire-once-delete-{REGION}",
        "Input": json.dumps({"VolumeId": disk}),
        "RetryPolicy": {"MaximumRetryAttempts": 3, "MaximumEventAgeInSeconds": 3600},
    }
    record = cli.EXPIRY_RECORD.fullmatch(made["Description"])
    assert (record[1], record[3]) == (VOLUME, "-")
    assert world.writes() == ["CreateSchedule", "CreateTags"]
    shown = capsys.readouterr().out
    assert f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/{disk}" in shown and "8 GiB" in shown
    assert "warning" not in shown
    assert f"undo      expire-once cancel {disk} --type ebs-volume --group expire-once" in shown
    assert world.run("verify") == cli.DONE
    assert world.run("list") == cli.DONE
    assert f"ebs-volume {disk}" in capsys.readouterr().out


def test_volume_without_yes_only_prints(world, disk):
    assert world.expire(kind=VOLUME, name=disk) == cli.PLAN_ONLY
    assert world.writes() == [] and world.volume_tags(disk) == {} and world.schedules() == []


def test_the_volume_records_the_snapshot_it_came_from(world):
    volume = world.ec2.create_volume(AvailabilityZone=f"{REGION}a", SnapshotId=world.ebs_snapshot())["VolumeId"]
    source = world.ec2.describe_volumes(VolumeIds=[volume])["Volumes"][0]["SnapshotId"]
    assert world.expire("--yes", kind=VOLUME, name=volume) == cli.DONE
    assert cli.EXPIRY_RECORD.fullmatch(world.schedules()[0]["Description"])[3] == source


@pytest.mark.parametrize("name", ["vol-0123456", "vol-0123456789abcdef01", "VOL-0123456789abcdef0", "snap-0123abcd"])
def test_refuses_a_volume_id_it_cannot_use(refused, name):
    refused("is not a name for ebs-volume: vol- and 8 or 17 hex digits", kind=VOLUME, name=name)


def test_refuses_a_volume_arn(refused):
    refused("a name with a colon is an ARN: give the volume ID", kind=VOLUME, name=f"arn:aws:ec2:{REGION}:1:volume/x")


def test_refuses_a_volume_in_use(world, disk, refused):
    world.attach(disk)
    refused("its status is in-use, not available", kind=VOLUME, name=disk)


def test_refuses_a_volume_a_service_manages(world, disk, refused):
    world.volume_fields = {"Operator": {"Managed": True, "Principal": "eks.amazonaws.com"}}
    refused("it is managed by eks.amazonaws.com, not manual", kind=VOLUME, name=disk)


@pytest.mark.parametrize("where", ["us-west-2:" + "1" * 12, f"{REGION}:444455556666", ""])
def test_refuses_a_volume_from_elsewhere(world, disk, refused, where):
    world.volume_fields = {"VolumeArn": f"arn:aws:ec2:{where}:volume/{disk}" if where else ""}
    refused(f"is not in {ACCOUNT} {REGION}", kind=VOLUME, name=disk)


def test_refuses_a_volume_with_a_tag_in_any_spelling(world, refused):
    refused("already has the tag Expire-Once=", kind=VOLUME, name=world.ebs_volume({"Expire-Once": EXPIRY}))


def test_warns_that_no_snapshot_of_the_volume_exists(world, capsys):
    assert world.expire(kind=VOLUME, name=world.ebs_volume()) == cli.PLAN_ONLY
    assert "warning   no completed snapshot of it exists here: the delete loses its data" in capsys.readouterr().out


def test_a_snapshot_that_is_not_completed_is_no_backup(world, disk, capsys):
    for snap in get_backend("ec2")[ACCOUNT][REGION].snapshots.values():
        snap.status = "pending"
    assert world.expire(kind=VOLUME, name=disk) == cli.PLAN_ONLY
    assert "no completed snapshot of it exists here" in capsys.readouterr().out


def test_warns_about_a_volume_a_kubernetes_claim_made(world, capsys):
    """A cluster with its nodes off leaves every claim's volume available, and still wanted."""
    volume = world.ebs_volume(
        {"kubernetes.io/created-for/pvc/namespace": "minio", "kubernetes.io/created-for/pvc/name": "data-0"}
    )
    assert world.expire(kind=VOLUME, name=volume) == cli.PLAN_ONLY
    shown = capsys.readouterr().out
    assert "warning   the Kubernetes claim minio/data-0 made it" in shown and "also reads available" in shown


def test_volume_cancel_removes_both(world, disk):
    world.expire("--yes", kind=VOLUME, name=disk)
    world.calls.clear()
    assert world.run("cancel", disk, "--type", VOLUME, "--yes") == cli.DONE
    assert world.volume_tags(disk) == {} and world.schedules() == []
    assert world.writes() == ["DeleteSchedule", "DeleteTags"]
    assert world.run("cancel", disk, "--type", VOLUME, "--yes") == cli.NOTHING


def test_volume_cancel_when_it_is_gone(world, disk):
    world.expire("--yes", kind=VOLUME, name=disk)
    world.ec2.delete_volume(VolumeId=disk)
    assert world.run("cancel", disk, "--type", VOLUME, "--yes") == cli.DONE
    assert world.schedules() == []


def test_a_volume_tag_that_fails_removes_the_schedule(world, disk):
    world.before["CreateTags"] = aws_error("UnauthorizedOperation", "CreateTags")
    assert world.expire("--yes", kind=VOLUME, name=disk) == cli.REFUSED
    assert world.schedules() == [] and world.volume_tags(disk) == {}


def test_verify_reports_a_volume_that_came_back_into_use(world, disk, capsys):
    """EC2 refuses to delete it while it is attached. If it is detached at that moment, it is deleted."""
    world.expire("--yes", kind=VOLUME, name=disk)
    world.attach(disk)
    capsys.readouterr()
    assert world.run("verify") == cli.FOUND
    shown = capsys.readouterr().out
    assert f"ebs-volume {disk}: IN USE" in shown
    assert f"expire-once cancel {disk} --type ebs-volume" in shown


def test_verify_reports_an_overdue_volume(world, disk, capsys):
    world.expire("--yes", kind=VOLUME, name=disk)
    world.scheduler.delete_schedule(Name=world.schedules()[0]["Name"], GroupName="expire-once")
    capsys.readouterr()
    assert world.run("verify", now=NOW + timedelta(days=60)) == cli.FOUND
    assert f"ebs-volume {disk}: OVERDUE" in capsys.readouterr().out


def test_verify_reads_every_volume_page(world, capsys):
    client = boto3.client("ec2", REGION)
    stub = Stubber(client)

    def row(volume, tags):
        rows = [{"Key": key, "Value": value} for key, value in tags.items()]
        arn = f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/{volume}"
        return {"VolumeId": volume, "VolumeArn": arn, "State": "available", "CreateTime": NOW, "Size": 8, "Tags": rows}

    stub.add_response("describe_snapshots", {"Snapshots": []}, {"OwnerIds": ["self"], "MaxResults": 1000})
    page_one = {"Volumes": [row("vol-00000001", {})], "NextToken": "t"}
    stub.add_response("describe_volumes", page_one, {"MaxResults": 1000})
    page_two = {"Volumes": [row("vol-00000002", {"expire-once": EXPIRY})]}
    stub.add_response("describe_volumes", page_two, {"MaxResults": 1000, "NextToken": "t"})
    stub.activate()
    world.stubs["ec2"] = client
    assert world.run("verify") == cli.FOUND
    assert "ebs-volume vol-00000002: NO SCHEDULE" in capsys.readouterr().out
    stub.assert_no_pending_responses()


@pytest.mark.parametrize("code", ["InvalidVolume.NotFound", "Client.InvalidVolume.NotFound"])
def test_volume_self_test_passes_on_not_found(world, monkeypatch, capsys, code):
    monkeypatch.setattr(cli.secrets, "token_hex", lambda size: "ab" * size)
    Trail(world, None, None, event("vol-000000000000ababa", code), name="DeleteVolume")
    fire(world, monkeypatch)
    assert world.run("self-test", "--type", VOLUME, "--yes") == cli.DONE
    assert "does not prove that the role may delete" in capsys.readouterr().out


# ------------------------------------------------------------- the next type


def test_the_next_type_is_one_table_entry(world, monkeypatch):
    entry = cli.RdsSnapshotType(
        key="rds-cluster-snapshot",
        noun="DBClusterSnapshot",
        target="rds:deleteDBClusterSnapshot",
        input_key="DbClusterSnapshotIdentifier",
        iam_action="rds:DeleteDBClusterSnapshot",
        self_test_error="DBClusterSnapshotNotFound",
    )
    monkeypatch.setitem(cli.TYPES, entry.key, entry)
    world.rds.create_db_cluster(
        DBClusterIdentifier="app", Engine="aurora-postgresql", MasterUsername="owner", MasterUserPassword="not-a-secret"
    )
    world.rds.create_db_cluster_snapshot(DBClusterIdentifier="app", DBClusterSnapshotIdentifier="app-final")
    assert world.run("rds-cluster-snapshot", "app-final", WHEN, "--yes") == cli.DONE
    target = world.schedules()[0]["Target"]
    assert target["Arn"] == "arn:aws:scheduler:::aws-sdk:rds:deleteDBClusterSnapshot"
    assert json.loads(target["Input"]) == {"DbClusterSnapshotIdentifier": "app-final"}
    assert world.run("verify") == cli.DONE
    assert world.run("cancel", "app-final", "--type", "rds-cluster-snapshot", "--yes") == cli.DONE
    assert world.schedules() == []


# --------------------------------------------- the CLI and the module must agree


def test_cli_and_module_agree():
    module = (ROOT / "terraform" / "main.tf").read_text()
    assert f'"{cli.TAG_KEY}"' in module
    assert f'"{cli.SELF_TEST_PREFIX}"' in module
    assert cli.EBS_SELF_TEST_PREFIX not in module and cli.VOLUME_SELF_TEST_PREFIX not in module
    # A type is allowed without the tag in both places or in neither.
    for kind in cli.TYPES.values():
        entry = re.search(rf"^    {kind.key} = {{$(.*?)^    }}$", module, re.M | re.S)[1]
        assert ("selftest = " in entry) == kind.untagged_allow
    assert 'name        = "${var.name}-delete-${local.region}"' in module
    for kind in cli.TYPES.values():
        assert re.search(rf"^    {kind.key} = {{$", module, re.M)
        assert f'action = "{kind.iam_action}"' in module
    for metric in cli.ALARM_METRICS:
        assert re.search(rf"^    {metric} +=", module, re.M)
    pattern = re.search(r'tag_pattern += "([^"]+)"', module)[1]
    assert pattern == cli.ROLE_PATTERN.format(group="${var.name}")
    assert cli.role_allows(cli.tag_value("expire-once", NOW), "expire-once")
    variables = (ROOT / "terraform" / "variables.tf").read_text()
    assert cli.GROUP_PATTERN.pattern in variables


def script_block(path: Path) -> dict:
    """The PEP 723 block at the top of a script, read as TOML."""
    block = path.read_text().split("# /// script\n", 1)[1].split("# ///\n", 1)[0]
    return tomllib.loads("\n".join(line.removeprefix("#").removeprefix(" ") for line in block.splitlines()))


def test_dependency_pins_agree():
    pins = {}
    proof = ROOT / "tests" / "prove_guards.py"
    for path in (ROOT / "expire-once", Path(__file__), proof):
        for pin in script_block(path)["dependencies"]:
            name, version = re.fullmatch(r"([\w-]+)(?:\[[^]]*\])?==([\d.]+)", pin).groups()
            assert pins.setdefault(name, version) == version
    # prove_guards.py runs these tests in its own environment, so it needs every one of their dependencies.
    assert script_block(proof)["dependencies"] == script_block(Path(__file__))["dependencies"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider", *sys.argv[1:]]))
