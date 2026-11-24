# A caller that makes its own topic in the same apply, so the ARN is unknown at plan time.
# Never applied.
#trivy:ignore:AWS-0095
resource "aws_sns_topic" "mine" {
  name = "mine"
}

module "expire_once" {
  source = "../.."

  create_alarm_topic = false
  alarm_topic_arns   = [aws_sns_topic.mine.arn]
}
