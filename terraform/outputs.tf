output "group_name" {
  description = "The schedule group. Pass it to the CLI as --group when it is not expire-once."
  value       = aws_scheduler_schedule_group.this.name
}

output "role_arn" {
  description = "The role EventBridge Scheduler uses to delete."
  value       = aws_iam_role.delete.arn
}

output "alarm_names" {
  description = "The alarm on each Scheduler metric, by metric."
  value       = { for metric, alarm in aws_cloudwatch_metric_alarm.this : metric => alarm.alarm_name }
}

output "alarm_topic_arns" {
  description = "Every topic the alarms publish to."
  value       = local.topic_arns
}

output "delete_policy_json" {
  description = "What the delete role may do."
  value       = jsonencode(local.delete_policy)
}

output "operator_policy_json" {
  description = "What a person needs to run the CLI. Attach it to the people or role you choose."
  value       = jsonencode(local.operator_policy)
}
