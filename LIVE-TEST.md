# Live test

One throwaway database, two throwaway snapshots. It answers the two questions no offline test can: does RDS enforce the tag, and does the delete work. Use an account with nothing in it that matters. It takes about two hours, most of it waiting.

Steps E1 to E7 ask the same of EBS, with a 1 GiB volume and three snapshots. They add about an hour. Run them after step 6 and before step 7, which destroys the module.

## Cost

Three hours in us-east-1 at November 2026 list prices come to about $0.08.

| Item | Price | Three hours |
|---|---|---|
| db.t4g.micro, Single-AZ PostgreSQL | $0.016 an hour | $0.048 |
| 20 GiB gp3 | $0.115 per GB-month | $0.010 |
| Two 20 GiB snapshots, if all of it is billed | $0.095 per GB-month | $0.016 |
| Four alarms | $0.10 a month each | $0.002 |
| 1 GiB gp3 volume, for the EBS steps | $0.08 per GB-month | $0.0003 |
| Three 1 GiB EBS snapshots, if all of it is billed | $0.05 per GB-month | $0.0006 |

The database is the only item that grows if you forget it: $14 a month with its storage. Step 3 deletes it. The EBS volume and snapshots left behind would cost $0.23 a month.

## Before you start

You need Terraform 1.9 or newer, uv, the AWS CLI, administrator access to the test account, and a default VPC (or add `--db-subnet-group-name` in step 3).

From the root of this repo, write the settings to a file. Every shell in this test sources it, so each one has the same account, Region and tool.

```bash
mkdir -p build/live
cat > build/live/env.sh <<'EOF'
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
export ACCOUNT=111122223333                    # the test account
export EMAIL=you@example.com
export HERE="$ACCOUNT/$AWS_REGION"
in_minutes() { uv run --no-project python -c "from datetime import *; print((datetime.now(timezone.utc) + timedelta(minutes=$1)).strftime('%Y-%m-%dT%H:%M'))"; }
[ "$(aws sts get-caller-identity --query Account --output text)" = "$ACCOUNT" ] || echo "STOP: these credentials are not for $ACCOUNT" >&2
EOF
printf 'export TOOL=%q\n' "$PWD/expire-once" >> build/live/env.sh
```

Replace the account ID and the address in `build/live/env.sh`. Then:

```bash
. build/live/env.sh                            # prints STOP if the credentials are for another account
in_minutes 20                                  # prints a UTC time 20 minutes from now
```

`--account "$HERE"` with `HERE` unset is `--account ""`, which the tool refuses. A shell that did not source the file stops at its first `"$TOOL"` command; its `aws` commands do not, so source the file first.

## 1. Apply the module

```bash
cat > build/live/main.tf <<EOF
module "expire_once" {
  source       = "../../terraform"
  alarm_emails = ["$EMAIL"]
}
output "role" { value = module.expire_once.role_arn }
output "operator" { value = module.expire_once.operator_policy_json }
EOF
terraform -chdir=build/live init
terraform -chdir=build/live apply
printf 'export ROLE=%q\n' "$(terraform -chdir=build/live output -raw role)" >> build/live/env.sh
. build/live/env.sh
"$TOOL" verify --account "$HERE"
```

**Expect** `checked   0`, exit 0, and a `WARNING` that each alarm `notifies nobody`, because the email is not confirmed yet. Confirm the email from AWS, then run `verify` again: **expect** exit 0 and no warning. If the warning stays after you confirm, or never appeared, note it: the check reads `ListSubscriptionsByTopic`.

Make a role with only the operator policy. In a second shell with that role's credentials, run `. build/live/env.sh`, which must not print `STOP`, and run every `"$TOOL"` command below there. This tests the operator policy too. Run the `aws` commands in steps 3, 7 and E1 to E7 in the first shell. If you skip the second shell, say so in the result.

## 2. Self-test

```bash
"$TOOL" self-test --account "$HERE" --yes
```

**Expect** `passed`, exit 0, in under 20 minutes: the call reads `DBSnapshotNotFound...`, the schedule deleted itself, and the alarm went to `ALARM`. Note the exact error text. `InvocationDroppedCount` goes off too, so there are two emails. CloudTrail is the slow part; if only `call` is missing, look again in ten minutes with the command in step 4.

`self-test` reads the alarm's state, not its delivery. **Expect** the alarm email in the inbox you confirmed; it is the only proof that a failed delete reaches someone.

## 3. Two snapshots, then no database

```bash
aws rds create-db-instance --db-instance-identifier expire-once-live --engine postgres \
  --db-instance-class db.t4g.micro --allocated-storage 20 --storage-type gp3 --storage-encrypted \
  --no-publicly-accessible --backup-retention-period 0 \
  --master-username livetest --master-user-password "$(openssl rand -hex 16)" --query DBInstance.DBInstanceStatus
aws rds wait db-instance-available --db-instance-identifier expire-once-live

aws rds create-db-snapshot --db-instance-identifier expire-once-live --db-snapshot-identifier expire-once-live-tagged --query DBSnapshot.Status
aws rds wait db-snapshot-available --db-snapshot-identifier expire-once-live-tagged
aws rds create-db-snapshot --db-instance-identifier expire-once-live --db-snapshot-identifier expire-once-live-untagged --query DBSnapshot.Status
aws rds wait db-snapshot-available --db-snapshot-identifier expire-once-live-untagged

aws rds delete-db-instance --db-instance-identifier expire-once-live --skip-final-snapshot --query DBInstance.DBInstanceStatus
```

## 4. The role must not delete a snapshot with no tag

This makes by hand the schedule the CLI would refuse to make.

```bash
aws scheduler create-schedule --group-name expire-once --name live-untagged \
  --schedule-expression "at($(in_minutes 3):00)" --schedule-expression-timezone UTC \
  --flexible-time-window Mode=OFF --action-after-completion DELETE \
  --target "{\"Arn\":\"arn:aws:scheduler:::aws-sdk:rds:deleteDBSnapshot\",\"RoleArn\":\"$ROLE\",\"Input\":\"{\\\"DbSnapshotIdentifier\\\":\\\"expire-once-live-untagged\\\"}\",\"RetryPolicy\":{\"MaximumRetryAttempts\":0}}"
"$TOOL" verify --account "$HERE"
```

**Expect** `verify` to exit 3 with `UNKNOWN`. After ten minutes:

```bash
aws rds describe-db-snapshots --db-snapshot-identifier expire-once-live-untagged --query 'DBSnapshots[0].Status'
aws cloudwatch describe-alarms --alarm-names expire-once-TargetErrorCount --query 'MetricAlarms[0].StateValue'
aws cloudtrail lookup-events --max-results 5 --output text --query 'Events[].CloudTrailEvent' \
  --lookup-attributes AttributeKey=EventName,AttributeValue=DeleteDBSnapshot
```

**Expect** the snapshot still `available`, an email from the alarm, the alarm in `ALARM` or just back in `OK`, and (after up to 15 minutes) `AccessDenied` in CloudTrail.

**If the snapshot is gone, RDS did not enforce the tag.** Stop, do step 7, and do not use this tool.

## 5. The delete

Wait for the alarm to go back to `OK`, so that a new alarm is from this step.

```bash
"$TOOL" rds-snapshot expire-once-live-tagged "$(in_minutes 20)" --account "$HERE"
"$TOOL" rds-snapshot expire-once-live-tagged "$(in_minutes 20)" --account "$HERE" --yes
"$TOOL" list --account "$HERE"
"$TOOL" verify --account "$HERE"
```

**Expect** the first command to change nothing and exit 5, the second to read the tag and the schedule back and exit 0, `list` to show one, and `verify` to exit 0.

Wait until ten minutes after the delete time. The `scheduled` line gives the delete time plus 5 minutes, the earliest `verify` reports a snapshot that is still there; ten minutes also gives a 300-second alarm time to fire. Then:

```bash
aws rds describe-db-snapshots --db-snapshot-identifier expire-once-live-tagged
aws scheduler list-schedules --group-name expire-once --query 'Schedules[].Name'
aws cloudwatch describe-alarms --alarm-name-prefix expire-once- --query 'MetricAlarms[].[AlarmName,StateValue]' --output text
"$TOOL" verify --account "$HERE"
```

**Expect** `DBSnapshotNotFound`, `[]`, no alarm in `ALARM` and no alarm email, and `verify` to exit 0. Only `DBSnapshotNotFound` proves the delete; a `verify` that exits 3 with `OVERDUE` means the snapshot is still there. The CloudTrail command in step 4 then shows `DeleteDBSnapshot` by the role `expire-once-delete-us-east-1` with no `errorCode`.

## 6. Cancel, and an overdue resource

```bash
"$TOOL" rds-snapshot expire-once-live-untagged "$(in_minutes 1440)" --account "$HERE" --yes
"$TOOL" cancel expire-once-live-untagged --account "$HERE" --yes
"$TOOL" verify --account "$HERE"                                                       # exit 0

aws rds add-tags-to-resource --tags Key=expire-once,Value=expire-once@2020-01-01T00:00:00Z \
  --resource-name "arn:aws:rds:$AWS_REGION:$ACCOUNT:snapshot:expire-once-live-untagged"
"$TOOL" verify --account "$HERE"                                                       # exit 3, OVERDUE
"$TOOL" cancel expire-once-live-untagged --account "$HERE" --yes
"$TOOL" verify --account "$HERE"                                                       # exit 0
```

## E1. A volume and three EBS snapshots

```bash
aws rbin list-rules --resource-type EBS_SNAPSHOT --query 'Rules[].[Identifier,Status]'
```

**Expect** `[]`. A Recycle Bin rule keeps a deleted snapshot in the bin, which changes what E4 shows; note any rule, and in E4 look in the bin too.

```bash
printf 'export VOLUME=%q\n' "$(aws ec2 create-volume --availability-zone "${AWS_REGION}a" --size 1 \
  --volume-type gp3 --encrypted --query VolumeId --output text)" >> build/live/env.sh
. build/live/env.sh
aws ec2 wait volume-available --volume-ids "$VOLUME"
for label in TAGGED UNTAGGED IMAGE; do
  printf 'export SNAP_%s=%q\n' "$label" "$(aws ec2 create-snapshot --volume-id "$VOLUME" \
    --description "expire-once-live-$label" --query SnapshotId --output text)" >> build/live/env.sh
done
. build/live/env.sh
aws ec2 wait snapshot-completed --snapshot-ids "$SNAP_TAGGED" "$SNAP_UNTAGGED" "$SNAP_IMAGE"
```

Source `build/live/env.sh` again in the operator shell. Keep the volume until step 7: the optional part of E7 backs it up.

## E2. EBS self-test

```bash
"$TOOL" self-test --type ebs-snapshot --account "$HERE" --yes
```

**Expect** `passed`, exit 0: the call reads `InvalidSnapshot.NotFound` or `Client.InvalidSnapshot.NotFound`. Note which, and the ID on the `calls` line, which starts with `snap-000000000000`. The `limit` line says what a pass does not prove; E3 and E4 prove it.

## E3. The role must not delete an EBS snapshot with no tag

Wait for the alarm to go back to `OK`. The CLI would refuse to make this schedule. It is step 4 for EBS.

```bash
cat >> build/live/env.sh <<'EOF'
hand_schedule() {  # a schedule name and a snapshot ID: a delete the CLI would refuse to schedule
  aws scheduler create-schedule --group-name expire-once --name "$1" \
    --schedule-expression "at($(in_minutes 3):00)" --schedule-expression-timezone UTC \
    --flexible-time-window Mode=OFF --action-after-completion DELETE \
    --target "{\"Arn\":\"arn:aws:scheduler:::aws-sdk:ec2:deleteSnapshot\",\"RoleArn\":\"$ROLE\",\"Input\":\"{\\\"SnapshotId\\\":\\\"$2\\\"}\",\"RetryPolicy\":{\"MaximumRetryAttempts\":0}}"
}
EOF
. build/live/env.sh
hand_schedule live-ebs-untagged "$SNAP_UNTAGGED"
"$TOOL" verify --account "$HERE"
```

**Expect** `verify` to exit 3 with one `UNKNOWN`. After 15 minutes:

```bash
aws ec2 describe-snapshots --snapshot-ids "$SNAP_UNTAGGED" --query 'Snapshots[0].State'
aws cloudtrail lookup-events --max-results 20 --output text \
  --lookup-attributes AttributeKey=EventName,AttributeValue=DeleteSnapshot \
  --query "Events[?contains(CloudTrailEvent, '$SNAP_UNTAGGED')].CloudTrailEvent"
```

**Expect** `completed`, two alarm emails, and one event with the `errorCode` `Client.UnauthorizedOperation`. **If the untagged snapshot is gone, EC2 did not enforce the tag.** Stop, do step 7, and do not use the EBS type.

## E4. The EBS delete

Wait for the alarm to go back to `OK`.

```bash
"$TOOL" ebs-snapshot "$SNAP_TAGGED" "$(in_minutes 20)" --account "$HERE"
"$TOOL" ebs-snapshot "$SNAP_TAGGED" "$(in_minutes 20)" --account "$HERE" --yes
"$TOOL" list --account "$HERE"
"$TOOL" verify --account "$HERE"
```

**Expect** exit 5, then exit 0 with the tag and schedule read back, `list` to show it, and `verify` to exit 0. Ten minutes after the delete time:

```bash
aws ec2 describe-snapshots --snapshot-ids "$SNAP_TAGGED"
aws scheduler list-schedules --group-name expire-once --query 'Schedules[].Name'
aws cloudwatch describe-alarms --alarm-name-prefix expire-once- --query 'MetricAlarms[].[AlarmName,StateValue]' --output text
"$TOOL" verify --account "$HERE"
```

**Expect** `InvalidSnapshot.NotFound`, `[]`, no alarm in `ALARM`, and `verify` to exit 0. The CloudTrail command in E3, with `$SNAP_TAGGED`, then shows `DeleteSnapshot` by the role `expire-once-delete-us-east-1` with no `errorCode`. If E1 found a Recycle Bin rule, `aws ec2 list-snapshots-in-recycle-bin --snapshot-ids "$SNAP_TAGGED"` shows the snapshot there.

## E5. EBS cancel, and an overdue snapshot

```bash
"$TOOL" ebs-snapshot "$SNAP_UNTAGGED" "$(in_minutes 1440)" --account "$HERE" --yes
"$TOOL" cancel "$SNAP_UNTAGGED" --type ebs-snapshot --account "$HERE" --yes
"$TOOL" verify --account "$HERE"                                                       # exit 0

aws ec2 create-tags --resources "$SNAP_UNTAGGED" --tags Key=expire-once,Value=expire-once@2020-01-01T00:00:00Z
"$TOOL" verify --account "$HERE"                                                       # exit 3, OVERDUE
"$TOOL" cancel "$SNAP_UNTAGGED" --type ebs-snapshot --account "$HERE" --yes
"$TOOL" verify --account "$HERE"                                                       # exit 0
```

## E6. A snapshot that backs an image

```bash
printf 'export IMAGE=%q\n' "$(aws ec2 register-image --name expire-once-live --architecture x86_64 \
  --virtualization-type hvm --root-device-name /dev/xvda \
  --block-device-mappings "DeviceName=/dev/xvda,Ebs={SnapshotId=$SNAP_IMAGE}" \
  --query ImageId --output text)" >> build/live/env.sh
. build/live/env.sh
"$TOOL" ebs-snapshot "$SNAP_IMAGE" "$(in_minutes 60)" --account "$HERE"       # exit 2: it backs $IMAGE
aws ec2 delete-snapshot --snapshot-id "$SNAP_IMAGE"
aws ec2 disable-image --image-id "$IMAGE"
"$TOOL" ebs-snapshot "$SNAP_IMAGE" "$(in_minutes 60)" --account "$HERE"       # exit 2 again
```

**Expect** the `delete-snapshot` to fail. Its error code was `InvalidSnapshot.InUse` in December 2026; the role's call would fail the same way. The second `ebs-snapshot` must still refuse: a disabled image still holds its snapshot.

## E7. Optional: a snapshot that AWS Backup made

Do this only if the account already has a backup vault and a role AWS Backup can use. The role's deny keys on a tag that only AWS can write: EC2 refuses tag keys that start with `aws:`, so there is no way to test the deny by hand.

```bash
aws backup start-backup-job --backup-vault-name <vault> --iam-role-arn <role> \
  --resource-arn "arn:aws:ec2:$AWS_REGION:$ACCOUNT:volume/$VOLUME" --query BackupJobId --output text
# when the job is COMPLETED:
aws ec2 describe-snapshots --owner-ids self --filters "Name=volume-id,Values=$VOLUME" \
  --query 'Snapshots[].[SnapshotId,Tags]'
```

**Expect** a new snapshot with the tag `aws:backup:source-resource`. If its tags are different, note them: the module and the CLI need the key it has. Then, with that ID as `BACKUP_SNAP`:

```bash
"$TOOL" ebs-snapshot "$BACKUP_SNAP" "$(in_minutes 60)" --account "$HERE"      # exit 2: made by AWS Backup
aws ec2 create-tags --resources "$BACKUP_SNAP" --tags Key=expire-once,Value=expire-once@2020-01-01T00:00:00Z
```

Run `hand_schedule live-ebs-backup "$BACKUP_SNAP"`, and read CloudTrail as in E3 after 15 minutes. **Expect** the snapshot to stay and `Client.UnauthorizedOperation`: the deny held. Any other error is EC2 or AWS Backup refusing on its own, which does not test the deny. If the snapshot is gone, the deny did not hold: report it. Delete the recovery point with `aws backup delete-recovery-point` afterwards.

A snapshot from a Data Lifecycle Manager policy is the same test with the tag `aws:dlm:lifecycle-policy-id`.

## V. An EBS volume

Run these last of the EBS steps: step 3 deletes the volume from E1.

1. `"$TOOL" self-test --type ebs-volume --account "$HERE" --yes`. **Expect** `passed`, and a call that reads `InvalidVolume.NotFound` or `Client.InvalidVolume.NotFound`. If it reads `UnauthorizedOperation`, EC2 checks the role first for volumes: set `untagged_allow` and `selftest` for the type, and correct the README.
2. Make a second 1 GiB volume with no tag. Schedule `deleteVolume` for it by hand, as `hand_schedule` does in E3. **Expect** `Client.UnauthorizedOperation`, and the volume still `available`. **If it is gone, EC2 did not enforce the tag.** Stop, and do not use the type.
3. `"$TOOL" ebs-volume "$VOLUME" "$(in_minutes 20)" --account "$HERE" --yes`. **Expect** no volume at that time, no alarm, and `verify` to exit 0.
4. Attach the second volume to an instance, and run the plan for it. **Expect** exit 2, `its status is in-use, not available`.

## 7. Clean up

```bash
aws rds delete-db-snapshot --db-snapshot-identifier expire-once-live-untagged --query DBSnapshot.Status
aws rds delete-db-snapshot --db-snapshot-identifier expire-once-live-tagged             # expect DBSnapshotNotFound
aws rds wait db-instance-deleted --db-instance-identifier expire-once-live
```

If you ran the EBS steps:

```bash
aws ec2 deregister-image --image-id "$IMAGE"
aws ec2 delete-snapshot --snapshot-id "$SNAP_IMAGE"
aws ec2 delete-snapshot --snapshot-id "$SNAP_UNTAGGED"
aws ec2 delete-snapshot --snapshot-id "$SNAP_TAGGED"                                     # expect InvalidSnapshot.NotFound
aws ec2 delete-volume --volume-id "$VOLUME"
```

Then:

```bash
terraform -chdir=build/live destroy
```
