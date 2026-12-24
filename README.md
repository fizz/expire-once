# expire-once

expire-once deletes an RDS snapshot, an EBS snapshot or an EBS volume on a date you give. An EventBridge Scheduler schedule calls the delete API, then deletes itself.

It is for what AWS never expires: manual RDS DB snapshots (`rds-snapshot`), EBS snapshots you made yourself (`ebs-snapshot`), and EBS volumes that nothing is attached to (`ebs-volume`).

## Quick start

### 1. Apply the module

Once per account and Region:

```hcl
module "expire_once" {
  source = "git::https://github.com/fizz/expire-once.git//terraform?ref=v2.0.0"

  alarm_emails = ["oncall@example.com"] # confirm the email AWS sends
}
```

It makes a schedule group, the delete role, four alarms and an SNS topic. To use your own topics, set `create_alarm_topic = false` and `alarm_topic_arns`. A second copy with another `name` is a separate group with its own role; give the CLI `--group` with that name.

Changing `name`, or destroying the module, deletes the schedule group, and AWS deletes every schedule in a group with the group. The tags stay and nothing deletes those resources. Run `expire-once list` first, and schedule them again in the new group.

### 2. Install the CLI

The CLI is a Python script that runs through [uv](https://docs.astral.sh/uv/). On the first run, uv downloads boto3 and [dont-break-the-chain](https://github.com/fizz/dont-break-the-chain), and Python too if you need it. If you don't have uv, install it:

```console
$ curl -LsSf https://astral.sh/uv/install.sh | sh
```

On a Mac, `brew install uv` works too. uv's [install page](https://docs.astral.sh/uv/getting-started/installation/) has the other ways.

Then download the CLI and make it executable:

```console
$ curl -fsSL --create-dirs -o ~/.local/bin/expire-once https://raw.githubusercontent.com/fizz/expire-once/v2.0.0/expire-once
$ chmod +x ~/.local/bin/expire-once
$ expire-once --help
```

If your shell answers `command not found`, add this line to `~/.zshrc` or `~/.bashrc`, and open a new terminal:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

### 3. Read the plan

Name the snapshot, then the time to delete it. Times are ISO 8601 and UTC; add an offset to give your own. Without `--yes`, the command prints what it would do and changes nothing:

```console
$ expire-once rds-snapshot app-db-final 2027-01-15T12:00-06:00 --profile prod
account   111122223333 (aws)
region    us-east-1
resource  rds-snapshot app-db-final
          arn:aws:rds:us-east-1:111122223333:snapshot:app-db-final
size      20 GiB allocated
age       3 days, created 2026-11-21 17:02 UTC
deletes   2027-01-15 18:00 UTC
retries   3 within 60 minutes, if that call fails
tag       expire-once=expire-once@2027-01-15T18:00:00Z
schedule  expire-once/rds-snapshot-app-db-final-628589cc091b668e
nothing   was changed. A delete cannot be undone. Add --yes to schedule it.
```

An EBS snapshot or volume is named by its ID:

```console
$ expire-once ebs-snapshot snap-0123456789abcdef0 2027-01-15T12:00-06:00 --profile prod
$ expire-once ebs-volume vol-0fedcba9876543210 2027-01-15T12:00-06:00 --profile prod
```

### 4. Schedule it

Run the same command with `--yes`. It makes the schedule, then the tag, and reads both back. Then it prints when to run `verify`, and the `cancel` command that undoes it.

## Commands

| Command | What it does | Exit code |
|---|---|---|
| `rds-snapshot NAME WHEN` | Schedules the delete, tags the snapshot, reads both back. | 0 done, 2 refused or failed, 5 printed the plan only |
| `ebs-snapshot ID WHEN` | The same for an EBS snapshot. | the same |
| `ebs-volume ID WHEN` | The same for an EBS volume. | the same |
| `list` | Every snapshot and volume here with an `expire-once` tag, whatever its group, and every schedule in this group. | 0, or 2 on an error |
| `cancel NAME` | Removes the schedule and the tag. Works when one is already gone. Refuses a tag for another group and prints the command for that group. | 0 cancelled, 4 nothing to cancel, 2 refused or failed, 5 printed the plan only |
| `verify` | Checks the setup and every expiry here (below). | 0 clean, 3 found something, 2 refused or an error |
| `self-test` | Optional, and **not a dry run**: it makes a real delete call that fails (see [Self-test](#self-test)). | 0 passed, 3 failed, 2 refused or an error, 5 printed the plan only |

Exit code 1 never comes from expire-once. It means uv or Python failed before the tool ran, for example when uv cannot download boto3. A script must read 1 as "did not run".

`cancel` and `self-test` take `--type ebs-snapshot` or `--type ebs-volume`; the default is `rds-snapshot`. `list` and `verify` read every type.

`rds-snapshot`, `ebs-snapshot`, `ebs-volume`, `cancel` and `self-test` only print until you add `--yes`. Options cannot be abbreviated: `--ye` is an error.

Every command goes to the same account and Region as your `aws` command: `--profile` or `AWS_PROFILE`, and `--region`, then `AWS_REGION`, then `AWS_DEFAULT_REGION`, then the profile. If you type `--profile` and `AWS_REGION` disagrees with it, `AWS_REGION` wins, as it does for `aws`, and a warning says so. The one difference from `aws` is a Region left over from another partition, such as a commercial Region with a GovCloud profile: the profile's own Region wins.

`--account ID` is a check for scripts: the command refuses when the credentials are for another account. `--account ID/REGION` checks the Region too. An empty value is refused, not ignored, so `--account "$ACCOUNT"` with `ACCOUNT` unset stops.

`WHEN` is an ISO 8601 date or time, in UTC: `2027-01-15` means noon, and `2027-01-15T18:00` is a time. Add an offset to give your own: `2027-01-15T12:00-06:00`. Anything else is refused. If you prefer a time zone name, leave the offset off and add `--tz America/Chicago`. `--on WHEN` works too, as in v1.

It refuses:

- an RDS snapshot that is automated, shared, public, not `available`, or has no creation time;
- an RDS name that is empty, or one RDS answers with another snapshot;
- an EBS snapshot that is shared, public, not `completed`, or has no start time; that another account owns; that has a tag from Data Lifecycle Manager (`aws:dlm:lifecycle-policy-id`) or AWS Backup (`aws:backup:source-resource`); or that backs an AMI of this account, including a disabled or deprecated one;
- an EBS volume that is attached to an instance, or that an AWS service manages;
- an EBS ID that is not `snap-` or `vol-` and 8 or 17 hex digits in lower case, or an ARN;
- a time that is past, less than 15 minutes away, or more than 400 days away;
- a local time the clocks skip or repeat (for a repeated time, the message gives both offsets);
- a resource that already has a schedule, or an `expire-once` tag in any spelling of the key;
- an account with no group, role or alarms, or with alarms that watch something else.

For a volume, the plan warns about two things it cannot decide for you:

- **A Kubernetes claim made the volume.** When its pod or its node is stopped, the volume reads `available`, the same as one nobody wants. Check that no claim uses it.
- **No completed snapshot of the volume exists here.** The delete loses its data.

RDS [caches tags for authorization](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Tagging.html) for several minutes, which is the reason for the 15. The same 15 apply to EBS; no AWS page I found says how soon EC2 counts a new tag.

The tag value is the group's name, `@`, and the UTC time. The schedule's description records the creation time and what the resource was made from, as `source=`: for an RDS snapshot the `DbiResourceId`, which a new snapshot with the same name does not share; for an EBS snapshot the volume ID; for a volume the snapshot ID, or `-`. Schedules made before EBS was a type say `dbi=`, and `verify` reads both. EC2 never gives out an ID twice, so `REPLACED` is for RDS only.

## Self-test

You don't need this to use expire-once. To see what a command would do, leave off `--yes`. To check the group, the role and the alarms with read-only calls, run `verify`.

`self-test --yes` proves the rest, by making a real delete call that fails. **If a security team watches the account, tell them first.** This is what they will see:

1. A new schedule in the group, two to three minutes out.
2. The delete role calls `DeleteDBSnapshot` for a snapshot that does not exist, `expire-once-self-test-` and 12 random hex digits. CloudTrail records a failed delete, `DBSnapshotNotFoundFault`. If the role may not delete, the record says `AccessDenied`.
3. Two alarms go off, `TargetErrorCount` and `InvocationDroppedCount`, and notify everyone on their topics. Both go back to OK about 15 minutes later, with no second notification.
4. The schedule deletes itself. The CloudTrail record stays.

```console
$ expire-once self-test --profile prod --yes
account   111122223333 (aws)
region    us-east-1
calls     rds:DeleteDBSnapshot on expire-once-self-test-344d33d0ae79, which does not exist
at        2026-12-23 19:17 UTC
schedule  expire-once/rds-snapshot-expire-once-self-test-344d33d0ae79-930b504364c88319
expects   DBSnapshotNotFound, two alarms, and no schedule left
warning   this makes a real delete call that fails, and CloudTrail records the failed delete
warning   two alarms go off; tell the people they notify, and your security team, first
waiting   schedule, alarm, call
waiting   schedule, alarm, call
waiting   schedule, alarm, call
waiting   schedule, alarm, call
waiting   schedule, alarm, call
waiting   alarm, call
waiting   alarm, call
schedule  deleted itself
alarm     expire-once-TargetErrorCount went to ALARM
call      DBSnapshotNotFoundFault: DBSnapshot not found: expire-once-self-test-344d33d0ae79
passed
```

It prints a `waiting` line every 30 seconds and gives up after 20 minutes, or after `--wait MINUTES`. The run above took four minutes.

`self-test --type ebs-snapshot` and `--type ebs-volume` prove less. EC2 looks up the ID before it checks the role, so a pass does not show that the role may delete.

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
| `IN USE` | The volume is attached again. The delete fails while it is attached, and deletes the volume if it is detached at that moment. `cancel` it to keep it. |
| `NO SCHEDULE` | A tag for this group and no schedule: nothing will delete it. |
| `REPLACED` | The snapshot with this name is not the one the schedule was made for. The role cannot tell them apart, so the call would delete it. |
| `WRONG SCHEDULE` | The schedule's time, time zone, target, input, role or retries are not what this tool makes for the tag. |
| `NO TAG`, `BAD TAG`, `BAD TAG KEY`, `WRONG GROUP` | The call will be denied, or the tag is not one this tool wrote. |
| `GONE` | A schedule for a resource that does not exist. |
| `ORPHAN TAG` | A tag for a group that does not exist here. |
| `UNKNOWN` | A schedule in the group that this tool did not make. |
| `RESERVED NAME`, `STUCK SELF-TEST` | An RDS snapshot with a self-test name, which the role may delete with no tag, or a self-test schedule that did not fire. |
| `in group X` | A tag for another group that exists. Run `verify --group X`. Not a problem. |

## Retire a database or a volume

1. **Snapshot.** Take a final snapshot, and wait until it is `available` (RDS) or `completed` (EBS).
2. **Delete** the database or the volume.
3. **Schedule** the snapshot. Run `expire-once rds-snapshot` or `expire-once ebs-snapshot` with the date, read the plan, and add `--yes`.
4. **Announce.** Tell the people who used it what is gone, the snapshot's name, the date it goes for good, and the `cancel` command.
5. **Remind** them a few days before the date. After it, there is nothing to restore from.
6. **Confirm.** Run `expire-once verify` the day after. `OVERDUE` means that the snapshot is still there.

If you are not ready to delete a volume in step 2, detach it and give it a date too, with `expire-once ebs-volume`.

## IAM

The delete role can call one API per type: `rds:DeleteDBSnapshot`, `ec2:DeleteSnapshot` and `ec2:DeleteVolume`. It may call each for a resource whose `expire-once` tag is the group's name, `@` and a UTC time. One exception needs no tag: RDS names that start with `expire-once-self-test-` (see Threats). The condition key is `aws:ResourceTag`, which the Service Authorization Reference lists for [`DeleteDBSnapshot`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html), and for [`DeleteSnapshot` and `DeleteVolume`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html). A group's name cannot contain `@`, so one group's role never matches another group's tag. Automated (`rds:...`) and AWS Backup (`awsbackup:...`) RDS snapshots are denied whatever tags they have, and so are EBS snapshots with an `aws:dlm:lifecycle-policy-id` or `aws:backup:source-resource` tag. The trust policy admits [only schedules in this group](https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html).

EBS has no such exception, because it would add nothing. EC2 looks up an ID before it checks the role, so it answers `InvalidSnapshot.NotFound` for an ID that does not exist, allowed or not. It also calls about half of all made-up 17-digit IDs malformed, so the self-test takes one that EC2 has just looked up. An EBS self-test that passes proves that Scheduler reached EC2 as the role, that the alarm works and that the schedule deletes itself. It does not prove that the role may delete, and it says so. The first real delete proves that; run `verify` after it.

Every apply of the module gives the role all three types. No variable turns one off.

The operator's policy is the module output `operator_policy_json`. The module attaches it to nobody. It allows:

| Action | On |
|---|---|
| `rds:DescribeDBSnapshots`, `rds:DescribeDBSnapshotAttributes`, `rds:ListTagsForResource` | snapshots and instances in this account and Region |
| `rds:AddTagsToResource`, `rds:RemoveTagsFromResource` | snapshots, and only the tag `expire-once`, in any spelling |
| `ec2:DescribeSnapshots`, `ec2:DescribeSnapshotAttribute`, `ec2:DescribeImages`, `ec2:DescribeVolumes` | `*`: these calls take no resource. `list` and `verify` need them even where you use only RDS |
| `ec2:CreateTags`, `ec2:DeleteTags` | EBS snapshots and volumes in this Region, and only the tag `expire-once`, in any spelling |
| `scheduler:CreateSchedule`, `scheduler:GetSchedule`, `scheduler:DeleteSchedule` | schedules in the group |
| `scheduler:GetScheduleGroup` | every group in this account and Region: `verify` checks that the group a tag names exists |
| `iam:GetRole`, `iam:PassRole` (to Scheduler only) | the delete role |
| `sns:ListSubscriptionsByTopic` | the alarm topics |
| `scheduler:ListSchedules`, `cloudwatch:DescribeAlarms`, `cloudtrail:LookupEvents` | `*` |

## Threats

- **The tag is the permission.** Anyone who can tag a snapshot or a volume can make the role able to delete it. Only someone with `iam:PassRole` on the role and `scheduler:CreateSchedule` in the group can use the role. A person with all three can delete any manual RDS snapshot, any detached EBS volume, or any EBS snapshot without a DLM or Backup tag in the Region, without `rds:DeleteDBSnapshot`, `ec2:DeleteVolume` or `ec2:DeleteSnapshot`. Restrict [who can change tags](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/UsingWithRDS.IAM.SpecifyingCustomTags.html), and treat the operator policy as delete access. `ec2:CreateTags` is often granted on `*` so that launches can tag what they make; every such grant can tag EBS snapshots and volumes.
- **The role does not check the date.** IAM cannot compare a tag to the clock. A person who can make schedules in the group can delete a tagged snapshot before its time.
- **The delete is permanent.** RDS has no undelete. EC2 has none either, unless a Recycle Bin retention rule covers the snapshot: then it goes to the bin until the rule's retention ends, and `verify` no longer sees it. The checks run when you schedule and not when the call fires, so a snapshot you start to need later is still deleted. Use `cancel`.
- **An image registered later stops the EBS delete.** EC2 does not delete a snapshot that an AMI uses. The CLI refuses one when you schedule; an AMI registered after that makes the call fail, and `TargetErrorCount` goes off. So does a snapshot lock.
- **A volume can come back into use.** EC2 refuses the delete while the volume is attached. If it is attached for a while and detached when the call fires, for example in a cluster whose nodes are off that weekend, it is deleted. `verify` reports it as `IN USE` while it is attached, so run `verify` every day.
- **A schedule can be missed.** It gets 3 retries in an hour and then it is gone. There is no dead-letter queue.
- **Tags travel.** A copy made with its tags has the expiry tag too. Nothing deletes the copy, but the role could. `verify` reports it as `NO SCHEDULE`, or `OVERDUE` after the date.
- **A reused RDS name is safe only without the tag.** A new snapshot with an old name and no tag is denied, and the alarm goes off. A new snapshot that has the old tag, from a copy or by hand, has the same ARN, and the old schedule deletes it. `verify` reports it as `REPLACED`; `cancel` it.
- **RDS names that start with `expire-once-self-test-` need no tag.** The self-test needs a name the role may call, and a name that does not exist has no tag. Do not give a snapshot such a name; `verify` reports one as `RESERVED NAME`.

## Add a type

A type is one entry in `TYPES` in the CLI and one in `local.types` in `terraform/main.tf`. An RDS API that takes the same kind of call needs no other code:

```python
RdsSnapshotType(
    key="rds-cluster-snapshot",
    noun="DBClusterSnapshot",
    target="rds:deleteDBClusterSnapshot",  # the universal target
    input_key="DbClusterSnapshotIdentifier",  # in the AWS SDK for Java 2 spelling
    iam_action="rds:DeleteDBClusterSnapshot",
    self_test_error="DBClusterSnapshotNotFound",
)
```

An EC2 resource needs a subclass of `Ec2Type`, as `EbsVolumeType` is, and any other service a subclass of `ResourceType`. Its docstring lists the methods to write; `_more_refusals` adds checks of the type's own, such as the AMI check, and `warnings` adds what a person must decide.

1. Check that the delete action supports `aws:ResourceTag` in the [Service Authorization Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/reference_policies_actions-resources-contextkeys.html). Without it, the role cannot be limited to tagged resources.
2. Add both entries. Set `untagged_allow` in the CLI to `True`, and give the module's entry `selftest`, the names the self-test may use with no tag, only when the service checks the role before it looks up the name. The module's entry also needs `never`, the deny rules: a name pattern, and a tag key when the rule is for resources with that tag.
3. Add the type's read and tag actions to `local.operator_policy`.
4. Run the tests, then `expire-once self-test --type <key> --yes`, then [LIVE-TEST.md](LIVE-TEST.md) with the new type.

## What ran against AWS

On 2026-12-22 and 2026-12-23, in one commercial Region, with the module applied and the CLI. That was v1, where `self-test` was called `dry-run`:

| Call | Result |
|---|---|
| EBS self-test | `Client.InvalidSnapshot.NotFound`; the schedule deleted itself; `passed` |
| Delete of a tagged EBS snapshot | Deleted at its time, and no error |
| Delete of an EBS snapshot with no tag | `Client.UnauthorizedOperation`; the snapshot stayed |
| Delete of an EBS ID that does not exist, with no allow for it | `Client.InvalidSnapshot.NotFound`, the same as the self-test |
| RDS self-test | `DBSnapshotNotFoundFault`; the schedule deleted itself; `passed` |
| Delete of a tagged RDS snapshot | Deleted at its time, and no error |
| Delete of an RDS snapshot with no tag | `AccessDenied`; the snapshot stayed |
| Delete of an RDS name that does not exist, with no allow for it | `AccessDenied`: RDS checks the role before it looks up the name, so a self-test that passes proves the role may call the delete |
| `cancel`, for RDS and for EBS | The tag and the schedule are gone; the snapshot stayed |
| A second schedule for a snapshot that has a tag | The CLI refused it |
| `verify` after the date, for RDS and for EBS | `OVERDUE`, exit 3 |
| A schedule for an EBS snapshot that an AMI uses | The CLI refused it, also when the AMI was disabled |
| `ec2 delete-snapshot` on that snapshot, by hand | `InvalidSnapshot.InUse`; the snapshot stayed |

That version of the module still allowed the EBS self-test's IDs with no tag. The row for the EBS ID that does not exist is why it no longer does.

On 2026-12-24, in the same Region, with the version 2 module and CLI, and `ebs-volume` new:

| Call | Result |
|---|---|
| EBS volume self-test | `Client.InvalidVolume.NotFound`; the schedule deleted itself; `passed` |
| Delete of a tagged volume | Deleted 26 seconds after its time, and no error |
| Delete of a volume with no tag | `Client.UnauthorizedOperation`; the volume stayed |
| `verify` after the date | Exit 0 |
| A plan for a volume that is attached | The CLI refused it |

On 2026-12-22 each failed call had no retries, and set off two alarms: `TargetErrorCount` and `InvocationDroppedCount`. Both went back to OK 15 minutes later.

On 2026-11-24, with the same RDS target, trust policy and self-delete made by hand, `at(12:23:20)` made the call at 12:24:00. The call failed with `DBSnapshotNotFound`, the schedule deleted itself anyway, and `TargetErrorCount` for the group read 1.

## Upgrade from v1

`dry-run` is now `self-test`, because it never was a dry run. Its made-up RDS names start with `expire-once-self-test-` now, so apply the v2 module before you run it. The v1 role denies those names. Schedules and tags made with v1 work as before.

v1 refused to run when `AWS_REGION` and the profile gave different Regions. v2 uses `AWS_REGION`, as `aws` does, and warns only if you typed `--profile`. In a script, `--account ID/REGION` still stops the command in any other account or Region.

`list` and `verify` now read volumes, so anyone who runs them needs `ec2:DescribeVolumes`. It is in `operator_policy_json`.

In v1, `dry-run --type ebs-snapshot` stopped about half the time with `InvalidSnapshotID.Malformed`, before it changed anything. That is fixed.

## Not tested

The other tests run against [moto](https://github.com/getmoto/moto) and a mocked Terraform provider. [LIVE-TEST.md](LIVE-TEST.md) has the steps for a live test.

- `self-test` for snapshots under its new name, against real APIs.
- What EC2 answers for every made-up volume ID. On 2026-12-24, reads of made-up volume IDs answered `InvalidVolume.NotFound` or `InvalidParameterValue`, about half each.
- The operator policy against real APIs. The simulator agrees with it.
- Alarm email, and the two throttle alarms. Whether a role that cannot be assumed raises `TargetErrorCount`.
- How SNS lists an unconfirmed subscription. The CLI counts a subscription only when its `SubscriptionArn` is an ARN, not `PendingConfirmation`.
- EBS: whether Data Lifecycle Manager and AWS Backup tag their snapshots with the keys the role denies; `DeleteTags` on a snapshot that is gone; Recycle Bin, snapshot lock and the archive tier.
- GovCloud and China. Every ARN uses the current partition. No AWS page I found confirms the universal target ARN `arn:aws-us-gov:scheduler:::aws-sdk:...`. Run `self-test` there first.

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
