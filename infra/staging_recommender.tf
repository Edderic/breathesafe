# The current artifact prefix differs from the legacy mask-recommender-* paths.
resource "aws_iam_role_policy" "staging_recommender_models" {
  name   = "MaskRecommenderStagingModels"
  role   = "lambda-ex"
  policy = file("${path.module}/policies/staging-model-runtime.json")
}

resource "aws_iam_user_policy" "staging_recommender_deployment" {
  name   = "MaskRecommenderStagingDeployment"
  user   = "github_actions"
  policy = file("${path.module}/policies/staging-model-deployment.json")
}
