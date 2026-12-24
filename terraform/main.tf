data "aws_partition" "current" {}

data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

locals {
  partition = data.aws_partition.current.partition
  account   = data.aws_caller_identity.current.account_id
  region    = data.aws_region.current.region

  # The CLI uses the same values. tests/test_expire_once.py fails if they differ.
  # The tag is "<group>@<UTC time>", so this group's role deletes only what this group was
  # asked to delete. A group name cannot contain "@", so no other group's tag matches.
  tag_key         = "expire-once"
  tag_pattern     = "${var.name}@????-??-??T??:??:??Z"
  selftest_prefix = "expire-once-self-test-"

  # One entry per resource type. The CLI has the matching entry in TYPES.
  # selftest: the names the role may delete with no tag, for the self-test. Leave it out when the
  # service looks up the name before it checks the role. never: what the role must not delete,
  # whatever its tags.
  types = {
    ebs-snapshot = {
      sid    = "EbsSnapshot"
      action = "ec2:DeleteSnapshot"
      arn    = "arn:${local.partition}:ec2:${local.region}::snapshot/"

      # No selftest: EC2 answers "not found" for an ID that does not exist, allowed or not.

      # Data Lifecycle Manager and AWS Backup tag the snapshots they make, and delete them
      # on their own schedule.
      never = {
        Dlm    = { name = "*", tag = "aws:dlm:lifecycle-policy-id" }
        Backup = { name = "*", tag = "aws:backup:source-resource" }
      }
    }
    ebs-volume = {
      sid    = "EbsVolume"
      action = "ec2:DeleteVolume"
      arn    = "arn:${local.partition}:ec2:${local.region}:${local.account}:volume/"

      # No selftest, for the same reason. EC2 itself refuses to delete an attached volume.
      never = {}
    }
    rds-snapshot = {
      sid    = "RdsSnapshot"
      action = "rds:DeleteDBSnapshot"
      arn    = "arn:${local.partition}:rds:${local.region}:${local.account}:snapshot:"

      selftest = "${local.selftest_prefix}*"

      # RDS names automated snapshots "rds:..." and AWS Backup names its own
      # "awsbackup:...". A manual snapshot's name cannot contain a colon.
      never = {
        System = { name = "*:*" }
      }
    }
  }

  delete_policy = {
    Version = "2012-10-17"
    Statement = concat(
      [for type in values(local.types) : {
        Sid      = "DeleteTagged${type.sid}"
        Effect   = "Allow"
        Action   = type.action
        Resource = "${type.arn}*"
        Condition = {
          StringLike = { "aws:ResourceTag/${local.tag_key}" = local.tag_pattern }
        }
      }],
      # A resource that does not exist has no tag, so the self-test needs a name of its own.
      [for type in values(local.types) : {
        Sid      = "SelfTest${type.sid}"
        Effect   = "Allow"
        Action   = type.action
        Resource = "${type.arn}${type.selftest}"
      } if can(type.selftest)],
      # A rule with a tag denies only a resource that has that tag.
      flatten([for type in values(local.types) : [for label, rule in type.never : merge(
        {
          Sid      = "Never${label}${type.sid}"
          Effect   = "Deny"
          Action   = type.action
          Resource = "${type.arn}${rule.name}"
        },
        { for key in compact([try(rule.tag, "")]) : "Condition" => { Null = { "aws:ResourceTag/${key}" = "false" } } },
      )]]),
    )
  }

  topic_arns   = concat(aws_sns_topic.alarms[*].arn, var.alarm_topic_arns)
  alarm_prefix = "${var.name}-"

  # Scheduler publishes these only when the thing they count happens.
  alarms = {
    TargetErrorCount          = "The delete call returned an error. The role may lack access, or the resource was already gone."
    TargetErrorThrottledCount = "The resource's API throttled the delete call."
    InvocationThrottleCount   = "EventBridge Scheduler throttled its own call because the account is over its invocation quota."
    InvocationDroppedCount    = "EventBridge Scheduler gave up on the delete call after the last retry."
  }
}

resource "aws_scheduler_schedule_group" "this" {
  name = var.name
  tags = var.tags
}

resource "aws_iam_role" "delete" {
  # IAM is global and the schedule group is not, so the role carries the Region.
  name        = "${var.name}-delete-${local.region}"
  description = "EventBridge Scheduler uses this to delete resources that carry the ${local.tag_key} tag."
  tags        = var.tags

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = {
        StringEquals = {
          "aws:SourceAccount" = local.account
          "aws:SourceArn"     = "arn:${local.partition}:scheduler:${local.region}:${local.account}:schedule-group/${var.name}"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "delete" {
  name   = "delete-expired"
  role   = aws_iam_role.delete.id
  policy = jsonencode(local.delete_policy)
}

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each = local.alarms

  alarm_name          = "${local.alarm_prefix}${each.key}"
  alarm_description   = "${each.value} An error on one attempt can be followed by a retry that works. Look at the resource, or run: expire-once verify --group ${var.name}"
  namespace           = "AWS/Scheduler"
  metric_name         = each.key
  dimensions          = { ScheduleGroup = var.name }
  statistic           = "Sum"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0

  # Five minutes rather than one: CloudWatch may deliver these points late.
  period             = 300
  evaluation_periods = 1

  # No data means nothing failed. "breaching" would never clear, and "ignore" would
  # stay red after the first failure and so stay silent about the second.
  treat_missing_data = "notBreaching"

  # No ok_actions: the alarm clears by itself while the resource is still there.
  alarm_actions = local.topic_arns
  tags          = var.tags
}

# The message is an alarm's name and state. CloudWatch cannot publish through the AWS
# managed SNS key, and a customer managed key costs more than this whole module.
#trivy:ignore:AWS-0095
resource "aws_sns_topic" "alarms" {
  count = var.create_alarm_topic ? 1 : 0

  name = "${var.name}-alarms"
  tags = var.tags
}

resource "aws_sns_topic_policy" "alarms" {
  count = var.create_alarm_topic ? 1 : 0

  arn = aws_sns_topic.alarms[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AccountOwns"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account}:root" }
        Action    = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
        Resource  = aws_sns_topic.alarms[0].arn
      },
      {
        Sid       = "AlarmsPublish"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.alarms[0].arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account }
          ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:cloudwatch:${local.region}:${local.account}:alarm:${local.alarm_prefix}*" }
        }
      },
    ]
  })
}

resource "aws_sns_topic_subscription" "email" {
  for_each = toset(var.alarm_emails)

  topic_arn = aws_sns_topic.alarms[0].arn
  protocol  = "email"
  endpoint  = each.value
}

# What a person needs to run the CLI. The module attaches it to nobody.
locals {
  # IAM reads tag keys without regard to case, so cancel removes every spelling.
  only_the_tag_key = {
    "ForAllValues:StringEqualsIgnoreCase" = { "aws:TagKeys" = [local.tag_key] }
    Null                                  = { "aws:TagKeys" = "false" }
  }

  operator_policy = {
    Version = "2012-10-17"
    Statement = concat([
      {
        # EC2's Describe calls take no resource.
        Sid      = "ReadEbs"
        Effect   = "Allow"
        Action   = ["ec2:DescribeSnapshots", "ec2:DescribeSnapshotAttribute", "ec2:DescribeImages", "ec2:DescribeVolumes"]
        Resource = "*"
      },
      {
        Sid    = "TagEbs"
        Effect = "Allow"
        Action = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = [
          "arn:${local.partition}:ec2:${local.region}::snapshot/*",
          "arn:${local.partition}:ec2:${local.region}:${local.account}:volume/*",
        ]
        Condition = local.only_the_tag_key
      },
      {
        Sid    = "ReadRdsSnapshots"
        Effect = "Allow"
        Action = ["rds:DescribeDBSnapshots", "rds:DescribeDBSnapshotAttributes", "rds:ListTagsForResource"]
        Resource = [
          "arn:${local.partition}:rds:${local.region}:${local.account}:snapshot:*",
          "arn:${local.partition}:rds:${local.region}:${local.account}:db:*",
        ]
      },
      {
        Sid       = "TagRdsSnapshots"
        Effect    = "Allow"
        Action    = ["rds:AddTagsToResource", "rds:RemoveTagsFromResource"]
        Resource  = "arn:${local.partition}:rds:${local.region}:${local.account}:snapshot:*"
        Condition = local.only_the_tag_key
      },
      {
        Sid      = "Schedules"
        Effect   = "Allow"
        Action   = ["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:DeleteSchedule"]
        Resource = "arn:${local.partition}:scheduler:${local.region}:${local.account}:schedule/${var.name}/*"
      },
      {
        Sid      = "ReadGroup"
        Effect   = "Allow"
        Action   = "scheduler:GetScheduleGroup"
        Resource = "arn:${local.partition}:scheduler:${local.region}:${local.account}:schedule-group/${var.name}"
      },
      {
        Sid      = "ReadRole"
        Effect   = "Allow"
        Action   = "iam:GetRole"
        Resource = "arn:${local.partition}:iam::${local.account}:role/${var.name}-delete-${local.region}"
      },
      {
        Sid       = "PassRole"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = "arn:${local.partition}:iam::${local.account}:role/${var.name}-delete-${local.region}"
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
      },
      {
        # Two of these take no resource. DescribeAlarms needs * to see every alarm type.
        Sid      = "ReadLists"
        Effect   = "Allow"
        Action   = ["scheduler:ListSchedules", "cloudwatch:DescribeAlarms", "cloudtrail:LookupEvents"]
        Resource = "*"
      },
      ], length(local.topic_arns) == 0 ? [] : [{
        # The CLI warns when no confirmed subscription would receive an alarm.
        Sid      = "ReadTopics"
        Effect   = "Allow"
        Action   = "sns:ListSubscriptionsByTopic"
        Resource = local.topic_arns
    }])
  }
}
