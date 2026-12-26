variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "instance_type" {
  type        = string
  default     = "t3.medium"
  description = "Needs at least 4 GB of memory."
}

variable "repository" {
  type        = string
  description = "HTTPS clone URL of the public repository."
}

variable "domain" {
  type        = string
  description = "Host name that will serve the app."
}
