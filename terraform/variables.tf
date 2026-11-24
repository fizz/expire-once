variable "name" {
  description = "The schedule group's name, and the prefix of the role, alarms and topic. The CLI finds all of them from this name (--group)."
  type        = string
  default     = "expire-once"

  # The role is named "<name>-delete-<region>" and must fit in 64 characters.
  validation {
    condition     = can(regex("^[0-9A-Za-z_-]{1,40}$", var.name))
    error_message = "Use 1 to 40 letters, digits, hyphens or underscores."
  }

  # Every schedule made without a group lands in "default". The role must not trust those.
  validation {
    condition     = var.name != "default"
    error_message = "The default schedule group is shared by every schedule in the account. Use another name."
  }
}

variable "alarm_topic_arns" {
  description = "SNS topics you already have, for the alarms. Each topic's policy must let cloudwatch.amazonaws.com publish."
  type        = list(string)
  default     = []
}

variable "create_alarm_topic" {
  description = "Create an SNS topic for the alarms. It reaches nobody until an address in alarm_emails, or a subscription of your own, is confirmed. Until then, as with no topic at all, a failed delete shows only as a red alarm in the console, and the CLI warns on every run."
  type        = bool
  default     = true
}

variable "alarm_emails" {
  description = "Addresses subscribed to the created topic. Each one gets a confirmation email from AWS and receives nothing until it is confirmed."
  type        = list(string)
  default     = []

  validation {
    condition     = length(var.alarm_emails) == 0 || var.create_alarm_topic
    error_message = "alarm_emails subscribe to the topic this module creates. Leave it empty when create_alarm_topic is false."
  }
}

variable "tags" {
  description = "Tags for every resource the module creates."
  type        = map(string)
  default     = {}
}
