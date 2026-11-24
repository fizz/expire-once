# expire-once

expire-once deletes one AWS resource, once, on a date you give, when the resource has no expiry of its own. It uses one EventBridge Scheduler schedule that calls the delete API directly and then deletes itself: no Lambda, nothing running, and nothing left in Terraform state.

There are two resource types: the manual RDS DB snapshot (`rds-snapshot`) and the EBS snapshot (`ebs-snapshot`).

## Quick start

Apply the module once per account and Region.

```hcl
module "expire_once" {
  source = "git::https://github.com/fizz/expire-once.git//terraform?ref=v1.0.0"

  alarm_emails = ["oncall@example.com"] # confirm the email AWS sends
}
```

It makes a schedule group, the delete role, four alarms and an SNS topic. To use your own topics, set `create_alarm_topic = false` and `alarm_topic_arns`. A second copy with another `name` is a separate group with its own role; give the CLI `--group` with that name.

Changing `name`, or destroying the module, deletes the schedule group, and AWS deletes every schedule in a group with the group. The tags stay and nothing deletes those snapshots. Run `expire-once list` first, and schedule them again in the new group.

Then put the CLI on your PATH. It is one file and needs only [uv](https://docs.astral.sh/uv/).

```console
$ expire-once dry-run --yes
$ expire-once rds-snapshot app-db-final --on 2027-01-15 --tz America/Chicago --account 111122223333/us-east-1
account   111122223333 (aws)
region    us-east-1
resource  rds-snapshot app-db-final
          arn:aws:rds:us-east-1:111122223333:snapshot:app-db-final
size      20 GiB allocated
age       3 days, created 2026-11-21 17:02 UTC
deletes   2027-01-15 12:00 America/Chicago = 2027-01-15 18:00 UTC
retries   3 within 60 minutes, if that call fails
tag       expire-once=expire-once@2027-01-15T18:00:00Z
schedule  expire-once/rds-snapshot-app-db-final-628589cc091b668e
nothing   was changed. A delete cannot be undone. Add --yes to schedule it.
```

With `--yes` it makes the schedule, then the tag, reads both back, and prints when to run `verify` and the `cancel` command that undoes it.

An EBS snapshot is named by its ID:

```console
$ expire-once dry-run --type ebs-snapshot --yes
$ expire-once ebs-snapshot snap-0123456789abcdef0 --on 2027-01-15 --tz America/Chicago --account 111122223333/us-east-1
account   111122223333 (aws)
region    us-east-1
resource  ebs-snapshot snap-0123456789abcdef0
          arn:aws:ec2:us-east-1::snapshot/snap-0123456789abcdef0
size      200 GiB volume
age       3 days, created 2026-11-21 17:02 UTC
deletes   2027-01-15 12:00 America/Chicago = 2027-01-15 18:00 UTC
retries   3 within 60 minutes, if that call fails
tag       expire-once=expire-once@2027-01-15T18:00:00Z
schedule  expire-once/ebs-snapshot-snap-0123456789abcdef0-da9fba3262f2f219
nothing   was changed. A delete cannot be undone. Add --yes to schedule it.
```

| Command | What it does | Exit code |
|---|---|---|
| `rds-snapshot NAME --on WHEN [--tz ZONE]` | Schedules the delete, tags the snapshot, reads both back. | 0 done, 2 refused or failed, 5 printed the plan only |
| `ebs-snapshot ID --on WHEN [--tz ZONE]` | The same for an EBS snapshot. | the same |
| `list` | Every snapshot here with an `expire-once` tag, whatever its group, and every schedule in this group. | 0, or 2 on an error |
| `cancel NAME` | Removes the schedule and the tag. Works when one is already gone. Refuses a tag for another group and prints the command for that group. | 0 cancelled, 4 nothing to cancel, 2 refused or failed, 5 printed the plan only |
| `verify` | Checks the setup and every expiry here (below). | 0 clean, 3 found something, 2 refused or an error |
| `dry-run` | Makes the real call through the real role for a name that does not exist, and checks for "not found", the alarm and the self-delete. For EBS it does not prove that the role may delete (see IAM). | 0 passed, 3 failed, 2 refused or an error, 5 printed the plan only |

Exit code 1 never comes from expire-once. It means uv or Python failed before the tool ran, for example when uv cannot download boto3. A script must read 1 as "did not run".

`cancel` and `dry-run` take `--type ebs-snapshot` for an EBS snapshot; the default is `rds-snapshot`. `list` and `verify` read both types.

`rds-snapshot`, `ebs-snapshot`, `cancel` and `dry-run` only print until you add `--yes`. Options cannot be abbreviated: `--ye` is an error.

`--account ID` or `--account ID/REGION` refuses when the credentials are for anywhere else. An empty value is refused, not ignored, so `--account "$ACCOUNT"` with `ACCOUNT` unset stops. The Region is `--region`, then `AWS_REGION`, then `AWS_DEFAULT_REGION` or the profile. When `AWS_REGION` and the other two disagree, it refuses and asks for `--region`.

`--on` takes `YYYY-MM-DD`, which means noon in `--tz`, or `YYYY-MM-DDTHH:MM` with an optional `Z` or `+HH:MM`. Anything else is refused.

It refuses:

- an RDS snapshot that is automated, shared, public, not `available`, or has no creation time;
- an RDS name that is empty, or one RDS answers with another snapshot;
- an EBS snapshot that is shared, public, not `completed`, or has no start time; that another account owns; that has a tag from Data Lifecycle Manager (`aws:dlm:lifecycle-policy-id`) or AWS Backup (`aws:backup:source-resource`); or that backs an AMI of this account, including a disabled or deprecated one;
- an EBS ID that is not `snap-` and 8 or 17 hex digits in lower case, or an ARN;
- a time that is past, less than 15 minutes away, or more than 400 days away;
- a local time the clocks skip or repeat (for a repeated time, the message gives both offsets);
- a snapshot that already has a schedule, or an `expire-once` tag in any spelling of the key;
- an account with no group, role or alarms, or with alarms that watch something else.

RDS [caches tags for authorization](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Tagging.html) for several minutes, which is the reason for the 15. The same 15 apply to EBS; no AWS page I found says how soon EC2 counts a new tag.

The tag value is the group's name, `@`, and the UTC time. The schedule's description records the snapshot's creation time and what it is a snapshot of, as `source=`: the `DbiResourceId` for RDS, which a new snapshot with the same name does not share, and the volume ID for EBS. Schedules made before EBS was a type say `dbi=`, and `verify` reads both. EC2 never gives out a snapshot ID twice, so `REPLACED` is for RDS only.

## Check the resource, not the schedule

A one-time schedule deletes itself after the call, whether the call worked or not. A missing schedule proves nothing.

- The alarms cover calls that failed. Each is on the group's [`AWS/Scheduler` metrics](https://docs.aws.amazon.com/scheduler/latest/UserGuide/monitoring-cloudwatch.html), which AWS delivers on a best-effort basis.
- `verify` covers calls that never happened, and alarms that never arrived. Run it every day from a cron job or CI.

| Alarm on | Means |
|---|---|
| `TargetErrorCount` | The delete returned an error: access denied, not found, wrong state. |
| `TargetErrorThrottledCount` | RDS or EC2 throttled the call. |
| `InvocationThrottleCount` | Scheduler throttled itself; the account is over its invocation quota. |
| `InvocationDroppedCount` | Scheduler gave up after the last retry. |

Each alarm treats missing data as not breaching, because these metrics exist only when something fails. So an alarm clears by itself while the resource is still there, and there is no OK notification. A retry after a lost reply can also raise one for a resource that is gone.

`verify` prints `SETUP` for a group, role or alarm that is missing or watches the wrong thing, and `WARNING` for an alarm that notifies nobody: actions off, no actions, or no topic with a confirmed subscription. It does not read the role's policies or trust. For each expiry it prints one of these, and exits 3 for any but the last:

| Label | Means |
|---|---|
| `OVERDUE` | The time has passed and the resource is still there. For the first hour a retry can still delete it. |
| `NO SCHEDULE` | A tag for this group and no schedule: nothing will delete it. |
| `REPLACED` | The snapshot with this name is not the one the schedule was made for. The role cannot tell them apart, so the call would delete it. |
| `WRONG SCHEDULE` | The schedule's time, time zone, target, input, role or retries are not what this tool makes for the tag. |
| `NO TAG`, `BAD TAG`, `BAD TAG KEY`, `WRONG GROUP` | The call will be denied, or the tag is not one this tool wrote. |
| `GONE` | A schedule for a resource that does not exist. |
| `ORPHAN TAG` | A tag for a group that does not exist here. |
| `UNKNOWN` | A schedule in the group that this tool did not make. |
| `RESERVED NAME`, `STUCK DRY RUN` | An RDS snapshot with a dry-run name, which the role may delete with no tag, or a dry-run schedule that did not fire. |
| `in group X` | A tag for another group that exists. Run `verify --group X`. Not a problem. |

## Retire a database or a volume

1. **Snapshot.** Take a final snapshot, and wait until it is `available` (RDS) or `completed` (EBS).
2. **Delete** the database or the volume.
3. **Schedule.** Run `expire-once rds-snapshot` or `expire-once ebs-snapshot` with the date, read the plan, and add `--yes`.
4. **Announce.** Tell the people who used it what is gone, the snapshot's name, the date it goes for good, and the `cancel` command.
5. **Remind** them a few days before the date. After it, there is nothing to restore from.
6. **Confirm.** Run `expire-once verify` the day after. `OVERDUE` means that the snapshot is still there.

## IAM

The delete role can call one API per type: `rds:DeleteDBSnapshot` and `ec2:DeleteSnapshot`. It may call each for a snapshot whose `expire-once` tag is the group's name, `@` and the shape of a UTC time. One exception needs no tag: RDS names that start with `expire-once-dry-run-` (see Threats). The condition key is `aws:ResourceTag`, which the Service Authorization Reference lists for [`DeleteDBSnapshot`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) and [`DeleteSnapshot`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html). A group's name cannot contain `@`, so one group's role never matches another group's tag. Automated (`rds:...`) and AWS Backup (`awsbackup:...`) RDS snapshots are denied whatever tags they carry, and so are EBS snapshots with an `aws:dlm:lifecycle-policy-id` or `aws:backup:source-resource` tag. The trust policy admits [only schedules in this group](https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html).

EBS has no such exception, because it would add nothing. EC2 looks up a snapshot ID before it checks the role, so it answers `InvalidSnapshot.NotFound` for an ID that does not exist, allowed or not. An EBS dry run that passes proves that Scheduler reached EC2 as the role, that the alarm works and that the schedule deletes itself. It does not prove that the role may delete, and it says so. The first real delete proves that; run `verify` after it.

Every apply of the module gives the role both types. No variable turns EBS off.

The operator's policy is the module output `operator_policy_json`. The module attaches it to nobody. It allows:

| Action | On |
|---|---|
| `rds:DescribeDBSnapshots`, `rds:DescribeDBSnapshotAttributes`, `rds:ListTagsForResource` | snapshots and instances in this account and Region |
| `rds:AddTagsToResource`, `rds:RemoveTagsFromResource` | snapshots, and only the tag `expire-once`, in any spelling |
| `ec2:DescribeSnapshots`, `ec2:DescribeSnapshotAttribute`, `ec2:DescribeImages` | `*`: these calls take no resource. `list` and `verify` need them even where you use only RDS |
| `ec2:CreateTags`, `ec2:DeleteTags` | EBS snapshots in this Region, and only the tag `expire-once`, in any spelling |
| `scheduler:CreateSchedule`, `scheduler:GetSchedule`, `scheduler:DeleteSchedule` | schedules in the group |
| `scheduler:GetScheduleGroup` | every group in this account and Region: `verify` checks that the group a tag names exists |
| `iam:GetRole`, `iam:PassRole` (to Scheduler only) | the delete role |
| `sns:ListSubscriptionsByTopic` | the alarm topics |
| `scheduler:ListSchedules`, `cloudwatch:DescribeAlarms`, `cloudtrail:LookupEvents` | `*` |

## Threats

- **The tag is the permission.** Anyone who can tag a snapshot can make the role able to delete it. Only someone with `iam:PassRole` on the role and `scheduler:CreateSchedule` in the group can use the role. A person with all three can delete any manual RDS snapshot or any EBS snapshot without a DLM or Backup tag in the Region, without `rds:DeleteDBSnapshot` or `ec2:DeleteSnapshot`. Restrict [who can change tags](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAM.SpecifyingCustomTags.html), and treat the operator policy as delete access. `ec2:CreateTags` is often granted on `*` so that launches can tag what they make; every such grant can tag EBS snapshots.
- **The role does not check the date.** IAM cannot compare a tag to the clock. A person who can make schedules in the group can delete a tagged snapshot before its time.
- **The delete is permanent.** RDS has no undelete. EC2 has none either, unless a Recycle Bin retention rule covers the snapshot: then it goes to the bin until the rule's retention ends, and `verify` no longer sees it. The checks run when you schedule and not when the call fires, so a snapshot you start to need later is still deleted. Use `cancel`.
- **An image registered later stops the EBS delete.** EC2 does not delete a snapshot that an AMI uses. The CLI refuses one when you schedule; an AMI registered after that makes the call fail, and `TargetErrorCount` goes off. So does a snapshot lock.
- **A one-time schedule can be missed.** It gets 3 retries in an hour and then it is gone. There is no dead-letter queue.
- **Tags travel.** A copy made with its tags carries the expiry tag. Nothing deletes the copy, but the role could. `verify` reports it as `NO SCHEDULE`, or `OVERDUE` after the date.
- **A reused RDS name is safe only without the tag.** A new snapshot with an old name and no tag is denied, and the alarm goes off. A new snapshot that carries the old tag, from a copy or by hand, has the same ARN, and the old schedule deletes it. `verify` reports it as `REPLACED`; `cancel` it.
- **RDS names that start with `expire-once-dry-run-` need no tag.** The dry run needs a name the role may call, and a name that does not exist has no tag. Do not give a snapshot such a name; `verify` reports one as `RESERVED NAME`.

## Add a type

A type is one entry in `TYPES` in the CLI and one in `local.types` in `terraform/main.tf`. An RDS API with the same shape needs no other code:

```python
RdsSnapshotType(
    key="rds-cluster-snapshot",
    noun="DBClusterSnapshot",
    target="rds:deleteDBClusterSnapshot",  # the universal target
    input_key="DbClusterSnapshotIdentifier",  # in the AWS SDK for Java 2 spelling
    iam_action="rds:DeleteDBClusterSnapshot",
    dry_run_error="DBClusterSnapshotNotFound",
)
```

A service that is not RDS needs a subclass of `SnapshotType`, as `EbsSnapshotType` is. Its docstring lists the methods to write; `_more_refusals` adds checks of the type's own, such as the AMI check.

1. Check that the delete action supports `aws:ResourceTag` in the [Service Authorization Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/reference_policies_actions-resources-contextkeys.html). Without it, the role cannot be limited to tagged resources.
2. Add both entries. Set `untagged_allow` in the CLI to `True`, and give the module's entry `dryrun`, the names the dry run may use with no tag, only when the service checks the role before it looks up the name. The module's entry also needs `never`, the deny rules: a name pattern, and a tag key when the rule is for resources with that tag.
3. Add the type's read and tag actions to `local.operator_policy`.
4. Run the tests, then `expire-once dry-run --type <key> --yes`, then [LIVE-TEST.md](LIVE-TEST.md) with the new type.

## What ran against AWS

On 2026-12-22 and 2026-12-23, in one commercial Region, with the module applied and the CLI:

| Call | Result |
|---|---|
| EBS dry run | `Client.InvalidSnapshot.NotFound`; the schedule deleted itself; `passed` |
| Delete of a tagged EBS snapshot | Deleted at its time, and no error |
| Delete of an EBS snapshot with no tag | `Client.UnauthorizedOperation`; the snapshot stayed |
| Delete of an EBS ID that does not exist, with no allow for it | `Client.InvalidSnapshot.NotFound`, the same as the dry run |
| RDS dry run | `DBSnapshotNotFoundFault`; the schedule deleted itself; `passed` |
| Delete of a tagged RDS snapshot | Deleted at its time, and no error |
| Delete of an RDS snapshot with no tag | `AccessDenied`; the snapshot stayed |
| Delete of an RDS name that does not exist, with no allow for it | `AccessDenied`: RDS checks the role before it looks up the name, so a dry run that passes proves the role may call the delete |
| `cancel`, for RDS and for EBS | The tag and the schedule are gone; the snapshot stayed |
| A second schedule for a snapshot that has a tag | The CLI refused it |
| `verify` after the date, for RDS and for EBS | `OVERDUE`, exit 3 |
| A schedule for an EBS snapshot that an AMI uses | The CLI refused it, also when the AMI was disabled |
| `ec2 delete-snapshot` on that snapshot, by hand | `InvalidSnapshot.InUse`; the snapshot stayed |

That version of the module still allowed the EBS dry run's IDs with no tag. The row for the EBS ID that does not exist is why it no longer does.

On 2026-12-22 each failed call had no retries, and set off two alarms: `TargetErrorCount` and `InvocationDroppedCount`. Both went back to OK 15 minutes later.

On 2026-11-24, with the same RDS target, trust policy and self-delete made by hand, `at(12:23:20)` made the call at 12:24:00. The call failed with `DBSnapshotNotFound`, the schedule deleted itself anyway, and `TargetErrorCount` for the group read 1.

## Not tested

The other tests run against [moto](https://github.com/getmoto/moto) and a mocked Terraform provider. [LIVE-TEST.md](LIVE-TEST.md) has the steps for a live test.

- The operator policy against real APIs. The simulator agrees with it.
- Alarm email, and the two throttle alarms. Whether a role that cannot be assumed raises `TargetErrorCount`.
- How SNS lists an unconfirmed subscription. The CLI counts a subscription only when its `SubscriptionArn` is an ARN, not `PendingConfirmation`.
- EBS: whether Data Lifecycle Manager and AWS Backup tag their snapshots with the keys the role denies; `DeleteTags` on a snapshot that is gone; Recycle Bin, snapshot lock and the archive tier.
- GovCloud and China. Every ARN uses the current partition. No AWS page I found confirms the universal target ARN `arn:aws-us-gov:scheduler:::aws-sdk:...`. Run `dry-run` there first.

## Tests

None of these calls AWS. `prove_guards.py` removes each guard on its list, one at a time, in a copy, and checks that a test fails. The list is chosen by hand; its docstring names the guards it leaves out and why.

```console
$ terraform -chdir=terraform init -backend=false
$ terraform -chdir=terraform test
$ uv run tests/test_expire_once.py
$ uv run tests/prove_guards.py
$ uvx ruff check && uvx ruff format --check
```

## Cost

Four CloudWatch alarms at $0.10 a month each. Schedules are free up to 14 million calls a month. Prices are from the us-east-1 price list, November 2026.
