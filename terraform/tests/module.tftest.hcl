# terraform test, with a mocked provider. No AWS calls and no credentials.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111122223333:expire-once-alarms" }
  }
}

mock_provider "aws" {
  alias = "govcloud"

  mock_data "aws_partition" {
    defaults = { partition = "aws-us-gov" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-gov-west-1" }
  }
  mock_resource "aws_sns_topic" {
    override_during = plan
    defaults        = { arn = "arn:aws-us-gov:sns:us-gov-west-1:111122223333:expire-once-alarms" }
  }
}

run "real_deletes_need_the_tag" {
  command = plan

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s if s.Sid == "DeleteTaggedRdsSnapshot"] == [{
      Sid      = "DeleteTaggedRdsSnapshot"
      Effect   = "Allow"
      Action   = "rds:DeleteDBSnapshot"
      Resource = "arn:aws:rds:us-east-1:111122223333:snapshot:*"
      Condition = {
        StringLike = { "aws:ResourceTag/expire-once" = "expire-once@????-??-??T??:??:??Z" }
      }
    }]
    error_message = "The role must delete only snapshots whose expire-once tag is this group's and a time."
  }

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s if s.Sid == "DeleteTaggedEbsSnapshot"] == [{
      Sid      = "DeleteTaggedEbsSnapshot"
      Effect   = "Allow"
      Action   = "ec2:DeleteSnapshot"
      Resource = "arn:aws:ec2:us-east-1::snapshot/*"
      Condition = {
        StringLike = { "aws:ResourceTag/expire-once" = "expire-once@????-??-??T??:??:??Z" }
      }
    }]
    error_message = "The role must delete only EBS snapshots whose expire-once tag is this group's and a time."
  }

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s if s.Sid == "DeleteTaggedEbsVolume"] == [{
      Sid      = "DeleteTaggedEbsVolume"
      Effect   = "Allow"
      Action   = "ec2:DeleteVolume"
      Resource = "arn:aws:ec2:us-east-1:111122223333:volume/*"
      Condition = {
        StringLike = { "aws:ResourceTag/expire-once" = "expire-once@????-??-??T??:??:??Z" }
      }
    }]
    error_message = "The role must delete only EBS volumes whose expire-once tag is this group's and a time."
  }

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s.Sid] == [
      "DeleteTaggedEbsSnapshot", "DeleteTaggedEbsVolume", "DeleteTaggedRdsSnapshot", "SelfTestRdsSnapshot",
      "NeverBackupEbsSnapshot", "NeverDlmEbsSnapshot", "NeverSystemRdsSnapshot",
    ]
    error_message = "The delete policy must have these seven statements and no other."
  }
}

run "each_group_needs_its_own_tag" {
  command = plan

  variables {
    name = "dbteam"
  }

  assert {
    condition     = [for s in jsondecode(output.delete_policy_json).Statement : s.Condition.StringLike["aws:ResourceTag/expire-once"] if can(s.Condition.StringLike)] == ["dbteam@????-??-??T??:??:??Z", "dbteam@????-??-??T??:??:??Z", "dbteam@????-??-??T??:??:??Z"]
    error_message = "A group's role must not accept another group's tag."
  }
}

run "the_only_untagged_allow_is_the_self_test_name" {
  command = plan

  assert {
    condition = [
      for s in jsondecode(output.delete_policy_json).Statement : s.Resource
      if s.Effect == "Allow" && !can(s.Condition)
    ] == ["arn:aws:rds:us-east-1:111122223333:snapshot:expire-once-self-test-*"]
    error_message = "Only the RDS self-test names may be allowed without the tag."
  }
}

run "system_snapshots_are_denied" {
  command = plan

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s if s.Sid == "NeverSystemRdsSnapshot"] == [{
      Sid      = "NeverSystemRdsSnapshot"
      Effect   = "Deny"
      Action   = "rds:DeleteDBSnapshot"
      Resource = "arn:aws:rds:us-east-1:111122223333:snapshot:*:*"
    }]
    error_message = "Automated and AWS Backup snapshots must be denied whatever tags they carry."
  }

  assert {
    condition     = [for s in jsondecode(output.delete_policy_json).Statement : s.Sid if s.Effect == "Deny"] == ["NeverBackupEbsSnapshot", "NeverDlmEbsSnapshot", "NeverSystemRdsSnapshot"]
    error_message = "Each type must deny what its service makes and deletes on its own."
  }
}

run "dlm_and_backup_snapshots_are_denied" {
  command = plan

  assert {
    condition = [for s in jsondecode(output.delete_policy_json).Statement : s if startswith(s.Sid, "Never") && endswith(s.Sid, "EbsSnapshot")] == [
      {
        Sid       = "NeverBackupEbsSnapshot"
        Effect    = "Deny"
        Action    = "ec2:DeleteSnapshot"
        Resource  = "arn:aws:ec2:us-east-1::snapshot/*"
        Condition = { Null = { "aws:ResourceTag/aws:backup:source-resource" = "false" } }
      },
      {
        Sid       = "NeverDlmEbsSnapshot"
        Effect    = "Deny"
        Action    = "ec2:DeleteSnapshot"
        Resource  = "arn:aws:ec2:us-east-1::snapshot/*"
        Condition = { Null = { "aws:ResourceTag/aws:dlm:lifecycle-policy-id" = "false" } }
      },
    ]
    error_message = "An EBS snapshot from AWS Backup or Data Lifecycle Manager must be denied whatever else it is tagged with."
  }
}

run "the_role_has_one_action" {
  command = plan

  assert {
    condition     = toset([for s in jsondecode(output.delete_policy_json).Statement : s.Action]) == toset(["ec2:DeleteSnapshot", "ec2:DeleteVolume", "rds:DeleteDBSnapshot"])
    error_message = "The role must be able to do nothing but the deletes."
  }

  assert {
    condition     = aws_iam_role_policy.delete.policy == output.delete_policy_json
    error_message = "The output must be the policy on the role."
  }

  # Terraform test cannot list resources, so read the files: one role, one policy, nothing attached.
  assert {
    condition     = sum([for f in fileset(path.module, "*.tf") : length(regexall("resource \"aws_iam_", file("${path.module}/${f}")))]) == 2
    error_message = "The module must make exactly one role and one inline policy."
  }

  assert {
    condition     = alltrue([for f in fileset(path.module, "*.tf") : !strcontains(file("${path.module}/${f}"), "managed_policy_arns") && !strcontains(file("${path.module}/${f}"), "inline_policy")])
    error_message = "No other policy may reach the role."
  }
}

run "the_policy_is_on_the_role" {
  command = apply

  assert {
    condition     = aws_iam_role_policy.delete.role == aws_iam_role.delete.id
    error_message = "The delete policy must be on the delete role."
  }
}

run "only_the_group_can_use_the_role" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.delete.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = {
        StringEquals = {
          "aws:SourceAccount" = "111122223333"
          "aws:SourceArn"     = "arn:aws:scheduler:us-east-1:111122223333:schedule-group/expire-once"
        }
      }
    }]
    error_message = "The trust policy must name this account and this schedule group."
  }

  assert {
    condition     = aws_iam_role.delete.name == "expire-once-delete-us-east-1"
    error_message = "The CLI finds the role by this name."
  }
}

run "an_alarm_on_each_way_to_fail" {
  command = plan

  assert {
    condition     = keys(aws_cloudwatch_metric_alarm.this) == ["InvocationDroppedCount", "InvocationThrottleCount", "TargetErrorCount", "TargetErrorThrottledCount"]
    error_message = "Failed, throttled and dropped calls each need an alarm."
  }

  assert {
    condition = alltrue([
      for metric, alarm in aws_cloudwatch_metric_alarm.this :
      alarm.namespace == "AWS/Scheduler" && alarm.metric_name == metric &&
      alarm.dimensions == tomap({ ScheduleGroup = "expire-once" }) &&
      alarm.statistic == "Sum" && alarm.comparison_operator == "GreaterThanThreshold" && alarm.threshold == 0 &&
      alarm.period == 300 && alarm.evaluation_periods == 1
    ])
    error_message = "One failed call in this group must be enough."
  }

  assert {
    condition     = alltrue([for alarm in aws_cloudwatch_metric_alarm.this : alarm.treat_missing_data == "notBreaching"])
    error_message = "These metrics exist only when something fails, so no data must clear the alarm."
  }

  assert {
    condition     = alltrue([for alarm in aws_cloudwatch_metric_alarm.this : length(coalesce(alarm.ok_actions, [])) == 0])
    error_message = "An OK notification would read as if the resource had gone."
  }

  assert {
    condition     = alltrue([for alarm in aws_cloudwatch_metric_alarm.this : alarm.actions_enabled != false && alarm.unit == null && alarm.extended_statistic == null])
    error_message = "An alarm with its actions off, or on a unit or statistic Scheduler does not publish, never notifies."
  }
}

run "the_created_topic" {
  command = apply

  variables {
    alarm_emails = ["oncall@example.com"]
  }

  assert {
    condition     = alltrue([for alarm in aws_cloudwatch_metric_alarm.this : alarm.alarm_actions == toset(["arn:aws:sns:us-east-1:111122223333:expire-once-alarms"])])
    error_message = "Every alarm must publish to the created topic."
  }

  assert {
    condition = jsondecode(aws_sns_topic_policy.alarms[0].policy).Statement == [
      {
        Sid       = "AccountOwns"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::111122223333:root" }
        Action    = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
        Resource  = "arn:aws:sns:us-east-1:111122223333:expire-once-alarms"
      },
      {
        Sid       = "AlarmsPublish"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = "arn:aws:sns:us-east-1:111122223333:expire-once-alarms"
        Condition = {
          StringEquals = { "aws:SourceAccount" = "111122223333" }
          ArnLike      = { "aws:SourceArn" = "arn:aws:cloudwatch:us-east-1:111122223333:alarm:expire-once-*" }
        }
      },
    ]
    error_message = "Only this account, and CloudWatch for this module's alarms, may use the topic."
  }

  assert {
    condition     = one([for s in jsondecode(output.operator_policy_json).Statement : s if s.Sid == "ReadTopics"]).Resource == ["arn:aws:sns:us-east-1:111122223333:expire-once-alarms"]
    error_message = "The operator must be able to see whether the topic reaches anyone."
  }

  assert {
    condition     = aws_sns_topic_subscription.email["oncall@example.com"].protocol == "email"
    error_message = "The address must be subscribed."
  }
}

run "your_own_topic_made_in_the_same_apply" {
  command = plan

  module {
    source = "./tests/caller"
  }

  assert {
    condition     = length(module.expire_once.alarm_names) == 4
    error_message = "A topic ARN that is not known yet must still plan."
  }
}

run "no_topic" {
  command = plan

  variables {
    create_alarm_topic = false
  }

  assert {
    condition     = output.alarm_topic_arns == [] && length(aws_sns_topic.alarms) == 0
    error_message = "No topic was wanted."
  }

  assert {
    condition     = length([for s in jsondecode(output.operator_policy_json).Statement : s if s.Sid == "ReadTopics"]) == 0
    error_message = "With no topic there is nothing to read."
  }
}

run "govcloud_arns" {
  command = plan

  # Its own state: an earlier apply left a commercial topic in the shared one.
  state_key = "govcloud"

  providers = {
    aws = aws.govcloud
  }

  assert {
    condition     = !strcontains(output.delete_policy_json, "arn:aws:") && strcontains(output.delete_policy_json, "arn:aws-us-gov:rds:us-gov-west-1:111122223333:snapshot:*") && strcontains(output.delete_policy_json, "arn:aws-us-gov:ec2:us-gov-west-1::snapshot/*")
    error_message = "The delete policy must use this partition."
  }

  assert {
    condition     = !strcontains(output.operator_policy_json, "arn:aws:")
    error_message = "The operator policy must use this partition."
  }

  assert {
    condition     = jsondecode(aws_iam_role.delete.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceArn"] == "arn:aws-us-gov:scheduler:us-gov-west-1:111122223333:schedule-group/expire-once"
    error_message = "The trust policy must use this partition."
  }

  assert {
    condition     = aws_iam_role.delete.name == "expire-once-delete-us-gov-west-1"
    error_message = "One role per Region."
  }
}

run "the_operator_cannot_do_more_than_the_cli_does" {
  command = plan

  variables {
    create_alarm_topic = false
    alarm_topic_arns   = ["arn:aws:sns:us-east-1:111122223333:mine"]
  }

  assert {
    condition = jsondecode(output.operator_policy_json).Statement == [
      {
        Sid      = "ReadEbs"
        Effect   = "Allow"
        Action   = ["ec2:DescribeSnapshots", "ec2:DescribeSnapshotAttribute", "ec2:DescribeImages", "ec2:DescribeVolumes"]
        Resource = "*"
      },
      {
        Sid      = "TagEbs"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = ["arn:aws:ec2:us-east-1::snapshot/*", "arn:aws:ec2:us-east-1:111122223333:volume/*"]
        Condition = {
          "ForAllValues:StringEqualsIgnoreCase" = { "aws:TagKeys" = ["expire-once"] }
          Null                                  = { "aws:TagKeys" = "false" }
        }
      },
      {
        Sid      = "ReadRdsSnapshots"
        Effect   = "Allow"
        Action   = ["rds:DescribeDBSnapshots", "rds:DescribeDBSnapshotAttributes", "rds:ListTagsForResource"]
        Resource = ["arn:aws:rds:us-east-1:111122223333:snapshot:*", "arn:aws:rds:us-east-1:111122223333:db:*"]
      },
      {
        Sid      = "TagRdsSnapshots"
        Effect   = "Allow"
        Action   = ["rds:AddTagsToResource", "rds:RemoveTagsFromResource"]
        Resource = "arn:aws:rds:us-east-1:111122223333:snapshot:*"
        Condition = {
          "ForAllValues:StringEqualsIgnoreCase" = { "aws:TagKeys" = ["expire-once"] }
          Null                                  = { "aws:TagKeys" = "false" }
        }
      },
      {
        Sid      = "Schedules"
        Effect   = "Allow"
        Action   = ["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:DeleteSchedule"]
        Resource = "arn:aws:scheduler:us-east-1:111122223333:schedule/expire-once/*"
      },
      {
        Sid      = "ReadGroup"
        Effect   = "Allow"
        Action   = "scheduler:GetScheduleGroup"
        Resource = "arn:aws:scheduler:us-east-1:111122223333:schedule-group/expire-once"
      },
      {
        Sid      = "ReadRole"
        Effect   = "Allow"
        Action   = "iam:GetRole"
        Resource = "arn:aws:iam::111122223333:role/expire-once-delete-us-east-1"
      },
      {
        Sid       = "PassRole"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = "arn:aws:iam::111122223333:role/expire-once-delete-us-east-1"
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
      },
      {
        Sid      = "ReadLists"
        Effect   = "Allow"
        Action   = ["scheduler:ListSchedules", "cloudwatch:DescribeAlarms", "cloudtrail:LookupEvents"]
        Resource = "*"
      },
      {
        Sid      = "ReadTopics"
        Effect   = "Allow"
        Action   = "sns:ListSubscriptionsByTopic"
        Resource = ["arn:aws:sns:us-east-1:111122223333:mine"]
      },
    ]
    error_message = "The operator policy changed. It must allow what the CLI calls, on this group, role and topic only, and never a delete."
  }
}

run "rejects_the_default_group" {
  command = plan

  variables {
    name = "default"
  }

  expect_failures = [var.name]
}

run "rejects_a_name_too_long_for_the_role" {
  command = plan

  variables {
    name = "a1234567890123456789012345678901234567890"
  }

  expect_failures = [var.name]
}

run "rejects_emails_with_no_topic" {
  command = plan

  variables {
    create_alarm_topic = false
    alarm_emails       = ["oncall@example.com"]
  }

  expect_failures = [var.alarm_emails]
}
