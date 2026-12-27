variable "bucket" {
  type = string
}

variable "folder" {
  type = string
}

variable "name" {
  type = string
}

resource "yandex_storage_bucket" "artifacts" {
  bucket = var.bucket
  acl    = "private"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Principal = { CanonicalUser = [yandex_iam_service_account.loader.id, yandex_iam_service_account.publisher.id] }, Action = ["s3:ListBucket", "s3:GetBucketLocation"], Resource = "arn:aws:s3:::${var.bucket}" },
      { Effect = "Allow", Principal = { CanonicalUser = [yandex_iam_service_account.loader.id, yandex_iam_service_account.publisher.id] }, Action = "s3:GetObject", Resource = "arn:aws:s3:::${var.bucket}/*" },
      { Effect = "Allow", Principal = { CanonicalUser = yandex_iam_service_account.publisher.id }, Action = ["s3:PutObject", "s3:AbortMultipartUpload"], Resource = "arn:aws:s3:::${var.bucket}/*" }
    ]
  })
  versioning { enabled = true }
  anonymous_access_flags {
    read        = false
    list        = false
    config_read = false
  }
  lifecycle { prevent_destroy = true }
}
resource "yandex_iam_service_account" "loader" { name = "${var.name}-loader" }
resource "yandex_iam_service_account" "publisher" { name = "${var.name}-publisher" }
output "bucket" { value = yandex_storage_bucket.artifacts.bucket }
