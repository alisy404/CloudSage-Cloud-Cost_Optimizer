resource "aws_instance" "cloudsage_test" {
  ami                         = var.ami_id
  instance_type               = "t3.micro"
  subnet_id                   = aws_subnet.cloudsage_test_public.id
  vpc_security_group_ids      = [aws_security_group.cloudsage_test.id]
  associate_public_ip_address = true

  tags = {
    Name    = "cloudsage-test"
    Purpose = "cloudsage-validation"
  }
}

output "instance_id" {
  value       = aws_instance.cloudsage_test.id
  description = "The EC2 instance ID discovered by CloudSage."
}
