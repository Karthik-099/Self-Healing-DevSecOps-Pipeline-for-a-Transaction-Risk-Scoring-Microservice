# IRSA role for the app's service account. The current app makes no AWS calls; this is here so
# adding one (Secrets Manager, DynamoDB for velocity state) is an IAM change, not a re-architecture.
# Uses the module's outputs rather than a data lookup, which would fail on the very first apply.
data "aws_iam_policy_document" "paysentinel_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [module.eks.oidc_provider_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${module.eks.oidc_provider}:sub"
      values   = ["system:serviceaccount:paysentinel:paysentinel-sa"]
    }
  }
}

resource "aws_iam_role" "paysentinel" {
  name               = "paysentinel-irsa"
  assume_role_policy = data.aws_iam_policy_document.paysentinel_assume.json
}

resource "aws_iam_role_policy" "paysentinel_ecr" {
  name = "paysentinel-ecr-readonly"
  role = aws_iam_role.paysentinel.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage", "ecr:GetAuthorizationToken"]
      Resource = "*"
    }]
  })
}

output "irsa_role_arn" {
  value = aws_iam_role.paysentinel.arn
}
