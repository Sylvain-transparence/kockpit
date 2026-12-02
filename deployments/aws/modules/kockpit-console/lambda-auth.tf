# Lambda@Edge function for Cognito authentication
resource "aws_iam_role" "lambda_edge_role" {
  count = var.enable_cognito_auth ? 1 : 0
  name  = "${var.service_name}-${var.kockpit_env}-lambda-edge-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Effect = "Allow"
      Principal = {
        Service = ["lambda.amazonaws.com", "edgelambda.amazonaws.com"]
      }
    }]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "lambda_edge_basic" {
  count      = var.enable_cognito_auth ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
  role       = aws_iam_role.lambda_edge_role[0].name
}

resource "aws_lambda_function" "cognito_auth" {
  count         = var.enable_cognito_auth ? 1 : 0
  provider      = aws.us_east_1
  function_name = "${var.service_name}-${var.kockpit_env}-cognito-auth"
  role          = aws_iam_role.lambda_edge_role[0].arn
  handler       = "index.handler"
  runtime       = "nodejs18.x"
  publish       = true
  timeout       = 5
  filename      = "${path.module}/lambda-auth-placeholder.zip"

  lifecycle {
    create_before_destroy = true
    ignore_changes        = [filename, source_code_hash]
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy_attachment.lambda_edge_basic]
}

# Puts the real handler (prebuilt zip + Cognito settings rendered into index.js) on
# the function and publishes it as a new version. aws_lambda_function above only
# holds the placeholder, so its qualified_arn (version 1) must not reach CloudFront:
# the distribution reads the published version back through
# data.aws_lambda_function.cognito_auth below.
#
# Redeploys only when an input changes. The default zip URL is a moving "latest"
# release: change lambda_auth_redeploy_token to pick up a new build of it.
resource "null_resource" "deploy_lambda_auth" {
  count = var.enable_cognito_auth ? 1 : 0

  triggers = {
    function_name  = aws_lambda_function.cognito_auth[0].function_name
    zip_url        = var.lambda_auth_zip_url
    redeploy_token = var.lambda_auth_redeploy_token
    cognito_config = sha256(jsonencode([
      local.cognito_user_pool_id,
      local.cognito_region,
      local.cognito_client_id,
      local.cognito_domain,
      local.cognito_client_secret,
    ]))
  }

  provisioner "local-exec" {
    # Values go through the environment rather than the command text, which
    # Terraform prints when the provisioner fails (it used to leak the secret).
    environment = {
      FUNCTION_NAME         = aws_lambda_function.cognito_auth[0].function_name
      ZIP_URL               = var.lambda_auth_zip_url
      COGNITO_USER_POOL_ID  = local.cognito_user_pool_id
      COGNITO_REGION        = local.cognito_region
      COGNITO_CLIENT_ID     = local.cognito_client_id
      COGNITO_CLIENT_SECRET = local.cognito_client_secret
      COGNITO_DOMAIN        = local.cognito_domain
    }

    command = <<-EOT
        set -e
        BUILD_DIR=$(mktemp -d)

        # Download prebuilt zip (node_modules + lambda-auth.js)
        curl -fsSL -o "$BUILD_DIR/lambda-auth-prebuilt.zip" "$ZIP_URL"
        cd "$BUILD_DIR" && unzip -qo lambda-auth-prebuilt.zip

        # Render template → index.js
        sed \
          -e "s/\$${cognito_user_pool_id}/$COGNITO_USER_POOL_ID/g" \
          -e "s/\$${cognito_region}/$COGNITO_REGION/g" \
          -e "s/\$${cognito_client_id}/$COGNITO_CLIENT_ID/g" \
          -e "s/\$${cognito_client_secret}/$COGNITO_CLIENT_SECRET/g" \
          -e "s/\$${cognito_domain}/$COGNITO_DOMAIN/g" \
          lambda-auth.js > index.js

        # Create final zip with index.js + node_modules
        zip -qr lambda-auth-final.zip index.js node_modules/

        # Deploy to Lambda (must be us-east-1)
        aws lambda update-function-code \
          --function-name "$FUNCTION_NAME" \
          --zip-file "fileb://$BUILD_DIR/lambda-auth-final.zip" \
          --region us-east-1 --query 'CodeSha256' --output text

        aws lambda wait function-updated --function-name "$FUNCTION_NAME" --region us-east-1

        # Publish the version CloudFront will use (read back by the data source)
        aws lambda publish-version --function-name "$FUNCTION_NAME" \
          --region us-east-1 --query 'FunctionArn' --output text

        cd / && rm -rf "$BUILD_DIR"
      EOT
  }

  depends_on = [aws_iam_role_policy_attachment.lambda_edge_basic]
}

# Without a qualifier this resolves to the most recent published version, i.e. the
# one deploy_lambda_auth published. depends_on defers the read to apply time
# whenever deploy_lambda_auth is being replaced, so CloudFront moves to the new
# version in the same apply.
data "aws_lambda_function" "cognito_auth" {
  count         = var.enable_cognito_auth ? 1 : 0
  provider      = aws.us_east_1
  function_name = aws_lambda_function.cognito_auth[0].function_name

  depends_on = [null_resource.deploy_lambda_auth]
}

